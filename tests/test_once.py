"""rureach --once: one pass over the config with no Telegram, no state database and no network.

check-host and Globalping answer from fixtures through respx; the whole CLI runs as a user starts it.
"""
import json
import re

import httpx
import pytest
import respx
from conftest import load

from rureach.cli import main

CH = "https://check-host.net"
GP = "https://api.globalping.io"

# "ip:port" -> (check-host fixture or None for limit_exceeded, Globalping fixture)
CASES = {
    "198.51.100.11:443": ("real_open", "real_open"),
    "203.0.113.10:443": ("blocked_ru_timeout", "blocked_ru"),
    "203.0.113.10:22": ("real_closed", "down"),
    "203.0.113.20:443": ("partial_ru", "partial_ru"),
    "203.0.113.30:443": ("blocked_ru_mixed", "real_open"),
    "203.0.113.40:443": (None, "offline_reuse"),
}
# Expected per the README class tables: literals, not values from the code.
EXPECTED = {
    "198.51.100.11:443": "OK",
    "203.0.113.10:443": "BLOCKED_RU",
    "203.0.113.10:22": "DOWN",
    "203.0.113.20:443": "PARTIAL_RU",
    "203.0.113.30:443": "SPLIT_RU",
    "203.0.113.40:443": "UNKNOWN",
}

CONFIG = """\
database: {db}
checkhost: {{min_request_gap_seconds: 0, poll_interval_seconds: 0, retries: 0}}
globalping: {{enabled: {gp}, poll_interval_seconds: 0}}
servers:
  - {{name: open-1, ip: 198.51.100.11, ports: [443]}}
  - {{name: fra-1, ip: 203.0.113.10, ports: [443, 22]}}
  - {{name: msk-2, ip: 203.0.113.20, ports: [443]}}
  - {{name: ams-3, ip: 203.0.113.30, ports: [443]}}
  - {{name: hel-4, ip: 203.0.113.40, ports: [443]}}
"""


@pytest.fixture
def no_secrets(monkeypatch):
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "GLOBALPING_TOKEN", "HEARTBEAT_URL"):
        monkeypatch.delenv(key, raising=False)


def _config(tmp_path, gp_enabled=True):
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG.format(db=tmp_path / "state.db", gp=str(gp_enabled).lower()))
    return path


def _mock_apis():
    """check-host and Globalping answer by target; Telegram is recorded and must stay unused."""
    respx.get(f"{CH}/nodes/hosts").mock(return_value=httpx.Response(200, json=load("checkhost/nodes_hosts.json")))
    snapshots = {}

    def check_tcp(request):
        name = CASES[request.url.params["host"]][0]
        if name is None:
            return httpx.Response(200, json={"error": "limit_exceeded"})
        d = load(f"checkhost/{name}.json")
        snapshots[d["start"]["request_id"]] = d["snapshots"][-1]
        return httpx.Response(200, json=d["start"])

    def check_result(request, rid):
        return httpx.Response(200, json=snapshots[rid])

    respx.get(f"{CH}/check-tcp").mock(side_effect=check_tcp)
    respx.get(url__regex=rf"{CH}/check-result/(?P<rid>[^/]+)$").mock(side_effect=check_result)

    def create(request):
        body = json.loads(request.content)
        mid = f"m-{body['target']}-{body['measurementOptions']['port']}"
        return httpx.Response(202, json={"id": mid, "probesCount": 5})

    def measurement(request, mid):
        _, ip, port = mid.split("-")
        final = load(f"globalping/{CASES[f'{ip}:{port}'][1]}.json")["final"]
        return httpx.Response(200, json={**final, "id": mid})

    gp_create = respx.post(f"{GP}/v1/measurements").mock(side_effect=create)
    respx.get(url__regex=rf"{GP}/v1/measurements/(?P<mid>[^/]+)$").mock(side_effect=measurement)
    telegram = respx.route(host="api.telegram.org").mock(return_value=httpx.Response(200, json={"ok": True}))
    return gp_create, telegram


