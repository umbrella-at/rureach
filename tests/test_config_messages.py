import json
from pathlib import Path

import pytest

from rureach.config import ConfigError, load_config
from rureach.messages import fmt_duration, truncate
from rureach.notify import html_to_text

ROOT = Path(__file__).parent.parent


def test_example_config_loads(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.delenv("GLOBALPING_TOKEN", raising=False)
    cfg = load_config(ROOT / "config.example.yaml", env_file=None)
    assert cfg.timezone == "Europe/Moscow" and cfg.daily_summary_time.hour == 10
    assert cfg.servers[0].primary.port == 443
    assert cfg.servers[1].primary.port == 443  # no primary: the first port
    assert cfg.globalping.effective_budget() == 125
    assert cfg.globalping.tests_per_check == 5
    monkeypatch.setenv("GLOBALPING_TOKEN", "x")
    assert load_config(ROOT / "config.example.yaml", env_file=None).globalping.effective_budget() == 250


def test_default_control_countries(tmp_path):
    """check-host gets DE and NL by default (it has no FI node); Globalping keeps its own DE and NL."""
    p = tmp_path / "c.yaml"
    p.write_text("servers:\n  - {name: a, ip: 203.0.113.4, checks: [{port: 22}]}\n")
    cfg = load_config(p, env_file=None)
    assert cfg.control_nodes == ["de", "nl"]
    assert cfg.globalping.control_countries == ["DE", "NL"]
    assert load_config(ROOT / "config.example.yaml", env_file=None).control_nodes == ["de", "nl"]


def test_unquoted_time_and_errors(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("daily_summary_time: 10:30\nservers:\n  - {name: a, ip: 203.0.113.4, checks: [{port: 22}]}\n")
    cfg = load_config(p, env_file=None)
    assert (cfg.daily_summary_time.hour, cfg.daily_summary_time.minute) == (10, 30)

    p.write_text("servers:\n  - {name: a, ip: not-an-ip, checks: [{port: 22}]}\n")
    with pytest.raises(ConfigError):
        load_config(p, env_file=None)
    p.write_text("typo_key: 1\nservers: []\n")
    with pytest.raises(ConfigError):
        load_config(p, env_file=None)


def test_fmt_duration():
    assert fmt_duration(45) == "45 с"
    assert fmt_duration(1500) == "25 мин"
    assert fmt_duration(5100) == "1 ч 25 мин"
    assert fmt_duration(90000) == "1 д 1 ч"


def test_truncate_keeps_tags_whole():
    text = "<b>head</b>\n" + "\n".join(f'<a href="https://x/{i}">link {i}</a>' for i in range(500))
    out = truncate(text)
    assert len(out) <= 4096
    assert out.count("<a ") == out.count("</a>")
    assert out.endswith("(обрезано)")


def test_html_to_text():
    assert html_to_text('<b>x</b> &lt;1&gt; <a href="https://a">отчёт</a>') == "x <1> отчёт: https://a"


SHORT = """
servers:
  - name: a
    ip: 203.0.113.1
    ports: [443, 22]
    primary: 443
  - name: b
    ip: 203.0.113.2
    ports: [22]
    primary: 22
  - name: c
    ip: 203.0.113.3
    ports: [80, 22]
"""


def test_short_ports_format(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(SHORT)
    cfg = load_config(p, env_file=None)
    a, b, c = cfg.servers
    assert a.ports == [443, 22] and a.primary.port == 443
    assert b.ports == [22] and b.primary.port == 22
    assert c.primary.port == 80  # no primary: the first port


@pytest.mark.parametrize(
    "server,err",
    [
        ("{name: a, ip: 203.0.113.1, ports: [443], primary: 22}", "primary 22 нет в ports"),
        ("{name: a, ip: 203.0.113.1, ports: [443, 443]}", "повторяются"),
        ("{name: a, ip: 203.0.113.1, ports: [443], checks: [{port: 22}]}", "либо checks, либо ports"),
        ("{name: a, ip: 203.0.113.1, port: 443}", "неизвестные ключи"),
        ("{name: a, ip: 203.0.113.1, ports: []}", "нет портов"),
    ],
)
def test_short_format_errors(tmp_path, server, err):
    p = tmp_path / "c.yaml"
    p.write_text(f"servers:\n  - {server}\n")
    with pytest.raises(ConfigError, match=err):
        load_config(p, env_file=None)


def test_heartbeat_url_from_env(tmp_path, monkeypatch):
    p = tmp_path / "c.yaml"
    p.write_text(SHORT)
    monkeypatch.setenv("HEARTBEAT_URL", "https://hc-ping.com/x")
    assert load_config(p, env_file=None).heartbeat_url == "https://hc-ping.com/x"


# ---------------------------------------------------------------- server names
# `rureach check X` takes X for an address when it has ".", ":" or "[": a name with them could never be checked
@pytest.mark.parametrize("name, shown", [
    ("fra.1", "."),
    ("fra:1", ":"),
    ("[fra", "["),
    ("fra]", "]"),
    ("fra 1", "пробел"),
    ("fra\t1", "пробел"),
    ("fra.edge:1", ". :"),
])
def test_server_name_with_address_characters_is_a_config_error(tmp_path, capsys, name, shown):
    from rureach.cli import main

    path = tmp_path / "config.yaml"
    # a double-quoted YAML string, so that "\\t" becomes a real tab
    path.write_text(f"database: {tmp_path / 'state.db'}\nservers:\n  - {{name: {json.dumps(name)}, ip: 203.0.113.10, ports: [443]}}\n")
    assert main(["-c", str(path), "--env", str(tmp_path / "none.env"), "status"]) == 2
    err = capsys.readouterr().err
    assert f"ошибка конфигурации: servers[0]: имя {name!r} содержит {shown};" in err
    assert "в имени сервера нельзя . : [ ] и пробелы, иначе rureach check примет его за адрес" in err
    assert not (tmp_path / "state.db").exists()


def test_server_name_with_hyphen_and_underscore_loads(tmp_path, capsys):
    from rureach.cli import main

    path = tmp_path / "config.yaml"
    path.write_text(
        f"database: {tmp_path / 'state.db'}\n"
        "servers:\n  - {name: fra-edge-gateway-01, ip: 203.0.113.10, ports: [443]}\n"
        "  - {name: ams_2, ip: 198.51.100.7, ports: [22]}\n"
    )
    assert [s.name for s in load_config(path, env_file=None).servers] == ["fra-edge-gateway-01", "ams_2"]
    assert main(["-c", str(path), "--env", str(tmp_path / "none.env"), "status"]) == 0
    assert "fra-edge-gateway-01" in capsys.readouterr().out
