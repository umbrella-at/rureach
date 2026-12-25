"""Main loop: check scheduling, combining sources, notifications."""
from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from . import messages
from .budget import Budget
from .classifier import (
    Combined,
    Verdict,
    aggregate_ports,
    classify_source,
    combine,
    failed_networks,
    is_weak,
    merge_networks,
    weak_networks,
)
from .config import Config, Server
from .models import SourceResult, Status
from .notify import Notifier
from .sources.base import SourceError
from .sources.checkhost import CheckHostSource
from .sources.globalping import PROBE_BROKEN, GlobalpingSource
from .statemachine import AlertState, ServerState, observe, observe_alert
from .storage import Store

log = logging.getLogger(__name__)

NOT_ALARM = (Status.OK, Status.UNKNOWN)

# check-host answers but gives almost no verdicts ("blind"): share of its answers without a verdict in the window
BLIND_ENTER = 0.8
BLIND_EXIT = 0.3  # well below BLIND_ENTER: with one server a single good check of three must not end it
BLIND_MIN_ANSWERS = 3  # one server with one port gives three answers in 30 minutes
SUMMARY_NO_VERDICT_SHARE = 0.05  # the daily summary mentions checks without a verdict from this share on
SUMMARY_RETRY_SECONDS = 300
SUMMARY_RETRY_FOR = 2 * 3600  # later than this the summary of the day is not worth sending


class SourceTrouble:
    """A problem with check-host itself and what the chat knows about it. Kept in the database, survives a restart.

    since: start of the current problem, None if there is none.
    told: the chat has got the message about the current problem.
    owed: length of an earlier problem the chat was told about, while its all-clear is not delivered yet.
    """

    def __init__(self, store: Store, since_key: str, told_key: str, owed_key: str):
        self.store = store
        self.keys = (since_key, told_key, owed_key)
        self.since: float | None = store.get_meta(since_key)
        self.told = bool(store.get_meta(told_key, False))
        self.owed: float | None = store.get_meta(owed_key)

    def _save(self, since: float | None, told: bool, owed: float | None) -> None:
        self.since, self.told, self.owed = since, told, owed
        # since goes last: after a crash in between the problem is found again rather than lost
        for key, value in reversed(list(zip(self.keys, (since, told, owed), strict=True))):
            self.store.set_meta(key, value)

    def begin(self, since: float) -> None:
        self._save(since, False, self.owed)

    def end(self, now: float) -> None:
        assert self.since is not None
        # a problem nobody was told about needs no all-clear, but an earlier one may still be owed
        self._save(None, False, now - self.since if self.told else self.owed)

    def problem_delivered(self, since: float, now: float) -> None:
        if self.since == since:
            self._save(since, True, None)
        else:  # it ended while the message was on its way: now the chat knows about it
            self._save(self.since, self.told, now - since)

    def recovery_delivered(self) -> None:
        self._save(self.since, self.told, None)


