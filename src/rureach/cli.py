"""CLI: run | check | status | test-alert | budget, --once, and setup | add | remove | uninstall.

`check IP:port ...` is the quick check: no config, a .env only with an explicit --env, no database, nothing
written to disk. setup, add, remove and uninstall work on the server installed by deploy/install.sh: as root,
without the config of the command line and without the database.
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import ipaddress
import logging
import os
import signal
import sys

from . import __version__
from .budget import Budget
from .classifier import Combined, Verdict, combine, is_weak, merge_networks, weak_networks
from .config import Config, ConfigError, PortCheck, Server, load_config
from .guard import Refused, acquire_monitor_lock, check_database_owner, release_monitor_lock
from .messages import SOURCE_TITLE, fmt_ts, weak_note
from .models import Status
from .monitor import Monitor
from .notify import Notifier, StdoutNotifier, TelegramNotifier
from .sources.checkhost import CheckHostSource
from .sources.globalping import GlobalpingSource
from .storage import Store

log = logging.getLogger("rureach")


def setup_logging(verbose: bool, quiet: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.WARNING if quiet else logging.INFO
    if os.environ.get("JOURNAL_STREAM") or os.environ.get("INVOCATION_ID"):
        fmt = "%(levelname)s %(name)s: %(message)s"  # under systemd, journald adds the timestamp
    else:
        fmt = "%(asctime)s %(levelname)s %(name)s: %(message)s"
    logging.basicConfig(level=level, format=fmt, stream=sys.stderr)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def make_notifier(cfg: Config, dry_run: bool) -> Notifier:
    if dry_run:
        return StdoutNotifier()
    if not (cfg.telegram_token and cfg.telegram_chat_id):
        raise ConfigError("TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID не заданы в .env (или используйте --dry-run)")
    return TelegramNotifier(cfg.telegram_token, cfg.telegram_chat_id)


def make_sources(cfg: Config, store: Store) -> tuple[CheckHostSource, GlobalpingSource | None, Budget]:
    budget = Budget(store, cfg.globalping.effective_budget(), cfg.globalping.budget_shares)
    ch = CheckHostSource(cfg.checkhost, cfg.ru_nodes, cfg.control_nodes)
    gp = GlobalpingSource(cfg.globalping, budget) if cfg.globalping.enabled else None
    return ch, gp, budget


# ---------------------------------------------------------------- check: targets and exit codes
MAX_TARGETS = 10
# Exit codes of check (docs/details.en.md, "Quick check"); --once returns 0 whenever the pass finished.
EXIT_OK, EXIT_PROBLEM, EXIT_USAGE, EXIT_UNKNOWN = 0, 1, 2, 3
SYSTEM_COMMANDS = {"setup", "add", "remove", "uninstall"}
PROBLEM_STATUSES = {Status.BLOCKED_RU, Status.SPLIT_RU, Status.PARTIAL_RU, Status.DOWN}


class TargetError(ValueError):
    """A check target that is not IPv4:port or [IPv6]:port."""


def is_address(text: str) -> bool:
    """An address has a dot, a colon or a bracket; a server name from the config is a plain word."""
    return any(c in text for c in ".:[")


def parse_target(text: str) -> tuple[str, int]:
    """'203.0.113.10:443' or '[2001:db8::1]:443' -> (ip, port). Host names are refused: rureach checks IPs."""
    s = text.strip()
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address
    if s.startswith("["):
        host, closed, rest = s[1:].partition("]")
        if not closed or (rest and not rest.startswith(":")):
            raise TargetError(f"{text}: ожидается [IPv6]:порт, например [2001:db8::1]:443")
        port = rest[1:]
        try:
            ip = ipaddress.IPv6Address(host)
        except ValueError:
            raise TargetError(f"{text}: в квадратных скобках должен быть IPv6-адрес") from None
    elif s.count(":") > 1:
        raise TargetError(f"{text}: IPv6-адрес пишется в квадратных скобках с портом, например [2001:db8::1]:443")
    else:
        host, _, port = s.partition(":")
        if not host:
            raise TargetError(f"{text}: не указан адрес, ожидается IP:порт, например 203.0.113.10:443")
        try:
            ip = ipaddress.IPv4Address(host)
        except ValueError:
            if all(c.isdigit() or c == "." for c in host):
                raise TargetError(f"{text}: некорректный IPv4-адрес {host}") from None
            raise TargetError(f"{text}: нужен IP-адрес, а не имя хоста ({host}): rureach не обращается к DNS") from None
    if not port:
        raise TargetError(f"{text}: не указан порт, например {fmt_target(str(ip), 443)}")
    if not (port.isascii() and port.isdigit()) or not 1 <= int(port) <= 65535:
        raise TargetError(f"{text}: порт должен быть числом от 1 до 65535")
    return str(ip), int(port)


def parse_targets(texts: list[str]) -> list[tuple[str, int]]:
    if len(texts) > MAX_TARGETS:
        raise TargetError(f"не больше {MAX_TARGETS} целей за раз, передано {len(texts)}")
    targets: list[tuple[str, int]] = []
    for text in texts:
        target = parse_target(text)
        if target not in targets:  # a repeated target would only spend Globalping tests twice
            targets.append(target)
    return targets


def exit_code(statuses: list[Status]) -> int:
    """0: all OK; 1: any BLOCKED_RU, SPLIT_RU, PARTIAL_RU or DOWN; 3: any UNKNOWN and none of those."""
    if any(s in PROBLEM_STATUSES for s in statuses):
        return EXIT_PROBLEM
    if any(s is Status.UNKNOWN for s in statuses):
        return EXIT_UNKNOWN
    return EXIT_OK


def quick_config(use_globalping: bool, env_file: str | None = None) -> Config:
    """The monitor's defaults with no config.yaml and no database on disk.

    GLOBALPING_TOKEN comes from env_file when --env was given explicitly, otherwise from the process environment
    only: RUREACH_ENV and the default .env are not read, so a quick check through the server wrapper (which sets
    RUREACH_ENV) does not spend the monitor's token. Without a token Globalping is used anonymously.
    """
    cfg = Config(servers=[], database=":memory:")
    cfg.globalping.enabled = use_globalping
    if env_file is not None:
        from dotenv import dotenv_values

        with open(env_file, encoding="utf-8") as f:  # an explicit file that is missing is an error, not "no token"
            cfg.globalping.token = dotenv_values(stream=f).get("GLOBALPING_TOKEN") or None
    else:
        cfg.globalping.token = os.environ.get("GLOBALPING_TOKEN") or None
    return cfg


# ---------------------------------------------------------------- commands
def open_store(database: str) -> Store:
    """The database of a command on disk; root is refused a database of another user before anything is opened."""
    check_database_owner(database)
    return Store(database)


async def cmd_run(cfg: Config, args: argparse.Namespace) -> int:
    """One monitor per database: the lock is taken before the database is opened and before any request."""
    check_database_owner(cfg.database)  # first: root must not even create the lock file in a directory of another user
    lock = acquire_monitor_lock(cfg.database)
    try:
        return await run_monitor(cfg, args)
    finally:
        release_monitor_lock(lock)


async def run_monitor(cfg: Config, args: argparse.Namespace) -> int:
    store = open_store(cfg.database)
    notifier = make_notifier(cfg, args.dry_run)
    ch, gp, budget = make_sources(cfg, store)
    mon = Monitor(cfg, store, notifier, ch, gp, budget)
    loop = asyncio.get_running_loop()
    main = asyncio.current_task()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, main.cancel)  # type: ignore[union-attr]
        except NotImplementedError:
            pass
    try:
        await mon.run()
    except asyncio.CancelledError:
        log.info("остановка")
    finally:
        await ch.aclose()
        if gp:
            await gp.aclose()
        await notifier.aclose()
        store.close()
    return 0


def _print_verdict(v: Verdict, port: int) -> None:
    r = v.result
    title = f"[{v.source}] {r.ip if r else ''}:{port} -> {v.status}  ({v.reason})"
    print(title)
    if r is None or not r.available:
        print(f"  источник недоступен: {r.error if r else ''}")
        return
    print(f"  {'узел':<40} {'стр':<4} {'город':<18} {'сеть/ASN':<28} {'итог':<5} {'rtt,мс':>7}  ошибка")
    for n in sorted(r.nodes.values(), key=lambda n: (not n.is_ru, n.node_id)):
        mark = {True: "OK", False: "FAIL", None: "skip"}[n.ok]
        net = " ".join(x for x in (n.network, n.asn) if x)
        rtt = f"{n.rtt:.1f}" if n.rtt is not None else ""
        print(f"  {n.node_id[:40]:<40} {n.country.upper():<4} {(n.city or '')[:18]:<18} {net[:28]:<28} {mark:<5} {rtt:>7}  {n.error or ''}")
    if r.link:
        print(f"  ссылка: {r.link}")
    if r.tests_spent:
        print(f"  списано тестов Globalping: {r.tests_spent}")


async def cmd_check(cfg: Config, args: argparse.Namespace) -> int:
    """check NAME: a server from the config with node tables; Globalping tests count in the monitor's budget."""
    if len(args.targets) != 1:
        print("ошибка: имя сервера из конфига указывается одно", file=sys.stderr)
        return EXIT_USAGE
    server = cfg.find_server(args.targets[0])
    if server is None:
        print(f"ошибка: сервера {args.targets[0]} нет в конфиге; адрес проверяется так: rureach check IP:порт", file=sys.stderr)
        return EXIT_USAGE
    if args.port:
        server = Server(server.name, server.ip, [PortCheck(p) for p in args.port], server.tags)
    source = args.source or "checkhost"
    results: list[Combined] = []
    store = open_store(cfg.database)
    ch, gp, budget = make_sources(cfg, store)
    mon = Monitor(cfg, store, StdoutNotifier(), ch, gp, budget)
    try:
        if source in ("checkhost", "all"):
            await mon.refresh_nodes()
        for port in server.ports:
            verdicts: list[Verdict] = []
            if source in ("checkhost", "all"):
                verdicts.append(mon.classify_ch(await ch.check(server.ip, port)))
            if source in ("globalping", "all"):
                if gp is None:
                    print("Globalping выключен в конфиге")
                else:
                    res = await gp.check(server.ip, port, priority="manual")
                    verdicts.append(mon.classify_gp(await gp.screen(res, priority="manual")))
            for v in verdicts:
                _print_verdict(v, port)
                print()
            c = combine(verdicts)
            results.append(c)
            if len(verdicts) > 1:
                print(f"==> {fmt_target(server.ip, port)} сведённо: {c.status} ({c.reason})\n")
        _print_weak(server.name, results, cfg)
    finally:
        await ch.aclose()
        if gp:
            await gp.aclose()
        store.close()
    return exit_code([c.status for c in results])


