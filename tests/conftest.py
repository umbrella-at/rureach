import json
import socket
from pathlib import Path

import pytest

from rureach.models import SourceResult
from rureach.sources.checkhost import parse_result, parse_start_nodes
from rureach.sources.globalping import parse_measurement

FIX = Path(__file__).parent / "fixtures"


def load(rel: str) -> dict:
    return json.loads((FIX / rel).read_text(encoding="utf-8"))


def ch_result(name: str, snapshot: int = -1, final: bool = True) -> SourceResult:
    """SourceResult from a check-host fixture (check-tcp response + check-result snapshot)."""
    d = load(f"checkhost/{name}.json")
    info = parse_start_nodes(d["start"]["nodes"])
    nodes = list(info)
    parsed = parse_result(d["snapshots"][snapshot], nodes, info, final=final)
    return SourceResult(
        source="checkhost",
        ip=d["target"].split(":")[0],
        port=int(d["target"].split(":")[1]),
        nodes={k: v for k, v in parsed.items() if v is not None},
        link=d["start"].get("permanent_link"),
    )


def gp_result(name: str) -> SourceResult:
    d = load(f"globalping/{name}.json")
    body = d["final"]
    return SourceResult(
        source="globalping",
        ip=body.get("target", ""),
        port=443,
        nodes=parse_measurement(body),
        measurement_id=body["id"],
        link=f"https://globalping.io/?measurement={body['id']}",
        tests_spent=len(body["results"]),
    )


@pytest.fixture
def fixtures_dir() -> Path:
    return FIX


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Tests never reach the network: HTTP goes through respx or fake sources.

    Any TCP connect raises, so a test that forgot a mock fails instead of calling a real API.
    Unix sockets stay allowed (the event loop does not need them on Linux and macOS, but harmless).
    """
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def refuse(address):
        raise RuntimeError(f"network access in tests: {address!r}")

    def connect(self, address):
        return real_connect(self, address) if self.family == socket.AF_UNIX else refuse(address)

    def connect_ex(self, address):
        return real_connect_ex(self, address) if self.family == socket.AF_UNIX else refuse(address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
