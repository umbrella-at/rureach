"""setup, add, remove, uninstall as commands: who may run them, where, and what the machine looks like to them."""
import contextlib
import os
import shutil
import subprocess
import sys

import pytest

import rureach.cli as cli
from rureach import host as h
from rureach import wizard
from rureach.cli import main
from rureach.dialog import Dialog, Interrupted, clean, ports_text
from rureach.host import Host, Paths, is_public, parse_listening
from rureach.uninstall import uninstall

COMMANDS = [["setup"], ["add"], ["add", "203.0.113.50"], ["remove", "a"], ["uninstall"]]


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A machine with rureach on it; root and the terminal are switched by the test."""
    unit = tmp_path / "rureach.service"
    unit.write_text("[Service]\n")
    paths = Paths(config=tmp_path / "config.yaml", env=tmp_path / ".env", unit=unit, wrapper=tmp_path / "rureach",
                  state=tmp_path / "state", lock=tmp_path / "lock", app=tmp_path / "app")
    state = {"root": True, "terminal": True}
    monkeypatch.setattr(h, "Paths", lambda: paths)
    monkeypatch.setattr(Host, "is_root", lambda self: state["root"])
    monkeypatch.setattr(Host, "has_terminal", lambda self: state["terminal"])
    monkeypatch.setattr(cli.logging, "disable", lambda level: None)
    monkeypatch.delenv("RUREACH_CONFIG", raising=False)
    return state, paths


@pytest.mark.parametrize("command", COMMANDS)
def test_only_root(machine, capsys, command):
    machine[0]["root"] = False
    assert main(command) == 2
    assert f"sudo rureach {command[0]}" in capsys.readouterr().out


@pytest.mark.parametrize("command", COMMANDS)
def test_only_where_the_service_is(machine, capsys, command):
    machine[1].unit.unlink()
    assert main(command) == 2
    assert "bash <(curl -fsSL https://github.com/umbrella-at/rureach/releases/latest/download/get.sh)" in capsys.readouterr().out


@pytest.mark.parametrize("command", [c for c in COMMANDS if c[0] != "remove"])
def test_no_terminal(machine, capsys, monkeypatch, command):
    machine[0]["terminal"] = False
    monkeypatch.setattr(Dialog, "ask", lambda *_: pytest.fail("a question without a terminal"))
    assert main(command) == 2
    out = capsys.readouterr().out
    assert "нет терминала" in out and "https://github.com/umbrella-at/rureach/blob/main/docs/details.md#установка-вручную" in out


def test_update_without_a_terminal_passes_when_all_is_set(machine, capsys, monkeypatch):
    state, paths = machine
    state["terminal"] = False
    paths.config.write_text("servers:\n  - {name: a, ip: 203.0.113.50, ports: [443]}\n")
    paths.env.write_text("TELEGRAM_BOT_TOKEN=x\nTELEGRAM_CHAT_ID=1\n")
    for enabled, code in ((True, 0), (False, 2)):
        monkeypatch.setattr(Host, "service_enabled", lambda self, e=enabled: e)
        assert main(["setup", "--if-needed"]) == code


@pytest.mark.parametrize("flags", [["-c", "other.yaml"], ["--env", "other.env"]])
def test_other_settings_are_not_silently_ignored(machine, capsys, flags):
    with pytest.raises(SystemExit) as e:
        main([*flags, "remove", "a"])
    assert e.value.code == 2 and "/etc/rureach" in capsys.readouterr().err


@pytest.mark.parametrize(("error", "code", "text"), [
    (Interrupted(), 130, "Прервано"), (KeyboardInterrupt(), 130, "Прервано"),
    (RuntimeError("https://api.telegram.org/bot1234567890:" + "x" * 35), 1, "RuntimeError: https://api.telegram.org/bot<токен>"),
])
def test_every_way_out_is_quiet(machine, capsys, monkeypatch, error, code, text):
    def fail(*_, **__):
        raise error

    monkeypatch.setattr(wizard.Wizard, "setup", fail)
    assert main(["-v", "setup"]) == code
    out, err = capsys.readouterr()
    assert text in out and "x" * 35 not in out + err


# ---------------------------------------------------------------- the machine
TCP = """\
  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 00000000:0016 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 1 1 0
   1: 0100007F:1538 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 2 1 0
   2: 0A7100CB:1F90 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 3 1 0
   3: 0B7100CB:1F91 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 3 1 0
   4: 0A7100CB:0016 326433C6:D431 01 00000000:00000000 00:00000000 00000000     0        0 4 1 0
   0: 00000000000000000000000000000000:01BB 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 0 0 0 5 1
   1: 00000000000000000000000001000000:0019 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 0 0 0 6 1
   2: 0000000000000000FFFF00000A7100CB:0051 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 0 0 0 7 1