async def cmd_quick_check(cfg: Config, targets: list[tuple[str, int]], source: str) -> int:
    """check IP:port ...: the monitor's logic and verdicts for addresses, printed like --once, plus links."""
    store = Store(":memory:")
    ch, gp, budget = make_sources(cfg, store)
    mon = Monitor(cfg, store, StdoutNotifier(), ch, gp, budget)
    use_ch = source in ("checkhost", "all")
    rows: list[tuple[str, list[Verdict], Status]] = []
    by_ip: dict[str, list[Combined]] = {}  # the ports of one address are one server
    try:
        if use_ch and any(":" not in ip for ip, _ in targets):  # check-host checks IPv4 only
            await mon.refresh_nodes()
        width = max([22, *(len(fmt_target(ip, port)) for ip, port in targets)])
        print(f"{'адрес':<{width}} {'класс':<11} источники", flush=True)
        for ip, port in targets:
            verdicts: list[Verdict] = []
            if use_ch:
                verdicts.append(mon.classify_ch(await ch.check(ip, port)))
            if gp is not None:
                res = await gp.check(ip, port, priority="manual")
                verdicts.append(mon.classify_gp(await gp.screen(res, priority="manual")))
            combined = combine(verdicts)
            target = fmt_target(ip, port)
            print(f"{target:<{width}} {str(combined.status):<11} {_once_details(verdicts)}", flush=True)
            rows.append((target, verdicts, combined.status))
            by_ip.setdefault(ip, []).append(combined)
        for ip, results in by_ip.items():
            _print_weak(ip, results, cfg)
        links = [(t, v.source, v.result.link) for t, verdicts, _ in rows for v in verdicts if v.result and v.result.link]
        if links:
            print("\nссылки на отчёты и замеры:")
            for target, source_name, link in links:
                print(f"  {target:<{width}} {SOURCE_TITLE.get(source_name, source_name):<10} {link}")
        tail = f", тестов Globalping списано: {budget.spent()}" if gp is not None else ", Globalping не использовался"
        print(f"\nпроверено целей: {len(rows)}{tail}")
    finally:
        await ch.aclose()
        if gp:
            await gp.aclose()
        store.close()
    return exit_code([status for _, _, status in rows])


