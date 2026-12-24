"""Telegram bot: naredbe s mobitela i odgovori na njih. Obavijesti o terminima idu na ntfy.

U postavke.json: "telegram_token" (od @BotFather), "telegram_chat" (upiše se sam pri povezivanju)
i privremeno "telegram_kod" (kod za povezivanje iz prozora „Padel prioriteti”).
Bot sluša samo povezani razgovor. Token se ne ispisuje ni u greškama.
"""

from __future__ import annotations

import html
import json
import queue
import secrets
import threading
import time

import padel_naredbe as cmd

API = "https://api.telegram.org"
KEYBOARD = {"keyboard": [["Slobodno", "Status"], ["Pauza", "Nastavi"]],
            "resize_keyboard": True, "is_persistent": True}
MENU = [("slobodno", "Trenutno slobodni termini"), ("status", "Radi li praćenje i što prati"),
        ("pauza", "Zaustavi provjere"), ("nastavi", "Prekini pauzu"), ("pomoc", "Sve naredbe")]


class TelegramError(Exception):
    def __init__(self, text: str, code: int = 0) -> None:
        super().__init__(text)
        self.code = code


def config() -> dict:
    if not cmd.CONFIG_FILE.exists():
        return {}
    return json.loads(cmd.CONFIG_FILE.read_text(encoding="utf-8-sig"))


def update_config(**changes) -> None:
    """Promijeni navedene postavke; None briše postavku."""
    c = {**config(), **changes}
    c = {k: v for k, v in c.items() if v is not None}
    cmd.CONFIG_FILE.write_text(json.dumps(c, ensure_ascii=False, indent=2), encoding="utf-8")


def linked(c: dict) -> bool:
    return bool(c.get("telegram_token") and c.get("telegram_chat"))


def call(token: str, method: str, http_timeout: float = 15, **params):
    import requests
    problem = None
    try:
        r = requests.post(f"{API}/bot{token}/{method}", json=params, timeout=http_timeout)
        data = r.json()
    except requests.RequestException as exc:  # tekst greške sadrži adresu s tokenom
        problem = TelegramError(f"Telegram nije dostupan ({type(exc).__name__})")
    except ValueError:
        problem = TelegramError("Telegram je vratio neispravan odgovor")
    if problem:
        raise problem
    if not data.get("ok"):
        raise TelegramError(f"Telegram: {data.get('description', 'greška')}", data.get("error_code", 0))
    return data["result"]


def send(c: dict, title: str, text: str, buttons: list[tuple[str, str]] | None = None,
         keyboard: bool = False) -> None:
    params = {"chat_id": c["telegram_chat"], "parse_mode": "HTML",
              "text": f"<b>{html.escape(title)}</b>\n{html.escape(text)}"[:4000],
              "link_preview_options": {"is_disabled": True}}
    if buttons:
        params["reply_markup"] = {"inline_keyboard": [[{"text": t, "url": u}] for t, u in buttons]}
    elif keyboard:
        params["reply_markup"] = KEYBOARD
    call(c["telegram_token"], "sendMessage", **params)


def start_linking(token: str) -> tuple[str, str]:
    """Provjeri token i spremi ga s kodom za povezivanje; vrati (ime bota, kod)."""
    name = call(token, "getMe")["username"]
    code = f"{secrets.randbelow(10 ** 8):08d}"
    update_config(telegram_token=token, telegram_kod=code, telegram_chat=None)
    return name, code


class Listener(threading.Thread):
    """Prima poruke bota. Prije povezivanja prihvaća samo ispravan kod, poslije samo svoj razgovor."""

    def __init__(self, token: str) -> None:
        super().__init__(daemon=True)
        self.token = token
        self.inbox: queue.Queue[str] = queue.Queue()
        self.stopped = False
        self.problem = ""
        self.wait = 50     # s, koliko Telegram drži vezu otvorenom
        self.retry = 15
        self.offset = 0

    def run(self) -> None:
        menu = False
        while not self.stopped:
            try:
                if not menu:
                    call(self.token, "setMyCommands",
                         commands=[{"command": a, "description": b} for a, b in MENU])
                    menu = True
                updates = call(self.token, "getUpdates", http_timeout=self.wait + 15, timeout=self.wait,
                               offset=self.offset, allowed_updates=["message"])
                self.problem = ""
                for u in updates:
                    if self.stopped:
                        return
                    self.offset = u["update_id"] + 1
                    self.take(u.get("message") or {})
            except Exception as exc:
                self.problem = str(exc) if isinstance(exc, TelegramError) else type(exc).__name__
                time.sleep(60 if getattr(exc, "code", 0) in (401, 404, 409) else self.retry)

    def take(self, msg: dict) -> None:
        chat, text = msg.get("chat", {}), str(msg.get("text", "")).strip()[:200]
        c = config()
        if c.get("telegram_token") != self.token or not text:
            return
        if not c.get("telegram_chat"):
            code = c.get("telegram_kod")
            if code and chat.get("type") == "private" and text.removeprefix("/start").strip() == code:
                update_config(telegram_chat=chat["id"], telegram_kod=None)
                send(config(), "Povezano", "Ovdje šalješ naredbe, a obavijesti o terminima i dalje stižu u ntfy.\n\n"
                     + cmd.HELP,
                     keyboard=True)
        elif chat.get("id") == c["telegram_chat"]:
            self.inbox.put(text)
