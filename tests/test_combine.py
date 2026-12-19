"""Combining two sources: all 25 combinations of OK/BLOCKED_RU/PARTIAL_RU/UNKNOWN/DOWN."""
import itertools

import pytest
from conftest import ch_result, gp_result

from rureach.classifier import Verdict, classify_source, combine
from rureach.models import Status

S = Status
OK, BL, PA, UN, DN, SP = S.OK, S.BLOCKED_RU, S.PARTIAL_RU, S.UNKNOWN, S.DOWN, S.SPLIT_RU

# (check-host, Globalping) -> (result, number of sources that confirmed the block)
TABLE = {
    (UN, UN): (UN, 0),
    (UN, OK): (OK, 0),
    (UN, BL): (BL, 1),
    (UN, PA): (PA, 0),
    (UN, DN): (DN, 0),
    (OK, OK): (OK, 0),
    (OK, BL): (SP, 1),
    (OK, PA): (PA, 0),
    (OK, DN): (OK, 0),  # check-host control nodes get through -> the other source's DOWN is ignored
    (BL, BL): (BL, 2),
    (BL, PA): (SP, 1),
    (BL, DN): (BL, 1),
    (PA, OK): (OK, 0),  # Globalping did not confirm the failure of some check-host nodes
    (PA, PA): (PA, 0),
    (PA, DN): (PA, 0),
    (DN, DN): (DN, 0),
}


def expected(a, b):
    return TABLE.get((a, b)) or TABLE[(b, a)]


@pytest.mark.parametrize("a,b", list(itertools.product([OK, BL, PA, UN, DN], repeat=2)))
def test_combine_matrix(a, b):
    c = combine([Verdict("checkhost", a, ""), Verdict("globalping", b, "")])
    exp_status, exp_conf = expected(a, b)
    assert c.status is exp_status, (a, b)
    assert c.confirmations == exp_conf, (a, b)


def test_single_source():
    assert combine([Verdict("checkhost", BL, "")]).confirmations == 1
    assert combine([Verdict("checkhost", DN, "")]).status is DN
    assert combine([]).status is UN


def test_three_sources():
    # combine() takes any number of sources
    c = combine([Verdict("checkhost", BL, ""), Verdict("globalping", BL, ""), Verdict("third", BL, "")])
    assert c.status is BL and c.confirmations == 3
    c = combine([Verdict("checkhost", BL, ""), Verdict("globalping", BL, ""), Verdict("third", OK, "")])
    assert c.status is SP


def test_on_fixtures_both_blocked():
    v1 = classify_source(ch_result("blocked_ru_timeout"), min_ru=2)
    v2 = classify_source(gp_result("blocked_ru"), min_ru=2)
    c = combine([v1, v2])
    assert c.status is BL and c.confirmations == 2


def test_on_fixtures_split():
    v1 = classify_source(ch_result("blocked_ru_mixed"), min_ru=2)
    v2 = classify_source(gp_result("real_open"), min_ru=2)
    c = combine([v1, v2])
    assert c.status is SP


def test_on_fixtures_gp_unknown_offline():
    v1 = classify_source(ch_result("blocked_ru_timeout"), min_ru=2)
    v2 = classify_source(gp_result("offline_reuse"), min_ru=2)
    c = combine([v1, v2])
    assert c.status is BL and c.confirmations == 1


def test_on_fixtures_dead_server():
    v1 = classify_source(ch_result("real_dead_server"), min_ru=2)
    v2 = classify_source(gp_result("real_dead_server"), min_ru=2)
    assert combine([v1, v2]).status is DN
