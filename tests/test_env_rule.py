"""One rule for --env in every mode: values of a file named by the flag win over the environment; without the
flag (the default .env or $RUREACH_ENV) the environment wins over the file.

The quick check (`rureach check IP:port`) has the same rule and is tested in test_quick_check.py: with the flag the
file wins, without it the file is not read at all, so the environment is all there is.
"""
import os

import httpx
import pytest
import respx
from conftest import GP

from rureach.cli import main

LIMITS = {"rateLimit": {"measurements": {"create": {"type": "user", "limit": 500, "remaining": 499, "reset": 60}}}}


@pytest.fixture
def environ(tmp_path, monkeypatch):
    """load_dotenv writes into os.environ: put it back as it was after each test."""
    saved = dict(os.environ)
    for key in ("GLOBALPING_TOKEN", "RUREACH_ENV", "RUREACH_CONFIG", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "HEARTBEAT_URL"):
        os.environ.pop(key, None)
    monkeypatch.chdir(tmp_path)
    yield os.environ
    os.environ.clear()
    os.environ.update(saved)


def token_used(tmp_path, *flags: str) -> str | None:
    """`rureach budget` with a config: the token it sends to Globalping /v1/limits."""
    config = tmp_path / "config.yaml"
    config.write_text(f"database: {tmp_path / 'state.db'}\nservers: []\n")
    with respx.mock:
        limits = respx.get(f"{GP}/v1/limits").mock(return_value=httpx.Response(200, json=LIMITS))
        assert main(["-c", str(config), *flags, "budget"]) == 0
    return limits.calls.last.request.headers.get("authorization")


def test_explicit_env_file_wins_over_the_environment(tmp_path, environ):
    (tmp_path / "named.env").write_text("GLOBALPING_TOKEN=token-from-file\n")
    environ["GLOBALPING_TOKEN"] = "token-from-environment"
    assert token_used(tmp_path, "--env", str(tmp_path / "named.env")) == "Bearer token-from-file"


def test_explicit_env_file_equal_to_rureach_env_still_wins(tmp_path, environ):
    """What makes the file win is the flag, not the path: the same file through RUREACH_ENV loses."""
    (tmp_path / "server.env").write_text("GLOBALPING_TOKEN=token-from-file\n")
    environ["GLOBALPING_TOKEN"] = "token-from-environment"
    environ["RUREACH_ENV"] = str(tmp_path / "server.env")
    assert token_used(tmp_path) == "Bearer token-from-environment"
    assert token_used(tmp_path, "--env", str(tmp_path / "server.env")) == "Bearer token-from-file"


def test_rureach_env_file_loses_to_the_environment(tmp_path, environ):
    (tmp_path / "server.env").write_text("GLOBALPING_TOKEN=token-from-file\n")
    environ["RUREACH_ENV"] = str(tmp_path / "server.env")
    environ["GLOBALPING_TOKEN"] = "token-from-environment"
    assert token_used(tmp_path) == "Bearer token-from-environment"


def test_default_dotenv_loses_to_the_environment(tmp_path, environ):
    (tmp_path / ".env").write_text("GLOBALPING_TOKEN=token-from-dotenv\n")
    environ["GLOBALPING_TOKEN"] = "token-from-environment"
    assert token_used(tmp_path) == "Bearer token-from-environment"


def test_default_file_fills_in_what_the_environment_lacks(tmp_path, environ):
    (tmp_path / "server.env").write_text("GLOBALPING_TOKEN=token-from-file\n")
    environ["RUREACH_ENV"] = str(tmp_path / "server.env")
    assert token_used(tmp_path) == "Bearer token-from-file"
    del environ["RUREACH_ENV"]
    environ.pop("GLOBALPING_TOKEN")
    (tmp_path / ".env").write_text("GLOBALPING_TOKEN=token-from-dotenv\n")
    assert token_used(tmp_path) == "Bearer token-from-dotenv"


# ---------------------------------------------------------------- a file that somebody named must exist
def status_code(tmp_path, *flags: str) -> int:
    config = tmp_path / "config.yaml"
    config.write_text(f"database: {tmp_path / 'state.db'}\nservers: []\n")
    return main(["-c", str(config), *flags, "status"])


def test_missing_file_named_by_the_flag_is_an_error(tmp_path, environ, capsys):
    assert status_code(tmp_path, "--env", str(tmp_path / "typo.env")) == 2
    assert f"файл не найден: {tmp_path / 'typo.env'}" in capsys.readouterr().err
    assert not (tmp_path / "state.db").exists()


def test_missing_file_named_by_rureach_env_is_an_error(tmp_path, environ, capsys):
    environ["RUREACH_ENV"] = str(tmp_path / "typo.env")
    assert status_code(tmp_path) == 2
    assert f"файл не найден: {tmp_path / 'typo.env'}" in capsys.readouterr().err


def test_only_the_default_file_may_be_missing(tmp_path, environ, capsys):
    assert status_code(tmp_path) == 0
    environ["RUREACH_ENV"] = ""  # set to nothing: no file at all, as before
    assert status_code(tmp_path) == 0
