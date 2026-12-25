"""The README and details pairs and the picture of an alert: what they show must be what the code says, with made-up
addresses only, and every link inside the repository must lead somewhere."""
import html
import importlib.util
import re
import struct
from pathlib import Path

import pytest

from rureach.classifier import Combined
from rureach.cli import build_parser
from rureach.config import Config, PortCheck, Server
from rureach.messages import transition_message
from rureach.models import Status
from rureach.statemachine import Transition
from rureach.wizard import INSTALL, MANUAL

ROOT = Path(__file__).resolve().parent.parent
READMES = ("README.md", "README.en.md")
DETAILS = ("docs/details.md", "docs/details.en.md")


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


@pytest.mark.parametrize("name", [*READMES, *DETAILS, "docs/alert.html", "config.example.yaml"])
def test_examples_use_documentation_addresses_and_networks(name):
    text = read(name)
    assert [n for n in re.findall(r"\bAS(\d+)", text) if not 64496 <= int(n) <= 64511] == []
    ips = set(re.findall(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])", text))
    local = {"127.0.0.1", "0.0.0.0", "1.1.1.1", "8.8.8.8"}
    assert [ip for ip in ips - local if not ip.startswith(("192.0.2.", "198.51.100.", "203.0.113."))] == []


def without_code(text: str) -> str:
    return re.sub(r"^```.*?^```$", "", text, flags=re.S | re.M)


def code_blocks(name: str) -> list[str]:
    return re.findall(r"^```\w*\n(.*?)^```$", read(name), re.S | re.M)


# ---------------------------------------------------------------- the pairs
def test_both_readmes_have_the_same_sections_and_commands():
    ru, en = (re.findall(r"^(#+) ", without_code(read(n)), re.M) for n in READMES)
    assert ru == en and len(ru) == 10
    assert code_blocks(READMES[0]) == code_blocks(READMES[1]) == [INSTALL + "\n"]
    ru, en = (re.findall(r"^\| `(rureach [a-z]+)", read(n), re.M) for n in READMES)
    assert ru == en == ["rureach status", "rureach add", "rureach remove", "rureach uninstall"]


def test_both_details_have_the_same_shape():
    def shape(name):
        text = read(name)
        code = "".join(code_blocks(name)).replace("<команда>", "<command>")
        return {
            "headings": re.findall(r"^(#+) ", without_code(text), re.M),
            "table rows": len(re.findall(r"^\|", without_code(text), re.M)),
            "list items": len(re.findall(r"^(?:-|\d+\.) ", without_code(text), re.M)),
            "code blocks": len(code_blocks(name)),
            "commands": re.findall(r"^(?:uvx|pipx|sudo|uv|rureach|bash|curl) .*?(?=\s+#|$)", code, re.M),
            "kuma": sorted(re.findall(r"\(https://github\.com/louislam/uptime-kuma([^)]*)\)", text)),
        }

    ru, en = (shape(n) for n in DETAILS)
    assert ru == en
    assert len(en["kuma"]) >= 10 and all(u == "" or "/2.5.13/" in u for u in en["kuma"])


# ---------------------------------------------------------------- what they say is what the code does
@pytest.mark.parametrize("name", READMES)
def test_alerts_are_called_in_the_table_as_they_are_in_telegram(name):
    server = Server("fra-1", "203.0.113.10", [PortCheck(443, primary=True)])
    titles = []
    for status in (Status.BLOCKED_RU, Status.SPLIT_RU, Status.PARTIAL_RU, Status.DOWN, Status.OK):
        old = Status.BLOCKED_RU if status is Status.OK else Status.OK
        text = transition_message(server, Transition(old, status, 0, 60), {443: Combined(status, [])}, Config([]).tz)
        titles.append(html.unescape(re.sub(r"<[^>]+>", "", text)).partition(": fra-1")[0])
    assert titles[0] == "🔴 Блокировка из РФ" and titles[4] == "🟢 Восстановлен"
    assert re.findall(r"^\| ([🔴🟠🟡⚫🟢] [^|(]+?) (?:\([^|]*\) )?\|", read(name), re.M) == titles


