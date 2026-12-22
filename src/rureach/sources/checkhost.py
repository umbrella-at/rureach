"""check-host.net source.

Protocol (verified against the live API):
  GET /check-tcp?host=IP:PORT&node=...  (Accept: application/json)
    -> {"ok":1, "request_id": "...", "permanent_link": "...", "nodes": {id: [cc, country, city, ip, asn]}}
    -> when the rate limit is exceeded: HTTP 200 {"error": "limit_exceeded"}  (not 429!)
  GET /check-result/<request_id>
    -> {node_id: null | [{"address": ip, "time": 0.0148}] | [{"error": "Connection refused"}]
                 | [null, {"message": "Connect timeout"}]}
  The last form is not in the API docs. It is a failure of the check-host node, not of the target: on
  22 December 2026 one node answered it for a live, a silent and a refusing target alike, while the other
  nodes reported the real refusal as {"error": "Connection refused"}.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
from collections.abc import Callable
from typing import Any

import httpx

from ..config import CheckHostConfig
from ..models import NodeResult, SourceResult
from .base import USER_AGENT, SourceError, backoff_delay

log = logging.getLogger(__name__)

NAME = "checkhost"
NODE_FAILED = "node_failed"  # error_kind: the check-host node itself did not run the check
_warned_shapes: set[str] = set()  # unknown answer shapes already reported in the log, once per process
FALLBACK_RU_NODES = ["ru1.node.check-host.net", "ru2.node.check-host.net", "ru3.node.check-host.net"]


def select_nodes(catalog: dict[str, dict[str, Any]], ru_spec: str | list[str], control_spec: list[str]) -> tuple[list[str], list[str]]:
    """Pick the Russian and the control nodes for a check.

    ru_spec: "auto" (every node in country ru) or a list of node ids. control_spec: country codes or node ids.
    With a known catalog only nodes listed in it are requested: a node id missing from it is dropped, and a
    country without nodes gives no control node. If an explicit Russian list loses every node, all Russian
    nodes of the catalog are used. With an empty catalog (never fetched, nothing cached) there is nothing
    to check against, and the usual names are guessed: ru1-ru3 and <country>1.
    """
    known = bool(catalog)
    catalog_ru = sorted(n for n, info in catalog.items() if info.get("country") == "ru")
    if ru_spec == "auto":
        ru = catalog_ru if known else list(FALLBACK_RU_NODES)
        if known and not ru:
            log.warning("check-host: в списке узлов нет узлов в РФ")
    else:
        ru = [n for n in ru_spec if not known or n in catalog]
        if missing := [n for n in ru_spec if n not in ru]:
            log.warning("check-host: узлов %s нет в списке check-host, не запрашиваю их", missing)
        if known and not ru:
            ru = catalog_ru
            log.warning("check-host: из ru_nodes не осталось ни одного узла, беру все узлы в РФ: %s", ru)
    control: list[str] = []
    for item in control_spec:
        item = item.strip().lower()
        if "." in item:
            if known and item not in catalog:
                log.warning("check-host: узла %s нет в списке check-host, не запрашиваю его", item)
            else:
                control.append(item)
            continue
        candidates = sorted(n for n, info in catalog.items() if info.get("country") == item)
        if candidates:
            control.append(candidates[0])
        elif not known:
            control.append(f"{item}1.node.check-host.net")
        else:
            log.warning("check-host: в стране %s сейчас нет узлов, контрольного узла из неё не будет", item)
    if known and not control:
        log.warning("check-host: не осталось ни одного контрольного узла, результаты будут UNKNOWN")
    return ru, control


def parse_catalog(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """/nodes/hosts -> {node_id: {country, country_name, city, asn, ip}}."""
    out = {}
    for node_id, info in (data.get("nodes") or {}).items():
        loc = info.get("location") or []
        out[node_id] = {
            "country": (loc[0] if loc else "").lower(),
            "country_name": loc[1] if len(loc) > 1 else None,
            "city": loc[2] if len(loc) > 2 else None,
            "asn": info.get("asn"),
            "ip": info.get("ip"),
        }
    return out


def parse_start_nodes(nodes: dict[str, list[Any]]) -> dict[str, dict[str, Any]]:
    """nodes from the check-tcp response: {id: [cc, country, city, ip, asn]}."""
    out = {}
    for node_id, v in (nodes or {}).items():
        v = list(v) + [None] * 5
        out[node_id] = {"country": (v[0] or "").lower(), "city": v[2], "ip": v[3], "asn": v[4]}
    return out


def answer_shape(value: Any, depth: int = 0) -> str:
    """Structure of an answer without its values: fit for the log, an address cannot get in."""
    if depth > 4:
        return "..."
    if isinstance(value, dict):
        # keys come from the remote side too: only plain words are shown
        items = sorted((k if k.isidentifier() else "?", answer_shape(v, depth + 1)) for k, v in value.items())
        return "{" + ", ".join(f"{k}: {v}" for k, v in items[:8]) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(answer_shape(v, depth + 1) for v in value[:8]) + "]"
    return "null" if value is None else type(value).__name__


def parse_node_value(node_id: str, value: Any, info: dict[str, Any], final: bool) -> NodeResult | None:
    """Parse the value of a single node from /check-result. None = not ready yet (and not final)."""
    base = dict(
        node_id=node_id,
        country=info.get("country") or node_id[:2],
        city=info.get("city"),
        asn=info.get("asn"),
    )
    if value is None:
        if not final:
            return None
        return NodeResult(ok=False, error="узел не прислал результат за отведённое время", error_kind="node_timeout", **base)
    item = value[0] if isinstance(value, list) and value else None
    if isinstance(item, dict):
        if item.get("time") is not None:
            return NodeResult(ok=True, rtt=round(float(item["time"]) * 1000, 1), **base)
        if item.get("error"):
            return NodeResult(ok=False, error=str(item["error"]), **base)
    if isinstance(value, list) and len(value) == 2 and value[0] is None and isinstance(value[1], dict) and value[1].get("message"):
        # The node failed, the target was not checked: no result, whatever the text says (see the protocol above).
        return NodeResult(ok=None, error=f"сбой узла check-host: {str(value[1]['message']).strip()}"[:200], error_kind=NODE_FAILED, **base)
    # Unknown format: counted neither as success nor as a target error.
    shape = answer_shape(value)
    if shape not in _warned_shapes:
        _warned_shapes.add(shape)
        log.warning("check-host: незнакомый формат ответа узла %s: %s (такие ответы не учитываются)", node_id.split(".")[0], shape)
    return NodeResult(ok=None, error=f"непонятный ответ узла: {value!r}"[:200], **base)


def parse_result(raw: dict[str, Any], nodes: list[str], info: dict[str, dict[str, Any]], final: bool) -> dict[str, NodeResult | None]:
    return {n: parse_node_value(n, raw.get(n), info.get(n, {}), final) for n in nodes}


class CheckHostSource:
    name = NAME

    def __init__(
        self,
        cfg: CheckHostConfig,
        ru_spec: str | list[str] = "auto",
        control_spec: list[str] | None = None,
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.cfg = cfg
        self.ru_spec = ru_spec
        self.control_spec = control_spec or ["de", "nl"]
        self.client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(20.0), headers={"Accept": "application/json", "User-Agent": USER_AGENT}
        )
        self.sleep = sleep
        self.clock = clock
        self.catalog: dict[str, dict[str, Any]] = {}
        self.ru_nodes, self.control_nodes = select_nodes({}, ru_spec, self.control_spec)
        self._sem = asyncio.Semaphore(cfg.max_concurrent)
        self._gap_lock = asyncio.Lock()
        self._last_request = 0.0

    async def aclose(self) -> None:
        await self.client.aclose()

    def set_catalog(self, catalog: dict[str, dict[str, Any]]) -> None:
        self.catalog = catalog
        self.ru_nodes, self.control_nodes = select_nodes(catalog, self.ru_spec, self.control_spec)
        log.info("check-host: РФ-узлы %s, контрольные %s", self.ru_nodes, self.control_nodes)

    async def refresh_nodes(self) -> dict[str, dict[str, Any]]:
        data = await self._get_json(f"{self.cfg.base_url}/nodes/hosts")
        catalog = parse_catalog(data)
        if not catalog:
            raise SourceError("пустой список узлов")
        self.set_catalog(catalog)
        return catalog

    async def _pace(self) -> None:
        """Pause between requests to check-host (official limits are unknown)."""
        async with self._gap_lock:
            wait = self._last_request + self.cfg.min_request_gap_seconds - self.clock()
            if wait > 0:
                await self.sleep(wait)
            self._last_request = self.clock()

    async def _get_json(self, url: str, params: Any = None, retries: int | None = None) -> Any:
        retries = self.cfg.retries if retries is None else retries
        last_err = "?"
        for attempt in range(retries + 1):
            if attempt:
                delay = backoff_delay(attempt - 1, base=5.0)
                log.warning("check-host: %s, повтор через %.1f с", last_err, delay)
                await self.sleep(delay)
            await self._pace()
            try:
                r = await self.client.get(url, params=params)
            except httpx.HTTPError as e:
                last_err = f"{type(e).__name__}: {e}"
                continue
            if r.status_code == 429 or r.status_code >= 500:
                last_err = f"HTTP {r.status_code}"
                continue
            if r.status_code != 200:
                raise SourceError(f"HTTP {r.status_code}: {r.text[:200]}")
            try:
                data = r.json()
            except ValueError:
                last_err = "ответ не JSON"
                continue
            if isinstance(data, dict) and data.get("error") == "limit_exceeded":
                last_err = "limit_exceeded"
                continue
            return data
        raise SourceError(f"check-host недоступен после {retries + 1} попыток: {last_err}")

    async def check(self, ip: str, port: int, **_: Any) -> SourceResult:
        started = time.time()
        if ipaddress.ip_address(ip).version == 6:
            # check-host answers invalid_url to every IPv6 form of check-tcp (checked December 2026)
            return SourceResult.unavailable(NAME, ip, port, "check-host не проверяет IPv6", started_at=started, unsupported=True)
        nodes = self.ru_nodes + self.control_nodes
        async with self._sem:
            try:
                params = [("host", f"{ip}:{port}")] + [("node", n) for n in nodes]
                start = await self._get_json(f"{self.cfg.base_url}/check-tcp", params=params)
                request_id = start.get("request_id") if isinstance(start, dict) else None
                if not request_id:
                    raise SourceError(f"нет request_id в ответе: {str(start)[:200]}")
            except SourceError as e:
                log.warning("check-host %s:%s: %s", ip, port, e)
                return SourceResult.unavailable(NAME, ip, port, str(e), started_at=started)

            link = start.get("permanent_link")
            accepted = parse_start_nodes(start.get("nodes") or {})
            info = {**{n: self.catalog.get(n, {}) for n in nodes}, **accepted}
            if accepted:  # nodes that check-host actually accepted for the check
                nodes = [n for n in nodes if n in accepted] + [n for n in accepted if n not in nodes]

            raw: dict[str, Any] = {}
            deadline = self.clock() + self.cfg.poll_timeout_seconds
            while True:
                await self.sleep(self.cfg.poll_interval_seconds)
                try:
                    raw = await self._get_json(f"{self.cfg.base_url}/check-result/{request_id}", retries=1)
                except SourceError as e:
                    log.debug("check-host poll %s: %s", request_id, e)
                if raw and all(raw.get(n) is not None for n in nodes):
                    break
                if self.clock() >= deadline:
                    break

        parsed = parse_result(raw, nodes, info, final=True)
        result = SourceResult(
            source=NAME,
            ip=ip,
            port=port,
            nodes={k: v for k, v in parsed.items() if v is not None},
            link=link,
            measurement_id=request_id,
            raw={"request_id": request_id, "nodes": start.get("nodes"), "result": raw},
            started_at=started,
        )
        return result
