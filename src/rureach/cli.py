"""CLI: run | check | status | test-alert | budget, and --once."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys

from . import __version__
from .budget import Budget
from .classifier import Verdict, combine
from .config import Config, ConfigError, PortCheck, Server, load_config
from .messages import SOURCE_TITLE, fmt_ts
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


# ---------------------------------------------------------------- commands
async def cmd_run(cfg: Config, args: argparse.Namespace) -> int:
    store = Store(cfg.database)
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
    server = cfg.find_server(args.target)
    if server is None:
        ports = args.port or [443]
        server = Server(name=args.target, ip=args.target, checks=[PortCheck(p) for p in ports])
    elif args.port:
        server = Server(server.name, server.ip, [PortCheck(p) for p in args.port], server.tags)
    store = Store(cfg.database)
    ch, gp, budget = make_sources(cfg, store)
    mon = Monitor(cfg, store, StdoutNotifier(), ch, gp, budget)
    try:
        if args.source in ("checkhost", "all"):
            await mon.refresh_nodes()
        for port in server.ports:
            verdicts: list[Verdict] = []
            if args.source in ("checkhost", "all"):
                verdicts.append(mon.classify_ch(await ch.check(server.ip, port)))
            if args.source in ("globalping", "all"):
                if gp is None:
                    print("Globalping выключен в конфиге")
                else:
                    res = await gp.check(server.ip, port, priority="manual")
                    verdicts.append(mon.classify_gp(await gp.screen(res, priority="manual")))
            for v in verdicts:
                _print_verdict(v, port)
                print()
            if len(verdicts) > 1:
                c = combine(verdicts)
                print(f"==> {server.ip}:{port} сведённо: {c.status} ({c.reason})\n")
    finally:
        await ch.aclose()
        if gp:
            await gp.aclose()
        store.close()
    return 0


def fmt_target(ip: str, port: int) -> str:
    """203.0.113.10:443, [2001:db8::1]:443."""
    return f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"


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
            for port in server.ports:
                verdicts = [mon.classify_ch(await ch.check(server.ip, port))]
                if gp is not None:
                    res = await gp.check(server.ip, port, priority="manual")
                    verdicts.append(mon.classify_gp(await gp.screen(res, priority="manual")))
                combined = combine(verdicts)
                target = fmt_target(server.ip, port)
                print(f"{server.name:<{name_w}} {target:<{addr_w}} {str(combined.status):<11} {_once_details(verdicts)}", flush=True)
                pairs += 1
        tail = f", тестов Globalping списано: {budget.spent()}" if gp is not None else ", Globalping выключен в конфиге"
        print(f"\nпроверено пар сервер+порт: {pairs}{tail}")
    finally:
        await ch.aclose()
        if gp:
            await gp.aclose()
        store.close()
    return 0


def cmd_status(cfg: Config, args: argparse.Namespace) -> int:
    store = Store(cfg.database)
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
        print(
            f"{s.name:<{name_w}} {s.ip:<{ip_w}} {str(st.state or '-'):<11} {fmt_ts(st.since, tz):<12} {cand:<15} "
            f"{fmt_ts(st.last_success_at, tz):<15} {gp_txt:<28} {ports_txt}"
        )
    down = store.get_meta("checkhost_down_since")
    if down:
        print(f"\ncheck-host недоступен с {fmt_ts(down, tz)}")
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
    store = Store(cfg.database)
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
    p.add_argument("--env", default=os.environ.get("RUREACH_ENV", ".env"), help="файл с секретами")
    p.add_argument("--dry-run", action="store_true", help="уведомления в stdout вместо Telegram")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument(
        "--once", action="store_true",
        help="одна проверка всех серверов из конфига: печатает класс по каждой паре сервер+порт и выходит "
             "(без Telegram и без записи в БД)",
    )
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("run", help="основной цикл")
    c = sub.add_parser("check", help="разовая проверка без уведомлений")
    c.add_argument("target", help="имя сервера из конфига или IP")
    c.add_argument("--port", type=int, action="append", help="порт (можно несколько); по умолчанию из конфига")
    c.add_argument("--source", choices=["checkhost", "globalping", "all"], default="checkhost")
    sub.add_parser("status", help="текущее состояние из БД")
    sub.add_parser("test-alert", help="тестовое сообщение в Telegram")
    b = sub.add_parser("budget", help="расход тестов Globalping за последний час")
    b.add_argument("--local", action="store_true", help="не спрашивать /v1/limits у API")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.once and args.cmd:
        parser.error("--once запускается без команды")
    if not args.once and not args.cmd:
        parser.error("нужна команда (run, check, status, budget, test-alert) или --once")
    # --once prints a table to stdout: only warnings go to stderr unless -v is given
    setup_logging(args.verbose, quiet=args.once)
    try:
        cfg = load_config(args.config, args.env)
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
    except FileNotFoundError as e:
        print(f"файл не найден: {e.filename}", file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
