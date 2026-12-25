"""Test machines (tests/e2e/Dockerfile), the fake services (fake.py) and a person at the terminal, for run.py."""
from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import secrets
import select
import signal
import string
import struct
import subprocess
import termios
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
NET, FAKE, FAKE_IP = "rureach-e2e", "rur-fake", "203.0.113.200"
PEERS = ["203.0.113.10", "203.0.113.50", "203.0.113.51", "203.0.113.60", "203.0.113.61"]  # "other servers", port 443 is open on each
APIS = ("api.telegram.org", "check-host.net", "api.globalping.io")
RAW = "https://raw.githubusercontent.com/umbrella-at/rureach"
BUNDLE = "/etc/ssl/e2e.crt"  # the certificates of the system and the one of the fake services


def sh(*cmd: str, check: bool = True, stdin: str | None = None, timeout: float = 600) -> str:
    r = subprocess.run(cmd, input=stdin, capture_output=True, text=True, errors="replace", timeout=timeout, check=False)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)[:200]}: exit {r.returncode}\n{r.stdout[-1500:]}{r.stderr[-1500:]}")
    return r.stdout


def make_token() -> str:
    """Looks like a bot token and is not one: made anew for every run, nothing to leak."""
    return f"{secrets.randbelow(10**9) + 10**9}:" + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(35))


# ---------------------------------------------------------------- the fake services
def start_fake(work: Path) -> None:
    if subprocess.run(["docker", "network", "inspect", NET], capture_output=True, check=False).returncode:
        # machines get addresses from the upper part, so none of them meets a peer
        sh("docker", "network", "create", "--subnet", "203.0.113.0/24", "--ip-range", "203.0.113.128/26", NET)
    certs = work / "certs"
    certs.mkdir(parents=True, exist_ok=True)
    names = ",".join(f"DNS:{a}" for a in APIS)
    (certs / "san").write_text(f"subjectAltName={names}\nauthorityKeyIdentifier=keyid\n")
    for cmd in (
        "openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=rureach-e2e -keyout ca.key -out ca.crt "
        "-addext keyUsage=critical,keyCertSign,cRLSign",
        "openssl req -newkey rsa:2048 -nodes -subj /CN=fake -keyout fake.key -out fake.csr",
        "openssl x509 -req -in fake.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 2 -extfile san -out fake.crt",
    ):
        subprocess.run(cmd.split(), cwd=certs, check=True, capture_output=True)
    sh("docker", "run", "-d", "--rm", "--name", FAKE, "--network", NET, "--ip", FAKE_IP, "--cap-add", "NET_ADMIN",
       "-p", "127.0.0.1::8080", "-v", f"{HERE}:/e2e:ro", "-v", f"{REPO}/tests/fixtures:/fixtures:ro", "-v", f"{certs}:/certs:ro",
       "mirror.gcr.io/library/python:3.12-slim", "python", "/e2e/fake.py", "/certs/fake.crt", "/certs/fake.key")
    for ip in PEERS:  # other addresses of the same machine: no iproute2 in that image, so from a test machine's image
        sh("docker", "run", "--rm", "--network", f"container:{FAKE}", "--cap-add", "NET_ADMIN", "rureach-e2e:debian-12-0",
           "ip", "addr", "add", f"{ip}/24", "dev", "eth0")


