"""Single-source classification on check-host and Globalping fixtures."""
import pytest
from conftest import ch_result, gp_result

from rureach.classifier import aggregate_ports, classify_source
from rureach.models import SourceResult, Status


def ch(name, **kw):
    return classify_source(ch_result(name, **kw), min_ru=2, min_control=1)


def gp(name):
    return classify_source(gp_result(name), min_ru=2, min_control=1)


# ---------------------------------------------------------------- check-host
def test_real_open_is_ok():
    v = ch("real_open")
    assert v.status is Status.OK
    assert len(v.ru_ok) == 3 and len(v.ctrl_ok) == 3


def test_real_closed_port_is_down():
    # refused/timeout both from Russia and from control nodes -> not a block but unavailability
    v = ch("real_closed")
    assert v.status is Status.DOWN
    errors = {n.error for n in v.ru_fail + v.ctrl_fail}
    assert errors == {"Connection refused", "Connection timed out"}


def test_real_nonexistent_is_down():
    v = ch("real_nonexistent")
    assert v.status is Status.DOWN
    assert any(n.error == "Network is unreachable" for n in v.ctrl_fail)


def test_blocked_timeout():
    assert ch("blocked_ru_timeout").status is Status.BLOCKED_RU


def test_blocked_mixed_refused_and_timeout():
    # TSPU can both drop and send RST: either one with control nodes reachable is a block
    v = ch("blocked_ru_mixed")
    assert v.status is Status.BLOCKED_RU
    assert {n.error for n in v.ru_fail} == {"Connection timed out", "Connection refused"}


def test_partial():
    v = ch("partial_ru")
    assert v.status is Status.PARTIAL_RU
    assert len(v.ru_ok) == 2 and len(v.ru_fail) == 1


def test_null_nodes_not_ready_are_skipped_before_final():
    # first real_closed snapshot: some nodes are null (still measuring)
    r = ch_result("real_closed", snapshot=0, final=False)
    assert "ru1.node.check-host.net" not in r.nodes
    assert r.nodes["ru2.node.check-host.net"].error == "Connection refused"


def test_null_node_at_deadline_counts_as_ru_error():
    # one Russian node never answered, the rest timed out -> still a block
    r = ch_result("slow_node")
    n = r.nodes["ru2.node.check-host.net"]
    assert n.ok is False and n.error_kind == "node_timeout"
    assert classify_source(r, min_ru=2).status is Status.BLOCKED_RU


def test_all_ru_nodes_silent_is_unknown():
    # no Russian node sent even an error: a check-host problem, not the target's
    assert ch("ru_silent").status is Status.UNKNOWN


def test_silent_controls_are_not_down():
    r = ch_result("real_closed")
    for n in r.nodes.values():
        if not n.is_ru:
            n.ok, n.error, n.error_kind = False, "узел не прислал результат", "node_timeout"
    v = classify_source(r, min_ru=2)
    assert v.status is Status.UNKNOWN  # no control data -> not DOWN


def test_source_unavailable_is_unknown():
    r = SourceResult.unavailable("checkhost", "198.51.100.4", 443, "limit_exceeded")
    assert classify_source(r).status is Status.UNKNOWN


def test_ru_ok_even_if_controls_fail_is_ok():
    r = ch_result("real_open")
    for n in r.nodes.values():
        if not n.is_ru:
            n.ok, n.error = False, "Connection timed out"
    assert classify_source(r).status is Status.OK


# ---------------------------------------------------------------- Globalping
def test_gp_real_open_ok():
    v = gp("real_open")
    assert v.status is Status.OK
    assert len(v.ru_ok) == 3 and len(v.ctrl_ok) == 2
    assert all(n.rtt for n in v.ru_ok)


def test_gp_real_closed_rcv0_is_failure():
    v = gp("real_closed")
    assert v.status is Status.DOWN
    assert all(n.ok is False for n in v.ru_fail + v.ctrl_fail)
    assert v.ru_fail[0].error == "нет ответа (0/3)"


def test_gp_blocked():
    assert gp("blocked_ru").status is Status.BLOCKED_RU


def test_gp_partial():
    assert gp("partial_ru").status is Status.PARTIAL_RU


def test_gp_offline_excluded_then_too_few_ru():
    v = gp("offline_reuse")
    assert len(v.excluded) == 2 and all(n.error_kind == "offline" for n in v.excluded)
    assert v.status is Status.UNKNOWN  # 1 Russian probe left < 2


def test_gp_failed_excluded_not_counted_as_failure():
    v = gp("failed_mixed")
    assert [n.error_kind for n in v.excluded] == ["failed"]
    assert len(v.ru_fail) == 2
    assert v.status is Status.BLOCKED_RU


def test_gp_no_control_is_unknown():
    assert gp("no_control").status is Status.UNKNOWN


def test_gp_in_progress_excluded():
    v = gp("in_progress")
    assert [n.error_kind for n in v.excluded] == ["in-progress"]
    assert v.status is Status.OK


def test_gp_real_nxdomain_failed_all_excluded():
    v = gp("real_nxdomain")
    assert v.status is Status.UNKNOWN
    assert all(n.ok is None for n in v.excluded) and len(v.excluded) == 5


# ---------------------------------------------------------------- port aggregation
@pytest.mark.parametrize(
    "ports,expected",
    [
        ({22: Status.OK, 443: Status.OK}, Status.OK),
        ({22: Status.OK, 443: Status.BLOCKED_RU}, Status.BLOCKED_RU),
        ({22: Status.PARTIAL_RU, 443: Status.DOWN}, Status.DOWN),
        ({22: Status.SPLIT_RU, 443: Status.PARTIAL_RU}, Status.SPLIT_RU),
        ({22: Status.OK, 443: Status.UNKNOWN}, Status.UNKNOWN),
        ({22: Status.PARTIAL_RU, 443: Status.UNKNOWN}, Status.UNKNOWN),
        ({22: Status.BLOCKED_RU, 443: Status.UNKNOWN}, Status.BLOCKED_RU),
        ({22: Status.UNKNOWN}, Status.UNKNOWN),
        ({}, Status.UNKNOWN),
    ],
)
def test_aggregate_ports(ports, expected):
    assert aggregate_ports(ports) is expected


# ---------------------------------------------------------------- powered-off server
def test_real_dead_server_is_down_not_blocked():
    # server is powered off at measurement time -> timeout from everywhere
    v1, v2 = ch("real_dead_server"), gp("real_dead_server")
    assert v1.status is Status.DOWN and v2.status is Status.DOWN
    assert {n.error for n in v1.ru_fail + v1.ctrl_fail} == {"Connection timed out"}
    assert gp("real_reuse_dead_server").status is Status.DOWN
