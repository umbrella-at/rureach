"""rureach add and remove on a config written by hand: every byte that is not about the server stays."""
import difflib

import pytest
import yaml

from rureach.config import Server, parse_config
from rureach.configedit import CannotEdit, _check, add_server, remove_server

BY_HAND = """\
# мой конфиг
interval_minutes: 10   # не трогать
servers:
  # Франкфурт
  - name: fra-1   # главный
    ip: 203.0.113.10
    tags: [web, de]
    checks:
      - {proto: tcp, port: 443, primary: true}

      # ssh
      - {proto: tcp, port: 22}

  # Амстердам
  -   ports: [443,
              80]  # сначала порты
      name: ams-2
      ip: 198.51.100.20
# после списка

alert_min_networks: 2
database: /var/lib/rureach/state.db
"""
LAYOUTS = {
    "by hand": BY_HAND,
    "no indent": "servers:\n- name: a\n  ip: 203.0.113.1\n  ports: [1]\n- name: b\n  ip: 203.0.113.2\n  ports: [2]\ndatabase: x\n",
    "deep indent": "database: x\nservers:\n      - name: a\n        ip: 203.0.113.1\n        ports: [1]\n",
    "wide dash": "servers:\n  -   name: a\n      ip: 203.0.113.1\n      ports: [1]\n",
    "dash on its own line": "servers:\n  -\n    name: a\n    ip: 203.0.113.1\n    ports:\n      - 1\n      - 2\n",
    "flow item": "servers:\n  - {name: a, ip: 203.0.113.1, ports: [1]}\n",
    "no line break at the end": "database: x\nservers:\n  - name: a\n    ip: 203.0.113.1\n    ports: [1]",
    "windows": BY_HAND.replace("\n", "\r\n"),
    "comment at the end": "servers:\n  - name: a\n    ip: 203.0.113.1\n    ports: [1]  # tail\n    # inside\n  # after\n\n# end",
    "block text": "servers:\n  - ip: 203.0.113.1\n    ports: [1]\n    name: |-\n      a\ndatabase: x\n",
}


def changed(old: str, new: str) -> list[str]:
    return [line for line in difflib.ndiff(old.splitlines(keepends=True), new.splitlines(keepends=True)) if line[0] in "+-"]


@pytest.mark.parametrize("layout", LAYOUTS)
def test_add_touches_nothing_else_and_remove_undoes_it(layout):
    text = LAYOUTS[layout]
    new = add_server(text, "новый", "203.0.113.77", [443, 8443])
    end = "\n" if layout != "no line break at the end" else ""
    if end:
        diff = changed(text, new)
        assert len(diff) == 3 and all(line.startswith("+") for line in diff)
        assert all(line.endswith("\r\n" if layout == "windows" else "\n") for line in diff)
    servers = parse_config(new).servers
    assert [s.name for s in servers] == [s.name for s in parse_config(text).servers] + ["новый"]
    assert (servers[-1].ip, servers[-1].ports) == ("203.0.113.77", [443, 8443])
    assert remove_server(new, servers[-1]) == text


def test_added_lines_follow_the_look_of_the_list():
    assert "      ip: 198.51.100.20\n  -   name: x\n      ip: 203.0.113.77\n      ports: [443]\n# после списка\n" in add_server(
        BY_HAND, "x", "203.0.113.77", [443]
    )


@pytest.mark.parametrize(("name", "lines"), [
    ("fra-1", ["- " + line for line in BY_HAND.splitlines()[4:12]]),
    ("ams-2", ["- " + line for line in BY_HAND.splitlines()[14:18]]),
])
def test_remove_takes_only_the_lines_of_the_server(name, lines):
    server = next(s for s in parse_config(BY_HAND).servers if s.name == name)
    new = remove_server(BY_HAND, server)
    assert [line.rstrip("\n") for line in changed(BY_HAND, new)] == lines
    assert [s.name for s in parse_config(new).servers] == [{"fra-1": "ams-2", "ams-2": "fra-1"}[name]]


@pytest.mark.parametrize(("text", "why"), [
    ("servers: [{name: a, ip: 203.0.113.1, ports: [1]}]\n", "в одну строку или пуст"),
    ("{servers: [{name: a, ip: 203.0.113.1, ports: [1]}]}\n", "в необычной форме"),
    ("database: x\n", "нет списка servers"),
    ("servers: []\n", "в одну строку или пуст"),
    ("\ufeffservers:\n  - {name: a, ip: 203.0.113.1, ports: [1]}\n", "BOM"),
    ("servers: &s\n  - {name: a, ip: 203.0.113.1, ports: [1]}\nservers: *s\n", "дважды"),
    ("servers:\n  - {name: a, ip: 203.0.113.1, ports: [1]}\n  - [\n", "не читается как YAML"),
], ids=["one line", "all in braces", "no list", "empty", "bom", "twice", "broken"])
def test_unclear_place_is_refused(text, why):
    with pytest.raises(CannotEdit, match=why):
        add_server(text, "x", "203.0.113.77", [443])


@pytest.mark.parametrize(("old", "new"), [
    ("interval_minutes: 10   # не трогать", "interval_minutes: 20   # не трогать"),
    ("alert_min_networks: 2\n", ""),
    ("    ip: 203.0.113.10\n", "    ip: 203.0.113.11\n"),
    ("alert_min_networks: 2\ndatabase: /var/lib/rureach/state.db\n", "database: /var/lib/rureach/state.db\nalert_min_networks: 2\n"),
], ids=["another value", "a lost setting", "another server", "another order"])
def test_the_last_check_sees_any_other_change(old, new):
    """The net under both edits: no known config gets this far, so it is tried on wrong results made here."""
    assert BY_HAND.count(old) == 1
    servers = yaml.safe_load(BY_HAND)["servers"]
    _check(BY_HAND, BY_HAND, servers)
    with pytest.raises(CannotEdit, match="правка задела бы другие настройки"):
        _check(BY_HAND, BY_HAND.replace(old, new), servers)


def test_server_others_depend_on_is_not_removed():
    text = "servers:\n  - &base\n    name: a\n    ip: 203.0.113.1\n    ports: [1]\n  - <<: *base\n    name: b\n    ip: 203.0.113.2\n"
    a, b = parse_config(text).servers
    with pytest.raises(CannotEdit):
        remove_server(text, a)
    assert [s.name for s in parse_config(remove_server(text, b)).servers] == ["a"]


def test_name_taken_twice_or_absent_is_refused():
    with pytest.raises(CannotEdit):
        add_server(BY_HAND, "fra-1", "203.0.113.77", [443])
    with pytest.raises(CannotEdit):
        remove_server(BY_HAND, Server("нет", "203.0.113.1", []))


@pytest.mark.parametrize("name", ["yes", "null", "123", "1e3", "0x1f", "a#b", "-a", "{x}", "мой-сервер", "&a", "*a", "'", '"'])
def test_any_name_is_read_back_as_the_same_text(name):
    assert yaml.safe_load(add_server(LAYOUTS["wide dash"], name, "203.0.113.77", [443]))["servers"][-1]["name"] == name