def run_quick_check(args: argparse.Namespace) -> int:
    names = [t for t in args.targets if not is_address(t)]
    try:
        if names:
            raise TargetError(f"адреса и имена серверов из конфига в одной команде не смешиваются: {', '.join(names)}")
        if args.port:
            raise TargetError("--port только с именем сервера из конфига; адрес пишется как IP:порт")
        targets = parse_targets(args.targets)
    except TargetError as e:
        print(f"ошибка: {e}", file=sys.stderr)
        return EXIT_USAGE
    source = args.source or "all"
    try:
        cfg = quick_config(use_globalping=source in ("globalping", "all"), env_file=args.env)
    except OSError as e:
        print(file_error(e), file=sys.stderr)
        return EXIT_USAGE
    return asyncio.run(cmd_quick_check(cfg, targets, source))


def file_error(e: OSError) -> str:
    if isinstance(e, FileNotFoundError):
        return f"файл не найден: {e.filename}"
    if isinstance(e, PermissionError):
        return f"нет доступа к файлу: {e.filename} (rureach запущен от пользователя {getpass.getuser()})"
    return f"ошибка чтения {e.filename}: {e.strerror}"


def run_system_command(args: argparse.Namespace) -> int:
    """setup, add, remove, uninstall. Whatever goes wrong, the bot token must not get to the screen or a log."""
    import traceback

    from .botapi import redact
    from .dialog import Dialog, Interrupted
    from .host import Host
    from .wizard import INSTALL, MANUAL, Stop, Wizard, remove

    logging.disable(logging.CRITICAL)  # the sources and the notifier log for a service, here a person reads the screen
    host, dialog = Host(), Dialog()
    try:
        if not host.service_installed():
            raise Stop(f"Эта команда работает на сервере, где rureach установлен как служба. Установить:\n{INSTALL}")
        if not host.is_root():
            raise Stop(f"Нужны права root: sudo rureach {args.cmd}")
        if args.cmd == "remove":
            with host.exclusive(lambda: False) as free:
                if not free:
                    raise Stop("Сейчас открыт мастер настройки. Закройте его и повторите.")
                return remove(host, dialog, args.name)
        if not host.has_terminal():
            quiet = args.cmd == "setup" and args.if_needed and Wizard(host, dialog).already_works()
            if quiet:
                return 0
            raise Stop(f"Здесь нет терминала, поэтому задать вопросы не получится. Как настроить вручную:\n{MANUAL}")
        with host.exclusive(lambda: dialog.yes("Мастер уже открыт в другом окне. Закрыть его и продолжить здесь?")) as free:
            if not free:
                raise Stop("Хорошо, здесь ничего не делаю.", 1)
            host.drop_leftovers()
            if args.cmd == "uninstall":
                from .uninstall import uninstall

                return uninstall(host, dialog)
            wizard = Wizard(host, dialog)
            return wizard.add(args.target) if args.cmd == "add" else wizard.setup(args.if_needed)
    except Stop as e:
        dialog.say(f"\n{e}")
        return e.code
    except (Interrupted, KeyboardInterrupt):
        again = " Чтобы продолжить, запустите ту же команду ещё раз." if args.cmd != "uninstall" else ""
        dialog.say(f"\n\nПрервано.{again}")
        return 130
    except Exception as e:  # noqa: BLE001 - see the docstring
        dialog.say(f"\nНеожиданная ошибка: {redact(f'{type(e).__name__}: {e}')}")
        if args.verbose:
            dialog.say(redact(traceback.format_exc()))
        else:
            dialog.say(f"Подробности покажет та же команда с -v: {host.command('rureach', '-v', args.cmd)}")
        return 1


