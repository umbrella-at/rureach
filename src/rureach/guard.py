"""Checks made before a command opens the database.

- One monitor per database: `run` holds an exclusive flock on <database>.lock until it exits. The kernel
  drops the lock with the process, so a killed monitor (kill -9, OOM) never leaves a stale lock behind.
- Root does not open a database of another user: SQLite would leave -wal and -shm files owned by root
  next to it, and the service (the owner) could no longer write. /usr/local/bin/rureach switches to the
  service user, so commands through it never get here as root.
"""
from __future__ import annotations

import os
from pathlib import Path


class Refused(Exception):
    """A command that must not go on; main prints the text and exits with code 2."""


def lock_path(database: str | Path) -> Path:
    return Path(f"{database}.lock")


def acquire_monitor_lock(database: str | Path) -> int | None:
    """Take the monitor lock of a database without waiting; the returned descriptor holds it until closed.

    None for an in-memory database and where flock does not exist (Windows): there is nothing to share.
    """
    if str(database) == ":memory:":
        return None
    try:
        import fcntl
    except ImportError:
        return None
    path = lock_path(database)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o640)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        holder = _read_pid(fd)
        os.close(fd)
        pid = f", PID {holder}" if holder else ""
        raise Refused(f"монитор с этой базой уже работает (служба rureach?){pid}: блокировка {path} занята") from None
    # the PID is only for the message above: the lock itself is the flock, not the file or its content
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode())
    return fd


def _read_pid(fd: int) -> str | None:
    try:
        text = os.pread(fd, 32, 0).decode("ascii", "replace").strip()
    except OSError:
        return None
    return text if text.isdigit() else None


def release_monitor_lock(fd: int | None) -> None:
    if fd is not None:
        os.close(fd)


def _owner_uid(path: Path) -> int | None:
    try:
        return path.stat().st_uid
    except FileNotFoundError:
        return None


def _user_name(uid: int) -> str:
    try:
        import pwd

        return pwd.getpwuid(uid).pw_name
    except (ImportError, KeyError):
        return str(uid)


def check_database_owner(database: str | Path) -> None:
    """Refuse root a database whose directory (or the file itself) belongs to another user."""
    geteuid = getattr(os, "geteuid", None)
    if str(database) == ":memory:" or geteuid is None or geteuid() != 0:
        return
    db = Path(database)
    for what, path in (("каталог базы", db.parent), ("файл базы", db)):
        uid = _owner_uid(path)
        if uid is not None and uid != 0:
            raise Refused(
                f"rureach запущен от root, а {what} {path} принадлежит пользователю {_user_name(uid)}: "
                "файлы базы, созданные root, служба потом не сможет писать. "
                f"Запустите через обёртку (sudo rureach ...) или от пользователя {_user_name(uid)}"
            )
