"""SQLite: check history, confirmed state, Globalping budget spending."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from .models import Status
from .statemachine import ServerState

SCHEMA = """
CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    server TEXT NOT NULL,
    ip TEXT NOT NULL,
    port INTEGER NOT NULL,
    source TEXT NOT NULL,          -- checkhost | globalping | combined
    nodes_json TEXT NOT NULL,      -- raw node/probe results
    verdict TEXT NOT NULL,         -- final status
    reason TEXT,
    link TEXT,
    measurement_id TEXT,
    tests_spent INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS checks_ts ON checks(ts);
CREATE INDEX IF NOT EXISTS checks_server ON checks(server, source, ts);

CREATE TABLE IF NOT EXISTS state (
    server TEXT PRIMARY KEY,
    state TEXT,
    since REAL,
    candidate TEXT,
    candidate_count INTEGER NOT NULL DEFAULT 0,
    candidate_since REAL,
    problem_since REAL,
    last_success_at REAL,
    ports_json TEXT,               -- last combined status per port
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS gp_spend (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    tests INTEGER NOT NULL,
    priority TEXT NOT NULL,
    measurement_id TEXT
);
CREATE INDEX IF NOT EXISTS gp_spend_ts ON gp_spend(ts);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def _st(v: str | None) -> Status | None:
    return Status(v) if v else None


class Store:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # --- checks ---
    def add_check(
        self,
        *,
        server: str,
        ip: str,
        port: int,
        source: str,
        nodes: Any,
        verdict: Status | str,
        reason: str = "",
        link: str | None = None,
        measurement_id: str | None = None,
        tests_spent: int = 0,
        ts: float | None = None,
    ) -> None:
        self.db.execute(
            "INSERT INTO checks(ts, server, ip, port, source, nodes_json, verdict, reason, link, measurement_id, tests_spent)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                ts or time.time(),
                server,
                ip,
                port,
                source,
                json.dumps(nodes, ensure_ascii=False),
                str(verdict),
                reason,
                link,
                measurement_id,
                tests_spent,
            ),
        )

    def last_check(self, server: str, source: str, port: int | None = None) -> sqlite3.Row | None:
        q = "SELECT * FROM checks WHERE server=? AND source=?"
        args: list[Any] = [server, source]
        if port is not None:
            q += " AND port=?"
            args.append(port)
        return self.db.execute(q + " ORDER BY ts DESC LIMIT 1", args).fetchone()

    def cleanup(self, older_than: float) -> int:
        cur = self.db.execute("DELETE FROM checks WHERE ts < ?", (older_than,))
        self.db.execute("DELETE FROM gp_spend WHERE ts < ?", (time.time() - 2 * 3600,))
        return cur.rowcount

    # --- state ---
    def get_state(self, server: str) -> tuple[ServerState, dict[int, Status]]:
        row = self.db.execute("SELECT * FROM state WHERE server=?", (server,)).fetchone()
        if row is None:
            return ServerState(), {}
        ports = {int(k): Status(v) for k, v in json.loads(row["ports_json"] or "{}").items()}
        return (
            ServerState(
                state=_st(row["state"]),
                since=row["since"],
                candidate=_st(row["candidate"]),
                candidate_count=row["candidate_count"],
                candidate_since=row["candidate_since"],
                problem_since=row["problem_since"],
                last_success_at=row["last_success_at"],
            ),
            ports,
        )

    def save_state(self, server: str, st: ServerState, ports: dict[int, Status]) -> None:
        self.db.execute(
            "INSERT INTO state(server, state, since, candidate, candidate_count, candidate_since, problem_since,"
            " last_success_at, ports_json, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(server) DO UPDATE SET state=excluded.state, since=excluded.since,"
            " candidate=excluded.candidate, candidate_count=excluded.candidate_count,"
            " candidate_since=excluded.candidate_since, problem_since=excluded.problem_since,"
            " last_success_at=excluded.last_success_at, ports_json=excluded.ports_json, updated_at=excluded.updated_at",
            (
                server,
                st.state.value if st.state else None,
                st.since,
                st.candidate.value if st.candidate else None,
                st.candidate_count,
                st.candidate_since,
                st.problem_since,
                st.last_success_at,
                json.dumps({str(k): v.value for k, v in ports.items()}),
                time.time(),
            ),
        )

    def forget_servers_except(self, names: list[str]) -> list[str]:
        """Drop the state of servers that are no longer in the config; returns their names. The history stays."""
        keep = set(names)
        known = {r["server"] for r in self.db.execute("SELECT server FROM state")}
        for prefix in ("alert:", "confirmed_ports:"):
            rows = self.db.execute("SELECT key FROM meta WHERE substr(key, 1, ?) = ?", (len(prefix), prefix))
            known |= {r["key"][len(prefix):] for r in rows}
        gone = sorted(known - keep)
        for name in gone:
            self.db.execute("DELETE FROM state WHERE server=?", (name,))
            self.db.execute("DELETE FROM meta WHERE key IN (?, ?)", (f"alert:{name}", f"confirmed_ports:{name}"))
        return gone

    # --- Globalping budget ---
    def add_spend(self, tests: int, priority: str, measurement_id: str | None, ts: float | None = None) -> None:
        self.db.execute(
            "INSERT INTO gp_spend(ts, tests, priority, measurement_id) VALUES (?,?,?,?)",
            (ts or time.time(), tests, priority, measurement_id),
        )

    def spent_since(self, since: float) -> int:
        return int(self.db.execute("SELECT COALESCE(SUM(tests),0) FROM gp_spend WHERE ts >= ?", (since,)).fetchone()[0])

    def spend_breakdown(self, since: float) -> dict[str, int]:
        rows = self.db.execute(
            "SELECT priority, SUM(tests) AS t FROM gp_spend WHERE ts >= ? GROUP BY priority", (since,)
        ).fetchall()
        return {r["priority"]: int(r["t"]) for r in rows}

    def checkhost_failures_since(self, since: float) -> dict[str, tuple[int, int]]:
        """server -> (check-host checks with a problem, checks with data)."""
        rows = self.db.execute(
            "SELECT server, SUM(verdict NOT IN ('OK','UNKNOWN')) AS bad, SUM(verdict != 'UNKNOWN') AS total"
            " FROM checks WHERE source='checkhost' AND ts >= ? GROUP BY server",
            (since,),
        ).fetchall()
        return {r["server"]: (int(r["bad"]), int(r["total"])) for r in rows}

    def checkhost_answers_since(self, since: float) -> list[tuple[float, bool, bool]]:
        """(ts, check-host answered, the verdict is known) per check, oldest first.

        IPv6 targets are left out: check-host cannot check them, they say nothing about it.
        """
        rows = self.db.execute(
            "SELECT ts, substr(nodes_json, 1, 8) = '{\"nodes\"' AS answered, verdict != 'UNKNOWN' AS known"
            " FROM checks WHERE source='checkhost' AND ts > ? AND instr(ip, ':') = 0 ORDER BY ts, id",
            (since,),
        ).fetchall()
        return [(r["ts"], bool(r["answered"]), bool(r["known"])) for r in rows]

    @staticmethod
    def _networks(nodes_json: str) -> list[str] | None:
        """None: written before 0.5.0, which did not record them."""
        return json.loads(nodes_json).get("networks")

    def last_failed_networks(self, server: str, port: int) -> list[str] | None:
        """Failed Russian networks of the last combined result that had a verdict."""
        row = self.db.execute(
            "SELECT nodes_json FROM checks WHERE server=? AND source='combined' AND port=? AND verdict != 'UNKNOWN'"
            " ORDER BY ts DESC, id DESC LIMIT 1",
            (server, port),
        ).fetchone()
        return self._networks(row["nodes_json"]) if row else None

    def combined_since(self, since: float) -> list[tuple[str, float, int, Status, list[str] | None]]:
        """(server, ts, port, class, failed networks); all ports of one check have the same ts."""
        rows = self.db.execute(
            "SELECT server, ts, port, verdict, nodes_json FROM checks WHERE source='combined' AND ts >= ? ORDER BY ts, id",
            (since,),
        ).fetchall()
        return [(r["server"], r["ts"], r["port"], Status(r["verdict"]), self._networks(r["nodes_json"])) for r in rows]

    # --- meta ---
    def get_meta(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_meta(self, key: str, value: Any) -> None:
        self.db.execute(
            "INSERT INTO meta(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )
