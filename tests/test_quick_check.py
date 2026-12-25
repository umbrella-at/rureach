"""rureach check IP:port: the quick check with no config, no .env and no database.

check-host and Globalping answer from fixtures through respx (conftest.mock_apis); the network stays closed.
Expected classes follow the README class tables and exit codes the README "Quick check" table: literals.
"""
import os
import re

import httpx
import pytest
import respx
from conftest import GP, load, mock_apis

import rureach.cli as cli
from rureach.cli import TargetError, main, parse_target, parse_targets

# "ip:port" -> (check-host fixture or None for limit_exceeded, Globalping fixture)
CASES = {
    "198.51.100.11:443": ("real_open", "real_open"),  # OK
    "203.0.113.10:443": ("blocked_ru_timeout", "blocked_ru"),  # BLOCKED_RU
    "203.0.113.10:22": ("real_closed", "down"),  # DOWN
    "203.0.113.20:443": ("partial_ru", "partial_ru"),  # PARTIAL_RU
    "203.0.113.30:443": ("blocked_ru_mixed", "real_open"),  # SPLIT_RU
    "203.0.113.40:443": (None, "offline_reuse"),  # UNKNOWN
    "[2001:db8::10]:443": (None, "real_open"),  # check-host is never asked about IPv6
}


@pytest.fixture
def no_secrets(monkeypatch):
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "GLOBALPING_TOKEN", "HEARTBEAT_URL", "RUREACH_CONFIG", "RUREACH_ENV"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def fast(monkeypatch):
    """The real quick_config with the pauses between API requests set to zero."""
    real = cli.quick_config

    def quick_config(use_globalping, env_file=None):
        cfg = real(use_globalping, env_file)
        cfg.checkhost.min_request_gap_seconds = cfg.checkhost.poll_interval_seconds = 0
        cfg.checkhost.retries = 0
        cfg.globalping.poll_interval_seconds = 0
        return cfg

    monkeypatch.setattr(cli, "quick_config", quick_config)


def _rows(out: str) -> dict[str, tuple[str, str]]:
    """target -> (class, details) from the printed table."""
    rows = {}
    for line in out.splitlines():
        m = re.match(r"^(\S+:\d+)\s+(OK|UNKNOWN|PARTIAL_RU|SPLIT_RU|BLOCKED_RU|DOWN)\s+(.*)$", line)
        if m:
            rows[m.group(1)] = (m.group(2), m.group(3))
    return rows


# ---------------------------------------------------------------- targets
@pytest.mark.parametrize(
    "text, expected",
    [
        ("203.0.113.10:443", ("203.0.113.10", 443)),
        (" 198.51.100.7:22 ", ("198.51.100.7", 22)),
        ("192.0.2.1:1", ("192.0.2.1", 1)),
        ("[2001:db8::1]:443", ("2001:db8::1", 443)),
        ("[2001:DB8:0:0::1]:65535", ("2001:db8::1", 65535)),
    ],
)
def test_parse_target(text, expected):
    assert parse_target(text) == expected


@pytest.mark.parametrize(
    "text, message",
    [
        ("203.0.113.10", "не указан порт, например 203.0.113.10:443"),
        ("203.0.113.10:", "не указан порт"),
        ("[2001:db8::1]", "не указан порт, например [2001:db8::1]:443"),
        ("203.0.113.10:0", "порт должен быть числом от 1 до 65535"),
        ("203.0.113.10:65536", "порт должен быть числом от 1 до 65535"),
        ("203.0.113.10:https", "порт должен быть числом от 1 до 65535"),
        ("example.com:443", "нужен IP-адрес, а не имя хоста (example.com)"),
        ("example.com", "нужен IP-адрес, а не имя хоста (example.com)"),
        ("203.0.113.300:443", "некорректный IPv4-адрес 203.0.113.300"),
        ("2001:db8::1:443", "IPv6-адрес пишется в квадратных скобках"),
        ("[203.0.113.10]:443", "в квадратных скобках должен быть IPv6-адрес"),
        ("[2001:db8::1]443", "ожидается [IPv6]:порт"),
        (":443", "не указан адрес"),
    ],
)
def test_parse_target_errors(text, message):
    with pytest.raises(TargetError) as e:
        parse_target(text)
    assert message in str(e.value)


def test_at_most_ten_targets():
    ten = [f"198.51.100.{i}:443" for i in range(1, 11)]
    assert len(parse_targets(ten)) == 10
    with pytest.raises(TargetError) as e:
        parse_targets([*ten, "198.51.100.11:443"])
    assert "не больше 10 целей за раз, передано 11" in str(e.value)


def test_repeated_target_is_checked_once():
    assert parse_targets(["198.51.100.11:443", "198.51.100.11:443", "[2001:db8::1]:443", "[2001:DB8::1]:443"]) == [
        ("198.51.100.11", 443),
        ("2001:db8::1", 443),
    ]


@pytest.mark.parametrize(
    "argv, message",
    [
        (["check", "example.com:443"], "нужен IP-адрес, а не имя хоста"),
        (["check", "203.0.113.10"], "не указан порт"),
        (["check", *(f"198.51.100.{i}:443" for i in range(1, 12))], "не больше 10 целей"),
        (["check", "198.51.100.11:443", "fra-1"], "не смешиваются: fra-1"),
        (["check", "198.51.100.11:443", "--port", "22"], "--port только с именем сервера"),
    ],
)
def test_argument_errors_exit_2_without_any_request(argv, message, capsys, no_secrets):
    # no respx here: a request would hit the closed network (conftest.no_network) and fail the test
    assert main(argv) == 2
    assert message in capsys.readouterr().err


# ---------------------------------------------------------------- verdicts and exit codes
@pytest.mark.parametrize(
    "targets, code, classes",
    [
        (["198.51.100.11:443"], 0, ["OK"]),
        (["198.51.100.11:443", "203.0.113.10:443"], 1, ["OK", "BLOCKED_RU"]),
        (["203.0.113.10:22"], 1, ["DOWN"]),
        (["203.0.113.30:443"], 1, ["SPLIT_RU"]),
        (["203.0.113.20:443"], 1, ["PARTIAL_RU"]),
        (["198.51.100.11:443", "203.0.113.40:443"], 3, ["OK", "UNKNOWN"]),
        (["203.0.113.40:443", "203.0.113.10:22"], 1, ["UNKNOWN", "DOWN"]),
        (["[2001:db8::10]:443"], 0, ["OK"]),
    ],
)
@respx.mock
def test_exit_code_by_verdicts(targets, code, classes, capsys, fast, no_secrets):
    mock_apis(CASES)
    assert main(["check", *targets]) == code
    rows = _rows(capsys.readouterr().out)
    assert [rows[t][0] for t in targets] == classes


@respx.mock
def test_output_has_table_links_and_tests_spent(capsys, fast, no_secrets):
    _, gp_create, telegram = mock_apis(CASES)
    assert main(["check", "198.51.100.11:443", "203.0.113.10:443"]) == 1
    out = capsys.readouterr().out
    rows = _rows(out)
    assert rows["203.0.113.10:443"][1].startswith("check-host BLOCKED_RU")
    assert "Globalping BLOCKED_RU" in rows["203.0.113.10:443"][1]
    assert re.search(r"^  198\.51\.100\.11:443\s+check-host\s+https://report\.invalid/checkhost/fx-real-open$", out, re.M)
    assert re.search(r"^  198\.51\.100\.11:443\s+Globalping\s+https://globalping\.io/\?measurement=m-198\.51\.100\.11-443$", out, re.M)
    assert "проверено целей: 2, тестов Globalping списано: 10" in out
    assert gp_create.call_count == 2 and not telegram.called


@respx.mock
def test_ipv6_target_goes_to_globalping_only(capsys, fast, no_secrets):
    ch_tcp, gp_create, _ = mock_apis(CASES)
    assert main(["check", "[2001:db8::10]:443"]) == 0
    rows = _rows(capsys.readouterr().out)
    assert rows["[2001:db8::10]:443"][1].startswith("check-host UNKNOWN (check-host не проверяет IPv6)")
    assert not ch_tcp.called
    assert gp_create.calls.last.request.content.count(b'"target":"2001:db8::10"') == 1


