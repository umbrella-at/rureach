# rureach

[Русский](https://github.com/umbrella-at/rureach/blob/main/README.md) · English

Watches whether your server opens from Russia and writes to you in Telegram when it stops. The message says right away what happened: the server was blocked, or it is simply down.

<img src="https://raw.githubusercontent.com/umbrella-at/rureach/main/docs/alert.png" width="400" alt="Two rureach messages in Telegram, in Russian: fra-1 is blocked from Russia, with the result of every check point, and fra-1 has recovered after 3 h 12 min">

*This is what the messages look like. The server and the addresses in the picture are made up.*

**The installer asks its questions in Russian, and the messages in Telegram are in Russian too.** Below there is a translation next to every step and every message.

## What you need

- One server with Ubuntu or Debian outside Russia. rureach is installed only there, even if you have several servers: for the others an IP address is enough.
- Telegram.

There is no need to install Python or anything else, the installer does it all.

## Installation

### Step 1. Create a bot

It will send you the messages. Open [@BotFather](https://t.me/BotFather) in Telegram and send it `/newbot`. BotFather asks for two things: the name of the bot (any) and its username (Latin letters, must end in `bot`). The reply contains the token: digits, a colon and a long string of letters. Keep this chat open, you will need the token at step 3.

### Step 2. Log in to the server and paste the command

On Windows open PowerShell, on a Mac open Terminal. Type `ssh root@` and, with no space, the IP address of the server, then press Enter. Your hosting provider has sent you the address and the password. The first time you log in, a question appears that ends with `(yes/no/[fingerprint])?`. Type `yes` and press Enter. The password does not show while you type it, that is how it should be. In PowerShell you can paste what you copied with the right mouse button.

Once you are in, paste this whole command and press Enter:

```sh
bash <(curl -fsSL https://github.com/umbrella-at/rureach/releases/latest/download/get.sh)
```

### Step 3. Answer the questions

1. The token of the bot. Paste the string BotFather sent you.
2. Where to write. Open the link the installer shows and press Start.
3. What to watch. The installer finds the address of this server and its open ports by itself, you only have to agree. If you have other servers, type their IP addresses one by one. Nothing has to be installed on them.

| What the installer says | What it means |
|---|---|
| Вставьте токен, который прислал @BotFather, и нажмите Enter: | Paste the token @BotFather sent you and press Enter: |
| Откройте https://t.me/... и нажмите «Старт». Жду... | Open the link and press Start. Waiting... |
| Этот сервер: 203.0.113.10, открыты порты 443 и 22. Следить за ним? Enter - да, N - нет: | This server: 203.0.113.10, ports 443 and 22 are open. Watch it? Enter is yes, N is no: |
| Как называть его в сообщениях? Enter, если подходит «server-1»: | What to call it in the messages? Press Enter if "server-1" is fine: |
| Есть ещё серверы? Впишите IP-адрес или нажмите Enter, чтобы закончить: | Any more servers? Type an IP address, or press Enter to finish: |
| На 203.0.113.50 открыт порт 443. Следить за ним? Enter - да, N - нет: | Port 443 is open on 203.0.113.50. Watch it? Enter is yes, N is no: |
| Проверяю из России, это займёт около минуты... | Checking from Russia, this takes about a minute... |
| Готово. Проверочное сообщение отправлено, посмотрите в Telegram. | Done. The test message is sent, look in Telegram. |

At the end the bot sends a test message. If it came, everything works and you can close the window with the commands.

## What will come

| Message | What it means |
|---|---|
| 🔴 Блокировка из РФ (blocked from Russia) | The server does not open from Russia but opens from other countries. The server itself works, a reboot will not help. |
| 🟠 Блокировка у части сетей РФ (blocked in some Russian networks) | It opens with some Russian providers and does not with others. |
| 🟡 Частичная недоступность из РФ (partly unreachable from Russia) | Some of the check points in Russia did not connect. The reason may also be in the points themselves. |
| ⚫ Сервер недоступен (server is down) | It does not open from anywhere: the server is off, stuck, or the port is closed. Look at it in the panel of your hosting provider. |
| 🟢 Восстановлен (recovered) | It opens again. The message says how long the break lasted. |

The bot writes about a problem in about half an hour, so as not to bother you with short failures. When all is well it stays silent and sends a summary once a day, at 10:00 Moscow time.

## If something has to be changed

These commands are typed on the server where rureach is installed. If you do not log in as root, put `sudo` in front.

| Command | What it does |
|---|---|
| `rureach status` | shows how the servers are doing |
| `rureach add 203.0.113.10` | adds a server, put your own address there |
| `rureach remove name` | takes a server off the list |
| `rureach uninstall` | removes rureach |

To update rureach, paste the same command as for the installation. The settings are kept.

## Common questions

**I want to check a server once, without installing anything.** Open [check-host.net](https://check-host.net/check-tcp), type the address with the port, for example `203.0.113.10:443`, and press "TCP port". If it does not open from Russia but opens from other countries, it looks like a block.

**Can I install it on the same server I watch?** Yes. If that server gets blocked from Russia, the message will come: the server itself is working at that time. If it goes down completely, there will be nobody to write.

**The bot is silent, but the site does not open from Russia.** rureach checks whether the port answers. If the port answers and the page then hangs, rureach does not see it.

**Does rureach help to get around a block?** No, it only shows what is happening to the server.

**Who will see the addresses of my servers?** Two public services check them, check-host.net and Globalping. The addresses go there, and anyone who has the link to a result can open it.

**What does the install command do?** It installs git and uv, if they are missing, and rureach itself into `/opt/rureach`. [You can read the script](https://github.com/umbrella-at/rureach/blob/main/deploy/get.sh) before running it.

**The server answered `curl: command not found`.** Run `apt-get update && apt-get install -y curl` and paste the install command again.

## Details for those who need them

How rureach tells a block from an outage, all the settings, installation by hand, limits, a comparison with Uptime Kuma and development: [docs/details.en.md](https://github.com/umbrella-at/rureach/blob/main/docs/details.en.md).
