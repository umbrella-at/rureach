"""Shared types: state classes, node result, source result."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Status(str, Enum):  # noqa: UP042 - values are stored and compared as plain strings; StrEnum not needed
    OK = "OK"
    UNKNOWN = "UNKNOWN"
    PARTIAL_RU = "PARTIAL_RU"
    SPLIT_RU = "SPLIT_RU"
    BLOCKED_RU = "BLOCKED_RU"
    DOWN = "DOWN"

    def __str__(self) -> str:  # so that f-strings show "BLOCKED_RU", not "Status.BLOCKED_RU"
        return self.value


# Higher is worse. Used for "the worst of the ports".
SEVERITY = {
    Status.OK: 0,
    Status.UNKNOWN: 1,
    Status.PARTIAL_RU: 2,
    Status.SPLIT_RU: 3,
    Status.BLOCKED_RU: 4,
    Status.DOWN: 5,
}

RU = "ru"
# error_kind of a Russian probe that reaches nothing abroad but reaches Russian targets: looks like allow-lists
FOREIGN_CLOSED = "foreign_closed"


@dataclass
class NodeResult:
    """Result of a single node/probe.

    ok: True - connection established, False - connection error,
        None - result undetermined (probe offline/failed, did not finish the test);
        the classifier excludes such nodes from the count.
    """

    node_id: str
    ok: bool | None
    country: str  # lowercase ISO code: "ru", "de"...
    error: str | None = None
    rtt: float | None = None  # ms
    city: str | None = None
    asn: str | None = None  # "AS12345"
    network: str | None = None
    tags: list[str] = field(default_factory=list)
    # node_timeout: the check-host node sent no answer within the allotted time
    error_kind: str | None = None

    @property
    def is_ru(self) -> bool:
        return self.country.lower() == RU

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "error": self.error,
            "rtt": self.rtt,
            "country": self.country,
            "city": self.city,
            "asn": self.asn,
            "network": self.network,
            "tags": self.tags,
            "error_kind": self.error_kind,
        }

    @classmethod
    def from_dict(cls, node_id: str, d: dict[str, Any]) -> NodeResult:
        return cls(
            node_id=node_id,
            ok=d.get("ok"),
            country=d.get("country") or "",
            error=d.get("error"),
            rtt=d.get("rtt"),
            city=d.get("city"),
            asn=d.get("asn"),
            network=d.get("network"),
            tags=list(d.get("tags") or []),
            error_kind=d.get("error_kind"),
        )


@dataclass
class SourceResult:
    """A source's response to check(ip, port).

    available=False means the source itself returned no data (API unavailable,
    rate limit, budget exhausted). This is UNKNOWN, not an alert.
    unsupported=True: the source cannot check such a target at all (check-host and IPv6),
    which says nothing about the source being down.
    """

    source: str
    ip: str
    port: int
    nodes: dict[str, NodeResult] = field(default_factory=dict)
    available: bool = True
    error: str | None = None
    link: str | None = None
    measurement_id: str | None = None
    tests_spent: int = 0
    raw: Any = None
    started_at: float = 0.0
    unsupported: bool = False

    def nodes_dict(self) -> dict[str, dict[str, Any]]:
        """The shape from the Source interface: {node_id: {ok, error, rtt, country, ...}}."""
        return {nid: n.to_dict() for nid, n in self.nodes.items()}

    @classmethod
    def unavailable(cls, source: str, ip: str, port: int, error: str, **kw: Any) -> SourceResult:
        return cls(source=source, ip=ip, port=port, available=False, error=error, **kw)
