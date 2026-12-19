"""HTTP behaviour of the sources (respx): limits, backoff, polling, repeat by measurement id."""
import json
import logging

import httpx
import respx
from conftest import load

from rureach.config import CheckHostConfig, GlobalpingConfig
from rureach.sources.checkhost import CheckHostSource, parse_catalog, select_nodes
from rureach.sources.globalping import GlobalpingSource, measurement_link


class FakeTime:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def clock(self):
        return self.t

    async def sleep(self, d):
        self.sleeps.append(d)
        self.t += d


CH = "https://check-host.net"
GP = "https://api.globalping.io"


def ch_source(ft, **cfg):
    c = CheckHostConfig(**{"min_request_gap_seconds": 0, **cfg})
    src = CheckHostSource(c, "auto", ["de", "nl", "fi"], sleep=ft.sleep, clock=ft.clock)
    src.set_catalog(parse_catalog(load("checkhost/nodes_hosts.json")))
    return src


def test_select_nodes_auto_and_countries():
    catalog = parse_catalog(load("checkhost/nodes_hosts.json"))
    ru, ctrl = select_nodes(catalog, "auto", ["de", "nl", "fi"])
    assert ru == ["ru1.node.check-host.net", "ru2.node.check-host.net", "ru3.node.check-host.net"]
    assert ctrl == ["de1.node.check-host.net", "nl1.node.check-host.net", "fi1.node.check-host.net"]
    ru, ctrl = select_nodes({}, ["ru9.node.check-host.net"], ["de2.node.check-host.net", "se"])
    assert ru == ["ru9.node.check-host.net"] and ctrl == ["de2.node.check-host.net", "se1.node.check-host.net"]


def _catalog_without(*countries: str) -> dict:
    catalog = parse_catalog(load("checkhost/nodes_hosts.json"))
    return {n: info for n, info in catalog.items() if info["country"] not in countries}


def test_select_nodes_skips_nodes_missing_from_catalog():
    catalog = _catalog_without("fi")
    ru, ctrl = select_nodes(catalog, "auto", ["de", "nl", "fi"])
    assert ctrl == ["de1.node.check-host.net", "nl1.node.check-host.net"]
    # explicit ids are checked against the catalog too
    ru, ctrl = select_nodes(
        catalog, ["ru1.node.check-host.net", "ru9.node.check-host.net"], ["de2.node.check-host.net", "fi1.node.check-host.net"]
    )
    assert ru == ["ru1.node.check-host.net"] and ctrl == ["de2.node.check-host.net"]
    # an explicit Russian list with no node left falls back to every Russian node of the catalog
    ru, _ = select_nodes(catalog, ["ru9.node.check-host.net"], ["de"])
    assert ru == ["ru1.node.check-host.net", "ru2.node.check-host.net", "ru3.node.check-host.net"]
    # no Russian node in the catalog: none is guessed
    ru, _ = select_nodes(_catalog_without("ru", "fi"), "auto", ["de"])
    assert ru == []


def test_default_control_spec_and_warning_for_country_without_nodes(caplog):
    assert CheckHostSource(CheckHostConfig()).control_spec == ["de", "nl"]
    with caplog.at_level(logging.INFO, logger="rureach.sources.checkhost"):
        select_nodes(_catalog_without("fi"), "auto", ["de", "nl", "fi"])
    assert [r.levelname for r in caplog.records if "в стране fi" in r.getMessage()] == ["WARNING"]


@respx.mock
async def test_checkhost_does_not_ask_about_ipv6():
    """check-host answers invalid_url to every IPv6 form of check-tcp: no request, an unsupported result."""
    tcp = respx.get("https://check-host.net/check-tcp").mock(return_value=httpx.Response(200, json={"error": "invalid_url"}))
    src = CheckHostSource(CheckHostConfig(min_request_gap_seconds=0), "auto", ["de", "nl"])
    r = await src.check("2001:db8::1", 443)
    await src.aclose()
    assert (r.available, r.unsupported, r.error) == (False, True, "check-host не проверяет IPv6")
    assert not tcp.called


