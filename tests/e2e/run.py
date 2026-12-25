"""Installation from the first command to uninstall on clean Debian and Ubuntu with systemd. Not part of pytest: needs
Docker, the network (GitHub, PyPI) and a few minutes.

  python3 tests/e2e/run.py build                 images of the machines, once
  python3 tests/e2e/run.py [--bare DIR] NAME...  scenarios, all of them without names; --bare: before the push

Telegram, check-host and Globalping are fake (fake.py), the rest is real.
"""
# ruff: noqa: E501
from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from rig import FAKE, HERE, NET, REPO, Machine, Term, control, make_token, sh, start_fake

SYSTEMS = ["debian-12", "debian-13", "ubuntu-22.04", "ubuntu-24.04"]
WORK = Path(tempfile.gettempdir()) / "rureach-e2e"
BARE: Path | None = None
SCENARIOS = {}
FILES = ("find / -xdev \\( -path /proc -o -path /sys -o -path /run -o -path /dev -o -path /var/log/journal \\) -prune -o "
         "-printf '%p %y %s %T@\\n' | grep -vE '^(/|/tmp|/etc|/root|/var/log[^ ]*|/var/lib/systemd[^ ]*) ' | sort")
ENV = "/etc/rureach/.env"
CODE = r"start=(\w{4}) "


def scenario(fn):
    SCENARIOS[fn.__name__] = fn
    return fn


class Run:
    """One scenario: a new bot, its machines and what is printed at the end."""

    def __init__(self, name: str):
        self.name, self.token, self.lines, self.machines = name, make_token(), [], []
        control(token=self.token)

    def machine(self, name: str, base: str = "debian-12", sudo: bool = False, **kw) -> Machine:
        m = Machine(f"{self.name}-{name}".replace("_", "-"), base, sudo, WORK, BARE, **kw)
        self.machines.append(m)
        return m

    def log(self, *text) -> None:
        self.lines.append(" ".join(map(str, text)).replace(self.token, "<токен>"))

    def check(self, what: str, ok: bool, seen: object = "") -> None:
        self.log(f"  {'ok  ' if ok else 'FAIL'} {what}", f"({seen})" if seen != "" else "")

    def bot(self, **body) -> dict:
        return control(token=self.token, **body)


def dialog(r: Run, t: Term, first: int = 180, server: str = "") -> None:
    """The shortest good way through the setup: this server only."""
    t.answer("нажмите Enter:", r.token, first)
    r.bot(start={"text": f"/start {t.expect(CODE).group(1)}"})
    t.answer("Следить за ним", server)
    t.answer("Как называть", "")
    t.answer("Есть ещё серверы", "", 60)


def installed(r: Run, name: str, base: str = "debian-12", ref: str | None = "setup", **kw) -> Machine:
    m = r.machine(name, base, **kw)
    m.listen(443)
    t = m.term(m.get_sh(ref))
    dialog(r, t)
    code = t.end()
    assert code == 0, t.text[-1500:]
    return m


def state(m: Machine) -> str:
    return m.root("systemctl is-active rureach; stat -c '%a %U:%G %n' /etc/rureach/config.yaml /etc/rureach/.env; "
                  "echo files of root in /var/lib/rureach: $(find /var/lib/rureach -user root | wc -l)", check=False)


def grep_token(r: Run, m: Machine, where: str) -> list[str]:
    """Files that have the token; it goes in through stdin and never becomes an argument."""
    out = sh("docker", "exec", "-i", m.name, "bash", "-c", f"grep -rlaF -f /dev/stdin {where} 2>/dev/null", check=False, stdin=r.token)
    return out.split()


# ---------------------------------------------------------------- 1, 2, 5: the installation
def one_install(r: Run, base: str, sudo: bool) -> None:
    m = r.machine(f"{base}-{'user' if sudo else 'root'}", base, sudo)
    m.listen(443, 22)
    two = not sudo  # root: this server and one more, the ordinary user: only this one
    m.root("(while :; do cat /proc/[0-9]*/cmdline 2>/dev/null | tr '\\0' ' ' >> /run/ps.log; sleep 0.1; done) >/dev/null 2>&1 &")
    t = m.term(m.get_sh())
    t0 = time.time()
    t.answer("нажмите Enter:", r.token, 240)
    minutes = time.time() - t0
    r.bot(start={"text": f"/start {t.expect(CODE).group(1)}"})
    t.answer("Следить за ним\\? Enter - да, N - нет:", "")
    t.answer("Как называть.*server-1", "")
    if two:
        t.answer("Есть ещё", "203.0.113.50")
        t.answer("Следить за ним", "y")
        t.answer("Как называть", "мой сервер")
    t.answer("Есть ещё", "")
    code = t.end()
    r.log(f"== {base}, {'пользователь vps с sudo' if sudo else 'root, sudo ' + ('есть' if m.code('command -v sudo') == 0 else 'нет')}"
          f", до первого вопроса {minutes:.0f} с")
    r.log(state(m).strip())
    r.check("код выхода 0", code == 0, code)
    sent = r.bot()["sent"]
    r.check("сообщение пришло", len(sent) == 1 and ("серверами: server-1, мой-сервер." if two else "сервером: server-1.") in sent[0]["text"])
    echo = t.text.count(r.token)
    r.check("токен на экране только там, где его ввели", echo == 1, echo)
    r.check("в списке процессов за всё время", grep_token(r, m, "/run/ps.log") == [], m.root("grep -c . /run/ps.log; true").strip() + " строк")
    r.check("положительный контроль списка процессов: setup там виден", m.code("grep -q 'rureach setup' /run/ps.log") == 0)
    found = grep_token(r, m, "/etc /opt /var /usr /root /home /tmp /run --exclude-dir=proc")
    r.check("файлы с токеном", found == [ENV], found)
    m.root("journalctl --no-pager -o export > /run/journal.txt")
    r.check("в журнале", grep_token(r, m, "/run/journal.txt") == [], m.root("wc -l < /run/journal.txt").strip() + " строк")
    if base == "debian-12":
        r.log("---- запись диалога", t.text, "----\n---- сообщение в Telegram\n" + sent[0]["text"], "\n----")
        r.log(m.root("cat /etc/rureach/config.yaml"))


