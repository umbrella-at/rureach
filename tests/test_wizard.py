"""rureach setup and add: the questions, what is written to disk, and what a person sees when something is wrong."""
import re
from pathlib import Path

import httpx
import pytest
import respx
import yaml
from conftest import CH, GP, mock_apis

import rureach.cli as cli
from rureach import wizard as w
from rureach.botapi import BadToken, BotApi, BotBusy, Message, NoAccess, NoConnection, TelegramDown
from rureach.config import parse_config
from rureach.dialog import Interrupted, clean
from rureach.host import Host, Paths
from rureach.models import Status

TOKEN = "1234567890:" + "Ab3" * 11 + "xy"
OTHER = "9876543210:" + "Zz9" * 11 + "qw"
CHAT = "1001"
OWN = "203.0.113.10"
REPO = Path(__file__).parent.parent


class FakeHost(Host):
    """Real files in a temporary folder, everything else by the script of the test."""

    def __init__(self, tmp_path):
        etc = tmp_path / "etc"
        etc.mkdir()
        super().__init__(Paths(
            config=etc / "config.yaml", env=etc / ".env", unit=tmp_path / "rureach.service", wrapper=tmp_path / "wrapper",
            state=tmp_path / "state", lock=tmp_path / "lock", app=REPO,
        ))
        self.address, self.listening, self.enabled, self.starts, self.up = OWN, [443, 22], False, 0, True
        self.open = {"203.0.113.50": [443], "203.0.113.51": [443, 80, 22], "203.0.113.52": [22]}
        self.names = {"site.example.com": ["203.0.113.50"], "two.example.com": ["10.0.0.1", "203.0.113.51", "203.0.113.50"]}

    def _give_to_service(self, fd):
        pass

    def command(self, *args):
        return " ".join(args)

    def own_address(self):
        return self.address

    def hostname(self):
        return "my-vps"

    def listening_ports(self, address):
        return self.listening

    def open_ports(self, ip, ports=(443, 80, 22), timeout=0):
        return self.open.get(ip, [])

    def resolve(self, name):
        return self.names.get(name, [])

    def service_enabled(self):
        return self.enabled

    def service_active(self):
        return self.enabled and self.up

    def start_service(self):
        self.starts += 1
        self.enabled = True
        return self.up

    def restart_service(self):
        self.starts += 1
        return self.up

    def last_log(self, lines=5):
        return f"POST https://api.telegram.org/bot{TOKEN}/sendMessage failed"


class Script:
    """The person: (what the question must contain, the answer). An answer that is an exception is raised."""

    def __init__(self, *steps):
        self.steps, self.out = list(steps), []

    def say(self, text=""):
        self.out.append(text)

    def ask(self, question, whole_paste=False):
        self.out.append(question)
        assert self.steps, f"nothing left to answer: {question}\n{self.text}"
        part, answer = self.steps.pop(0)
        assert part in question, f"expected {part!r}, asked {question!r}\n{self.text}"
        if isinstance(answer, type):
            raise answer
        if isinstance(answer, EditFirst):
            answer.edit()
        return answer

    from rureach.dialog import Dialog
    yes = Dialog.yes

    @property
    def text(self):
        return "\n".join(self.out)


class Bot:
    """One bot for every BotApi object of a test. errors: getMe, one per call; busy and refusals: the same for the
    look whether the bot is free and for sending."""

    def __init__(self, errors=(), updates=(), busy=(), refusals=()):
        self.errors, self.updates, self.busy, self.refusals = list(errors), list(updates), list(busy), list(refusals)
        self.tokens, self.sent = [], []

    def __call__(self, token):
        self.tokens.append(token)
        return self

    def username(self):
        if self.errors:
            raise self.errors.pop(0)
        return "example_bot"

    def check_free(self):
        if self.busy:
            raise self.busy.pop(0)

    def send(self, chat, html):
        if self.refusals:
            raise self.refusals.pop(0)
        self.sent.append((self.tokens[-1], chat, html))

    def messages(self, wait=25):
        assert self.updates, "waited for a message that never came"
        batch = self.updates.pop(0)
        if isinstance(batch, BaseException):
            raise batch
        return batch

    def close(self):
        pass


def msg(text="/start", chat=1001, name="Иван", kind="private", username="ivan"):
    start = text.startswith("/start")
    return Message(chat, kind, name, username, start, text[7:] or None if start else None)


@pytest.fixture
def host(tmp_path):
    return FakeHost(tmp_path)


