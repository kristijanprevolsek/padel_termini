"""Naredbe s mobitela: razumijevanje poruka i slušanje ntfy topica za naredbe.

Naredbe stižu na poseban topic nasumičnog imena ("ntfy_naredbe" u postavke.json). Program na
isti topic odgovara; njegove poruke imaju naslov i oznaku, pa ih ne čita kao naredbe.
"""

from __future__ import annotations

import json
import queue
import re
import secrets
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "postavke.json"
PAUSE_FILE = HERE / "pauza.json"
POSITION_FILE = HERE / "stanje_naredbe.json"
NTFY = "https://ntfy.sh"
FOREVER = "9999-12-31"
MAX_DAYS = 90

HELP = """slobodno – trenutno slobodni termini
prati pet 18-21 – dodaj prioritetni dan
prati 18.1. 18-21 – isto, s datumom
prati svaki pon 20-21:30 – svaki tjedan
makni pet – makni ga s popisa
makni svaki pon – makni tjedni dan
pauza do 10.1. – bez provjera do tog dana
nastavi – prekini pauzu
status – radi li praćenje i što prati"""

WEEKDAYS = ["pon", "uto", "sri", "cet", "pet", "sub", "ned"]


@dataclass
class Command:
    name: str                              # slobodno, prati, makni, pauza, nastavi, status, pomoc
    day: date | None = None
    weekday: int | None = None
    window: tuple[str, str] | None = None
    weekly: bool = False                   # svaki tjedan taj dan
    error: str = ""


def plain(text: str) -> str:
    text = unicodedata.normalize("NFD", text.lower().replace("đ", "d"))
    return " ".join("".join(c for c in text if not unicodedata.combining(c)).split())


def find_range(text: str) -> tuple[tuple[str, str] | None, str]:
    """Raspon sati, npr. "18-21", "18:30 - 20h", "od 18 do 21"; vrati i tekst bez njega."""
    m = re.search(r"(?:\bod )?\b(\d{1,2})(?:[:.](\d\d))? ?h? ?(?:-|–|do) ?(\d{1,2})(?:[:.](\d\d))?(?!\d) ?h?", text)
    if not m:
        return None, text
    h1, m1, h2, m2 = int(m[1]), int(m[2] or 0), int(m[3]), int(m[4] or 0)
    rest = text[:m.start()] + " " + text[m.end():]
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59 or (h1, m1) > (h2, m2):
        raise ValueError("Raspon sati nije ispravan, npr. 18-21.")
    return (f"{h1:02d}:{m1:02d}", f"{h2:02d}:{m2:02d}"), rest


def find_date(text: str, today: date) -> tuple[date | None, str]:
    """Datum oblika 18.1. ili 18.1.2027.; točka iza mjeseca ga razlikuje od sati (18.30)."""
    m = re.search(r"\b(\d{1,2})\. ?(\d{1,2})\.(?: ?(\d{4})\b\.?)?", text)
    if not m:
        m = re.fullmatch(r"(.*?)\b(\d{1,2})\. ?(\d{1,2})", text)
        if not m:
            return None, text
        day, month, year, rest = int(m[2]), int(m[3]), None, m[1]
    else:
        day, month, year = int(m[1]), int(m[2]), int(m[3]) if m[3] else None
        rest = text[:m.start()] + " " + text[m.end():]
    try:
        d = date(year or today.year, month, day)
        if not year and d < today:
            d = date(today.year + 1, month, day)
    except ValueError:
        raise ValueError("Taj datum ne postoji.") from None
    return d, rest


def find_weekday(text: str) -> int | None:
    for word in text.split():
        for i, stem in enumerate(WEEKDAYS):
            if word.startswith(stem):
                return i
    return None


