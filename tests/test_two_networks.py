"""An alert about PARTIAL_RU needs failures from two networks: the rule, its setting, and where a weak failure is shown.

Networks are documentation ASNs (RFC 5398). check-host: ru1 is in AS64496, ru2 and ru3 share AS64497, ru4 has no known ASN.
Globalping: gp0 and gp1 are home networks AS64498 and AS64499, gp2 is a datacenter in AS64500.
"""
import json
import re

import conftest
import pytest
import respx
from test_monitor import Clock

import rureach.cli as cli
from rureach.cli import main
from rureach.config import Config, GlobalpingConfig, PortCheck, Server
from rureach.messages import weak_note
from rureach.models import NodeResult, SourceResult
from rureach.monitor import Monitor
from rureach.notify import StdoutNotifier
from rureach.storage import Store

CH_NODES = {"ru1": "AS64496", "ru2": "AS64497", "ru3": " AS64497", "ru4": None}
GP_PROBES = {"gp0": "AS64498", "gp1": "AS64499", "gp2": "AS64500"}
NOTE = "сбой только из одной сети: "
FRA = Server("fra-1", "203.0.113.10", [PortCheck(443, primary=True)])
AMS = Server("ams-2", "198.51.100.20", [PortCheck(443, primary=True), PortCheck(22)])


class Net:
    """Both sources. fail / gp_fail: port -> Russian nodes that do not connect; "de": the control nodes too."""

    canaries: list = []

    def __init__(self):
        self.ch_nodes, self.gp_probes = dict(CH_NODES), dict(GP_PROBES)
        self.fail: dict[int, set[str]] = {}
        self.gp_fail: dict[int, set[str]] = {}
        self.gp_down = False
        self.gp_calls: list[tuple[int, str]] = []

    def _nodes(self, asns, port, failed, controls):
        bad = failed.get(port, set())
        out = {f"{n}.x": NodeResult(f"{n}.x", n not in bad, "ru", asn=asn, error="Connection timed out" if n in bad else None)
               for n, asn in asns.items()}
        for n in controls:
            out[n] = NodeResult(n, "de" not in bad, n[:2], asn="AS64510")
        return out

    async def check(self, ip, port, priority=None, **_):
        if priority is None:
            return SourceResult("checkhost", ip, port, nodes=self._nodes(self.ch_nodes, port, self.fail, ["de1", "nl1"]))
        self.gp_calls.append((port, priority))
        if self.gp_down:
            return SourceResult.unavailable("globalping", ip, port, "бюджет исчерпан")
        nodes = {k.replace(".x", ":ru:Moscow:AS0"): v for k, v in self._nodes(self.gp_probes, port, self.gp_fail, ["de9", "nl9"]).items()}
        for k, v in nodes.items():
            v.node_id = k
        return SourceResult("globalping", ip, port, nodes=nodes)


def make(server=FRA, store=None, clock=None, net=None, **cfg):
    net, clock, store = net or Net(), clock or Clock(), store or Store(":memory:")
    notifier = StdoutNotifier()
    mon = Monitor(Config(servers=[server], globalping=GlobalpingConfig(), **cfg), store, notifier, net, net, None, clock=clock)
    return mon, net, notifier, clock, store


async def rounds(mon, clock, n, step=600):
    for _ in range(n):
        st = await mon.round(mon.cfg.servers[0])
        clock.t += step
    return st


# ---------------------------------------------------------------- the rule
async def test_one_network_for_25_minutes_is_no_alert_but_stays_visible():
    mon, net, notifier, clock, store = make()
    await rounds(mon, clock, 1)
    net.fail, net.gp_fail = {443: {"ru1"}}, {443: {"gp2"}}
    net.gp_probes["gp2"] = "AS64496"  # Globalping confirms the failure from the same network
    st = await rounds(mon, clock, 6, step=300)
    assert notifier.sent == []
    assert str(st.state) == "PARTIAL_RU"
    row = store.last_check("fra-1", "combined")
    assert row["verdict"] == "PARTIAL_RU" and json.loads(row["nodes_json"])["networks"] == ["AS64496"]
    assert "Сбои только из одной сети за сутки, без тревоги: fra-1 6/7 (AS64496)" in mon.summary_text()