for _base in SYSTEMS:
    for _sudo in (False, True):
        def _fn(r, base=_base, sudo=_sudo):
            one_install(r, base, sudo)
        SCENARIOS[f"install_{_base}_{'user' if _sudo else 'root'}"] = _fn


# ---------------------------------------------------------------- 3: refusals that change nothing
def refused(r: Run, title: str, m: Machine, command: str, text: str, want: int = 1, tty: bool = True) -> None:
    before = m.root(FILES)
    if tty:
        t = m.term(command)
        code, out = t.end(120), t.text
    else:
        p = subprocess.run(["docker", "exec", "-i", m.name, "bash", "-c", command], input="", capture_output=True, text=True, check=False)
        code, out = p.returncode, p.stdout + p.stderr
    after = m.root(FILES)
    r.log(f"== {title}\n{out.strip()}")
    changed = sorted(set(before.splitlines()) ^ set(after.splitlines()))
    r.check("код выхода", code == want, code)
    r.check("понятный текст", text in out)
    r.check("файлов до и после", not changed, f"{len(before.splitlines())} и {len(after.splitlines())}, разница: {changed[:5]}")


@scenario
def refuse_system(r):
    m = r.machine("old", "ubuntu-20.04")
    refused(r, "неподдерживаемая система", m, m.get_sh(), "Эта система не подходит: Ubuntu 20.04")


@scenario
def refuse_systemd(r):
    name = "rur-refuse-nosystemd"
    sh("docker", "run", "-d", "--rm", "--name", name, "--network", "rureach-e2e", "rureach-e2e:debian-12-0", "sleep", "600")
    m = Machine.__new__(Machine)
    m.name, m.user, m.bare = name, "root", BARE
    r.machines.append(m)
    refused(r, "нет systemd", m, m.get_sh(), "не работает systemd")


@scenario
def refuse_telegram(r):
    m = r.machine("tg")
    m.root("sed 's/^.*api.telegram.org$/203.0.113.250 api.telegram.org/' /etc/hosts > /run/h && cat /run/h > /etc/hosts")
    refused(r, "Telegram недоступен", m, m.get_sh(), "не открывается Telegram")


@scenario
def refuse_github(r):
    m = r.machine("gh")
    command = m.get_sh()
    if not m.bare:
        m.put("/run/get.sh", m.root(f"curl -fsSL {m.source()}"))
        command = "RUREACH_REF=setup bash <(cat /run/get.sh)"
    m.root("echo '203.0.113.250 github.com' >> /etc/hosts")
    refused(r, "GitHub недоступен", m, command, "не открывается GitHub")


@scenario
def refuse_space(r):
    m = r.machine("space", args=("--tmpfs", "/opt:size=100m"))
    refused(r, "нет места", m, m.get_sh(), "Мало места на диске: свободно 100 МБ, нужно не меньше 500 МБ")


@scenario
def refuse_cut(r):
    m = r.machine("cut")
    source = m.get_sh().partition("<(")[2][:-1]
    refused(r, "загрузка оборвалась на середине", m, f"bash <({source} | head -c 9000)", "загрузилась не полностью, ничего не установлено")


@scenario
def refuse_no_sudo(r):
    m = r.machine("nosudo")
    m.root("useradd -m vps")
    m.user = "vps"
    refused(r, "не root и нет sudo", m, m.get_sh(), "команды sudo здесь нет")


@scenario
def refuse_no_terminal(r):
    m = r.machine("notty")
    source = m.get_sh().partition("<(")[2][:-1]
    refused(r, "нет терминала (curl | bash)", m, f"{source} | bash", "Здесь нет терминала", 2, tty=False)
    m.root("printf '#!/bin/sh\\necho other\\n' > /usr/local/bin/rureach")
    refused(r, "команда rureach занята другой программой", m, m.get_sh(), "уже занята другой программой")