def _rows(out: str) -> dict[str, tuple[str, str]]:
    """target -> (class, details) from the printed table."""
    rows = {}
    for line in out.splitlines():
        m = re.match(r"^(\S+)\s+(\d+\.\d+\.\d+\.\d+:\d+)\s+(\S+)\s+(.*)$", line)
        if m:
            rows[m.group(2)] = (m.group(3), m.group(4))
    return rows


@respx.mock
def test_once_prints_class_per_server_and_port(tmp_path, capsys, no_secrets):
    gp_create, telegram = _mock_apis()
    code = main(["-c", str(_config(tmp_path)), "--env", str(tmp_path / "missing.env"), "--once"])
    out = capsys.readouterr().out
    assert code == 0
    rows = _rows(out)
    assert {t: cls for t, (cls, _) in rows.items()} == EXPECTED
    assert "check-host BLOCKED_RU" in rows["203.0.113.10:443"][1]
    assert "Globalping BLOCKED_RU" in rows["203.0.113.10:443"][1]
    assert "check-host UNKNOWN" in rows["203.0.113.40:443"][1]
    assert "проверено пар сервер+порт: 6, тестов Globalping списано: 30" in out
    assert gp_create.call_count == 6
    assert not telegram.called, "--once never sends to Telegram"
    assert not (tmp_path / "state.db").exists(), "--once writes no state database"


@respx.mock
def test_once_without_globalping(tmp_path, capsys, no_secrets):
    gp_create, telegram = _mock_apis()
    code = main(["-c", str(_config(tmp_path, gp_enabled=False)), "--once"])
    out = capsys.readouterr().out
    assert code == 0
    rows = _rows(out)
    assert rows["203.0.113.10:443"][0] == "BLOCKED_RU"
    assert rows["203.0.113.30:443"][0] == "BLOCKED_RU"  # without Globalping a split is not visible
    assert all("Globalping" not in details for _, details in rows.values())
    assert "Globalping выключен в конфиге" in out
    assert gp_create.call_count == 0 and not telegram.called


def test_once_without_servers_is_an_error(tmp_path, capsys, no_secrets):
    path = tmp_path / "config.yaml"
    path.write_text("servers: []\n")
    assert main(["-c", str(path), "--once"]) == 2
    assert "нет серверов" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--once", "run"], []])
def test_once_and_a_command_exclude_each_other(tmp_path, argv):
    with pytest.raises(SystemExit) as e:
        main(["-c", str(_config(tmp_path)), *argv])
    assert e.value.code == 2


LONG_NAME = "fra-edge-gateway-01"  # 19 characters: longer than the old 16-character column


@respx.mock
def test_once_and_status_show_long_names_whole(tmp_path, capsys, no_secrets):
    _mock_apis()
    path = tmp_path / "config.yaml"
    path.write_text(
        f"database: {tmp_path / 'state.db'}\n"
        "checkhost: {min_request_gap_seconds: 0, poll_interval_seconds: 0, retries: 0}\n"
        "globalping: {enabled: false}\n"
        "servers:\n"
        "  - {name: fra-edge-gateway, ip: 203.0.113.10, ports: [443]}\n"
        f"  - {{name: {LONG_NAME}, ip: 198.51.100.11, ports: [443]}}\n"
    )
    assert main(["-c", str(path), "--once"]) == 0
    out = capsys.readouterr().out
    assert re.search(rf"^{LONG_NAME}\s+198\.51\.100\.11:443\s+OK\s", out, re.M)
    assert re.search(r"^fra-edge-gateway\s+203\.0\.113\.10:443\s+BLOCKED_RU\s", out, re.M)

    assert main(["-c", str(path), "status"]) == 0
    out = capsys.readouterr().out
    assert re.search(rf"^{LONG_NAME}\s+198\.51\.100\.11\s", out, re.M)
