"""The machine rureach is installed on: its files, its service, its addresses. Used by setup, add, remove and uninstall.

These commands run as root and never open the database: it belongs to the service user (guard.py).
"""
from __future__ import annotations

import contextlib
import ipaddress
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

SERVICE = "rureach"
WRAPPER_MARK = "# rureach wrapper, made by deploy/install.sh"
# Addresses that are never reachable from the internet. Documentation ranges (RFC 5737) are not here: examples and
# tests use them, and a check just finds them closed.
NOT_PUBLIC = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16",
    "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4",
)]
FIRST_PORTS = (443, 80, 22)
TMP_END = ".rureach-tmp"
COPY = re.compile(r"(config\.yaml|\.env)\.\d{8}-\d{6}\.bak")  # made by backup(); a plain config.yaml.bak is somebody's own


def is_public(ip: str) -> bool:
    return not any(ipaddress.ip_address(ip) in n for n in NOT_PUBLIC)


def _app_dir() -> Path:
    """The clone with its .venv: /opt/rureach when installed with get.sh or by hand as docs/details.en.md says."""
    return Path(sys.prefix).parent


@dataclass(frozen=True)
class Paths:
    config: Path = Path("/etc/rureach/config.yaml")
    env: Path = Path("/etc/rureach/.env")
    unit: Path = Path("/etc/systemd/system/rureach.service")
    wrapper: Path = Path("/usr/local/bin/rureach")
    state: Path = Path("/var/lib/rureach")
    lock: Path = Path("/run/rureach-setup.lock")
    app: Path = field(default_factory=_app_dir)

    @property
    def example_config(self) -> Path:
        return self.app / "config.example.yaml"


def parse_listening(tables: str, address: str | None) -> list[int]:
    """TCP ports open to others from /proc/net/tcp and tcp6: 443, 80, 22 first, then the rest in order."""
    ports = set()
    for line in tables.splitlines():
        m = re.match(r"\s*\d+: ([0-9A-F]{8}|[0-9A-F]{32}):([0-9A-F]{4}) [0-9A-F]+:[0-9A-F]{4} 0A ", line)
        if not m:
            continue
        # the kernel prints an address as 32-bit words in the byte order of the machine (little-endian on both our platforms)
        raw = b"".join(bytes.fromhex(m.group(1)[i:i + 8])[::-1] for i in range(0, len(m.group(1)), 8))
        ip = ipaddress.ip_address(raw)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if ip.is_unspecified or str(ip) == address:
            ports.add(int(m.group(2), 16))
    return sorted(ports, key=lambda p: (FIRST_PORTS.index(p) if p in FIRST_PORTS else len(FIRST_PORTS), p))


