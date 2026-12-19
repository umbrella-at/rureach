#!/usr/bin/env python3
"""One-off research: what check-host and Globalping really return.

Runs TCP checks against the targets you give and saves the raw answers, from which the
fixtures in tests/fixtures were made. There are no built-in targets: name your own.

  python research/probe_apis.py --target open=198.51.100.11:443 --target closed=198.51.100.81:81
  python research/probe_apis.py --blocked 203.0.113.7:443           # an address blocked in Russia
  python research/probe_apis.py --only globalping --target mycase=203.0.113.20:8443

Every Globalping measurement costs 5 tests of the hourly limit. Raw answers contain real addresses
and probe details: scrub them before turning them into fixtures.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import time
from pathlib import Path

import httpx

from rureach.sources.checkhost import parse_catalog, select_nodes

UA = "rureach-research/0.3"
CH_CONTROL = ["de", "nl", "fi"]
GP_LOCATIONS = [{"country": "RU", "limit": 3}, {"magic": "DE", "limit": 1}, {"magic": "NL", "limit": 1}]
RATE_HEADERS = ("x-ratelimit-limit", "x-ratelimit-consumed", "x-ratelimit-remaining", "x-ratelimit-reset",
                "x-credits-consumed", "x-credits-remaining", "x-request-cost", "retry-after", "location")


def checkhost_nodes(c: httpx.Client) -> list[str]:
    """Every Russian node and one control node per country, taken from the current check-host node list
    (the same selection as the monitor: a node that is not in the list is never requested)."""
    ru, control = select_nodes(parse_catalog(c.get("https://check-host.net/nodes/hosts").json()), "auto", CH_CONTROL)
    return ru + control


def checkhost(name: str, target: str, out: Path) -> None:
    with httpx.Client(timeout=20, headers={"Accept": "application/json", "User-Agent": UA}) as c:
        nodes = checkhost_nodes(c)
        for _ in range(20):
            r = c.get("https://check-host.net/check-tcp", params=[("host", target)] + [("node", n) for n in nodes])
            start = r.json()
            if "request_id" in start:
                break
            print(f"  check-host {name}: {start}, жду 20 с")
            time.sleep(20)
        else:
            print(f"  check-host {name}: так и не принял запрос")
            return
        snaps = []
        for _ in range(16):
            time.sleep(2)
            res = c.get(f"https://check-host.net/check-result/{start['request_id']}").json()
            snaps.append(res)
            if all(v is not None for v in res.values()):
                break
    (out / f"checkhost_{name}.json").write_text(
        json.dumps({"target": target, "start": start, "snapshots": snaps}, indent=1, ensure_ascii=False))
    print(f"  check-host {name}: {json.dumps(snaps[-1], ensure_ascii=False)}")


def globalping(name: str, target: str, out: Path, token: str | None, reuse: str | None = None) -> str | None:
    host, port = target.rsplit(":", 1)
    headers = {"User-Agent": UA, "Accept-Encoding": "gzip"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = {"type": "ping", "target": host, "locations": reuse or GP_LOCATIONS,
            "measurementOptions": {"protocol": "TCP", "port": int(port), "packets": 3}}
    with httpx.Client(timeout=20, headers=headers) as c:
        r = c.post("https://api.globalping.io/v1/measurements", json=body)
        hdr = {k: v for k, v in r.headers.items() if k.lower() in RATE_HEADERS}
        print(f"  globalping {name}: HTTP {r.status_code} заголовки лимита: {hdr}")
        record = {"request": body, "create_status": r.status_code, "create_headers": hdr, "create_body": r.json()}
        if r.status_code != 202:
            (out / f"globalping_{name}.json").write_text(json.dumps(record, indent=1, ensure_ascii=False))
            print(f"    {r.text[:300]}")
            return None
        mid = r.json()["id"]
        t0 = time.time()
        final = None
        while time.time() - t0 < 40:
            time.sleep(1)
            final = c.get(f"https://api.globalping.io/v1/measurements/{mid}").json()
            if final.get("status") != "in-progress":
                break
    record.update({"final": final, "seconds": round(time.time() - t0, 1)})
    (out / f"globalping_{name}.json").write_text(json.dumps(record, indent=1, ensure_ascii=False))
    print(f"    https://globalping.io/?measurement={mid}  ({record['seconds']} с)")
    for it in final["results"]:
        p, res = it["probe"], it["result"]
        stats = res.get("stats") or {}
        print(f"    {p['country']} {p['city']:<18} AS{p['asn']:<7} {p['network'][:22]:<22} "
              f"{res['status']:<9} failureSource={res.get('failureSource')} rcv={stats.get('rcv')}/{stats.get('total')}")
    return mid


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--blocked", help="IP:PORT, заблокированный в РФ")
    ap.add_argument("--target", action="append", default=[], help="name=IP:PORT, можно несколько")
    ap.add_argument("--only", choices=["checkhost", "globalping"])
    ap.add_argument("--out", default="research/raw")
    ap.add_argument("--token", help="GLOBALPING_TOKEN (необязательно)")
    args = ap.parse_args()

    targets: dict[str, str] = {}
    for t in args.target:
        n, v = t.split("=", 1)
        targets[n] = v
    if args.blocked:
        targets["blocked_ru"] = args.blocked
    if not targets:
        ap.error("no targets: give --target name=IP:PORT or --blocked IP:PORT")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    for name, target in targets.items():
        print(f"== {name}: {target}")
        if args.only != "checkhost":
            mid = globalping(name, target, out, args.token)
            if mid and name in ("closed", "blocked_ru"):
                print("  повтор с теми же пробниками (locations = id замера):")
                globalping(f"reuse_{name}", target, out, args.token, reuse=mid)
        if args.only != "globalping" and _is_ip(target.rsplit(":", 1)[0]):
            checkhost(name, target, out)
            time.sleep(30)  # check-host is quick to answer limit_exceeded
    print(f"\nсырые ответы: {out}/")


if __name__ == "__main__":
    main()
