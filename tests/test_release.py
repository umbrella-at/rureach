"""deploy/release.sh and the check in release.yml: a release never comes out without its get.sh."""
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(not (shutil.which("bash") and shutil.which("git")), reason="needs bash and git")
EMPTY, FILLED = '    local release=""\n', '    local release="v0.6.0"\n'
SOURCE = (ROOT / "deploy" / "get.sh").read_text(encoding="utf-8")
# writes its arguments down; "release create" keeps the attached file, "release download" gives it back
GH = """#!/bin/bash
echo "$*" >> "$STAND/gh.calls"
case "$1 $2" in
    "release create") cp "$4" "$STAND/attached" ;;
    "release download")
        [ -f "$STAND/attached" ] || { echo "no assets match" >&2; exit 1; }
        mkdir -p "$7"; cp "$STAND/attached" "$7/get.sh" ;;
esac
"""
CURL = """#!/bin/bash
echo "$*" >> "$STAND/curl.calls"
cat "$STAND/${SERVED:-attached}"
"""


@pytest.fixture
def stand(tmp_path, monkeypatch):
    """A repository with a release commit on main, its GitHub, and stand-ins for gh and curl."""
    repo, bin_dir = tmp_path / "repo", tmp_path / "bin"
    (repo / "deploy").mkdir(parents=True)
    bin_dir.mkdir()
    for name in ("get.sh", "release.sh"):
        shutil.copy(ROOT / "deploy" / name, repo / "deploy" / name)
    (repo / "pyproject.toml").write_text('[project]\nversion = "0.6.0"\n')
    for name, text in (("gh", GH), ("curl", CURL)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "notes.md").write_text("What is new")
    (tmp_path / "other").write_text("an old file")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    for key, value in {"STAND": tmp_path, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}.items():
        monkeypatch.setenv(key, str(value))
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.com")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(tmp_path / "github")], check=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "remote", "add", "origin", str(tmp_path / "github"))
    commit(repo)
    return tmp_path


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def commit(repo):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", "x")
    git(repo, "push", "-q", "origin", "main")


def release(stand, *args):
    r = subprocess.run(["bash", str(stand / "repo/deploy/release.sh"), *args], capture_output=True, text=True, timeout=60, check=False)
    calls = stand / "gh.calls"
    return r, calls.read_text() if calls.exists() else ""


def test_the_slot_for_the_tag_is_there_once_and_empty():
    assert SOURCE.count(EMPTY) == 1 and len(re.findall(r"\brelease=", SOURCE)) == 1


def test_a_release_comes_out_with_its_file(stand):
    r, calls = release(stand, "v0.6.0", str(stand / "notes.md"))
    assert r.returncode == 0, r.stderr
    assert (stand / "attached").read_text(encoding="utf-8") == SOURCE.replace(EMPTY, FILLED)
    head = git(stand / "repo", "rev-parse", "HEAD")
    assert calls.count("\n") == 1 and calls.startswith("release create v0.6.0 ") and "--draft" not in calls
    assert f"/get.sh --repo umbrella-at/rureach --target {head} --title 0.6.0 --notes-file {stand}/notes.md --latest" in calls
    assert "https://github.com/umbrella-at/rureach/releases/latest/download/get.sh" in (stand / "curl.calls").read_text()


def test_dry_run_publishes_nothing(stand):
    r, calls = release(stand, "--dry-run", "v0.6.0", str(stand / "notes.md"))
    assert r.returncode == 0 and calls == "" and "gh release create v0.6.0" in r.stdout


def gone(repo):
    (repo / "deploy/get.sh").unlink()


def empty(repo):
    (repo / "deploy/get.sh").write_text("")


def no_slot(repo):
    (repo / "deploy/get.sh").write_text(SOURCE.replace(EMPTY, ""), encoding="utf-8")


def two_slots(repo):
    (repo / "deploy/get.sh").write_text(SOURCE.replace(EMPTY, EMPTY * 2), encoding="utf-8")


def committed_tag(repo):
    """The next version would differ from the repository in the workflow, after it is published."""
    (repo / "deploy/get.sh").write_text(SOURCE.replace(EMPTY, FILLED), encoding="utf-8")


def broken(repo):
    (repo / "deploy/get.sh").write_text(SOURCE.replace("\nrureach_get\n", "\nif\n"), encoding="utf-8")


def other_version(repo):
    (repo / "pyproject.toml").write_text('[project]\nversion = "0.6.0.dev0"\n')


@pytest.mark.parametrize("mode", [[], ["--dry-run"]])
@pytest.mark.parametrize("harm", [gone, empty, no_slot, two_slots, committed_tag, broken, other_version])
def test_no_release_without_a_good_file(stand, harm, mode):
    harm(stand / "repo")
    commit(stand / "repo")
    r, calls = release(stand, *mode, "v0.6.0", str(stand / "notes.md"))
    assert r.returncode == 1 and calls == "" and "\nrelease: " in "\n" + r.stderr


def test_no_release_of_what_is_not_on_main(stand):
    repo = stand / "repo"
    (repo / "new.txt").write_text("x")
    r, calls = release(stand, "v0.6.0", str(stand / "notes.md"))
    assert r.returncode == 1 and calls == "" and "uncommitted" in r.stderr
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "not pushed")
    r, calls = release(stand, "v0.6.0", str(stand / "notes.md"))
    assert r.returncode == 1 and calls == "" and "not the head of main" in r.stderr


def test_no_second_release_of_a_tag_and_none_without_a_text(stand):
    r, calls = release(stand, "v0.6.0", str(stand / "absent.md"))
    assert r.returncode == 1 and calls == ""
    git(stand / "repo", "push", "-q", "origin", "HEAD:refs/tags/v0.6.0")
    r, calls = release(stand, "v0.6.0", str(stand / "notes.md"))
    assert r.returncode == 1 and calls == "" and "already" in r.stderr


def test_another_file_at_the_address_is_noticed(stand, monkeypatch):
    monkeypatch.setenv("SERVED", "other")
    sleep = stand / "bin/sleep"
    sleep.write_text("#!/bin/sh\n")
    sleep.chmod(0o755)
    r, calls = release(stand, "v0.6.0", str(stand / "notes.md"))
    assert r.returncode == 1 and "look at it now" in r.stderr and calls.count("\n") == 1


# ---------------------------------------------------------------- the same from the other side, in release.yml
@pytest.mark.parametrize(("attached", "good"), [
    (SOURCE.replace(EMPTY, FILLED), True),
    (None, False),
    ("", False),
    (SOURCE, False),
    (SOURCE.replace(EMPTY, '    local release="v0.5.0"\n'), False),
    (SOURCE.replace(EMPTY, FILLED) + "\n", False),
    (SOURCE.replace(EMPTY, FILLED).replace("need_mb=500", "need_mb=1"), False),
], ids=["good", "absent", "empty", "no tag", "other tag", "one more line", "changed"])
def test_the_workflow_checks_the_attached_file(stand, attached, good):
    steps = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))["jobs"]["build"]["steps"]
    (step,) = [s for s in steps if s.get("name") == "the release carries get.sh of this very tag"]
    if attached is not None:
        (stand / "attached").write_text(attached, encoding="utf-8")
    env = {**os.environ, "TAG": "v0.6.0", "RUNNER_TEMP": str(stand / "runner")}
    r = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=stand / "repo", env=env, capture_output=True, text=True, check=False)
    assert (r.returncode == 0) is good, r.stderr
