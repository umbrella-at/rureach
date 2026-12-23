"""Main loop on fake sources: when Globalping is called and what goes to Telegram."""
import pytest
from conftest import ch_result, gp_result

from rureach.budget import Budget
from rureach.config import Config, GlobalpingConfig, PortCheck, Server
from rureach.models import SourceResult, Status
from rureach.monitor import Monitor
from rureach.notify import StdoutNotifier
from rureach.storage import Store


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


class FakeCH:
    name = "checkhost"

    def __init__(self):
        self.script: list[str | None] = []  # fixture name or None (= check-host unavailable)
        self.calls = 0

    async def check(self, ip, port, **_):
        self.calls += 1
        name = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if name is None:
            return SourceResult.unavailable("checkhost", ip, port, "limit_exceeded")
        r = ch_result(name)
        r.ip, r.port = ip, port
        return r

    async def refresh_nodes(self):
        return {}


class FakeGP:
    name = "globalping"

    def __init__(self, budget=None, canaries=()):
        self.canaries = list(canaries)
        self.script: list[str] = []
        self.calls: list[dict] = []
        self.budget = budget
        self.n = 0

    async def check(self, ip, port, priority="confirm", reuse=None, reuse_cost=None, **_):
        if self.budget and not self.budget.allow(priority, reuse_cost or 5):
            return SourceResult.unavailable("globalping", ip, port, "бюджет исчерпан")
        self.calls.append({"port": port, "priority": priority, "reuse": reuse})
        name = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        self.n += 1
        r = gp_result(name)
        r.ip, r.port, r.measurement_id = ip, port, f"m{self.n}"
        r.link = f"https://globalping.io/?measurement=m{self.n}"
        if self.budget:
            self.budget.record(5, priority, r.measurement_id)
        return r

    async def screen(self, res, priority="confirm"):
        # real screening logic; repeats go through this same fake (and its fixture script)
        from rureach.sources.globalping import screen_broken
        return await screen_broken(res, self.canaries, lambda ip, port: self.check(
            ip, port, priority=priority, reuse=res.measurement_id, reuse_cost=res.tests_spent, strict_reuse=True))


SERVER = Server("fra-1", "203.0.113.10", [PortCheck(443, primary=True)], tags=["web"])


@pytest.fixture
def env():
    clock = Clock()
    store = Store(":memory:")
    # 1-minute windows: texts and confirmation are checked in two rounds 60 s apart
    cfg = Config(servers=[SERVER], globalping=GlobalpingConfig(), alert_raise_minutes=1, alert_clear_minutes=1)
    budget = Budget(store, 220, cfg.globalping.budget_shares, clock=clock)
    ch, gp, notifier = FakeCH(), FakeGP(budget), StdoutNotifier()
    mon = Monitor(cfg, store, notifier, ch, gp, budget, clock=clock)
    return mon, ch, gp, notifier, clock, store


async def rounds(mon, clock, n, step=60):
    st = None
    for _ in range(n):
        st = await mon.round(SERVER)
        clock.t += step
    return st


async def test_ok_does_not_touch_globalping(env):
    mon, ch, gp, notifier, clock, _ = env
    ch.script = ["real_open"]
    await rounds(mon, clock, 3)
    assert gp.calls == [] and notifier.sent == []


async def test_block_confirmed_by_two_sources(env):
    mon, ch, gp, notifier, clock, store = env
    ch.script = ["real_open"]
    await rounds(mon, clock, 1)
    ch.script, gp.script = ["blocked_ru_timeout"], ["blocked_ru"]
    st = await rounds(mon, clock, 1)
    assert st.pending and notifier.sent == []  # first non-OK: wait for a recheck
    assert gp.calls[0]["priority"] == "confirm" and gp.calls[0]["reuse"] is None
    st = await rounds(mon, clock, 1)
    assert st.state is Status.BLOCKED_RU
    assert gp.calls[1]["reuse"] == "m1"  # repeat with the same probes
    msg = notifier.sent[-1]
    assert "Блокировка из РФ" in msg and "подтверждено 2 источниками" in msg
    assert "https://report.invalid/checkhost/fx-blocked-ru-timeout" in msg and "https://globalping.io/?measurement=m2" in msg
    assert "Yandex.Cloud" in msg and "Connection timed out" in msg
    # both sources and the combined result are stored in the DB
    assert store.last_check("fra-1", "globalping")["measurement_id"] == "m2"
    assert store.last_check("fra-1", "globalping")["tests_spent"] == 5
    assert store.last_check("fra-1", "combined")["verdict"] == "BLOCKED_RU"