# ---------------------------------------------------------------- 4: what people type
BOTFATHER = """Done! Congratulations on your new bot. You will find it at t.me/example_bot.

Use this token to access the HTTP API:
{token}
Keep your token secure and store it safely, it can be used by anyone to control your bot.

For a description of the Bot API, see this page: https://core.telegram.org/bots/api"""


@scenario
def typing(r):
    m = r.machine("m", hosts=("site.example.com:203.0.113.51",))
    m.listen(443, 22)
    t = m.term(m.get_sh())
    t.expect("нажмите Enter:", 240)
    t.ctrl_c()
    r.log("== Ctrl+C на шаге 1, внутри get.sh")
    r.check("код 130 и подсказка", t.end() == 130 and "запустите ту же команду ещё раз" in t.text, t.exit_code)
    setup = "rureach setup"
    # step 1
    t = m.term(setup)
    t.answer("нажмите Enter:", "")
    t.answer("Нужен токен", "привет")
    t.answer("не похоже на токен", make_token())
    t.expect("Telegram не знает такого токена")
    r.bot(set={"webhook": "https://example.com/hook"})
    t.answer("нажмите Enter:", r.token)
    t.expect("бот занят")
    r.bot(set={"webhook": "", "busy": True})
    t.answer("нажмите Enter:", r.token)
    t.expect("бот занят")
    r.bot(set={"busy": False, "down": True})
    t.answer("нажмите Enter:", r.token)
    t.expect("Telegram ответил ошибкой 502")
    r.bot(set={"down": False})
    # the whole message of BotFather: its other lines must not answer the questions that follow
    t.answer("Enter, чтобы попробовать ещё раз", BOTFATHER.format(token=r.token).replace("\n", "\r"))
    # step 2
    code = t.expect(CODE).group(1)
    r.bot(start={"text": "/start ZZZZ", "chat": 666, "first_name": "Чужой", "username": "alien"})
    t.expect("с другим кодом")
    r.bot(start={"chat": 666, "first_name": "Чужой", "username": "alien"})
    t.answer(r"«Чужой» \(@alien\), но без кода из ссылки. Это вы\? Enter - нет, Y - да:", "")
    t.expect("пропускаю")
    t.ctrl_c()
    r.log("== Ctrl+C на шаге 2, ожидание")
    r.check("код 130, .env нетронутый пример", t.end() == 130 and grep_token(r, m, "/etc") == [], t.exit_code)
    r.log("---- запись", t.text, "----")
    r.check("чужой webhook не удаляли", "other" not in r.bot(), r.bot().get("other", "запросов deleteWebhook нет"))
    t = m.term(setup)
    t.answer("нажмите Enter:", r.token)
    t.expect(CODE)
    r.bot(start={})
    t.answer(r"«Иван» \(@ivan\), но без кода", "д")
    t.answer("Нужна латинская буква, переключите раскладку", "y")  # old messages of the alien may come first and are refused by default
    # step 3
    t.expect("Следить за ним")
    r.check("лишние строки вставки ни на что не ответили", "Keep your" not in t.text.partition("Шаг 2")[2])
    t.ctrl_c()
    r.log("== Ctrl+C на шаге 3, первый вопрос")
    r.check("код 130, бот сохранён, служба не запущена", t.end() == 130 and grep_token(r, m, "/etc") == [ENV]
            and m.code("systemctl is-enabled -q rureach") != 0, t.exit_code)
    r.log("---- запись", t.text, "----")
    t = m.term(setup)
    t.answer("Шаги 1 и 2 уже пройдены, бот @example_bot. Оставить его", "")
    t.answer("Следить за ним", "")
    t.answer("Как называть", "мой сервер")
    for typed, text in (("2001:db8::1", "IPv6"), ("192.168.0.5", "внутренний адрес"), (m.ip, "уже есть в списке"), ("чепуха", "Не понимаю"),
                        ("203.0.113.50:70000", "После двоеточия нужен порт")):
        t.answer("Есть ещё серверы", typed)
        t.expect(text)
    t.answer("Есть ещё серверы", "site.example.com")
    t.answer("Взять 203.0.113.51", "")
    t.answer("открыт порт 443. Следить", "")
    t.answer("site-example-com", "")
    t.answer("Есть ещё серверы", "203.0.113.99")
    t.answer("Какой порт проверять", "")
    t.answer("Есть ещё серверы", "203.0.113.61")  # closed from everywhere
    t.answer("Следить за ним", "")
    t.answer("Как называть", "закрытый")
    t.answer("Есть ещё серверы", "203.0.113.60")  # blocked
    t.answer("Следить за ним", "")
    t.answer("Как называть", "")
    t.answer("Есть ещё серверы", "")
    t.expect("Проверяю из России")
    t.answer("У «закрытый» закрыт порт 443", "")
    t.expect("Готово")
    code = t.end()
    r.log("== то же до конца после трёх прерываний")
    r.check("код 0", code == 0, code)
    r.log("---- запись", t.text, "----")
    r.log(state(m).strip())
    r.log(m.root("sed -n '/^servers/,$p' /etc/rureach/config.yaml"))