@respx.mock
async def test_checkhost_requests_only_nodes_from_catalog():
    """A country without nodes (fi here) must not turn into a request for a guessed node such as fi1."""
    ft = FakeTime()
    src = CheckHostSource(CheckHostConfig(min_request_gap_seconds=0), "auto", ["de", "nl", "fi"], sleep=ft.sleep, clock=ft.clock)
    src.set_catalog(_catalog_without("fi"))
    d = load("checkhost/real_open.json")
    tcp = respx.get(f"{CH}/check-tcp").mock(return_value=httpx.Response(200, json=d["start"]))
    respx.get(f"{CH}/check-result/{d['start']['request_id']}").mock(return_value=httpx.Response(200, json=d["snapshots"][-1]))
    res = await src.check("198.51.100.11", 443)
    assert res.available
    assert tcp.calls.last.request.url.params.get_list("node") == [
        "ru1.node.check-host.net", "ru2.node.check-host.net", "ru3.node.check-host.net",
        "de1.node.check-host.net", "nl1.node.check-host.net",
    ]


@respx.mock
async def test_checkhost_polls_until_all_nodes_ready():
    ft = FakeTime()
    d = load("checkhost/real_closed.json")
    respx.get(f"{CH}/check-tcp").mock(return_value=httpx.Response(200, json=d["start"]))
    respx.get(f"{CH}/check-result/{d['start']['request_id']}").mock(
        side_effect=[httpx.Response(200, json=s) for s in d["snapshots"]]
    )
    src = ch_source(ft)
    res = await src.check("198.51.100.81", 81)
    assert res.available and res.link == d["start"]["permanent_link"]
    assert res.nodes["ru1.node.check-host.net"].error == "Connection timed out"
    assert res.nodes["ru1.node.check-host.net"].asn == "AS14576"
    # the request contained all nodes
    q = respx.calls[0].request.url.params
    assert q.get_list("node")[:3] == ["ru1.node.check-host.net", "ru2.node.check-host.net", "ru3.node.check-host.net"]
    assert q["host"] == "198.51.100.81:81"
    await src.aclose()


@respx.mock
async def test_checkhost_limit_exceeded_backoff_then_unknown():
    ft = FakeTime()
    route = respx.get(f"{CH}/check-tcp").mock(return_value=httpx.Response(200, json={"error": "limit_exceeded"}))
    src = ch_source(ft, retries=2)
    res = await src.check("203.0.113.10", 443)
    assert not res.available and "limit_exceeded" in res.error
    assert route.call_count == 3
    # exponential backoff: ~5, ~10 s
    backoffs = [s for s in ft.sleeps if s > 1]
    assert len(backoffs) == 2 and backoffs[1] > backoffs[0]
    await src.aclose()


@respx.mock
async def test_checkhost_5xx_then_success():
    ft = FakeTime()
    d = load("checkhost/real_open.json")
    respx.get(f"{CH}/check-tcp").mock(side_effect=[httpx.Response(502), httpx.Response(200, json=d["start"])])
    respx.get(f"{CH}/check-result/{d['start']['request_id']}").mock(return_value=httpx.Response(200, json=d["snapshots"][-1]))
    src = ch_source(ft)
    res = await src.check("198.51.100.11", 443)
    assert res.available and all(n.ok for n in res.nodes.values())
    await src.aclose()


@respx.mock
async def test_checkhost_nodes_never_answer_within_30s():
    ft = FakeTime()
    d = load("checkhost/real_closed.json")
    respx.get(f"{CH}/check-tcp").mock(return_value=httpx.Response(200, json=d["start"]))
    respx.get(f"{CH}/check-result/{d['start']['request_id']}").mock(return_value=httpx.Response(200, json=d["snapshots"][0]))
    src = ch_source(ft)
    res = await src.check("198.51.100.81", 81)
    assert ft.t >= 30
    assert res.nodes["ru1.node.check-host.net"].error_kind == "node_timeout"
    await src.aclose()