async def test_two_networks_alert_after_20_minutes():
    mon, net, notifier, clock, _ = make()
    await rounds(mon, clock, 1)
    net.fail, net.gp_down = {443: {"ru1", "ru2"}}, True
    await rounds(mon, clock, 2)  # 0 and 10 minutes
    assert notifier.sent == []
    await rounds(mon, clock, 1)  # 20 minutes
    assert len(notifier.sent) == 1 and "Частичная недоступность из РФ" in notifier.sent[0]
    assert "без тревоги" not in mon.summary_text()


async def test_two_nodes_of_one_network_are_one_network():
    mon, net, notifier, clock, store = make()
    net.fail, net.gp_down = {443: {"ru2", "ru3"}}, True
    await rounds(mon, clock, 5)
    assert notifier.sent == []
    assert json.loads(store.last_check("fra-1", "combined")["nodes_json"])["networks"] == ["AS64497"]


async def test_networks_of_both_sources_add_up():
    mon, net, notifier, clock, _ = make()
    net.fail, net.gp_fail = {443: {"ru1"}}, {443: {"gp0"}}
    await rounds(mon, clock, 3)
    assert len(notifier.sent) == 1


async def test_ports_failing_from_different_networks_are_two_networks():
    class Ticking(Clock):
        def __call__(self):
            self.t += 0.001  # real time passes between the records of two ports
            return self.t

    mon, net, notifier, clock, store = make(AMS, clock=Ticking())
    net.fail, net.gp_down = {443: {"ru1"}, 22: {"ru2"}}, True
    await rounds(mon, clock, 3)
    assert len(notifier.sent) == 1
    # the records of one check share the time: the rule can be counted again from the database
    rows = store.db.execute("SELECT ts, port, nodes_json FROM checks WHERE source='combined' ORDER BY id LIMIT 2").fetchall()
    assert rows[0]["ts"] == rows[1]["ts"]
    assert {r["port"]: json.loads(r["nodes_json"])["networks"] for r in rows} == {443: ["AS64496"], 22: ["AS64497"]}


@pytest.mark.parametrize(
    ("asns", "failed", "alerts"),
    [
        ({"ru1": "AS64496", "ru2": None, "ru3": "AS64500", "ru4": "AS64500"}, {"ru1", "ru2"}, 1),
        ({"ru1": None, "ru2": "", "ru3": "AS64500", "ru4": "AS64500"}, {"ru1", "ru2"}, 1),
        ({"ru1": "AS0", "ru2": "AS64500", "ru3": "AS64500", "ru4": "AS64500"}, {"ru1"}, 0),
    ],
    ids=["unknown and known", "two unknown", "one unknown"],
)
async def test_a_node_without_a_known_asn_is_a_network_of_its_own(asns, failed, alerts):
    mon, net, notifier, clock, _ = make()
    net.ch_nodes, net.fail, net.gp_down = asns, {443: failed}, True
    await rounds(mon, clock, 4)
    assert len(notifier.sent) == alerts
    if not alerts:
        assert "fra-1 4/4 (сеть неизвестна (ru1))" in mon.summary_text()


async def test_globalping_probes_without_an_asn_are_told_apart_between_ports():
    """gp0 of one measurement and gp0 of another are different probes."""
    mon, net, notifier, clock, _ = make(AMS)
    net.gp_probes = {"gp0": None, "gp1": "AS64499", "gp2": "AS64500"}
    net.fail, net.gp_fail = {443: {"ru4"}, 22: {"ru4"}}, {443: {"gp0"}, 22: {"gp0"}}
    net.ch_nodes["ru4"] = "AS64499"
    await mon.round(AMS)
    assert mon.store.last_failed_networks("ams-2", 443) == ["?gp0@443", "AS64499"]
    assert mon.store.last_failed_networks("ams-2", 22) == ["?gp0@22", "AS64499"]


@pytest.mark.parametrize(
    ("fail", "gp_fail", "title"),
    [
        ({"ru1", "ru2"}, {"gp0", "gp1", "gp2"}, "Блокировка из РФ"),
        ({"ru1", "ru2"}, set(), "Блокировка у части сетей РФ"),
        ({"ru1", "ru2", "de"}, {"gp0", "gp1", "gp2", "de"}, "Сервер недоступен"),
    ],
    ids=["BLOCKED_RU", "SPLIT_RU", "DOWN"],
)
async def test_other_classes_alert_from_a_single_network(fail, gp_fail, title):
    mon, net, notifier, clock, store = make()
    net.ch_nodes = {"ru1": "AS64496", "ru2": "AS64496"}
    net.gp_probes = dict.fromkeys(GP_PROBES, "AS64496")
    net.fail, net.gp_fail = {443: fail}, {443: gp_fail}
    await rounds(mon, clock, 3)
    assert len(notifier.sent) == 1 and title in notifier.sent[0]
    assert store.last_failed_networks("fra-1", 443) == ["AS64496"]


