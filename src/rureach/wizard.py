"""`rureach setup` and `rureach add`: questions in plain Russian instead of editing two files by hand.

Nothing here needs the database. Settings are written whole or not at all (Host.write), .env after step 2 and
config.yaml after step 3, so an interrupted setup is simply run again.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import ipaddress
import math
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import configedit
from .botapi import BadToken, BotApi, BotBusy, BotError, Message, NoAccess, NoConnection, TelegramDown, find_token, redact
from .budget import Budget
from .classifier import combine
from .config import FORBIDDEN_NAME_CHARS, Config, ConfigError, parse_config
from .dialog import Dialog, Interrupted, clean, ports_text
from .host import FIRST_PORTS, Host, is_public
from .models import SourceResult, Status
from .notify import StdoutNotifier
from .storage import Store

INSTALL = "bash <(curl -fsSL https://github.com/umbrella-at/rureach/releases/latest/download/get.sh)"
MANUAL = "https://github.com/umbrella-at/rureach/blob/main/docs/details.md#установка-вручную"
DATABASE = "/var/lib/rureach/state.db"
# config.example.yaml as install.sh has ever copied it: a file with one of these sums is not anybody's settings
EXAMPLE_SHA256 = {
    "d28d3d1f0bc0bdae4d60fe8c74a572654913749d1c56c996d361a993feb8b686",
    "60b21ebae7103f0a6dca84017b97135962e3e5e6813f46bb41b441a3bdf17420",  # 0.3.0 - 0.4.3
    "fd9940b7ff006ea2ef7a8bbd0fd63a1835857a96ac7fdccc1dd7b84d2abdaf34",  # 0.5.0
    "f2b731b8e5cbb29f8634e4530898f774ad8f490bf71f4a4cb5020a5f351eb43e",  # 0.6.0
}
ENV_EXAMPLE_SHA256 = {"1c580116f63d3ff6898d98fb18780996864450b619bb04254384a5046e1cdd09"}
CODE_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # nothing that looks like something else: the code may be typed by hand
NODES_SECONDS, SOURCE_SECONDS = 25, 60  # how long a source of checks may keep the person waiting
WAIT_FOR_START = 300  # seconds before asking whether to wait on
MAX_NAME = 40
MAX_HOSTNAME = 20  # a longer name of the machine is not worth reading in every message
# What hosters call their machines: vps.example.net, vm123456, 203-0-113-10, vps-1a2b3c4d, ubuntu-2gb-fsn1-1, srv12
TECHNICAL_NAME = re.compile(
    r"\.|\d{4}|\d+-\d+-\d+|(?<![a-z\d])(?=[a-z\d]{6})[a-z\d]*\d[a-z]+\d|^(ubuntu|debian|linux|localhost|vultr|template)(?![a-z])"
    r"|^(vm|vps|vds|kvm|srv|server|host|node|cloud|ip)[-_]?\d*$", re.IGNORECASE,
)
BLOCKED = {Status.BLOCKED_RU, Status.SPLIT_RU}

ENV_TEXT = """\
# Секреты rureach. Никому не показывайте этот файл: с токеном можно писать от имени бота.
# Токен бота от @BotFather и чат, в который приходят сообщения.
TELEGRAM_BOT_TOKEN={token}
TELEGRAM_CHAT_ID={chat}

# Необязательно: токен Globalping (https://dash.globalping.io/tokens), с ним проверок в час вдвое больше.
GLOBALPING_TOKEN=

# Необязательно: адрес проверки на healthchecks.io или похожем сайте. Он сообщит, если остановится сам rureach.
HEARTBEAT_URL=
"""
CONFIG_TEXT = """\
# Настройки rureach. Их записал мастер установки, но файл можно править и руками.
# После правки перезапустите службу: systemctl restart rureach
# Все остальные настройки с пояснениями: {example}

# История проверок.
database: {database}

