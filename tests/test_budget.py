"""Globalping budget: sliding window and the order in which priorities are cut off."""
import httpx
import pytest
import respx
from conftest import load

from rureach.budget import Budget
from rureach.config import GlobalpingConfig
from rureach.sources.globalping import GlobalpingSource
from rureach.storage import Store

SHARES = {"baseline": 0.5, "fallback": 0.85, "confirm": 1.0}


class Clock:
    def __init__(self, t=100_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def budget():
    clock = Clock()
    b = Budget(Store(":memory:"), per_hour=220, shares=SHARES, clock=clock)
    b.clock_obj = clock
    return b


def test_caps(budget):
    assert budget.cap("baseline") == 110
    assert budget.cap("fallback") == 187
    assert budget.cap("confirm") == 220
    assert budget.cap("manual") == 220


def test_baseline_disabled_first_then_fallback_confirm_last(budget):
    budget.record(105, "baseline", "m1")
    assert budget.allow("baseline", 5)  # 110 <= 110
    budget.record(5, "baseline", "m2")
    assert not budget.allow("baseline", 5)  # baseline is cut off first
    assert budget.allow("fallback", 5) and budget.allow("confirm", 5)

    budget.record(75, "fallback", "m3")  # 185
    assert not budget.allow("fallback", 5)  # 190 > 187
    assert budget.allow("confirm", 5)

    budget.record(30, "confirm", "m4")  # 215
    assert budget.allow("confirm", 5)  # 220 <= 220
    budget.record(5, "confirm", "m5")
    assert not budget.allow("confirm", 5)
    assert budget.remaining() == 0


def test_sliding_window(budget):
    budget.record(200, "confirm", "old")
    assert not budget.allow("baseline", 5)
    budget.clock_obj.t += 3601
    assert budget.spent() == 0 and budget.allow("baseline", 5)


def test_breakdown(budget):
    budget.record(5, "baseline", "a")
    budget.record(10, "confirm", "b")
    assert budget.breakdown() == {"baseline": 5, "confirm": 10}


def test_auto_budget_by_token():
    # half of the free API limit: 250 tests/h without a token, 500 with one
    assert GlobalpingConfig().effective_budget() == 125
    assert GlobalpingConfig(token="x").effective_budget() == 250
    assert GlobalpingConfig(token="x", budget_per_hour=100).effective_budget() == 100


# ---- through the source: the budget actually stops API requests
async def _nosleep(_):
    return None


@respx.mock
async def test_source_skips_api_when_budget_exhausted(budget):
    route = respx.post("https://api.globalping.io/v1/measurements")
    budget.record(108, "baseline", "x")
    gp = GlobalpingSource(GlobalpingConfig(), budget, sleep=_nosleep, wall_clock=budget.clock)
    res = await gp.check("203.0.113.10", 443, priority="baseline")
    assert not res.available and "бюджет" in res.error
    assert not route.called
    await gp.aclose()


@respx.mock
async def test_source_records_actual_probes_count(budget):
    final = load("globalping/real_open.json")["final"]
    respx.post("https://api.globalping.io/v1/measurements").mock(
        return_value=httpx.Response(202, json={"id": final["id"], "probesCount": 5},
                                    headers={"x-ratelimit-remaining": "240", "x-ratelimit-limit": "250",
                                             "x-request-cost": "5"})
    )
    respx.get(f"https://api.globalping.io/v1/measurements/{final['id']}").mock(
        return_value=httpx.Response(200, json=final)
    )
    gp = GlobalpingSource(GlobalpingConfig(), budget, sleep=_nosleep, wall_clock=budget.clock)
    res = await gp.check("198.51.100.11", 443, priority="confirm")
    assert res.available and res.tests_spent == 5
    assert budget.breakdown() == {"confirm": 5}
    assert gp.last_rate_headers["x-request-cost"] == "5"
    await gp.aclose()