# ---------------------------------------------------------------- a probe that reaches nothing abroad
def foreign_closed(net, *probes):
    """As globalping.screen_probes marks a home probe that fails the foreign canaries and reaches the Russian ones."""
    real = net.check

    async def check(ip, port, priority=None, **kw):
        r = await real(ip, port, priority, **kw)
        for k, n in r.nodes.items():
            if n.ok is False and k.split(":")[0] in probes:
                n.error_kind = "foreign_closed"
        return r

    net.check = check


async def test_probe_that_reaches_nothing_abroad_is_not_a_second_network():
    mon, net, notifier, clock, store = make()
    foreign_closed(net, "gp0")
    net.fail, net.gp_fail = {443: {"ru1"}}, {443: {"gp0"}}
    await rounds(mon, clock, 6)
    assert notifier.sent == []
    assert json.loads(store.last_check("fra-1", "combined")["nodes_json"])["networks"] == ["AS64496", "~AS64498"]
    assert "без тревоги: fra-1 6/6 (AS64496, AS64498 [похоже на белые списки])" in mon.summary_text()
    net.fail = {443: {"ru1", "ru2"}}  # two networks without it
    await rounds(mon, clock, 3)
    assert len(notifier.sent) == 1


async def test_failure_seen_only_by_such_a_probe_raises_no_alert_but_is_shown():
    mon, net, notifier, clock, store = make()
    foreign_closed(net, "gp0")
    net.gp_fail = {443: {"gp0"}}
    await rounds(mon, clock, 1)
    await mon.baseline(FRA)  # check-host connects, Globalping does not: PARTIAL_RU
    assert store.last_failed_networks("fra-1", 443) == ["~AS64498"]
    assert notifier.sent == [] and mon._alert_state("fra-1").bad_since is None
    assert "без тревоги: fra-1 1/2 (AS64498 [похоже на белые списки])" in mon.summary_text()


async def test_value_1_alerts_even_from_such_a_probe():
    mon, net, notifier, clock, _ = make(alert_min_networks=1)
    foreign_closed(net, "gp0")
    net.gp_fail = {443: {"gp0"}}
    for _ in range(3):
        await mon.baseline(FRA)
        clock.t += 600
    assert len(notifier.sent) == 1 and "Частичная" in notifier.sent[0]


async def test_network_with_a_direct_failure_on_another_port_counts():
    mon, net, notifier, clock, store = make(AMS)
    foreign_closed(net, "gp0")
    net.ch_nodes["ru1"] = "AS64498"  # the network of gp0
    net.fail, net.gp_fail = {443: {"ru2"}, 22: {"ru1"}}, {443: {"gp0"}}
    await rounds(mon, clock, 3)
    assert store.last_failed_networks("ams-2", 443) == ["AS64497", "~AS64498"]
    assert store.last_failed_networks("ams-2", 22) == ["AS64498"]
    assert mon._failed_networks(AMS, {}) == {"AS64497", "AS64498"}
    assert len(notifier.sent) == 1
    net.fail = {443: {"ru1"}}  # the same in one check of one port
    await rounds(mon, clock, 1)
    assert store.last_failed_networks("ams-2", 443) == ["AS64498"]


@pytest.mark.parametrize(
    ("networks", "note"),
    [
        (["AS64496", "~AS64498"], "сбой только из одной сети: AS64496; не считается: AS64498 [похоже на белые списки]"),
        (["~AS64498"], "сбой не считается: AS64498 [похоже на белые списки]"),
        (["~?gp0@443"], "сбой не считается: сеть неизвестна (gp0@443) [похоже на белые списки]"),
    ],
)
def test_note_names_the_network_that_is_not_counted(networks, note):
    assert weak_note(networks) == note


# ---------------------------------------------------------------- the setting
async def test_value_1_alerts_from_one_network_as_before():
    mon, net, notifier, clock, _ = make(alert_min_networks=1)
    net.fail, net.gp_down = {443: {"ru1"}}, True
    await rounds(mon, clock, 2)
    assert notifier.sent == []
    await rounds(mon, clock, 1)
    assert len(notifier.sent) == 1 and "Частичная недоступность из РФ" in notifier.sent[0]
    assert "без тревоги" not in mon.summary_text()