@scenario
def silent_source(r):
    m = r.machine("m")
    m.listen(443, 22)
    m.root("sed 's/^.*check-host.net$/203.0.113.250 check-host.net/' /etc/hosts > /run/h && cat /run/h > /etc/hosts")
    m.root("iptables -V >/dev/null 2>&1; ip route add blackhole 203.0.113.250/32")  # no answer at all
    t = m.term(m.get_sh())
    dialog(r, t)
    t.expect("Проверяю из России")
    t0 = time.time()
    r.check("код 0", t.end(240) == 0, t.exit_code)
    r.log(f"== check-host молчит: от начала проверки до конца {time.time() - t0:.0f} с")
    r.log("---- запись", t.text[t.text.index("Проверяю из России"):], "----")


@scenario
def lost_connection(r):
    m = r.machine("m")
    m.listen(443)
    t = m.term(m.get_sh())
    t.expect("Загружаю rureach|Ставлю вспомогательные", 120)
    m.root("pkill -KILL -f '[/]dev/fd/63'; pkill -KILL -f '[c]lone --quiet'; pkill -KILL curl; true")
    t.end()
    r.log("== обрыв во время загрузки, на диске:", m.root("ls -A /opt").split())
    t = m.term(m.get_sh())
    t.expect("Ставлю rureach", 240)
    m.root("pkill -KILL -f '[/]dev/fd/63'; pkill -KILL -f 'deploy/[i]nstall.sh'; pkill -KILL -x uv; true")
    t.end()
    r.log("== обрыв во время установки, на диске:", m.root("ls -A /opt /etc/rureach 2>&1; true").split())
    t = m.term(m.get_sh())
    t.expect("нажмите Enter:", 240)
    # the session is gone, but the setup still sits there
    other = m.term("rureach setup")
    other.answer("Мастер уже открыт в другом окне. Закрыть его и продолжить здесь", "")
    dialog(r, other)
    r.check("повтор дошёл до конца", other.end() == 0)
    r.check("забытый мастер закрыт", t.end() != 0, t.exit_code)
    r.log(state(m).strip())


@scenario
def dead_connection(r):
    """The connection of the download dies for good while new ones work: get.sh must notice and get there by itself."""
    m = r.machine("m")
    m.listen(443)
    t = m.term(m.get_sh())
    m.root("until [ -n \"$(find /tmp -name uv.tar.gz -size +300k)\" ]; do sleep 0.02; done; "
           "for p in $(ss -tnH state established dport = :443 | awk '{print $3}' | sed 's/.*://'); do "
           "ip rule add ipproto 6 sport $p dport 443 blackhole; done")
    t0, cut = time.time(), int(m.root("ip rule | grep -c blackhole"))
    dialog(r, t)
    r.check("установка дошла до конца сама", t.end() == 0 and cut > 0, f"оборвано соединений: {cut}, до конца {time.time() - t0:.0f} с")


# ---------------------------------------------------------------- 6, 11: updates, the manual way, going back
MANUAL = "cd /opt && git clone -q https://github.com/umbrella-at/rureach.git /opt/rureach"
SUMS = "sha256sum /etc/rureach/config.yaml /etc/rureach/.env /var/lib/rureach/state.db* | sed 's/  / /'"


def by_hand(r: Run, m: Machine, ref: str = "v0.5.0", branch: str = "main") -> None:
    """README of 0.5.0, "Server": git, uv, clone, install.sh, two files, start."""
    m.root("apt-get update -qq && apt-get install -y -qq git >/dev/null 2>&1")
    m.root("curl -LsSf https://astral.sh/uv/install.sh | env UV_UNMANAGED_INSTALL=/usr/local/bin sh >/dev/null 2>&1")
    m.root(f"{MANUAL} && cd rureach && git checkout -q -B {branch} {ref} && git branch -q -u origin/main && ./deploy/install.sh >/run/i.log 2>&1")
    config = ("# мои настройки\nservers:   # список\n  - name: fra-1\n    ip: 203.0.113.50\n    ports: [443]\n\n  # второй\n"
              "  - ports: [443]\n    name: ams-2\n    ip: 203.0.113.51\ninterval_minutes: 10  # как было\ndatabase: /var/lib/rureach/state.db\n")
    for path, text in (("config.yaml", config), (".env", f"TELEGRAM_BOT_TOKEN={r.token}\nTELEGRAM_CHAT_ID=1001\n")):
        sh("docker", "exec", "-i", m.name, "sh", "-c", f"cat > /etc/rureach/{path}", stdin=text)


