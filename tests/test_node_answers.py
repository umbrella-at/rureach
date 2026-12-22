"""check-host answers where the node itself failed, and answers of an unknown shape (synthetic, RFC 5737 addresses)."""
import logging

import pytest

from rureach.classifier import classify_source
from rureach.models import SourceResult, Status
from rureach.sources import checkhost
from rureach.sources.checkhost import parse_result

OPEN = [{"address": "203.0.113.10", "time": 0.02}]
TIMED_OUT = [{"error": "Connection timed out"}]
NODE_FAILED = [None, {"message": "Connect timeout"}]


@pytest.fixture(autouse=True)
def fresh_shapes(monkeypatch):
    monkeypatch.setattr(checkhost, "_warned_shapes", set())


def verdict(ru: list, control: list):
    raw = {f"ru{i}.node.check-host.net": v for i, v in enumerate(ru, 1)}
    raw |= {f"de{i}.node.check-host.net": v for i, v in enumerate(control, 1)}
    info = {n: {"country": n[:2]} for n in raw}
    nodes = parse_result(raw, list(raw), info, final=True)
    return classify_source(SourceResult("checkhost", "203.0.113.10", 443, nodes=nodes), min_ru=2, min_control=1)


@pytest.mark.parametrize("text", ["Connect timeout", "Connection refused", "Premature connection close", "SSL connect attempt failed\n"])
def test_node_failure_is_not_a_result(text, caplog):
    r = parse_result({"ru1.x": [None, {"message": text}]}, ["ru1.x"], {"ru1.x": {"country": "ru"}}, final=True)["ru1.x"]
    assert r.ok is None and r.error_kind == "node_failed"
    assert r.error == f"сбой узла check-host: {text.strip()}"
    assert caplog.records == []  # a known shape: nothing to warn about


@pytest.mark.parametrize(
    ("ru", "control", "status"),
    [
        ([NODE_FAILED] * 5, [OPEN], Status.UNKNOWN),  # nobody checked the target: not a block
        ([NODE_FAILED] * 3 + [OPEN] * 2, [OPEN], Status.OK),
        ([NODE_FAILED] + [OPEN] * 4, [OPEN], Status.OK),
        ([NODE_FAILED] * 4 + [OPEN], [OPEN], Status.UNKNOWN),  # one node is below min_ru_nodes
        ([NODE_FAILED] * 3 + [TIMED_OUT] * 2, [OPEN], Status.BLOCKED_RU),  # the nodes that did check it all failed
        ([NODE_FAILED] + [TIMED_OUT] + [OPEN] * 3, [OPEN], Status.PARTIAL_RU),
        ([TIMED_OUT] * 5, [NODE_FAILED], Status.UNKNOWN),  # a failed control node does not make it DOWN
        ([TIMED_OUT] * 5, [NODE_FAILED, OPEN], Status.BLOCKED_RU),
        ([TIMED_OUT] * 5, [OPEN], Status.BLOCKED_RU),
    ],
)
def test_verdict_counts_only_nodes_that_checked(ru, control, status):
    assert verdict(ru, control).status is status


def test_unknown_shape_warns_once_and_hides_the_target(caplog):
    odd = [{"address": "203.0.113.10", "state": "203.0.113.10:443"}]
    other = {"203.0.113.10": 1}
    with caplog.at_level(logging.WARNING):
        for value in (odd, odd, other, odd, other):
            r = parse_result({"ru1.x": value}, ["ru1.x"], {}, final=True)["ru1.x"]
            assert r.ok is None and r.error_kind is None
    texts = [r.getMessage() for r in caplog.records]
    assert len(texts) == 2
    assert "[{address: str, state: str}]" in texts[0] and "{?: int}" in texts[1]
    assert not any("203.0.113" in t for t in texts)


@pytest.mark.parametrize("value", [[None, {"message": ""}], [None, "Connect timeout"], [None], [], [{"message": "x"}], "text", 5])
def test_near_misses_are_unknown_shapes(value, caplog):
    with caplog.at_level(logging.WARNING):
        r = parse_result({"ru1.x": value}, ["ru1.x"], {}, final=True)["ru1.x"]
    assert r.ok is None and r.error_kind is None and len(caplog.records) == 1
