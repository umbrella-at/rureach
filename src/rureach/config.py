"""Loading config.yaml and secrets from .env."""
from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from datetime import time as dtime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml


class ConfigError(ValueError):
    pass


@dataclass
class PortCheck:
    port: int
    proto: str = "tcp"
    primary: bool = False


@dataclass
class Server:
    name: str
    ip: str
    checks: list[PortCheck]
    tags: list[str] = field(default_factory=list)

    @property
    def primary(self) -> PortCheck:
        return next((c for c in self.checks if c.primary), self.checks[0])

    @property
    def ports(self) -> list[int]:
        return [c.port for c in self.checks]


@dataclass
class CheckHostConfig:
    base_url: str = "https://check-host.net"
    max_concurrent: int = 2
    min_request_gap_seconds: float = 3.0
    poll_interval_seconds: float = 2.0
    poll_timeout_seconds: float = 30.0
    retries: int = 3
    min_ru_nodes: int = 2
    min_control_nodes: int = 1
    unavailable_alert_minutes: int = 30
    nodes_refresh_hours: int = 24


@dataclass
class GlobalpingConfig:
    enabled: bool = True
    base_url: str = "https://api.globalping.io"
    confirm_on_alert: bool = True
    baseline_interval_minutes: int = 60
    fallback: bool = True
    fallback_after_minutes: int = 30
    # None = auto: half of the free API limit, 250 with a token (limit 500/h), 125 without (limit 250/h)
    budget_per_hour: int | None = None
    # Budget share up to which each priority is allowed: background is cut off first.
    budget_shares: dict[str, float] = field(
        default_factory=lambda: {"baseline": 0.5, "fallback": 0.85, "confirm": 1.0}
    )
    ru_probes: int = 3
    # How many of them have the tag eyeball-network (home and mobile networks, but about a third of the results
    # with it came from hosting providers, December 2026): without this Globalping almost always
    # returns the same data centers (Timeweb, Yandex.Cloud, Selectel), while TSPU filters subscriber
    # networks the hardest. The remaining Russian probes are taken from data centers.
    ru_eyeball_probes: int = 2
    control_countries: list[str] = field(default_factory=lambda: ["DE", "NL"])
    packets: int = 3
    poll_interval_seconds: float = 1.0
    poll_timeout_seconds: float = 30.0
    min_ru_probes: int = 2
    min_control_probes: int = 1
    reuse_window_minutes: int = 30
    # Control targets "ip:port" known to be reachable from Russia. A Russian probe that failed to connect to the server
    # is checked by repeating the same measurement against them: if it cannot reach a control target either, while
    # other Russian probes can, the probe is broken, not the server (sources/globalping.py,
    # screen). Empty - the check is disabled.
    canaries: list[str] = field(default_factory=list)
    # Russian targets from the allow-lists (large sites, "ip:port"). A subscriber (eyeball) probe that cannot
    # reach the canaries is excluded only if it cannot reach these either; otherwise it looks like allow-lists,
    # and the failure stays. Empty - subscriber probes are never excluded.
    ru_canaries: list[str] = field(default_factory=list)
    token: str | None = None

    @property
    def tests_per_check(self) -> int:
        return self.ru_probes + len(self.control_countries)

    @property
    def canary_targets(self) -> list[tuple[str, int]]:
        return [parse_target(c, "canaries") for c in self.canaries]

    @property
    def ru_canary_targets(self) -> list[tuple[str, int]]:
        return [parse_target(c, "ru_canaries") for c in self.ru_canaries]

    def effective_budget(self) -> int:
        if self.budget_per_hour is not None:
            return self.budget_per_hour
        return 250 if self.token else 125


@dataclass
class Config:
    servers: list[Server]
    interval_minutes: float = 10
    retry_delay_seconds: float = 60
    max_quick_retries: int = 3
    confirm_count: int = 2
    alert_raise_minutes: float = 20
    alert_clear_minutes: float = 30
    # PARTIAL_RU raises an alert only if nodes from this many networks (ASN) failed; 1 - any PARTIAL_RU does
    alert_min_networks: int = 2
    ru_nodes: str | list[str] = "auto"
    # check-host control countries (Globalping has its own globalping.control_countries); no FI node in December 2026
    control_nodes: list[str] = field(default_factory=lambda: ["de", "nl"])
    timezone: str = "Europe/Moscow"
    daily_summary_time: dtime = dtime(10, 0)
    history_days: int = 30
    database: str = "state.db"
    checkhost: CheckHostConfig = field(default_factory=CheckHostConfig)
    globalping: GlobalpingConfig = field(default_factory=GlobalpingConfig)
    heartbeat_interval_minutes: float = 5
    telegram_token: str | None = None
    telegram_chat_id: str | None = None
    heartbeat_url: str | None = None  # from .env HEARTBEAT_URL, e.g. https://hc-ping.com/<uuid>

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def find_server(self, key: str) -> Server | None:
        return next((s for s in self.servers if s.name == key or s.ip == key), None)