@scenario
def manual_way(r):
    m = r.machine("m", "ubuntu-22.04")
    m.root("apt-get update -qq && apt-get install -y -qq tzdata >/dev/null 2>&1")  # 0.5.0 needs it, servers of hosters have it
    by_hand(r, m)
    r.log("== ручной путь из README 0.5.0:", m.root("/opt/rureach/.venv/bin/rureach --version").strip())
    r.check("rureach --once", m.code("rureach --once") == 0)
    r.check("rureach test-alert", "отправлено" in m.root("rureach test-alert") and "Тест rureach" in r.bot()["sent"][-1]["text"])
    m.root(f"systemctl enable -q --now rureach; for i in $(seq 60); do sleep 1; [ $({COUNT}) -gt 5 ] && break; done; true")
    r.log(state(m).strip())
    old = m.root("systemctl show rureach -p ExecStart --value | grep -o 'argv.*run'").strip()
    r.log("== тот же путь дальше: ветка setup вместо 0.5.0, git и ./deploy/install.sh")
    m.root("cd /opt/rureach && git checkout -q -B main origin/setup && ./deploy/install.sh >/run/i2.log 2>&1; sleep 3")
    r.log(m.root("tail -1 /run/i2.log").strip() + "\n" + state(m).strip())
    r.check("rureach status", m.code("rureach status") == 0)
    checks = int(m.root(COUNT))
    r.log("== откат на v0.5.0 на той же базе и том же конфиге")
    m.root("cd /opt/rureach && git checkout -q -B main v0.5.0 && ./deploy/install.sh >/run/i3.log 2>&1; sleep 3")
    r.log(state(m).strip())
    new = m.root("systemctl show rureach -p ExecStart --value | grep -o 'argv.*run'").strip()
    r.check("юнит снова прежний", old == new, new)
    r.check("rureach status", m.code("rureach status") == 0)
    r.check("история на месте", int(m.root(COUNT)) >= checks > 0, checks)
    warnings = m.root("journalctl -u rureach -o cat | grep -E 'WARNING|ERROR|Traceback|Failed'; true").strip()
    r.check("ошибок в журнале нет", warnings == "", warnings)


COUNT = ("/opt/rureach/.venv/bin/python -c \"import sqlite3; print(sqlite3.connect('file:/var/lib/rureach/state.db?mode=ro', uri=True)"
         ".execute('select count(*) from checks').fetchone()[0])\"")


def update(r: Run, m: Machine, ref: str | None = "setup", command: str = "") -> Term:
    before = m.root(SUMS)
    t = m.term(command or m.get_sh(ref))
    code = t.end(240)
    r.log("----", t.text, "----")
    r.check("код 0", code == 0, code)
    after = m.root(SUMS)
    r.check("config.yaml, .env и база побайтно те же", before == after, f"файлов {len(after.splitlines())}")
    return t


@scenario
def update_main(r):
    m = r.machine("m", "debian-13")
    by_hand(r, m)
    m.root("systemctl enable -q --now rureach; sleep 4; systemctl stop rureach")  # stopped: a working service writes to its database
    r.log("== установка на ветке main (v0.5.0), конфиг правлен руками, служба остановлена")
    where = "cd /opt/rureach && git symbolic-ref -q --short HEAD || echo 'без ветки'; git -C /opt/rureach log -1 --format=%h"
    if BARE:  # a release after 0.5.0 exists only in the stand-in for GitHub, with one more commit on main
        t = update(r, m, None)
        r.check("поставлен выпуск v0.6.0, ветка main", m.root("git -C /opt/rureach describe --tags; " + where).split()[:2] == ["v0.6.0", "main"])
        r.check("git pull работает", m.code("cd /opt/rureach && git pull -q --ff-only") == 0)
        t = update(r, m, None)
        r.check("main новее выпуска: остаётся", "Оставляю как есть" in t.text)
    update(r, m)
    r.log("ветка и коммит:", m.root(where).split())
    m.root("systemctl start rureach; sleep 3")
    sums = m.root("sha256sum /etc/rureach/config.yaml /etc/rureach/.env")
    r.log("== ещё раз при работающей службе")
    pid = m.root("systemctl show rureach -p MainPID --value")
    t = m.term(m.get_sh())
    r.check("код 0, вопросов нет", t.end(240) == 0 and "?" not in t.text.replace("start=", ""))
    r.check("настройки те же, служба перезапущена и работает", sums == m.root("sha256sum /etc/rureach/config.yaml /etc/rureach/.env")
            and m.root("systemctl show rureach -p MainPID --value") != pid and m.code("systemctl is-active -q rureach") == 0)
    r.log("== локальное изменение")
    m.root("cd /opt/rureach && echo моё >> README.md && echo x > notes.txt")
    head = m.root("git -C /opt/rureach rev-parse HEAD; sha256sum /opt/rureach/README.md /opt/rureach/notes.txt")
    refused(r, "в /opt/rureach есть правки", m, m.get_sh(), "есть изменения, сделанные на этом сервере")
    r.check("изменение на месте", head == m.root("git -C /opt/rureach rev-parse HEAD; sha256sum /opt/rureach/README.md /opt/rureach/notes.txt"))
    m.root("cd /opt/rureach && git checkout -q README.md && rm notes.txt && git -c user.name=t -c user.email=t@example.com "
           "commit -q --allow-empty -m mine")
    head = m.root("git -C /opt/rureach rev-parse HEAD")
    t = m.term(m.get_sh())
    r.check("свой коммит: остановка", t.end(240) == 1 and "коммиты, которых нет на GitHub" in t.text and head == m.root("git -C /opt/rureach rev-parse HEAD"))