@pytest.fixture
def run(host, monkeypatch):
    """run(*steps, bot=..., verdicts=...) -> (exit code or Stop, script). The code of the link is always K7F2."""
    letters = []
    monkeypatch.setattr(w.secrets, "choice", lambda _: (letters or letters.extend("K7F2") or letters).pop(0))
    monkeypatch.setattr(w.time, "sleep", lambda _: None)

    def go(*steps, bot=None, verdicts=None, call=lambda x: x.setup()):
        script = Script(*steps)
        wizard = w.Wizard(host, script)
        wizard.api = bot or Bot(updates=[[msg("/start K7F2")]])
        go.checked = []

        async def check(targets, token, done):
            go.checked.append((targets, token))
            out = {t: (verdicts or {}).get(t, Status.OK) for t in targets}
            for t, status in out.items():
                done(*t, status)
            return out

        wizard.check = check
        try:
            code = call(wizard)
        except (w.Stop, Interrupted) as e:
            code = e
        assert not script.steps, f"not asked: {script.steps}\n{script.text}"
        assert not list(host.paths.config.parent.glob("*tmp"))
        go.sent = getattr(wizard.api, "sent", [])
        # every word of every test: no token, no words of the kitchen, no dashes
        shown = script.text + (str(code) if isinstance(code, w.Stop) else "")
        assert not re.search("[\u2013\u2014]", shown) and TOKEN not in shown and OTHER not in shown
        for word in ("chat_id", "venv", "systemd", "uv "):
            assert word not in shown
        return code, script

    return go


BOT = [("Вставьте токен", TOKEN)]
OWN_SERVER = [("Следить за ним?", ""), ("Как называть", "")]
DONE = [("Есть ещё серверы?", "")]


def servers(host):
    return [(s.name, s.ip, s.ports) for s in parse_config(host.paths.config.read_text()).servers]


def env(host):
    return w.env_values(host.paths.env.read_text())


# ---------------------------------------------------------------- the whole way
def test_from_nothing_to_the_first_message(host, run):
    code, d = run(*BOT, *OWN_SERVER, ("Есть ещё", "203.0.113.51"), ("443, 80 и 22. Следить", ""), ("server-2", "мой второй"), *DONE)
    assert code == 0 and host.starts == 1
    assert servers(host) == [("my-vps", OWN, [443, 22]), ("мой-второй", "203.0.113.51", [443, 80, 22])]
    assert env(host) == {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT}
    assert "адрес, он пишется латиницей\nи должен заканчиваться на bot" in d.text
    assert "https://t.me/example_bot?start=K7F2" in d.text and "Есть сообщение от «Иван». Буду писать сюда." in d.text
    assert "Записал как «мой-второй»." in d.text and "Готово. Проверочное сообщение отправлено" in d.text
    assert run.sent[0][:2] == (TOKEN, CHAT) and "my-vps, мой-второй" in run.sent[0][2]
    for command in ("rureach status", "rureach add IP", "rureach uninstall"):
        assert command in d.text
    assert oct(host.paths.config.stat().st_mode & 0o777) == oct(host.paths.env.stat().st_mode & 0o777) == "0o640"


def test_a_service_that_does_not_start_shows_its_log_without_the_token(host, run):
    host.up = False
    code, d = run(*BOT, *OWN_SERVER, *DONE)
    assert isinstance(code, w.Stop) and code.code == 1 and "bot<токен>/sendMessage failed" in d.text and run.sent == []


@pytest.mark.parametrize(("refusals", "text"), [
    ([NoConnection()] * 3, "Telegram не ответил. Попробуйте позже"),
    ([TelegramDown(502)] * 3, "Telegram не ответил. Попробуйте позже"),
    ([BadToken()], "Telegram не знает такого токена. Подключите бота заново"),
    ([NoAccess()], "боту нельзя писать в этот чат"),
])
def test_the_first_message_did_not_go(host, run, refusals, text):
    code, d = run(*BOT, *OWN_SERVER, *DONE, bot=Bot(updates=[[msg("/start K7F2")]], refusals=refusals))
    assert code == 1 and "проверочное сообщение не ушло: " + text in d.text and "Готово" not in d.text


def test_a_short_failure_of_telegram_does_not_lose_the_first_message(host, run):
    code, d = run(*BOT, *OWN_SERVER, *DONE, bot=Bot(updates=[[msg("/start K7F2")]], refusals=[NoConnection(), TelegramDown(502)]))
    assert code == 0 and len(run.sent) == 1


HELLO = """\
✅ <b>rureach установлен</b>
Слежу за сервером: my-vps.

Напишу сюда, если он перестанет открываться из России. Когда всё хорошо, я молчу, и это нормально.
Раз в день, в 10:00 по Москве, приходит сводка: по ней видно, что rureach жив.

Сам rureach стоит на сервере my-vps. Если этот сервер выключится целиком, написать будет некому."""


def test_the_first_message_word_for_word(host, run):
    run(*BOT, *OWN_SERVER, *DONE)
    assert run.sent == [(TOKEN, CHAT, HELLO)]


