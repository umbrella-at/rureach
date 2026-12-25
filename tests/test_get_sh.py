"""deploy/get.sh: a download cut short runs nothing. The checks and the installation itself: tests/e2e."""
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

GET = (Path(__file__).parent.parent / "deploy" / "get.sh").read_text(encoding="utf-8")
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="no bash here")
LAST = GET.rindex("\nrureach_get\n") + 1


def run_cut(tmp_path, end: int) -> tuple[subprocess.CompletedProcess, str]:
    """Run the first `end` characters with every program replaced by one that writes down its call."""
    bin_dir = tmp_path / "bin"
    if not bin_dir.exists():
        bin_dir.mkdir()
        spy = bin_dir / "spy"
        spy.write_text(f'#!/bin/sh\necho "$0 $*" >> "{tmp_path}/calls"\n')
        spy.chmod(0o755)
        for name in ("id", "sudo", "curl", "git", "apt-get", "mktemp", "rm", "mv", "install", "uname", "df", "tar", "seq", "sleep"):
            (bin_dir / name).symlink_to(spy)
    (tmp_path / "calls").write_text("")
    script = tmp_path / "cut.sh"
    script.write_text(GET[:end], encoding="utf-8")
    r = subprocess.run([BASH, str(script)], env={"PATH": str(bin_dir), "LANG": os.environ.get("LANG", "C")},
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20, check=False)
    return r, (tmp_path / "calls").read_text()


def test_the_spies_see_a_whole_script(tmp_path):
    _, calls = run_cut(tmp_path, len(GET))
    assert "uname" in calls


@pytest.mark.parametrize("part", range(8))
def test_a_cut_script_runs_nothing_and_says_so(tmp_path, part):
    start = GET.index("exit 1' EXIT\n") + len("exit 1' EXIT\n")
    cuts = [m.end() for m in re.finditer(r"\n", GET) if start <= m.end() <= LAST] + [LAST + 3, LAST + 9]
    for end in cuts[part::8]:
        r, calls = run_cut(tmp_path, end)
        assert calls == "", f"cut at {end}"
        assert r.returncode != 0 and "Команда загрузилась не полностью, ничего не установлено" in r.stdout, f"cut at {end}"


def test_nothing_but_functions_and_one_call():
    """What bash runs outside the functions: the trap and the last line."""
    outside = re.sub(r"^\w+\(\) \{\n.*?^\}\n", "", GET, flags=re.M | re.S)
    lines = [line for line in outside.splitlines() if line and not line.startswith("#")]
    assert len(lines) == 2 and lines[0].startswith("trap 'echo ") and lines[1] == "rureach_get"


def test_nothing_waits_for_a_dead_connection_for_ever():
    """What happens then for real: tests/e2e, dead_connection."""
    code = re.sub(r"^\s*#.*$", "", GET, flags=re.M).replace("\\\n", " ")
    curls = [line for line in code.splitlines() if re.search(r"\bcurl -", line) and not re.search("fail |Что сделать", line)]
    assert len(curls) == 2 and all("--max-time 15 " in c or "--http1.1 " in c and "--speed-time 30 " in c for c in curls)
    assert "local -a git_limits=(-c http.lowSpeedLimit=1000 -c http.lowSpeedTime=30)" in code
    network = re.findall(r"^.*\b(?:ls-remote|clone|fetch) --.*$", code, re.M)
    assert len(network) == 4 and all("${git_limits[@]}" in line or "git_app fetch" in line for line in network)
    assert re.search(r'git_app\(\) \{ root git "\$\{git_limits\[@\]\}"', code)


TAGS = "\n".join(f"abc\trefs/tags/{t}" for t in ("v0.5.0", "v0.10.0", "v0.6.0", "v0.7.0-rc1", "v0.9.0"))


@pytest.mark.parametrize(("ref", "written_in", "installed"), [
    ("", "", "v0.10.0"), ("", "v0.6.0", "v0.6.0"), ("setup", "v0.6.0", "setup"), ("v0.5.0", "", "v0.5.0"),
])
def test_which_version_is_installed(ref, written_in, installed):
    """RUREACH_REF, then the tag written into the file of a release, then the latest tag. Only this part of the script runs."""
    start, end = GET.index("    local ref="), GET.index('    if [ "$update" = no ]; then\n        say "Загружаю')
    script = ("set -euo pipefail\ngit_limits=()\n"
              f"repo=x release='{written_in}'\nfail() {{ exit 9; }}\ngit() {{ printf '%s\\n' '{TAGS}'; }}\n"
              f"version() {{\n{GET[start:end]}\nprintf '%s' \"$ref\"\n}}\nversion\n")
    env = {"PATH": os.environ["PATH"], **({"RUREACH_REF": ref} if ref else {})}
    r = subprocess.run([BASH, "-c", script], env=env, capture_output=True, text=True, timeout=30, check=False)
    assert (r.returncode, r.stdout) == (0, installed), r.stderr