def fmt_target(ip: str, port: int) -> str:
    """203.0.113.10:443, [2001:db8::1]:443."""
    return f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"


def _print_weak(name: str, results: list[Combined], cfg: Config) -> None:
    """The note under the rows of a server whose PARTIAL_RU raises no alert in the monitor."""
    networks = weak_networks([c.status for c in results], [n for c in results for n in c.failed_networks], cfg.alert_min_networks)
    if networks:
        print(f"  {name}: {weak_note(networks)}", flush=True)


def _once_details(verdicts: list[Verdict]) -> str:
    return "; ".join(f"{SOURCE_TITLE.get(v.source, v.source)} {v.status} ({v.reason})" for v in verdicts)


async def cmd_once(cfg: Config, args: argparse.Namespace) -> int:
    """One pass over every server and port in the config: print the class and exit.

    Needs no Telegram settings and writes no state database: the Globalping budget is counted
    in memory, for this run only. Exit code 0 means the pass finished, whatever the classes.
    """
    if not cfg.servers:
        print("в конфиге нет серверов (servers)", file=sys.stderr)
        return 2
    store = Store(":memory:")
    ch, gp, budget = make_sources(cfg, store)
    mon = Monitor(cfg, store, StdoutNotifier(), ch, gp, budget)
    pairs = 0
    try:
        await mon.refresh_nodes()
        name_w = max([16, *(len(s.name) for s in cfg.servers)])
        addr_w = max([22, *(len(fmt_target(s.ip, p)) for s in cfg.servers for p in s.ports)])
        print(f"{'сервер':<{name_w}} {'адрес':<{addr_w}} {'класс':<11} источники", flush=True)
        for server in cfg.servers:
            results: list[Combined] = []
            for port in server.ports:
                verdicts = [mon.classify_ch(await ch.check(server.ip, port))]
                if gp is not None:
                    res = await gp.check(server.ip, port, priority="manual")
                    verdicts.append(mon.classify_gp(await gp.screen(res, priority="manual")))
                combined = combine(verdicts)
                target = fmt_target(server.ip, port)
                print(f"{server.name:<{name_w}} {target:<{addr_w}} {str(combined.status):<11} {_once_details(verdicts)}", flush=True)
                results.append(combined)
                pairs += 1
            _print_weak(server.name, results, cfg)
        tail = f", тестов Globalping списано: {budget.spent()}" if gp is not None else ", Globalping выключен в конфиге"
        print(f"\nпроверено пар сервер+порт: {pairs}{tail}")
    finally:
        await ch.aclose()
        if gp:
            await gp.aclose()
        store.close()
    return 0