# За какими серверами следить. Добавить: rureach add IP, убрать: rureach remove ИМЯ
servers:
{servers}
"""


class Stop(Exception):
    """The command ends here: the text is for the person, the code for the shell."""

    def __init__(self, text: str, code: int = 2):
        super().__init__(text)
        self.code = code


@dataclass
class NewServer:
    name: str
    ip: str
    ports: list[int]


@dataclass
class Settings:
    """What /etc/rureach holds now."""

    config_text: str | None
    token: str | None
    chat: str | None
    globalping_token: str | None
    config: Config | None = field(default=None)  # None: there is nothing but the example yet

    @property
    def has_bot(self) -> bool:
        return bool(self.token and self.chat)


# ---------------------------------------------------------------- texts and files
def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def env_values(text: str) -> dict[str, str]:
    from dotenv import dotenv_values

    return {k: v for k, v in dotenv_values(stream=io.StringIO(text)).items() if v}


def set_env(text: str, values: dict[str, str]) -> str:
    """Change these variables in the text of .env and nothing else; a missing one is added at the end."""
    for key, value in values.items():
        line = re.compile(rf"^([ \t]*(?:export[ \t]+)?){key}[ \t]*=[^\r\n]*", re.M)
        text, n = line.subn(lambda m, k=key, v=value: f"{m.group(1)}{k}={v}", text)
        if not n:
            text += ("" if not text or text.endswith("\n") else "\n") + f"{key}={value}\n"
    return text


def make_env(old: str, token: str, chat: str) -> str:
    if not old.strip() or sha256(old) in ENV_EXAMPLE_SHA256:
        return ENV_TEXT.format(token=token, chat=chat)
    return set_env(old, {"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": chat})


def make_config(servers: list[NewServer], example: str) -> str:
    lines = [line for s in servers for line in configedit.server_lines(s.name, s.ip, s.ports)]
    return CONFIG_TEXT.format(example=example, database=DATABASE, servers="\n".join(lines))


def server_name(text: str, taken: list[str]) -> str:
    """Any text as a name config.py accepts, not used yet: "мой сервер.1" -> "мой-сервер-1"."""
    name = "".join("-" if c.isspace() or c in FORBIDDEN_NAME_CHARS or c in "\"'\\/" else c for c in clean(text))
    name = re.sub(r"-{2,}", "-", name).strip("-")[:MAX_NAME].rstrip("-") or "server"
    base, n = name, 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    return name


def machine_name(hostname: str) -> str:
    """The name of the machine if a person gave it, "" if it looks like the hoster did."""
    return "" if len(hostname) > MAX_HOSTNAME or TECHNICAL_NAME.search(hostname) else hostname


def read_config(path: Path, text: str) -> Config:
    """The settings a person may have written by hand. Stop with the reason if they do not load."""
    try:
        return parse_config(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        why = "файл не читается" + (f", посмотрите строку {mark.line + 1}" if mark else "")
    except (ConfigError, ValueError, KeyError, TypeError, AttributeError) as e:
        why = str(e)
    raise Stop(f"В настройках {path} ошибка: {why}\nФайл не тронут. Исправьте его и запустите команду ещё раз.")


def read_text(host: Host, path: Path) -> str | None:
    try:
        return host.read(path)
    except UnicodeDecodeError:
        raise Stop(f"Файл {path} записан не в UTF-8, прочитать его не получилось.\nФайл не тронут. Пересохраните его в UTF-8.") from None


# ---------------------------------------------------------------- the check from Russia
async def check_from_russia(
    targets: list[tuple[str, int]], globalping_token: str | None, done: Callable[[str, int, Status], None]
) -> dict[tuple[str, int], Status]:
    """The verdict of a quick check for every target; done() is called in the order of the targets.

    A source that hangs is not asked again: the person waits for it once, and the other one answers alone.
    """
    from .cli import make_sources, quick_config
    from .monitor import Monitor

    cfg = quick_config(use_globalping=True)
    cfg.globalping.token = globalping_token
    store = Store(":memory:")
    ch, gp, budget = make_sources(cfg, store)
    mon = Monitor(cfg, store, StdoutNotifier(), ch, gp, budget)
    assert gp is not None
    limit = asyncio.Semaphore(cfg.checkhost.max_concurrent)
    hung: set[str] = set()

    async def ask(source, ip: str, port: int, **kw) -> SourceResult:
        if source.name not in hung:
            try:
                async with asyncio.timeout(SOURCE_SECONDS):
                    return await source.check(ip, port, **kw)
            except TimeoutError:
                hung.add(source.name)
        return SourceResult.unavailable(source.name, ip, port, "нет ответа")

    async def one(ip: str, port: int) -> Status:
        async with limit:
            first, second = await asyncio.gather(ask(ch, ip, port), ask(gp, ip, port, priority="manual"))
            return combine([mon.classify_ch(first), mon.classify_gp(second)]).status

    out: dict[tuple[str, int], Status] = {}
    try:
        try:
            async with asyncio.timeout(NODES_SECONDS):
                await mon.refresh_nodes()
        except TimeoutError:
            hung.add(ch.name)
        tasks = [asyncio.create_task(one(*t)) for t in targets]
        try:
            for target, task in zip(targets, tasks, strict=True):
                out[target] = await task
                done(*target, out[target])
        finally:
            for task in tasks:
                task.cancel()
    finally:
        await ch.aclose()
        await gp.aclose()
        store.close()
    return out


def over_free_limit(servers: int, globalping_token: str | None) -> bool:
    """Do the planned hourly checks of this many servers need more than their share of the anonymous limit?"""
    if globalping_token:
        return False
    cfg = Config(servers=[]).globalping
    store = Store(":memory:")
    share = Budget(store, cfg.effective_budget(), cfg.budget_shares).cap("baseline")
    store.close()
    return servers * cfg.tests_per_check * 60 / cfg.baseline_interval_minutes > share


# ---------------------------------------------------------------- the dialog
class Wizard:
    """The parts that talk to the network are attributes: tests put their own."""

    def __init__(self, host: Host, dialog: Dialog):
        self.host = host
        self.d = dialog
        self.api = BotApi
        self.check = check_from_russia
        self.clock = time.monotonic
        self.own_ip: str | None = None  # the address of this machine as the person gave it (NAT)

    # ---------------- what is there already
    def load(self) -> Settings:
        config_text = read_text(self.host, self.host.paths.config)
        env = env_values(read_text(self.host, self.host.paths.env) or "")
        s = Settings(config_text, env.get("TELEGRAM_BOT_TOKEN"), env.get("TELEGRAM_CHAT_ID"), env.get("GLOBALPING_TOKEN"))
        if config_text is None or not config_text.strip() or sha256(config_text) in EXAMPLE_SHA256:
            return s
        s.config = read_config(self.host.paths.config, config_text)
        return s

    def need_servers(self, settings: Settings) -> None:
        """An empty list in a file written by hand: there is no line to put a server next to."""
        if settings.config and not settings.config.servers:
            block = "\n".join(["servers:", *configedit.server_lines("my-server", "203.0.113.10", [443])])
            raise Stop(
                f"В настройках {self.host.paths.config} нет ни одного сервера, следить не за чем.\n"
                f"Файл не тронут. Впишите туда первый сервер по этому образцу:\n\n{block}\n\nи запустите команду ещё раз."
            )

    # ---------------- step 1
    def ask_bot(self) -> tuple[str, str]:
        """(token, bot name)"""
        prompt, kept = "Вставьте токен, который прислал @BotFather, и нажмите Enter:", None
        while True:
            answer = self.d.ask(prompt, whole_paste=True)
            token = find_token(answer) or (kept if not answer else None)
            if token is None:
                self.d.say(
                    "Это не похоже на токен. Он выглядит так: цифры, двоеточие и длинная строка латинских букв и цифр, без пробелов."
                    if answer else "Нужен токен: без него rureach не сможет вам написать."
                )
                continue
            try:
                name = self.bot_name(token)
            except NoConnection:
                kept = token
                self.d.say("Нет связи с Telegram, токен проверить не удалось. Дело не в токене, а в сети этого сервера.")
            except TelegramDown as e:
                kept = token
                self.d.say(f"Telegram ответил ошибкой {e.code}. Это сбой на их стороне, токен ни при чём.")
            except BotBusy:
                kept = None
                self.d.say(BUSY)
            except BadToken:
                kept = None
                self.d.say("Telegram не знает такого токена. Проверьте, что он скопирован целиком.")
            else:
                self.d.say(f"Бот найден: @{name}")
                return token, name
            prompt = (
                "Нажмите Enter, чтобы попробовать ещё раз, или вставьте другой токен:" if kept
                else "Вставьте токен и нажмите Enter:"
            )

    def bot_name(self, token: str) -> str:
        api = self.api(token)
        try:
            name = clean(api.username())
            api.check_free()
            return name
        finally:
            api.close()

    # ---------------- step 2
    def ask_chat(self, token: str, bot: str) -> str:
        """The chat to write to. BotBusy if another program turns out to read this bot."""
        code = "".join(secrets.choice(CODE_LETTERS) for _ in range(4))
        self.d.say(f"Откройте https://t.me/{bot}?start={code} и нажмите «Старт». Жду...")
        self.d.say(f"Ссылку можно открыть и с телефона. Или найдите в Telegram @{bot} и отправьте ему: /start {code}")
        api = self.api(token)
        refused: set[int] = set()
        until, busy, silent, told_wrong = self.clock() + WAIT_FOR_START, 0, False, False
        try:
            while True:
                if self.clock() >= until:
                    if not self.d.yes("Пока никто не написал. Подождать ещё?"):
                        raise Stop("Остановились на шаге 2, служба не запущена. Чтобы продолжить, запустите ту же команду ещё раз.", 1)
                    self.d.say("Жду...")
                    until = self.clock() + WAIT_FOR_START
                try:
                    messages = api.messages()
                    busy, silent = 0, False
                except BotBusy:
                    busy += 1
                    if busy >= 2:  # one answer like this may be left from our own previous request
                        raise
                    time.sleep(2)
                    continue
                except BadToken:
                    raise Stop("Токен перестал работать: его отозвали в @BotFather. Запустите команду ещё раз.", 1) from None
                except (NoConnection, TelegramDown):
                    if not silent:
                        self.d.say("Telegram временно не отвечает, пробую дальше...")
                    silent = True
                    time.sleep(3)
                    continue
                chosen = next((m for m in messages if m.code and m.code.upper() == code), None)
                if chosen:  # first of all: whoever has the code has seen this screen
                    self.d.say(f"Есть сообщение от «{clean(chosen.name, 60)}». Буду писать сюда.")
                    return str(chosen.chat_id)
                if not told_wrong and any(m.code for m in messages):
                    told_wrong = True
                    self.d.say("Пришёл «Старт» с другим кодом, он не подходит. Нужна ссылка, которая показана выше.")
                for m in {m.chat_id: m for m in messages if not m.code}.values():
                    if m.chat_id in refused or not (m.is_start or m.chat_type == "private"):
                        continue
                    if self.ask_if_you(m):
                        self.d.say("Хорошо. Буду писать сюда.")
                        return str(m.chat_id)
                    refused.add(m.chat_id)
                    self.d.say("Хорошо, пропускаю. Жду «Старт» по ссылке...")
                    until = max(until, self.clock() + 60)
        except KeyboardInterrupt:
            raise Interrupted from None
        finally:
            api.close()

    def ask_if_you(self, m: Message) -> bool:
        """Anyone can write to a bot, so without the code the default answer is no."""
        name = clean(m.name, 60)
        if m.chat_type != "private":
            return self.d.yes(f"Боту написали в группе «{name}». Присылать сообщения туда?", default=False)
        who = f"«{name}»" + (f" (@{clean(m.username, 40)})" if m.username else "")
        return self.d.yes(f"Боту написал {who}, но без кода из ссылки. Это вы?", default=False)

    def connect_bot(self) -> tuple[str, str]:
        """Steps 1 and 2: (token, chat)."""
        self.d.say("\nШаг 1 из 3. Бот")
        self.d.say("Сообщения будет присылать ваш собственный бот. Откройте в Telegram @BotFather, отправьте ему /newbot")
        self.d.say("и ответьте на два вопроса. Первый: имя бота, подойдёт любое. Второй: его адрес, он пишется латиницей")
        self.d.say("и должен заканчиваться на bot. В ответ придёт токен.")
        while True:
            token, bot = self.ask_bot()
            self.d.say("\nШаг 2 из 3. Куда писать")
            try:
                return token, self.ask_chat(token, bot)
            except BotBusy:
                self.d.say(BUSY)
                self.d.say("\nШаг 1 из 3. Бот")

    # ---------------- step 3
    def ask_servers(self, first: bool, globalping_token: str | None) -> list[NewServer]:
        servers: list[NewServer] = []
        if first:
            own = self.ask_own_server()
            if own:
                servers.append(own)
        checked = 0
        while True:
            while True:
                answer = self.d.ask("Есть ещё серверы? Впишите IP-адрес или нажмите Enter, чтобы закончить:")
                if answer:
                    new = self.ask_server(answer, [s.ip for s in servers], [s.name for s in servers])
                    if new:
                        servers.append(new)
                elif servers:
                    break
                else:
                    self.d.say("Нужен хотя бы один сервер, иначе следить не за чем.")
            servers[checked:] = self.check_servers(servers[checked:], globalping_token)
            checked = len(servers)
            if servers:
                return servers
            self.d.say("В списке не осталось ни одного сервера, а нужен хотя бы один.")

    def ask_own_server(self) -> NewServer | None:
        ip = self.host.own_address()
        if ip is None or not is_public(ip):
            self.d.say("Внешнего адреса этого сервера не видно" + (f": в его настройках только внутренний, {ip}." if ip else "."))
            while True:
                answer = self.d.ask("Впишите внешний IP-адрес из панели хостера или нажмите Enter, если за этим сервером следить не нужно:")
                if not answer:
                    return None
                parsed = self.parse_address(answer, [])
                if parsed:
                    outside, port = parsed
                    break
            ports = [port] if port else self.host.listening_ports(ip)[:3]
            if ports:
                self.d.say(f"Здесь {opened(ports)}.")
                self.say_udp(ports)
        else:
            outside, ports = ip, self.host.listening_ports(ip)[:3]
            if not ports:
                self.d.say(f"Этот сервер: {ip}. Открытых портов на нём нет, проверять нечего.")
                return None
            self.say_udp(ports)
            if not self.d.yes(f"Этот сервер: {ip}, {opened(ports)}. Следить за ним?"):
                return None
        if not ports:
            ports = self.ask_ports(outside)
            if not ports:
                return None
        self.own_ip = outside
        return NewServer(self.ask_name(machine_name(self.host.hostname()), []), outside, ports)

    def say_udp(self, ports: list[int]) -> None:
        if ports == [22]:
            self.d.say("Открыт только порт 22. UDP rureach не проверяет, но порт 22 покажет, открывается ли из России сам сервер.")

    def ask_server(self, answer: str, ips: list[str], names: list[str]) -> NewServer | None:
        """One more server from an address the person typed. None: the answer did not work out, ask again."""
        parsed = self.parse_address(answer, ips)
        if parsed is None:
            return None
        ip, port = parsed
        if port:
            ports = [port]
        else:
            self.d.say(f"Смотрю, какие порты открыты на {ip}...")
            ports = self.host.open_ports(ip)
            if ports:
                self.say_udp(ports)
                if not self.d.yes(f"На {ip} {opened(ports)}. Следить за {'ним' if len(ports) == 1 else 'ними'}?"):
                    ports = self.ask_ports(ip)
            else:
                self.d.say(f"Отсюда на {ip} не открылись порты {', '.join(map(str, FIRST_PORTS[:-1]))} и {FIRST_PORTS[-1]}.")
                ports = self.ask_ports(ip)
            if not ports:
                self.d.say(f"Без порта проверять нечего, {ip} пропускаю.")
                return None
        domain = self.domain_of(answer)
        return NewServer(self.ask_name(domain or f"server-{len(names) + 1}", names), ip, ports)

    @staticmethod
    def split_address(answer: str) -> tuple[str, str]:
        """(host, port) from what people paste: IP, IP:port, a domain, a link."""
        text = re.sub(r"^[a-z][a-z0-9+.-]*://", "", answer.strip(), flags=re.IGNORECASE)
        text = re.split(r"[/?#]", text, maxsplit=1)[0].rpartition("@")[2]
        host, sep, port = text.rpartition(":")
        if host.startswith("[") and host.endswith("]"):
            return host, port
        return (host, port) if sep and ":" not in host else (text, "")

    def domain_of(self, answer: str) -> str | None:
        host, _ = self.split_address(answer)
        return host if re.search(r"[^\W\d]", host) else None

    def parse_address(self, answer: str, ips: list[str]) -> tuple[str, int | None] | None:
        host, port_text = self.split_address(answer)
        port = None
        if port_text:
            if not (port_text.isascii() and port_text.isdigit()) or not 1 <= int(port_text) <= 65535:
                self.d.say("После двоеточия нужен порт, число от 1 до 65535.")
                return None
            port = int(port_text)
        try:
            address = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            ip = self.from_domain(host)
            if ip is None:
                return None
        else:
            if address.version == 6:
                self.d.say("Это IPv6-адрес. Из России такие адреса проверить почти нечем, впишите IPv4: четыре числа через точку.")
                return None
            ip = str(address)
        if not is_public(ip):
            self.d.say(f"{ip} это внутренний адрес, из интернета он не виден. Нужен внешний адрес сервера.")
            return None
        if ip in ips:
            self.d.say(f"{ip} уже есть в списке.")
            return None
        return ip, port

    def from_domain(self, host: str) -> str | None:
        """Monitoring is by address, so a domain is turned into one here, in front of the person."""
        label = r"[^\W_](?:[\w-]{0,61}[^\W_])?"
        if not re.fullmatch(rf"(?:{label}\.)+{label}\.?", host) or not re.search(r"[^\W\d]", host.rstrip(".").rpartition(".")[2]):
            self.d.say(f"Не понимаю «{host}». Впишите IP-адрес, например 203.0.113.10, или IP и порт: 203.0.113.10:443")
            return None
        found = [ip for ip in self.host.resolve(host.rstrip(".")) if is_public(ip)]
        if not found:
            self.d.say(f"У домена {host} не нашлось внешнего IPv4-адреса. Проверьте, нет ли опечатки, или впишите IP-адрес.")
            return None
        more = f" (всего адресов {len(found)}, беру первый)" if len(found) > 1 else ""
        self.d.say(f"{host} сейчас ведёт на {found[0]}{more}.")
        self.d.say("Следить буду за адресом, а не за именем: если адрес сменится, добавьте новый.")
        return found[0] if self.d.yes(f"Взять {found[0]}?") else None

    def ask_ports(self, ip: str) -> list[int]:
        while True:
            answer = self.d.ask(f"Какой порт проверять на {ip}? Впишите номер или нажмите Enter, чтобы пропустить этот сервер:")
            if not answer:
                return []
            parts = [p for p in re.split(r"[\s,;]+|\bи\b", answer) if p]
            if parts and all(p.isascii() and p.isdigit() and 1 <= int(p) <= 65535 for p in parts):
                return list(dict.fromkeys(int(p) for p in parts))
            self.d.say("Порт это число от 1 до 65535, например 443. Несколько портов пишите через запятую.")

    def ask_name(self, suggestion: str, taken: list[str]) -> str:
        ready = server_name(suggestion or "server-1", taken)
        answer = self.d.ask(f"Как называть его в сообщениях? Enter, если подходит «{ready}»:")
        if not answer:
            return ready
        name = server_name(answer, taken)
        if name != answer:
            self.d.say(f"Записал как «{name}».")
        return name

    # ---------------- the check right after the questions
    def check_servers(self, servers: list[NewServer], globalping_token: str | None) -> list[NewServer]:
        """Shows how each port opens from Russia; what is closed everywhere is offered for removal."""
        targets = [(s.ip, p) for s in servers for p in s.ports]
        if not targets:
            return servers
        names = {s.ip: s.name for s in servers}
        minutes = max(1, math.ceil(len(targets) * 10 / 60))
        self.d.say(f"\nПроверяю из России, это займёт около {'минуты' if minutes == 1 else f'{minutes} минут'}...")

        def show(ip: str, port: int, status: Status) -> None:
            self.d.say(f"  {names[ip]}, порт {port}: {VERDICTS[status]}")

        try:
            result = asyncio.run(self.check(targets, globalping_token, show))
        except KeyboardInterrupt:
            raise Interrupted from None
        if any(s in BLOCKED for s in result.values()):
            self.d.say("Похоже, из России сервер уже заблокирован. Первая тревога придёт примерно через полчаса.")
        kept = []
        for s in servers:
            closed = [p for p in s.ports if result.get((s.ip, p)) is Status.DOWN]
            if closed and not self.d.yes(
                f"У «{s.name}» {closed_text(closed)}: из других стран тоже не открывается. Если оставить, придёт тревога. Оставить?",
                default=False,
            ):
                s.ports = [p for p in s.ports if p not in closed]
            if s.ports:
                kept.append(s)
            else:
                self.d.say(f"«{s.name}» убираю из списка: портов для проверки не осталось.")
        return kept

    # ---------------- the end of it
    def launch(self, settings: Settings, intro: str) -> int:
        """Start the service, send the first message, say what to do next."""
        self.d.say("\nВключаю слежение...")
        if not self.host.start_service():
            self.d.say("Служба не запустилась. Последнее, что она написала:")
            self.d.say(redact(self.host.last_log()) or "(ничего)")
            raise Stop("Настройки сохранены. Подробности покажет команда: journalctl -u rureach -n 50", 1)
        assert settings.token and settings.chat and settings.config
        servers = settings.config.servers
        own = next((s.name for s in servers if s.ip in (self.own_ip, self.host.own_address())), None)
        trouble = self.first_message(settings.token, settings.chat, first_text(intro, settings.config, own))
        self.d.say(f"Служба работает, но проверочное сообщение не ушло: {trouble}" if trouble
                   else "Готово. Проверочное сообщение отправлено, посмотрите в Telegram.")
        if over_free_limit(len(servers), settings.globalping_token):
            self.d.say("Серверов много: бесплатных проверок Globalping на все не хватит, часть плановых будет пропущена. "
                       f"Лимит вдвое выше с бесплатным токеном, строка GLOBALPING_TOKEN в файле {self.host.paths.env}.")
        self.d.say("\nДальше пригодятся три команды:")
        for args, what in ((("status",), "как дела у серверов"), (("add", "IP"), "добавить сервер"), (("uninstall",), "удалить rureach")):
            self.d.say(f"  {self.host.command('rureach', *args):<24} {what}")
        return 1 if trouble else 0

    def first_message(self, token: str, chat: str, html: str) -> str | None:
        """Sends it; the reason, with what to do, if it did not go."""
        again = f"Подключите бота заново: {self.host.command('rureach', 'setup')}"
        for attempt in range(3):
            if attempt:
                time.sleep(3)
            try:
                api = self.api(token)
                try:
                    api.send(chat, html)
                finally:
                    api.close()
                return None
            except BadToken:
                return f"Telegram не знает такого токена. {again}"
            except NoAccess:
                return f"боту нельзя писать в этот чат. Нажмите у бота «Старт», если вы его остановили, или {again.lower()}"
            except BotError:
                pass
        return f"Telegram не ответил. Попробуйте позже: {self.host.command('rureach', 'test-alert')}"

    def save_bot(self, settings: Settings, token: str, chat: str) -> None:
        path = self.host.paths.env
        now = read_text(self.host, path) or ""  # again: the dialog took a while, and somebody may have edited the file
        if now.strip() and sha256(now) not in ENV_EXAMPLE_SHA256:
            self.host.backup(path)
        self.host.write(path, make_env(now, token, chat))
        settings.token, settings.chat = token, chat

    def setup(self, if_needed: bool = False) -> int:
        settings = self.load()
        if settings.config and settings.has_bot:
            return self.already_set_up(settings, if_needed)
        self.need_servers(settings)
        self.d.say("rureach следит, открываются ли ваши серверы из России, и пишет вам в Telegram, если перестали.")
        self.d.say("Сейчас будет три шага, это несколько минут. Прервать можно в любой момент: Ctrl+C.")
        if not (settings.has_bot and self.keep_bot(settings)):
            self.save_bot(settings, *self.connect_bot())
        if settings.config is None:
            self.d.say("\nШаг 3 из 3. За какими серверами следить")
            self.d.say("rureach нужен только на этом сервере, для остальных достаточно IP-адреса.")
            servers = self.ask_servers(True, settings.globalping_token)
            text = make_config(servers, str(self.host.paths.example_config))
            config = parse_config(text)
            path = self.host.paths.config
            if read_text(self.host, path) != settings.config_text:
                raise Stop(f"Пока вы отвечали, файл {path} кто-то изменил. Он не тронут, ваши ответы не записаны.\n"
                           "Запустите команду ещё раз.", 1)
            self.host.write(path, text)
            settings.config = config
        # otherwise servers were put into the file by hand, only the bot was missing
        return self.launch(settings, "rureach установлен")

    def keep_bot(self, settings: Settings) -> bool:
        """The bot was connected by a run that did not get to the end."""
        assert settings.token
        try:
            name = f"@{self.bot_name(settings.token)}"
        except (BadToken, BotBusy):
            self.d.say("\nБот, подключённый в прошлый раз, больше не подходит. Подключим другого.")
            return False
        except BotError:
            name = "подключённый в прошлый раз"
        self.d.say("")
        return self.d.yes(f"Шаги 1 и 2 уже пройдены, бот {name}. Оставить его?")

    def already_set_up(self, settings: Settings, if_needed: bool) -> int:
        assert settings.config
        count = len(settings.config.servers)
        if not (if_needed and self.host.service_enabled()):
            self.need_servers(settings)
        if not self.host.service_enabled():
            self.d.say(f"Настройки уже есть, серверов: {count}. Но служба не запущена.")
            if self.d.yes("Запустить?"):
                return self.launch(settings, "rureach запущен")
            return 0
        if if_needed:
            self.d.say(f"Настройки прежние, серверов: {count}.")
            if not self.host.service_active():
                self.d.say("Служба остановлена. Запустить её: " + self.host.command("systemctl", "start", "rureach"))
            return 0
        self.d.say(f"rureach уже настроен, серверов: {count}. Что сделать?")
        self.d.say("  1 - добавить сервер\n  2 - сменить бота\n  3 - ничего, выйти")
        while True:
            answer = self.d.ask("Впишите цифру, Enter - выйти:")
            if answer in ("", "3"):
                return 0
            if answer == "1":
                return self.add(None)
            if answer == "2":
                token, chat = self.connect_bot()
                self.save_bot(settings, token, chat)
                return self.launch(settings, "rureach теперь пишет сюда")
            self.d.say("Нужна цифра 1, 2 или 3.")

    def already_works(self) -> bool:
        """For an update without a terminal: is there nothing to ask?"""
        s = self.load()
        if not (s.config and s.has_bot and self.host.service_enabled()):
            return False
        self.d.say(f"Настройки прежние, серверов: {len(s.config.servers)}.")
        return True

    # ---------------- rureach add
    def add(self, target: str | None) -> int:
        settings = self.load()
        if settings.config is None:
            raise Stop("rureach ещё не настроен. Сначала: " + self.host.command("rureach", "setup"))
        self.need_servers(settings)
        old = settings.config.servers
        new, answer = None, target or ""
        while new is None:
            if not answer:
                answer = self.d.ask("Впишите IP-адрес сервера или нажмите Enter, чтобы выйти:")
                if not answer:
                    return 0
            new = self.ask_server(answer, [s.ip for s in old], [s.name for s in old])
            answer = ""
        kept = self.check_servers([new], settings.globalping_token)
        if not kept:
            raise Stop("Сервер не добавлен, настройки прежние.", 1)
        path = self.host.paths.config
        try:
            text = configedit.add_server(self.host.read(path) or "", new.name, new.ip, new.ports)
        except configedit.CannotEdit as e:
            block = "\n".join(configedit.server_lines(new.name, new.ip, new.ports))
            raise Stop(
                f"Сам добавить не могу, чтобы не испортить {path}: {e}.\nФайл не изменён. Добавьте в список servers этот кусок:\n\n"
                f"{block}\n\nи перезапустите службу: {self.host.command('systemctl', 'restart', 'rureach')}"
            ) from None
        self.host.backup(path)
        self.host.write(path, text)
        self.d.say(f"Сервер «{new.name}» добавлен, {ports_text(new.ports)}.")
        apply_change(self.host, self.d)
        if over_free_limit(len(old) + 1, settings.globalping_token) and not over_free_limit(len(old), settings.globalping_token):
            self.d.say("Теперь бесплатных проверок Globalping на все серверы не хватит, часть плановых будет пропущена. "
                       f"Лимит вдвое выше с бесплатным токеном, строка GLOBALPING_TOKEN в файле {self.host.paths.env}.")
        return 0


BUSY = (
    "Этот бот занят: его сообщения уже читает другая программа. Один бот на двоих не работает.\n"
    "Создайте для rureach нового: в @BotFather отправьте /newbot."
)
VERDICTS = {
    Status.OK: "открывается",
    Status.BLOCKED_RU: "НЕ открывается, хотя из других стран открывается",
    Status.SPLIT_RU: "НЕ открывается из части российских сетей",
    Status.PARTIAL_RU: "открывается, но не отовсюду",
    Status.DOWN: "закрыт, не открывается ниоткуда",
    Status.UNKNOWN: "данных пока нет, rureach проверит сам позже",
}


def opened(ports: list[int]) -> str:
    return ("открыт " if len(ports) == 1 else "открыты ") + ports_text(ports)


def closed_text(ports: list[int]) -> str:
    return ("закрыт " if len(ports) == 1 else "закрыты ") + ports_text(ports)


def first_text(intro: str, cfg: Config, own: str | None) -> str:
    """The message that ends the setup. own: the server rureach itself runs on, if it is in the list."""
    names = [s.name for s in cfg.servers]
    listed = ", ".join(names[:10]) + (f" и ещё {len(names) - 10}" if len(names) > 10 else "")
    zone = "по Москве" if cfg.timezone == "Europe/Moscow" else f"по часовому поясу {cfg.timezone}"
    lines = [
        f"✅ <b>{intro}</b>",
        f"Слежу за {'сервером' if len(names) == 1 else 'серверами'}: {escape(listed)}.",
        "",
        ("Напишу сюда, если он перестанет" if len(names) == 1 else "Напишу сюда, если какой-то из них перестанет")
        + " открываться из России. Когда всё хорошо, я молчу, и это нормально.",
        f"Раз в день, в {cfg.daily_summary_time:%H:%M} {zone}, приходит сводка: по ней видно, что rureach жив.",
    ]
    if own:
        lines += ["", f"Сам rureach стоит на сервере {escape(own)}. Если этот сервер выключится целиком, написать будет некому."]
    return "\n".join(lines)


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def apply_change(host: Host, dialog: Dialog) -> None:
    """The service reads its settings at start."""
    if not host.service_active():
        dialog.say("Служба сейчас остановлена. Запустить её: " + host.command("systemctl", "start", "rureach"))
    elif host.restart_service():
        dialog.say("Служба перезапущена, изменение уже действует.")
    else:
        raise Stop("Служба не запустилась после изменения. Прежний файл лежит рядом, его имя кончается на .bak. "
                   "Подробности: journalctl -u rureach -n 50", 1)


# ---------------------------------------------------------------- rureach remove
def remove(host: Host, d: Dialog, name: str) -> int:
    path = host.paths.config
    text = read_text(host, path)
    if text is None:
        raise Stop(f"Нет файла настроек {path}. Сначала: {host.command('rureach', 'setup')}")
    servers = read_config(path, text).servers
    server = next((s for s in servers if s.name == name), None)
    if server is None:
        raise Stop(f"Сервера «{clean(name)}» в настройках нет. Есть: {', '.join(s.name for s in servers) or 'ни одного'}")
    if len(servers) == 1:
        raise Stop(f"«{name}» последний в списке, без него следить не за чем. Удалить сам rureach: "
                   + host.command("rureach", "uninstall"))
    try:
        new = configedit.remove_server(text, server)
    except configedit.CannotEdit as e:
        raise Stop(
            f"Сам убрать не могу, чтобы не испортить {path}: {e}.\nФайл не изменён. Уберите из списка servers сервер "
            f"{name} ({server.ip}) и перезапустите службу: {host.command('systemctl', 'restart', 'rureach')}"
        ) from None
    host.backup(path)
    host.write(path, new)
    d.say(f"Сервер «{name}» убран. История его проверок остаётся.")
    apply_change(host, d)
    return 0