def parse(message: str, today: date) -> Command:
    text = plain(message).removeprefix("/")  # u Telegramu i /slobodno
    word, _, rest = text.partition(" ")
    try:
        if word in ("slobodno", "termini", "status", "nastavi"):
            return Command({"termini": "slobodno"}.get(word, word))
        if word == "pauza":
            day, _ = find_date(rest, today)
            if day is None and rest:
                return Command("pauza", error="Nisam razumio datum. Napiši npr. „pauza do 10.1.”.")
            if day and day <= today:
                return Command("pauza", error="Datum pauze mora biti u budućnosti.")
            return Command("pauza", day=day)
        if word in ("prati", "makni"):
            window, rest = find_range(rest)
            day, rest = find_date(rest, today)
            weekly = any(w.startswith("svak") for w in rest.split())
            if day is None and "danas" in rest.split():
                day = today
            if day is None and "sutra" in rest.split():
                day = today + timedelta(days=1)
            weekday = None if day else find_weekday(rest)
            if weekly and weekday is None:
                return Command(word, error=f"Nisam razumio dan. Napiši npr. „{word} svaki pon”.")
            if day is None and weekday is None:
                return Command(word, error=f"Nisam razumio dan. Napiši npr. „{word} pet”"
                                           f"{' ili „prati 18.1. 18-21”' if word == 'prati' else ''}.")
            if day and not today <= day <= today + timedelta(days=MAX_DAYS):
                return Command(word, error="Datum mora biti unutar sljedeća 3 mjeseca.")
            return Command(word, day=day, weekday=weekday, window=window, weekly=weekly)
    except ValueError as exc:
        return Command(word, error=str(exc))
    return Command("pomoc")


def next_weekday(weekday: int, now: datetime, until: str) -> date:
    """Sljedeći takav dan; današnji se računa samo ako raspon još nije prošao."""
    days = (weekday - now.weekday()) % 7
    if days == 0 and f"{now:%H:%M}" > until:
        days = 7
    return now.date() + timedelta(days=days)


# --- pauza ------------------------------------------------------------------------------
def paused_until() -> str | None:
    """ISO datum nastavka, FOREVER ili None kad pauze nema."""
    try:
        return json.loads(PAUSE_FILE.read_text(encoding="utf-8-sig"))["do"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def set_pause(until: date | None) -> None:
    PAUSE_FILE.write_text(json.dumps({"do": until.isoformat() if until else FOREVER}), encoding="utf-8")


def clear_pause() -> None:
    PAUSE_FILE.unlink(missing_ok=True)


# --- topic ------------------------------------------------------------------------------
def command_topic() -> str:
    """Ime topica za naredbe; prvi put ga izmisli i zapiše u postavke.json."""
    config = {}
    if CONFIG_FILE.exists():  # neispravnu datoteku ne diramo, neka greška bude vidljiva
        config = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
    if not config.get("ntfy_naredbe"):
        config["ntfy_naredbe"] = "padel-naredbe-" + secrets.token_hex(10)
        CONFIG_FILE.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    return config["ntfy_naredbe"]


class Listener(threading.Thread):
    """Drži otvorenu vezu s ntfy i stavlja poruke korisnika u red."""

    def __init__(self, topic: str) -> None:
        super().__init__(daemon=True)
        self.topic = topic
        self.inbox: queue.Queue[str] = queue.Queue()
        self.retry = 15
        try:
            pos = json.loads(POSITION_FILE.read_text(encoding="utf-8"))
            self.since, self.ids = int(pos["since"]), list(pos["ids"])
        except (OSError, ValueError, KeyError, TypeError):
            self.since, self.ids = int(time.time()), []

    def run(self) -> None:
        import requests
        while True:
            try:
                with requests.get(f"{NTFY}/{self.topic}/json", params={"since": self.since},
                                  stream=True, timeout=(10, 120)) as r:
                    r.raise_for_status()
                    for line in r.iter_lines():
                        if line:
                            self.take(json.loads(line))
            except Exception:  # prekid veze, sleep, nema interneta: spoji se ponovno
                pass
            time.sleep(self.retry)

    def take(self, msg: dict) -> None:
        if msg.get("event") != "message" or msg.get("id") in self.ids:
            return
        self.ids = (self.ids + [msg["id"]])[-50:]
        self.since = max(self.since, int(msg.get("time", 0)))
        try:
            POSITION_FILE.write_text(json.dumps({"since": self.since, "ids": self.ids}), encoding="utf-8")
        except OSError:
            pass
        if msg.get("title") or msg.get("tags"):  # odgovor programa, ne naredba
            return
        self.inbox.put(str(msg.get("message", ""))[:200])
