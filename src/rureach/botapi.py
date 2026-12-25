"""Telegram Bot API for the setup dialog: whose token it is, whether the bot is free, who pressed Start.

The token is part of the URL, so nothing from httpx goes further than this module: not an exception, not its text.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import httpx

API = "https://api.telegram.org"
TOKEN = re.compile(r"(?<![\w-])\d{5,}:[A-Za-z0-9_-]{30,}(?![\w-])")
ANY_TOKEN = re.compile(r"\d{5,}(?::|%3A)[A-Za-z0-9_-]{30,}", re.IGNORECASE)  # in a URL it follows the word "bot"
START = re.compile(r"/start(?:@\w+)?(?:\s+(\S+))?\s*", re.IGNORECASE)


class BotError(Exception):
    """Base of the things that can go wrong, each with its own advice for the person."""


class BadToken(BotError):
    pass


class BotBusy(BotError):
    """The bot has a webhook, or another program reads its messages."""


class NoAccess(BotError):
    """The bot is fine and may not write to this chat: it was blocked, never started, or the chat is a wrong one."""


class NoConnection(BotError):
    pass


class TelegramDown(BotError):
    def __init__(self, code: int):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Message:
    chat_id: int
    chat_type: str  # private | group | supergroup | channel
    name: str
    username: str | None
    is_start: bool
    code: str | None  # what followed /start


def find_token(text: str) -> str | None:
    """The token in what was pasted: the person may have copied the whole message of BotFather."""
    m = TOKEN.search(text)
    return m.group(0) if m else None


def redact(text: str) -> str:
    return ANY_TOKEN.sub("<токен>", text)


def parse_message(update: dict[str, Any]) -> Message | None:
    m = update.get("message")
    if not isinstance(m, dict) or "chat" not in m:
        return None
    chat, sender = m["chat"], m.get("from") or {}
    name = chat.get("title") or " ".join(x for x in (sender.get("first_name"), sender.get("last_name")) if x) or "без имени"
    start = START.fullmatch((m.get("text") or "").strip())
    return Message(
        chat_id=int(chat["id"]), chat_type=str(chat.get("type", "private")), name=str(name), username=sender.get("username"),
        is_start=start is not None, code=start.group(1) if start else None,
    )


class BotApi:
    def __init__(self, token: str, client: httpx.Client | None = None):
        if not TOKEN.fullmatch(token):  # written into .env by hand
            raise BadToken
        self._url = f"{API}/bot{token}/"
        self._client = client or httpx.Client(timeout=httpx.Timeout(15.0))
        self._offset: int | None = None

    def close(self) -> None:
        self._client.close()

    def _call(self, method: str, wait: float = 0, **params: Any) -> Any:
        try:
            r = self._client.post(self._url + method, json=params, timeout=httpx.Timeout(15.0, read=15.0 + wait))
        except httpx.HTTPError:
            raise NoConnection from None
        if r.status_code in (401, 404):
            raise BadToken
        if r.status_code == 409:
            raise BotBusy
        if r.status_code in (400, 403):
            raise NoAccess
        try:
            body = r.json()
        except ValueError:
            body = None
        if r.status_code != 200 or not isinstance(body, dict) or not body.get("ok"):
            raise TelegramDown(r.status_code)
        return body["result"]

    def username(self) -> str:
        return str(self._call("getMe")["username"])

    def check_free(self, wait: int = 3) -> None:
        """BotBusy if someone else gets the messages of this bot. A foreign webhook is not removed.

        A program that polls the bot shows itself only when it asks again, so listen for a few seconds.
        No offset is sent: the messages stay unread for whoever they belong to.
        """
        if self._call("getWebhookInfo").get("url"):
            raise BotBusy
        self._call("getUpdates", wait=wait, timeout=wait, limit=1)

    def send(self, chat: str, html: str) -> None:
        self._call("sendMessage", chat_id=chat, text=html, parse_mode="HTML")

    def messages(self, wait: int = 25) -> list[Message]:
        """New messages to the bot; waits for them up to `wait` seconds."""
        # whoever used this bot before may have switched messages off
        params: dict[str, Any] = {"timeout": wait, "allowed_updates": ["message"]}
        if self._offset is not None:
            params["offset"] = self._offset
        updates = self._call("getUpdates", wait=wait, **params)
        if updates:
            self._offset = max(int(u["update_id"]) for u in updates) + 1
        return [m for m in map(parse_message, updates) if m]
