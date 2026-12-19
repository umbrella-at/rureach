"""State change confirmation and recovery."""
from rureach.models import Status
from rureach.statemachine import AlertState, ServerState, observe, observe_alert

S = Status


def run(seq, st=None, confirm=2, t0=1000.0, step=60.0):
    st = st or ServerState(state=S.OK, since=0)
    transitions = []
    for i, obs in enumerate(seq):
        st, tr = observe(st, obs, t0 + i * step, confirm)
        if tr:
            transitions.append(tr)
    return st, transitions


def test_single_bad_result_does_not_change_state():
    st, trs = run([S.BLOCKED_RU])
    assert st.state is S.OK and st.candidate is S.BLOCKED_RU and st.candidate_count == 1
    assert trs == [] and st.pending


def test_two_in_a_row_confirms():
    st, trs = run([S.BLOCKED_RU, S.BLOCKED_RU])
    assert st.state is S.BLOCKED_RU and not st.pending
    assert len(trs) == 1 and trs[0].old is S.OK and trs[0].new is S.BLOCKED_RU
    assert trs[0].at == 1000.0  # time of the first observation
    assert st.problem_since == 1000.0


def test_flap_resets_candidate():
    st, trs = run([S.BLOCKED_RU, S.OK, S.BLOCKED_RU])
    assert st.state is S.OK and st.candidate_count == 1 and trs == []


def test_different_bad_states_restart_candidate():
    st, trs = run([S.BLOCKED_RU, S.DOWN, S.DOWN])
    assert st.state is S.DOWN
    assert [t.new for t in trs] == [S.DOWN]


def test_unknown_neither_confirms_nor_resets():
    st, trs = run([S.BLOCKED_RU, S.UNKNOWN, S.UNKNOWN, S.BLOCKED_RU])
    assert st.state is S.BLOCKED_RU and len(trs) == 1


def test_unknown_does_not_update_last_success():
    st, _ = run([S.OK, S.UNKNOWN])
    assert st.last_success_at == 1000.0


def test_recovery_with_downtime():
    st, trs = run([S.BLOCKED_RU, S.BLOCKED_RU, S.BLOCKED_RU, S.OK, S.OK], step=600)
    rec = trs[-1]
    assert rec.is_recovery and rec.old is S.BLOCKED_RU
    # problem since t=1000, OK first seen at t=1000+3*600
    assert rec.downtime == 1800
    assert st.problem_since is None


def test_downtime_spans_several_bad_states():
    seq = [S.BLOCKED_RU, S.BLOCKED_RU, S.DOWN, S.DOWN, S.OK, S.OK]
    st, trs = run(seq, step=100)
    assert [t.new for t in trs] == [S.BLOCKED_RU, S.DOWN, S.OK]
    assert trs[-1].downtime == 400  # from the first BLOCKED (t=1000) to the first OK (t=1400)


def test_confirm_count_three():
    st, trs = run([S.DOWN, S.DOWN], confirm=3)
    assert st.state is S.OK and trs == []
    st, trs = run([S.DOWN, S.DOWN, S.DOWN], confirm=3)
    assert st.state is S.DOWN and len(trs) == 1


def test_fresh_start_ok_is_silent():
    st, trs = run([S.OK], st=ServerState())
    assert st.state is S.OK and trs == []


def test_fresh_start_problem_is_confirmed_and_reported():
    st, trs = run([S.BLOCKED_RU, S.BLOCKED_RU], st=ServerState())
    assert st.state is S.BLOCKED_RU
    assert trs[0].old is None and not trs[0].is_recovery


def test_partial_and_split_are_own_states():
    st, trs = run([S.PARTIAL_RU, S.PARTIAL_RU, S.SPLIT_RU, S.SPLIT_RU, S.OK, S.OK])
    assert [t.new for t in trs] == [S.PARTIAL_RU, S.SPLIT_RU, S.OK]


def run_alert(seq, st=None, raise_s=1200, clear_s=1800, step=600.0, t0=1000.0):
    st = st or AlertState()
    events = []
    for i, obs in enumerate(seq):
        st, ev = observe_alert(st, obs, t0 + i * step, raise_s, clear_s)
        if ev:
            events.append(ev)
    return st, events


def test_alert_raises_only_after_full_window():
    st, ev = run_alert([S.PARTIAL_RU, S.PARTIAL_RU])
    assert ev == [] and not st.active and st.bad_since == 1000.0
    st, ev = run_alert([S.PARTIAL_RU, S.PARTIAL_RU, S.PARTIAL_RU])
    assert st.active and len(ev) == 1
    assert ev[0].old is S.OK and ev[0].new is S.PARTIAL_RU and ev[0].at == 1000.0


def test_alert_ok_restarts_raise_window():
    st, ev = run_alert([S.BLOCKED_RU, S.BLOCKED_RU, S.OK, S.BLOCKED_RU, S.BLOCKED_RU])
    assert ev == [] and st.bad_since == 1000.0 + 3 * 600


def test_alert_unknown_does_not_touch_windows():
    st, ev = run_alert([S.BLOCKED_RU, S.UNKNOWN, S.BLOCKED_RU])
    assert st.active and len(ev) == 1
    st, ev = run_alert([S.BLOCKED_RU, S.UNKNOWN, S.UNKNOWN])
    assert ev == [] and st.bad_since == 1000.0


def test_alert_clears_only_after_full_ok_window():
    bad = [S.SPLIT_RU] * 3
    st, ev = run_alert(bad + [S.OK, S.OK, S.OK])
    assert st.active and len(ev) == 1
    st, ev = run_alert(bad + [S.OK, S.OK, S.OK, S.OK])
    assert not st.active and st == AlertState()
    rec = ev[-1]
    assert rec.is_recovery and rec.old is S.SPLIT_RU
    assert rec.at == 1000.0 + 3 * 600 and rec.downtime == 1800


def test_alert_bad_result_restarts_clear_window():
    st, ev = run_alert([S.SPLIT_RU] * 3 + [S.OK, S.OK, S.PARTIAL_RU, S.OK, S.OK, S.OK])
    assert st.active and len(ev) == 1 and st.ok_since == 1000.0 + 6 * 600


def test_alert_status_change_while_active_is_silent():
    st, ev = run_alert([S.PARTIAL_RU] * 3 + [S.SPLIT_RU, S.BLOCKED_RU])
    assert len(ev) == 1 and st.status is S.PARTIAL_RU


def test_alert_ignores_short_flaps():
    st, ev = run_alert([S.PARTIAL_RU, S.OK] * 20)
    assert ev == [] and not st.active
