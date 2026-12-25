"""One monitor per database, and root kept away from a database of another user."""
import os
import re
import select
import signal
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import respx

from rureach import cli, guard
from rureach.cli import main

# A first monitor in its own process: the real `rureach run` (config, lock, database), only Monitor.run
# is replaced so that it makes no requests and waits to be stopped. It also exits when its stdin closes,
# so it cannot outlive a test process that was killed before the fixture could stop it.
FIRST_MONITOR = """
import asyncio, os, sys, threading
from rureach import cli

def exit_with_the_test():
    sys.stdin.read()
    os._exit(3)

async def wait_forever(self):
    threading.Thread(target=exit_with_the_test, daemon=True).start()
    print("monitor started", flush=True)
    await asyncio.sleep(3600)

cli.Monitor.run = wait_forever
sys.exit(cli.main(sys.argv[1:]))
"""


@pytest.fixture
def config(tmp_path, monkeypatch):
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "GLOBALPING_TOKEN", "HEARTBEAT_URL", "RUREACH_ENV"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "db").mkdir()
    path = tmp_path / "config.yaml"
    path.write_text(
        f"database: {tmp_path / 'db' / 'state.db'}\n"
        "servers:\n  - {name: fra-1, ip: 203.0.113.10, ports: [443]}\n"
        "checkhost: {retries: 0, min_request_gap_seconds: 0, poll_interval_seconds: 0}\n"
    )
    return path


@pytest.fixture
def started(monkeypatch):
    """Monitor.run of this process: records that the monitor got past every check, makes no request."""
    calls = []

    async def record(self):
        calls.append(os.getpid())

    monkeypatch.setattr(cli.Monitor, "run", record)
    return calls