def control(**body) -> dict:
    port = sh("docker", "port", FAKE, "8080").strip().rpartition(":")[2]
    request = urllib.request.Request(f"http://127.0.0.1:{port}/", json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as r:
        return json.loads(r.read())


# ---------------------------------------------------------------- a test machine
class Machine:
    def __init__(self, name: str, base: str, sudo: bool, work: Path, bare: Path | None = None, hosts=(), args=()):
        """bare: a bare clone that stands in for GitHub before the branch is pushed; None: the real one."""
        self.name, self.user, self.bare = f"rur-{name}", "vps" if sudo else "root", bare
        apis = [x for a in APIS for x in ("--add-host", f"{a}:{FAKE_IP}")]
        extra = [x for h in hosts for x in ("--add-host", h)]
        mount = ["-v", f"{bare}:/src/umbrella-at/rureach.git:ro"] if bare else []
        sh("docker", "run", "-d", "--rm", "--name", self.name, "--hostname", f"vps-{name}", "--privileged", "--cgroupns=private",
           "--tmpfs", "/run", "--tmpfs", "/run/lock", "--network", NET, *apis, *extra, *mount,
           "-v", f"{work}/certs/ca.crt:/ca.crt:ro", "-e", f"SSL_CERT_FILE={BUNDLE}", *args, f"rureach-e2e:{base}-{int(sudo)}")
        self.root(f"cat /etc/ssl/certs/ca-certificates.crt /ca.crt > {BUNDLE}; mkdir -p /etc/systemd/system.conf.d; "
                  f"printf '[Manager]\\nDefaultEnvironment=SSL_CERT_FILE={BUNDLE}\\n' > /etc/systemd/system.conf.d/e2e.conf; "
                  "until systemctl is-system-running 2>/dev/null | grep -qE 'running|degraded'; do sleep 0.3; done; "
                  "systemctl daemon-reexec; "
                  + ("printf '[url \"file:///src/umbrella-at/rureach.git\"]\\n"
                     "\\tinsteadOf = https://github.com/umbrella-at/rureach.git\\n"
                     "[safe]\\n\\tdirectory = *\\n' > /etc/gitconfig" if bare else "true"))
        self.ip = self.root("ip -4 -o addr show eth0").split()[3].split("/")[0]

    def root(self, script: str, check: bool = True) -> str:
        return sh("docker", "exec", self.name, "bash", "-c", script, check=check)

    def code(self, script: str) -> int:
        return subprocess.run(["docker", "exec", self.name, "bash", "-c", script], capture_output=True, check=False).returncode

    def listen(self, *ports: int) -> None:
        for p in ports:
            self.root(f"systemd-run --quiet --unit=listen{p} --socket-property=ListenStream={p} --socket-property=Accept=yes cat")

    def get_sh(self, ref: str | None = "setup") -> str:
        """The command for the terminal, as a person pastes it."""
        prefix = f"RUREACH_REF={ref} " if ref else ""
        return f"{prefix}bash <(curl -fsSL {self.source()})"

    def source(self) -> str:
        """Where get.sh of the branch is: README names the file of the latest release, which has no such version yet."""
        if not self.bare:
            return f"{RAW}/setup/deploy/get.sh"
        self.put("/get.sh", sh("git", "-C", str(self.bare), "show", "setup:deploy/get.sh"))
        return "file:///get.sh"

    def put(self, path: str, text: str) -> None:
        sh("docker", "exec", "-i", self.name, "sh", "-c", f"cat > {path}", stdin=text)

    def term(self, command: str, env: tuple[str, ...] = ()) -> Term:
        flags = [x for e in env for x in ("-e", e)]
        return Term(["docker", "exec", "-it", *flags, "-u", self.user, "-w", "/", self.name, "bash", "-c", command])

    def stop(self) -> None:
        sh("docker", "stop", "-t", "2", self.name, check=False)


# ---------------------------------------------------------------- a person at the terminal
class Term:
    def __init__(self, cmd: list[str]):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            time.sleep(0.2)  # until the size below is set
            os.execvp(cmd[0], cmd)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 160, 0, 0))
        self.text, self.at, self.exit_code = "", 0, None
        self._raw = b""

    def _read(self, wait: float) -> bool:
        ready, _, _ = select.select([self.fd], [], [], wait)
        if not ready:
            return True
        try:
            data = os.read(self.fd, 65536)
        except OSError:
            data = b""
        self._raw += data
        text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", self._raw.decode("utf-8", "ignore"))
        self.text = re.sub(r" \r(?!\n)", "", text).replace("\r", "")  # a space and \r: the terminal goes on in the next row
        return bool(data)

    def expect(self, pattern: str, timeout: float = 60) -> re.Match:
        until = time.time() + timeout
        while True:
            m = re.compile(pattern).search(self.text, self.at)
            if m:
                self.at = m.end()
                return m
            if time.time() > until or not self._read(0.5):
                raise AssertionError(f"no {pattern!r} in the dialog, its end:\n{self.text[-1500:]}")

    def send(self, line: str) -> None:
        time.sleep(0.15)
        os.write(self.fd, (line + "\r").encode())

    def answer(self, pattern: str, line: str, timeout: float = 60) -> re.Match:
        m = self.expect(pattern, timeout)
        self.send(line)
        return m

    def ctrl_c(self) -> None:
        time.sleep(0.15)
        os.write(self.fd, b"\x03")

    def end(self, timeout: float = 90) -> int:
        """Exit code of the command."""
        until = time.time() + timeout
        while self._read(0.5):
            if time.time() > until:
                self.kill()
                raise AssertionError(f"the command did not end:\n{self.text[-1500:]}")
        self.exit_code = os.waitstatus_to_exitcode(os.waitpid(self.pid, 0)[1])
        os.close(self.fd)
        return self.exit_code

    def kill(self) -> None:
        os.kill(self.pid, signal.SIGKILL)
        os.waitpid(self.pid, 0)
        os.close(self.fd)
