"""Confirmation of server state changes and the alert decision.

The state changes only when the new value has been observed confirm_count times in a row.
UNKNOWN neither confirms nor resets the candidate: it means missing data.

The alert is separate from the state: it is raised after a continuous non-OK period
and cleared after a continuous OK period. UNKNOWN does not affect these periods.

A weak PARTIAL_RU (classifier.is_weak: failures from too few networks) is not a reason for an alert,
so the alert treats it as OK: it raises nothing, stops the countdown to an alert and lets an active alert clear.
Otherwise one network that stays closed would keep the alert active, and the next real outage would come unannounced.
"""
from __future__ import annotations

from dataclasses import dataclass, replace

from .models import Status


@dataclass(frozen=True)
class ServerState:
    state: Status | None = None  # None: never confirmed yet (fresh start)
    since: float | None = None  # since when the state has been in effect
    candidate: Status | None = None
    candidate_count: int = 0
    candidate_since: float | None = None
    problem_since: float | None = None  # start of the continuous non-OK period (for downtime)
    last_success_at: float | None = None  # last check that returned data (not UNKNOWN)

    @property
    def pending(self) -> bool:
        return self.candidate is not None


@dataclass(frozen=True)
class Transition:
    old: Status | None
    new: Status
    at: float  # when the new state was first observed
    downtime: float | None = None  # for recovery: how long the non-OK period lasted

    @property
    def is_recovery(self) -> bool:
        return self.new is Status.OK and self.old is not None


def observe(st: ServerState, observed: Status, now: float, confirm_count: int) -> tuple[ServerState, Transition | None]:
    if observed is Status.UNKNOWN:
        return st, None

    st = replace(st, last_success_at=now)

    # First start: OK is accepted immediately and silently, problems are confirmed as usual.
    if st.state is None and observed is Status.OK:
        return replace(st, state=Status.OK, since=now, candidate=None, candidate_count=0, candidate_since=None), None

    if observed is st.state:
        return replace(st, candidate=None, candidate_count=0, candidate_since=None), None

    if observed is st.candidate:
        st = replace(st, candidate_count=st.candidate_count + 1)
    else:
        st = replace(st, candidate=observed, candidate_count=1, candidate_since=now)

    if st.candidate_count < confirm_count:
        return st, None

    at = st.candidate_since if st.candidate_since is not None else now
    old = st.state
    downtime = None
    problem_since = st.problem_since
    if observed is Status.OK:
        if problem_since is not None:
            downtime = at - problem_since
        problem_since = None
    elif old in (None, Status.OK):
        problem_since = at

    new_st = replace(
        st,
        state=observed,
        since=at,
        candidate=None,
        candidate_count=0,
        candidate_since=None,
        problem_since=problem_since,
    )
    return new_st, Transition(old=old, new=observed, at=at, downtime=downtime)


@dataclass(frozen=True)
class AlertState:
    active: bool = False
    status: Status | None = None  # the state the alert was raised with
    bad_since: float | None = None  # start of the continuous non-OK period
    ok_since: float | None = None  # start of the continuous OK period while the alert is active


def observe_alert(
    st: AlertState, observed: Status, now: float, raise_seconds: float, clear_seconds: float, weak: bool = False
) -> tuple[AlertState, Transition | None]:
    if observed is Status.UNKNOWN:
        return st, None
    if weak:
        observed = Status.OK

    if observed is Status.OK:
        if not st.active:
            return AlertState(), None
        ok_since = st.ok_since if st.ok_since is not None else now
        if now - ok_since < clear_seconds:
            return replace(st, ok_since=ok_since), None
        return AlertState(), Transition(old=st.status, new=observed, at=ok_since, downtime=ok_since - st.bad_since)

    if st.active:
        return replace(st, ok_since=None), None
    bad_since = st.bad_since if st.bad_since is not None else now
    if now - bad_since < raise_seconds:
        return replace(st, bad_since=bad_since), None
    return (
        AlertState(active=True, status=observed, bad_since=bad_since),
        Transition(old=Status.OK, new=observed, at=bad_since),
    )
