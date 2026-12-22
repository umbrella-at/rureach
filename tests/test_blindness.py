"""check-host is up but gives almost no verdicts: detection, fallback to Globalping, messages."""
import pytest
from conftest import ch_result
from test_monitor import Clock, FakeGP

from rureach.budget import Budget
from rureach.config import Config, GlobalpingConfig, PortCheck, Server
from rureach.models import NodeResult, SourceResult
from rureach.monitor import Monitor
from rureach.notify import StdoutNotifier
from rureach.storage import Store

BLIND = "отвечает, но данных нет"
BACK = "снова даёт данные"


class ScriptCH:
    """answer(ip, port) -> "open" | "partial" | "nodata" | "down" | "ipv6"."""

    name = "checkhost"

    def __init__(self, answer):
        self.answer = answer

    async def check(self, ip, port, **_):
        kind = self.answer(ip, port)
        if kind == "down":
            return SourceResult.unavailable("checkhost", ip, port, "HTTP 500")
        if kind == "ipv6":
            return SourceResult.unavailable("checkhost", ip, port, "check-host не проверяет IPv6", unsupported=True)
        if kind == "nodata":  # one node of two failed itself: the November 2026 outage
            nodes = {"ru1": NodeResult("ru1", None, "ru", error_kind="node_failed"), "ru3": NodeResult("ru3", True, "ru"),
                     "de1": NodeResult("de1", True, "de")}
            return SourceResult("checkhost", ip, port, nodes=nodes)
        r = ch_result({"open": "real_open", "partial": "partial_ru"}[kind])
        r.ip, r.port = ip, port
        return r


def server(n, ip=None, ports=(443,)):
    return Server(f"s{n}", ip or f"203.0.113.{n}", [PortCheck(p, primary=p == ports[0]) for p in ports])


def make(servers, store=None, clock=None, **gp):
    clock, store = clock or Clock(), store or Store(":memory:")
    cfg = Config(servers=servers, globalping=GlobalpingConfig(**gp))
    budget = Budget(store, 450, cfg.globalping.budget_shares, clock=clock)
    fake, notifier = FakeGP(budget), StdoutNotifier()
    fake.script = ["real_open"]
    mon = Monitor(cfg, store, notifier, ScriptCH(lambda ip, port: "open"), fake, budget, clock=clock)
    return mon, fake, notifier, clock, store


async def run(mon, clock, minutes, answer, every=10):
    """Rounds of every server once per `every` minutes, spread evenly like in the real schedule."""
    mon.ch.answer = answer
    servers = mon.cfg.servers
    for _ in range(int(minutes / every)):
        for s in servers:
            await mon.round(s)
            clock.t += every * 60 / len(servers)


def about(notifier, text):
    return [m for m in notifier.sent if text in m]


FIVE = [server(n) for n in range(1, 6)]


async def test_no_verdicts_for_half_an_hour_switch_to_globalping_with_one_message():
    mon, gp, notifier, clock, _ = make(FIVE)
    await run(mon, clock, 60, lambda *_: "open")
    assert not mon.fallback_active() and gp.calls == []
    await run(mon, clock, 20, lambda *_: "nodata")
    assert not mon.fallback_active() and notifier.sent == []  # 20 of the last 30 minutes: 67%
    await run(mon, clock, 10, lambda *_: "nodata")
    assert mon.fallback_active()
    assert {c["priority"] for c in gp.calls} == {"fallback"}
    await run(mon, clock, 300, lambda *_: "nodata")
    assert len(notifier.sent) == 1  # one message, however long it lasts
    text = notifier.sent[0]
    assert BLIND in text and "недоступен" not in text and "Globalping" in text


async def test_rare_good_checks_do_not_hide_it():
    mon, gp, notifier, clock, _ = make(FIVE)
    n = iter(range(10**6))
    await run(mon, clock, 600, lambda *_: "open" if next(n) % 8 == 0 else "nodata")
    assert mon.fallback_active() and len(about(notifier, BLIND)) == 1 and about(notifier, BACK) == []


async def test_half_of_the_checks_neither_starts_nor_ends_it():
    mon, _, notifier, clock, _ = make(FIVE)
    n = iter(range(10**6))
    half = lambda *_: "open" if next(n) % 2 else "nodata"  # noqa: E731
    await run(mon, clock, 120, half)
    assert not mon.fallback_active() and notifier.sent == []
    await run(mon, clock, 40, lambda *_: "nodata")
    assert mon.fallback_active()
    await run(mon, clock, 120, half)
    assert mon.fallback_active() and len(notifier.sent) == 1


async def test_recovery_sends_one_message():
    mon, _, notifier, clock, store = make(FIVE)
    await run(mon, clock, 60, lambda *_: "nodata")
    await run(mon, clock, 60, lambda *_: "open")
    assert not mon.fallback_active() and store.get_meta("checkhost_blind_since") is None
    assert [BLIND in notifier.sent[0], BACK in notifier.sent[1], len(notifier.sent)] == [True, True, 2]