@pytest.mark.parametrize("nat", [False, True])
def test_the_first_message_names_the_server_rureach_runs_on(host, run, nat):
    """Behind NAT the address of the machine is not the one in the list: it is known from the answer."""
    host.address = "10.0.0.5" if nat else OWN
    own = [("внешний IP-адрес", OWN), ("Как называть", "")] if nat else OWN_SERVER
    run(*BOT, *own, ("Есть ещё", "203.0.113.50"), ("Следить", ""), ("Как называть", ""), *DONE)
    text = run.sent[0][2]
    assert "Слежу за серверами: my-vps, server-2." in text and "если какой-то из них перестанет" in text
    assert text.endswith("Сам rureach стоит на сервере my-vps. Если этот сервер выключится целиком, написать будет некому.")


def test_the_first_message_when_rureach_runs_elsewhere(host, run):
    run(*BOT, ("Следить за ним?", "n"), ("Есть ещё", "203.0.113.50"), ("Следить", ""), ("Как называть", ""), *DONE)
    assert "Слежу за сервером: server-1." in run.sent[0][2] and "некому" not in run.sent[0][2]


@pytest.mark.parametrize(("line", "when"), [
    ("daily_summary_time: '08:05'", "в 08:05 по Москве,"),
    ("daily_summary_time: 21:30 Europe/Berlin", "в 21:30 по часовому поясу Europe/Berlin,"),
])
def test_the_time_of_the_summary_comes_from_the_settings(host, run, line, when):
    host.paths.config.write_text(f"servers:\n  - {{name: a, ip: 203.0.113.50, ports: [443]}}\n{line}\n")
    code, _ = run(*BOT)
    assert code == 0 and when in run.sent[0][2]


# ---------------------------------------------------------------- step 1
@pytest.mark.parametrize(("error", "text", "prompt"), [
    (BadToken(), "Telegram не знает такого токена", "Вставьте токен и нажмите"),
    (BotBusy(), "бот занят", "Вставьте токен и нажмите"),
    (NoConnection(), "Нет связи с Telegram", "Enter, чтобы попробовать ещё раз"),
    (TelegramDown(502), "Telegram ответил ошибкой 502", "Enter, чтобы попробовать ещё раз"),
])
def test_every_trouble_with_the_token_has_its_own_words(host, run, error, text, prompt):
    kept = prompt.startswith("Enter")
    where = {"busy" if isinstance(error, BotBusy) else "errors": [error]}  # getMe of a busy bot is fine
    bot = Bot(updates=[[msg("/start K7F2")]], **where)
    code, d = run(*BOT, (prompt, "" if kept else OTHER), *OWN_SERVER, *DONE, bot=bot)
    assert code == 0 and text in d.text
    said = [o for o in ("Telegram не знает такого токена", "бот занят", "Нет связи с Telegram", "Telegram ответил ошибкой") if o in d.text]
    assert len(said) == 1 and d.text.count("Шаг 2 из 3") == 1
    assert env(host)["TELEGRAM_BOT_TOKEN"] == (TOKEN if kept else OTHER)


def test_a_wrong_token_is_not_tried_again_by_an_empty_answer(host, run):
    code, d = run(*BOT, ("Вставьте токен", ""), ("Вставьте токен", OTHER), *OWN_SERVER, *DONE,
                  bot=Bot(errors=[BadToken()], updates=[[msg("/start K7F2")]]))
    assert code == 0 and "Нужен токен" in d.text


def test_empty_garbage_and_a_whole_message_of_botfather(host, run):
    paste = f"Use this token to access the HTTP API: {TOKEN} Keep your token secure"
    code, d = run(("Вставьте токен", ""), ("Вставьте токен", "привет"), ("Вставьте токен", "123:abc"), ("Вставьте токен", paste),
                  *OWN_SERVER, *DONE)
    assert code == 0 and d.text.count("Это не похоже на токен") == 2 and env(host)["TELEGRAM_BOT_TOKEN"] == TOKEN


# ---------------------------------------------------------------- step 2
def test_start_without_the_code_is_asked_about_and_the_default_is_no(host, run):
    bot = Bot(updates=[[msg(chat=7, name="Чужой", username=None)], [msg(chat=7)], [msg(chat=1001)]])
    code, d = run(*BOT, ("Боту написал «Чужой», но без кода из ссылки. Это вы?", ""), ("«Иван» (@ivan)", "y"), *OWN_SERVER, *DONE, bot=bot)
    assert code == 0 and env(host)["TELEGRAM_CHAT_ID"] == "1001"


def test_a_wrong_code_is_not_accepted_and_nothing_is_asked(host, run):
    bot = Bot(updates=[[msg("/start AAAA", chat=7)], [msg("/start BBBB", chat=8)], [msg("/start k7f2")]])
    code, d = run(*BOT, *OWN_SERVER, *DONE, bot=bot)
    assert code == 0 and env(host)["TELEGRAM_CHAT_ID"] == CHAT and d.text.count("с другим кодом") == 1