def test_the_time_of_the_summary_is_the_default():
    cfg = Config(servers=[])
    assert cfg.timezone == "Europe/Moscow"
    assert f"раз в день, в {cfg.daily_summary_time:%H:%M} по Москве, присылает сводку" in read("README.md")
    assert f"once a day, at {cfg.daily_summary_time:%H:%M} Moscow time" in read("README.en.md")


def test_the_translated_questions_are_the_ones_asked():
    """Placeholders of the code stand for anything."""
    source = "".join(read(f"src/rureach/{n}.py") for n in ("wizard", "dialog"))
    source = source.replace("{'минуты' if minutes == 1 else f'{minutes} минут'}", "минуты")
    for text in re.findall(r"^\| ([А-Я][^|]+) \| [A-Z]", read("README.en.md"), re.M):
        for part in re.split(r"https://\S+|[\d.]{7,}|порты? [\d и]+|«server-1»|Enter - да, N - нет:|открыт\w?", text):
            assert part.strip(" ,:.") in source, (text, part)


@pytest.mark.parametrize("name", DETAILS)
def test_details_show_the_unit_and_every_command(name):
    assert read("deploy/rureach.service") in code_blocks(name) and INSTALL + "\n" in code_blocks(name)
    commands = next(b for b in code_blocks(name) if b.startswith("rureach [-c config.yaml]"))
    (sub,) = [a for a in build_parser()._actions if a.dest == "cmd"]
    assert set(re.findall(r"^  ([a-z][a-z-]+)", commands, re.M)) == set(sub.choices)


@pytest.mark.parametrize("name", DETAILS)
def test_quick_check_commands_can_be_copied_one_by_one(name):
    blocks = code_blocks(name)
    assert "uvx rureach@latest check 203.0.113.10:443\n" in blocks and "pipx run rureach check 203.0.113.10:443\n" in blocks


# ---------------------------------------------------------------- links
def _anchor(heading: str) -> str:
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    return {_anchor(h) for h in re.findall(r"^#+ (.+)$", without_code(path.read_text(encoding="utf-8")), re.M)}


def _leads_somewhere(target: str, base: Path) -> bool | None:
    """None: a link to another site."""
    for prefix in ("https://github.com/umbrella-at/rureach/blob/main/", "https://raw.githubusercontent.com/umbrella-at/rureach/main/"):
        if target.startswith(prefix):
            target, base = target.removeprefix(prefix), ROOT / "README.md"
    if target.startswith(("http://", "https://", "mailto:")):
        return None
    file, _, anchor = target.partition("#")
    path = (base.parent / file).resolve() if file else base
    return path.is_file() and path.is_relative_to(ROOT) and (not anchor or anchor in _anchors(path))


@pytest.mark.parametrize(("name", "at_least"), [("README.md", 4), ("README.en.md", 4), (DETAILS[0], 25), (DETAILS[1], 25)])
def test_links_inside_the_repository_lead_somewhere(name, at_least):
    text = read(name)
    targets = re.findall(r"\]\(([^)\s]+)\)", text) + re.findall(r'<img src="([^"]+)"', text)
    found = {t: _leads_somewhere(t, ROOT / name) for t in targets}
    assert [t for t, ok in found.items() if ok is False] == []
    assert sum(ok is True for ok in found.values()) >= at_least


def test_a_wrong_link_would_be_noticed():
    base = ROOT / "docs/details.md"
    assert _leads_somewhere("#нет-такого", base) is False and _leads_somewhere("../README.ru.md", base) is False
    assert _leads_somewhere("details.en.md#quick-check", base) is True


def test_the_links_the_program_shows():
    get_sh = re.search(r"^    local manual=(\S+)$", read("deploy/get.sh"), re.M).group(1)
    assert get_sh == MANUAL and _leads_somewhere(MANUAL, ROOT / "README.md") is True
