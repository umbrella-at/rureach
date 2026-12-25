"""Notification delivery: Telegram Bot API sendMessage or stdout (--dry-run)."""
from __future__ import annotations

import asyncio
import html
import logging
import re
import sys
from typing import Protocol

import httpx

log = logging.getLogger(__name__)


# The request did not get to Telegram whole. After any other failure, a read timeout for example, it may have.
NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.WriteError, httpx.WriteTimeout)


class Notifier(Protocol):
    async def send(self, text: str, once: bool = False) -> bool:
        """True: delivered. once: rather not at all than twice, so a message that may have got there counts as delivered."""
        ...

    async def aclose(self) -> None: ...


def html_to_text(text: str) -> str:
    text = re.sub(r'<a href="([^"]+)">([^<]*)</a>', r"\2: \1", text)
    return html.unescape(re.sub(r"</?(b|i|code|pre)>", "", text))


class StdoutNotifier:
    def __init__(self, stream=None):
        self.stream = stream or sys.stdout
        self.sent: list[str] = []

    async def send(self, text: str, once: bool = False) -> bool:
        self.sent.append(text)
        print("=" * 60 + "\n[dry-run] сообщение в Telegram:\n" + html_to_text(text) + "\n" + "=" * 60,
              file=self.stream, flush=True)
        return True

    async def aclose(self) -> None:
        return None


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str, client: httpx.AsyncClient | None = None, sleep=asyncio.sleep):
        self.url = f"https://api.telegram.org/bot{token}/sendMessage"
        self.chat_id = chat_id
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(20.0))
        self.sleep = sleep

    async def send(self, text: str, once: bool = False) -> bool:
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        for attempt in range(4):
            try:
                r = await self.client.post(self.url, json=payload)
            except httpx.HTTPError as e:
                log.warning("telegram: %s", type(e).__name__)
                if once and not isinstance(e, NOT_SENT):
                    log.warning("telegram: ответа нет, сообщение могло дойти, второй раз не отправляю")
                    return True
                await self.sleep(2**attempt * 2)
                continue
            if r.status_code == 200:
                return True
            if r.status_code == 429:
                try:
                    wait = float(r.json().get("parameters", {}).get("retry_after", 5))
                except ValueError:
                    wait = 5.0
                await self.sleep(wait)
                continue
            if r.status_code >= 500:
                await self.sleep(2**attempt * 2)
                continue
            # 400: most likely broken HTML - resend without markup so the alert is not lost
            log.error("telegram: HTTP %s %s", r.status_code, r.text[:300])
            if payload.get("parse_mode"):
                payload = {"chat_id": self.chat_id, "text": html_to_text(text), "disable_web_page_preview": True}
                continue
            return False
        log.error("telegram: сообщение не отправлено после повторов")
        return False

    async def aclose(self) -> None:
        await self.client.aclose()