def test_the_code_wins_over_whoever_wrote_first(host, run):
    code, _ = run(*BOT, *OWN_SERVER, *DONE, bot=Bot(updates=[[msg(chat=7, name="Чужой"), msg("/start K7F2")]]))
    assert code == 0 and env(host)["TELEGRAM_CHAT_ID"] == CHAT


def test_talk_in_a_group_is_not_an_answer_but_start_there_is(host, run):
    group = {"chat": -100500, "name": "Дежурные", "kind": "supergroup"}
    bot = Bot(updates=[[msg("привет", **group)], [msg("/start", **group)]])
    code, _ = run(*BOT, ("в группе «Дежурные». Присылать сообщения туда?", "y"), *OWN_SERVER, *DONE, bot=bot)
    assert code == 0 and env(host)["TELEGRAM_CHAT_ID"] == "-100500" and bot.updates == [], "asked only after /start"


def test_nobody_came(host, run):
    now = iter(range(0, 10**6, 200))
    bot = Bot(updates=[[] for _ in range(20)])

    def call(x):
        x.clock = lambda: next(now)
        return x.setup()

    code, _ = run(*BOT, ("Пока никто не написал. Подождать ещё?", "y"), ("Подождать ещё?", "n"), bot=bot, call=call)
    assert isinstance(code, w.Stop) and code.code == 1 and "запустите ту же команду" in str(code)
    assert not host.paths.env.exists() and not host.paths.config.exists() and host.starts == 0


def test_bot_taken_over_while_waiting(host, run):
    bot = Bot(updates=[BotBusy(), [], BotBusy(), BotBusy(), [msg("/start K7F2")]])
    code, d = run(*BOT, ("Вставьте токен", OTHER), *OWN_SERVER, *DONE, bot=bot)
    assert code == 0 and "бот занят" in d.text and env(host)["TELEGRAM_BOT_TOKEN"] == OTHER


def test_a_short_silence_of_telegram_does_not_end_the_wait(host, run):
    bot = Bot(updates=[NoConnection(), NoConnection(), TelegramDown(502), [msg("/start K7F2")]])
    code, d = run(*BOT, *OWN_SERVER, *DONE, bot=bot)
    assert code == 0 and d.text.count("Telegram временно не отвечает") == 1


def test_a_name_cannot_repaint_the_screen(host, run):
    evil = "Иван\x1b[2J\x1b]0;x\x07\u202eabc\n[Y/n]"
    _, d = run(*BOT, *OWN_SERVER, *DONE, bot=Bot(updates=[[msg("/start K7F2", name=evil)]]))
    line = next(line for line in d.out if line.startswith("Есть сообщение"))
    assert "\x1b" not in line and "\u202e" not in line and "\n" not in line and "\x07" not in line


# ---------------------------------------------------------------- step 3
@pytest.mark.parametrize(("typed", "text"), [
    ("2001:db8::1", "Это IPv6-адрес"),
    ("[2001:db8::1]:443", "Это IPv6-адрес"),
    ("10.1.2.3", "внутренний адрес"),
    ("127.0.0.1:443", "внутренний адрес"),
    ("100.64.1.1", "внутренний адрес"),
    (OWN, "уже есть в списке"),
    ("999.1.1.1", "Не понимаю"),
    ("что-то", "Не понимаю"),
    ("203.0.113.50:0", "После двоеточия нужен порт"),
    ("203.0.113.50:99999", "После двоеточия нужен порт"),
    ("203.0.113.50:https", "После двоеточия нужен порт"),
    ("no.example.com", "не нашлось внешнего"),
])
def test_an_answer_that_does_not_work_is_explained(host, run, typed, text):
    code, d = run(*BOT, *OWN_SERVER, ("Есть ещё", typed), *DONE)
    assert code == 0 and text in d.text and [s[1] for s in servers(host)] == [OWN]


@pytest.mark.parametrize("typed", ["site.example.com", "https://site.example.com/path?x=1", "site.example.com."])
def test_a_domain_becomes_an_address_the_person_agrees_to(host, run, typed):
    code, d = run(*BOT, *OWN_SERVER, ("Есть ещё", typed), ("Взять 203.0.113.50?", ""), ("порт 443. Следить", ""),
                  ("site-example-com", ""), *DONE)
    assert code == 0 and "Следить буду за адресом, а не за именем" in d.text
    assert servers(host)[1] == ("site-example-com", "203.0.113.50", [443])


def test_a_domain_with_a_port_and_a_refused_address(host, run):
    code, d = run(*BOT, *OWN_SERVER, ("Есть ещё", "two.example.com"), ("Взять 203.0.113.51?", "n"),
                  ("Есть ещё", "two.example.com:8443"), ("Взять", ""), ("Как называть", ""), *DONE)
    assert code == 0 and "всего адресов 2, беру первый" in d.text
    assert servers(host)[1] == ("two-example-com", "203.0.113.51", [8443])