def parse_target(value: Any, key: str = "canaries") -> tuple[str, int]:
    """"203.0.113.10:443" -> ("203.0.113.10", 443); IPv4 address and port only."""
    ip, sep, port = str(value).strip().rpartition(":")
    try:
        if not sep or ipaddress.ip_address(ip).version != 4 or not 0 < int(port) < 65536:
            raise ValueError
    except ValueError as e:
        raise ConfigError(f"globalping.{key}: ожидается IPv4:порт, получено {value!r}") from e
    return ip, int(port)


def _parse_time(value: Any) -> dtime:
    if isinstance(value, int):  # YAML 1.1 turns unquoted 10:00 into 600 (sexagesimal)
        return dtime(value // 60, value % 60)
    try:
        hh, mm = str(value).strip().split(":")
        return dtime(int(hh), int(mm))
    except Exception as e:  # noqa: BLE001
        raise ConfigError(f"daily_summary_time: ожидается HH:MM, получено {value!r}") from e


def _parse_summary(value: Any, default_tz: str) -> tuple[dtime, str]:
    """"10:00" or "10:00 Europe/Moscow"."""
    if isinstance(value, str) and " " in value.strip():
        t, tz = value.strip().split(None, 1)
        return _parse_time(t), tz
    return _parse_time(value), default_tz


def _build(cls: type, data: dict[str, Any] | None, section: str) -> Any:
    data = dict(data or {})
    known = set(cls.__dataclass_fields__)
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"{section}: неизвестные ключи {sorted(unknown)}")
    return cls(**data)


SERVER_KEYS = {"name", "ip", "checks", "ports", "primary", "tags"}
# `rureach check X` takes X for an address when it has one of these characters: a server name has none
# of them and no whitespace
FORBIDDEN_NAME_CHARS = ".:[]"


def _parse_server(raw: dict[str, Any], idx: int) -> Server:
    """Two port formats:
    checks: [{proto: tcp, port: 443, primary: true}, {proto: tcp, port: 22}]
    ports: [443, 22] + primary: 443   (short, tcp only)
    """
    for key in ("name", "ip"):
        if not raw.get(key):
            raise ConfigError(f"servers[{idx}]: не задан {key}")
    name = str(raw["name"])
    bad = sorted({c for c in name if c in FORBIDDEN_NAME_CHARS or c.isspace()})
    if bad:
        shown = " ".join("пробел" if c.isspace() else c for c in bad)
        raise ConfigError(
            f"servers[{idx}]: имя {name!r} содержит {shown}; в имени сервера нельзя . : [ ] и пробелы, "
            "иначе rureach check примет его за адрес"
        )
    unknown = set(raw) - SERVER_KEYS
    if unknown:
        raise ConfigError(f"{name}: неизвестные ключи {sorted(unknown)}")
    try:
        ipaddress.ip_address(str(raw["ip"]))
    except ValueError as e:
        raise ConfigError(f"servers[{idx}]: некорректный ip {raw['ip']!r}") from e

    if raw.get("checks") and raw.get("ports"):
        raise ConfigError(f"{name}: задайте либо checks, либо ports, не оба")
    if raw.get("ports"):
        primary = raw.get("primary")
        checks_raw = [{"port": p, "primary": primary is not None and int(p) == int(primary)} for p in raw["ports"]]
        if primary is not None and not any(c["primary"] for c in checks_raw):
            raise ConfigError(f"{name}: primary {primary} нет в ports")
    else:
        checks_raw = raw.get("checks") or []
        if raw.get("primary") is not None:
            raise ConfigError(f"{name}: primary-порт в формате checks задаётся как primary: true у порта")
    if not checks_raw:
        raise ConfigError(f"servers[{idx}] {name}: нет портов (checks или ports)")

    checks = []
    for c in checks_raw:
        proto = str(c.get("proto", "tcp")).lower()
        if proto != "tcp":
            raise ConfigError(f"{name}: поддерживается только proto: tcp")
        port = int(c["port"])
        if not 0 < port < 65536:
            raise ConfigError(f"{name}: некорректный порт {port}")
        checks.append(PortCheck(port=port, proto=proto, primary=bool(c.get("primary", False))))
    if len({c.port for c in checks}) != len(checks):
        raise ConfigError(f"{name}: порты повторяются")
    if sum(c.primary for c in checks) > 1:
        raise ConfigError(f"{name}: primary может быть только у одного порта")
    return Server(name=name, ip=str(raw["ip"]), checks=checks, tags=[str(t) for t in raw.get("tags") or []])


