"""Questions and answers in a terminal."""
from __future__ import annotations

import os
import re
import select
import sys
import unicodedata

ESCAPES = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b.")
# Latin only: in the Russian layout "н" is on the key of Y, so whoever presses Y there would be understood as "нет"
YES = {"y", "yes"}
NO = {"n", "no"}


class Interrupted(Exception):
    """Ctrl+C, Ctrl+D or a closed terminal."""


def clean(text: str, limit: int = 200) -> str:
    """One printable line: no escape sequences, control or invisible characters.

    For what the person types (arrows, a paste in brackets) and for names that come from Telegram, where anyone can
    put a sequence that repaints the screen.
    """
    text = ESCAPES.sub("", text)
    text = "".join(" " if c.isspace() else c for c in text if c.isspace() or not unicodedata.category(c).startswith("C"))
    return " ".join(text.split())[:limit]


def ports_text(ports: list[int]) -> str:
    """порт 443; порты 443 и 22; порты 443, 80 и 22."""
    if len(ports) == 1:
        return f"порт {ports[0]}"
    return f"порты {', '.join(map(str, ports[:-1]))} и {ports[-1]}"


class Dialog:
    def __init__(self) -> None:
        for stream in (sys.stdin, sys.stdout):
            if hasattr(stream, "reconfigure"):  # a hoster's console may come with no locale at all
                stream.reconfigure(encoding="utf-8", errors="replace")
        try:
            import readline  # arrows and editing in input()

            readline.set_auto_history(False)  # an arrow at the next question must not bring the token back
        except ImportError:
            pass

    def say(self, text: str = "") -> None:
        print(text, flush=True)

    def ask(self, question: str, whole_paste: bool = False) -> str:
        """What is typed stays visible: in web consoles paste often fails and a token is typed by hand.

        One answer to one question: the other lines of a paste, or Enter pressed while waiting, must not answer the
        questions that follow. whole_paste: those lines belong to the answer.
        """
        try:
            self._typed(0)
            line = input(question + " ")
            rest = self._typed(0.2)
        except (KeyboardInterrupt, EOFError):
            raise Interrupted from None
        return clean(f"{line} {rest}" if whole_paste else line, limit=4000)

    @staticmethod
    def _typed(wait: float) -> str:
        """Takes what is typed already and not read yet; waits for more of it up to `wait` seconds."""
        if not sys.stdin.isatty():
            return ""
        fd, out = sys.stdin.fileno(), b""
        while select.select([fd], [], [], wait)[0]:
            data = os.read(fd, 4096)
            if not data:
                break
            out += data
        return out.decode("utf-8", "replace")

    def yes(self, question: str, default: bool = True) -> bool:
        keys = "Enter - да, N - нет" if default else "Enter - нет, Y - да"
        while True:
            answer = self.ask(f"{question} {keys}:").lower()
            if not answer:
                return default
            if answer in YES:
                return True
            if answer in NO:
                return False
            self.say(f"Нужна латинская буква, переключите раскладку: {keys}")