def cmd_status(cfg: Config, args: argparse.Namespace) -> int:
    store = open_store(cfg.database)
    tz = cfg.tz
    name_w = max([16, *(len(s.name) for s in cfg.servers)])
    ip_w = max([16, *(len(s.ip) for s in cfg.servers)])
    print(
        f"{'сервер':<{name_w}} {'ip':<{ip_w}} {'состояние':<11} {'с':<12} {'кандидат':<15} "
        f"{'посл. успешная':<15} {'Globalping (посл.)':<28} порты"
    )
    for s in cfg.servers:
        st, ports = store.get_state(s.name)
        cand = f"{st.candidate} {st.candidate_count}/{cfg.confirm_count}" if st.candidate else ""
        gp_row = store.last_check(s.name, "globalping")
        gp_txt = f"{gp_row['verdict']} {fmt_ts(gp_row['ts'], tz)}" if gp_row else "-"
        ports_txt = " ".join(f"{p}:{ports[p]}" for p in s.ports if p in ports)
        if st.state is Status.PARTIAL_RU:
            recorded = [store.last_failed_networks(s.name, p) for p in s.ports]
            found = merge_networks(n for r in recorded for n in r or [])
            if None not in recorded and found and is_weak(st.state, found, cfg.alert_min_networks):
                ports_txt += f"  {weak_note(found)}"
        print(
            f"{s.name:<{name_w}} {s.ip:<{ip_w}} {str(st.state or '-'):<11} {fmt_ts(st.since, tz):<12} {cand:<15} "
            f"{fmt_ts(st.last_success_at, tz):<15} {gp_txt:<28} {ports_txt}"
        )
    down = store.get_meta("checkhost_down_since")
    if down:
        print(f"\ncheck-host недоступен с {fmt_ts(down, tz)}")
    blind = store.get_meta("checkhost_blind_since")
    if blind:
        print(f"\ncheck-host отвечает, но данных нет, с {fmt_ts(blind, tz)}")
    store.close()
    return 0