@scenario
def update_fresh(r):
    m = installed(r, "m", "ubuntu-24.04", sudo=True)
    m.root("systemctl stop rureach")
    r.log("== установка мастером, повтор той же команды от пользователя с sudo")
    update(r, m)
    m.root("systemctl disable -q rureach")
    t = m.term(m.get_sh())
    t.answer("служба не запущена.\\s+Запустить", "", 240)
    r.check("выключенная служба предложена и запущена", t.end() == 0 and m.code("systemctl is-active -q rureach") == 0)


# ---------------------------------------------------------------- what README.md says, command by command
def readme() -> tuple[str, list[str], str]:
    """The install command, the commands of the table and the command for a server without curl, as they are written."""
    text = (REPO / "README.md").read_text(encoding="utf-8")
    (install,) = re.findall(r"^```sh\n(.*)\n```$", text, re.M)
    return install, re.findall(r"^\| `(rureach .+?)` \|", text, re.M), re.search(r"Выполните `(.+?)`", text).group(1)


@scenario
def readme_commands(r):
    install, (status, add, remove, uninstall), get_curl = readme()
    m = r.machine("m")
    m.listen(443)
    m.root("apt-get purge -y -qq curl >/dev/null 2>&1")
    # the only two differences from README until 0.6.0 is out: where get.sh lies and which version it takes
    command = "RUREACH_REF=setup " + re.sub(r"https://\S+/get\.sh", m.source(), install)
    r.log("== команды из README.md:", [install, status, add, remove, uninstall, get_curl])
    t = m.term(command)
    t.end()
    r.check("без curl: текст как в README", "curl: command not found" in t.text and m.code("ls -d /opt/rureach /etc/rureach") != 0, t.text.strip())
    t = m.term(get_curl)
    r.check("curl ставится", t.end(120) == 0, t.exit_code)
    t = m.term(command)
    dialog(r, t)
    r.check("установка", t.end() == 0, t.exit_code)
    m.root(f"for i in $(seq 60); do [ $({COUNT}) -gt 1 ] && break; sleep 1; done")
    t = m.term(status)
    r.check(status, t.end() == 0, t.exit_code)
    r.log(t.text.strip())
    t = m.term(add)
    t.answer("Следить за ним\\? Enter - да, N - нет:", "")
    t.answer("Как называть", "имя")
    r.check(add, t.end() == 0 and "Сервер «имя» добавлен" in t.text, t.exit_code)
    t = m.term(remove)
    r.check(remove, t.end() == 0 and "Сервер «имя» убран" in t.text, t.exit_code)
    m.root("systemctl stop rureach")  # a working service writes to its database
    r.log("== та же команда ещё раз")
    update(r, m, command=command)
    t = m.term(uninstall)
    t.answer("Удалить rureach\\? Enter - нет, Y - да:", "y")
    t.answer("Удалить и настройки", "")
    t.answer("Удалить и историю", "")
    r.check(uninstall + ": программы нет, настройки и история на месте", t.end() == 0 and m.code("test -e /opt/rureach") != 0
            and m.code("test -s /etc/rureach/config.yaml && test -s /etc/rureach/.env && test -s /var/lib/rureach/state.db") == 0)


@scenario
def release_file(r):
    """get.sh as it is attached to a release: the version written in wins over a newer tag, RUREACH_REF over both."""
    def file(tag: str) -> str:
        out = WORK / f"get-{tag}.sh"
        sh("bash", str(REPO / "deploy/release.sh"), "--build", tag, str(out))
        return out.read_text(encoding="utf-8")

    m = r.machine("m", "ubuntu-24.04")
    old, newer = ("v0.5.0", "v0.6.0") if BARE else ("v0.4.3", "v0.5.0")
    m.put("/run/get.sh", file(old))
    t = m.term("bash <(curl -fsSL file:///run/get.sh)")
    code = t.end(240)
    tags = m.root("git ls-remote --tags --refs https://github.com/umbrella-at/rureach.git").split()
    r.check(f"вписан {old}, на GitHub есть {newer}: поставлен {old}", code == 0 and f"refs/tags/{newer}" in tags
            and m.root("git -C /opt/rureach describe --tags").strip() == old, m.root("/opt/rureach/.venv/bin/rureach --version").strip())
    r.log("----", t.text, "----")
    t = m.term("RUREACH_REF=setup bash <(curl -fsSL file:///run/get.sh)")
    t.expect("нажмите Enter:", 240)
    t.ctrl_c()
    t.end()
    same = m.root("git -C /opt/rureach rev-parse HEAD origin/setup").split()
    r.check("RUREACH_REF главнее вписанного тега", len(set(same)) == 1, m.root("/opt/rureach/.venv/bin/rureach --version").strip())


