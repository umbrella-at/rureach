"""Messages about check-host itself: none is lost when Telegram fails, none is sent twice by parallel rounds."""
import asyncio

import pytest
from test_blindness import FIVE, make, run

DOWN, UP = "check-host.net недоступен", "снова отвечает"
BLIND, SEES = "отвечает, но данных нет", "снова даёт данные"
KINDS = [("down", DOWN, UP), ("nodata", BLIND, SEES)]  # answer of check-host, problem message, all-clear


class Telegram:
    """send() takes its results from the script; the last one repeats. gate: send() hangs until it is set."""

    def __init__(self, *script):
        self.script = list(script) or [True]
        self.attempts: list[str] = []
        self.delivered: list[str] = []
        self.gate: asyncio.Event | None = None

    async def send(self, text):
        self.attempts.append(text)
        if self.gate:
            await self.gate.wait()
        ok = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if ok:
            self.delivered.append(text)
        return ok


def start(telegram, **kw):
    mon, gp, _, clock, store = make(FIVE, **kw)
    mon.notifier = telegram
    return mon, gp, clock, store


async def until_first_attempt(mon, clock, telegram, answer):
    """Rounds one by one up to the one that tries to send."""
    mon.ch.answer = lambda *_: answer
    before = len(telegram.attempts)
    for i in range(100):
        await mon.round(FIVE[i % 5])
        if len(telegram.attempts) > before:
            return
        clock.t += 120
    raise AssertionError("no attempt to send")


async def test_unavailable_is_marked_as_sent_only_after_delivery():
    tg = Telegram(False, False, True)
    mon, _, clock, store = start(tg)
    await until_first_attempt(mon, clock, tg, "down")
    assert (len(tg.attempts), store.get_meta("checkhost_alert_sent")) == (1, False)
    await mon.round(FIVE[0])
    assert (len(tg.attempts), store.get_meta("checkhost_alert_sent")) == (2, False)
    await mon.round(FIVE[1])
    assert (len(tg.attempts), store.get_meta("checkhost_alert_sent")) == (3, True)
    await run(mon, clock, 60, lambda *_: "down")
    assert len(tg.attempts) == 3 and len(tg.delivered) == 1 and DOWN in tg.delivered[0]


@pytest.mark.parametrize(("answer", "problem", "clear"), KINDS)
async def test_two_failures_then_one_message(answer, problem, clear):
    tg = Telegram(False, False, True)
    mon, _, clock, _ = start(tg)
    await run(mon, clock, 120, lambda *_: answer)
    assert len(tg.attempts) == 3 and len(tg.delivered) == 1 and problem in tg.delivered[0]
    await run(mon, clock, 60, lambda *_: "open")
    assert len(tg.delivered) == 2 and clear in tg.delivered[1]


@pytest.mark.parametrize(("answer", "problem", "clear"), KINDS)
async def test_parallel_rounds_send_once_while_telegram_hangs(answer, problem, clear):
    tg = Telegram(True)
    mon, gp, clock, _ = start(tg)
    await run(mon, clock, 60, lambda *_: "open")
    mon.ch.answer = lambda *_: answer
    tg.gate = asyncio.Event()
    tasks = []
    for i in range(40):  # rounds start one after another and overlap, as in the real schedule
        tasks.append(asyncio.create_task(mon.round(FIVE[i % 5])))
        await asyncio.wait(tasks, timeout=0.01)
        clock.t += 120
    assert len(tg.attempts) == 1
    assert gp.calls and mon.fallback_active()  # Globalping already works while the message hangs
    tg.gate.set()
    await asyncio.gather(*tasks)
    await run(mon, clock, 20, lambda *_: answer)
    assert len(tg.attempts) == 1 and problem in tg.delivered[0]