@respx.mock
def test_ipv6_with_no_suitable_probes_is_unknown_exit_3(capsys, fast, no_secrets):
    """Globalping answers 422 when no probe fits an IPv6 target; check-host never checks IPv6: UNKNOWN, code 3."""
    gp_create = respx.post(f"{GP}/v1/measurements").mock(return_value=httpx.Response(
        422, json={"error": {"type": "no_probes_found", "message": "No suitable probes supporting IPv6 found."}}))
    ch = respx.route(host="check-host.net")
    assert main(["check", "[2001:db8::10]:443"]) == 3
    cls, details = _rows(capsys.readouterr().out)["[2001:db8::10]:443"]
    assert cls == "UNKNOWN"
    assert "check-host UNKNOWN (check-host не проверяет IPv6)" in details
    assert "Globalping UNKNOWN" in details and "HTTP 422" in details
    assert gp_create.called and not ch.called


@respx.mock
def test_ipv6_answered_only_outside_russia_is_unknown_exit_3(capsys, fast, no_secrets):
    """The measurement is made, but only the DE and NL probes have IPv6: no Russian result, so no verdict."""
    final = load("globalping/real_open.json")["final"]
    final = {**final, "results": [r for r in final["results"] if r["probe"]["country"] != "RU"]}
    assert [r["probe"]["country"] for r in final["results"]] == ["DE", "NL"]
    respx.post(f"{GP}/v1/measurements").mock(return_value=httpx.Response(202, json={"id": "m6", "probesCount": 2}))
    respx.get(f"{GP}/v1/measurements/m6").mock(return_value=httpx.Response(200, json={**final, "id": "m6"}))
    assert main(["check", "[2001:db8::10]:443"]) == 3
    cls, details = _rows(capsys.readouterr().out)["[2001:db8::10]:443"]
    assert cls == "UNKNOWN" and "Globalping UNKNOWN" in details


@respx.mock
def test_source_checkhost_spends_no_globalping(capsys, fast, no_secrets):
    _, gp_create, _ = mock_apis(CASES)
    assert main(["check", "198.51.100.11:443", "--source", "checkhost"]) == 0
    assert "Globalping не использовался" in capsys.readouterr().out
    assert not gp_create.called


# ---------------------------------------------------------------- no config, no .env, no database
@respx.mock
def test_quick_check_reads_no_config_and_writes_no_database(tmp_path, monkeypatch, capsys, fast, no_secrets):
    mock_apis(CASES)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text("servers: [not a valid config\n")
    (tmp_path / ".env").write_text("GLOBALPING_TOKEN=from-dotenv-must-not-be-read\n")
    monkeypatch.setenv("RUREACH_CONFIG", "/etc/rureach/config.yaml")
    monkeypatch.setenv("RUREACH_ENV", "/etc/rureach/.env")

    def load_config(*args, **kwargs):
        raise AssertionError("the quick check must not load a config")

    opened = []
    real_store = cli.Store

    def store(path):
        opened.append(path)
        return real_store(path)

    monkeypatch.setattr(cli, "load_config", load_config)
    monkeypatch.setattr(cli, "Store", store)
    before = sorted(p.name for p in tmp_path.iterdir())

    assert main(["check", "198.51.100.11:443"]) == 0
    assert opened == [":memory:"]
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    assert "GLOBALPING_TOKEN" not in os.environ


@respx.mock
def test_globalping_token_from_environment_only(monkeypatch, fast, no_secrets):
    _, gp_create, _ = mock_apis(CASES)
    assert main(["check", "198.51.100.11:443"]) == 0
    assert "authorization" not in gp_create.calls.last.request.headers
    monkeypatch.setenv("GLOBALPING_TOKEN", "test-token")
    assert main(["check", "198.51.100.11:443"]) == 0
    assert gp_create.calls.last.request.headers["authorization"] == "Bearer test-token"


