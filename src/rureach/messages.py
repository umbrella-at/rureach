"""Notification texts (Telegram, parse_mode=HTML)."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from .classifier import FOREIGN_ONLY, Combined, Verdict
from .config import Server
from .models import NodeResult, Status
from .statemachine import Transition

TG_LIMIT = 4096

ICON = {
    Status.OK: "🟢",
    Status.UNKNOWN: "⚪",
    Status.PARTIAL_RU: "🟡",
    Status.SPLIT_RU: "🟠",
    Status.BLOCKED_RU: "🔴",
    Status.DOWN: "⚫",
}
SOURCE_TITLE = {"checkhost": "check-host", "globalping": "Globalping"}


def fmt_ts(ts: float | None, tz: ZoneInfo) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts, tz).strftime("%d.%m %H:%M")


def fmt_duration(sec: float | None) -> str:
    if sec is None:
        return "?"
    sec = int(max(0, sec))
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d} д {h} ч"
    if h:
        return f"{h} ч {m} мин"
    if m:
        return f"{m} мин"
    return f"{s} с"


def networks_text(networks: list[str]) -> str:
    """"AS64496, сеть неизвестна (ru9)": names from classifier.failed_networks."""
    out = []
    for n in networks:
        name = n.removeprefix(FOREIGN_ONLY)
        text = f"сеть неизвестна ({name[1:]})" if name.startswith("?") else name
        out.append(f"{text} [похоже на белые списки]" if n.startswith(FOREIGN_ONLY) else text)
    return ", ".join(out)


def weak_note(networks: list[str]) -> str:
    counted = [n for n in networks if not n.startswith(FOREIGN_ONLY)]
    skipped = networks_text([n for n in networks if n.startswith(FOREIGN_ONLY)])
    if not counted:
        return f"сбой не считается: {skipped}"
    where = "одной сети" if len(counted) == 1 else f"{len(counted)} сетей"
    return f"сбой только из {where}: {networks_text(counted)}" + (f"; не считается: {skipped}" if skipped else "")


def weak_summary_line(parts: list[str], min_networks: int) -> str:
    where = "только из одной сети" if min_networks == 2 else f"меньше чем из {min_networks} сетей"
    return f"Сбои {where} за сутки, без тревоги: " + ", ".join(parts)


def _sources_word(n: int) -> str:
    return "1 источником" if n == 1 else f"{n} источниками"


def _node_place(n: NodeResult, source: str) -> str:
    if source == "checkhost":
        short = n.node_id.split(".")[0]
        parts = [short, n.city, n.asn]
    else:
        parts = [n.city, n.network, n.asn]
    return " · ".join(escape(str(p)) for p in parts if p)


def _node_line(n: NodeResult, source: str) -> str:
    if n.ok is True:
        mark, tail = "✓", f"{n.rtt:g} мс" if n.rtt is not None else "ok"
    elif n.ok is False:
        mark, tail = "✗", escape(n.error or "ошибка")
    else:
        mark, tail = "·", escape(n.error or "нет данных") + " (не учтён)"
    cc = "" if n.is_ru else f"[{n.country.upper()}] "
    return f"  {mark} {cc}{_node_place(n, source)}: {tail}"


def source_block(v: Verdict, port: int) -> list[str]:
    title = SOURCE_TITLE.get(v.source, v.source)
    lines = [f"<b>{title}</b> ({port}/tcp): {v.status}"]
    res = v.result
    if res is None or not res.available:
        lines.append(f"  нет данных: {escape((res.error if res else None) or v.reason)}")
        return lines
    nodes = sorted(res.nodes.values(), key=lambda n: (not n.is_ru, n.node_id))
    lines += [_node_line(n, v.source) for n in nodes]
    if res.link:
        label = "отчёт" if v.source == "checkhost" else "замер"
        lines.append(f'  🔗 <a href="{escape(res.link)}">{label}</a>')
    return lines


def split_block(c: Combined) -> list[str]:
    """For SPLIT_RU: from which Russian networks the target is reachable and from which it is not."""
    passes, fails = [], []
    for v in c.verdicts:
        for n in v.ru_ok:
            passes.append(_node_place(n, v.source))
        for n in v.ru_fail:
            fails.append(_node_place(n, v.source))
    out = []
    if passes:
        out.append("Проходит из: " + "; ".join(passes))
    if fails:
        out.append("Не проходит из: " + "; ".join(fails))
    return out


def _title(new: Status, server: Server, combined: Iterable[Combined]) -> list[str]:
    name = escape(server.name)
    if new is Status.BLOCKED_RU:
        conf = max((c.confirmations for c in combined if c.status is Status.BLOCKED_RU), default=1)
        return [f"🔴 <b>Блокировка из РФ</b>: {name}", f"подтверждено {_sources_word(conf)}"]
    if new is Status.SPLIT_RU:
        return [f"🟠 <b>Блокировка у части сетей РФ</b>: {name}"]
    if new is Status.PARTIAL_RU:
        return [f"🟡 <b>Частичная недоступность из РФ</b>: {name}"]
    if new is Status.DOWN:
        return [f"⚫ <b>Сервер недоступен</b>: {name}", "контрольные точки вне РФ тоже не подключаются"]
    return [f"🟢 <b>Восстановлен</b>: {name}"]


def transition_message(
    server: Server, t: Transition, ports: dict[int, Combined], tz: ZoneInfo, still_failing: list[str] | None = None
) -> str:
    """still_failing: for recovery, networks that still do not connect but are too few for an alert."""
    lines = _title(t.new, server, ports.values())
    tags = f" · {escape(', '.join(server.tags))}" if server.tags else ""
    lines.append(f"<code>{escape(server.ip)}</code>{tags}")
    if t.is_recovery:
        lines.append(f"простой: {fmt_duration(t.downtime)} (было: {t.old})")
        if still_failing:
            what = "ещё не подключается одна сеть" if len(still_failing) == 1 else "ещё не подключаются сети"
            lines.append(f"{what}: {escape(networks_text(still_failing))}")
    elif t.old is None:
        lines.append("обнаружено при запуске монитора")
    elif t.old is not Status.OK:
        lines.append(f"было: {t.old}")
    lines.append(f"с {fmt_ts(t.at, tz)}")
    lines.append("")
    lines.append("<b>Порты:</b>")
    for port in sorted(ports):
        c = ports[port]
        per_src = ", ".join(f"{SOURCE_TITLE.get(v.source, v.source)}: {v.status}" for v in c.verdicts)
        lines.append(f"{ICON[c.status]} {port}/tcp: {c.status}" + (f" ({per_src})" if per_src else ""))

    detail_ports = [p for p in sorted(ports) if ports[p].status not in (Status.OK, Status.UNKNOWN)]
    if not t.is_recovery:
        for port in detail_ports:
            c = ports[port]
            if c.status is Status.SPLIT_RU:
                lines.append("")
                lines += split_block(c)
            for v in c.verdicts:
                lines.append("")
                lines += source_block(v, port)
    return truncate("\n".join(lines))


def checkhost_unavailable_message(since: float, now: float, tz: ZoneInfo, fallback: bool) -> str:
    lines = [
        "⚠️ <b>check-host.net недоступен</b>",
        f"с {fmt_ts(since, tz)} ({fmt_duration(now - since)})",
        "Результаты по check-host сейчас UNKNOWN, тревог по ним не будет.",
    ]
    if fallback:
        lines.append("Основной источник временно: Globalping (с учётом бюджета).")
    return "\n".join(lines)


def checkhost_recovered_message(duration: float | None) -> str:
    return f"✅ <b>check-host.net снова отвечает</b> (был недоступен {fmt_duration(duration)})"


def checkhost_blind_message(since: float, now: float, tz: ZoneInfo, share: float, fallback: bool) -> str:
    lines = [
        "⚠️ <b>check-host.net отвечает, но данных нет</b>",
        f"с {fmt_ts(since, tz)} ({fmt_duration(now - since)})",
        f"Проверок без вердикта: {100 * share:.0f}%. Не хватает узлов с результатом, на ваши серверы это не указывает.",
    ]
    if fallback:
        lines.append("Основной источник временно: Globalping (с учётом бюджета).")
    return "\n".join(lines)


def checkhost_sees_again_message(duration: float) -> str:
    return f"✅ <b>check-host.net снова даёт данные</b> (почти не давал {fmt_duration(duration)})"


def daily_summary(
    rows: list[dict],
    tz: ZoneInfo,
    now: float,
    checkhost_ok: bool,
    budget_line: str | None,
    failures_line: str | None = None,
    checkhost_blind: bool = False,
    no_verdict_line: str | None = None,
    weak_line: str | None = None,
) -> str:
    """rows: {name, ip, state, since, last_success_at}."""
    head = f"📋 <b>Сводка</b> {datetime.fromtimestamp(now, tz).strftime('%d.%m.%Y %H:%M')}"
    table = [f"{'сервер':<14} {'состояние':<11} {'с':<11} {'посл. проверка'}"]
    for r in rows:
        st = r["state"] or "-"
        table.append(f"{r['name'][:14]:<14} {st:<11} {fmt_ts(r['since'], tz):<11} {fmt_ts(r['last_success_at'], tz)}")
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["state"] or "-"] = counts.get(r["state"] or "-", 0) + 1
    lines = [head, "<pre>" + escape("\n".join(table)) + "</pre>"]
    lines.append("Итого: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    ch_state = "НЕДОСТУПЕН" if not checkhost_ok else "отвечает, но ДАННЫХ НЕТ" if checkhost_blind else "отвечает"
    lines.append(f"check-host: {ch_state}")
    if no_verdict_line:
        lines.append(escape(no_verdict_line))
    if budget_line:
        lines.append(budget_line)
    if failures_line:
        lines.append(escape(failures_line))
    if weak_line:
        lines.append(escape(weak_line))
    lines.append("Монитор жив.")
    return truncate("\n".join(lines))


def truncate(text: str, limit: int = TG_LIMIT) -> str:
    """Cut at line boundaries so that no HTML tag is split."""
    if len(text) <= limit:
        return text
    out: list[str] = []
    size = 0
    for line in text.split("\n"):
        if size + len(line) + 1 > limit - 30:
            break
        out.append(line)
        size += len(line) + 1
    cut = "\n".join(out)
    if cut.count("<pre>") > cut.count("</pre>"):
        cut += "</pre>"
    return cut + "\n…(обрезано)"
