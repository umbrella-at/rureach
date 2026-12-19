"""Check source interface."""
from __future__ import annotations

import random
from typing import Any, Protocol, runtime_checkable

from .. import __version__
from ..models import SourceResult

USER_AGENT = f"rureach/{__version__} (+https://github.com/umbrella-at/rureach)"


@runtime_checkable
class Source(Protocol):
    """Source: checks TCP reachability of ip:port from a set of nodes.

    check() never raises because of problems in the source itself:
    it returns SourceResult(available=False, error=...), which is classified
    as UNKNOWN. Nodes in SourceResult.nodes: {node_id: NodeResult(ok, error, rtt, country, ...)}.
    """

    name: str

    async def check(self, ip: str, port: int, **opts: Any) -> SourceResult: ...

    async def aclose(self) -> None: ...


class SourceError(Exception):
    """The source could not produce a result (network, rate limit, 5xx). Becomes UNKNOWN."""


def backoff_delay(attempt: int, base: float, cap: float = 120.0) -> float:
    """Exponential delay with jitter: base, 2*base, 4*base... (+-20%)."""
    d = min(cap, base * (2**attempt))
    return d * random.uniform(0.8, 1.2)
