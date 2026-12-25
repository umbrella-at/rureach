"""The Bot API client of the setup dialog: what each answer means, and that the token never gets into an error."""
import json
import traceback

import httpx
import pytest
import respx

from rureach.botapi import BadToken, BotApi, BotBusy, NoAccess, NoConnection, TelegramDown, find_token, parse_message, redact

TOKEN = "1234567890:" + "Ab3" * 11 + "-_"
URL = f"https://api.telegram.org/bot{TOKEN}"


def ok(result):
    return httpx.Response(200, json={"ok": True, "result": result})


@pytest.mark.parametrize(("answer", "error"), [
    (httpx.Response(401, json={"ok": False, "error_code": 401}), BadToken),
    (httpx.Response(404, json={"ok": False, "error_code": 404}), BadToken),
    (httpx.Response(409, json={"ok": False, "error_code": 409}), BotBusy),
    (httpx.Response(400, json={"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}), NoAccess),
    (httpx.Response(403, json={"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked"}), NoAccess),
    (httpx.Response(502, text="<html>Bad Gateway</html>"), TelegramDown),
    (httpx.Response(429, json={"ok": False, "error_code": 429}), TelegramDown),
    (httpx.Response(200, text="not json"), TelegramDown),
    (httpx.ConnectTimeout(f"timed out: {URL}/getMe"), NoConnection),
    (httpx.ConnectError(f"no route: {URL}/getMe"), NoConnection),
    (httpx.ReadTimeout(f"timed out: {URL}/getMe"), NoConnection),
])
@respx.mock
def test_what_an_answer_means(answer, error):
    route = respx.post(f"{URL}/getMe")
    route.mock(**({"side_effect": answer} if isinstance(answer, Exception) else {"return_value": answer}))
    with pytest.raises(error) as e:
        BotApi(TOKEN).username()
    assert route.called
    shown = "".join(traceback.format_exception(e.value)) + repr(e.value) + str(e.value)
    assert TOKEN not in shown and TOKEN.split(":")[1] not in shown


@respx.mock
def test_a_foreign_webhook_is_busy_and_stays():
    respx.post(f"{URL}/getWebhookInfo").mock(return_value=ok({"url": "https://example.com/hook"}))
    others = respx.route().mock(return_value=ok(True))
    with pytest.raises(BotBusy):
        BotApi(TOKEN).check_free()
    assert not others.called, "nothing is deleted or read"


@respx.mock
def test_another_program_that_polls_is_busy():
    respx.post(f"{URL}/getWebhookInfo").mock(return_value=ok({"url": ""}))
    respx.post(f"{URL}/getUpdates").mock(return_value=httpx.Response(409, json={"ok": False}))
    with pytest.raises(BotBusy):
        BotApi(TOKEN).check_free()


@respx.mock
def test_looking_does_not_take_messages_away_and_waiting_confirms_them():
    respx.post(f"{URL}/getWebhookInfo").mock(return_value=ok({"url": ""}))
    update = {"update_id": 7, "message": {"chat": {"id": 5, "type": "private"}, "from": {"first_name": "Иван"}, "text": "/start AB12"}}
    polls = respx.post(f"{URL}/getUpdates").mock(side_effect=[ok([update]), ok([update, {"update_id": 8, "poll": {}}]), ok([])])
    api = BotApi(TOKEN)
    api.check_free()
    (m,) = api.messages()
    assert (m.chat_id, m.name, m.code) == (5, "Иван", "AB12")
    assert api.messages() == []
    asked = [json.loads(c.request.content) for c in polls.calls]
    assert [a.get("offset") for a in asked] == [None, None, 9]
    # the bot is ours only after the look: before it, the setting of its owner is not changed
    assert [a.get("allowed_updates") for a in asked] == [None, ["message"], ["message"]]


@respx.mock
def test_send():
    route = respx.post(f"{URL}/sendMessage").mock(return_value=ok({}))
    BotApi(TOKEN).send("-100500", "<b>да</b>")
    assert json.loads(route.calls.last.request.content) == {"chat_id": "-100500", "text": "<b>да</b>", "parse_mode": "HTML"}


@pytest.mark.parametrize("token", ["", "123:abc", "1234567890", TOKEN + " x"])
def test_a_token_that_cannot_be_one_is_a_bad_token(token):
    with pytest.raises(BadToken):
        BotApi(token)


@pytest.mark.parametrize(("text", "is_start", "code"), [
    ("/start", True, None), ("/start K7F2", True, "K7F2"), ("/start@example_bot K7F2", True, "K7F2"), ("/started", False, None),
    ("привет", False, None), ("/start K7F2 и ещё", False, None),
])
def test_start(text, is_start, code):
    m = parse_message({"message": {"chat": {"id": 1, "type": "private"}, "from": {"first_name": "A", "last_name": "B"}, "text": text}})
    assert (m.is_start, m.code, m.name) == (is_start, code, "A B")


def test_find_and_hide():
    assert find_token(f"  {TOKEN}\n") == find_token(f"token: {TOKEN} keep it") == TOKEN
    for text in ("", "123:abc", TOKEN[:20], "12:34:56"):
        assert find_token(text) is None
    for text in (f"{URL}/getMe", TOKEN, URL.replace(":Ab3", "%3AAb3")):
        assert "Ab3Ab3" not in redact(text) and "<токен>" in redact(text)