async def test_confirmed_block_does_not_keep_spending_globalping(env):
    mon, ch, gp, notifier, clock, _ = env
    ch.script, gp.script = ["blocked_ru_timeout"], ["blocked_ru"]
    await rounds(mon, clock, 2)
    calls = len(gp.calls)
    await rounds(mon, clock, 3)
    assert len(gp.calls) == calls


async def test_split_ru_message_lists_networks(env):
    mon, ch, gp, notifier, clock, _ = env
    ch.script, gp.script = ["blocked_ru_mixed"], ["real_open"]
    st = await rounds(mon, clock, 2)
    assert st.state is Status.SPLIT_RU
    msg = notifier.sent[-1]
    assert "Блокировка у части сетей РФ" in msg
    assert "Проходит из:" in msg and "Selectel" in msg
    assert "Не проходит из:" in msg and "ru1" in msg


async def test_block_with_globalping_unknown_is_one_source(env):
    mon, ch, gp, notifier, clock, _ = env
    ch.script, gp.script = ["blocked_ru_timeout"], ["offline_reuse"]
    st = await rounds(mon, clock, 2)
    assert st.state is Status.BLOCKED_RU
    assert "подтверждено 1 источником" in notifier.sent[-1]


async def test_partial_cancelled_by_globalping_ok(env):
    mon, ch, gp, notifier, clock, store = env
    ch.script, gp.script = ["real_open"], ["real_open"]
    await rounds(mon, clock, 1)
    ch.script = ["partial_ru"]
    st = await rounds(mon, clock, 5)
    assert len(gp.calls) == 5
    assert st.state is Status.OK and notifier.sent == []
    assert store.last_check("fra-1", "combined")["verdict"] == "OK"


async def test_partial_confirmed_by_globalping_alerts(env):
    mon, ch, gp, notifier, clock, _ = env
    ch.script, gp.script = ["partial_ru"], ["partial_ru"]
    st = await rounds(mon, clock, 2)
    assert st.state is Status.PARTIAL_RU
    assert "Частичная недоступность из РФ" in notifier.sent[-1]
    assert "шум" not in notifier.sent[-1]


async def test_partial_without_globalping_data_alerts(env):
    mon, ch, gp, notifier, clock, _ = env
    mon.cfg.alert_min_networks = 1  # one check-host node: by default a single network is not enough (test_two_networks.py)
    ch.script, gp.script = ["partial_ru"], ["offline_reuse"]
    await rounds(mon, clock, 2)
    assert "Частичная недоступность из РФ" in notifier.sent[-1]


@pytest.fixture
def env_default_windows():
    clock = Clock()
    store = Store(":memory:")
    cfg = Config(servers=[SERVER], globalping=GlobalpingConfig())
    budget = Budget(store, 220, cfg.globalping.budget_shares, clock=clock)
    ch, gp, notifier = FakeCH(), FakeGP(budget), StdoutNotifier()
    return Monitor(cfg, store, notifier, ch, gp, budget, clock=clock), ch, gp, notifier, clock, store


async def test_default_windows_block_alerts_at_20_min_and_clears_at_30(env_default_windows):
    mon, ch, gp, notifier, clock, _ = env_default_windows
    ch.script, gp.script = ["real_open"], ["real_open"]
    await rounds(mon, clock, 1, step=600)
    ch.script, gp.script = ["blocked_ru_timeout"], ["blocked_ru"]
    await rounds(mon, clock, 2, step=600)  # 0 and 10 minutes
    assert notifier.sent == []
    await rounds(mon, clock, 1, step=600)  # 20 minutes
    assert len(notifier.sent) == 1 and "Блокировка из РФ" in notifier.sent[0]
    await rounds(mon, clock, 3, step=600)
    assert len(notifier.sent) == 1
    ch.script, gp.script = ["real_open"], ["real_open"]
    await rounds(mon, clock, 3, step=600)  # OK: 0, 10 and 20 minutes
    assert len(notifier.sent) == 1
    await rounds(mon, clock, 1, step=600)  # OK: 30 minutes
    assert len(notifier.sent) == 2
    assert "Восстановлен" in notifier.sent[1] and "простой: 1 ч 0 мин" in notifier.sent[1]


