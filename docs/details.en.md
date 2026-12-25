# rureach: details

[![Tests](https://img.shields.io/github/actions/workflow/status/umbrella-at/rureach/tests.yml?branch=main&label=tests)](https://github.com/umbrella-at/rureach/actions/workflows/tests.yml)
[![PyPI](https://img.shields.io/pypi/v/rureach)](https://pypi.org/project/rureach/)
[![License](https://img.shields.io/github/license/umbrella-at/rureach)](../LICENSE)

[Русский](details.md) · English

The technical part: how rureach tells a block from an outage, every setting, installation by hand, limits, development. To install rureach and get messages the [README](../README.en.md) is enough.

## Contents

- [Quick check](#quick-check)
- [How it works](#how-it-works)
- [How it differs from Uptime Kuma](#how-it-differs-from-uptime-kuma)
- [State classes](#state-classes)
- [Sources and their limits](#sources-and-their-limits)
- [Privacy](#privacy)
- [Try it: one pass without Telegram](#try-it-one-pass-without-telegram)
- [Server: systemd service](#server-systemd-service): [the install command](#the-install-command), [installation by hand](#installation-by-hand)
- [Telegram bot and chat id](#telegram-bot-and-chat-id)
- [Configuration](#configuration)
- [CLI](#cli)
- [What the monitor does not do](#what-the-monitor-does-not-do)
- [Development](#development): [making a release](#making-a-release)
- [License](#license)

## Quick check

Without installation, config, database, Telegram or root, with [uv](https://docs.astral.sh/uv/) or [pipx](https://pipx.pypa.io/). Either of the two commands is enough, any computer will do, and `uvx` needs no Python installed:

```sh
uvx rureach@latest check 203.0.113.10:443
```

```sh
pipx run rureach check 203.0.113.10:443
```

Put the IP and port of your server there. It usually takes less than a minute. The answer for a blocked server (address, class, sources; РФ is Russia, контрольные are control nodes in other countries):

```
адрес                  класс       источники
203.0.113.10:443       BLOCKED_RU  check-host BLOCKED_RU (РФ 0/5, контрольные 2/2); Globalping BLOCKED_RU (РФ 0/3, контрольные 2/2)
```

Up to 10 targets at a time, as `IPv4:port` or `[IPv6]:port`. `check` refuses host names: it checks an address, not a name. The verdict is the monitor's: check-host nodes in Russia and control nodes in DE and NL, Globalping probes in Russia, DE and NL (5 tests per target). The command reads no `config.yaml` and writes nothing to disk. The whole answer when everything connects:

```
адрес                  класс       источники
203.0.113.10:443       OK          check-host OK (РФ 5/5 успешно); Globalping OK (РФ 3/3 успешно)

ссылки на отчёты и замеры:
  203.0.113.10:443       check-host https://check-host.net/check-report/<id>
  203.0.113.10:443       Globalping https://globalping.io/?measurement=<id>

проверено целей: 1, тестов Globalping списано: 5
```

| exit code | meaning |
|---|---|
| 0 | every target is `OK` |
| 1 | at least one `BLOCKED_RU`, `SPLIT_RU`, `PARTIAL_RU` or `DOWN` |
| 2 | wrong arguments: not an IP address, no port, a port outside 1-65535, more than 10 targets |
| 3 | at least one `UNKNOWN` and none of the classes of code 1: the sources gave no data (usually a rate limit), repeat later |

Token: `GLOBALPING_TOKEN` is taken from the environment if it is set, otherwise Globalping is used without a token (250 tests per hour per IP address). A file with the token is read only when it is named explicitly: `rureach --env FILE check 203.0.113.10:443`, and then its token wins over the environment; `RUREACH_ENV` and the default `.env` are not read, so a quick check through the server wrapper does not spend the monitor's token.

The address goes to check-host.net and Globalping, where anyone with the link can open the results: [Privacy](#privacy).

IPv6: check-host does not check TCP over IPv6, so an `[IPv6]:port` target is checked by Globalping alone, where IPv6 support is experimental. If Globalping has no probes with IPv6 in Russia, the result is `UNKNOWN` and the exit code 3.

## How it works

The monitor runs as a long-lived systemd service on a server outside Russia. A check is a TCP connection to `ip:port` from nodes in Russia and from control nodes in other countries. The nodes belong to two public services:

| source | nodes | key |
|---|---|---|
| [check-host.net](https://check-host.net) | every check-host node in Russia (5 in December 2026, in Moscow and Saint Petersburg) and one control node per country from `control_nodes` (default DE, NL) | not needed |
| [Globalping](https://globalping.io) | about 180 probes in Russia, 30 of them with the home-network tag `eyeball-network` (December 2026). A check takes 2 with this tag and 1 datacenter probe in Russia, and 1 probe each in DE and NL | optional token |

The tag `eyeball-network` does not guarantee a home network: over 34 days of my measurements about a third of the results with it came from networks of hosting providers.

There is no own agent inside Russia: only check-host.net and Globalping. Filtering in operator networks is done by TSPU equipment, but rureach does not determine the cause: it only sees where a connection is possible from and where it is not.

Stack: Python 3.11+, httpx (async), SQLite, YAML config, secrets in `.env`. Telegram is used only through the Bot API: the monitor calls `sendMessage`, the setup dialog also `getMe`, `getWebhookInfo` and `getUpdates`, to check the token, to see that no other program reads the bot, and to find the chat. Telegram messages and the CLI output are in Russian.

## How it differs from Uptime Kuma

[Uptime Kuma](https://github.com/louislam/uptime-kuma) is general monitoring. It has what rureach does not: a [web interface](https://github.com/louislam/uptime-kuma/blob/2.5.13/README.md#L27), [HTTP and DNS checks](https://github.com/louislam/uptime-kuma/blob/2.5.13/src/pages/EditMonitor.vue#L40-L44), [more than a hundred notification channels](https://github.com/louislam/uptime-kuma/tree/2.5.13/server/notification-providers), [status pages](https://github.com/louislam/uptime-kuma/blob/2.5.13/server/routers/status-page-router.js#L16).

It can check from Russia too, with its Globalping monitor: a [TCP ping with a port](https://github.com/louislam/uptime-kuma/blob/2.5.13/server/monitor-types/globalping.js#L69-L83). But this monitor takes [one probe per check](https://github.com/louislam/uptime-kuma/blob/2.5.13/server/monitor-types/globalping.js#L73) and [one location](https://github.com/louislam/uptime-kuma/blob/2.5.13/src/pages/EditMonitor.vue#L4222-L4228). When that probe does not connect, [the check has failed](https://github.com/louislam/uptime-kuma/blob/2.5.13/server/monitor-types/globalping.js#L118-L124). [Retries](https://github.com/louislam/uptime-kuma/blob/2.5.13/server/model/monitor.js#L954-L956) can be set, but a retry uses one probe as well. So by itself it does not tell "blocked in Russia" from "down": that takes several nodes in Russia compared with control nodes abroad, which is what rureach does.

For general monitoring take Uptime Kuma. rureach answers one question, whether the server is reachable from Russia, and the two can run side by side. Checked against Uptime Kuma 2.5.13, the latest stable release in December 2026.

## State classes

In short:

| class | what it means |
|---|---|
| `OK` | connects from Russia |
| `BLOCKED_RU` | no node in Russia connects, nodes in other countries do: this is what blocking looks like |
| `SPLIT_RU` | blocked in some Russian networks |
| `PARTIAL_RU` | some nodes in Russia did not connect |
| `DOWN` | nothing connects from anywhere: the server is down or the port is closed |
| `UNKNOWN` | not enough data, repeat later |

Each source first classifies each server+port pair:

| class | condition (one source) |
|---|---|
| `OK` | every node in Russia connected |
| `BLOCKED_RU` | every node in Russia failed, at least one control node connected. Timeout and refused from Russia count the same: TSPU can both drop the SYN and answer with a RST |
| `PARTIAL_RU` | some nodes in Russia failed, control nodes connected |
| `DOWN` | every control node failed |
| `UNKNOWN` | not enough data: the source is unavailable, fewer nodes in Russia with a result than `min_ru_nodes` / `min_ru_probes`, no control node with a result |

How node results are read:

- check-host: a node that sent no result within 30 s counts as a failure for Russia and as missing data for a control node, otherwise a stuck check-host would look like `DOWN`. If **every** node in Russia stayed silent and none reported a real connection error, the result is `UNKNOWN`.
- Globalping: `finished` with 0 replies is a failure (a RST and a dropped SYN look the same there). `offline`, `failed` and `in-progress` at the 30 s deadline are excluded. For an IP target `failed` only appeared when the probe itself failed before any connection, so it does not count against the server.
- The error type does not separate TSPU from a closed port: the provider of a node may drop RST packets itself. Only the comparison of nodes in Russia with control nodes gives the class.

### Combining the two sources

`classifier.combine` combines the classes of any number of sources:

1. `UNKNOWN` sources do not take part. No known source: `UNKNOWN`.
2. Every known source says `DOWN`: **`DOWN`**.
3. A source that says `DOWN` while another source's control nodes connect is dropped: its control nodes contradict the others.
4. Among the rest:

| check-host \ Globalping | OK | BLOCKED_RU | PARTIAL_RU | UNKNOWN | DOWN |
|---|---|---|---|---|---|
| **OK** | OK | SPLIT_RU | PARTIAL_RU | OK | OK |
| **BLOCKED_RU** | SPLIT_RU | BLOCKED_RU (2 sources) | SPLIT_RU | BLOCKED_RU (1 source) | BLOCKED_RU (1 source) |
| **PARTIAL_RU** | OK | SPLIT_RU | PARTIAL_RU | PARTIAL_RU | PARTIAL_RU |
| **UNKNOWN** | OK | BLOCKED_RU (1 source) | PARTIAL_RU | UNKNOWN | DOWN |
| **DOWN** | OK | BLOCKED_RU (1 source) | PARTIAL_RU | DOWN | DOWN |

`SPLIT_RU` means "blocking in some networks": one source sees a full block, while some nodes of the other one in Russia connect. `PARTIAL_RU` from check-host with `OK` from Globalping gives `OK`: one failing check-host node is not a problem when Globalping probes connect.

**Server state** is the worst of its ports: `DOWN > BLOCKED_RU > SPLIT_RU > PARTIAL_RU > OK`. If a port has no data, the server cannot be `OK`: the result is `UNKNOWN` unless another port is already `DOWN` or `BLOCKED_RU`.

### Confirmation and alerts

- The state changes only after the new value came `confirm_count` times in a row (2 by default). `UNKNOWN` neither confirms a candidate nor resets it.
- The first non-OK result does not wait for the next interval: a re-check follows in 60 s, at most `max_quick_retries` times.
- One alert comes after `alert_raise_minutes` minutes in a row not `OK` (20 by default), and the all-clear with the downtime after `alert_clear_minutes` minutes in a row `OK` (30 by default). Checks run every `interval_minutes`, so an alert comes 20-40 minutes after the failure itself. `PARTIAL_RU` also needs failures from two networks, see the next item. Changes between `PARTIAL_RU`, `SPLIT_RU` and `BLOCKED_RU` during an active alert send nothing. The timers live in the database and survive a restart.
- `PARTIAL_RU` raises an alert only if nodes of two different networks (ASN) did not connect in one check. Every failed node and probe in Russia counts, from both sources and on all ports of the server; a node without a known ASN is a network of its own. A home probe that reaches nothing abroad (see [Broken probes](#broken-probes)) is not counted: its failure says nothing about this very server. It is still shown. A failure from one network stops the countdown to an alert and does not hold back the all-clear, which then names the network that still does not connect. Such an outage can be real, at a single operator for example, so it stays visible: the class remains `PARTIAL_RU`, `status`, `--once` and `check` add "сбой только из одной сети: AS64496" (failure from one network only), and the daily summary counts such checks. `BLOCKED_RU`, `SPLIT_RU` and `DOWN` are not affected. The setting is `alert_min_networks`, 2 by default; 1 brings back the behaviour before 0.5.0, when any `PARTIAL_RU` raised an alert.
- If Telegram did not accept a message, it is not marked as sent and the next check sends it again. This covers the server alerts and the messages about check-host. If check-host is back before the message about its failure got through, neither that message nor the all-clear is sent.
- If check-host is unavailable for more than 30 minutes, one message is sent, and one more when it is back.
- If check-host answers but gives almost no verdicts (see [check-host.net](#check-hostnet)), there is a separate message, "check-host.net отвечает, но данных нет", and one more when the data is back.
- A daily summary at `daily_summary_time` also shows that the monitor is alive. It counts the check-host checks with a problem per server over the day, and the checks without a verdict if they are 5% or more. If Telegram did not take the summary, rureach tries again every 5 minutes for up to two hours, also after a restart. If Telegram dropped the connection without an answer, the summary counts as sent: better none than two.

An alert and its all-clear are shown in the picture in the [README](../README.en.md). The other messages start with `🟠 Блокировка у части сетей РФ` (with lists of networks that connect and that do not), `🟡 Частичная недоступность из РФ`, `⚫ Сервер недоступен` and `🟢 Восстановлен` (with the downtime). Times are shown in the time zone of `daily_summary_time` (Europe/Moscow by default).

## Sources and their limits

Both services see the addresses and ports you check and keep the results: see [Privacy](#privacy).

### check-host.net

- API: https://check-host.net/about/api. No key and no registration. The site publishes no rate limits and no terms of use for the API (checked in December 2026; contacts: https://check-host.net/contacts).
- In practice the limit is strict and comes as HTTP 200 with `{"error":"limit_exceeded"}`, not as 429: from a shared address, 2-3 `check-tcp` requests in a row got `limit_exceeded` for about a minute.
- The node list comes from check-host (`/nodes/hosts`) at start and every `checkhost.nodes_refresh_hours` (24 by default). A country without a node gives no control node and a warning in the log. check-host had no node in FI in December 2026, so the default is DE and NL.
- The defaults are set for this: at least 3 s between any two requests (`min_request_gap_seconds`), at most 2 checks at a time (`max_concurrent`), exponential backoff on `limit_exceeded`, 429, 5xx and timeouts, each server once per 10 minutes (`interval_minutes`). A check is one `check-tcp` request and a few `check-result` polls.
- If check-host stays unavailable for longer than `fallback_after_minutes`, Globalping becomes the primary source (`fallback`).
- A node can answer `[null, {"message": "Connect timeout"}]` instead of `[{"error": "Connection timed out"}]`. The monitor treats it as a failure of the check-host node, not of your server: the node is left out and shown as "сбой узла check-host". check-host does not document this form, so this is a conclusion from observations made in December 2026. The share of such answers was about the same for working and for dead servers, and one node gave this answer for a live, a silent and a refusing target alike, while other nodes reported the refusal as `[{"error": "Connection refused"}]`.
- When too many nodes fail or stay silent, check-host is up but gives no verdicts: the monitor is blind. This state starts when 80% or more of the check-host answers over the last `fallback_after_minutes` (30 by default, and never less than three rounds) have no verdict, and ends when the share falls to 30% or less. Globalping becomes the primary source for that time, as in an outage. Telegram gets "check-host.net отвечает, но данных нет" with the start time and the share, and "check-host.net снова даёт данные" with the duration at the end. The state survives a restart. IPv6 targets are not counted.

### Globalping

- API: https://globalping.io/docs/api.globalping.io, limits in the API spec (https://api.globalping.io/v1/spec.yaml) and in https://github.com/jsdelivr/globalping#limits. Terms of Use: https://globalping.io/terms/terms-of-use (effective 6 November 2026). The terms name monitoring your own infrastructure as the permitted use, and forbid getting around the limits with more accounts or addresses.
- Without a token: 250 tests per hour per IP address. With a free token: 500 tests per hour. One probe in a measurement is one test, so one check here costs 5 tests (3 in Russia, DE, NL). A measurement's results may be polled at most twice per second; the monitor polls once per second.
- The token is optional: create it at https://dash.globalping.io/tokens and put it into `.env` as `GLOBALPING_TOKEN`. It is sent as `Authorization: Bearer`.
- **Measurement data is public.** Under the Terms of Use, anyone with a measurement id can see its target and results; the API spec says measurements are typically kept for up to six months.

#### Budget

The monitor keeps its own sliding hourly counter of Globalping tests in SQLite. `budget_per_hour: auto` is half of the free limit: 125 tests per hour without a token, 250 with one. Each priority may spend up to its share:

```
baseline  up to 50%   <- stops first
fallback  up to 85%
confirm   up to 100%  <- kept to the end
```

On 429 the source waits for `Retry-After` / `X-RateLimit-Reset` and returns `UNKNOWN`, which raises no alert. `rureach budget` shows the spending and the current API limit (`GET /v1/limits`).

#### When Globalping runs

| mode | when | ports | priority |
|---|---|---|---|
| `confirm_on_alert` | check-host gave a result different from the confirmed state, or the server has an unconfirmed candidate | ports where check-host is not OK, and ports that were not OK (recovery check) | `confirm` |
| `baseline` | in the background, every `baseline_interval_minutes`, spread over the interval | the `primary` port only | `baseline` |
| `fallback` | check-host unavailable for longer than `fallback_after_minutes`, or blind | all without a check-host verdict, with the interval stretched to fit the budget | `fallback` |

So while a block is confirmed and check-host keeps showing it, Globalping is not used. `SPLIT_RU` is the exception: check-host cannot see it, so recovery from it is not counted without Globalping.

A repeat within `reuse_window_minutes` uses the same probes: the previous measurement id goes into `locations`. If the API answers 422 (the measurement expired), new probes are taken. Without the `eyeball-network` tag Globalping kept returning the same three datacenters in Russia, so the probes in Russia are asked for as 2 with this tag (`ru_eyeball_probes`) and 1 datacenter one; if there are none with it (422 `no_probes_found`), any 3 in Russia.

#### Broken probes

In November 2026 one datacenter probe in Moscow stopped reaching most servers abroad while other probes in Russia reached them; the monitor kept it in every repeat and raised a false `PARTIAL_RU`. With `globalping.canaries` set, a probe in Russia that cannot connect to the server is re-run with the same probes on the control targets:

1. Control targets abroad (`canaries`), in turn. The probe reaches them: the failure is about the server and stays. It does not reach one: see the network type.
2. A datacenter probe (tag `datacenter-network`) is broken and excluded, like an `offline` one.
3. A home or mobile network probe is tried on Russian targets (`ru_canaries`, large Russian sites). It reaches none: no connectivity at all, excluded. It reaches one: the network allows only a list of Russian sites, the failure stays and the message says so.

A target counts only if at least one probe in Russia reached it, so a blocked or failed target proves nothing and is skipped. A home-network probe is never excluded without `ru_canaries`. A probe without a result on the control target is not excluded. Each control target costs up to 5 tests, only when Globalping has a failure from Russia. Empty `canaries`: screening is off.

## Privacy

- The address and port of every server in the config, and every target of `rureach check`, go to check-host.net and Globalping: the check runs on their nodes.
- Both services keep the results, and anyone who has the id or the link can open them. A check-host report (`https://check-host.net/check-report/<id>`) and a Globalping measurement (`https://globalping.io/?measurement=<id>`, or `https://api.globalping.io/v1/measurements/<id>`) show the target address and port and the result of every node. Under the Globalping terms measurement data is public, and measurements are typically kept for up to six months. check-host.net does not publish how long it keeps reports.
- Telegram alerts end with these links (`🔗 отчёт` for check-host, `🔗 замер` for Globalping), and the alert text itself contains the server address. Anyone who reads the chat or gets a forwarded alert can open the measurements. `rureach check` prints the links too, and the `checks` table of the database keeps the links and the Globalping measurement ids.
- Nothing else leaves the server: Telegram gets the text of the messages, and the optional `HEARTBEAT_URL` gets a plain GET request with no data.
- Do not put a server into the config if its address must stay unknown to these services or to the readers of the chat.

## Try it: one pass without Telegram

`rureach --once` checks every server+port pair from the config once, prints the class of each and exits. It needs no Telegram bot, no `.env` and writes no database. Each pair costs 5 Globalping tests (more if `canaries` are set) and takes about 10-30 seconds.

You need git and [uv](https://docs.astral.sh/uv/); uv installs a suitable Python by itself. On Debian or Ubuntu:

```sh
sudo apt install -y git curl
curl -LsSf https://astral.sh/uv/install.sh | sh
source $HOME/.local/bin/env
```

Then:

```sh
git clone https://github.com/umbrella-at/rureach.git
cd rureach
uv sync --locked --no-dev
cp config.example.yaml config.yaml
```

Replace the example servers at the end of `config.yaml` with your own (name, IPv4 address, ports), then:

```sh
.venv/bin/rureach --once
```

Output:

```
сервер           адрес                  класс       источники
fra-1            203.0.113.10:443       BLOCKED_RU  check-host BLOCKED_RU (РФ 0/5, контрольные 2/2); Globalping BLOCKED_RU (РФ 0/3, контрольные 2/2)
ams-2            198.51.100.20:443      OK          check-host OK (РФ 5/5 успешно); Globalping OK (РФ 3/3 успешно)

проверено пар сервер+порт: 2, тестов Globalping списано: 10
```

The exit code is 0 when the pass finished, whatever the classes, and 2 on a config error. Warnings (for example check-host `limit_exceeded`) go to stderr; `-v` shows the full log.

## Server: systemd service

Debian 12+ or Ubuntu 22.04+, x86_64 or ARM (aarch64).

### The install command

```sh
bash <(curl -fsSL https://github.com/umbrella-at/rureach/releases/latest/download/get.sh)
```

- First it checks the system, the free space (500 MB) and that GitHub, pypi.org and api.telegram.org are reachable. If something does not fit, it says what and installs nothing.
- It installs git and uv if they are missing. uv 0.14 comes from its GitHub release and is checked against the sha256 written in the script.
- It downloads rureach to `/opt/rureach`, runs `deploy/install.sh` there ([below](#installation-by-hand) is what that does) and opens the setup dialog, `rureach setup`. The dialog writes `/etc/rureach/config.yaml` and `/etc/rureach/.env`, starts the service and sends a test message.
- Run it as root or as a user with `sudo`. `curl | bash` does not work: the dialog needs a terminal.
- The file is attached to a release and has the version of that release written in, which is what it installs. [`deploy/get.sh`](../deploy/get.sh) from the repository has none and installs the latest release. `RUREACH_REF=<branch or tag>` before the command names a version explicitly.
- Running it again updates rureach and restarts the service. The config, `.env` and the database stay as they are. If `/opt/rureach` has changes or commits of your own, the update stops and touches nothing.

The dialog can be stopped at any step and started again: `sudo rureach setup`. On a server that is set up it offers to add a server or to change the bot. Before every change a copy of the file is left next to it, with a name that ends in `.bak`; a copy of `.env` holds the previous bot token.

`sudo rureach add [IP or IP:port]` and `sudo rureach remove NAME` change only the lines of that server in `config.yaml`: comments, order and everything else stay as they were. If the lines cannot be put in safely, the file is not changed and the piece to paste is shown.

`sudo rureach uninstall` removes the service, the wrapper, `/opt/rureach` and the user `rureach`. It asks about the settings and the history separately and keeps them unless the answer is Y. git and uv stay too.

### Installation by hand

uv goes to `/usr/local/bin`, so that root finds it:

```sh
sudo apt install -y git curl
curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_UNMANAGED_INSTALL=/usr/local/bin sh
sudo git clone https://github.com/umbrella-at/rureach.git /opt/rureach
cd /opt/rureach
sudo ./deploy/install.sh
```

`deploy/install.sh` creates the system user `rureach`, the venv in `/opt/rureach/.venv` (`uv sync --locked`; if uv has to download Python, it stays in `/opt/rureach/.python`), `/etc/rureach/config.yaml` and `.env` from the examples (only if they do not exist yet, mode `640 root:rureach`), the database directory `/var/lib/rureach`, the systemd unit and the wrapper `/usr/local/bin/rureach` for manual commands. It does not start the service. Then either `sudo rureach setup`, or by hand:

```sh
sudo nano /etc/rureach/config.yaml
sudo nano /etc/rureach/.env
sudo rureach --once
sudo rureach test-alert
sudo systemctl enable --now rureach
journalctl -u rureach -f
```

Manual commands go through the wrapper: `sudo rureach status`, `sudo rureach check NAME`, `sudo rureach --once`. It runs rureach as user `rureach` with `RUREACH_CONFIG=/etc/rureach/config.yaml` and `RUREACH_ENV=/etc/rureach/.env` in the environment, so `-c` and `--env` on the command line still win (the file must be readable by `rureach`). `setup`, `add`, `remove` and `uninstall` are the exception: they change the system and run as root, but never open the database. The user matters: if root opened the database, SQLite could leave `-wal` and `-shm` files owned by root in `/var/lib/rureach`, and the service could no longer write to it. So rureach refuses root (exit code 2) any command that opens a database in a directory, or a database file, owned by another user: run it through the wrapper or as that user. Commands that open no database (a quick check, `--once`, `--help`, `--version`) are not affected. One monitor per database: `run` holds a lock on `state.db.lock` next to the database while it runs, so a second `rureach run` with the same database, by any path (the wrapper, the venv binary, an old instruction), exits with code 2 before any request: "монитор с этой базой уже работает (служба rureach?)". The lock goes with the process, also after `kill -9`. A quick check `sudo rureach check IP:port` does not read `/etc/rureach/.env` and spends no Globalping token of the monitor. install.sh does not overwrite a `/usr/local/bin/rureach` it did not make. Update of a copy installed by hand: `cd /opt/rureach && sudo git pull && sudo ./deploy/install.sh` (restarts the service); the [install command](#the-install-command) works for it too. After the install command itself `/opt/rureach` stands on a tag without a branch, and `git pull` does not work there: update with the same command. Logs go to stderr, under systemd to journald.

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
Environment=RUREACH_CONFIG=/etc/rureach/config.yaml
Environment=RUREACH_ENV=/etc/rureach/.env
ExecStart=/opt/rureach/.venv/bin/rureach run
Restart=always
RestartSec=10
StateDirectory=rureach
SyslogIdentifier=rureach
# logs go to journald: journalctl -u rureach -f
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=/var/lib/rureach

[Install]
WantedBy=multi-user.target
```

The monitor may also check the server it runs on: if that server gets blocked from Russia, it goes on working and sends the alert. But nobody reports that server's own `DOWN`. For this case, and for the case when the monitor itself stops, set `HEARTBEAT_URL` in `.env` (for example [healthchecks.io](https://healthchecks.io)): the service requests it every `heartbeat_interval_minutes` while checks keep completing, and the heartbeat service alerts when the requests stop.

## Telegram bot and chat id

The setup dialog finds the chat by itself. By hand:

1. In Telegram open [@BotFather](https://t.me/BotFather), send `/newbot` and follow the prompts. The reply contains the token: put it into `.env` as `TELEGRAM_BOT_TOKEN`.
2. Add the bot to the group that should get the alerts and send `/start@<bot username>` there (by default a bot in a group sees only commands). For a private chat, open the bot and press Start.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser. `chat.id` in the answer is `TELEGRAM_CHAT_ID`: negative for groups, starting with `-100` for supergroups.
4. Check with `rureach test-alert` (see above).

## Configuration

The full example with comments is [`config.example.yaml`](../config.example.yaml). Secrets are only in `.env` ([`.env.example`](../.env.example)): `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, and the optional `GLOBALPING_TOKEN` and `HEARTBEAT_URL`. The main keys:

```yaml
interval_minutes: 10
confirm_count: 2
alert_raise_minutes: 20
alert_clear_minutes: 30
alert_min_networks: 2         # how many networks must fail for a PARTIAL_RU alert
daily_summary_time: "10:00 Europe/Moscow"
ru_nodes: auto                # or an explicit list of check-host nodes
control_nodes: [de, nl]       # country codes or node ids
globalping:
  confirm_on_alert: true
  baseline_interval_minutes: 60
  fallback: true
  budget_per_hour: auto
  control_countries: [DE, NL]
  canaries: []                # control targets abroad "ip:port" for broken probe screening, empty = off
  ru_canaries: []             # Russian targets "ip:port" that stay open in whitelist-only networks
servers:
  - name: fra-1
    ip: 203.0.113.10
    tags: [web, de]
    checks:
      - {proto: tcp, port: 443, primary: true}
      - {proto: tcp, port: 22}
  - name: ams-2                # short form, tcp only
    ip: 198.51.100.20
    ports: [443, 80]
    primary: 443               # without primary the first port is the primary one
```

Unknown keys, repeated ports and repeated server names are config errors, and so is a server name with `.`, `:`, `[`, `]` or a space: `rureach check` would take it for an address. History is kept for `history_days` (30) days; older checks are deleted at start, and the journal says how many and up to which date.

## CLI

```
rureach [-c config.yaml] [--env .env] [--dry-run] [-v] <command>
rureach [-c config.yaml] [--env .env] --once

  --once                                one pass over every server and port, prints the class, exits
                                        (no Telegram, no database)
  run                                   main loop; one per database (a lock on <database>.lock)
  check IP:port [IP:port ...] [--source checkhost|globalping|all]
                                        quick check of up to 10 addresses (IPv4:port, [IPv6]:port) with no
                                        config or database, .env only with an explicit --env; both sources
                                        by default; exit codes in "Quick check"
  check <name> [--port N ...] [--source checkhost|globalping|all]
                                        a server from the config with a table of nodes, check-host by default,
                                        no alerts, no state written (Globalping tests are counted in the budget
                                        as manual); the same exit codes
  status                                state of every server from the database + last Globalping result
  budget [--local]                      Globalping tests over the last hour, what is stopped; + /v1/limits
  test-alert                            test message to Telegram
  setup                                 the setup dialog: bot, chat, servers, starting the service
  add [IP or IP:port]                   add a server to config.yaml and restart the service
  remove NAME                           take a server out of config.yaml and restart the service
  uninstall                             remove rureach from the server
                                        (these four only on a server with the service, as root, without -c and --env)
  --dry-run                             alerts are printed to stdout instead of Telegram
```

Environment: `RUREACH_CONFIG` sets the default for `-c` (otherwise `config.yaml`), `RUREACH_ENV` the default for `--env` (otherwise `.env`). If a file is named, by `--env` or in `RUREACH_ENV`, and is not there, this is an error with exit code 2; only the default `.env` is optional. One rule for `--env` in every mode: values of a file named by the `--env` flag win over variables already in the environment; without the flag (the default from `RUREACH_ENV` or `.env`) the environment wins, and the file only fills in what it lacks. The quick check `check IP:port` uses neither variable: it takes `GLOBALPING_TOKEN` from the environment, or from the file of an explicit `--env`. The unit gives the service the paths, `Environment=RUREACH_CONFIG=...` and `Environment=RUREACH_ENV=...`, and rureach reads the secrets from the file itself. Another path can be set with `systemctl edit rureach`.

SQLite tables: `checks` (every check with the raw node results), `state` (confirmed state, candidate, downtime start, per-port classes), `gp_spend` (Globalping tests for the budget), `meta` (check-host node cache and availability, alert timers, a summary not sent yet). At start the monitor forgets the state of servers that are no longer in the config; the history of their checks stays.

## What the monitor does not do

**What rureach does not see.** It checks only that a TCP connection can be established. If the connection opens and the data then stalls, the verdict is `OK`. The project does not get around blocking, it only shows reachability.

- It checks only that a TCP connection can be established. It does not see what happens after the handshake: filtering of the traffic inside an established connection is not detected. No UDP, ICMP or HTTP checks.
- No own probes or agents inside Russia: the result depends on the nodes of check-host.net and Globalping, on their availability and limits.
- It changes nothing on the checked servers and does not log in to them. `setup` and `add` try once to connect to ports 443, 80 and 22 of a new server, to offer the open ones, and if a domain is typed instead of an address, they look it up in DNS.
- It sends data only to check-host.net, api.globalping.io, api.telegram.org and the optional `HEARTBEAT_URL`. The installation downloads files from GitHub and PyPI.
- Only IPv4 targets have been tested.
- No web interface and no multi-user mode: one config, one Telegram chat.

## Development

```sh
uv sync --locked
uv run pytest
uv run ruff check
```

The tests need no network: HTTP goes through [respx](https://lundberg.github.io/respx/) or fake sources, and any TCP connection from a test fails. The answers of check-host and Globalping in `tests/fixtures` were recorded from the live APIs in September-November 2026 (`real_*`) with addresses, measurement ids and probe owner tags replaced, and links to reports and measurements moved to the reserved `.invalid` domain; the others are built from them and marked with `_note`. `research/probe_apis.py` records new raw answers.

The whole installation is tested by `tests/e2e/run.py`: clean Debian and Ubuntu with systemd in Docker, the real dialog in a terminal, stand-ins for Telegram, check-host and Globalping. It is not part of pytest and CI.

```
src/rureach/
  cli.py            commands, --once, quick check
  config.py         config.yaml + .env
  models.py         Status, NodeResult, SourceResult
  classifier.py     classes per source, combine(), worst of the ports
  statemachine.py   confirmation, alert timers, downtime
  monitor.py        schedule, confirm/baseline/fallback, alerts, summary
  budget.py         Globalping budget by priority
  storage.py        SQLite
  messages.py       Telegram texts
  notify.py         sendMessage / stdout
  guard.py          root does not open the database, one monitor per database
  wizard.py         the setup dialog, add and remove
  dialog.py         questions and answers in a terminal
  botapi.py         Bot API for the setup dialog
  configedit.py     changes the list of servers in config.yaml
  host.py           the service, files and addresses of this machine
  uninstall.py      uninstall
  sources/          check-host.net, Globalping
```

### Making a release

1. The version in `pyproject.toml` and `src/rureach/__init__.py`, then `uv lock`. The commit is on `main` and its CI is green.
2. The text of the release in a file of its own outside the repository.
3. `deploy/release.sh --dry-run v0.6.0 notes.md` checks everything and shows the command without publishing. Without `--dry-run` the script publishes the release.
4. [`release.yml`](../.github/workflows/release.yml) checks the release and publishes the package to PyPI.

The script writes the tag into `deploy/get.sh` and attaches the result while the release is still a draft. So `releases/latest/download/get.sh` never answers 404, and the file installs the very version it is attached to. Do not make a release on the GitHub site: without `get.sh` the install command stops working for everybody.

## License

MIT, see [LICENSE](../LICENSE).