def test_port_is_asked_when_nothing_is_open(host, run):
    code, d = run(*BOT, *OWN_SERVER, ("Есть ещё", "203.0.113.99"), ("Какой порт", "abc"), ("Какой порт", "8443, 8443 и 51820"),
                  ("Как называть", ""), ("Есть ещё", "203.0.113.98"), ("Какой порт", ""), *DONE)
    assert code == 0 and "Порт это число от 1 до 65535" in d.text and "203.0.113.98 пропускаю" in d.text
    assert [s[1:] for s in servers(host)] == [(OWN, [443, 22]), ("203.0.113.99", [8443, 51820])]


def test_only_ssh_is_open(host, run):
    host.listening = [22]
    code, d = run(*BOT, *OWN_SERVER, *DONE)
    assert code == 0 and d.text.count("UDP rureach не проверяет") == 1 and servers(host)[0][2] == [22]


def test_no_more_than_three_ports_are_offered(host, run):
    host.listening = [443, 80, 22, 3306, 8080]
    run(*BOT, ("443, 80 и 22. Следить", ""), ("Как называть", ""), *DONE)
    assert servers(host)[0][2] == [443, 80, 22]


def test_an_address_behind_nat_is_asked_for(host, run):
    host.address = "10.0.0.5"
    code, d = run(*BOT, ("внешний IP-адрес из панели", "10.0.0.5"), ("внешний IP-адрес", "203.0.113.7"), ("Как называть", ""), *DONE)
    assert code == 0 and "только внутренний, 10.0.0.5" in d.text and servers(host) == [("my-vps", "203.0.113.7", [443, 22])]


@pytest.mark.parametrize(("hostname", "offered"), [
    ("fra-1", "fra-1"), ("web", "web"), ("mail2", "mail2"), ("a" * 20, "a" * 20), ("a" * 21, "server-1"), ("vm123456", "server-1"),
    ("static.113.0.203.example.net", "server-1"), ("203-0-113-10", "server-1"), ("vps-1a2b3c4d", "server-1"),
    ("ubuntu-2gb-fsn1-1", "server-1"), ("debian", "server-1"), ("localhost", "server-1"), ("srv12", "server-1"),
])
def test_the_name_a_hoster_gave_is_not_offered(host, run, monkeypatch, hostname, offered):
    monkeypatch.setattr(host, "hostname", lambda: hostname)
    code, _ = run(*BOT, ("Следить за ним?", ""), (f"Enter, если подходит «{offered}»:", ""), *DONE)
    assert code == 0 and servers(host)[0][0] == offered


def test_at_least_one_server(host, run):
    code, d = run(*BOT, ("Следить за ним?", "n"), ("Есть ещё", ""), ("Есть ещё", "203.0.113.50"), ("Следить", ""), ("server-1", ""), *DONE)
    assert code == 0 and "Нужен хотя бы один сервер" in d.text and servers(host) == [("server-1", "203.0.113.50", [443])]


@pytest.mark.parametrize(("typed", "saved"), [
    ("мой сервер", "мой-сервер"), ("a.b:c[d]", "a-b-c-d"), ("  x  ", "x"), ("...", "server"), ("my-vps", "my-vps-2"), ("x" * 60, "x" * 40),
])
def test_names_are_mended_and_not_refused(host, run, typed, saved):
    code, d = run(*BOT, *OWN_SERVER, ("Есть ещё", "203.0.113.50"), ("Следить", ""), ("Как называть", clean(typed)), *DONE)
    assert code == 0 and servers(host)[1][0] == saved
    assert ("Записал как" in d.text) == (clean(typed) != saved)


# ---------------------------------------------------------------- the check from Russia
def test_a_closed_port_is_dropped_unless_the_person_keeps_it(host, run):
    down = {(OWN, 22): Status.DOWN, ("203.0.113.50", 443): Status.DOWN}
    code, d = run(*BOT, *OWN_SERVER, ("Есть ещё", "203.0.113.50"), ("Следить", ""), ("Как называть", ""), ("Есть ещё", ""),
                  ("У «my-vps» закрыт порт 22", ""), ("У «server-2» закрыт порт 443", "y"), verdicts=down)
    assert code == 0 and servers(host) == [("my-vps", OWN, [443]), ("server-2", "203.0.113.50", [443])]
    assert "закрыт, не открывается ниоткуда" in d.text


def test_when_every_server_is_dropped_the_questions_go_on(host, run):
    host.listening = [22]
    code, d = run(*BOT, *OWN_SERVER, ("Есть ещё", ""), ("закрыт порт 22", "n"), ("Есть ещё", "203.0.113.50"), ("Следить", ""),
                  ("Как называть", ""), *DONE, verdicts={(OWN, 22): Status.DOWN})
    assert code == 0 and "не осталось ни одного сервера" in d.text and servers(host) == [("server-1", "203.0.113.50", [443])]
    assert [len(c[0]) for c in run.checked] == [1, 1], "what was checked is not checked again"