async def test_default_windows_short_block_is_silent(env_default_windows):
    mon, ch, gp, notifier, clock, _ = env_default_windows
    ch.script, gp.script = ["real_open"], ["real_open"]
    await rounds(mon, clock, 1, step=600)
    ch.script, gp.script = ["blocked_ru_timeout"], ["blocked_ru"]
    st = await rounds(mon, clock, 2, step=600)
    assert st.state is Status.BLOCKED_RU
    ch.script, gp.script = ["real_open"], ["real_open"]
    await rounds(mon, clock, 4, step=600)
    assert notifier.sent == []


async def test_globalping_rechecks_partial_while_alert_is_pending(env_default_windows):
    # PARTIAL_RU is already confirmed by the state, but until the alert fires Globalping can still cancel it
    mon, ch, gp, notifier, clock, _ = env_default_windows
    ch.script, gp.script = ["real_open"], ["real_open"]
    await rounds(mon, clock, 1, step=300)
    ch.script, gp.script = ["partial_ru"], ["partial_ru"]
    st = await rounds(mon, clock, 2, step=300)
    assert st.state is Status.PARTIAL_RU
    gp.script = ["real_open"]
    before = len(gp.calls)
    await rounds(mon, clock, 3, step=300)
    assert len(gp.calls) == before + 3
    await rounds(mon, clock, 6, step=300)
    assert notifier.sent == []


async def test_alert_windows_survive_restart(env_default_windows):
    mon, ch, gp, notifier, clock, store = env_default_windows
    ch.script, gp.script = ["real_open"], ["real_open"]
    await rounds(mon, clock, 1, step=600)
    ch.script, gp.script = ["blocked_ru_timeout"], ["blocked_ru"]
    await rounds(mon, clock, 2, step=600)
    assert notifier.sent == []
    restarted = Monitor(mon.cfg, store, notifier, ch, gp, mon.budget, clock=clock)
    await restarted.round(SERVER)
    assert len(notifier.sent) == 1
    restarted = Monitor(mon.cfg, store, notifier, ch, gp, mon.budget, clock=clock)
    clock.t += 600
    await restarted.round(SERVER)
    assert len(notifier.sent) == 1  # an active alert is not repeated after a restart


async def test_failed_send_is_retried_on_next_round(env):
    mon, ch, gp, notifier, clock, _ = env
    results = [False, True]
    attempts = []

    async def send(text):
        attempts.append(text)
        return results.pop(0)

    mon.notifier.send = send
    ch.script, gp.script = ["blocked_ru_timeout"], ["blocked_ru"]
    await rounds(mon, clock, 3)
    assert len(attempts) == 2 and "Блокировка из РФ" in attempts[1]
    await rounds(mon, clock, 1)
    assert len(attempts) == 2


async def test_down(env):
    mon, ch, gp, notifier, clock, _ = env
    ch.script, gp.script = ["real_closed"], ["down"]
    st = await rounds(mon, clock, 2)
    assert st.state is Status.DOWN
    assert "Сервер недоступен" in notifier.sent[-1]


async def test_recovery_verified_by_globalping_with_downtime(env):
    mon, ch, gp, notifier, clock, _ = env
    ch.script, gp.script = ["blocked_ru_timeout"], ["blocked_ru"]
    await rounds(mon, clock, 2, step=600)
    ch.script, gp.script = ["real_open"], ["real_open"]
    before = len(gp.calls)
    st = await rounds(mon, clock, 2, step=60)
    assert st.state is Status.OK
    assert len(gp.calls) == before + 2  # recovery is verified by Globalping too
    msg = notifier.sent[-1]
    assert "Восстановлен" in msg and "простой: 20 мин" in msg and "было: BLOCKED_RU" in msg


async def test_split_not_recovered_without_globalping(env):
    mon, ch, gp, notifier, clock, store = env
    ch.script, gp.script = ["blocked_ru_mixed"], ["real_open"]
    await rounds(mon, clock, 2)  # SPLIT_RU
    # check-host sees OK but Globalping is unavailable (budget) -> not counted as recovery
    store.add_spend(500, "confirm", "x", ts=clock.t)
    ch.script = ["real_open"]
    st = await rounds(mon, clock, 3)
    assert st.state is Status.SPLIT_RU and not any("Восстановлен" in m for m in notifier.sent)