async def test_value_3_needs_three_networks():
    mon, net, notifier, clock, _ = make(alert_min_networks=3)
    net.fail, net.gp_down = {443: {"ru1", "ru2"}}, True
    await rounds(mon, clock, 4)
    assert notifier.sent == []
    assert "Сбои меньше чем из 3 сетей за сутки, без тревоги: fra-1 4/4 (AS64496, AS64497)" in mon.summary_text()
    net.fail = {443: {"ru1", "ru2", "ru4"}}
    await rounds(mon, clock, 3)
    assert len(notifier.sent) == 1


@pytest.mark.parametrize("value", ["0", "-1", "2.5", '"2"', "true", "null", "[2]"])
def test_wrong_value_is_a_config_error(tmp_path, capsys, value):
    path = tmp_path / "config.yaml"
    path.write_text(f"alert_min_networks: {value}\ndatabase: {tmp_path / 'state.db'}\nservers: []\n")
    assert main(["-c", str(path), "--env", str(tmp_path / "no.env"), "status"]) == 2
    assert "ошибка конфигурации: alert_min_networks: целое число от 1, получено" in capsys.readouterr().err


def test_default_is_two_and_the_example_says_so():
    assert Config(servers=[]).alert_min_networks == 2
    text = (conftest.FIX.parent.parent / "config.example.yaml").read_text(encoding="utf-8")
    assert re.search(r"^alert_min_networks: 2\s", text, re.M)


# ---------------------------------------------------------------- an alert that is on, a countdown that runs
async def test_weak_failure_lets_the_alert_clear_and_the_message_names_the_network():
    mon, net, notifier, clock, _ = make()
    net.fail, net.gp_fail = {443: {"ru1", "ru2", "ru3", "ru4"}}, {443: {"gp0", "gp1", "gp2"}}
    await rounds(mon, clock, 3)
    assert len(notifier.sent) == 1 and "Блокировка из РФ" in notifier.sent[0]
    net.fail, net.gp_fail = {443: {"ru1"}}, {}
    net.gp_down = True
    await rounds(mon, clock, 3)  # 0, 10 and 20 minutes
    assert len(notifier.sent) == 1
    await rounds(mon, clock, 6)  # from 30 minutes on
    assert len(notifier.sent) == 2
    assert "Восстановлен" in notifier.sent[1] and "простой: 30 мин (было: BLOCKED_RU)" in notifier.sent[1]
    assert "ещё не подключается одна сеть: AS64496" in notifier.sent[1]
    net.fail = {443: {"ru1", "ru2", "ru3", "ru4"}}  # the next real outage is not silent
    await rounds(mon, clock, 3)
    assert len(notifier.sent) == 3 and "Блокировка из РФ" in notifier.sent[2]


async def test_full_recovery_message_has_no_note():
    mon, net, notifier, clock, _ = make()
    net.fail, net.gp_down = {443: {"ru1", "ru2"}}, True
    await rounds(mon, clock, 3)
    net.fail, net.gp_down = {}, False
    await rounds(mon, clock, 4)
    assert len(notifier.sent) == 2 and "Восстановлен" in notifier.sent[1] and "не подключа" not in notifier.sent[1]


async def test_weak_failure_stops_the_countdown():
    mon, net, notifier, clock, _ = make()
    net.gp_down = True
    for failed in ({"ru1", "ru2"}, {"ru1"}, {"ru1", "ru2"}, {"ru1", "ru2"}):  # 0, 10, 20 and 30 minutes
        net.fail = {443: failed}
        await rounds(mon, clock, 1)
    assert notifier.sent == []
    await rounds(mon, clock, 1)  # 40 minutes: 20 in a row from two networks
    assert len(notifier.sent) == 1


async def test_unknown_changes_nothing_during_a_weak_failure():
    mon, net, notifier, clock, _ = make(AMS)
    net.fail, net.gp_down = {443: {"ru1", "ru2"}}, True
    await rounds(mon, clock, 1)
    real = net.check

    async def port_22_without_data(ip, port, priority=None, **kw):
        r = await real(ip, port, priority, **kw)
        if port == 22:
            for n in r.nodes.values():
                n.ok = None
        return r

    net.check, net.fail = port_22_without_data, {443: {"ru1"}}
    await rounds(mon, clock, 1)  # the server is UNKNOWN: port 443 alone does not make it weak
    net.check, net.fail = real, {443: {"ru1", "ru2"}}
    await rounds(mon, clock, 1)
    assert len(notifier.sent) == 1


