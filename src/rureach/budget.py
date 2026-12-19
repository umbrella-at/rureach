"""Sliding hourly budget of Globalping tests.

Each probe in a measurement = 1 test. Priorities spend the budget up to their share:
baseline (background) is cut off first, then fallback; confirm (on-demand
confirmation) may use up the budget completely.
"""
from __future__ import annotations

import math
import time
from collections.abc import Callable

from .storage import Store

WINDOW = 3600.0
PRIORITIES = ("confirm", "fallback", "baseline", "manual")


class Budget:
    def __init__(
        self,
        store: Store,
        per_hour: int,
        shares: dict[str, float],
        clock: Callable[[], float] = time.time,
    ):
        self.store = store
        self.per_hour = per_hour
        self.shares = shares
        self.clock = clock

    def spent(self) -> int:
        return self.store.spent_since(self.clock() - WINDOW)

    def remaining(self) -> int:
        return max(0, self.per_hour - self.spent())

    def cap(self, priority: str) -> int:
        # manual (CLI check) is treated as confirm
        share = self.shares.get(priority, self.shares.get("confirm", 1.0))
        return math.floor(self.per_hour * min(1.0, max(0.0, share)))

    def allow(self, priority: str, cost: int) -> bool:
        return self.spent() + cost <= self.cap(priority)

    def record(self, tests: int, priority: str, measurement_id: str | None) -> None:
        if tests > 0:
            self.store.add_spend(tests, priority, measurement_id, ts=self.clock())

    def breakdown(self) -> dict[str, int]:
        return self.store.spend_breakdown(self.clock() - WINDOW)