async def test_restart_keeps_the_state_and_the_window():
    mon, _, notifier, clock, store = make(FIVE)
    await run(mon, clock, 20, lambda *_: "nodata")
    mon, _, notifier, clock, _ = make(FIVE, store, clock)  # restart while the window is filling up
    await run(mon, clock, 10, lambda *_: "nodata")
    assert len(about(notifier, BLIND)) == 1
    mon, gp, notifier, clock, _ = make(FIVE, store, clock)  # restart in fallback mode
    assert mon.fallback_active()
    await run(mon, clock, 30, lambda *_: "nodata")
    assert notifier.sent == [] and gp.calls  # no second message, Globalping goes on
    await run(mon, clock, 60, lambda *_: "open")
    assert len(notifier.sent) == 1 and BACK in notifier.sent[0]


async def test_one_server_with_one_port():
    mon, gp, notifier, clock, _ = make([server(1)])
    await run(mon, clock, 60, lambda *_: "open")
    await run(mon, clock, 20, lambda *_: "nodata")
    assert notifier.sent == []
    await run(mon, clock, 20, lambda *_: "nodata")
    assert mon.fallback_active() and len(notifier.sent) == 1 and gp.calls
    await run(mon, clock, 10, lambda *_: "open")  # one good check of three
    assert mon.fallback_active()
    await run(mon, clock, 20, lambda *_: "open")
    assert not mon.fallback_active() and len(notifier.sent) == 2


async def test_rare_rounds_still_give_three_checks_in_the_window():
    mon, _, notifier, clock, _ = make([server(1)])
    mon.cfg.interval_minutes = 30
    await run(mon, clock, 120, lambda *_: "nodata", every=30)
    assert mon.fallback_active() and len(notifier.sent) == 1


async def test_short_failure_right_after_the_start_is_not_blindness():
    mon, _, notifier, clock, _ = make([server(n, ports=(22, 80, 443)) for n in range(1, 6)])
    await run(mon, clock, 10, lambda *_: "nodata")  # 15 checks, all without a verdict, but 10 minutes only
    assert not mon.fallback_active() and notifier.sent == []


async def test_ipv6_targets_do_not_count():
    v6 = [server(n, ip=f"2001:db8::{n}") for n in range(6, 16)]
    kind = lambda ipv4: lambda ip, _: "ipv6" if ":" in ip else ipv4  # noqa: E731
    mon, _, notifier, clock, _ = make([server(1), *v6])
    await run(mon, clock, 120, kind("open"))
    assert not mon.fallback_active() and notifier.sent == [] and mon._no_verdict_line() is None
    await run(mon, clock, 60, kind("nodata"))
    assert mon.fallback_active() and len(about(notifier, BLIND)) == 1


async def test_api_outage_works_as_before():
    mon, gp, notifier, clock, _ = make(FIVE)
    await run(mon, clock, 60, lambda *_: "open")
    await run(mon, clock, 90, lambda *_: "down")
    assert mon.fallback_active() and mon.ch_blind.since is None and gp.calls
    assert len(notifier.sent) == 1 and "check-host.net недоступен" in notifier.sent[0]
    await run(mon, clock, 60, lambda *_: "open")
    assert len(notifier.sent) == 2 and "снова отвечает" in notifier.sent[1]
    assert not mon.fallback_active()


async def test_failed_api_calls_are_not_answers():
    mon, _, notifier, clock, _ = make(FIVE)
    # most calls fail, the ones that get through are fine: neither an outage (it needs a whole round) nor blindness
    n = iter(range(10**6))
    await run(mon, clock, 120, lambda *_: "open" if next(n) % 6 == 0 else "down")
    assert about(notifier, BLIND) == []


async def test_a_problem_seen_during_blindness_is_still_confirmed():
    two = [server(1, ports=(443, 80)), *FIVE[1:]]
    mon, gp, _, clock, store = make(two)
    await run(mon, clock, 60, lambda *_: "nodata")
    gp.calls.clear()
    mon.ch.answer = lambda ip, port: "partial" if port == 80 else "nodata"
    await mon.round(two[0])
    assert {(c["port"], c["priority"]) for c in gp.calls} == {(443, "fallback"), (80, "confirm")}
    assert store.last_check("s1", "combined", 80)["verdict"] == "OK"  # Globalping did not confirm it


async def test_without_globalping_only_the_message():
    mon, gp, notifier, clock, _ = make(FIVE, enabled=False)
    await run(mon, clock, 60, lambda *_: "nodata")
    assert not mon.fallback_active() and gp.calls == []
    assert len(notifier.sent) == 1 and BLIND in notifier.sent[0] and "Globalping" not in notifier.sent[0]


@pytest.mark.parametrize(("bad", "line"), [(4, None), (5, "без вердикта за сутки: 5 из 100 (5%)")])
async def test_daily_summary_mentions_a_noticeable_share(bad, line):
    mon, _, _, clock, _ = make([server(1)])
    n = iter(range(10**6))
    await run(mon, clock, 1000, lambda *_: "nodata" if next(n) % 20 == 0 and n.__length_hint__() > 10**6 - 20 * bad else "open")
    text = mon.summary_text()
    assert (line in text) if line else ("без вердикта" not in text)
    assert "check-host: отвечает\n" in text


async def test_daily_summary_during_blindness():
    mon, _, _, clock, _ = make(FIVE)
    await run(mon, clock, 60, lambda *_: "nodata")
    text = mon.summary_text()
    assert "check-host: отвечает, но ДАННЫХ НЕТ" in text and "(100%)" in text