# ---------------------------------------------------------------- Globalping: the second network may be seen by it alone
async def test_globalping_is_asked_during_a_weak_failure_and_finds_the_second_network():
    mon, net, notifier, clock, _ = make()
    net.fail, net.gp_fail = {443: {"ru1"}}, {443: {"gp2"}}
    net.gp_probes["gp2"] = "AS64496"
    await rounds(mon, clock, 6)
    assert notifier.sent == [] and len(net.gp_calls) == 6
    net.gp_fail = {443: {"gp2", "gp0"}}
    await rounds(mon, clock, 3)
    assert len(notifier.sent) == 1


async def test_second_network_after_a_long_weak_failure_is_checked_by_globalping_at_once():
    mon, net, notifier, clock, _ = make()
    net.fail, net.gp_fail = {443: {"ru1"}}, {443: {"gp2"}}
    net.gp_probes["gp2"] = "AS64496"
    await rounds(mon, clock, 4)
    net.fail, net.gp_fail = {443: {"ru1", "ru2"}}, {}  # Globalping connects: two failed check-host nodes are not a problem
    await rounds(mon, clock, 1)
    assert len(net.gp_calls) == 5 and mon._alert_state("fra-1").bad_since is None


async def test_alert_does_not_clear_while_globalping_sees_a_second_network():
    mon, net, notifier, clock, _ = make()
    net.fail, net.gp_fail = {443: {"ru1"}}, {443: {"gp0"}}
    await rounds(mon, clock, 10)
    assert len(notifier.sent) == 1 and "Частичная" in notifier.sent[0]


async def test_alert_seen_from_two_networks_by_checkhost_spends_no_globalping():
    mon, net, notifier, clock, _ = make()
    net.fail, net.gp_fail = {443: {"ru1", "ru2"}}, {443: {"gp0"}}
    await rounds(mon, clock, 3)
    assert len(notifier.sent) == 1
    calls = len(net.gp_calls)
    await rounds(mon, clock, 5)
    assert len(net.gp_calls) == calls


# ---------------------------------------------------------------- the background run checks one port of several
async def test_background_run_counts_the_saved_networks_of_the_other_ports():
    mon, net, notifier, clock, store = make(AMS)
    net.fail, net.gp_down = {22: {"ru1"}}, True
    await rounds(mon, clock, 2)
    assert mon._alert_state("ams-2").bad_since is None
    mon, net, notifier, clock, _ = make(AMS, store=store, clock=clock)  # after a restart: only the database is left
    net.gp_fail = {443: {"gp0"}}
    await mon.baseline(AMS)
    assert mon._alert_state("ams-2").bad_since == clock.t  # AS64496 on port 22 and AS64498 on port 443


async def test_record_without_networks_does_not_hold_an_alert_back():
    """A database of 0.4.3: the networks of the other port were not recorded."""
    mon, net, _, clock, store = make(AMS)
    net.fail, net.gp_down = {22: {"ru1"}}, True
    await rounds(mon, clock, 2)
    store.db.execute("UPDATE checks SET nodes_json='{\"sources\": {}, \"confirmations\": 0}' WHERE source='combined'")
    net.gp_down = False
    await mon.baseline(AMS)
    assert mon._alert_state("ams-2").bad_since == clock.t
    assert "без тревоги" not in mon.summary_text()


async def test_summary_counts_only_the_last_day_and_only_weak_checks():
    mon, net, _, clock, _ = make(AMS)
    net.gp_down = True
    net.fail = {443: {"ru1"}}
    await rounds(mon, clock, 1)
    clock.t += 86400
    for failed, n in (({443: {"ru1"}}, 2), ({22: {"ru2", "ru3"}}, 1), ({443: {"ru1"}, 22: {"ru2"}}, 3), ({}, 4)):
        net.fail = failed
        await rounds(mon, clock, n)
    assert "без тревоги: ams-2 3/10 (AS64496, AS64497)" in mon.summary_text()


# ---------------------------------------------------------------- the note in status, --once and check
CONFIG = """\
database: {db}
checkhost: {{min_request_gap_seconds: 0, poll_interval_seconds: 0, retries: 0}}
globalping: {{poll_interval_seconds: 0}}
alert_min_networks: {n}
servers:
  - {{name: weak-1, ip: 203.0.113.20, ports: [443]}}
  - {{name: two-2, ip: 203.0.113.30, ports: [443]}}
"""


