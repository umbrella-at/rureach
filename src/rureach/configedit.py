"""Adding and removing one server in a config.yaml written by hand: every other byte stays as it was.

The YAML parser only tells where things are; the text itself is cut and pasted, never written out again.
Each edit is then checked by parsing both texts: the only difference may be the server in question.
What cannot be edited safely raises CannotEdit, and the file is left alone.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

import yaml

from .config import ConfigError, Server, parse_config

PLAIN_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
YAML_WORDS = {"y", "n", "yes", "no", "on", "off", "true", "false", "null"}


class CannotEdit(Exception):
    """The place for the change is not clear. The text says why, in words for the person."""


@dataclass
class _Item:
    name: str
    start: int  # index of the first character of the line with the dash
    end: int  # index just after the last line of the server, its line break included


def _quote(name: str) -> str:
    if PLAIN_NAME.fullmatch(name) and name.lower() not in YAML_WORDS:
        return name
    return json.dumps(name, ensure_ascii=False)


def server_lines(name: str, ip: str, ports: list[int], indent: int = 2, inner: int = 2) -> list[str]:
    """A server in the short form of the config. inner: how far the keys stand from the dash."""
    pad, dash = " " * indent, "-" + " " * (inner - 1)
    return [f"{pad}{dash}name: {_quote(name)}", f"{pad}{' ' * inner}ip: {ip}", f"{pad}{' ' * inner}ports: [{', '.join(map(str, ports))}]"]


def _last_content(node: yaml.Node) -> int:
    """Index just after the last character of a node: end_mark of a block collection lies after the comments that follow it."""
    if isinstance(node, yaml.CollectionNode) and not node.flow_style and node.value:
        last = node.value[-1]
        return _last_content(last[1] if isinstance(last, tuple) else last)
    return node.end_mark.index


def _line_start(text: str, index: int) -> int:
    return text.rfind("\n", 0, index) + 1


def _line_end(text: str, index: int) -> int:
    """After the line break of the line, or the end of the text."""
    if index > 0 and text[index - 1] == "\n":  # a block scalar ends with its own line break
        return index
    found = text.find("\n", index)
    return len(text) if found < 0 else found + 1


def _locate(text: str) -> tuple[yaml.SequenceNode, list[_Item]]:
    if text.startswith("\ufeff"):
        raise CannotEdit("файл начинается с невидимой метки BOM")
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError as e:
        raise CannotEdit("файл не читается как YAML") from e
    if not isinstance(root, yaml.MappingNode) or root.flow_style:
        raise CannotEdit("настройки записаны в необычной форме")
    found = [v for k, v in root.value if isinstance(k, yaml.ScalarNode) and k.value == "servers"]
    if len(found) != 1:
        raise CannotEdit("в файле нет списка servers" if not found else "список servers встречается дважды")
    seq = found[0]
    if not isinstance(seq, yaml.SequenceNode) or seq.flow_style or not seq.value:
        raise CannotEdit("список servers записан в одну строку или пуст")
    items = []
    for node in seq.value:
        if not isinstance(node, yaml.MappingNode):
            raise CannotEdit("в списке servers есть не сервер")
        name = next((v.value for k, v in node.value if k.value == "name" and isinstance(v, yaml.ScalarNode)), "")
        # the dash stands on the line of the first key or on a line above it, always in the column of the list
        start = _line_start(text, node.start_mark.index)
        while text[start:].split("\n", 1)[0][: seq.start_mark.column + 1].strip() != "-":
            if start == 0:
                raise CannotEdit("не нашлось начало сервера")
            start = _line_start(text, start - 1)
        items.append(_Item(name, start, _line_end(text, _last_content(node))))
    return seq, items


def _check(old: str, new: str, servers: list[Any]) -> None:
    """The new text must mean the old settings with exactly this list of servers, and must load."""
    try:
        before, after = yaml.safe_load(old), yaml.safe_load(new)
        parse_config(new)
    except (yaml.YAMLError, ConfigError, ValueError) as e:
        raise CannotEdit("после правки файл не читается") from e
    if after != {**before, "servers": servers} or list(after) != list(before):
        raise CannotEdit("правка задела бы другие настройки")


def add_server(text: str, name: str, ip: str, ports: list[int]) -> str:
    seq, items = _locate(text)
    last_node = seq.value[-1]
    dash = seq.start_mark.column
    inner = last_node.start_mark.column - dash if not last_node.flow_style else 2
    if inner < 2 or text[items[-1].start:].split("\n", 1)[0].strip() == "-":  # the dash stands on a line of its own
        inner = 2
    eol = "\r\n" if "\r\n" in text else "\n"
    block = eol.join(server_lines(name, ip, ports, dash, inner))
    at = items[-1].end
    # a file without a line break at its end stays without it
    new = text[:at] + (block + eol if text[:at].endswith("\n") else eol + block) + text[at:]
    _check(text, new, [*yaml.safe_load(text)["servers"], {"name": name, "ip": ip, "ports": ports}])
    return new


def remove_server(text: str, server: Server) -> str:
    _, items = _locate(text)
    index = [i for i, item in enumerate(items) if item.name == server.name]
    if len(index) != 1:
        raise CannotEdit(f"сервер {server.name} записан в необычной форме")
    start, end = items[index[0]].start, items[index[0]].end
    if end == len(text) and not text.endswith("\n") and start > 0:  # the last line has no line break: take the one before
        start -= 2 if text[:start].endswith("\r\n") else 1
    new = text[:start] + text[end:]
    raw = yaml.safe_load(text)["servers"]
    _check(text, new, raw[: index[0]] + raw[index[0] + 1:])
    return new