"""


def test_listening_ports():
    """22 and 443 on every address, 81 and 8080 on ours; not localhost, not another address, not a connection."""
    assert parse_listening(TCP, "203.0.113.10") == [443, 22, 81, 8080]
    assert parse_listening(TCP, None) == [443, 22]


@pytest.mark.parametrize(("ip", "public"), [
    ("198.51.100.7", True), ("203.0.113.10", True), ("172.16.0.1", False), ("192.168.1.1", False),
    ("169.254.1.1", False), ("100.127.0.1", False), ("0.0.0.0", False), ("224.0.0.1", False), ("255.255.255.255", False),
])
def test_public(ip, public):
    assert is_public(ip) is public


def test_write_is_whole_or_nothing(tmp_path, monkeypatch):
    host, path = Host(), tmp_path / "config.yaml"
    monkeypatch.setattr(Host, "_give_to_service", lambda self, fd: None)
    path.write_text("old")
    link = tmp_path / "link.yaml"
    link.symlink_to(path)
    host.write(link, "новый\r\n")
    assert path.read_bytes() == "новый\r\n".encode() and link.is_symlink() and path.stat().st_mode & 0o777 == 0o640

    def full(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(h.os, "fsync", full)
    with pytest.raises(OSError, match="No space"):
        host.write(path, "half")
    assert path.read_bytes() == "новый\r\n".encode() and sorted(p.name for p in tmp_path.iterdir()) == ["config.yaml", "link.yaml"]


HOLD = """
import sys, time
from pathlib import Path
from rureach.host import Host, Paths
with Host(Paths(lock=Path(sys.argv[1]))).exclusive(lambda: False) as free:
    print("free" if free else "busy", flush=True)
    time.sleep(60)