# ------------------------------------------------------------------ Globalping
@respx.mock
async def test_globalping_request_body_and_link():
    ft = FakeTime()
    final = load("globalping/blocked_ru.json")["final"]
    create = respx.post(f"{GP}/v1/measurements").mock(return_value=httpx.Response(202, json={"id": "abc", "probesCount": 5}))
    respx.get(f"{GP}/v1/measurements/abc").mock(
        side_effect=[httpx.Response(200, json={**final, "status": "in-progress"}), httpx.Response(200, json=final)]
    )
    gp = GlobalpingSource(GlobalpingConfig(token="tok"), None, sleep=ft.sleep, clock=ft.clock)
    res = await gp.check("203.0.113.10", 8443)
    body = json.loads(create.calls[0].request.content)
    assert body == {
        "type": "ping",
        "target": "203.0.113.10",
        "locations": [
            {"country": "RU", "tags": ["eyeball-network"], "limit": 2},
            {"country": "RU", "tags": ["datacenter-network"], "limit": 1},
            {"magic": "DE", "limit": 1},
            {"magic": "NL", "limit": 1},
        ],
        "measurementOptions": {"protocol": "TCP", "port": 8443, "packets": 3},
    }
    assert create.calls[0].request.headers["authorization"] == "Bearer tok"
    assert res.link == measurement_link("abc") == "https://globalping.io/?measurement=abc"
    ru = [n for n in res.nodes.values() if n.is_ru]
    assert {n.network for n in ru} == {"Yandex.Cloud", "Timeweb", "Selectel"}
    assert all(n.ok is False for n in ru)
    await gp.aclose()


@respx.mock
async def test_globalping_no_token_no_auth_header():
    ft = FakeTime()
    create = respx.post(f"{GP}/v1/measurements").mock(return_value=httpx.Response(429, headers={"retry-after": "120"}))
    gp = GlobalpingSource(GlobalpingConfig(), None, sleep=ft.sleep, clock=ft.clock, wall_clock=ft.clock)
    res = await gp.check("203.0.113.10", 443)
    assert "authorization" not in create.calls[0].request.headers
    # 429 -> UNKNOWN without an alert, and a pause until the limit resets
    assert not res.available and "429" in res.error
    assert gp.blocked_until == 120
    res2 = await gp.check("203.0.113.10", 443)
    assert not res2.available and create.call_count == 1
    await gp.aclose()


@respx.mock
async def test_globalping_reuse_measurement_id_and_422_fallback():
    ft = FakeTime()
    final = load("globalping/real_reuse_closed.json")["final"]
    create = respx.post(f"{GP}/v1/measurements").mock(
        side_effect=[
            httpx.Response(422, json={"error": {"type": "validation_error", "message": "expired"}}),
            httpx.Response(202, json={"id": final["id"], "probesCount": 5}),
        ]
    )
    respx.get(f"{GP}/v1/measurements/{final['id']}").mock(return_value=httpx.Response(200, json=final))
    gp = GlobalpingSource(GlobalpingConfig(), None, sleep=ft.sleep, clock=ft.clock)
    res = await gp.check("198.51.100.81", 81, reuse="oldid", reuse_cost=5)
    first, second = (json.loads(c.request.content) for c in create.calls)
    assert first["locations"] == "oldid"
    assert isinstance(second["locations"], list)
    assert res.available
    await gp.aclose()


@respx.mock
async def test_globalping_400_private_target_is_unknown():
    ft = FakeTime()
    d = load("globalping/create_400_private.json")
    respx.post(f"{GP}/v1/measurements").mock(return_value=httpx.Response(400, json=d["body"]))
    gp = GlobalpingSource(GlobalpingConfig(), None, sleep=ft.sleep, clock=ft.clock)
    res = await gp.check("192.0.2.1", 443)
    assert not res.available and "validation" in res.error.lower()
    await gp.aclose()