async def cmd_test_alert(cfg: Config, args: argparse.Namespace) -> int:
    notifier = make_notifier(cfg, args.dry_run)
    ok = await notifier.send(
        f"🔔 <b>Тест rureach</b>\nуведомления работают, серверов в конфиге: {len(cfg.servers)}"
    )
    await notifier.aclose()
    print("отправлено" if ok else "НЕ отправлено, см. лог")
    return 0 if ok else 1


async def cmd_budget(cfg: Config, args: argparse.Namespace) -> int:
    store = open_store(cfg.database)
    budget = Budget(store, cfg.globalping.effective_budget(), cfg.globalping.budget_shares)
    spent = budget.spent()
    print(f"Globalping, токен: {'есть' if cfg.globalping.token else 'нет'}")
    print(f"бюджет: {budget.per_hour} тестов/час, потрачено за последний час: {spent}, осталось: {budget.remaining()}")
    for prio in ("baseline", "fallback", "confirm"):
        cap = budget.cap(prio)
        state = "разрешено" if spent + cfg.globalping.tests_per_check <= cap else "ОСТАНОВЛЕНО"
        print(f"  {prio:<9} до {cap:>4} тестов/час: {state}")
    br = budget.breakdown()
    if br:
        print("  по приоритетам: " + ", ".join(f"{k}={v}" for k, v in sorted(br.items())))
    if not args.local:
        import httpx

        headers = {"Authorization": f"Bearer {cfg.globalping.token}"} if cfg.globalping.token else {}
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(f"{cfg.globalping.base_url}/v1/limits", headers=headers)
                create = r.json()["rateLimit"]["measurements"]["create"]
                print(
                    f"по данным API ({create['type']}): лимит {create['limit']}, осталось {create['remaining']}, "
                    f"сброс через {create['reset']} с"
                )
                credits = r.json().get("credits")
                if credits:
                    print(f"кредиты: {credits.get('remaining')}")
        except Exception as e:  # noqa: BLE001
            print(f"API /v1/limits недоступен: {type(e).__name__}")
    store.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="rureach", description="Мониторинг доступности серверов из РФ")
    p.add_argument("-c", "--config", default=os.environ.get("RUREACH_CONFIG", "config.yaml"))
    p.add_argument(
        "--env", default=None,
        help="файл с секретами. Указан флагом: его значения главнее переменных окружения. Без флага берётся "
             "$RUREACH_ENV или .env, и окружение главнее файла; быстрая проверка IP:порт без флага файл не читает "
             "и берёт GLOBALPING_TOKEN из окружения",
    )
    p.add_argument("--dry-run", action="store_true", help="уведомления в stdout вместо Telegram")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument(
        "--once", action="store_true",
        help="одна проверка всех серверов из конфига: печатает класс по каждой паре сервер+порт и выходит "
             "(без Telegram и без записи в БД)",
    )
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser(
        "run", help="основной цикл; один на базу (блокировка на <база>.lock)",
        description="Основной цикл. Один монитор на базу: пока он работает, второй run с той же базой завершается "
                    "с кодом 2 до любых запросов. root получает отказ, если каталог базы принадлежит другому "
                    "пользователю: на сервере запускайте через обёртку rureach.",
    )
    c = sub.add_parser(
        "check",
        help="разовая проверка без уведомлений: IP:порт без конфига или сервер из конфига",
        description="IP:порт или [IPv6]:порт (до 10 целей): проверка без конфига и БД, вердикт как у монитора. "
                    "GLOBALPING_TOKEN берётся из окружения, а из файла только при явном --env перед check; "
                    "$RUREACH_ENV и .env по умолчанию не читаются. "
                    "IPv6: check-host не проверяет TCP по IPv6, такие цели проверяет только Globalping, у которого "
                    "IPv6 экспериментальный; если в РФ нет пробников с IPv6, итог UNKNOWN и код 3. "
                    "Имя сервера из конфига: проверка его портов с таблицей узлов.",
        epilog="коды выхода: 0 - все цели OK; 1 - есть BLOCKED_RU, SPLIT_RU, PARTIAL_RU или DOWN; "
               "2 - ошибка аргументов или конфига; 3 - есть UNKNOWN и нет проблем из кода 1",
    )
    c.add_argument("targets", nargs="+", metavar="TARGET", help="IP:порт, [IPv6]:порт или имя сервера из конфига")
    c.add_argument("--port", type=int, action="append", help="только с именем сервера: порт (можно несколько); по умолчанию из конфига")
    c.add_argument(
        "--source", choices=["checkhost", "globalping", "all"], default=None,
        help="источники: по умолчанию all для адресов, checkhost для сервера из конфига",
    )
    sub.add_parser("status", help="текущее состояние из БД")
    sub.add_parser("test-alert", help="тестовое сообщение в Telegram")
    s = sub.add_parser("setup", help="мастер настройки на сервере: бот, чат, список серверов, запуск службы (от root)")
    s.add_argument("--if-needed", action="store_true", help=argparse.SUPPRESS)  # get.sh: ask nothing when all is set
    a = sub.add_parser("add", help="добавить сервер в настройки службы (от root)")
    a.add_argument("target", nargs="?", metavar="IP[:порт]", help="без порта rureach сам посмотрит, какие открыты")
    r = sub.add_parser("remove", help="убрать сервер из настроек службы (от root)")
    r.add_argument("name", metavar="ИМЯ", help="имя, как в rureach status")
    sub.add_parser("uninstall", help="удалить rureach с сервера (от root)")
    b = sub.add_parser("budget", help="расход тестов Globalping за последний час")
    b.add_argument("--local", action="store_true", help="не спрашивать /v1/limits у API")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.once and args.cmd:
        parser.error("--once запускается без команды")
    if not args.once and not args.cmd:
        parser.error("нужна команда (run, check, status, budget, test-alert, setup, add, remove, uninstall) или --once")
    if args.cmd in SYSTEM_COMMANDS:
        if args.env is not None or args.config != os.environ.get("RUREACH_CONFIG", "config.yaml"):
            parser.error(f"{args.cmd} меняет настройки службы в /etc/rureach, -c и --env с ним не используются")
        return run_system_command(args)
    if args.cmd == "check" and any(is_address(t) for t in args.targets):
        # quick check: decided before load_config, so no config.yaml or .env is ever opened
        setup_logging(args.verbose, quiet=True)
        return run_quick_check(args)
    # --once prints a table to stdout: only warnings go to stderr unless -v is given
    setup_logging(args.verbose, quiet=args.once)
    # one rule for --env in every mode: a file named by the flag wins over the environment; the default
    # file ($RUREACH_ENV or .env) only fills in what the environment lacks
    explicit_env = args.env is not None
    named = args.env if explicit_env else os.environ.get("RUREACH_ENV")
    env_file = ".env" if named is None else named
    try:
        # RUREACH_ENV set to an empty value still means "no file"
        cfg = load_config(args.config, env_file, env_override=explicit_env, env_required=explicit_env or bool(named))
        if args.once:
            return asyncio.run(cmd_once(cfg, args))
        if args.cmd == "run":
            return asyncio.run(cmd_run(cfg, args))
        if args.cmd == "check":
            return asyncio.run(cmd_check(cfg, args))
        if args.cmd == "status":
            return cmd_status(cfg, args)
        if args.cmd == "test-alert":
            return asyncio.run(cmd_test_alert(cfg, args))
        if args.cmd == "budget":
            return asyncio.run(cmd_budget(cfg, args))
    except ConfigError as e:
        print(f"ошибка конфигурации: {e}", file=sys.stderr)
        return 2
    except Refused as e:
        print(e, file=sys.stderr)
        return 2
    except (FileNotFoundError, PermissionError) as e:
        print(file_error(e), file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
