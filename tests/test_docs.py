"""The README pair and the picture of an alert: what they show must be what the code says, with made-up addresses only."""
import html
import importlib.util
import re
import struct
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
READMES = ("README.md", "README.ru.md")


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def make_alert():
    spec = importlib.util.spec_from_file_location("make_alert", ROOT / "docs" / "make_alert.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_picture_source_says_what_the_code_says(make_alert):
    """docs/alert.html against rureach.messages. If this fails: uv run python docs/make_alert.py, and look at the picture."""
    shown = re.findall(r'<div class="message">(.*?)</div>', read("docs/alert.html"), re.S)
    assert shown == make_alert.example_messages()
    alert, clear = (html.unescape(re.sub(r"<[^>]+>", "", m)) for m in shown)
    assert alert.startswith("🔴 Блокировка из РФ: fra-1\nподтверждено 2 источниками\n203.0.113.10 · web, de\nс 25.09 17:42\n")
    assert clear.startswith("🟢 Восстановлен: fra-1\n203.0.113.10 · web, de\nпростой: 3 ч 12 мин (было: BLOCKED_RU)\n")


def test_picture_has_no_metadata_and_is_wide_enough_for_a_phone():
    png = (ROOT / "docs" / "alert.png").read_bytes()
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    kinds, pos = [], 8
    while pos < len(png):
        size = struct.unpack(">I", png[pos:pos + 4])[0]
        kinds.append(png[pos + 4:pos + 8])
        pos += size + 12
    assert pos == len(png)  # nothing after the last chunk
    assert set(kinds) == {b"IHDR", b"IDAT", b"IEND"}  # no tEXt, iTXt, zTXt, eXIf, tIME, iCCP
    assert struct.unpack(">I", png[16:20])[0] == 880


@pytest.mark.parametrize("name", [*READMES, "docs/alert.html", "config.example.yaml"])
def test_examples_use_documentation_addresses_and_networks(name):
    text = read(name)
    assert [n for n in re.findall(r"\bAS(\d+)", text) if not 64496 <= int(n) <= 64511] == []
    ips = set(re.findall(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])", text))
    local = {"127.0.0.1", "0.0.0.0", "1.1.1.1", "8.8.8.8"}
    assert [ip for ip in ips - local if not ip.startswith(("192.0.2.", "198.51.100.", "203.0.113."))] == []


def test_both_readmes_have_the_same_sections():
    def shape(name):
        text = read(name)
        prose = re.sub(r"^```.*?^```$", "", text, flags=re.S | re.M)
        same_words = text.replace("ФАЙЛ", "FILE").replace("<команда>", "<command>")
        return {
            "headings": re.findall(r"^(#+) ", prose, re.M),
            "table rows": len(re.findall(r"^\|", prose, re.M)),
            "code blocks": len(re.findall(r"^```", text, re.M)),
            "commands": re.findall(r"^(?:uvx|pipx|sudo|uv|rureach) .*?(?=\s+#|$)", same_words, re.M),
            "kuma": sorted(re.findall(r"\(https://github\.com/louislam/uptime-kuma([^)]*)\)", text)),
        }

    en, ru = (shape(n) for n in READMES)
    assert en == ru
    assert len(en["kuma"]) >= 10 and all(u == "" or "/2.5.13/" in u for u in en["kuma"])


@pytest.mark.parametrize(
    ("name", "purpose", "blind"),
    [
        ("README.md", "Shows whether your server is blocked", "**What rureach does not see.** It checks only that a TCP connection"),
        ("README.ru.md", "Показывает, заблокирован ваш сервер", "**Чего rureach не видит.** Проверяется только установка TCP-соединения"),
    ],
)
def test_first_screen(name, purpose, blind):
    """The command and its answer stand above the picture: it is tall and pushes everything below it off the screen."""
    first = read(name).split("\n## ")[0]
    parts = (purpose, "uvx rureach@latest check 203.0.113.10:443", "BLOCKED_RU  check-host", "docs/alert.png", "| `OK` |", blind)
    assert [first.count(p) for p in parts] == [1] * len(parts)
    order = [first.index(p) for p in parts]
    assert order == sorted(order)
    assert "GLOBALPING_TOKEN" not in first and "--env" not in first and "IPv6" not in first


def _anchor(heading: str) -> str:
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def test_links_inside_the_repository_lead_somewhere():
    blob, raw = "https://github.com/umbrella-at/rureach", "https://raw.githubusercontent.com/umbrella-at/rureach/main/"
    for name in READMES:
        text = read(name)
        anchors = {_anchor(h) for h in re.findall(r"^#+ (.+)$", re.sub(r"^```.*?^```$", "", text, flags=re.S | re.M), re.M)}
        targets = re.findall(r"\]\(([^)\s]+)\)", text) + re.findall(r'<img src="([^"]+)"', text)
        checked = 0
        for t in targets:
            t = t.removeprefix(raw).removeprefix(f"{blob}/blob/main/")
            t = t.removeprefix(blob) if t.startswith(f"{blob}#") else t
            if t.startswith("#"):
                assert t[1:] in anchors, (name, t)
            elif not t.startswith(("http://", "https://", "mailto:")):
                assert (ROOT / t.split("#")[0]).is_file(), (name, t)
            else:
                continue
            checked += 1
        assert checked >= 14, (name, checked)