@pytest.fixture
def apis(monkeypatch, tmp_path):
    """Fixtures with documentation ASNs. 203.0.113.20 fails from one network, 203.0.113.30 from two."""
    real_load, real_quick = conftest.load, cli.quick_config

    def load(rel):
        d = real_load(rel)
        for node, info in (d.get("start") or {}).get("nodes", {}).items():
            info[4] = CH_NODES.get(node.split(".")[0], "AS64510")
        for i, result in enumerate((d.get("final") or {}).get("results", [])):
            result["probe"]["asn"] = 64498 + i
        return d

    monkeypatch.setattr(conftest, "load", load)
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "GLOBALPING_TOKEN", "HEARTBEAT_URL", "RUREACH_CONFIG", "RUREACH_ENV"):
        monkeypatch.delenv(key, raising=False)

    def quick_config(use_globalping, env_file=None):
        cfg = real_quick(use_globalping, env_file)
        cfg.checkhost.min_request_gap_seconds = cfg.checkhost.poll_interval_seconds = cfg.checkhost.retries = 0
        cfg.globalping.poll_interval_seconds = 0
        return cfg

    monkeypatch.setattr(cli, "quick_config", quick_config)

    def config(n=2):
        path = tmp_path / "config.yaml"
        path.write_text(CONFIG.format(db=tmp_path / "state.db", n=n))
        return str(path)

    with respx.mock:
        conftest.mock_apis({
            "203.0.113.20:443": ("partial_ru", "offline_reuse"),
            "203.0.113.30:443": ("partial_ru", "partial_ru"),
            "203.0.113.20:22": ("real_open", "partial_ru"),
        })
        yield config


def test_once_shows_the_note_under_the_server(apis, capsys):
    assert main(["-c", apis(), "--env", "missing.env", "--once"]) == 0
    lines = capsys.readouterr().out.splitlines()
    i = next(i for i, line in enumerate(lines) if line.startswith("weak-1"))
    assert "PARTIAL_RU" in lines[i] and lines[i + 1] == "  weak-1: сбой только из одной сети: AS64497"
    assert sum(NOTE in line for line in lines) == 1 and any(line.startswith("two-2") and "PARTIAL_RU" in line for line in lines)


def test_once_with_value_1_has_no_note(apis, capsys):
    assert main(["-c", apis(1), "--env", "missing.env", "--once"]) == 0
    assert NOTE not in capsys.readouterr().out


def test_quick_check_shows_the_note_and_keeps_the_exit_code(apis, capsys):
    assert main(["check", "203.0.113.20:443", "203.0.113.30:443"]) == 1
    out = capsys.readouterr().out
    assert "\n  203.0.113.20: сбой только из одной сети: AS64497\n" in out and out.count(NOTE) == 1


def test_quick_check_puts_the_ports_of_one_address_together(apis, capsys):
    assert main(["check", "203.0.113.20:443", "203.0.113.20:22"]) == 1
    out = capsys.readouterr().out
    assert out.count("PARTIAL_RU ") >= 2 and NOTE not in out  # AS64497 on 443 and AS64499 on 22


def test_check_name_shows_the_note(apis, capsys):
    assert main(["-c", apis(), "--env", "missing.env", "check", "weak-1"]) == 1
    assert "  weak-1: сбой только из одной сети: AS64497" in capsys.readouterr().out


async def test_status_shows_the_note(tmp_path, capsys):
    store = Store(tmp_path / "state.db")
    path = tmp_path / "config.yaml"
    path.write_text(f"database: {tmp_path / 'state.db'}\nservers:\n  - {{name: ams-2, ip: 198.51.100.20, ports: [443, 22]}}\n")
    mon, net, _, clock, _ = make(AMS, store=store)
    net.gp_down = True

    def status() -> str:
        assert main(["-c", str(path), "--env", str(tmp_path / "no.env"), "status"]) == 0
        return next(line for line in capsys.readouterr().out.splitlines() if line.startswith("ams-2"))

    net.fail = {443: {"ru1"}}
    await rounds(mon, clock, 2)
    assert status().endswith("443:PARTIAL_RU 22:OK  сбой только из одной сети: AS64496")
    store.db.execute("UPDATE checks SET nodes_json='{}' WHERE source='combined' AND port=22")  # a record of 0.4.3
    assert NOTE not in status()  # what failed on port 22 is not known
    net.fail = {443: {"ru1"}, 22: {"ru2"}}
    await rounds(mon, clock, 1)
    assert NOTE not in status()
    net.fail = {}
    await rounds(mon, clock, 1)
    assert NOTE not in status()