@respx.mock
async def test_globalping_poll_timeout_returns_partial():
    ft = FakeTime()
    final = load("globalping/in_progress.json")["final"]
    respx.post(f"{GP}/v1/measurements").mock(return_value=httpx.Response(202, json={"id": "x", "probesCount": 5}))
    respx.get(f"{GP}/v1/measurements/x").mock(return_value=httpx.Response(200, json={**final, "status": "in-progress"}))
    gp = GlobalpingSource(GlobalpingConfig(), None, sleep=ft.sleep, clock=ft.clock)
    res = await gp.check("203.0.113.10", 443)
    assert 30 <= ft.t <= 32
    assert res.available
    assert sum(1 for n in res.nodes.values() if n.error_kind == "in-progress") == 1
    await gp.aclose()


def test_globalping_locations_variants():
    gp = GlobalpingSource(GlobalpingConfig(ru_eyeball_probes=0), None)
    assert gp.locations()[0] == {"country": "RU", "limit": 3}
    gp = GlobalpingSource(GlobalpingConfig(ru_probes=2, ru_eyeball_probes=5), None)
    assert gp.locations()[:1] == [{"country": "RU", "tags": ["eyeball-network"], "limit": 2}]
    assert len(gp.locations()) == 3  # without an empty datacenter location
    assert GlobalpingSource(GlobalpingConfig(), None).locations(plain=True)[0] == {"country": "RU", "limit": 3}


@respx.mock
async def test_globalping_no_eyeball_probes_falls_back_to_any_ru():
    ft = FakeTime()
    final = load("globalping/real_open.json")["final"]
    create = respx.post(f"{GP}/v1/measurements").mock(
        side_effect=[
            httpx.Response(422, json={"error": {"type": "no_probes_found", "message": "No matching IPv4 probes available."}}),
            httpx.Response(202, json={"id": final["id"], "probesCount": 5}),
        ]
    )
    respx.get(f"{GP}/v1/measurements/{final['id']}").mock(return_value=httpx.Response(200, json=final))
    gp = GlobalpingSource(GlobalpingConfig(), None, sleep=ft.sleep, clock=ft.clock)
    res = await gp.check("198.51.100.11", 443)
    assert res.available
    assert json.loads(create.calls[1].request.content)["locations"][0] == {"country": "RU", "limit": 3}
    await gp.aclose()


# ---------------------------------------------------------------- broken probes
# 16.11.2026: a Moscow datacenter probe (Timeweb) could not reach most servers abroad while the
# MTS and Datacheap probes reached all of them. The real_broken_probe_* fixtures were taken then.

def _with_ru_rcv(body: dict, rcv: int) -> dict:
    """Copy of a measurement with rcv set explicitly for every Russian probe (synthetic, built from a real answer)."""
    out = json.loads(json.dumps(body))
    for r in out["results"]:
        if r["probe"]["country"] == "RU":
            r["result"]["stats"]["rcv"] = rcv
    return out


def _gp_canaries(*targets: str) -> GlobalpingSource:
    ft = FakeTime()
    return GlobalpingSource(GlobalpingConfig(canaries=list(targets)), None, sleep=ft.sleep, clock=ft.clock)


def _mock_reuse(*finals: dict):
    """Each POST gets its own id, GET returns the matching measurement."""
    ids = [f"canary{i}" for i in range(len(finals))]
    create = respx.post(f"{GP}/v1/measurements").mock(
        side_effect=[httpx.Response(202, json={"id": i, "probesCount": len(f["results"])}) for i, f in zip(ids, finals, strict=True)]
    )
    for i, f in zip(ids, finals, strict=True):
        respx.get(f"{GP}/v1/measurements/{i}").mock(return_value=httpx.Response(200, json={**f, "id": i}))
    return create


def _target():
    from conftest import gp_result
    r = gp_result("real_broken_probe_target")
    r.port = 22
    return r