@pytest.mark.parametrize(("status", "said"), [
    (Status.BLOCKED_RU, True), (Status.SPLIT_RU, True), (Status.PARTIAL_RU, False), (Status.UNKNOWN, False),
])
def test_a_blocked_server_is_told_at_once_and_stays(host, run, status, said):
    code, d = run(*BOT, *OWN_SERVER, *DONE, verdicts={(OWN, 443): status})
    assert ("тревога придёт примерно через полчаса" in d.text) == said
    assert code == 0 and ("уже заблокирован" in d.text) == said and servers(host)[0][2] == [443, 22]


@pytest.mark.parametrize(("count", "token", "over"), [(12, None, False), (13, None, True), (40, "gp", False)])
def test_too_many_servers_for_the_free_limit(count, token, over):
    assert w.over_free_limit(count, token) is over


# ---------------------------------------------------------------- stopping in the middle, running again
@pytest.mark.parametrize("stop_at", range(5))
def test_ctrl_c_at_every_question_and_a_good_second_run(host, run, stop_at):
    steps = [*BOT, *OWN_SERVER, *DONE]
    if stop_at < len(steps):
        cut = [*steps[:stop_at], (steps[stop_at][0], Interrupted)]
        code, _ = run(*cut)
        assert isinstance(code, Interrupted) and host.starts == 0 and not host.paths.config.exists()
    kept = host.paths.env.exists()
    assert kept == (0 < stop_at < len(steps))
    steps = [("бот @example_bot. Оставить его?", ""), *steps[1:]] if kept else steps
    code, _ = run(*steps)
    assert code == 0 and env(host) == {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT} and servers(host)


def test_ctrl_c_while_waiting_for_start(host, run):
    code, _ = run(*BOT, bot=Bot(updates=[[], KeyboardInterrupt()]))
    assert isinstance(code, Interrupted) and not host.paths.env.exists()


def test_a_bot_that_died_since_is_replaced(host, run):
    run(*BOT, ("Следить", Interrupted))
    code, d = run(("Вставьте токен", OTHER), *OWN_SERVER, *DONE, bot=Bot(errors=[BadToken()], updates=[[msg("/start K7F2")]]))
    assert code == 0 and "больше не подходит" in d.text and env(host)["TELEGRAM_BOT_TOKEN"] == OTHER


# ---------------------------------------------------------------- settings that are there already
@pytest.fixture
def by_hand(host):
    host.paths.config.write_text("# мой\nservers:\n  - name: fra-1\n    ip: 203.0.113.50\n    ports: [443]\ndatabase: x\n")
    host.paths.env.write_text(f"# секреты\nexport TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_CHAT_ID='5'\nGLOBALPING_TOKEN=gp\n")
    host.enabled = True
    return host.paths.config.read_bytes(), host.paths.env.read_bytes()


def files(host):
    return host.paths.config.read_bytes(), host.paths.env.read_bytes()


def test_the_untouched_example_is_not_settings(host, run):
    for commit_file, path in (("config.example.yaml", host.paths.config), (".env.example", host.paths.env)):
        path.write_bytes((REPO / commit_file).read_bytes())
    code, _ = run(*BOT, *OWN_SERVER, *DONE)
    assert code == 0 and "fra-1" not in host.paths.config.read_text()


def test_the_example_with_one_change_is_settings(host, run):
    host.paths.config.write_text((REPO / "config.example.yaml").read_text().replace("203.0.113.10", "203.0.113.11"))
    before = host.paths.config.read_bytes()
    code, _ = run(*BOT)
    assert code == 0 and host.paths.config.read_bytes() == before and host.starts == 1


def test_working_settings_are_left_alone(host, run, by_hand):
    for answer in ("", "3"):
        code, d = run(("Впишите цифру", "7"), ("Впишите цифру", answer))
        assert code == 0 and files(host) == by_hand and host.starts == 0
    code, d = run(call=lambda x: x.setup(if_needed=True))
    assert code == 0 and files(host) == by_hand and host.starts == 0 and "Настройки прежние" in d.text


def test_changing_the_bot_keeps_everything_else(host, run, by_hand):
    code, _ = run(("Впишите цифру", "2"), ("Вставьте токен", OTHER))
    assert code == 0 and host.starts == 1 and host.paths.config.read_bytes() == by_hand[0]
    assert host.paths.env.read_text() == (
        f"# секреты\nexport TELEGRAM_BOT_TOKEN={OTHER}\nTELEGRAM_CHAT_ID=1001\nGLOBALPING_TOKEN=gp\n"
    )
    (copy,) = host.paths.env.parent.glob(".env.*.bak")
    assert copy.read_bytes() == by_hand[1] and copy.stat().st_mode & 0o777 == 0o640


def test_changing_the_bot_and_giving_up_changes_nothing(host, run, by_hand):
    code, _ = run(("Впишите цифру", "2"), ("Вставьте токен", Interrupted))
    assert isinstance(code, Interrupted) and files(host) == by_hand