class Monitor:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        notifier: Notifier,
        checkhost: CheckHostSource,
        globalping: GlobalpingSource | None = None,
        budget: Budget | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], object] = asyncio.sleep,
    ):
        self.cfg = cfg
        self.store = store
        self.notifier = notifier
        self.ch = checkhost
        self.gp = globalping if cfg.globalping.enabled else None
        self.budget = budget
        self.clock = clock
        self.sleep = sleep
        self.servers = {s.name: s for s in cfg.servers}
        self.locks = {s.name: asyncio.Lock() for s in cfg.servers}
        self.wake = {s.name: asyncio.Event() for s in cfg.servers}
        # latest combined results per port (in memory, for notification texts)
        self.port_combined: dict[str, dict[int, Combined]] = {s.name: {} for s in cfg.servers}
        self.last_ch: dict[tuple[str, int], tuple[float, SourceResult]] = {}
        self.last_gp: dict[tuple[str, int], tuple[float, SourceResult]] = {}
        self.ch_down = SourceTrouble(store, "checkhost_down_since", "checkhost_alert_sent", "checkhost_recovery_owed")
        self.ch_blind = SourceTrouble(store, "checkhost_blind_since", "checkhost_blind_alert_sent", "checkhost_blind_recovery_owed")
        self._ch_notice_in_flight = False
        self.last_round_at: float | None = None  # for heartbeat: the check loop is alive

    # ------------------------------------------------------------------ helpers
    def classify_ch(self, r: SourceResult) -> Verdict:
        c = self.cfg.checkhost
        return classify_source(r, min_ru=c.min_ru_nodes, min_control=c.min_control_nodes)

    def classify_gp(self, r: SourceResult) -> Verdict:
        g = self.cfg.globalping
        return classify_source(r, min_ru=g.min_ru_probes, min_control=g.min_control_probes)

    def fallback_active(self, now: float | None = None) -> bool:
        if not (self.gp and self.cfg.globalping.fallback):
            return False
        if self.ch_blind.since is not None:  # the blindness window is already as long as fallback_after_minutes
            return True
        if self.ch_down.since is None:
            return False
        now = self.clock() if now is None else now
        return now - self.ch_down.since >= self.cfg.globalping.fallback_after_minutes * 60

    def fallback_interval_seconds(self) -> float:
        """Round interval in fallback mode, so as to stay within the fallback budget share."""
        base = self.cfg.interval_minutes * 60
        if not self.budget:
            return base
        tests = sum(len(s.checks) for s in self.cfg.servers) * self.cfg.globalping.tests_per_check
        cap = self.budget.cap("fallback")
        if cap <= 0:
            return float("inf")
        return max(base, math.ceil(tests * 3600 / cap))

    def effective_interval(self) -> float:
        base = self.cfg.interval_minutes * 60
        return max(base, self.fallback_interval_seconds()) if self.fallback_active() else base

    async def _gp_check(self, server: Server, port: int, priority: str, allow_reuse: bool = True) -> SourceResult:
        assert self.gp is not None
        reuse = reuse_cost = None
        prev = self.last_gp.get((server.name, port))
        window = self.cfg.globalping.reuse_window_minutes * 60
        if allow_reuse and prev and self.clock() - prev[0] <= window and prev[1].measurement_id:
            reuse, reuse_cost = prev[1].measurement_id, prev[1].tests_spent or None
        res = await self.gp.check(server.ip, port, priority=priority, reuse=reuse, reuse_cost=reuse_cost)
        if self.cfg.globalping.canaries:
            res = await self.gp.screen(res, priority)
        if any(n.error_kind == PROBE_BROKEN for n in res.nodes.values()):
            # with the same probes the broken one would stay in every repeat: the next check picks new ones
            self.last_gp.pop((server.name, port), None)
        elif res.available and res.measurement_id:
            self.last_gp[(server.name, port)] = (self.clock(), res)
        return res

    def _record(self, server: Server, v: Verdict) -> None:
        r = v.result
        assert r is not None
        self.store.add_check(
            server=server.name,
            ip=server.ip,
            port=r.port,
            source=r.source,
            nodes={"nodes": r.nodes_dict(), "raw": r.raw} if r.available else {"error": r.error},
            verdict=v.status,
            reason=v.reason,
            link=r.link,
            measurement_id=r.measurement_id,
            tests_spent=r.tests_spent,
            ts=self.clock(),
        )

    def _record_combined(self, server: Server, port: int, c: Combined, ts: float) -> None:
        self.store.add_check(
            server=server.name,
            ip=server.ip,
            port=port,
            source="combined",
            nodes={
                "sources": {v.source: str(v.status) for v in c.verdicts},
                "confirmations": c.confirmations,
                "networks": c.failed_networks,
            },
            verdict=c.status,
            reason=c.reason,
            ts=ts,
        )

    def _confirmed_ports(self, name: str) -> dict[int, Status]:
        raw = self.store.get_meta(f"confirmed_ports:{name}") or {}
        return {int(p): Status(v) for p, v in raw.items()}

    def _alert_state(self, name: str) -> AlertState:
        raw = self.store.get_meta(f"alert:{name}")
        if not raw:
            return AlertState()
        return AlertState(
            active=raw["active"],
            status=Status(raw["status"]) if raw["status"] else None,
            bad_since=raw["bad_since"],
            ok_since=raw["ok_since"],
        )

    def _save_alert_state(self, name: str, st: AlertState) -> None:
        self.store.set_meta(
            f"alert:{name}",
            {
                "active": st.active,
                "status": st.status.value if st.status else None,
                "bad_since": st.bad_since,
                "ok_since": st.ok_since,
            },
        )

    # ------------------------------------------------------- check-host health
    # The two _update methods only keep the state and never wait, so parallel rounds cannot get in between.
    # Messages are sent from that state by _send_ch_notices.
    def _update_ch_availability(self, results: list[SourceResult]) -> None:
        now = self.clock()
        # a target check-host cannot check (IPv6) tells nothing about check-host being up or down
        results = [r for r in results if not r.unsupported]
        if results and all(not r.available for r in results):
            if self.ch_down.since is None:
                self.ch_down.begin(now)
        elif any(r.available for r in results) and self.ch_down.since is not None:
            self.ch_down.end(now)

    def blind_window_seconds(self) -> float:
        """At least three rounds of one server, however rare the rounds are."""
        return 60 * max(self.cfg.globalping.fallback_after_minutes, 3 * self.cfg.interval_minutes)

    def _update_ch_blindness(self, results: list[SourceResult]) -> None:
        """check-host is up but almost every answer has too few working nodes for a verdict.

        Looks at the share of answers without a verdict in a sliding window, not at a run of them: a rare
        good check must not hide the outage. The window is read from the database, so a restart does not reset it.
        Failed API calls are not answers: they belong to _update_ch_availability.
        """
        if not any(r.available for r in results):
            return  # nothing new about the quality of answers
        now, window = self.clock(), self.blind_window_seconds()
        answers = [(ts, known) for ts, answered, known in self.store.checkhost_answers_since(now - window) if answered]
        if len(answers) < BLIND_MIN_ANSWERS:
            return
        share = sum(not known for _, known in answers) / len(answers)
        if self.ch_blind.since is None:
            # after a start or an API outage the window is not full yet: a short failure is not blindness
            # (one server: checks at 0, 10 and 20 minutes fill a 30-minute window; 1.1 leaves room for uneven rounds)
            covered = answers[0][0] <= now - window + 1.1 * self.cfg.interval_minutes * 60
            if share < BLIND_ENTER or not covered:
                return
            self.store.set_meta("checkhost_blind_share", share)
            self.ch_blind.begin(next(ts for ts, known in answers if not known))
            log.warning("check-host отвечает, но данных нет: без вердикта %d из %d проверок", round(share * len(answers)), len(answers))
        elif share <= BLIND_EXIT:
            self.ch_blind.end(now)
            log.warning("check-host снова даёт данные")

    async def _send_ch_notices(self) -> None:
        """Send what the chat does not know about check-host yet. Undelivered messages are tried again after the next round.

        One sender at a time: a hanging send() lasts longer than the gap between rounds of different servers,
        and a second round would send the same message again. The other rounds do not wait for it.
        """
        if self._ch_notice_in_flight:
            return
        self._ch_notice_in_flight = True
        try:
            tz, fallback = self.cfg.tz, bool(self.gp and self.cfg.globalping.fallback)
            silent = self.cfg.checkhost.unavailable_alert_minutes * 60
            for trouble, after in ((self.ch_down, silent), (self.ch_blind, 0)):
                since, now = trouble.since, self.clock()
                if since is None:
                    if trouble.owed is None:
                        continue
                    make = messages.checkhost_recovered_message if trouble is self.ch_down else messages.checkhost_sees_again_message
                    if not await self.notifier.send(make(trouble.owed)):
                        return  # Telegram does not work now: no point in trying the other message
                    trouble.recovery_delivered()
                elif not trouble.told and now - since >= after:
                    if trouble is self.ch_down:
                        text = messages.checkhost_unavailable_message(since, now, tz, fallback)
                    else:
                        text = messages.checkhost_blind_message(since, now, tz, self.store.get_meta("checkhost_blind_share", 1.0), fallback)
                    if not await self.notifier.send(text):
                        return
                    trouble.problem_delivered(since, self.clock())
        finally:
            self._ch_notice_in_flight = False

    # ------------------------------------------------------------------ rounds
    async def round(self, server: Server, reason: str = "regular") -> ServerState:
        """One check of all server ports + combining + state machine."""
        async with self.locks[server.name]:
            st, saved_ports = self.store.get_state(server.name)
            # port statuses as of the last confirmed state
            confirmed = {**saved_ports, **self._confirmed_ports(server.name)}
            ch_results = await asyncio.gather(*(self.ch.check(server.ip, p) for p in server.ports))
            self._update_ch_availability(list(ch_results))
            now = self.clock()

            ch_v: dict[int, Verdict] = {}
            for p, r in zip(server.ports, ch_results, strict=True):
                ch_v[p] = self.classify_ch(r)
                self._record(server, ch_v[p])
                if r.available:
                    self.last_ch[(server.name, p)] = (now, r)
            self._update_ch_blindness([r for r in ch_results if not r.unsupported])

            gp_v: dict[int, Verdict] = {}
            gp_wanted: set[int] = set()
            if self.gp and self.fallback_active(now):
                for p in server.ports:
                    if ch_v[p].status is Status.UNKNOWN:
                        gp_wanted.add(p)
                        gp_v[p] = self.classify_gp(await self._gp_check(server, p, "fallback"))
            if self.gp and self.cfg.globalping.confirm_on_alert:
                # in fallback mode only the ports that check-host does see are left here
                tentative = aggregate_ports({p: v.status for p, v in ch_v.items() if p not in gp_v})
                alert = self._alert_state(server.name)
                # Until an alert is raised every PARTIAL_RU is rechecked: Globalping may cancel it or show one more network.
                # A PARTIAL_RU that check-host alone sees from too few networks is rechecked during an alert as well:
                # it would let the alert clear while a network only Globalping can see is still closed.
                recheck = tentative is Status.PARTIAL_RU and (
                    not alert.active or is_weak(tentative, failed_networks(ch_v.values()), self.cfg.alert_min_networks)
                )
                unsettled = st.pending or recheck or (tentative is not Status.UNKNOWN and tentative is not st.state)
                if unsettled:
                    for p in [p for p in server.ports if p not in gp_v]:
                        prev = confirmed.get(p)
                        # a new problem seen by check-host, or a recovery check after a problem
                        if ch_v[p].status not in NOT_ALARM or (
                            ch_v[p].status is Status.OK and prev not in (None, Status.OK, Status.UNKNOWN)
                        ):
                            gp_wanted.add(p)
                            gp_v[p] = self.classify_gp(await self._gp_check(server, p, "confirm"))

            for v in gp_v.values():
                self._record(server, v)

            combined: dict[int, Combined] = {}
            checked_at = self.clock()  # the same for all ports: the records of one check can be put together again
            for p in server.ports:
                c = combine([ch_v[p]] + ([gp_v[p]] if p in gp_v else []))
                gp_missing = p in gp_wanted and gp_v[p].status is Status.UNKNOWN
                if c.status is Status.OK and gp_missing and confirmed.get(p) is Status.SPLIT_RU:
                    # SPLIT_RU is only visible when Globalping takes part: without it, OK does not count as recovery
                    c = Combined(Status.UNKNOWN, c.verdicts, reason="нужен Globalping для проверки восстановления")
                combined[p] = c
                self._record_combined(server, p, c, checked_at)
            log.info(
                "%s [%s] %s", server.name, reason,
                " ".join(f"{p}:{c.status}" + ("" if len(c.verdicts) < 2 else f"({'/'.join(str(v.status) for v in c.verdicts)})")
                         for p, c in combined.items()),
            )
            st = await self._observe(server, combined)
            self.last_round_at = self.clock()
        # last and without the lock: a hanging Telegram delays neither the checks nor the switch to Globalping
        await self._send_ch_notices()
        return st

    async def baseline(self, server: Server) -> ServerState | None:
        """Background Globalping run on the primary port."""
        if not self.gp or self.fallback_active():
            return None
        port = server.primary.port
        async with self.locks[server.name]:
            res = await self._gp_check(server, port, "baseline", allow_reuse=False)
            gv = self.classify_gp(res)
            self._record(server, gv)
            if gv.status is Status.UNKNOWN:
                log.info("%s baseline %s: %s", server.name, port, gv.reason)
                return None
            verdicts = [gv]
            last = self.last_ch.get((server.name, port))
            if last and self.clock() - last[0] <= self.cfg.interval_minutes * 60 * 1.5:
                verdicts.insert(0, self.classify_ch(last[1]))
            c = combine(verdicts)
            self._record_combined(server, port, c, self.clock())
            log.info("%s [baseline] %s:%s (%s)", server.name, port, c.status, "/".join(str(v.status) for v in verdicts))
            st = await self._observe(server, {port: c})
        if st.pending:
            self.wake[server.name].set()  # quick recheck in the server loop
        return st

    def _failed_networks(self, server: Server, ports: dict[int, Combined]) -> set[str] | None:
        """Failed Russian networks behind the server class; None if some port has no record of them.

        A background run checks one port: the class of the others is the saved one, and so are their networks.
        """
        out: set[str] = set()
        for p in server.ports:
            found = ports[p].failed_networks if p in ports else self.store.last_failed_networks(server.name, p)
            if found is None:
                return None
            out.update(found)
        return set(merge_networks(out))

    async def _observe(self, server: Server, ports: dict[int, Combined]) -> ServerState:
        now = self.clock()
        st, saved = self.store.get_state(server.name)
        statuses = {p: saved.get(p, Status.UNKNOWN) for p in server.ports}
        statuses.update({p: c.status for p, c in ports.items()})
        self.port_combined[server.name].update(ports)

        observed = aggregate_ports(statuses)
        new_st, tr = observe(st, observed, now, self.cfg.confirm_count)
        # per port, the DB keeps the last known (non-UNKNOWN) status
        keep = {p: (s if s is not Status.UNKNOWN else saved.get(p, s)) for p, s in statuses.items()}
        self.store.save_state(server.name, new_st, keep)
        if new_st.pending:
            log.info("%s: кандидат %s (%d/%d), текущее %s", server.name, new_st.candidate,
                     new_st.candidate_count, self.cfg.confirm_count, new_st.state or "-")
        if tr:
            log.warning("%s: %s -> %s", server.name, tr.old, tr.new)
            self.store.set_meta(f"confirmed_ports:{server.name}", {str(p): s.value for p, s in keep.items()})
        networks = self._failed_networks(server, ports)
        weak = is_weak(observed, networks, self.cfg.alert_min_networks)
        alert, event = observe_alert(
            self._alert_state(server.name),
            observed,
            now,
            self.cfg.alert_raise_minutes * 60,
            self.cfg.alert_clear_minutes * 60,
            weak,
        )
        if weak:
            log.info("%s: %s, тревоги нет", server.name, messages.weak_note(sorted(networks)))
        if event:
            log.warning("%s: уведомление %s -> %s", server.name, event.old, event.new)
            detail = {
                p: self.port_combined[server.name].get(p) or Combined(statuses[p], [])
                for p in server.ports
            }
            still_failing = sorted(networks) if weak else []
            if not await self.notifier.send(messages.transition_message(server, event, detail, self.cfg.tz, still_failing)):
                return new_st  # do not save the alert state: the next check will send again
        self._save_alert_state(server.name, alert)
        return new_st

    # ------------------------------------------------------------------- loops
    async def _sleep_or_wake(self, name: str, delay: float) -> bool:
        ev = self.wake[name]
        try:
            await asyncio.wait_for(ev.wait(), timeout=max(0.0, delay))
            woke = True
        except TimeoutError:
            woke = False
        ev.clear()
        return woke

    async def _server_loop(self, server: Server, offset: float) -> None:
        await self._sleep_or_wake(server.name, offset)
        next_regular = self.clock()
        retries = 0
        while True:
            now = self.clock()
            if now >= next_regular:
                reason, retries = "regular", 0
                next_regular = now + self.effective_interval()
            else:
                reason = "retry"
            try:
                st = await self.round(server, reason)
            except Exception:  # noqa: BLE001 - a single failure must not stop monitoring
                log.exception("%s: ошибка проверки", server.name)
                st = ServerState()
            if st.pending and retries < self.cfg.max_quick_retries:
                retries += 1
                delay = self.cfg.retry_delay_seconds
            else:
                delay = next_regular - self.clock()
            if await self._sleep_or_wake(server.name, delay):
                retries = 0

    async def _baseline_loop(self) -> None:
        servers = list(self.servers.values())
        if not self.gp or not servers or self.cfg.globalping.baseline_interval_minutes <= 0:
            return
        step = self.cfg.globalping.baseline_interval_minutes * 60 / len(servers)
        await self.sleep(step / 2)
        while True:
            for s in servers:
                try:
                    await self.baseline(s)
                except Exception:  # noqa: BLE001
                    log.exception("%s: ошибка baseline", s.name)
                await self.sleep(step)

    def next_summary_at(self, now: float) -> float:
        tz = self.cfg.tz
        local = datetime.fromtimestamp(now, tz)
        target = local.replace(
            hour=self.cfg.daily_summary_time.hour, minute=self.cfg.daily_summary_time.minute, second=0, microsecond=0
        )
        if target.timestamp() <= now:
            target = (local + timedelta(days=1)).replace(
                hour=self.cfg.daily_summary_time.hour, minute=self.cfg.daily_summary_time.minute, second=0, microsecond=0
            )
        return target.timestamp()

    def summary_text(self) -> str:
        rows = []
        for s in self.cfg.servers:
            st, _ = self.store.get_state(s.name)
            rows.append({
                "name": s.name,
                "ip": s.ip,
                "state": st.state.value if st.state else None,
                "since": st.since,
                "last_success_at": st.last_success_at,
            })
        budget_line = None
        if self.gp and self.budget:
            budget_line = f"Globalping: {self.budget.spent()}/{self.budget.per_hour} тестов за последний час"
        return messages.daily_summary(
            rows, self.cfg.tz, self.clock(), self.ch_down.since is None, budget_line, self._failures_line(),
            checkhost_blind=self.ch_blind.since is not None, no_verdict_line=self._no_verdict_line(),
            weak_line=self._weak_line(),
        )

    def _weak_line(self) -> str | None:
        """Checks of the last day that raise no alert because too few networks failed. Such an outage can be real."""
        checks: dict[str, dict[float, list[tuple[Status, list[str] | None]]]] = {}
        for server, ts, _, status, networks in self.store.combined_since(self.clock() - 86400):
            if status is not Status.UNKNOWN:
                checks.setdefault(server, {}).setdefault(ts, []).append((status, networks))
        parts = []
        for s in self.cfg.servers:
            weak, total, seen = 0, 0, set()
            for ports in checks.get(s.name, {}).values():
                if any(n is None for _, n in ports):  # recorded before 0.5.0
                    continue
                found = weak_networks([st for st, _ in ports], [x for _, n in ports for x in n or []], self.cfg.alert_min_networks)
                total += 1
                weak += bool(found)
                seen.update(found)
            if weak:
                parts.append(f"{s.name} {weak}/{total} ({messages.networks_text(merge_networks(seen))})")
        return messages.weak_summary_line(parts, self.cfg.alert_min_networks) if parts else None

    def _no_verdict_line(self) -> str | None:
        answers = self.store.checkhost_answers_since(self.clock() - 86400)
        missing = sum(not known for _, _, known in answers)
        if not missing or missing / len(answers) < SUMMARY_NO_VERDICT_SHARE:
            return None
        return f"Проверок check-host без вердикта за сутки: {missing} из {len(answers)} ({100 * missing / len(answers):.0f}%)"

    def _failures_line(self) -> str | None:
        counts = self.store.checkhost_failures_since(self.clock() - 86400)
        parts = [
            f"{s.name} {counts[s.name][0]}/{counts[s.name][1]}"
            for s in self.cfg.servers
            if counts.get(s.name, (0, 0))[0]
        ]
        return "Сбои check-host за сутки: " + ", ".join(parts) if parts else None

    async def _summary_loop(self) -> None:
        # summary_due: the time of a summary that has not gone yet. It is in the database, so a restart neither loses
        # the summary nor sends it again.
        due = self.store.get_meta("summary_due")
        if due is not None and self.clock() - due > SUMMARY_RETRY_FOR:
            due = None
        while True:
            try:
                if due is None:
                    due = self.next_summary_at(self.clock())
                    await self.sleep(max(1.0, due - self.clock()))
                    self.store.set_meta("summary_due", due)
                await self._deliver_summary(due)
                self.store.set_meta("summary_due", None)
            except Exception:  # noqa: BLE001
                log.exception("ошибка ежедневной сводки")
            due = None
            await self.sleep(61)

    async def _deliver_summary(self, due: float) -> None:
        while not await self.notifier.send(self.summary_text(), once=True):
            if self.clock() + SUMMARY_RETRY_SECONDS - due > SUMMARY_RETRY_FOR:
                log.warning("ежедневная сводка не ушла за два часа, следующая по расписанию")
                return
            log.info("ежедневная сводка не ушла, повтор через %d мин", SUMMARY_RETRY_SECONDS // 60)
            await self.sleep(SUMMARY_RETRY_SECONDS)

    async def refresh_nodes(self) -> None:
        try:
            catalog = await self.ch.refresh_nodes()
            self.store.set_meta("checkhost_catalog", catalog)
        except SourceError as e:
            cached = self.store.get_meta("checkhost_catalog")
            log.warning("check-host: список узлов не получен (%s), %s", e, "беру из кэша" if cached else "беру узлы по умолчанию")
            if cached:
                self.ch.set_catalog(cached)

    async def _maintenance_loop(self) -> None:
        while True:
            await self.sleep(self.cfg.checkhost.nodes_refresh_hours * 3600)
            await self.refresh_nodes()
            removed = self.store.cleanup(self.clock() - self.cfg.history_days * 86400)
            log.info("очистка истории: удалено %d записей", removed)

    def heartbeat_ok(self) -> bool:
        """Ping the external heartbeat only if checks are actually running."""
        if self.last_round_at is None:
            return False
        return self.clock() - self.last_round_at <= 2 * self.effective_interval() + 120

    async def _heartbeat_loop(self) -> None:
        if not self.cfg.heartbeat_url:
            return
        import httpx

        async with httpx.AsyncClient(timeout=10) as client:
            while True:
                await self.sleep(self.cfg.heartbeat_interval_minutes * 60)
                if not self.heartbeat_ok():
                    log.warning("heartbeat пропущен: проверки давно не завершались")
                    continue
                try:
                    await client.get(self.cfg.heartbeat_url)
                except httpx.HTTPError as e:
                    log.warning("heartbeat: %s", type(e).__name__)

    def cleanup_history(self) -> int:
        """Delete checks older than history_days and say in the journal how many and up to when."""
        cutoff = self.clock() - self.cfg.history_days * 86400
        removed = self.store.cleanup(cutoff)
        log.info(
            "чистка истории: удалено записей проверок: %d (старше %d дн., граница %s)",
            removed, self.cfg.history_days, datetime.fromtimestamp(cutoff, UTC).strftime("%Y-%m-%d %H:%M UTC"),
        )
        return removed

    async def run(self) -> None:
        # a server removed during an alert and added again later must start clean: with the old state it would
        # look already reported, and a new problem would stay silent
        gone = self.store.forget_servers_except(list(self.servers))
        if gone:
            log.info("забыто состояние серверов, которых нет в конфиге: %s", ", ".join(gone))
        await self.refresh_nodes()
        self.cleanup_history()
        servers = list(self.servers.values())
        step = self.cfg.interval_minutes * 60 / max(1, len(servers))
        log.info(
            "старт: %d серверов, интервал %s мин (шаг %.0f с), Globalping %s, бюджет %s/ч",
            len(servers), self.cfg.interval_minutes, step,
            "вкл" if self.gp else "выкл", self.budget.per_hour if self.budget else "-",
        )
        tasks = [asyncio.create_task(self._server_loop(s, i * step), name=f"server:{s.name}") for i, s in enumerate(servers)]
        tasks += [
            asyncio.create_task(self._baseline_loop(), name="baseline"),
            asyncio.create_task(self._summary_loop(), name="summary"),
            asyncio.create_task(self._maintenance_loop(), name="maintenance"),
            asyncio.create_task(self._heartbeat_loop(), name="heartbeat"),
        ]
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()
