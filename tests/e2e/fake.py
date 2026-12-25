"""Telegram, check-host and Globalping for the test machines: one HTTPS server that answers under their real names.

The machines get there through /etc/hosts and trust its certificate through SSL_CERT_FILE; neither the package nor the
scripts know anything about it. Bots are told apart by token, so several machines use one server at once.
POST http://<server>:8080/ {"token": ..., "set": {...}, "start": {...}} changes a bot, the answer is its state.
"""
import json
import re
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

FIX = Path("/fixtures")
# address -> (check-host fixture, Globalping fixture); every other address is open
VERDICTS = {"203.0.113.60": ("blocked_ru_timeout", "blocked_ru"), "203.0.113.61": ("real_closed", "real_closed")}
BOTS: dict[str, dict] = {}
FLIP: dict[str, tuple[str, str]] = {}
WAKE = threading.Condition()


def load(rel: str) -> dict:
    return json.loads((FIX / rel).read_text(encoding="utf-8"))


def new_bot() -> dict:
    flags = {"known": True, "webhook": "", "busy": False, "down": False}
    return {**flags, "name": "example_bot", "next": 1, "polls": 0, "queue": [], "sent": []}


class Api(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def answer(self, code: int, body) -> None:
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self) -> dict:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        return json.loads(raw) if raw else {}

    def do_GET(self) -> None:
        self.route()

    def do_POST(self) -> None:
        self.route()

    def route(self) -> None:
        host, url, body = self.headers.get("Host", "").split(":")[0], urlparse(self.path), self.body()
        if host == "api.telegram.org":
            m = re.fullmatch(r"/bot([^/]+)/(\w+)", url.path)
            self.telegram(m.group(1), m.group(2), body) if m else self.answer(302, {})
        elif host == "check-host.net":
            self.checkhost(url)
        elif host == "api.globalping.io":
            self.globalping(url, body)
        else:
            self.answer(404, {})

    # Telegram
    def telegram(self, token: str, method: str, body: dict) -> None:
        bot = BOTS.get(token)
        if bot is None or not bot["known"]:
            return self.answer(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
        if bot["down"]:
            return self.answer(502, {"ok": False, "error_code": 502, "description": "Bad Gateway"})
        if method == "getMe":
            return self.answer(200, {"ok": True, "result": {"id": 1, "is_bot": True, "username": bot["name"]}})
        if method == "getWebhookInfo":
            return self.answer(200, {"ok": True, "result": {"url": bot["webhook"]}})
        if method == "sendMessage":
            bot["sent"].append(body)
            return self.answer(200, {"ok": True, "result": {}})
        if method != "getUpdates":
            bot.setdefault("other", []).append(method)
            return self.answer(404, {"ok": False})
        bot["polls"] += 1
        if bot["busy"] or bot["webhook"]:
            return self.answer(409, {"ok": False, "error_code": 409, "description": "Conflict"})
        until = time.time() + body.get("timeout", 0)
        with WAKE:
            bot["queue"] = [u for u in bot["queue"] if u["update_id"] >= body.get("offset", 0)]
            while not bot["queue"] and time.time() < until and not bot["busy"]:
                WAKE.wait(max(0.0, until - time.time()))
            if bot["busy"]:
                return self.answer(409, {"ok": False, "error_code": 409, "description": "Conflict"})
            return self.answer(200, {"ok": True, "result": bot["queue"][: body.get("limit", 100)]})

    # check-host
    def checkhost(self, url) -> None:
        if url.path == "/nodes/hosts":
            return self.answer(200, load("checkhost/nodes_hosts.json"))
        if url.path == "/check-tcp":
            ip = parse_qs(url.query)["host"][0].rpartition(":")[0]
            name = FLIP.get(ip, VERDICTS.get(ip, ("real_open", "")))[0]
            return self.answer(200, {**load(f"checkhost/{name}.json")["start"], "request_id": f"r-{name}"})
        name = url.path.rpartition("/r-")[2]
        return self.answer(200, load(f"checkhost/{name}.json")["snapshots"][-1])

    # Globalping
    def globalping(self, url, body: dict) -> None:
        if self.command == "POST":
            ip = body["target"]
            name = FLIP.get(ip, VERDICTS.get(ip, ("", "real_open")))[1]
            return self.answer(202, {"id": f"m-{name}", "probesCount": 5})
        name = url.path.rpartition("/m-")[2]
        return self.answer(200, {**load(f"globalping/{name}.json")["final"], "id": f"m-{name}"})


class Control(Api):
    def route(self) -> None:
        body = self.body()
        if "flip" in body:
            FLIP.update({ip: tuple(names) for ip, names in body["flip"].items()})
        if "token" not in body:
            return self.answer(200, {})
        bot = BOTS.setdefault(body["token"], new_bot())
        with WAKE:
            bot.update(body.get("set", {}))
            if "start" in body:  # somebody writes to the bot
                s = {"chat": 1001, "type": "private", "first_name": "Иван", "username": "ivan", "text": "/start", **body["start"]}
                chat = {"id": s["chat"], "type": s["type"], **({"title": s["title"]} if "title" in s else {})}
                sender = {"id": s["chat"], "first_name": s["first_name"], "username": s["username"]}
                message = {"message_id": 1, "chat": chat, "from": sender, "text": s["text"]}
                bot["queue"].append({"update_id": bot["next"], "message": message})
                bot["next"] += 1
            WAKE.notify_all()
        self.answer(200, bot)


if __name__ == "__main__":
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(sys.argv[1], sys.argv[2])
    api = ThreadingHTTPServer(("0.0.0.0", 443), Api)
    api.daemon_threads = True
    api.socket = context.wrap_socket(api.socket, server_side=True, do_handshake_on_connect=False)
    threading.Thread(target=ThreadingHTTPServer(("0.0.0.0", 8080), Control).serve_forever, daemon=True).start()
    api.serve_forever()