@respx.mock
def test_explicit_env_file_gives_the_token(tmp_path, monkeypatch, fast, no_secrets):
    """--env FILE given on the command line: GLOBALPING_TOKEN from that file, even over the environment."""
    _, gp_create, _ = mock_apis(CASES)
    env_file = tmp_path / "quick.env"
    env_file.write_text("GLOBALPING_TOKEN=token-from-file\n")
    monkeypatch.setenv("GLOBALPING_TOKEN", "token-from-environment")
    assert main(["--env", str(env_file), "check", "198.51.100.11:443"]) == 0
    assert gp_create.calls.last.request.headers["authorization"] == "Bearer token-from-file"
    assert os.environ["GLOBALPING_TOKEN"] == "token-from-environment"  # the file is read, not loaded into os.environ


@respx.mock
def test_without_env_flag_rureach_env_and_dotenv_are_not_read(tmp_path, monkeypatch, fast, no_secrets):
    """The server wrapper sets RUREACH_ENV: a quick check through it must not spend the monitor's token."""
    _, gp_create, _ = mock_apis(CASES)
    monitor_env = tmp_path / "monitor.env"
    monitor_env.write_text("GLOBALPING_TOKEN=token-of-the-monitor\n")
    monkeypatch.setenv("RUREACH_ENV", str(monitor_env))
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("GLOBALPING_TOKEN=token-from-dotenv\n")
    assert main(["check", "198.51.100.11:443"]) == 0
    assert "authorization" not in gp_create.calls.last.request.headers
    monkeypatch.setenv("GLOBALPING_TOKEN", "token-from-environment")
    assert main(["check", "198.51.100.11:443"]) == 0
    assert gp_create.calls.last.request.headers["authorization"] == "Bearer token-from-environment"


@respx.mock
def test_explicit_env_file_that_is_missing_exits_2_without_requests(tmp_path, capsys, no_secrets):
    ch_tcp, gp_create, _ = mock_apis(CASES)
    assert main(["--env", str(tmp_path / "missing.env"), "check", "198.51.100.11:443"]) == 2
    assert f"файл не найден: {tmp_path / 'missing.env'}" in capsys.readouterr().err
    assert not ch_tcp.called and not gp_create.called


def test_config_commands_still_take_rureach_env(tmp_path, monkeypatch, no_secrets):
    """--env defaults to None only to tell an explicit flag apart: status, check NAME and run keep RUREACH_ENV,
    only a file named by the flag wins over the environment, and only the default ./.env may be missing."""
    seen = []

    def load_config(path, env_file, env_override, env_required):
        seen.append((path, env_file, env_override, env_required))
        raise cli.ConfigError("stop here")

    monkeypatch.setattr(cli, "load_config", load_config)
    monkeypatch.setenv("RUREACH_CONFIG", "/etc/rureach/config.yaml")
    monkeypatch.setenv("RUREACH_ENV", "/etc/rureach/.env")
    assert main(["status"]) == 2
    assert main(["--env", "/tmp/other.env", "status"]) == 2
    assert main(["-c", "/tmp/x.yaml", "check", "fra-1"]) == 2
    monkeypatch.delenv("RUREACH_ENV")
    assert main(["status"]) == 2
    assert seen == [
        ("/etc/rureach/config.yaml", "/etc/rureach/.env", False, True),
        ("/etc/rureach/config.yaml", "/tmp/other.env", True, True),
        ("/tmp/x.yaml", "/etc/rureach/.env", False, True),
        ("/etc/rureach/config.yaml", ".env", False, False),
    ]


def test_quick_config_is_the_monitor_default(no_secrets):
    cfg = cli.quick_config(use_globalping=True)
    assert cfg.servers == [] and cfg.database == ":memory:"
    assert cfg.ru_nodes == "auto" and cfg.control_nodes == ["de", "nl"]
    assert cfg.globalping.enabled and cfg.globalping.token is None
    assert cfg.globalping.control_countries == ["DE", "NL"] and cfg.globalping.ru_probes == 3
    assert cli.quick_config(use_globalping=False).globalping.enabled is False


