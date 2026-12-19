# rureach

[![Tests](https://img.shields.io/github/actions/workflow/status/umbrella-at/rureach/tests.yml?branch=main&label=tests)](https://github.com/umbrella-at/rureach/actions/workflows/tests.yml)
[![PyPI](https://img.shields.io/pypi/v/rureach)](https://pypi.org/project/rureach/)
[![License](https://img.shields.io/github/license/umbrella-at/rureach)](LICENSE)

[English](README.md) · Русский

Проверяет, доступны ли серверы из России, и присылает уведомления в Telegram. Различает три случая:

- **блокировка ТСПУ**: из РФ не подключается, из других стран подключается;
- **блокировка у части сетей**: из одних российских сетей проходит, из других нет;
- **падение**: не подключается ниоткуда.

## Быстрая проверка

Одной строкой, без установки, конфига, БД, Telegram и root (нужен [uv](https://docs.astral.sh/uv/) или [pipx](https://pipx.pypa.io/)):

```sh
uvx rureach check 203.0.113.10:443
pipx run rureach check 203.0.113.10:443
```

Адрес уходит на check-host.net и в Globalping, подробности в разделе [Приватность](#приватность).

Вместо `203.0.113.10:443` подставьте IP и порт своего сервера. До 10 целей за раз, в виде `IPv4:порт` или `[IPv6]:порт`. Имена хостов не принимаются: rureach не обращается к DNS. Вердикт тот же, что у монитора: узлы check-host в РФ и контрольные в DE и NL, пробники Globalping в РФ, DE и NL (5 тестов на цель). `GLOBALPING_TOKEN` берётся из окружения, если задан, иначе Globalping используется без токена (250 тестов в час на IP-адрес). Файл с токеном читается, только если указан явно: `rureach --env ФАЙЛ check 203.0.113.10:443`, и тогда токен из него главнее окружения; `RUREACH_ENV` и `.env` по умолчанию не читаются, поэтому быстрая проверка через обёртку на сервере не тратит токен монитора. Команда не читает `config.yaml` и ничего не пишет на диск.

IPv6: check-host не проверяет TCP по IPv6, поэтому цель `[IPv6]:порт` проверяет только Globalping, у которого поддержка IPv6 экспериментальная. Если у Globalping в РФ нет пробников с IPv6, итог `UNKNOWN` и код выхода 3.

```
адрес                  класс       источники
203.0.113.10:443       OK          check-host OK (РФ 5/5 успешно); Globalping OK (РФ 3/3 успешно)

ссылки на отчёты и замеры:
  203.0.113.10:443       check-host https://check-host.net/check-report/<id>
  203.0.113.10:443       Globalping https://globalping.io/?measurement=<id>

проверено целей: 1, тестов Globalping списано: 5
```

| код выхода | значение |
|---|---|
| 0 | все цели `OK` |
| 1 | хотя бы одна `BLOCKED_RU`, `SPLIT_RU`, `PARTIAL_RU` или `DOWN` |
| 2 | ошибка аргументов: не IP-адрес, нет порта, порт вне 1-65535, больше 10 целей |
| 3 | хотя бы одна `UNKNOWN` и ни одной из классов кода 1: источники не дали данных (обычно лимит запросов), повторите позже |

Классы описаны в разделе [Классы состояния](#классы-состояния).

Монитор работает как долгоживущий systemd-сервис на сервере вне России. Проверка означает TCP-подключение к `ip:порт` с узлов в РФ и с контрольных узлов в других странах. Узлы предоставляют два публичных сервиса:

| источник | узлы | ключ |
|---|---|---|
| [check-host.net](https://check-host.net) | все узлы check-host в РФ (в декабре 2026 их 5, в Москве и Санкт-Петербурге) и по одному контрольному на страну из `control_nodes` (по умолчанию DE, NL) | не нужен |
| [Globalping](https://globalping.io) | около 170 пробников в РФ, в том числе домашние сети Ростелекома, МТС, ЭР-Телекома, Билайна. На проверку берутся 2 домашних и 1 дата-центровый пробник в РФ и по одному в DE и NL | токен по желанию |

Собственного агента внутри РФ нет: только check-host.net и Globalping.

Стек: Python 3.11+, httpx (async), SQLite, YAML-конфиг, секреты в `.env`. Telegram используется только через Bot API `sendMessage`. Сообщения в Telegram и вывод CLI на русском.

- [Быстрая проверка](#быстрая-проверка)
- [Классы состояния](#классы-состояния)
- [Источники и их лимиты](#источники-и-их-лимиты)
- [Приватность](#приватность)
- [Попробовать: одна проверка без Telegram](#попробовать-одна-проверка-без-telegram)
- [Сервер: служба systemd](#сервер-служба-systemd)
- [Бот Telegram и chat_id](#бот-telegram-и-chat_id)
- [Конфиг](#конфиг)
- [CLI](#cli)
- [Чего монитор не делает](#чего-монитор-не-делает)
- [Разработка](#разработка)

## Классы состояния

Сначала каждый источник классифицирует каждую пару сервер+порт:

| класс | условие (по одному источнику) |
|---|---|
| `OK` | все РФ-узлы подключились |
| `BLOCKED_RU` | все РФ-узлы с ошибкой, хотя бы один контрольный успешно. Timeout и refused из РФ считаются одинаково: ТСПУ может и дропать SYN, и отвечать RST |
| `PARTIAL_RU` | часть РФ-узлов с ошибкой, контрольные успешно |
| `DOWN` | все контрольные узлы с ошибкой |
| `UNKNOWN` | не хватило данных: источник недоступен, РФ-узлов с результатом меньше `min_ru_nodes` / `min_ru_probes`, нет ни одного контрольного с результатом |

Как читаются результаты узлов:

- check-host: узел, не приславший результат за 30 с, для РФ считается ошибкой, а для контрольных отсутствием данных, иначе зависание check-host выглядело бы как `DOWN`. Если молчат **все** РФ-узлы и ни один не прислал настоящую ошибку соединения, результат `UNKNOWN`.
- Globalping: `finished` с 0 ответов считается неуспехом (RST и дроп SYN там выглядят одинаково). `offline`, `failed` и `in-progress` на дедлайне 30 с исключаются. Для IP-цели `failed` появлялся только при сбое самого пробника до соединения, поэтому против сервера не засчитывается.
- По типу ошибки ТСПУ от закрытого порта не отличить: провайдер узла может сам дропать RST. Класс даёт только сравнение РФ-узлов с контрольными.

### Сведение двух источников

`classifier.combine` сводит классы любого числа источников:

1. `UNKNOWN`-источники не участвуют. Нет ни одного известного: `UNKNOWN`.
2. Все известные `DOWN`: **`DOWN`**.
3. Если источник сказал `DOWN`, а у другого контрольные проходят, первый отбрасывается: его контрольные противоречат остальным.
4. Среди оставшихся:

| check-host \ Globalping | OK | BLOCKED_RU | PARTIAL_RU | UNKNOWN | DOWN |
|---|---|---|---|---|---|
| **OK** | OK | SPLIT_RU | PARTIAL_RU | OK | OK |
| **BLOCKED_RU** | SPLIT_RU | BLOCKED_RU (2 ист.) | SPLIT_RU | BLOCKED_RU (1 ист.) | BLOCKED_RU (1 ист.) |
| **PARTIAL_RU** | OK | SPLIT_RU | PARTIAL_RU | PARTIAL_RU | PARTIAL_RU |
| **UNKNOWN** | OK | BLOCKED_RU (1 ист.) | PARTIAL_RU | UNKNOWN | DOWN |
| **DOWN** | OK | BLOCKED_RU (1 ист.) | PARTIAL_RU | DOWN | DOWN |

`SPLIT_RU` означает «блокировка у части сетей»: один источник видит полную блокировку, а у другого часть РФ-узлов проходит. `PARTIAL_RU` от check-host при `OK` от Globalping даёт `OK`: сбой одного узла check-host при рабочих пробниках Globalping не считается проблемой.

**Состояние сервера** определяется худшим из его портов: `DOWN > BLOCKED_RU > SPLIT_RU > PARTIAL_RU > OK`. Если по какому-то порту нет данных, сервер не может считаться `OK`: итог будет `UNKNOWN`, если только другой порт уже не `DOWN` или `BLOCKED_RU`.

### Подтверждение и уведомления

- Состояние меняется, только когда новое значение пришло `confirm_count` раз подряд (по умолчанию 2). `UNKNOWN` не подтверждает кандидата и не сбрасывает его.
- Первый не-OK результат не ждёт следующего интервала: через 60 с идёт повторная проверка, всего не больше `max_quick_retries` раз.
- Тревога приходит одна, когда сервер `alert_raise_minutes` минут подряд не в `OK` (по умолчанию 20). Отбой с временем простоя приходит после `alert_clear_minutes` минут подряд в `OK` (по умолчанию 30). Смена `PARTIAL_RU`, `SPLIT_RU` и `BLOCKED_RU` внутри активной тревоги отдельных сообщений не даёт. Отсчёты хранятся в БД и переживают перезапуск.
- Если Telegram не принял сообщение, тревога не считается отправленной, и следующая проверка отправит её снова.
- Если check-host недоступен дольше 30 минут, приходит одно уведомление, а когда он оживает, ещё одно.
- Ежедневная сводка в `daily_summary_time` заодно показывает, что монитор жив. В ней есть счётчик проверок check-host с проблемой за сутки по каждому серверу.

Пример тревоги (сообщения уходят с `parse_mode=HTML`, здесь без разметки):

```
🔴 Блокировка из РФ: fra-1
подтверждено 2 источниками
203.0.113.10 · web, de
с 25.09 17:42

Порты:
🔴 443/tcp: BLOCKED_RU (check-host: BLOCKED_RU, Globalping: BLOCKED_RU)
🟢 22/tcp: OK (check-host: OK)

check-host (443/tcp): BLOCKED_RU
  ✗ ru1 · Moscow · AS14576: Connection timed out
  ✗ ru2 · Moscow · AS208626: Connection refused
  ✗ ru3 · Saint Petersburg · AS207713: Connection refused
  ✗ ru4 · Saint Petersburg · AS203273: Connection timed out
  ✗ ru5 · Moscow · AS203273: Connection timed out
  ✓ [DE] de1 · Nuremberg · AS24940: 21 мс
  ✓ [NL] nl1 · Amsterdam · AS14576: 3 мс
  🔗 отчёт: https://check-host.net/check-report/...

Globalping (443/tcp): BLOCKED_RU
  ✗ Moscow · Yandex.Cloud · AS200350: нет ответа (0/3)
  ✗ Moscow · Timeweb · AS9123: нет ответа (0/3)
  ✗ Saint Petersburg · Selectel · AS49505: нет ответа (0/3)
  ✓ [DE] Falkenstein · Hetzner Online · AS24940: 7.8 мс
  ✓ [NL] Amsterdam · DELUXHOST · AS214677: 11.2 мс
  🔗 замер: https://globalping.io/?measurement=...
```

Остальные сообщения начинаются со строк `🟠 Блокировка у части сетей РФ` (со списками сетей, откуда проходит и откуда нет), `🟡 Частичная недоступность из РФ`, `⚫ Сервер недоступен` и `🟢 Восстановлен` (с временем простоя). Время показывается в таймзоне из `daily_summary_time` (по умолчанию Europe/Moscow).

## Источники и их лимиты

Оба сервиса видят проверяемые адреса и порты и хранят результаты: см. [Приватность](#приватность).

### check-host.net

- API: https://check-host.net/about/api. Ключ и регистрация не нужны. Лимиты и условия использования API сайт не публикует (проверено в декабре 2026; контакты: https://check-host.net/contacts).
- На практике лимит жёсткий и приходит как HTTP 200 с телом `{"error":"limit_exceeded"}`, а не как 429: с общего адреса после 2-3 запросов `check-tcp` подряд `limit_exceeded` приходил примерно минуту.
- Список узлов монитор берёт у check-host (`/nodes/hosts`) при старте и раз в `checkhost.nodes_refresh_hours` часов (по умолчанию 24). Страна без узлов контрольного узла не даёт, в лог уходит предупреждение. В декабре 2026 у check-host не было узлов в FI, поэтому по умолчанию контрольные страны DE и NL.
- Значения по умолчанию рассчитаны на это: не меньше 3 с между любыми двумя запросами (`min_request_gap_seconds`), не больше 2 проверок одновременно (`max_concurrent`), экспоненциальная пауза на `limit_exceeded`, 429, 5xx и таймауты, каждый сервер раз в 10 минут (`interval_minutes`). Одна проверка: один запрос `check-tcp` и несколько опросов `check-result`.
- Если check-host недоступен дольше `fallback_after_minutes`, основным источником становится Globalping (`fallback`).

### Globalping

- API: https://globalping.io/docs/api.globalping.io, лимиты в спецификации API (https://api.globalping.io/v1/spec.yaml) и в https://github.com/jsdelivr/globalping#limits. Условия использования: https://globalping.io/terms/terms-of-use (действуют с 6 ноября 2026). Мониторинг собственной инфраструктуры назван в них разрешённым использованием; обходить лимиты дополнительными аккаунтами или адресами запрещено.
- Без токена: 250 тестов в час на IP-адрес. С бесплатным токеном: 500 тестов в час. Один пробник в замере равен одному тесту, поэтому одна проверка здесь стоит 5 тестов (3 в РФ, DE, NL). Результат замера можно опрашивать не чаще двух раз в секунду, монитор опрашивает раз в секунду.
- Токен необязателен: создаётся на https://dash.globalping.io/tokens, кладётся в `.env` как `GLOBALPING_TOKEN`, отправляется как `Authorization: Bearer`.
- **Данные замеров публичны.** По условиям использования цель и результаты замера видит любой, у кого есть id замера; по спецификации API замеры обычно хранятся до шести месяцев.

#### Бюджет

Монитор ведёт свой скользящий часовой счётчик тестов Globalping в SQLite. `budget_per_hour: auto` означает половину бесплатного лимита: 125 тестов в час без токена, 250 с токеном. Каждый приоритет может тратить бюджет до своей доли:

```
baseline  до 50%   <- отключается первым
fallback  до 85%
confirm   до 100%  <- резервируется до последнего
```

На 429 источник выдерживает паузу по `Retry-After` / `X-RateLimit-Reset` и возвращает `UNKNOWN` без тревоги. `rureach budget` показывает расход и текущий лимит API (`GET /v1/limits`).

#### Когда запускается Globalping

| режим | когда | порты | приоритет |
|---|---|---|---|
| `confirm_on_alert` | check-host дал результат, отличный от подтверждённого состояния, или у сервера есть неподтверждённый кандидат | порты, где check-host не-OK, и порты, которые были не-OK (проверка восстановления) | `confirm` |
| `baseline` | фоном раз в `baseline_interval_minutes`, размазано по интервалу | только `primary` | `baseline` |
| `fallback` | check-host недоступен дольше `fallback_after_minutes` | все, интервал увеличивается, чтобы уложиться в бюджет | `fallback` |

Так, пока блокировка подтверждена и check-host продолжает её показывать, Globalping не тратится. Исключение составляет `SPLIT_RU`: check-host его не видит, поэтому восстановление без Globalping не засчитывается.

Повторная проверка в пределах `reuse_window_minutes` идёт с теми же пробниками: в `locations` передаётся id предыдущего замера. Если API ответил 422 (замер устарел), берутся новые пробники. Без тега `eyeball-network` Globalping раз за разом отдавал одни и те же три дата-центра в РФ, поэтому РФ-пробники запрашиваются как 2 домашних (`ru_eyeball_probes`) и 1 дата-центровый; если домашних нет (422 `no_probes_found`), берутся любые 3 в РФ.

#### Сломанные пробники

В ноябре 2026 один дата-центровый пробник в Москве перестал доставать почти до всех зарубежных серверов, хотя другие РФ-пробники до них доставали; монитор держал его во всех повторах и прислал ложную тревогу `PARTIAL_RU`. Если задан `globalping.canaries`, РФ-пробник без соединения с сервером проверяется повтором того же замера на контрольных целях:

1. Зарубежные контрольные цели (`canaries`) по очереди. Достаёт до них: неуспех про сам сервер, он остаётся. Не достаёт хотя бы до одной: дальше по типу сети.
2. Пробник дата-центра (тег `datacenter-network`) сломан и исключается из подсчёта, как `offline`.
3. Абонентский пробник проверяется на российских целях (`ru_canaries`, крупные российские сайты). Не достаёт ни до одной: связи нет вообще, исключается. Достаёт хотя бы до одной: сеть пропускает только список российских сайтов, неуспех остаётся, и в сообщении стоит пометка об этом.

Цель учитывается, только если до неё дошёл хотя бы один РФ-пробник: заблокированная или упавшая цель ничего не доказывает и пропускается. Абонентский пробник без `ru_canaries` не исключается никогда. Пробник без результата на контрольной цели не исключается. Каждая контрольная цель стоит до 5 тестов и только когда у Globalping есть неуспех из РФ. Пусто в `canaries`: отсев выключен.

## Приватность

- Адрес и порт каждого сервера из конфига и каждой цели `rureach check` уходят на check-host.net и в Globalping: проверку выполняют их узлы.
- Оба сервиса хранят результаты, и открыть их может любой, у кого есть id или ссылка. Отчёт check-host (`https://check-host.net/check-report/<id>`) и замер Globalping (`https://globalping.io/?measurement=<id>` или `https://api.globalping.io/v1/measurements/<id>`) показывают адрес и порт цели и результат каждого узла. По условиям Globalping данные замеров публичны, замеры обычно хранятся до шести месяцев. Сколько хранит отчёты check-host.net, он не публикует.
- Тревоги в Telegram заканчиваются этими ссылками (`🔗 отчёт` для check-host, `🔗 замер` для Globalping), а в тексте тревоги есть и сам адрес сервера. Любой, кто читает чат или получил пересланную тревогу, может открыть замеры. `rureach check` тоже печатает ссылки, а таблица `checks` в БД хранит ссылки и id замеров Globalping.
- Больше ничего не уходит: Telegram получает текст тревоги, необязательный `HEARTBEAT_URL` получает GET-запрос без данных.
- Не вносите в конфиг сервер, если его адрес не должны знать эти сервисы или читатели чата.

## Попробовать: одна проверка без Telegram

`rureach --once` один раз проверяет все пары сервер+порт из конфига, печатает класс по каждой и выходит. Бот Telegram и `.env` не нужны, БД не создаётся. Каждая пара стоит 5 тестов Globalping (больше, если заданы `canaries`) и занимает примерно 10-30 секунд.

Нужны git и [uv](https://docs.astral.sh/uv/); подходящий Python uv ставит сам. На Debian или Ubuntu:

```sh
sudo apt install -y git curl
curl -LsSf https://astral.sh/uv/install.sh | sh
source $HOME/.local/bin/env
```

Затем:

```sh
git clone https://github.com/umbrella-at/rureach.git
cd rureach
uv sync --locked --no-dev
cp config.example.yaml config.yaml
```

Замените примеры серверов в конце `config.yaml` своими (имя, IPv4-адрес, порты), затем:

```sh
.venv/bin/rureach --once
```

Вывод:

```
сервер           адрес                  класс       источники
fra-1            203.0.113.10:443       BLOCKED_RU  check-host BLOCKED_RU (РФ 0/5, контрольные 2/2); Globalping BLOCKED_RU (РФ 0/3, контрольные 2/2)
ams-2            198.51.100.20:443      OK          check-host OK (РФ 5/5 успешно); Globalping OK (РФ 3/3 успешно)

проверено пар сервер+порт: 2, тестов Globalping списано: 10
```

Код выхода 0, если проход завершился, независимо от классов, и 2 при ошибке конфига. Предупреждения (например, `limit_exceeded` от check-host) идут в stderr; `-v` показывает полный лог.

## Сервер: служба systemd

Debian 12+ или Ubuntu 22.04+. uv ставится в `/usr/local/bin`, чтобы его находил root:

```sh
sudo apt install -y git curl
curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_UNMANAGED_INSTALL=/usr/local/bin sh
sudo git clone https://github.com/umbrella-at/rureach.git /opt/rureach
cd /opt/rureach
sudo ./deploy/install.sh
```

`deploy/install.sh` создаёт системного пользователя `rureach`, venv в `/opt/rureach/.venv` (`uv sync --locked`; если uv придётся скачать Python, он останется в `/opt/rureach/.python`), `/etc/rureach/config.yaml` и `.env` из примеров (только если их ещё нет, с правами `640 root:rureach`), каталог БД `/var/lib/rureach`, systemd unit и обёртку `/usr/local/bin/rureach` для ручных команд. Сервис он не запускает. Дальше:

```sh
sudo nano /etc/rureach/config.yaml
sudo nano /etc/rureach/.env
sudo rureach --once
sudo rureach test-alert
sudo systemctl enable --now rureach
journalctl -u rureach -f
```

Ручные команды идут через обёртку: `sudo rureach status`, `sudo rureach check ИМЯ`, `sudo rureach --once`. Она запускает rureach от пользователя `rureach` и задаёт в окружении `RUREACH_CONFIG=/etc/rureach/config.yaml` и `RUREACH_ENV=/etc/rureach/.env`, поэтому `-c` и `--env` в командной строке по-прежнему главнее (файл должен быть доступен на чтение пользователю `rureach`). Пользователь важен: если базу откроет root, SQLite может оставить в `/var/lib/rureach` файлы `-wal` и `-shm` с владельцем root, и сервис больше не сможет в неё писать. Поэтому rureach отказывает root (код 2) в любой команде, которая открывает базу в каталоге или файл базы другого пользователя: запускайте через обёртку или от этого пользователя. Команды, которые базу не открывают (быстрая проверка, `--once`, `--help`, `--version`), это не затрагивает. Один монитор на базу: `run` держит блокировку на `state.db.lock` рядом с базой, пока работает, поэтому второй `rureach run` с той же базой, каким бы путём он ни был запущен (обёртка, бинарник из venv, старая инструкция), завершается с кодом 2 до любых запросов: «монитор с этой базой уже работает (служба rureach?)». Блокировка уходит вместе с процессом, в том числе после `kill -9`. Быстрая проверка `sudo rureach check IP:порт` не читает `/etc/rureach/.env` и не тратит токен Globalping монитора. Чужой `/usr/local/bin/rureach`, созданный не install.sh, он не перезаписывает. Обновление: `cd /opt/rureach && sudo git pull && sudo ./deploy/install.sh` (перезапустит сервис). Логи пишутся в stderr, под systemd в journald.

`deploy/rureach.service`:

```ini
[Unit]
Description=rureach: server availability from Russia
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=rureach
Group=rureach
WorkingDirectory=/opt/rureach
ExecStart=/opt/rureach/.venv/bin/rureach -c /etc/rureach/config.yaml --env /etc/rureach/.env run
Restart=always
RestartSec=10
StateDirectory=rureach
SyslogIdentifier=rureach
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=/var/lib/rureach

[Install]
WantedBy=multi-user.target
```

Не ставьте монитор на проверяемые серверы: если он стоит на одном из них, о собственном `DOWN` этого сервера сообщить будет некому. На случай, если остановится сам монитор, задайте `HEARTBEAT_URL` в `.env` (например, [healthchecks.io](https://healthchecks.io)): сервис запрашивает его каждые `heartbeat_interval_minutes`, пока проверки завершаются, и сервис heartbeat пришлёт тревогу, когда запросы прекратятся.

## Бот Telegram и chat_id

1. В Telegram откройте [@BotFather](https://t.me/BotFather), отправьте `/newbot` и ответьте на вопросы. В ответе будет токен: положите его в `.env` как `TELEGRAM_BOT_TOKEN`.
2. Добавьте бота в группу, куда должны приходить уведомления, и отправьте там `/start@<имя бота>` (по умолчанию бот в группе видит только команды). Для личного чата откройте бота и нажмите Start.
3. Откройте в браузере `https://api.telegram.org/bot<ТОКЕН>/getUpdates`. `chat.id` в ответе и есть `TELEGRAM_CHAT_ID`: у групп отрицательный, у супергрупп начинается с `-100`.
4. Проверьте командой `rureach test-alert` (см. выше).

## Конфиг

Полный пример с комментариями лежит в [`config.example.yaml`](config.example.yaml). Секреты только в `.env` ([`.env.example`](.env.example)): `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` и необязательные `GLOBALPING_TOKEN` и `HEARTBEAT_URL`. Основное:

```yaml
interval_minutes: 10
confirm_count: 2
alert_raise_minutes: 20
alert_clear_minutes: 30
daily_summary_time: "10:00 Europe/Moscow"
ru_nodes: auto                # или явный список узлов check-host
control_nodes: [de, nl]       # коды стран или id узлов
globalping:
  confirm_on_alert: true
  baseline_interval_minutes: 60
  fallback: true
  budget_per_hour: auto
  control_countries: [DE, NL]
  canaries: []                # зарубежные контрольные цели "ip:порт" для отсева сломанных пробников, пусто = выкл
  ru_canaries: []             # российские цели "ip:порт", открытые в сетях со списком разрешённых сайтов
servers:
  - name: fra-1
    ip: 203.0.113.10
    tags: [web, de]
    checks:
      - {proto: tcp, port: 443, primary: true}
      - {proto: tcp, port: 22}
  - name: ams-2                # короткая форма, только tcp
    ip: 198.51.100.20
    ports: [443, 80]
    primary: 443               # без primary основным считается первый порт
```

Неизвестные ключи, повторяющиеся порты и повторяющиеся имена серверов считаются ошибкой конфига, как и имя сервера с `.`, `:`, `[`, `]` или пробелом: `rureach check` принял бы его за адрес. История хранится `history_days` (30) дней; более старые проверки удаляются при старте, и в журнале видно, сколько и до какой даты.

## CLI

```
rureach [-c config.yaml] [--env .env] [--dry-run] [-v] <команда>
rureach [-c config.yaml] [--env .env] --once

  --once                                один проход по всем серверам и портам, печатает класс и выходит
                                        (без Telegram и без БД)
  run                                   основной цикл; один на базу (блокировка на <база>.lock)
  check IP:порт [IP:порт ...] [--source checkhost|globalping|all]
                                        быстрая проверка до 10 адресов (IPv4:порт, [IPv6]:порт) без конфига
                                        и БД, .env только при явном --env; по умолчанию оба источника; коды
                                        выхода в «Быстрой проверке»
  check <имя> [--port N ...] [--source checkhost|globalping|all]
                                        сервер из конфига с таблицей по узлам, по умолчанию только check-host,
                                        без уведомлений и без записи состояния (тесты Globalping списываются
                                        из бюджета как manual); те же коды выхода
  status                                состояние всех серверов из БД + последний результат Globalping
  budget [--local]                      тесты Globalping за последний час, что отключено; + /v1/limits
  test-alert                            тестовое сообщение в Telegram
  --dry-run                             уведомления печатаются в stdout вместо Telegram
```

Переменные окружения: `RUREACH_CONFIG` задаёт значение `-c` по умолчанию (иначе `config.yaml`), `RUREACH_ENV` значение `--env` по умолчанию (иначе `.env`). Правило для `--env` одно во всех режимах: значения из файла, указанного флагом `--env`, главнее переменных, уже заданных в окружении; без флага (значение по умолчанию из `RUREACH_ENV` или `.env`) главнее окружение, а файл только дополняет то, чего в нём нет. Быстрая проверка `check IP:порт` не использует ни одну из этих переменных: `GLOBALPING_TOKEN` она берёт из окружения или из файла, указанного явным `--env`. Служба получает переменные только из файла: юнит передаёт `--env /etc/rureach/.env` и не задаёт `Environment=` и `EnvironmentFile=`.

Таблицы SQLite: `checks` (каждая проверка с сырыми результатами узлов), `state` (подтверждённое состояние, кандидат, начало простоя, классы портов), `gp_spend` (тесты Globalping для бюджета), `meta` (кэш узлов check-host и его доступность, отсчёты тревог).

## Чего монитор не делает

- Проверяет только, что TCP-соединение устанавливается. Что происходит после рукопожатия, он не видит: фильтрация трафика внутри установленного соединения не обнаруживается. Проверок UDP, ICMP и HTTP нет.
- Своих пробников и агентов в РФ нет: результат зависит от узлов check-host.net и Globalping, их доступности и лимитов.
- Ничего не меняет на проверяемых серверах и не заходит на них.
- Отправляет данные только на check-host.net, api.globalping.io, api.telegram.org и необязательный `HEARTBEAT_URL`.
- Проверены только IPv4-цели.
- Нет веб-интерфейса и многопользовательского режима: один конфиг, один чат Telegram.

## Разработка

```sh
uv sync --locked
uv run pytest
uv run ruff check
```

Тестам сеть не нужна: HTTP идёт через [respx](https://lundberg.github.io/respx/) или фейковые источники, а любое TCP-подключение из теста падает. Ответы check-host и Globalping в `tests/fixtures` сняты с живых API в сентябре-ноябре 2026 (`real_*`), адреса, id замеров и теги владельцев пробников в них заменены, а ссылки на отчёты и замеры переведены на зарезервированный домен `.invalid`; остальные собраны из них и помечены полем `_note`. Новые сырые ответы снимает `research/probe_apis.py`.

```
src/rureach/
  cli.py            команды, --once, быстрая проверка
  config.py         config.yaml + .env
  models.py         Status, NodeResult, SourceResult
  classifier.py     классы по источнику, combine(), худший из портов
  statemachine.py   подтверждение, отсчёты тревог, время простоя
  monitor.py        расписание, confirm/baseline/fallback, уведомления, сводка
  budget.py         бюджет Globalping по приоритетам
  storage.py        SQLite
  messages.py       тексты Telegram
  notify.py         sendMessage / stdout
  sources/          check-host.net, Globalping
```

## Лицензия

MIT, см. [LICENSE](LICENSE).
