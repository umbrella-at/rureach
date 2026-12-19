"""Globalping source: TCP ping (SYN to the port) from probes in Russia and in control countries.

Probe status interpretation (based on the results of research/probe_apis.py, see README):
  offline                 probe unavailable (happens only when repeating by measurement id) -> excluded
  failed                  test not run; on an IP target seen only when the probe/resolver itself
                          failed, with no connection to the port made -> excluded
  in-progress at deadline test did not finish in time -> excluded
  finished, rcv > 0       success, rtt = stats.avg
  finished, rcv == 0      failure ("No reply"): RST, a drop and an unresponsive IP all look like this

Broken probe (screen_broken): a Russian probe with no connection to the target that, in a repeat of the same
measurement, cannot reach a control target either is excluded (ok=None, error_kind=probe_broken).
A subscriber network where everything foreign is closed (allow-lists) is not excluded (foreign_closed).
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

import httpx

from ..budget import Budget
from ..config import GlobalpingConfig
from ..models import NodeResult, SourceResult
from .base import USER_AGENT, backoff_delay

log = logging.getLogger(__name__)

NAME = "globalping"
PROBE_BROKEN = "probe_broken"
FOREIGN_CLOSED = "foreign_closed"
RATE_HEADERS = (
    "x-ratelimit-limit",
    "x-ratelimit-consumed",
    "x-ratelimit-remaining",
    "x-ratelimit-reset",
    "x-credits-consumed",
    "x-credits-remaining",
    "x-request-cost",
    "retry-after",
)


def measurement_link(measurement_id: str) -> str:
    return f"https://globalping.io/?measurement={measurement_id}"


def _first_line(text: str | None) -> str:
    return (text or "").strip().splitlines()[0][:160] if (text or "").strip() else ""


def parse_probe(idx: int, item: dict[str, Any]) -> NodeResult:
    probe = item.get("probe") or {}
    res = item.get("result") or {}
    country = str(probe.get("country") or "").lower()
    asn = probe.get("asn")
    node_id = f"gp{idx}:{country}:{probe.get('city') or '?'}:AS{asn}"
    base = dict(
        node_id=node_id,
        country=country,
        city=probe.get("city"),
        asn=f"AS{asn}" if asn else None,
        network=probe.get("network"),
        tags=[t for t in probe.get("tags") or [] if not str(t).startswith("u-")],
    )
    status = res.get("status")
    if status == "offline":
        return NodeResult(ok=None, error="пробник offline", error_kind="offline", **base)
    if status == "failed":
        src = res.get("failureSource") or "?"
        return NodeResult(ok=None, error=f"failed ({src}): {_first_line(res.get('rawOutput'))}", error_kind="failed", **base)
    if status == "in-progress":
        return NodeResult(ok=None, error="тест не завершился вовремя", error_kind="in-progress", **base)
    if status != "finished":
        return NodeResult(ok=None, error=f"неизвестный статус {status!r}", error_kind="unknown", **base)
    stats = res.get("stats") or {}
    rcv = stats.get("rcv") or 0
    total = stats.get("total")
    if rcv > 0:
        rtt = stats.get("avg")
        if rtt is None and res.get("timings"):
            rtts = [t["rtt"] for t in res["timings"] if t.get("rtt") is not None]
            rtt = sum(rtts) / len(rtts) if rtts else None
        return NodeResult(ok=True, rtt=round(float(rtt), 1) if rtt is not None else None, **base)
    return NodeResult(ok=False, error=f"нет ответа ({rcv}/{total if total is not None else '?'})", **base)


def parse_measurement(body: dict[str, Any]) -> dict[str, NodeResult]:
    out = {}
    for i, item in enumerate(body.get("results") or [], start=1):
        n = parse_probe(i, item)
        out[n.node_id] = n
    return out


async def _probe_with(
    res: SourceResult,
    nodes: list[NodeResult],
    targets: list[tuple[str, int]],
    pending: list[int],
    run: Callable[[str, int], Awaitable[SourceResult]],
    want: bool,
) -> dict[int, tuple[str, bool, str]]:
    """Repeat measurement res on the targets one by one: {position: (target, reached, error)} for pending.

    want: the outcome being sought. False (foreign targets): one unreachable target is enough, a probe
    that succeeded is checked on the next one too. True (Russian targets): one reachable target is enough.

    run(ip, port) repeats the measurement with the same probes (locations = measurement id). Globalping
    returns them in the same order, so they are matched by position, cross-checking country and ASN.
    A target counts only if at least one Russian probe reached it: a target that nobody
    reached is itself blocked or down and says nothing about the probes. A probe without a
    result on the target (offline, failed) is left without a verdict. The next target is tried for
    those that have no verdict yet or whose outcome is not the one sought.
    """
    seen: dict[int, tuple[str, bool, str]] = {}
    for ip, port in targets:
        left = [i for i in pending if i not in seen or seen[i][1] is not want]
        if not left:
            break
        target = f"{ip}:{port}"
        c = await run(ip, port)
        if not c.available:
            log.info("globalping %s:%s: контрольная цель %s без ответа (%s)", res.ip, res.port, target, c.error)
            continue
        cnodes = list(c.nodes.values())
        if len(cnodes) != len(nodes) or any((a.country, a.asn) != (b.country, b.asn) for a, b in zip(nodes, cnodes, strict=True)):
            log.warning("globalping %s:%s: пробники повтора на %s не совпали с замером %s, цель пропущена",
                        res.ip, res.port, target, res.measurement_id)
            continue
        if not any(n.is_ru and n.ok is True for n in cnodes):
            log.info("globalping %s:%s: до контрольной цели %s не дошёл ни один РФ-пробник, она не учитывается",
                     res.ip, res.port, target)
            continue
        for i in left:
            if cnodes[i].ok is not None:
                seen[i] = (target, cnodes[i].ok, cnodes[i].error or "")
    return seen


async def screen_broken(
    res: SourceResult,
    canaries: list[tuple[str, int]],
    run: Callable[[str, int], Awaitable[SourceResult]],
    ru_canaries: list[tuple[str, int]] = (),
) -> SourceResult:
    """Separate broken Russian probes from networks where everything foreign is closed.

    A Russian probe with no connection to the server is repeated on foreign control targets (canaries).
    It reaches them: the failure is about the server itself and stays as is. It does not:
      a data-center probe (tag datacenter-network) is broken and excluded (ok=None, probe_broken):
        allow-lists are enabled in subscriber networks, not in data centers;
      a subscriber probe is checked on Russian targets from the allow-lists (ru_canaries):
        cannot reach them either - no connectivity at all, excluded;
        reaches them - looks like allow-lists: the failure stays (the server really is unreachable from such a network),
          marked foreign_closed: not just this one server is closed, but everything foreign;
        no verdict (ru_canaries empty, targets did not answer) - stays as is.
    If there is no answer for the control targets (budget, 422, API failure), the result is unchanged.
    """
    if not canaries or not res.available or not res.measurement_id:
        return res
    nodes = list(res.nodes.values())
    suspects = [i for i, n in enumerate(nodes) if n.is_ru and n.ok is False]
    if not suspects:
        return res
    abroad = {i: v for i, v in (await _probe_with(res, nodes, canaries, suspects, run, want=False)).items() if not v[1]}
    broken = {i: v for i, v in abroad.items() if "datacenter-network" in nodes[i].tags}
    eyeball = [i for i in abroad if i not in broken]
    home = await _probe_with(res, nodes, list(ru_canaries), eyeball, run, want=True) if eyeball and ru_canaries else {}
    closed = {i: home[i] for i in eyeball if i in home and home[i][1]}
    broken.update({i: abroad[i] for i in eyeball if i in home and not home[i][1]})
    if not broken and not closed:
        return res
    out: dict[str, NodeResult] = {}
    for i, n in enumerate(nodes):
        if i in broken:
            target, _, err = abroad[i]
            tail = f" и до российской {home[i][0]}" if i in home else ""
            log.warning("globalping %s:%s: пробник %s исключён: не достаёт и до контрольной цели %s%s",
                        res.ip, res.port, n.node_id, target, tail)
            n = replace(n, ok=None, error_kind=PROBE_BROKEN,
                        error=f"сломан пробник: {n.error}, и до контрольной цели {target}{tail} тоже {err or 'нет ответа'}")
        elif i in closed:
            log.warning("globalping %s:%s: из сети %s закрыто зарубежное (%s), российская %s открыта: похоже на белые списки",
                        res.ip, res.port, n.node_id, abroad[i][0], closed[i][0])
            n = replace(n, error_kind=FOREIGN_CLOSED,
                        error=f"{n.error}; из этой сети закрыто и зарубежное ({abroad[i][0]}), "
                              f"а российское ({closed[i][0]}) открыто: похоже на белые списки")
        out[n.node_id] = n
    return replace(res, nodes=out)


def compact_raw(body: dict[str, Any]) -> dict[str, Any]:
    """Raw results for the DB without the verbose rawOutput of successful tests."""
    results = []
    for item in body.get("results") or []:
        res = dict(item.get("result") or {})
        if res.get("status") == "finished" and (res.get("stats") or {}).get("rcv"):
            res.pop("rawOutput", None)
        elif res.get("rawOutput"):
            res["rawOutput"] = res["rawOutput"][:500]
        results.append({"probe": item.get("probe"), "result": res})
    return {"id": body.get("id"), "status": body.get("status"), "probesCount": body.get("probesCount"), "results": results}


class GlobalpingSource:
    name = NAME

    def __init__(
        self,
        cfg: GlobalpingConfig,
        budget: Budget | None = None,
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ):
        self.cfg = cfg
        self.budget = budget
        headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"}
        if cfg.token:
            headers["Authorization"] = f"Bearer {cfg.token}"
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(20.0), headers=headers)
        if client is not None and cfg.token:
            self.client.headers["Authorization"] = f"Bearer {cfg.token}"
        self.sleep = sleep
        self.clock = clock
        self.wall_clock = wall_clock
        self.blocked_until = 0.0  # after a 429, do not call the API until this moment (wall clock)
        self.last_rate_headers: dict[str, str] = {}

    async def aclose(self) -> None:
        await self.client.aclose()

    def locations(self, plain: bool = False) -> list[dict[str, Any]]:
        """Russia: eyeball + data centers (plain=True: any Russian probes), then one per control country."""
        total = self.cfg.ru_probes
        eyeball = 0 if plain else max(0, min(self.cfg.ru_eyeball_probes, total))
        locs: list[dict[str, Any]] = []
        if eyeball:
            locs.append({"country": "RU", "tags": ["eyeball-network"], "limit": eyeball})
        if total - eyeball:
            loc: dict[str, Any] = {"country": "RU", "limit": total - eyeball}
            if eyeball:
                loc["tags"] = ["datacenter-network"]
            locs.append(loc)
        locs += [{"magic": c, "limit": 1} for c in self.cfg.control_countries]
        return locs

    def _log_rate(self, r: httpx.Response) -> None:
        h = {k: r.headers[k] for k in RATE_HEADERS if k in r.headers}
        if not h:
            return
        self.last_rate_headers = h
        remaining = h.get("x-ratelimit-remaining")
        limit = h.get("x-ratelimit-limit")
        level = logging.DEBUG
        try:
            if remaining is not None and limit and int(remaining) < int(limit) * 0.2:
                level = logging.WARNING
        except ValueError:
            pass
        log.log(level, "globalping rate limit: %s", " ".join(f"{k}={v}" for k, v in h.items()))

    async def _create(self, body: dict[str, Any]) -> tuple[int, dict[str, Any] | str, httpx.Response | None]:
        last: tuple[int, Any, Any] = (0, "нет ответа", None)
        for attempt in range(3):
            if attempt:
                await self.sleep(backoff_delay(attempt - 1, base=2.0))
            try:
                r = await self.client.post(f"{self.cfg.base_url}/v1/measurements", json=body)
            except httpx.HTTPError as e:
                last = (0, f"{type(e).__name__}: {e}", None)
                continue
            self._log_rate(r)
            if r.status_code >= 500:
                last = (r.status_code, r.text[:200], r)
                continue
            try:
                data = r.json()
            except ValueError:
                data = r.text[:200]
            return r.status_code, data, r
        return last

    def _note_429(self, r: httpx.Response | None) -> None:
        wait = 60.0
        if r is not None:
            for key in ("retry-after", "x-ratelimit-reset"):
                try:
                    wait = max(wait, float(r.headers[key]))
                    break
                except (KeyError, ValueError):
                    continue
        self.blocked_until = self.wall_clock() + min(wait, 3600.0)
        log.warning("globalping: 429, пауза %.0f с", wait)

    async def check(
        self,
        ip: str,
        port: int,
        priority: str = "confirm",
        reuse: str | None = None,
        reuse_cost: int | None = None,
        strict_reuse: bool = False,
        **_: Any,
    ) -> SourceResult:
        """strict_reuse: only the probes of measurement reuse; if it is unavailable (422), do not take new ones."""
        started = self.wall_clock()
        if started < self.blocked_until:
            return SourceResult.unavailable(NAME, ip, port, "rate limit (429), ждём сброса", started_at=started)

        cost = reuse_cost if (reuse and reuse_cost) else self.cfg.tests_per_check
        if self.budget and not self.budget.allow(priority, cost):
            log.info("globalping: бюджет не позволяет %s (%d тестов, потрачено %d/%d)",
                     priority, cost, self.budget.spent(), self.budget.per_hour)
            return SourceResult.unavailable(NAME, ip, port, f"бюджет исчерпан для {priority}", started_at=started)

        body: dict[str, Any] = {
            "type": "ping",
            "target": ip,
            "locations": reuse or self.locations(),
            "measurementOptions": {"protocol": "TCP", "port": port, "packets": self.cfg.packets},
        }
        status, data, resp = await self._create(body)
        if status == 422 and reuse and strict_reuse:
            return SourceResult.unavailable(NAME, ip, port, f"замер {reuse} для повтора недоступен", started_at=started)
        if status == 422 and reuse:
            log.info("globalping: замер %s для повтора недоступен, беру новые пробники", reuse)
            body["locations"] = self.locations()
            status, data, resp = await self._create(body)
        if status == 422 and self.cfg.ru_eyeball_probes:
            # no suitable probes with the tags - take any Russian ones
            log.info("globalping: нет пробников по тегам (%s), беру любые РФ", data)
            body["locations"] = self.locations(plain=True)
            status, data, resp = await self._create(body)
        if status == 429:
            self._note_429(resp)
            return SourceResult.unavailable(NAME, ip, port, "rate limit (429)", started_at=started)
        if status != 202 or not isinstance(data, dict) or not data.get("id"):
            err = data.get("error") if isinstance(data, dict) else data
            if isinstance(err, dict):
                err = err.get("message") or err.get("type")
            log.warning("globalping %s:%s: HTTP %s %s", ip, port, status, err)
            return SourceResult.unavailable(NAME, ip, port, f"HTTP {status}: {err}", started_at=started)

        mid = data["id"]
        spent = int(data.get("probesCount") or cost)
        if self.budget:
            self.budget.record(spent, priority, mid)

        final = await self._poll(mid)
        if final is None:
            return SourceResult.unavailable(
                NAME, ip, port, "не удалось получить результат замера", measurement_id=mid,
                tests_spent=spent, link=measurement_link(mid), started_at=started,
            )
        return SourceResult(
            source=NAME,
            ip=ip,
            port=port,
            nodes=parse_measurement(final),
            link=measurement_link(mid),
            measurement_id=mid,
            tests_spent=spent,
            raw=compact_raw(final),
            started_at=started,
        )

    async def screen(self, res: SourceResult, priority: str = "confirm") -> SourceResult:
        """screen_broken with the control targets from the config; tests are charged to the same priority."""
        return await screen_broken(
            res, self.cfg.canary_targets,
            lambda ip, port: self.check(ip, port, priority=priority, reuse=res.measurement_id,
                                        reuse_cost=res.tests_spent or None, strict_reuse=True),
            self.cfg.ru_canary_targets,
        )

    async def _poll(self, mid: str) -> dict[str, Any] | None:
        url = f"{self.cfg.base_url}/v1/measurements/{mid}"
        deadline = self.clock() + self.cfg.poll_timeout_seconds
        etag: str | None = None
        last: dict[str, Any] | None = None
        while True:
            await self.sleep(self.cfg.poll_interval_seconds)
            try:
                r = await self.client.get(url, headers={"If-None-Match": etag} if etag else None)
                if r.status_code == 200:
                    etag = r.headers.get("etag")
                    last = r.json()
                    if last.get("status") != "in-progress":
                        return last
                elif r.status_code == 429:
                    await self.sleep(1.0)
                elif r.status_code != 304:
                    log.warning("globalping poll %s: HTTP %s", mid, r.status_code)
            except (httpx.HTTPError, ValueError) as e:
                log.debug("globalping poll %s: %s", mid, e)
            if self.clock() >= deadline:
                log.info("globalping %s: не завершился за %.0f с, беру частичный результат", mid, self.cfg.poll_timeout_seconds)
                return last