# ---------------------------------------------------------------- check NAME keeps working from the config
@respx.mock
def test_check_by_name_uses_the_config(tmp_path, capsys, no_secrets):
    mock_apis(CASES)
    path = tmp_path / "config.yaml"
    path.write_text(
        f"database: {tmp_path / 'state.db'}\n"
        "checkhost: {min_request_gap_seconds: 0, poll_interval_seconds: 0, retries: 0}\n"
        "servers:\n  - {name: fra-1, ip: 203.0.113.10, ports: [443, 22]}\n"
    )
    assert main(["-c", str(path), "check", "fra-1", "--port", "443"]) == 1
    assert "[checkhost] 203.0.113.10:443 -> BLOCKED_RU" in capsys.readouterr().out
    assert main(["-c", str(path), "check", "no-such-server"]) == 2
    assert "сервера no-such-server нет в конфиге" in capsys.readouterr().err


# ---------------------------------------------------------------- table width and root
LONG_V6 = "[2001:db8:ffff:ffff:ffff:ffff:ffff:10]:443"  # 42 characters


@respx.mock
def test_target_column_is_as_wide_as_the_longest_target(fast, capsys, no_secrets):
    """A long IPv6 target widens the column for every row, as names do in --once and status."""
    mock_apis({"198.51.100.11:443": ("real_open", "real_open"), LONG_V6: (None, "real_open")})
    assert main(["check", "198.51.100.11:443", LONG_V6]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].index("класс") == 43
    assert lines[1].startswith("198.51.100.11:443 ") and lines[1].index("OK") == 43
    assert lines[2].startswith(LONG_V6 + " ") and lines[2].index("OK") == 43
    links = [line for line in lines if line.startswith("  ")]
    assert len(links) == 3
    assert [line.find("check-host ") if "check-host " in line else line.find("Globalping ") for line in links] == [45, 45, 45]


@respx.mock
def test_quick_check_as_root_is_not_refused(fast, capsys, no_secrets, monkeypatch, tmp_path):
    """Root and a database of another user only matter to commands that open the database."""
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.chdir(tmp_path)
    mock_apis(CASES)
    assert main(["check", "198.51.100.11:443"]) == 0
    assert "OK" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


# ------------------------------------------------ check-host nodes that failed themselves
@respx.mock
def test_failed_nodes_are_shown_and_not_counted(capsys, fast, no_secrets, monkeypatch, tmp_path):
    """Four of five Russian nodes answer [null, {"message": ...}]: no verdict, exit code 3, not a block."""
    monkeypatch.chdir(tmp_path)
    ru = [f"ru{i}.node.check-host.net" for i in range(1, 6)]
    de = "de1.node.check-host.net"
    hosts = {n: {"asn": "AS64500", "ip": "192.0.2.1", "location": [n[:2], "X", "Y"]} for n in [*ru, de]}
    respx.get("https://check-host.net/nodes/hosts").mock(return_value=httpx.Response(200, json={"nodes": hosts}))
    start = {"ok": 1, "request_id": "r1", "permanent_link": "https://report.invalid/r1",
             "nodes": {n: [n[:2], "X", "Y", "192.0.2.1", "AS64500"] for n in [*ru, de]}}
    respx.get("https://check-host.net/check-tcp").mock(return_value=httpx.Response(200, json=start))
    opened = [{"address": "203.0.113.10", "time": 0.02}]
    result = {**{n: [None, {"message": "Connect timeout"}] for n in ru[:4]}, ru[4]: opened, de: opened}
    respx.get("https://check-host.net/check-result/r1").mock(return_value=httpx.Response(200, json=result))
    code = main(["check", "203.0.113.10:443", "--source", "checkhost"])
    row = _rows(capsys.readouterr().out)["203.0.113.10:443"]
    assert (code, row[0]) == (3, "UNKNOWN") and "1 < 2" in row[1]
