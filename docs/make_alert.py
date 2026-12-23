"""Builds docs/alert.html and docs/alert.png: the picture of an alert and its all-clear in the README.

The texts come from rureach.messages. The server, addresses, networks and times are made up: documentation
addresses (RFC 5737) and AS numbers (RFC 5398). tests/test_docs.py checks that alert.html still says what the code says.

    uv run python docs/make_alert.py            # alert.html, then alert.png with headless Chrome
    CHROME=/path/to/chrome uv run python docs/make_alert.py
"""
from __future__ import annotations

import os
import shutil
import struct
import subprocess
import tempfile
import zlib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from rureach.classifier import classify_source, combine
from rureach.config import PortCheck, Server
from rureach.messages import transition_message
from rureach.models import NodeResult, SourceResult, Status
from rureach.statemachine import Transition

DOCS = Path(__file__).resolve().parent
TZ = ZoneInfo("Europe/Moscow")
SERVER = Server("fra-1", "203.0.113.10", [PortCheck(443, primary=True)], tags=["web", "de"])
WIDTH = 440  # CSS pixels; the picture has twice as many, so that it stays sharp and readable on a phone

PAGE = """<!doctype html>
<html lang="ru">
<meta charset="utf-8">
<title>rureach: alert and all-clear</title>
<style>
body {{ margin: 0; padding: 14px; width: {body}px; box-sizing: border-box; background: #e9edf1; color: #16191d;
  font: 14.5px/1.42 -apple-system, "Segoe UI", Roboto, "Noto Sans", sans-serif; }}
.message {{ background: #fff; border-radius: 12px; padding: 11px 14px; white-space: pre-wrap; overflow-wrap: anywhere; }}
.message + .message {{ margin-top: 10px; }}
code {{ font: 13px ui-monospace, Menlo, Consolas, monospace; }}
a {{ color: #1f6fb5; text-decoration: none; }}
</style>
{messages}
</html>
"""


def _checkhost(ok: bool) -> SourceResult:
    ru = [("ru1", "Moscow", "AS64496", 38.0), ("ru2", "Moscow", "AS64497", 41.0), ("ru3", "Saint Petersburg", "AS64498", 33.0)]
    nodes = [NodeResult(n, ok, "ru", None if ok else "Connection timed out", rtt if ok else None, city, asn) for n, city, asn, rtt in ru]
    nodes.append(NodeResult("de1", True, "de", None, 21.0, "Nuremberg", "AS64510"))
    return SourceResult("checkhost", SERVER.ip, 443, {n.node_id: n for n in nodes}, link="https://report.invalid/checkhost/fra-1")


def _globalping(ok: bool) -> SourceResult:
    ru = [("Moscow", "Example Home", "AS64499"), ("Kazan", "Example Mobile", "AS64500"), ("Moscow", "Example Cloud", "AS64501")]
    nodes = [NodeResult(f"gp{i}", ok, "ru", None if ok else "нет ответа (0/3)", 40.0 if ok else None, city, asn, net)
             for i, (city, net, asn) in enumerate(ru)]
    nodes.append(NodeResult("gp3", True, "de", None, 7.8, "Falkenstein", "AS64511", "Example Hosting"))
    return SourceResult("globalping", SERVER.ip, 443, {n.node_id: n for n in nodes}, link="https://report.invalid/globalping/fra-1")


def example_messages() -> list[str]:
    """The alert and the all-clear exactly as rureach would send them."""
    start = datetime(2026, 9, 25, 17, 42, tzinfo=TZ).timestamp()
    end = datetime(2026, 9, 25, 20, 54, tzinfo=TZ).timestamp()
    out = []
    for ok, event in (
        (False, Transition(Status.OK, Status.BLOCKED_RU, start)),
        (True, Transition(Status.BLOCKED_RU, Status.OK, end, downtime=end - start)),
    ):
        combined = combine([classify_source(_checkhost(ok), min_ru=2), classify_source(_globalping(ok), min_ru=2)])
        out.append(transition_message(SERVER, event, {443: combined}, TZ))
    return out


def page() -> str:
    return PAGE.format(body=WIDTH, messages="\n".join(f'<div class="message">{m}</div>' for m in example_messages()))


def _chunks(png: bytes):
    pos = 8
    while pos < len(png):
        size = struct.unpack(">I", png[pos:pos + 4])[0]
        yield png[pos + 4:pos + 8], png[pos + 8:pos + 8 + size]
        pos += size + 12


def strip_metadata(png: bytes) -> bytes:
    """Only the chunks a picture needs: no text, EXIF, time or colour profile."""
    out = png[:8]
    for kind, data in _chunks(png):
        if kind in (b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND"):
            out += struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return out


def render(html: Path, png: Path) -> None:
    mac = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    chrome = os.environ.get("CHROME") or shutil.which("google-chrome") or shutil.which("chromium") or mac
    with tempfile.TemporaryDirectory() as tmp:
        base = [chrome, "--headless=new", f"--user-data-dir={tmp}/profile", "--no-first-run", "--hide-scrollbars",
                "--force-device-scale-factor=2"]

        def run(*args: str) -> str:
            return subprocess.run([*base, *args], capture_output=True, text=True, check=True, timeout=60).stdout

        probe = Path(tmp) / "probe.html"  # the height of the page depends on the fonts: measure it first
        probe.write_text(html.read_text(encoding="utf-8").replace(
            "</html>", "<script>document.title = 'height=' + Math.ceil(document.body.getBoundingClientRect().height)</script></html>"),
            encoding="utf-8")
        dom = run(f"--window-size={WIDTH},2000", "--dump-dom", probe.as_uri())
        height = int(dom.split("height=")[1].split("<")[0])
        shot = Path(tmp) / "shot.png"
        run(f"--window-size={WIDTH},{height}", f"--screenshot={shot}", html.as_uri())
        png.write_bytes(strip_metadata(shot.read_bytes()))


if __name__ == "__main__":
    (DOCS / "alert.html").write_text(page(), encoding="utf-8")
    render(DOCS / "alert.html", DOCS / "alert.png")
