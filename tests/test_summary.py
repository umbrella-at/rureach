"""The daily summary gets through a failure of Telegram: tried again for up to two hours, never sent twice a day.
In 0.5.0 one failed attempt lost the summary of the day."""
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from test_two_networks import Clock, make

from rureach.notify import TelegramNotifier
from rureach.storage import Store

TZ = ZoneInfo("Europe/Moscow")
URL = "https://api.telegram.org/botT/sendMessage"


def at(day: int, hour: int, minute: int = 0) -> float:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ).timestamp()


class TheEnd(BaseException):
    """Stops the endless loop of the summary."""


class Telegram:
    """Takes a message only when works(now) says so. Everything as "day hour:minute" of Moscow."""

    def __init__(self, clock, works=lambda now: True):
        self.clock, self.works, self.tried, self.delivered = clock, works, [], []

    async def send(self, text, **_):
        when = datetime.fromtimestamp(self.clock.t, TZ).strftime("%d %H:%M")
        self.tried.append(when)
        ok = self.works(self.clock.t)
        if ok:
            self.delivered.append(when)
        return ok


async def run(start: float, end: float, works=lambda now: True, store=None, notifier=None):
    """The summary loop of a monitor started at one moment and stopped at another."""
    clock = Clock()
    clock.t = start
    mon, *_ = make(store=store or Store(":memory:"), clock=clock)
    mon.notifier = telegram = notifier or Telegram(clock, works)

    async def sleep(seconds):
        if clock.t + seconds >= end:
            clock.t = end
            raise TheEnd
        clock.t += seconds

    mon.sleep = sleep
    with pytest.raises(TheEnd):
        await mon._summary_loop()
    return telegram


async def test_three_refusals_and_one_summary():
    t = await run(at(25, 9), at(27, 9), lambda now: now >= at(25, 10, 15))
    assert t.delivered == ["25 10:15", "26 10:00"]
    assert t.tried == ["25 10:00", "25 10:05", "25 10:10", "25 10:15", "26 10:00"]


async def test_after_two_hours_it_gives_up_until_the_next_day():
    t = await run(at(25, 9), at(27, 9), lambda now: now >= at(25, 12, 1))
    assert t.delivered == ["26 10:00"]
    assert t.tried[0] == "25 10:00" and t.tried[-2] == "25 12:00" and len(t.tried) == 26


async def test_a_restart_while_trying_neither_loses_nor_doubles_it():
    store = Store(":memory:")
    first = await run(at(25, 9), at(25, 10, 7), lambda now: False, store)
    assert first.tried == ["25 10:00", "25 10:05"]
    second = await run(at(25, 10, 8), at(25, 10, 20), store=store)
    assert second.delivered == ["25 10:08"]
    third = await run(at(25, 10, 21), at(26, 10, 1), store=store)
    assert third.delivered == ["26 10:00"]


async def test_a_restart_much_later_does_not_send_an_old_one():
    store = Store(":memory:")
    await run(at(25, 9), at(25, 10, 7), lambda now: False, store)
    t = await run(at(25, 12, 1), at(26, 10, 1), store=store)
    assert t.tried == ["26 10:00"]


async def test_a_start_after_ten_owes_nothing():
    """A new installation, or an update from a version that kept no record: the summary of today may have come already."""
    t = await run(at(25, 10, 30), at(26, 10, 1))
    assert t.tried == ["26 10:00"]


@respx.mock
async def test_the_summary_that_may_have_got_there_is_not_sent_again():
    """Telegram took the request and the answer was lost: a repeat could be the second summary of the day."""
    route = respx.post(URL).mock(side_effect=[httpx.ReadTimeout("x"), httpx.Response(200, json={"ok": True})])
    telegram = TelegramNotifier("T", "1")
    await run(at(25, 9), at(25, 20), notifier=telegram)
    assert route.call_count == 1
    await telegram.aclose()


async def test_an_error_in_the_text_does_not_stop_the_summaries(monkeypatch, caplog):
    texts = iter([RuntimeError("broken"), "завтра"])

    def summary_text(self):
        text = next(texts)
        if isinstance(text, Exception):
            raise text
        return text

    monkeypatch.setattr("rureach.monitor.Monitor.summary_text", summary_text)
    with caplog.at_level(logging.ERROR):
        t = await run(at(25, 9), at(26, 10, 1))
    assert t.tried == ["26 10:00"] and "ошибка ежедневной сводки" in caplog.text


# ---------------------------------------------------------------- what counts as sent
@pytest.mark.parametrize(("error", "once", "requests"), [
    (httpx.ReadTimeout, True, 1), (httpx.RemoteProtocolError, True, 1), (httpx.ReadError, True, 1),
    (httpx.ConnectTimeout, True, 2), (httpx.ConnectError, True, 2),
    (httpx.ReadTimeout, False, 2), (httpx.ConnectTimeout, False, 2),
])
@respx.mock
async def test_a_message_that_may_have_got_there_is_not_repeated_when_asked(error, once, requests):
    """An alert is better twice than never, the summary the other way round."""
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    route = respx.post(URL).mock(side_effect=[error("x"), httpx.Response(200, json={"ok": True})])
    n = TelegramNotifier("T", "1", sleep=sleep)
    assert await n.send("текст", once=once) is True
    assert route.call_count == requests and len(waits) == requests - 1
    await n.aclose()


@respx.mock
async def test_a_refusal_of_telegram_is_not_a_delivery():
    async def sleep(_):
        pass

    respx.post(URL).mock(return_value=httpx.Response(502))
    n = TelegramNotifier("T", "1", sleep=sleep)
    assert await n.send("текст", once=True) is False
    await n.aclose()