@respx.mock
async def test_screen_excludes_probe_that_fails_a_canary_others_reach():
    from rureach.classifier import classify_source
    from rureach.models import Status

    res = _target()
    assert classify_source(res, min_ru=2).status is Status.PARTIAL_RU  # without screening: a false alert
    passed = load("globalping/real_broken_probe_canary_pass.json")["final"]   # Timeweb 2/3: acquitted
    failed = load("globalping/real_broken_probe_canary_fail.json")["final"]   # Timeweb 0/3: broken
    create = _mock_reuse(passed, failed)
    gp = _gp_canaries("198.51.100.62:443", "198.51.100.61:443")
    out = await gp.screen(res)
    bodies = [json.loads(c.request.content) for c in create.calls]
    assert [b["locations"] for b in bodies] == ["fx-real-broken-probe-target"] * 2
    assert [(b["target"], b["measurementOptions"]["port"]) for b in bodies] == [("198.51.100.62", 443), ("198.51.100.61", 443)]
    broken = [n for n in out.nodes.values() if n.error_kind == "probe_broken"]
    assert [(n.network, n.ok) for n in broken] == [("Timeweb", None)]
    assert "198.51.100.61:443" in broken[0].error
    assert classify_source(out, min_ru=2).status is Status.OK
    assert res.nodes != out.nodes  # the original result is untouched
    await gp.aclose()


@respx.mock
async def test_screen_canary_no_ru_probe_reaches_does_not_hide_failures():
    # the canary target itself is unreachable from Russia: its failure says nothing about the probes
    from rureach.classifier import classify_source
    from rureach.models import Status

    res = _target()
    dead = _with_ru_rcv(load("globalping/real_broken_probe_canary_fail.json")["final"], 0)
    _mock_reuse(dead)
    gp = _gp_canaries("198.51.100.61:443")
    out = await gp.screen(res)
    assert not [n for n in out.nodes.values() if n.error_kind == "probe_broken"]
    assert classify_source(out, min_ru=2).status is Status.PARTIAL_RU
    await gp.aclose()


@respx.mock
async def test_screen_probe_without_canary_result_is_not_convicted():
    # the probe went offline by the time of the repeat: nothing is known about it, the failure to the server stays
    res = _target()
    failed = json.loads(json.dumps(load("globalping/real_broken_probe_canary_fail.json")["final"]))
    tw = next(r for r in failed["results"] if r["probe"]["network"] == "Timeweb")
    tw["result"] = {"status": "offline", "rawOutput": ""}
    _mock_reuse(failed)
    gp = _gp_canaries("198.51.100.61:443")
    out = await gp.screen(res)
    assert out.nodes == res.nodes
    await gp.aclose()


@respx.mock
async def test_screen_does_not_hide_a_real_block():
    # the server is closed to all Russian probes, the canary target is open to them: this is a block
    from rureach.classifier import classify_source
    from rureach.models import Status
    from rureach.sources.globalping import parse_measurement

    body = _with_ru_rcv(load("globalping/real_broken_probe_target.json")["final"], 0)
    res = _target()
    res.nodes = parse_measurement(body)
    _mock_reuse(load("globalping/real_broken_probe_canary_pass.json")["final"])
    gp = _gp_canaries("198.51.100.62:443")
    out = await gp.screen(res)
    assert classify_source(out, min_ru=2).status is Status.BLOCKED_RU
    await gp.aclose()


@respx.mock
async def test_screen_other_probes_in_the_answer_are_not_compared():
    # the repeat returned the probes in a different order: they cannot be matched, nothing is excluded
    res = _target()
    failed = load("globalping/real_broken_probe_canary_fail.json")["final"]
    failed = {**failed, "results": list(reversed(failed["results"]))}
    _mock_reuse(failed)
    gp = _gp_canaries("198.51.100.61:443")
    out = await gp.screen(res)
    assert out.nodes == res.nodes
    await gp.aclose()