class Host:
    """Everything that touches the system, in one place: tests replace this class."""

    def __init__(self, paths: Paths | None = None):
        self.paths = paths or Paths()

    # ---------------------------------------------------------------- who and where
    def is_root(self) -> bool:
        return hasattr(os, "geteuid") and os.geteuid() == 0

    def has_terminal(self) -> bool:
        return sys.stdin.isatty() and sys.stdout.isatty()

    def command(self, *args: str) -> str:
        """How the person runs rureach here: with sudo if they came through it."""
        return " ".join((*(("sudo",) if os.environ.get("SUDO_USER") else ()), *args))

    def own_address(self) -> str | None:
        """The IPv4 address packets to the internet leave from. Nothing is sent: connecting a UDP socket only picks a route."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            try:
                s.connect(("192.0.2.1", 9))
                ip = s.getsockname()[0]
            except OSError:
                return None
        return None if ip == "0.0.0.0" else ip

    def hostname(self) -> str:
        return socket.gethostname()

    def listening_ports(self, address: str | None) -> list[int]:
        tables = ""
        for name in ("tcp", "tcp6"):
            with contextlib.suppress(OSError):
                tables += Path("/proc/net", name).read_text(encoding="ascii")
        return parse_listening(tables, address)

    def open_ports(self, ip: str, ports: tuple[int, ...] = FIRST_PORTS, timeout: float = 4.0) -> list[int]:
        """Which of the ports accept a connection from here."""
        def connects(port: int) -> bool:
            try:
                socket.create_connection((ip, port), timeout=timeout).close()
            except OSError:
                return False
            return True

        with ThreadPoolExecutor(len(ports)) as pool:
            return [p for p, ok in zip(ports, pool.map(connects, ports), strict=True) if ok]

    def resolve(self, name: str) -> list[str]:
        """IPv4 addresses of a domain through the resolver of this machine; [] if there are none."""
        try:
            found = socket.getaddrinfo(name.encode("idna").decode("ascii"), None, socket.AF_INET, socket.SOCK_STREAM)
        except (OSError, UnicodeError):
            return []
        return list(dict.fromkeys(str(info[4][0]) for info in found))

    # ---------------------------------------------------------------- files
    def read(self, path: Path) -> str | None:
        """None: no such file. Line breaks come as they are in the file."""
        try:
            return path.read_bytes().decode("utf-8")
        except FileNotFoundError:
            return None

    def write(self, path: Path, text: str) -> None:
        """Replace a file in /etc/rureach at once: 640 root:rureach, and never half-written.

        The temporary name is fixed, so what a killed process leaves behind is overwritten the next time.
        """
        path = path.resolve()
        tmp = path.with_name(f".{path.name}{TMP_END}")
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                self._give_to_service(f.fileno())
                os.fchmod(f.fileno(), 0o640)
                f.write(text.encode("utf-8"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _give_to_service(self, fd: int) -> None:
        import grp

        os.fchown(fd, 0, grp.getgrnam(SERVICE).gr_gid)

    def backup(self, path: Path) -> Path:
        """A copy next to the file, made before a change, under a name of its own."""
        copy = path.with_name(f"{path.name}.{time.strftime('%Y%m%d-%H%M%S')}.bak")
        text = self.read(path)
        assert text is not None
        if not copy.exists():
            self.write(copy, text)
        return copy

    def drop_leftovers(self) -> None:
        """What an earlier run that was killed in the middle of write() left behind."""
        for path in self.paths.config.parent.glob(f".*{TMP_END}"):
            path.unlink(missing_ok=True)

    # ---------------------------------------------------------------- service
    def run(self, *cmd: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", check=False)
        except FileNotFoundError:  # no such program, git for example
            return subprocess.CompletedProcess(cmd, 127, "", "")

    def service_installed(self) -> bool:
        return self.paths.unit.exists()

    def service_enabled(self) -> bool:
        return self.run("systemctl", "is-enabled", "--quiet", SERVICE).returncode == 0

    def service_active(self) -> bool:
        return self.run("systemctl", "is-active", "--quiet", SERVICE).returncode == 0

    def start_service(self) -> bool:
        """(Re)start and enable. True once it has stayed up: a wrong setting stops it within a second or two.

        Enabled last: for the next run of setup an enabled service means that everything was finished.
        """
        self.run("systemctl", "reset-failed", SERVICE)
        self.run("systemctl", "restart", SERVICE)
        if not self._stays_up():
            return False
        self.run("systemctl", "enable", "--quiet", SERVICE)
        return self.service_enabled()

    def restart_service(self) -> bool:
        self.run("systemctl", "restart", SERVICE)
        return self._stays_up()

    def _stays_up(self, seconds: int = 4) -> bool:
        seen = set()
        for _ in range(seconds):
            time.sleep(1)
            out = self.run("systemctl", "show", SERVICE, "-p", "ActiveState", "-p", "MainPID").stdout
            seen.add(out)
            if "ActiveState=active" not in out:
                return False
        return len(seen) == 1

    def last_log(self, lines: int = 5) -> str:
        return self.run("journalctl", "-u", SERVICE, "-n", str(lines), "-o", "cat", "--no-pager").stdout.strip()

    # ---------------------------------------------------------------- one setup at a time
    @contextlib.contextmanager
    def exclusive(self, ask_takeover) -> Iterator[bool]:
        """Holds the setup lock. A setup left open in a lost SSH session still waits for its answer and still listens to
        the bot, so the person is offered to close it: ask_takeover() -> bool. Yields False if they refuse."""
        import fcntl

        fd = os.open(self.paths.lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            if not self._try_lock(fd):
                pid = os.pread(fd, 32, 0).decode("ascii", "replace").strip()
                if not ask_takeover():
                    yield False
                    return
                self._close_other(pid)
                for _ in range(50):
                    if self._try_lock(fd):
                        break
                    time.sleep(0.1)
                else:
                    yield False
                    return
            os.ftruncate(fd, 0)
            os.pwrite(fd, f"{os.getpid()}\n".encode(), 0)
            yield True
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    @staticmethod
    def _try_lock(fd: int) -> bool:
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _close_other(self, pid: str) -> None:
        """Only a process that is a rureach command: the number in the file may be stale."""
        with contextlib.suppress(OSError, ValueError):
            if b"rureach" in Path("/proc", str(int(pid)), "cmdline").read_bytes():
                os.kill(int(pid), signal.SIGTERM)

    # ---------------------------------------------------------------- uninstall
    @staticmethod
    def _any_text(path: Path) -> str:
        """A file that may be anything, a program of somebody else for example; "" if there is none."""
        return path.read_bytes().decode("utf-8", "replace") if path.is_file() else ""

    def wrapper_is_ours(self) -> bool:
        return WRAPPER_MARK in self._any_text(self.paths.wrapper).splitlines()

    def app_is_ours(self) -> bool:
        """This program runs from a clone that the service or the wrapper points at. Started from anywhere else, a
        package in a system Python for example, the folder above it is not ours to delete."""
        binary = f"{self.paths.app}/.venv/bin/rureach"
        used = self._any_text(self.paths.unit) + (self._any_text(self.paths.wrapper) if self.wrapper_is_ours() else "")
        return binary in used and (self.paths.app / "deploy" / "install.sh").is_file()

    def clone_changes(self) -> list[str]:
        """What would be lost with the clone: files changed, added or hidden by .gitignore, commits GitHub does not
        have, and stashes."""
        app = str(self.paths.app)
        git = ("git", "-c", f"safe.directory={app}", "-c", "core.quotePath=false", "-C", app)
        files = self.run(*git, "status", "--porcelain", "--untracked-files=all", "--ignored=traditional")
        commits = self.run(*git, "log", "--format=коммит %h %s", "HEAD", "--branches", "--not", "--remotes")
        stashes = self.run(*git, "stash", "list")
        if files.returncode or commits.returncode or stashes.returncode:
            return ["(список изменений получить не удалось)"]
        made_here = re.compile(r'!! "?(\.venv|\.python|(.*/)?__pycache__|(.*/)?[^/]+\.egg-info|build)/')
        return [line for line in files.stdout.splitlines() if not made_here.match(line)] + [
            *commits.stdout.splitlines(), *stashes.stdout.splitlines(),
        ]

    def stop_service(self) -> None:
        self.run("systemctl", "disable", "--now", "--quiet", SERVICE)

    def remove_service(self) -> None:
        self.paths.unit.unlink(missing_ok=True)
        self.run("systemctl", "daemon-reload")
        self.run("systemctl", "reset-failed", SERVICE)

    def remove_user(self) -> bool:
        """Only the account install.sh makes: a system user without a login shell."""
        import pwd

        try:
            user = pwd.getpwnam(SERVICE)
        except KeyError:
            return False
        if user.pw_uid >= 1000 or not user.pw_shell.endswith("nologin"):
            return False
        return self.run("userdel", SERVICE).returncode == 0

    def lock_away(self, path: Path) -> None:
        """Kept files after the user is gone: a new account could get the old number, so they go to root.
        Files of anybody else in the same folder stay as they are."""
        import pwd

        try:
            user = pwd.getpwnam(SERVICE)
        except KeyError:
            return
        for p in [path, *path.rglob("*")]:
            st = p.lstat()
            uid, gid = (0 if st.st_uid == user.pw_uid else -1), (0 if st.st_gid == user.pw_gid else -1)
            if (uid, gid) != (-1, -1):
                os.chown(p, uid, gid, follow_symlinks=False)

    def remove_files(self, folder: Path, ours: Callable[[str], bool]) -> list[str]:
        """Our files, then the folder if nothing else is in it. Returns what is left there."""
        for path in folder.iterdir():
            if ours(path.name):
                with contextlib.suppress(OSError):  # a folder under this name, or a file protected by chattr
                    path.unlink()
        with contextlib.suppress(OSError):
            folder.rmdir()
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []

    def remove_app(self) -> None:
        """Renamed first: half of a clone under the old name would stop get.sh, which takes missing files for changes."""
        old = self.paths.app.with_name(".rureach-old")
        if old.exists():
            shutil.rmtree(old)
        self.paths.app.rename(old)
        shutil.rmtree(old)