async def test_checkhost_down_single_alert_and_fallback(env):
    mon, ch, gp, notifier, clock, _ = env
    ch.script, gp.script = ["real_open"], ["real_open"]
    await rounds(mon, clock, 1)
    ch.script = [None]
    await rounds(mon, clock, 20, step=120)  # 40 minutes of unavailability
    alerts = [m for m in notifier.sent if "check-host.net недоступен" in m]
    assert len(alerts) == 1
    assert any(c["priority"] == "fallback" for c in gp.calls)
    assert mon.fallback_active()
    ch.script = ["real_open"]
    await rounds(mon, clock, 1)
    assert sum("снова отвечает" in m for m in notifier.sent) == 1
    assert not mon.fallback_active()


async def test_checkhost_down_short_is_silent_and_unknown(env):
    mon, ch, gp, notifier, clock, _ = env
    ch.script = ["real_open"]
    await rounds(mon, clock, 1)
    ch.script = [None]
    st = await rounds(mon, clock, 5, step=120)
    assert notifier.sent == [] and gp.calls == [] and st.state is Status.OK


async def test_baseline_finds_split_and_wakes_server_loop(env):
    mon, ch, gp, notifier, clock, _ = env
    ch.script, gp.script = ["real_open"], ["blocked_ru"]
    await rounds(mon, clock, 1)
    st = await mon.baseline(SERVER)
    assert gp.calls[-1]["priority"] == "baseline" and gp.calls[-1]["reuse"] is None
    assert st.candidate is Status.SPLIT_RU
    assert mon.wake["fra-1"].is_set()
    # fast recheck: check-host OK != candidate -> Globalping again (with the same probes)
    st = await rounds(mon, clock, 1)
    assert gp.calls[-1]["priority"] == "confirm" and gp.calls[-1]["reuse"] == "m1"
    assert st.state is Status.SPLIT_RU


async def test_baseline_disabled_first_when_budget_low(env):
    mon, ch, gp, notifier, clock, store = env
    ch.script, gp.script = ["real_open"], ["real_open"]
    store.add_spend(108, "confirm", "x", ts=clock.t)  # 108 + 5 > 110 (baseline share)
    await mon.baseline(SERVER)
    assert gp.calls == []
    ch.script, gp.script = ["blocked_ru_timeout"], ["blocked_ru"]
    await rounds(mon, clock, 1)
    assert gp.calls and gp.calls[-1]["priority"] == "confirm"  # confirmations still work


async def test_fallback_interval_fits_budget(env):
    mon, *_ = env
    # 1 server x 1 port x 5 tests, fallback share 187/h -> enough even for 10 min
    assert mon.fallback_interval_seconds() == 600
    mon.cfg.servers = [SERVER] * 60  # 300 tests per pass -> ~97 min
    assert mon.fallback_interval_seconds() == pytest.approx(300 * 3600 / 187, abs=1)


def test_next_summary_time(env):
    mon, *_ = env
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Moscow")
    now = datetime(2026, 9, 25, 9, 59, tzinfo=tz).timestamp()
    assert datetime.fromtimestamp(mon.next_summary_at(now), tz).strftime("%d %H:%M") == "25 10:00"
    now = datetime(2026, 9, 25, 10, 0, 1, tzinfo=tz).timestamp()
    assert datetime.fromtimestamp(mon.next_summary_at(now), tz).strftime("%d %H:%M") == "26 10:00"


async def test_daily_summary_contains_all_servers(env):
    mon, ch, gp, notifier, clock, _ = env
    ch.script = ["real_open"]
    await rounds(mon, clock, 1)
    text = mon.summary_text()
    assert "fra-1" in text and "OK" in text and "Монитор жив" in text and "<pre>" in text


async def test_daily_summary_counts_checkhost_failures(env):
    mon, ch, gp, notifier, clock, _ = env
    ch.script, gp.script = ["real_open"], ["real_open"]
    await rounds(mon, clock, 1)
    assert "Сбои check-host" not in mon.summary_text()
    ch.script = ["partial_ru"]
    await rounds(mon, clock, 2)
    assert "Сбои check-host за сутки: fra-1 2/3" in mon.summary_text()
    clock.t += 86400
    assert "Сбои check-host" not in mon.summary_text()