def load_config(
    path: str | Path, env_file: str | Path | None = ".env", env_override: bool = False, env_required: bool = False
) -> Config:
    """env_override: values of env_file win over the process environment (the file was named by --env);
    otherwise the file only fills in variables the environment does not have.
    env_required: somebody named the file, so its absence is an error; only the default ./.env may be missing."""
    if env_file is not None and (env_required or (env_file and Path(env_file).exists())):
        from dotenv import load_dotenv

        with open(env_file, encoding="utf-8") as f:
            load_dotenv(stream=f, override=env_override)

    with open(path, encoding="utf-8") as f:
        cfg = parse_config(f.read())
    cfg.globalping.token = os.environ.get("GLOBALPING_TOKEN") or None
    cfg.telegram_token = os.environ.get("TELEGRAM_BOT_TOKEN") or None
    cfg.telegram_chat_id = os.environ.get("TELEGRAM_CHAT_ID") or None
    cfg.heartbeat_url = os.environ.get("HEARTBEAT_URL") or cfg.heartbeat_url
    return cfg


def parse_config(text: str) -> Config:
    """The text of config.yaml, without secrets: neither .env nor the environment is read."""
    raw = yaml.safe_load(text) or {}
    if not isinstance(raw, dict):
        raise ConfigError("ожидаются настройки вида ключ: значение")

    servers = [_parse_server(s, i) for i, s in enumerate(raw.pop("servers", None) or [])]
    names = [s.name for s in servers]
    if len(names) != len(set(names)):
        raise ConfigError("имена серверов должны быть уникальны")

    timezone = raw.pop("timezone", "Europe/Moscow")
    summary_raw = raw.pop("daily_summary_time", "10:00")
    summary_time, timezone = _parse_summary(summary_raw, timezone)
    try:
        ZoneInfo(timezone)
    except Exception as e:  # noqa: BLE001
        raise ConfigError(f"неизвестная таймзона {timezone!r}") from e

    ch = _build(CheckHostConfig, raw.pop("checkhost", None), "checkhost")
    gp_raw = dict(raw.pop("globalping", None) or {})
    if gp_raw.get("budget_per_hour") == "auto":
        gp_raw["budget_per_hour"] = None
    shares = gp_raw.pop("budget_shares", None)
    gp = _build(GlobalpingConfig, gp_raw, "globalping")
    if shares:
        gp.budget_shares = {**gp.budget_shares, **{k: float(v) for k, v in shares.items()}}
    gp.control_countries = [c.upper() for c in gp.control_countries]
    if not 1 <= gp.packets <= 16:
        raise ConfigError("globalping.packets: 1..16")
    for key in ("canaries", "ru_canaries"):
        if not isinstance(getattr(gp, key), list):
            raise ConfigError(f"globalping.{key}: список вида [\"203.0.113.10:443\"]")
        setattr(gp, key, [str(c).strip() for c in getattr(gp, key)])
    # validate the format at load time, not at the first alert
    _ = (gp.canary_targets, gp.ru_canary_targets)
    if gp.ru_canaries and not gp.canaries:
        raise ConfigError("globalping.ru_canaries без canaries ничего не делает")

    cfg = _build(Config, {"servers": servers, **raw}, "config")
    cfg.timezone = timezone
    cfg.daily_summary_time = summary_time
    cfg.checkhost = ch
    cfg.globalping = gp
    if cfg.ru_nodes != "auto" and not isinstance(cfg.ru_nodes, list):
        raise ConfigError("ru_nodes: auto или список id узлов")
    if cfg.confirm_count < 1:
        raise ConfigError("confirm_count >= 1")
    if cfg.alert_raise_minutes < 0 or cfg.alert_clear_minutes < 0:
        raise ConfigError("alert_raise_minutes и alert_clear_minutes >= 0")
    n = cfg.alert_min_networks
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ConfigError(f"alert_min_networks: целое число от 1, получено {n!r}")
    return cfg