@pytest.mark.parametrize(("text", "why"), [
    (b"servers:\n  - name: a b\n    ip: 203.0.113.50\n    ports: [443]\n", "имя"),
    (b"servers:\n\t- name: a\n", "строку 2"),
    (b"servers: [\n", "не читается"),
    ("# сервер\nservers: []\n".encode("cp1251"), "не в UTF-8"),
    (b"- a\n- b\n", "ключ: значение"),
], ids=["meaning", "tab", "bracket", "cp1251", "not a mapping"])
def test_a_broken_config_is_not_touched(host, run, text, why):
    host.paths.config.write_bytes(text)
    for call in (lambda x: x.setup(), lambda x: x.add("203.0.113.77:8443"), lambda x: w.remove(host, x.d, "a")):
        code, _ = run(call=call)
        assert isinstance(code, w.Stop) and code.code == 2 and "Файл не тронут" in str(code) and why in str(code)
    assert host.paths.config.read_bytes() == text


def test_an_empty_list_of_servers_is_not_a_dead_end(host, run, by_hand):
    host.paths.config.write_text("servers: []\n")
    for call in (lambda x: x.setup(), lambda x: x.add("203.0.113.77:8443")):
        code, _ = run(call=call)
        assert isinstance(code, w.Stop) and "нет ни одного сервера" in str(code)
        assert parse_config(str(code).split("\n\n")[1]).servers[0].ip == "203.0.113.10", "the lines shown are a good config"
    assert host.paths.config.read_text() == "servers: []\n"


def test_a_cut_token_written_by_hand_is_asked_for_again(host, run):
    host.paths.env.write_text("TELEGRAM_BOT_TOKEN=123:abc\nTELEGRAM_CHAT_ID=5\n")
    bot = Bot(updates=[[msg("/start K7F2")]])

    def api(token):
        BotApi(token).close()  # the real one looks at the token first
        return bot(token)

    code, d = run(*BOT, *OWN_SERVER, *DONE, bot=api)
    assert code == 0 and "больше не подходит" in d.text and env(host)["TELEGRAM_BOT_TOKEN"] == TOKEN


# ---------------------------------------------------------------- somebody edits the files while the dialog is open
class EditFirst(str):
    """An answer given after a change made in another window."""

    def __new__(cls, text, path, content):
        self = super().__new__(cls, text)
        self.edit = lambda: path.write_text(content)
        return self


def test_a_config_edited_meanwhile_is_not_overwritten(host, run):
    edited = "servers:\n  - {name: a, ip: 203.0.113.51, ports: [443]}\n"
    code, _ = run(*BOT, *OWN_SERVER, ("Есть ещё", EditFirst("", host.paths.config, edited)))
    assert isinstance(code, w.Stop) and "кто-то изменил" in str(code)
    assert host.paths.config.read_text() == edited and host.starts == 0