# ---------------------------------------------------------------- 7, 9, 10: commands on an installed machine
@scenario
def commands(r):
    m = r.machine("m", "debian-13")
    by_hand(r, m, "origin/setup")
    m.root("systemctl enable -q --now rureach; sleep 3")
    r.log("== add и remove на конфиге, написанном руками")
    cfg = "/etc/rureach/config.yaml"
    m.root(f"cp -p {cfg} /run/0.yaml")
    t = m.term("rureach add 203.0.113.60:443")
    t.answer("Как называть", "новый")
    r.check("add: код 0", t.end() == 0, t.exit_code)
    r.log("----", t.text, "----")
    r.log(m.root(f"diff /run/0.yaml {cfg}; true").strip())
    r.check("служба работает с новым сервером", m.code("systemctl is-active -q rureach && journalctl -u rureach -o cat | grep -q 'старт: 3 серверов'") == 0)
    t = m.term("rureach remove новый")
    r.check("remove: код 0", t.end() == 0, t.exit_code)
    r.log("----", t.text, "----")
    r.check("файл побайтно прежний", m.code(f"cmp /run/0.yaml {cfg}") == 0)
    r.log("права:", m.root(f"stat -c '%a %U:%G %n' {cfg} {cfg}.*.bak").split("\n")[:2])
    m.term("rureach remove ams-2").end()
    r.log("remove ams-2:", m.root(f"diff /run/0.yaml {cfg}; true").strip())
    t = m.term("rureach remove fra-1")
    r.check("последний сервер не удаляется, код 2", t.end() == 2 and "последний в списке" in t.text, t.text.strip())
    sh("docker", "exec", "-i", m.name, "sh", "-c", f"cat > {cfg}",
       stdin="servers: [{name: a, ip: 203.0.113.50, ports: [443]}]\ndatabase: /var/lib/rureach/state.db\n")
    before = m.root(f"sha256sum {cfg}")
    t = m.term("rureach add 203.0.113.60:443")
    t.answer("Как называть", "b")
    r.check("небезопасное место: код 2, файл не изменён", t.end() == 2 and before == m.root(f"sha256sum {cfg}"), t.exit_code)
    r.log("----", t.text, "----")
    r.check("файлов root у базы", m.root("find /var/lib/rureach -user root | wc -l").strip() == "0")


@scenario
def service_environment(r):
    m = r.machine("m", "ubuntu-22.04")
    by_hand(r, m, "origin/setup")
    m.root("systemctl enable -q --now rureach; sleep 3")
    r.log("==", m.root("systemctl show rureach -p Environment").strip())
    names = m.root("tr '\\0' '\\n' < /proc/$(systemctl show rureach -p MainPID --value)/environ | cut -d= -f1 | grep RUREACH | sort").split()
    r.log("окружение процесса, только имена:", names)
    r.check("служба видит токен: без него run не стартует, а она работает", m.code("systemctl is-active -q rureach") == 0)
    m.root("mv /etc/rureach/.env /etc/rureach/moved.env; mkdir -p /etc/systemd/system/rureach.service.d; systemctl stop rureach; "
           "printf '[Service]\\nEnvironment=RUREACH_ENV=/etc/rureach/moved.env\\n' > /etc/systemd/system/rureach.service.d/e.conf; "
           "systemctl daemon-reload; systemctl start rureach; sleep 3")
    r.log("drop-in:", m.root("systemctl show rureach -p Environment").strip())
    r.check("с drop-in служба работает", m.code("systemctl is-active -q rureach") == 0)
    m.root("rm /etc/systemd/system/rureach.service.d/e.conf; systemctl daemon-reload; systemctl restart rureach; sleep 2")
    r.log("без drop-in и без .env:", m.root("journalctl -u rureach -o cat | grep -m1 'не найден'; systemctl show rureach -p ExecMainStatus", check=False).split("\n")[:2])
    for title, command in (("--env", "rureach --env /etc/rureach/typo.env status"), ("RUREACH_ENV", "rureach status")):
        p = subprocess.run(["docker", "exec", m.name, "bash", "-c", command], capture_output=True, text=True, check=False)
        r.check(f"нет файла, {title}: код 2", p.returncode == 2, p.stderr.strip())
    r.check("быстрая проверка RUREACH_ENV не читает", m.code("rureach check 203.0.113.50:443") == 0)


@scenario
def remove_all(r):
    m = installed(r, "m", "debian-12")
    m.root("echo мой > /etc/rureach/notes.txt; echo мой > /var/lib/rureach/notes.txt; echo мой > /opt/neighbour.txt; "
           "printf '#!/bin/sh\\necho other\\n' > /usr/local/bin/rureach2")
    listing = ("ls -d /etc/systemd/system/rureach.service /usr/local/bin/rureach* /opt/* /etc/rureach /etc/rureach/* /etc/rureach/.env "
               "/var/lib/rureach/* 2>/dev/null; id -un rureach 2>/dev/null; systemctl is-active rureach")
    before = m.root(listing, check=False)
    r.log("== до:", before.split())
    for answers in ([""], ["n"], ["да", ""]):
        t = m.term("rureach uninstall")
        for a in answers:
            t.answer("Удалить rureach\\? Enter - нет, Y - да:", a)
        r.check(f"ответы {answers}: код 1, всё на месте", t.end() == 1 and before == m.root(listing, check=False), t.exit_code)
    t = m.term("rureach uninstall")
    t.answer("Удалить rureach", "y")
    t.answer("Удалить и настройки", "Y")
    t.answer("Удалить и историю", "yes")
    r.check("код 0", t.end() == 0, t.exit_code)
    r.log("----", t.text, "----")
    r.log("после:", m.root(listing, check=False).split())