@pytest.mark.parametrize(("answer", "problem", "clear"), KINDS)
async def test_restart_after_a_failure_sends_the_message(answer, problem, clear):
    tg = Telegram(False)
    mon, _, clock, store = start(tg)
    await until_first_attempt(mon, clock, tg, answer)
    assert tg.delivered == []
    tg = Telegram(True)
    mon, _, clock, _ = start(tg, store=store, clock=clock)
    mon.ch.answer = lambda *_: answer
    await mon.round(FIVE[0])
    assert len(tg.delivered) == 1 and problem in tg.delivered[0]
    tg = Telegram(True)
    mon, _, clock, _ = start(tg, store=store, clock=clock)  # and a restart after the delivery repeats nothing
    await run(mon, clock, 20, lambda *_: answer)
    assert tg.attempts == []


@pytest.mark.parametrize(("answer", "problem", "clear"), KINDS)
async def test_no_all_clear_for_a_problem_nobody_heard_of(answer, problem, clear):
    tg = Telegram(False)
    mon, _, clock, _ = start(tg)
    await run(mon, clock, 90, lambda *_: answer)
    assert tg.attempts and all(problem in t for t in tg.attempts)
    await run(mon, clock, 60, lambda *_: "open")  # it is over before Telegram comes back
    assert not mon.fallback_active()
    tg.script = [True]
    await run(mon, clock, 60, lambda *_: "open")
    assert tg.delivered == [] and not any(clear in t for t in tg.attempts)


@pytest.mark.parametrize(("answer", "problem", "clear"), KINDS)
async def test_failed_all_clear_is_repeated(answer, problem, clear):
    tg = Telegram(True)
    mon, _, clock, store = start(tg)
    await run(mon, clock, 60, lambda *_: answer)
    tg.script = [False]
    await run(mon, clock, 60, lambda *_: "open")
    assert len(tg.delivered) == 1 and clear in tg.attempts[-1] and not mon.fallback_active()
    tg = Telegram(False, True)
    mon, _, clock, _ = start(tg, store=store, clock=clock)  # the debt survives a restart
    await run(mon, clock, 60, lambda *_: "open")
    assert len(tg.attempts) == 2 and len(tg.delivered) == 1 and clear in tg.delivered[0]


@pytest.mark.parametrize(("answer", "problem", "clear"), KINDS)
async def test_recovery_while_the_problem_message_is_on_its_way(answer, problem, clear):
    """The message is accepted after check-host came back: the chat knows the problem, so it must get the all-clear."""
    tg = Telegram(True)
    mon, _, clock, _ = start(tg)
    tg.gate = asyncio.Event()
    task = asyncio.create_task(until_first_attempt(mon, clock, tg, answer))
    async with asyncio.timeout(5):  # a message on its way must not block the rounds
        while not tg.attempts:
            await asyncio.sleep(0)
        await run(mon, clock, 60, lambda *_: "open")
    assert not mon.fallback_active() and len(tg.attempts) == 1
    tg.gate.set()
    await task
    await run(mon, clock, 20, lambda *_: "open")
    assert [problem in tg.delivered[0], clear in tg.delivered[1], len(tg.attempts)] == [True, True, 2]


async def test_new_outage_holds_back_an_undelivered_all_clear():
    tg = Telegram(True)
    mon, _, clock, _ = start(tg)
    await run(mon, clock, 60, lambda *_: "down")
    tg.script = [False]
    await run(mon, clock, 10, lambda *_: "open")
    tg.script, tried = [True], len(tg.attempts)
    await run(mon, clock, 20, lambda *_: "down")  # down again: "it answers again" would be a lie now
    assert len(tg.attempts) == tried
    await run(mon, clock, 60, lambda *_: "down")
    await run(mon, clock, 20, lambda *_: "open")
    assert [DOWN in tg.delivered[0], DOWN in tg.delivered[1], UP in tg.delivered[2], len(tg.delivered)] == [True, True, True, 3]


@pytest.mark.parametrize(("answer", "problem", "clear"), KINDS)
async def test_fallback_does_not_need_telegram(answer, problem, clear):
    tg = Telegram(False)
    mon, gp, clock, _ = start(tg)
    await run(mon, clock, 90, lambda *_: answer)
    assert mon.fallback_active() and tg.delivered == []
    assert {c["priority"] for c in gp.calls} == {"fallback"}