async def test_heartbeat_only_while_rounds_complete(env):
    mon, ch, gp, notifier, clock, _ = env
    assert not mon.heartbeat_ok()  # no checks yet
    ch.script = ["real_open"]
    await rounds(mon, clock, 1)
    assert mon.heartbeat_ok()
    clock.t += 2 * 600 + 121  # the check loop is stuck
    assert not mon.heartbeat_ok()


# ---------------------------------------------------------------- broken probe (16.11.2026)
SSH = Server("ssh-1", "203.0.113.62", [PortCheck(22, primary=True)], tags=["ssh"])
CANARIES = ["198.51.100.62:443", "198.51.100.61:443"]


@pytest.fixture
def env_canaries():
    clock = Clock()
    store = Store(":memory:")
    cfg = Config(servers=[SSH], globalping=GlobalpingConfig(canaries=CANARIES), alert_raise_minutes=1, alert_clear_minutes=1)
    budget = Budget(store, 220, cfg.globalping.budget_shares, clock=clock)
    ch, gp = FakeCH(), FakeGP(budget, cfg.globalping.canary_targets)
    mon = Monitor(cfg, store, StdoutNotifier(), ch, gp, budget, clock=clock)
    return mon, ch, gp, clock, store


async def test_broken_probe_is_not_an_alert_and_is_not_reused(env_canaries):
    mon, ch, gp, clock, store = env_canaries
    ch.script = ["real_open"]
    await mon.round(SSH)                       # check-host OK, Globalping not needed
    gp.script = ["real_broken_probe_target", "real_broken_probe_canary_pass", "real_broken_probe_canary_fail"]
    st = await mon.baseline(SSH)
    assert [(c["priority"], c["reuse"]) for c in gp.calls] == [("baseline", None), ("baseline", "m1"), ("baseline", "m1")]
    assert st.candidate is None and st.state is Status.OK, "one broken probe does not make PARTIAL_RU"
    assert (SSH.name, 22) not in mon.last_gp, "a measurement with a broken probe is not reused"
    row = store.last_check(SSH.name, "globalping")
    assert row["verdict"] == "OK"


async def test_without_canaries_the_same_probe_gives_partial(env):
    # the same measurement without canary targets: the behaviour before 16.11.2026 (false alert)
    mon, ch, gp, notifier, clock, _ = env
    gp.script = ["real_broken_probe_target"]
    st = await mon.baseline(SERVER)
    assert st.candidate is Status.PARTIAL_RU
    assert len(gp.calls) == 1


async def test_target_checkhost_cannot_check_is_not_an_outage(env):
    """An IPv6-only server: check-host never answers for it, which must not look like check-host being down."""
    mon, ch, gp, notifier, clock, store = env

    async def unsupported(ip, port, **_):
        return SourceResult.unavailable("checkhost", ip, port, "check-host не проверяет IPv6", unsupported=True)

    ch.check = unsupported
    gp.script = ["real_open"]
    await rounds(mon, clock, 20, step=120)  # 40 minutes, longer than unavailable_alert_minutes
    assert mon.ch_down.since is None and store.get_meta("checkhost_down_since") is None
    assert not any("check-host.net недоступен" in m for m in notifier.sent)


async def test_start_cleans_history_and_says_so_in_the_journal(caplog):
    """Checks older than history_days go at start; the journal gets how many and the date border (UTC)."""
    import asyncio
    import logging

    clock = Clock()  # 2027-01-15 08:00 UTC
    store = Store(":memory:")
    for age_days in (31, 30.0001, 29.9999, 1):
        store.add_check(server="fra-1", ip="203.0.113.10", port=443, source="checkhost", nodes=[],
                        verdict="OK", ts=clock.t - age_days * 86400)
    cfg = Config(servers=[], history_days=30)
    mon = Monitor(cfg, store, StdoutNotifier(), FakeCH(), None, None, clock=clock)
    with caplog.at_level(logging.INFO, logger="rureach.monitor"), pytest.raises(TimeoutError):
        await asyncio.wait_for(mon.run(), timeout=0.2)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("чистка истории")]
    assert lines == ["чистка истории: удалено записей проверок: 2 (старше 30 дн., граница 2026-12-16 08:00 UTC)"]
    assert store.db.execute("SELECT count(*) FROM checks").fetchone()[0] == 2