@scenario
def remove_part(r):
    listing = ("ls -d /etc/systemd/system/rureach.service /usr/local/bin/rureach* /opt/* /etc/rureach /etc/rureach/* /etc/rureach/.env "
               "/var/lib/rureach/* 2>/dev/null; id -un rureach 2>/dev/null; systemctl is-active rureach")
    r.log("== чужая программа /usr/local/bin/rureach, свой коммит и сохранённые настройки")
    m2 = installed(r, "m2", "ubuntu-24.04")
    r.check("подробности ошибки: -v перед командой доходит от root", "Нужны права root" not in m2.root("rureach -v setup", check=False))
    m2.root("git -C /opt/rureach -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m мой")
    t = m2.term("rureach uninstall")
    t.answer("Удалить rureach", "y")
    t.answer("Удалить и настройки", "")
    t.answer("Удалить и историю", "")
    t.answer(r"коммит \w+ мой\s+Удалить /opt/rureach вместе с ними\? Enter - нет, Y - да:", "", 10)
    r.check("код 0, программа оставлена", t.end() == 0 and m2.code("test -d /opt/rureach/.git") == 0, t.exit_code)
    m2.root("git -C /opt/rureach reset -q --hard HEAD~1")
    t = m2.term(m2.get_sh())
    t.answer("служба не запущена.\\s+Запустить", "", 240)
    r.check("поставлено снова", t.end() == 0)
    m2.root("cp /bin/true /usr/local/bin/rureach")
    t = m2.term("/opt/rureach/.venv/bin/rureach uninstall")
    t.answer("Удалить rureach", "y")
    t.answer("Удалить и настройки", "")
    t.answer("Удалить и историю", "")
    r.check("код 0", t.end() == 0, t.exit_code)
    r.log("----", t.text, "----")
    r.log("после:", m2.root(listing, check=False).split())
    r.check("чужая программа не тронута", m2.code("cmp /bin/true /usr/local/bin/rureach") == 0)
    r.log(m2.root("stat -c '%a %U:%G %n' /etc/rureach/.env /etc/rureach/config.yaml").strip())
    m2.root("rm /usr/local/bin/rureach; : > /etc/systemd/system/rureach.service; mkdir -p /opt/.rureach-old/src")  # as after a break
    sums = m2.root("sha256sum /etc/rureach/config.yaml /etc/rureach/.env")
    t = m2.term(m2.get_sh())
    t.answer("служба не запущена.\\s+Запустить", "", 240)
    r.check("новая установка подхватила сохранённые настройки", t.end() == 0 and sums == m2.root("sha256sum /etc/rureach/config.yaml /etc/rureach/.env"))
    r.log(state(m2).strip())


# ---------------------------------------------------------------- running it
def run_one(name: str) -> tuple[bool, str]:
    r = Run(name)
    t0 = time.time()
    try:
        SCENARIOS[name](r)
    except Exception:  # noqa: BLE001 - a scenario that broke is a failed one
        r.log("  FAIL", traceback.format_exc(limit=-3))
        for m in r.machines:  # who answered it on the network, by hardware address: the only trace of a surprise there
            r.log(m.name, m.root("ip -4 -o addr show eth0; ip neigh; ss -tan | head -20", check=False).strip())
        r.log(FAKE, sh("docker", "network", "inspect", NET, "--format", "{{range .Containers}}{{.Name}} {{.IPv4Address}} {{.MacAddress}}; {{end}}"))
    finally:
        for m in r.machines:
            m.stop()
    text = "\n".join(r.lines)
    good = "FAIL" not in text
    return good, f"######## {name}: {'ok' if good else 'FAILED'}, {time.time() - t0:.0f} s\n{text}\n"


def build() -> None:
    def image(base: str, sudo: int) -> None:
        sh("docker", "build", "-q", "--build-arg", f"BASE={base}", "--build-arg", f"SUDO={sudo}", "-t",
           f"rureach-e2e:{base.replace(':', '-')}-{sudo}", str(HERE))

    with ThreadPoolExecutor(5) as pool:
        for f in [pool.submit(image, s.replace("-", ":"), n) for s in SYSTEMS for n in (0, 1)] + [pool.submit(image, "ubuntu:20.04", 0)]:
            f.result()


def main(args: list[str]) -> int:
    global BARE
    if args == ["build"]:
        build()
        return 0
    if args[:1] == ["--bare"]:
        BARE, args = Path(args[1]).resolve(), args[2:]
    if not sh("docker", "ps", "-q", "-f", f"name={FAKE}").strip():
        start_fake(WORK)
        time.sleep(1)
    names = [n for n in SCENARIOS if not args or any(re.fullmatch(a, n) for a in args)]
    good = True
    with ThreadPoolExecutor(6) as pool:
        for ok, text in pool.map(run_one, names):
            print(text, flush=True)
            good = good and ok
    print("scenarios:", len(names), "all ok" if good else "SOME FAILED")
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
