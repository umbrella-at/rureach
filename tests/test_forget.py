"""The monitor forgets the state of servers that are not in the config: one removed during an alert and added again
under the same name starts clean. In 0.5.0 it came back with the alert already raised, and a new problem stayed silent."""
import asyncio

import pytest
from test_two_networks import AMS, FRA, make, rounds

from rureach.models import Status
from rureach.storage import Store

ALL = {443: {"ru1", "ru2", "ru3", "ru4"}}


async def start(mon) -> None:
    """What the service does at start; its endless loops are stopped at once."""
    async def nothing(*_):
        return None

    for name in ("refresh_nodes", "_server_loop", "_baseline_loop", "_summary_loop", "_maintenance_loop", "_heartbeat_loop"):
        setattr(mon, name, nothing)
    await asyncio.wait_for(mon.run(), 5)


async def test_removed_and_added_again_raises_a_new_alert():
    store = Store(":memory:")
    mon, net, notifier, clock, _ = make(store=store)
    net.fail, net.gp_down = ALL, True
    await start(mon)
    await rounds(mon, clock, 3)
    assert len(notifier.sent) == 1, "the alert is on"
    checks = store.db.execute("SELECT COUNT(*) FROM checks").fetchone()[0]

    without, *_ = make(AMS, store=store, clock=clock)
    await start(without)
    assert store.db.execute("SELECT COUNT(*) FROM checks").fetchone()[0] == checks, "the history stays"

    again, net, notifier, clock, _ = make(store=store, clock=clock)
    net.fail, net.gp_down = ALL, True
    await start(again)
    await rounds(again, clock, 2)
    assert notifier.sent == [], "the 20 minutes are counted anew"
    await rounds(again, clock, 1)
    assert len(notifier.sent) == 1 and "fra-1" in notifier.sent[0]


async def test_servers_of_the_config_keep_their_state():
    store = Store(":memory:")
    mon, net, notifier, clock, _ = make(store=store)
    net.fail, net.gp_down = ALL, True
    await rounds(mon, clock, 3)
    restarted, net, notifier, clock, _ = make(store=store, clock=clock)
    net.fail, net.gp_down = ALL, True
    await start(restarted)
    await rounds(restarted, clock, 3)
    assert notifier.sent == [], "the same alert is not sent again after a restart"
    assert store.get_state("fra-1")[0].state is Status.BLOCKED_RU


@pytest.mark.parametrize("name", [FRA.name, "a_b", "a%b"])
def test_every_trace_of_the_state_goes(name):
    store = Store(":memory:")
    for n in (name, "aXb", "keep"):
        store.db.execute("INSERT INTO state(server, state) VALUES (?, 'DOWN')", (n,))
        store.set_meta(f"alert:{n}", {"active": True})
        store.set_meta(f"confirmed_ports:{n}", {"443": "DOWN"})
    store.set_meta("checkhost_down_since", 1.0)
    assert store.forget_servers_except(["keep", "aXb"]) == [name]
    assert [r["server"] for r in store.db.execute("SELECT server FROM state ORDER BY server")] == ["aXb", "keep"]
    assert sorted(r["key"] for r in store.db.execute("SELECT key FROM meta")) == [
        "alert:aXb", "alert:keep", "checkhost_down_since", "confirmed_ports:aXb", "confirmed_ports:keep",
    ]


def test_state_left_only_in_meta_goes_too():
    store = Store(":memory:")
    store.set_meta("alert:old", {"active": True})
    store.set_meta("confirmed_ports:older", {})
    assert store.forget_servers_except([]) == ["old", "older"]
    assert store.forget_servers_except([]) == []
