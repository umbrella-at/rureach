"""Result classification: per source, combining sources, aggregating ports.

Per-source rules (nodes with ok=None are excluded beforehand):
  UNKNOWN     source unavailable, or fewer than min_ru Russian nodes, or fewer than min_control control nodes
  OK          all Russian nodes succeeded
  DOWN        all control nodes failed (and not all Russian nodes succeeded)
  BLOCKED_RU  all Russian nodes failed, at least one control node succeeded
  PARTIAL_RU  some Russian nodes failed, at least one control node succeeded

Timeout and refused from Russia both count as a failure: TSPU can either drop packets or send RST.

A check-host node that sent no answer within 30 s (error_kind=node_timeout) counts as
a failure for Russian nodes, but as missing data for control nodes: otherwise a hang
of check-host itself would look like DOWN. If ALL Russian nodes are silent and none
of them reported a real connection error, the result is UNKNOWN.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from .models import FOREIGN_CLOSED, SEVERITY, NodeResult, SourceResult, Status

NODE_TIMEOUT = "node_timeout"


@dataclass
class Verdict:
    source: str
    status: Status
    reason: str
    ru_ok: list[NodeResult] = field(default_factory=list)
    ru_fail: list[NodeResult] = field(default_factory=list)
    ctrl_ok: list[NodeResult] = field(default_factory=list)
    ctrl_fail: list[NodeResult] = field(default_factory=list)
    excluded: list[NodeResult] = field(default_factory=list)
    result: SourceResult | None = None


def classify_source(result: SourceResult, min_ru: int = 1, min_control: int = 1) -> Verdict:
    if not result.available:
        # a target the source cannot check (unsupported) is not the source being down
        reason = (result.error or "") if result.unsupported else f"источник недоступен: {result.error}"
        return Verdict(result.source, Status.UNKNOWN, reason, result=result)

    v = Verdict(result.source, Status.UNKNOWN, "", result=result)
    for node in result.nodes.values():
        if node.ok is None:
            v.excluded.append(node)
        elif node.is_ru:
            (v.ru_ok if node.ok else v.ru_fail).append(node)
        elif node.error_kind == NODE_TIMEOUT:
            v.excluded.append(node)
        else:
            (v.ctrl_ok if node.ok else v.ctrl_fail).append(node)

    ru_total = len(v.ru_ok) + len(v.ru_fail)
    ctrl_total = len(v.ctrl_ok) + len(v.ctrl_fail)

    if v.ru_fail and not v.ru_ok and all(n.error_kind == NODE_TIMEOUT for n in v.ru_fail):
        # Not a single Russian node reported even an error: the nodes themselves are at fault, not the target.
        v.reason = "РФ-узлы не прислали результат"
        return v
    if ru_total < min_ru:
        v.reason = f"РФ-узлов с результатом {ru_total} < {min_ru}"
        return v
    if not v.ru_fail:
        v.status, v.reason = Status.OK, f"РФ {len(v.ru_ok)}/{ru_total} успешно"
        return v
    if ctrl_total < min_control:
        v.reason = f"контрольных узлов с результатом {ctrl_total} < {min_control}"
        return v
    if not v.ctrl_ok:
        v.status, v.reason = Status.DOWN, f"контрольные 0/{ctrl_total} успешно"
    elif not v.ru_ok:
        v.status, v.reason = Status.BLOCKED_RU, f"РФ 0/{ru_total}, контрольные {len(v.ctrl_ok)}/{ctrl_total}"
    else:
        v.status = Status.PARTIAL_RU
        v.reason = f"РФ {len(v.ru_ok)}/{ru_total}, контрольные {len(v.ctrl_ok)}/{ctrl_total}"
    return v


FOREIGN_ONLY = "~"  # prefix of a network whose failed probes reach nothing abroad (allow-lists)


def _network(node: NodeResult, v: Verdict) -> str:
    """The ASN of a node. A node without a known ASN is a network of its own, so that no alert is lost.

    Globalping probe ids are only unique within one measurement, hence the port.
    """
    m = re.fullmatch(r"\s*(?:AS)?(\d+)\s*", node.asn or "", re.IGNORECASE)
    if m and int(m.group(1)):
        return f"AS{int(m.group(1))}"
    if v.source == "globalping" and v.result:
        return f"?{node.node_id.split(':')[0]}@{v.result.port}"
    return f"?{node.node_id.split('.')[0]}"


def failed_networks(verdicts: Iterable[Verdict]) -> list[str]:
    """Networks of the Russian nodes and probes that failed: "AS64496", or "?ru9" when the ASN is not known.

    Everything the verdict counts as a failure is listed, a silent check-host node too.
    As in combine, a source without a verdict takes no part.
    "~AS64496": every failed probe of this network reaches nothing abroad (foreign_closed). It says nothing about
    this very server, so is_weak does not count it, but the network is recorded and shown.
    """
    failed = [(_network(n, v), n) for v in verdicts if v.status is not Status.UNKNOWN for n in v.ru_fail]
    direct = {net for net, n in failed if n.error_kind != FOREIGN_CLOSED}
    return sorted(net if net in direct else FOREIGN_ONLY + net for net in {net for net, _ in failed})


def merge_networks(networks: Iterable[str]) -> list[str]:
    """Networks of several ports or checks as one list. With the mark on one port and without it on another a network counts."""
    found = set(networks)
    return sorted(n for n in found if not (n.startswith(FOREIGN_ONLY) and n[1:] in found))


def counted_networks(networks: Iterable[str]) -> set[str]:
    return {n for n in networks if not n.startswith(FOREIGN_ONLY)}


def is_weak(observed: Status, networks: Iterable[str] | None, min_networks: int) -> bool:
    """A weak PARTIAL_RU: nodes of fewer than min_networks networks failed. It raises no alert.

    networks=None: they are not known (a record made before 0.5.0), so the alert must not be held back.
    min_networks=1 switches the rule off: even a failure with no counted network raises an alert.
    """
    return (
        observed is Status.PARTIAL_RU and networks is not None and min_networks > 1
        and len(counted_networks(networks)) < min_networks
    )


def weak_networks(statuses: Iterable[Status], networks: Iterable[str], min_networks: int) -> list[str]:
    """For showing the result of one check of a server: its failed networks if the check is a weak PARTIAL_RU, else [].

    Ports without data are left out: the class next to the note is that of the ports that have it.
    """
    found = merge_networks(networks)
    return found if is_weak(worst([s for s in statuses if s is not Status.UNKNOWN]), found, min_networks) else []


@dataclass
class Combined:
    status: Status
    verdicts: list[Verdict]
    # how many sources independently reported BLOCKED_RU
    confirmations: int = 0
    reason: str = ""

    def verdict(self, source: str) -> Verdict | None:
        return next((v for v in self.verdicts if v.source == source), None)

    @property
    def failed_networks(self) -> list[str]:
        return failed_networks(self.verdicts)


def combine(verdicts: list[Verdict]) -> Combined:
    """Combine the statuses of several sources into one.

    1. UNKNOWN sources do not take part. No known source at all - UNKNOWN.
    2. All known sources DOWN - DOWN (control nodes fail for everyone).
    3. A DOWN source is ignored when another source has working control nodes:
       its control nodes contradict the others.
    4. Of the remaining {OK, PARTIAL_RU, BLOCKED_RU}:
         all OK                       -> OK
         all BLOCKED_RU               -> BLOCKED_RU (confirmations = number of sources)
         BLOCKED_RU + OK/PARTIAL_RU   -> SPLIT_RU (reachable from some Russian networks)
         PARTIAL_RU + OK/PARTIAL_RU   -> PARTIAL_RU
       Exception: PARTIAL_RU with OK from Globalping -> OK. A failure of a single check-host node
       while Globalping probes work is not treated as a problem.
    """
    known = [v for v in verdicts if v.status is not Status.UNKNOWN]
    if not known:
        return Combined(Status.UNKNOWN, verdicts, reason="нет данных ни от одного источника")
    if all(v.status is Status.DOWN for v in known):
        return Combined(Status.DOWN, verdicts, reason=f"DOWN по {len(known)} ист.")

    rest = [v for v in known if v.status is not Status.DOWN]
    statuses = {v.status for v in rest}
    blocked = sum(1 for v in rest if v.status is Status.BLOCKED_RU)

    if statuses == {Status.OK}:
        return Combined(Status.OK, verdicts, reason="OK")
    if statuses == {Status.BLOCKED_RU}:
        return Combined(Status.BLOCKED_RU, verdicts, confirmations=blocked, reason=f"BLOCKED_RU по {blocked} ист.")
    if Status.BLOCKED_RU in statuses:
        return Combined(Status.SPLIT_RU, verdicts, confirmations=blocked, reason="источники расходятся")
    if any(v.source == "globalping" and v.status is Status.OK for v in rest):
        return Combined(Status.OK, verdicts, reason="PARTIAL_RU не подтверждён Globalping")
    return Combined(Status.PARTIAL_RU, verdicts, reason="часть РФ-узлов с ошибкой")


def aggregate_ports(port_statuses: dict[int, Status]) -> Status:
    """Server state = the worst of its ports.

    If some port has no data (UNKNOWN), the server cannot be claimed OK:
    the result is then UNKNOWN, unless a known port is already DOWN or BLOCKED_RU.
    """
    if not port_statuses:
        return Status.UNKNOWN
    known = [s for s in port_statuses.values() if s is not Status.UNKNOWN]
    if not known:
        return Status.UNKNOWN
    worst = max(known, key=SEVERITY.__getitem__)
    if len(known) < len(port_statuses) and SEVERITY[worst] < SEVERITY[Status.BLOCKED_RU]:
        return Status.UNKNOWN
    return worst


def worst(statuses: list[Status]) -> Status:
    return max(statuses, key=SEVERITY.__getitem__) if statuses else Status.UNKNOWN
