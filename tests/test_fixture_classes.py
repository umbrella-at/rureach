"""Every state class on recorded source answers: per source, then two sources combined.

Expected classes are string literals taken from the README tables, not from the code under test.
No network: answers come from tests/fixtures.
"""
import socket

import pytest
from conftest import ch_result, gp_result

from rureach.classifier import classify_source, combine


def ch(name):
    # min_ru/min_control as in the default config (checkhost.min_ru_nodes, min_control_nodes)
    return classify_source(ch_result(name), min_ru=2, min_control=1)


def gp(name):
    # min_ru/min_control as in the default config (globalping.min_ru_probes, min_control_probes)
    return classify_source(gp_result(name), min_ru=2, min_control=1)


@pytest.mark.parametrize(
    "fixture,expected",
    [
        ("real_open", "OK"),  # every RU node connects
        ("blocked_ru_timeout", "BLOCKED_RU"),  # every RU node times out, controls connect
        ("blocked_ru_mixed", "BLOCKED_RU"),  # refused and timeout from Russia count the same
        ("partial_ru", "PARTIAL_RU"),  # one RU node fails, controls connect
        ("real_closed", "DOWN"),  # controls fail too
        ("real_dead_server", "DOWN"),
        ("real_nonexistent", "DOWN"),
        ("ru_silent", "UNKNOWN"),  # RU nodes sent no result at all
    ],
)
def test_checkhost_class(fixture, expected):
    assert ch(fixture).status.value == expected


@pytest.mark.parametrize(
    "fixture,expected",
    [
        ("real_open", "OK"),
        ("blocked_ru", "BLOCKED_RU"),
        ("failed_mixed", "BLOCKED_RU"),  # a failed probe is excluded, not counted as a failure
        ("partial_ru", "PARTIAL_RU"),
        ("real_closed", "DOWN"),
        ("down", "DOWN"),
        ("real_dead_server", "DOWN"),
        ("offline_reuse", "UNKNOWN"),  # one RU probe left after excluding offline ones
        ("no_control", "UNKNOWN"),  # no control probe with a result
        ("real_nxdomain", "UNKNOWN"),  # every probe failed
    ],
)
def test_globalping_class(fixture, expected):
    assert gp(fixture).status.value == expected


def test_source_unavailable_is_unknown():
    from rureach.models import SourceResult

    r = SourceResult.unavailable("globalping", "198.51.100.11", 443, "rate limit (429)")
    assert classify_source(r).status.value == "UNKNOWN"


@pytest.mark.parametrize(
    "ch_fixture,gp_fixture,expected,confirmations",
    [
        ("real_open", "real_open", "OK", 0),
        ("blocked_ru_timeout", "blocked_ru", "BLOCKED_RU", 2),  # both sources see the block
        ("blocked_ru_timeout", "offline_reuse", "BLOCKED_RU", 1),  # Globalping UNKNOWN: one source
        ("ru_silent", "blocked_ru", "BLOCKED_RU", 1),  # check-host UNKNOWN: one source
        ("blocked_ru_mixed", "real_open", "SPLIT_RU", 1),  # blocked for some RU networks only
        ("blocked_ru_timeout", "partial_ru", "SPLIT_RU", 1),
        ("partial_ru", "partial_ru", "PARTIAL_RU", 0),
        ("real_open", "partial_ru", "PARTIAL_RU", 0),
        ("partial_ru", "real_open", "OK", 0),  # one check-host node failing, Globalping fine: not a problem
        ("real_closed", "down", "DOWN", 0),
        ("real_dead_server", "real_dead_server", "DOWN", 0),
        ("ru_silent", "real_dead_server", "DOWN", 0),
        ("real_closed", "real_open", "OK", 0),  # DOWN dropped: the other source's controls connect
        ("ru_silent", "no_control", "UNKNOWN", 0),
    ],
)
def test_two_sources_combined(ch_fixture, gp_fixture, expected, confirmations):
    c = combine([ch(ch_fixture), gp(gp_fixture)])
    assert (c.status.value, c.confirmations) == (expected, confirmations)


def test_tests_cannot_reach_the_network():
    with pytest.raises(RuntimeError, match="network access in tests"):
        socket.create_connection(("192.0.2.1", 443), timeout=1)