@pytest.fixture
def first_monitor(config):
    procs = []

    def start() -> subprocess.Popen:
        env = {k: v for k, v in os.environ.items() if k not in ("GLOBALPING_TOKEN", "TELEGRAM_BOT_TOKEN", "RUREACH_ENV")}
        proc = subprocess.Popen(
            [sys.executable, "-c", FIRST_MONITOR, "-c", str(config), "--dry-run", "run"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
            start_new_session=True,
        )
        procs.append(proc)
        ready, _, _ = select.select([proc.stdout], [], [], 20)
        line = proc.stdout.readline() if ready else ""
        assert line.strip() == "monitor started", f"first monitor did not start: {line!r} {proc.poll()}"
        return proc

    yield start
    for proc in procs:  # its own process group: nothing it started outlives the test
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            pipe.close()


def second_run(config) -> int:
    """`rureach run` in this process; any HTTP request at all would be recorded by the catch-all route.

    A run that waits for the lock instead of refusing is stopped after 20 s and fails the test.
    """

    def waited(signum, frame):
        raise TimeoutError("rureach run waited for the lock instead of refusing")

    previous = signal.signal(signal.SIGALRM, waited)
    signal.alarm(20)
    try:
        with respx.mock(assert_all_called=False) as mock:
            anything = mock.route().mock(return_value=httpx.Response(500))
            code = main(["-c", str(config), "--dry-run", "run"])
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert not anything.called, "a request was made"
    return code


# ---------------------------------------------------------------- one monitor per database
def test_second_run_is_refused_while_the_first_holds_the_lock_and_starts_after_it_exits(
    config, first_monitor, started, capsys
):
    first = first_monitor()
    assert second_run(config) == 2
    err = capsys.readouterr().err
    assert "монитор с этой базой уже работает (служба rureach?)" in err
    assert f"PID {first.pid}" in err
    assert f"{config.parent / 'db' / 'state.db.lock'}" in err
    assert started == []  # refused before the monitor, so before any check-host or Globalping request

    first.send_signal(signal.SIGTERM)  # how systemd stops the service
    assert first.wait(timeout=20) == 0
    assert second_run(config) == 0
    assert started == [os.getpid()]


def test_lock_is_free_after_kill_9_of_the_first_monitor(config, first_monitor, started):
    first = first_monitor()
    assert second_run(config) == 2
    os.killpg(first.pid, signal.SIGKILL)
    assert first.wait(timeout=20) == -signal.SIGKILL
    assert (config.parent / "db" / "state.db.lock").exists()  # the file stays: only a held flock refuses
    assert second_run(config) == 0
    assert started == [os.getpid()]


def test_lock_file_says_who_holds_it(config, started):
    lock = config.parent / "db" / "state.db.lock"
    lock.write_text("999999\n")  # left by a monitor that is gone
    assert second_run(config) == 0
    assert lock.read_text() == f"{os.getpid()}\n"


# ---------------------------------------------------------------- root and a database of another user
@pytest.fixture
def as_root(monkeypatch, config):
    """The process looks like root; the database directory belongs to someone else (the test user)."""
    db_dir = config.parent / "db"
    if os.getuid() == 0:  # tests run as real root: give the directory away to nobody
        os.chown(db_dir, 65534, 65534)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    return db_dir


@pytest.mark.parametrize(
    "argv",
    [["status"], ["budget", "--local"], ["check", "fra-1"], ["--dry-run", "run"]],
    ids=["status", "budget", "check-name", "run"],
)
def test_root_is_refused_a_database_of_another_user_before_opening_it(config, as_root, started, capsys, argv):
    with respx.mock(assert_all_called=False) as mock:
        anything = mock.route().mock(return_value=httpx.Response(500))
        assert main(["-c", str(config), *argv]) == 2
    err = capsys.readouterr().err
    assert f"rureach запущен от root, а каталог базы {as_root} принадлежит пользователю" in err
    assert "Запустите через обёртку (sudo rureach ...) или от пользователя" in err
    assert sorted(p.name for p in as_root.iterdir()) == []  # no state.db, -wal, -shm or .lock
    assert not anything.called and started == []


def test_root_is_refused_when_the_database_file_belongs_to_another_user(config, as_root, monkeypatch, capsys):
    """A root-owned directory the service may write to (group rights) with the service's database in it."""
    (as_root / "state.db").write_bytes(b"")
    if os.getuid() == 0:  # tests run as real root: the file it has just made is its own, give it away as well
        os.chown(as_root / "state.db", 65534, 65534)
    real_owner = guard._owner_uid
    monkeypatch.setattr(guard, "_owner_uid", lambda p: 0 if p == as_root else real_owner(p))
    assert main(["-c", str(config), "status"]) == 2
    assert f"rureach запущен от root, а файл базы {as_root / 'state.db'} принадлежит пользователю" in capsys.readouterr().err
    assert sorted(p.name for p in as_root.iterdir()) == ["state.db"]


def test_root_with_its_own_database_is_not_refused(config, as_root, monkeypatch, capsys):
    real_owner = guard._owner_uid
    monkeypatch.setattr(guard, "_owner_uid", lambda p: None if real_owner(p) is None else 0)
    assert main(["-c", str(config), "status"]) == 0
    assert "fra-1" in capsys.readouterr().out


def test_root_without_a_database_directory_yet_is_not_refused(config, as_root, tmp_path, capsys):
    """A fresh install: the directory does not exist, root creates it and owns it."""
    path = tmp_path / "fresh.yaml"
    path.write_text(f"database: {tmp_path / 'new' / 'state.db'}\nservers: []\n")
    assert main(["-c", str(path), "status"]) == 0
    assert (tmp_path / "new" / "state.db").exists()


def test_version_and_help_as_root_are_not_refused(config, as_root, capsys):
    with pytest.raises(SystemExit) as e:
        main(["--version"])
    assert e.value.code == 0 and re.fullmatch(r"\d+\.\d+\.\d+(\.dev\d+)?", capsys.readouterr().out.strip())
    with pytest.raises(SystemExit) as e:
        main(["check", "--help"])
    assert e.value.code == 0 and "коды выхода" in capsys.readouterr().out


def test_not_root_is_not_refused(config, monkeypatch, capsys):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert main(["-c", str(config), "status"]) == 0
    assert Path(config.parent / "db" / "state.db").exists()