"""


@pytest.mark.skipif(not os.path.exists("/proc/self/cmdline"), reason="needs /proc")
def test_a_setup_forgotten_in_a_lost_session_can_be_closed(tmp_path):
    lock = tmp_path / "lock"
    other = subprocess.Popen([sys.executable, "-c", HOLD, str(lock), "rureach"], stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout.readline() == "free\n"
        host = Host(Paths(lock=lock))
        with host.exclusive(lambda: False) as free:
            assert free is False and other.poll() is None
        with host.exclusive(lambda: True) as free:
            assert free is True
        assert other.wait(10) == -15
    finally:
        other.kill()
        other.wait()
        other.stdout.close()


def test_one_setup_at_a_time(tmp_path):
    a, b = Host(Paths(lock=tmp_path / "lock")), Host(Paths(lock=tmp_path / "lock"))
    with a.exclusive(lambda: False) as free:
        assert free
        with b.exclusive(lambda: False) as second:
            assert second is False
    with b.exclusive(lambda: False) as free:
        assert free


# ---------------------------------------------------------------- uninstall: what is ours is decided by the files
class Yes:
    def __init__(self, *answers):
        self.answers, self.out = list(answers), []

    def say(self, text=""):
        self.out.append(text)

    def ask(self, question, whole_paste=False):
        self.out.append(question)
        return self.answers.pop(0)

    yes = Dialog.yes


@pytest.fixture
def installed(machine, tmp_path, monkeypatch):
    _, paths = machine
    paths.app.joinpath("deploy").mkdir(parents=True)
    paths.app.joinpath("deploy/install.sh").write_text("")
    paths.unit.write_text(f"ExecStart={paths.app}/.venv/bin/rureach run\n")
    paths.wrapper.write_text(f"#!/bin/sh\n{h.WRAPPER_MARK}\nBIN='{paths.app}/.venv/bin/rureach'\n")
    etc = tmp_path / "etc"
    etc.mkdir()
    for name in ("config.yaml", ".env", ".env.20261225-033012.bak"):
        (etc / name).write_text("x")
    paths = Paths(**{**paths.__dict__, "config": etc / "config.yaml", "env": etc / ".env"})
    paths.state.mkdir()
    for name in ("state.db", "state.db-wal", "state.db.lock"):
        (paths.state / name).write_text("x")
    host = Host(paths)
    monkeypatch.setattr(Host, "run", lambda self, *cmd: subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(Host, "remove_user", lambda self: True)
    monkeypatch.setattr(Host, "lock_away", lambda self, path: None)
    return host


def tree(host):
    root = host.paths.unit.parent
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


@pytest.mark.parametrize("answers", [[""], ["n"], ["удалить", "delete", "да", "д", "N"]])
def test_nothing_goes_without_a_yes(installed, answers):
    before, d = tree(installed), Yes(*answers)
    assert uninstall(installed, d) == 1 and tree(installed) == before and d.answers == []
    assert d.out[1] == "Удалить rureach? Enter - нет, Y - да:"


def test_settings_and_history_are_kept_unless_asked(installed):
    d = Yes("y", "", "")
    assert uninstall(installed, d) == 0
    assert tree(installed) == ["etc", "etc/.env", "etc/.env.20261225-033012.bak", "etc/config.yaml", "state", "state/state.db",
                               "state/state.db-wal", "state/state.db.lock"]
    assert sum(line.startswith("Оставлено") for line in d.out) == 2


def test_everything_goes_and_foreign_files_stay(installed):
    (installed.paths.state / "my.txt").write_text("мой")
    installed.paths.wrapper.write_bytes(b"\x7fELF\xff\xfe other program")
    d = Yes("Y", "yes", "y")
    assert uninstall(installed, d) == 0
    assert tree(installed) == ["rureach", "state", "state/my.txt"]
    assert any("другие файлы: my.txt" in line for line in d.out) and any("другая программа" in line for line in d.out)


def test_changes_in_the_clone_are_shown_and_kept_by_default(installed, monkeypatch):
    status = "?? notes.txt\n!! .venv/\n!! .python/\n!! src/rureach/__pycache__/\n!! config.yaml\n M README.md\n"
    monkeypatch.setattr(Host, "run", lambda self, *cmd: subprocess.CompletedProcess(cmd, 0, status if "status" in cmd else "", ""))
    d = Yes("y", "", "", "")
    assert uninstall(installed, d) == 0 and installed.paths.app.exists()
    shown = "\n".join(d.out)
    assert "?? notes.txt" in shown and " M README.md" in shown and "!! config.yaml" in shown and ".venv" not in shown
    assert not installed.paths.unit.exists() and not installed.paths.wrapper.exists()


def git(path, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    for who in ("AUTHOR", "COMMITTER"):
        env |= {f"GIT_{who}_NAME": "t", f"GIT_{who}_EMAIL": "t@example.com"}
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, env=env)


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_what_a_clone_would_lose(tmp_path):
    """Real git: files, commits GitHub does not have, stashes. The untouched clone with its venv loses nothing."""
    origin, app = tmp_path / "origin", tmp_path / "app"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    (origin / "a.txt").write_text("a\n")
    (origin / ".gitignore").write_text(".venv/\nconfig.yaml\n")
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "one")
    git(tmp_path, "clone", "-q", str(origin), str(app))
    (app / ".venv").mkdir()
    (app / ".venv/x").write_text("x")
    host = Host(Paths(app=app))
    assert host.clone_changes() == []
    (app / "a.txt").write_text("b\n")
    git(app, "stash", "-q")
    assert len(host.clone_changes()) == 1 and host.clone_changes()[0].startswith("stash@{0}")
    git(app, "stash", "drop", "-q")
    git(app, "commit", "-q", "--allow-empty", "-m", "мой")
    assert [line.split(" ", 2)[::2] for line in host.clone_changes()] == [["коммит", "мой"]]
    git(app, "branch", "mine")
    git(app, "reset", "-q", "--hard", "origin/main")
    assert len(host.clone_changes()) == 1, "a commit on another branch"
    git(app, "branch", "-qD", "mine")
    (app / "config.yaml").write_text("x")
    assert host.clone_changes() == ["!! config.yaml"]


def test_uninstall_cut_short_can_be_run_again(installed, monkeypatch):
    """Whatever step fails, the unit file is still there or the clone has gone under another name."""
    def fail(*_):
        raise OSError("no")

    monkeypatch.setattr(Host, "remove_user", fail)
    with pytest.raises(OSError, match="no"):
        uninstall(installed, Yes("y", "y", "y"))
    assert installed.service_installed() and installed.wrapper_is_ours() and installed.app_is_ours()
    monkeypatch.setattr(Host, "remove_user", lambda self: True)
    monkeypatch.setattr(h.shutil, "rmtree", fail)
    with pytest.raises(OSError, match="no"):
        uninstall(installed, Yes("y"))
    assert not installed.paths.app.exists(), "get.sh sees no half of a clone"


def test_what_cannot_be_deleted_is_named(installed):
    (installed.paths.state / "state.db-journal").mkdir()
    d = Yes("y", "", "y")
    assert uninstall(installed, d) == 0
    assert any(line.startswith("Не удалось удалить") and "state.db-journal" in line for line in d.out)


def test_a_folder_that_is_not_the_installation_is_never_deleted(installed):
    """rureach started from another place, for example from a package in /usr/local."""
    installed.paths.unit.write_text("ExecStart=/opt/other/.venv/bin/rureach run\n")
    installed.paths.wrapper.unlink()
    assert uninstall(installed, Yes("y", "", "")) == 0 and (installed.paths.app / "deploy/install.sh").exists()


# ---------------------------------------------------------------- small things
def test_clean_and_ports():
    assert clean("\x1b[200~ 203.0.113.10\x1b[201~\r\n") == "203.0.113.10"
    assert clean("a\u200bb\x00c") == "abc" and clean("a \t\n b") == "a b"
    assert [ports_text(p) for p in ([443], [443, 22], [443, 80, 22])] == ["порт 443", "порты 443 и 22", "порты 443, 80 и 22"]


PASTE = """
import time
from rureach.dialog import Dialog
d = Dialog()
print("A", repr(d.ask("first?", whole_paste=True)))
print("B", repr(d.ask("second?")))
print("waiting", flush=True)
time.sleep(1)
print("C", repr(d.ask("third?")))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo-terminal")
def test_one_answer_to_one_question():
    """The other lines of a paste and Enter pressed while waiting do not answer the next questions."""
    import pty
    import select
    import time

    parent, child = pty.openpty()
    p = subprocess.Popen([sys.executable, "-c", PASTE], stdin=child, stdout=child, stderr=child, start_new_session=True)
    os.close(child)
    text = b""

    def until(mark: bytes) -> None:
        nonlocal text
        end = time.time() + 15
        while mark not in text:
            assert time.time() < end and select.select([parent], [], [], 15)[0], text
            text += os.read(parent, 4096)

    try:
        until(b"first?")
        os.write(parent, "Готово!\nтокен здесь\n\nещё строка\n".encode())
        until(b"second?")
        os.write(parent, "ответ\nлишнее\n".encode())
        until(b"waiting")
        os.write(parent, b"\n\n")
        until(b"third?")
        os.write(parent, "третий\n".encode())
        with contextlib.suppress(OSError):  # the end: Linux says EIO, macOS gives nothing
            while select.select([parent], [], [], 15)[0] and (data := os.read(parent, 4096)):
                text += data
        assert p.wait(10) == 0
    finally:
        p.kill()
        p.wait()
        os.close(parent)
    shown = text.decode()
    assert "A 'Готово! токен здесь ещё строка'" in shown and "B 'ответ'" in shown and "C 'третий'" in shown


KEYS = {True: "Enter - да, N - нет", False: "Enter - нет, Y - да"}


@pytest.mark.parametrize("default", [True, False])
@pytest.mark.parametrize(("answer", "value"), [
    ("", None), ("y", True), ("Y", True), ("yes", True), ("YES", True), ("n", False), ("N", False), ("no", False), ("No", False),
])
def test_yes_and_no(answer, value, default):
    d = Yes(answer)
    assert d.yes("Следить за ним?", default) is (default if value is None else value)
    assert d.out == [f"Следить за ним? {KEYS[default]}:"]


@pytest.mark.parametrize("default", [True, False])
@pytest.mark.parametrize("answer", ["д", "н", "Д", "Н", "да", "нет", "ага", "т", "у", "1", "yep"])
def test_a_russian_letter_decides_nothing(answer, default):
    """On a Russian keyboard "н" is the key of Y: it must not turn into a "no"."""
    for last, value in (("y", True), ("n", False), ("", default)):
        d = Yes(answer, last)
        assert d.yes("Следить за ним?", default) is value
        question = f"Следить за ним? {KEYS[default]}:"
        assert d.out == [question, f"Нужна латинская буква, переключите раскладку: {KEYS[default]}", question]