@respx.mock
async def test_screen_expired_measurement_takes_no_new_probes():
    # 422 on the repeat: new probes against the canary target would say nothing about the old ones
    res = _target()
    create = respx.post(f"{GP}/v1/measurements").mock(
        return_value=httpx.Response(422, json={"error": {"type": "validation_error", "message": "expired"}})
    )
    gp = _gp_canaries("198.51.100.61:443", "198.51.100.62:443")
    out = await gp.screen(res)
    assert [json.loads(c.request.content)["locations"] for c in create.calls] == ["fx-real-broken-probe-target"] * 2
    assert out.nodes == res.nodes
    await gp.aclose()


@respx.mock
async def test_screen_without_canaries_or_failures_makes_no_requests():
    create = respx.post(f"{GP}/v1/measurements").mock(return_value=httpx.Response(500))
    res = _target()
    assert (await _gp_canaries().screen(res)) is res
    ok = _target()
    from rureach.sources.globalping import parse_measurement
    ok.nodes = parse_measurement(load("globalping/real_broken_probe_canary_pass.json")["final"])
    assert (await _gp_canaries("198.51.100.61:443").screen(ok)) is ok
    assert not create.calls


def test_config_canaries_format(tmp_path):
    import pytest

    from rureach.config import ConfigError, load_config

    def cfg(canaries):
        p = tmp_path / "c.yaml"
        p.write_text(f"globalping:\n  canaries: {canaries}\nservers:\n  - {{name: a, ip: 203.0.113.1, ports: [22]}}\n")
        return load_config(p, env_file=None)

    assert cfg('["198.51.100.61:443", " 198.51.100.62:22"]').globalping.canary_targets == [
        ("198.51.100.61", 443), ("198.51.100.62", 22)]
    for bad in ('["198.51.100.61"]', '["example.com:443"]', '["198.51.100.61:0"]', '["[2001:db8::1]:443"]', '"198.51.100.61:443"'):
        with pytest.raises(ConfigError):
            cfg(bad)


# ---------------------------------------------------------------- allow-lists
# In a home (especially mobile) network with allow-lists everything abroad is closed: both the server and
# the foreign canary targets. The server really is unreachable from such a network, so this failure must not be hidden.

YA = "203.0.113.242:443"


def _set(body: dict, network: str, **kw) -> dict:
    out = json.loads(json.dumps(body))
    r = next(r for r in out["results"] if r["probe"]["network"] == network)
    if "tags" in kw:
        r["probe"]["tags"] = kw["tags"]
    if "rcv" in kw:
        r["result"]["stats"]["rcv"] = kw["rcv"]
    return out


def _eyeball_target():
    """The same measurement, but Timeweb is tagged as a home (eyeball) network."""
    from rureach.sources.globalping import parse_measurement
    res = _target()
    res.nodes = parse_measurement(_set(load("globalping/real_broken_probe_target.json")["final"], "Timeweb",
                                       tags=["eyeball-network"]))
    return res


def _gp_two(canaries, ru):
    ft = FakeTime()
    return GlobalpingSource(GlobalpingConfig(canaries=canaries, ru_canaries=ru), None, sleep=ft.sleep, clock=ft.clock)


def _timeweb(out):
    return next(n for n in out.nodes.values() if n.network == "Timeweb")


@respx.mock
async def test_screen_datacenter_probe_is_excluded_even_if_russia_opens():
    # 16.11.2026 as it happened: Timeweb (datacenter) did not reach the canary target but opened the Russian one 3/3
    from rureach.classifier import classify_source
    from rureach.models import Status

    create = _mock_reuse(load("globalping/real_broken_probe_canary_fail.json")["final"],
                         load("globalping/real_broken_probe_ru_canary.json")["final"])
    out = await _gp_two(["198.51.100.61:443"], [YA]).screen(_target())
    assert _timeweb(out).error_kind == "probe_broken"
    assert classify_source(out, min_ru=2).status is Status.OK
    assert len(create.calls) == 1, "a data-center probe needs no Russian target"