def test_an_env_edited_meanwhile_keeps_the_edit(host, run):
    code, _ = run(("Вставьте токен", EditFirst(TOKEN, host.paths.env, "GLOBALPING_TOKEN=gp\n")), *OWN_SERVER, *DONE)
    assert code == 0 and env(host) == {"GLOBALPING_TOKEN": "gp", "TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT}


def test_a_bot_written_by_hand_is_copied_before_it_is_replaced(host, run):
    old = f"TELEGRAM_BOT_TOKEN={OTHER}\nTELEGRAM_CHAT_ID=5\n"
    host.paths.env.write_text(old)
    code, _ = run(("Оставить его?", "n"), *BOT, *OWN_SERVER, *DONE)
    (copy,) = host.paths.env.parent.glob(".env.*.bak")
    assert code == 0 and copy.read_text() == old and env(host)["TELEGRAM_BOT_TOKEN"] == TOKEN


# ---------------------------------------------------------------- add and remove
def test_add(host, run, by_hand):
    code, d = run(("Как называть", "новый"), call=lambda x: x.add("203.0.113.77:8443"))
    assert code == 0 and host.starts == 1
    added = '  - name: "новый"\n    ip: 203.0.113.77\n    ports: [8443]\n'.encode()
    assert host.paths.config.read_bytes() == by_hand[0].replace(b"database", added + b"database")
    (copy,) = host.paths.config.parent.glob("config.yaml.*.bak")
    assert copy.read_bytes() == by_hand[0]
    assert run.checked == [([("203.0.113.77", 8443)], "gp")]


def test_a_copy_made_by_the_person_is_not_overwritten(host, run, by_hand):
    own = host.paths.config.parent / "config.yaml.bak"
    own.write_text("моя копия")
    run(("Как называть", "x"), call=lambda x: x.add("203.0.113.77:8443"))
    assert own.read_text() == "моя копия"


def test_add_refuses_what_is_there_and_asks_on(host, run, by_hand):
    code, d = run(("Впишите IP-адрес", ""), call=lambda x: x.add("203.0.113.50"))
    assert code == 0 and "уже есть в списке" in d.text and files(host) == by_hand and host.starts == 0


def test_add_where_it_is_not_safe_shows_the_lines(host, run, by_hand):
    host.paths.config.write_text("servers: [{name: a, ip: 203.0.113.50, ports: [443]}]\n")
    before = host.paths.config.read_bytes()
    code, _ = run(("Как называть", "b"), call=lambda x: x.add("203.0.113.77:8443"))
    assert isinstance(code, w.Stop) and code.code == 2 and host.paths.config.read_bytes() == before and host.starts == 0
    block = str(code).split("\n\n")[1]
    assert yaml.safe_load(block) == [{"name": "b", "ip": "203.0.113.77", "ports": [8443]}]


def test_add_before_setup(run):
    code, _ = run(call=lambda x: x.add("203.0.113.77:8443"))
    assert isinstance(code, w.Stop) and "ещё не настроен" in str(code)


def test_remove(host, by_hand, run):
    d = Script()
    with pytest.raises(w.Stop, match="последний в списке"):
        w.remove(host, d, "fra-1")
    with pytest.raises(w.Stop, match="Есть: fra-1"):
        w.remove(host, d, "fra-2")
    assert files(host) == by_hand and host.starts == 0
    run(("Как называть", "x"), call=lambda x: x.add("203.0.113.77:8443"))
    assert w.remove(host, d, "x") == 0
    assert files(host) == by_hand and host.starts == 2


def test_a_service_that_does_not_come_back_is_an_error(host, by_hand, run):
    run(("Как называть", "x"), call=lambda x: x.add("203.0.113.77:8443"))
    host.restart_service = lambda: False
    with pytest.raises(w.Stop, match="не запустилась"):
        w.remove(host, Script(), "x")


# ---------------------------------------------------------------- the real check from Russia, the sources are mocked
@pytest.fixture
def fast(monkeypatch):
    real = cli.quick_config

    def quick_config(use_globalping, env_file=None):
        cfg = real(use_globalping, env_file)
        cfg.checkhost.min_request_gap_seconds = cfg.checkhost.poll_interval_seconds = cfg.checkhost.retries = 0
        cfg.globalping.poll_interval_seconds = 0
        return cfg

    monkeypatch.setattr(cli, "quick_config", quick_config)
    monkeypatch.setattr("rureach.sources.globalping.backoff_delay", lambda *_, **__: 0)
    monkeypatch.delenv("GLOBALPING_TOKEN", raising=False)


async def verdicts(targets, token=None):
    seen = []
    out = await w.check_from_russia(targets, token, lambda ip, port, status: seen.append((ip, port, status)))
    assert seen == [(*t, out[t]) for t in targets], "shown in the order of the questions"
    return list(out.values())


TARGETS = [("203.0.113.10", 443), ("203.0.113.20", 443), ("203.0.113.30", 22)]
CASES = {"203.0.113.10:443": ("real_open", "real_open"), "203.0.113.20:443": ("blocked_ru_timeout", "blocked_ru"),
         "203.0.113.30:22": ("real_closed", "real_closed")}


@respx.mock
async def test_check_from_russia(fast):
    _, gp_create, telegram = mock_apis(CASES)
    assert await verdicts(TARGETS, "gp-token") == [Status.OK, Status.BLOCKED_RU, Status.DOWN]
    assert gp_create.calls.last.request.headers["authorization"] == "Bearer gp-token" and not telegram.called


@respx.mock
async def test_no_data_from_anywhere_is_unknown_and_not_an_error(fast):
    respx.route().mock(side_effect=httpx.ConnectError("no route"))
    assert await verdicts(TARGETS) == [Status.UNKNOWN] * 3


@pytest.mark.parametrize("silent", [CH, GP], ids=["check-host", "globalping"])
@respx.mock
async def test_a_source_that_hangs_is_waited_for_once(fast, monkeypatch, silent):
    monkeypatch.setattr(w, "NODES_SECONDS", 0.2)
    monkeypatch.setattr(w, "SOURCE_SECONDS", 0.2)
    calls = []

    async def hang(request):
        calls.append(request.url.path)
        await w.asyncio.sleep(30)

    respx.route(url__startswith=silent).mock(side_effect=hang)
    began = w.time.monotonic()
    more = {f"203.0.113.{n}:443": ("real_open", "real_open") for n in range(11, 15)}
    mock_apis({**CASES, **more})
    result = await verdicts([("203.0.113.20", 443), *TARGETS[:1], *((t.split(":")[0], 443) for t in more)])
    assert w.time.monotonic() - began < 5 and len(calls) <= 2, "two checks run at once, the other four do not ask it"
    assert result[1] in (Status.OK, Status.UNKNOWN) and result[0] is not Status.OK