@respx.mock
async def test_screen_eyeball_closed_abroad_but_russia_open_is_kept():
    from rureach.classifier import classify_source
    from rureach.models import Status

    create = _mock_reuse(load("globalping/real_broken_probe_canary_fail.json")["final"],
                         load("globalping/real_broken_probe_ru_canary.json")["final"])
    res = _eyeball_target()
    out = await _gp_two(["198.51.100.61:443"], [YA]).screen(res)
    tw = _timeweb(out)
    assert tw.ok is False and tw.error_kind == "foreign_closed" and "белые списки" in tw.error
    assert classify_source(out, min_ru=2).status is Status.PARTIAL_RU, "a failure from such a network is not hidden"
    assert [json.loads(c.request.content)["target"] for c in create.calls] == ["198.51.100.61", "203.0.113.242"]


@respx.mock
async def test_screen_eyeball_without_any_connectivity_is_excluded():
    from rureach.classifier import classify_source
    from rureach.models import Status

    ya_dead = _set(load("globalping/real_broken_probe_ru_canary.json")["final"], "Timeweb", rcv=0)
    _mock_reuse(load("globalping/real_broken_probe_canary_fail.json")["final"], ya_dead)
    out = await _gp_two(["198.51.100.61:443"], [YA]).screen(_eyeball_target())
    assert _timeweb(out).error_kind == "probe_broken"
    assert classify_source(out, min_ru=2).status is Status.OK


@respx.mock
async def test_screen_eyeball_is_never_excluded_without_russian_targets():
    create = _mock_reuse(load("globalping/real_broken_probe_canary_fail.json")["final"])
    res = _eyeball_target()
    out = await _gp_two(["198.51.100.61:443"], []).screen(res)
    assert out.nodes == res.nodes and len(create.calls) == 1


@respx.mock
async def test_screen_eyeball_russian_target_nobody_reaches_keeps_failure():
    ya_down = _with_ru_rcv(load("globalping/real_broken_probe_ru_canary.json")["final"], 0)
    _mock_reuse(load("globalping/real_broken_probe_canary_fail.json")["final"], ya_down)
    res = _eyeball_target()
    out = await _gp_two(["198.51.100.61:443"], [YA]).screen(res)
    assert out.nodes == res.nodes


@respx.mock
async def test_screen_one_open_russian_target_is_enough():
    # the first Russian target is closed for Timeweb too, the second is open: this is not "no connectivity at all"
    ya1 = _set(load("globalping/real_broken_probe_ru_canary.json")["final"], "Timeweb", rcv=0)
    create = _mock_reuse(load("globalping/real_broken_probe_canary_fail.json")["final"], ya1,
                         load("globalping/real_broken_probe_ru_canary.json")["final"])
    out = await _gp_two(["198.51.100.61:443"], [YA, "203.0.113.243:443"]).screen(_eyeball_target())
    assert _timeweb(out).error_kind == "foreign_closed"
    assert len(create.calls) == 3


def test_config_ru_canaries(tmp_path):
    import pytest

    from rureach.config import ConfigError, load_config

    def cfg(body):
        p = tmp_path / "c.yaml"
        p.write_text(f"globalping:\n{body}\nservers:\n  - {{name: a, ip: 203.0.113.1, ports: [22]}}\n")
        return load_config(p, env_file=None)

    c = cfg('  canaries: ["198.51.100.61:443"]\n  ru_canaries: ["203.0.113.242:443"]')
    assert c.globalping.ru_canary_targets == [("203.0.113.242", 443)]
    with pytest.raises(ConfigError, match="ru_canaries"):
        cfg('  ru_canaries: ["203.0.113.242:443"]')
    with pytest.raises(ConfigError, match="ru_canaries"):
        cfg('  canaries: ["198.51.100.61:443"]\n  ru_canaries: ["ya.ru:443"]')
