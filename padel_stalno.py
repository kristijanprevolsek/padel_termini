#!/usr/bin/env python3
"""Stalno praćenje slobodnih padel termina (zamjena za zakazane provjere).

Jedan program drži preglednik otvoren i ponavlja provjeru: prioritetne dane svake minute,
ostale svake 3 minute (vikendom 5), a oko 8:00, kad se otvara novi dan, svakih 20 s.
Čita samo ono što stranica kluba sama učita; ako Playtomic počne odbijati provjere,
uspori i javi, ne pokušava zaobići blokadu.

    python padel_stalno.py --minuta 5     # proba od 5 minuta, ispis u prozoru
    pythonw padel_stalno.py               # stalni rad, ispis u zapis_stalno.txt
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG_FILE = HERE / "zapis_stalno.txt"
BACKGROUND = sys.stdout is None  # pythonw.exe nema konzolu


def open_log() -> None:
    """Ispis u zapis_stalno.txt; kad prijeđe 1 MB, zadrži zadnjih 300 KB."""
    if LOG_FILE.exists() and LOG_FILE.stat().st_size > 1_000_000:
        tail = LOG_FILE.read_bytes()[-300_000:]
        LOG_FILE.write_bytes(tail[tail.find(b"\n") + 1:])
    sys.stdout = sys.stderr = open(LOG_FILE, "a", encoding="utf-8", errors="replace", buffering=1)


if BACKGROUND:  # prije uvoza ostalog, da se zapiše i greška pri uvozu
    open_log()

import argparse
import ctypes
import json
import queue
import socket
import threading
import time
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import padel_naredbe as cmd
import padel_obavijest as m
import padel_telegram as telegram

PRIORITY_EVERY = 60          # s između provjera kad postoji prioritetni dan
WEEKDAY_EVERY = 3 * 60       # s između provjera svih dana, radnim danom
WEEKEND_EVERY = 5 * 60
OPENING = (8, 0)             # tada Playtomic otvara novi dan
OPENING_EVERY = 20           # s, dok se novi dan ne pojavi
OPENING_MINUTES = 5
MIN_PAUSE = 10               # s, najmanji razmak između kraja jedne i početka druge provjere
BLOCKED = {401, 403, 429}
BACKOFF = [5 * 60, 10 * 60, 20 * 60, 30 * 60]  # usporavanje kad Playtomic odbija provjere
ERROR_AFTER = 10 * 60        # s neprekidnih neuspjeha prije obavijesti o grešci
HANG_AFTER = 6 * 60          # s bez pomaka: program se gasi, zadatak ga ponovno pokreće
BROWSER_MAX_AGE = 6 * 3600
PING_EVERY = 5 * 60
GONE_AFTER = 2               # termin je nestao kad ga nema u ovoliko provjera zaredom
PRIME_REAPPEAR_MIN = 30      # udarni termin koji se vrati nakon ovoliko minuta opet je nov
INSTANCE_PORT = 47653        # sprječava dva stalna programa istovremeno

PRIORITY_STATE = HERE / "stanje_prioritet.json"
REGULAR_STATE = HERE / "stanje.json"
ANNOUNCED_STATE = HERE / "stanje_javljeno.json"
CHECK_NOW = HERE / "provjeri_sad"  # datoteku stvara gumb „Provjeri sad” u prioriteti.pyw

beat = time.monotonic()


def touch() -> None:
    global beat
    beat = time.monotonic()


def say(text: str) -> None:
    print(f"{datetime.now(m.TZ):%Y-%m-%d %H:%M:%S}  {text}")


class Blocked(Exception):
    """Playtomic odbija provjere (403/429)."""


class Reader:
    """Preglednik koji ostaje otvoren između provjera."""

    def __init__(self, show: bool) -> None:
        self.show = show
        self.p = self.browser = self.page = None
        self.born = 0.0
        self.courts: dict = {}

    def open(self) -> None:
        if self.page and time.monotonic() - self.born < BROWSER_MAX_AGE:
            return
        self.close()
        from playwright.sync_api import sync_playwright
        self.p = sync_playwright().start()
        self.browser = m.launch(self.p, self.show, False)
        self.page = self.browser.new_context(
            locale="hr-HR", timezone_id="Europe/Zagreb",
            viewport={"width": 1366, "height": 900}).new_page()
        self.born = time.monotonic()

    def close(self) -> None:
        for obj, how in ((self.browser, "close"), (self.p, "stop")):
            try:
                if obj:
                    getattr(obj, how)()
            except Exception:
                pass
        self.p = self.browser = self.page = None

    def _take(self, resp, entries: list[dict], fetched: set[str]) -> None:
        if resp.status in BLOCKED:
            raise Blocked(f"HTTP {resp.status}")
        if not resp.ok:
            raise RuntimeError(f"termini: HTTP {resp.status}")
        entries += m.find_availability(resp.json())
        fetched.update(parse_qs(urlparse(resp.url).query).get("date", []))

    def read(self, today: date, last: date) -> tuple[list[dict], dict, set[str]]:
        """Učitaj stranicu i strelicom prođi do zadnjeg dana; čeka se točno odgovor za taj dan."""
        self.open()
        page, entries, fetched = self.page, [], set()
        try:
            with page.expect_response(lambda r: "availability" in r.url, timeout=45000) as first:
                main = page.goto(m.CLUB_URL, wait_until="domcontentloaded", timeout=45000)
                if main and main.status in BLOCKED:
                    raise Blocked(f"HTTP {main.status}")
            self._take(first.value, entries, fetched)
            touch()
            for i in range(1, (last - today).days + 1):
                day = (today + timedelta(days=i)).isoformat()
                with page.expect_response(
                        lambda r: "availability" in r.url and f"date={day}" in r.url,
                        timeout=25000) as info:
                    self._next_day()
                self._take(info.value, entries, fetched)
                touch()
            courts = m.courts_from_html(page.content())
            self.courts = courts or self.courts
        finally:
            try:  # stranica kluba ne radi ništa dok čekamo sljedeću provjeru
                page.goto("about:blank", timeout=5000)
            except Exception:
                pass
        if not self.courts:  # bez popisa terena ne znamo koji su double
            raise RuntimeError("popis terena nije pronađen na stranici")
        return entries, self.courts, fetched

    def _next_day(self) -> None:
        arrow = "[data-padel-next='1']"
        self.page.evaluate(m.DATE_LABEL_JS)
        if not self.page.locator(arrow).count():
            raise RuntimeError("strelica za sljedeći dan nije pronađena")
        try:
            self.page.locator(arrow).first.click(timeout=6000)
        except Exception:  # nešto prekriva strelicu, npr. banner kolačića
            m.accept_cookies(self.page)
            self.page.keyboard.press("Escape")
            self.page.evaluate(m.DATE_LABEL_JS)
            self.page.locator(arrow).first.click(timeout=6000, force=True)


def slot_key(s: m.Slot) -> str:
    return f"{s.start_utc.astimezone(m.TZ).date().isoformat()}|{s.start}|{s.court}"


def in_window(slot: m.Slot, window: tuple[str, str]) -> bool:
    return window[0] <= slot.start <= window[1]


class Tracker:
    """Što je novo i kad je termin prvi put viđen."""

    def __init__(self, topic: str | None) -> None:
        self.topic = topic
        self.first_seen: dict[str, str] = {}

    def update(self, path: Path, free: list[m.Slot], priority: bool) -> tuple[int, bool]:
        """Javi nove termine i zapamti ih; vrati (broj novih, je li obavijest poslana)."""
        m.STATE_FILE = path
        state = m.load_state()
        seen, ts = state.get("seen", {}), time.time()
        new, new_keys, keys = [], set(), []
        for s in free:
            key = slot_key(s)
            keys.append(key)
            pause = (m.PRIORITY_REAPPEAR_MIN if priority else PRIME_REAPPEAR_MIN if m.is_prime(s)
                     else m.REAPPEAR_HOURS * 60) * 60
            if ts - seen.get(key, 0) > pause:
                new.append(s)
                new_keys.add(key)
                self.first_seen.setdefault(key, f"{datetime.now(m.TZ):%H:%M:%S}")
        sent = True
        if new:
            note = "Prvi put viđeno: " + min(self.first_seen[k] for k in new_keys)
            title = (f"🚨 PRIORITET – slobodan termin ({m.DURATION} min)" if priority
                     else f"🆕 Padel – novi termini ({m.DURATION} min)")
            try:
                m.notify_slots(self.topic, title, new, priority=priority, note=note)
                for k in new_keys:
                    self.first_seen.pop(k, None)
                self._announce([slot_key(s) for s in new if priority or m.is_prime(s)])
            except Exception as exc:  # ostaju novi, javljaju se u idućoj provjeri
                say(f"Obavijest nije poslana, pokušat ću ponovno: {type(exc).__name__}")
                sent = False
        today = datetime.now(m.TZ).date().isoformat()
        for k in keys:
            if sent or k not in new_keys:
                seen[k] = ts
        state["seen"] = {k: v for k, v in seen.items() if k[:10] >= today}
        state["failures"] = 0
        state.pop("slots", None)
        m.save_state(state)
        return len(new), sent

    # --- javljeni termini koji su u međuvremenu nestali --------------------------------
    @staticmethod
    def _load() -> dict[str, int]:
        """{ključ termina: koliko ga provjera zaredom nema}"""
        try:
            return json.loads(ANNOUNCED_STATE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _store(waiting: dict[str, int]) -> None:
        ANNOUNCED_STATE.write_text(json.dumps(waiting, ensure_ascii=False), encoding="utf-8")

    def _announce(self, keys: list[str]) -> None:
        self._store({**self._load(), **dict.fromkeys(keys, 0)})

    def forget(self) -> None:
        ANNOUNCED_STATE.unlink(missing_ok=True)

    def check_gone(self, days: list[date], available: set[str], now: datetime) -> None:
        """Tiho javi udarne i prioritetne termine koji više nisu slobodni."""
        waiting, gone = self._load(), []
        if not waiting:
            return
        covered = {d.isoformat() for d in days}
        for key in list(waiting):
            day, start, _ = key.split("|", 2)
            if f"{day} {start}" <= f"{now:%Y-%m-%d %H:%M}":  # već je počeo
                del waiting[key]
            elif day in covered:
                waiting[key] = 0 if key in available else waiting[key] + 1
                if waiting[key] >= GONE_AFTER:
                    gone.append(key)
        if gone and self._tell_gone(sorted(gone)):
            for key in gone:
                del waiting[key]
            for path in (PRIORITY_STATE, REGULAR_STATE):  # ako se vrati, opet je nov
                m.STATE_FILE = path
                state = m.load_state()
                if [k for k in gone if state.get("seen", {}).pop(k, None)]:
                    m.save_state(state)
        self._store(waiting)

    def _tell_gone(self, keys: list[str]) -> bool:
        lines = []
        for key in keys:
            day, start, court = key.split("|", 2)
            lines.append(f"{m.fmt_day(date.fromisoformat(day))} {start} – {court.split(' ///')[0]}")
        title = "Termin više nije slobodan" if len(keys) == 1 else "Termini više nisu slobodni"
        try:
            m.notify(self.topic, title, "\n".join(lines), quiet=True)
            return True
        except Exception as exc:  # pokušaj opet u idućoj provjeri
            say(f"Obavijest nije poslana: {type(exc).__name__}")
            return False


def priorities(today: date) -> dict[date, tuple[str, str]]:
    args = argparse.Namespace(date=None)
    horizon = today + timedelta(days=m.DAYS_AHEAD)
    now = datetime.now(m.TZ)
    return {d: w for d, w in m.active_priorities(args, today)
            if d <= horizon and not (d == now.date() and w[1] < f"{now:%H:%M}")}  # raspon je prošao


def is_night(now: datetime) -> bool:
    return now.hour >= m.NIGHT[0] or now.hour < m.NIGHT[1]


def opening_time(now: datetime) -> bool:
    start = now.replace(hour=OPENING[0], minute=OPENING[1], second=0, microsecond=0)
    return start <= now < start + timedelta(minutes=OPENING_MINUTES)


def keep_awake(on: bool) -> None:
    """Dok je laptop na punjaču, ne daj mu da zaspi; na bateriji vrijede obične postavke."""
    if sys.platform != "win32":
        return

    class Power(ctypes.Structure):
        _fields_ = [("ac", ctypes.c_ubyte), ("flag", ctypes.c_ubyte), ("pct", ctypes.c_ubyte),
                    ("sys", ctypes.c_ubyte), ("life", ctypes.c_ulong), ("full", ctypes.c_ulong)]

    p = Power()
    ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(p))
    flags = 0x80000000 | (0x00000001 if on and p.ac == 1 else 0)
    ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags))


def watchdog() -> None:
    while True:
        before = time.monotonic()
        time.sleep(15)
        if time.monotonic() - before > 60:  # laptop je spavao, program se nije zaglavio
            touch()
        idle = time.monotonic() - beat
        if idle > HANG_AFTER:
            say(f"Program se zaglavio ({idle:.0f} s) – gasim ga, zadatak će ga ponovno pokrenuti.")
            os._exit(1)


class Loop:
    def __init__(self, reader, topic: str | None, commands: str | None = None) -> None:
        self.commands = commands                  # topic za naredbe s mobitela
        self.inbox: queue.Queue[str] = queue.Queue()
        self.free: dict[date, list[m.Slot]] = {}  # zadnje viđeni slobodni termini po danu
        self.free_at: datetime | None = None      # kad su zadnji put pročitani svi dani
        self.answer_free = False                  # naredba „slobodno” čeka svježu provjeru
        self.reader, self.topic = reader, topic
        self.tracker = Tracker(topic)
        self.last_full = self.last_any = self.last_end = self.last_ping = float("-inf")
        self.fail_since: float | None = None
        self.error_sent = False
        self.blocked = 0
        self.wait_until = float("-inf")
        self.opened_on: date | None = None
        self.prio: dict = {}

    # --- raspored ---------------------------------------------------------------------
    def due(self, now: datetime, mono: float) -> str | None:
        """'sve' = svi dani, 'prioritet' = samo do zadnjeg prioritetnog dana, None = čekaj."""
        if mono < self.wait_until or mono - self.last_end < MIN_PAUSE:
            return None
        if CHECK_NOW.exists():
            CHECK_NOW.unlink(missing_ok=True)
            return "sve"
        if self.answer_free:
            return "sve"
        prio = priorities(now.date())
        changed = prio != self.prio
        self.prio = prio
        if opening_time(now) and self.opened_on != now.date():
            return "sve" if mono - self.last_any >= OPENING_EVERY else None
        every = WEEKDAY_EVERY if now.weekday() < 5 else WEEKEND_EVERY
        if mono - self.last_full >= every:
            return "sve"
        if prio and (changed or mono - self.last_any >= PRIORITY_EVERY):
            return "prioritet"
        return None

    # --- jedna provjera ---------------------------------------------------------------
    def check(self, what: str, now: datetime) -> None:
        started = time.monotonic()
        self.last_any = started
        if what == "sve":
            self.last_full = started
        today = now.date()
        last = today + timedelta(days=m.DAYS_AHEAD) if what == "sve" else max(self.prio)
        try:
            entries, courts, fetched = self.reader.read(today, last)
            missing = [m.fmt_day(d) for d in self._days(today, last) if d.isoformat() not in fetched]
            if missing:
                raise RuntimeError("nema podataka za " + ", ".join(missing))
            self._succeeded(what, today, last, entries, courts, time.monotonic() - started)
        except Blocked as exc:
            self._blocked(exc)
        except Exception as exc:
            self._failed(exc)
        if self.answer_free:  # i kad provjera ne uspije, odgovori zadnjim poznatim
            self._send_free()
        self.last_end = time.monotonic()
        touch()

    @staticmethod
    def _days(today: date, last: date) -> list[date]:
        return [today + timedelta(days=i) for i in range((last - today).days + 1)]

    def _succeeded(self, what, today, last, entries, courts, took) -> None:
        clock = f"{datetime.now(m.TZ):%H:%M}"

        def free(day: date, window=None) -> list[m.Slot]:
            slots = m.slots_for_day(entries, courts, day, False, window)
            return [s for s in slots if day != today or s.start > clock]

        days = self._days(today, last)
        prio_free = [s for d in days if d in self.prio for s in free(d, self.prio[d])]
        # termin u prioritetnom rasponu javlja se samo jednom, kao prioritet
        regular = [s for d in days if d.weekday() in m.WINDOWS for s in free(d)
                   if not (d in self.prio and in_window(s, self.prio[d]))]
        new_p, sent_p = self.tracker.update(PRIORITY_STATE, prio_free, True) if self.prio else (0, True)
        new_r, sent_r = self.tracker.update(REGULAR_STATE, regular, False)
        available = {slot_key(s) for d in days for s in m.slots_for_day(entries, courts, d, True)}
        self.tracker.check_gone(days, available, datetime.now(m.TZ))
        for d in days:
            self.free[d] = [s for s in prio_free + regular if s.start_utc.astimezone(m.TZ).date() == d]
        self.free = {d: s for d, s in self.free.items() if d >= today}
        if what == "sve":
            self.free_at = datetime.now(m.TZ)
        text = f"{what}: {len(days)} dana za {took:.0f} s, slobodno {len(prio_free) + len(regular)}"
        text += f", novo {new_p + new_r}"
        if self.prio:
            text += " | prioritet: " + ", ".join(
                f"{m.fmt_day(d)} {w[0]}–{w[1]}" for d, w in sorted(self.prio.items()))
        say(text)

        opened = {str(e.get("start_date", ""))[:10] for e in entries if e.get("slots")}
        if (today + timedelta(days=m.DAYS_AHEAD)).isoformat() in opened:
            if opening_time(datetime.now(m.TZ)) and self.opened_on != today:
                say("Novi dan je otvoren.")
                self.opened_on = today
        if self.blocked or self.error_sent:
            self._tell("✅ Padel – provjere opet rade", "Playtomic se opet normalno čita.")
        self.blocked, self.fail_since, self.error_sent = 0, None, False
        if what == "sve" and sent_p and sent_r and time.monotonic() - self.last_ping >= PING_EVERY:
            m.ping_alarm()
            self.last_ping = time.monotonic()

    def _tell(self, title: str, text: str, high: bool = False) -> None:
        try:
            m.notify(self.topic, title, text, high=high)
        except Exception as exc:
            say(f"Obavijest nije poslana: {type(exc).__name__}")

    def _blocked(self, exc: Exception) -> None:
        pause = BACKOFF[min(self.blocked, len(BACKOFF) - 1)]
        self.blocked += 1
        self.wait_until = time.monotonic() + pause
        say(f"Playtomic odbija provjere ({exc}) – sljedeća za {pause // 60} min.")
        if self.blocked == 1:
            self._tell("⚠️ Padel – Playtomic odbija provjere",
                       f"{exc}. Usporavam provjere i javit ću kad opet prorade.", high=True)

    def _failed(self, exc: Exception) -> None:
        text = (str(exc).splitlines() or [type(exc).__name__])[0][:200]
        say(f"Provjera nije uspjela: {text}")
        self.reader.close()  # svježi preglednik za sljedeći pokušaj
        self.wait_until = time.monotonic() + 30
        if m.is_network_error(exc):  # bez interneta se ionako ne može javiti
            return
        self.fail_since = self.fail_since or time.monotonic()
        if not self.error_sent and time.monotonic() - self.fail_since >= ERROR_AFTER:
            self._tell("❌ Padel – greška", f"Provjere ne uspijevaju već 10 minuta.\n{text}", high=True)
            self.error_sent = True

    # --- naredbe s mobitela --------------------------------------------------------------
    def _send(self, topic, title: str, text: str, buttons=None, **_) -> None:
        """Odgovor na naredbu ide tamo odakle je i stigla: u Telegram ili na ntfy topic."""
        config = m.load_config()
        if telegram.linked(config):
            telegram.send(config, title, text, buttons)
        else:
            m.notify(topic, title, text, buttons=buttons)

    def _reply(self, title: str, text: str) -> None:
        try:
            self._send(self.commands, title, text)
        except Exception as exc:
            say(f"Odgovor na naredbu nije poslan: {type(exc).__name__}")

    def _send_free(self) -> None:
        self.answer_free = False
        clock = datetime.now(m.TZ)
        slots = [s for day in self.free.values() for s in day if s.start_utc > clock]
        if not self.free_at:
            self._reply("Slobodno", "Još nemam nijednu uspješnu provjeru.")
            return
        when = f"Stanje u {self.free_at:%H:%M}"
        if self.free_at.date() != clock.date():
            when = f"Stanje od {m.fmt_day(self.free_at.date())} u {self.free_at:%H:%M}"
        if not slots:
            self._reply("Slobodno", f"Nema slobodnih termina u tvojim rasponima.\n{when}")
            return
        try:
            m.notify_slots(self.commands, "Slobodno", slots, note=when, send=self._send,
                           per=8 if telegram.linked(m.load_config()) else 3)
        except Exception as exc:
            say(f"Odgovor na naredbu nije poslan: {type(exc).__name__}")

    @staticmethod
    def _describe(item: dict) -> str:
        day = ("svaki tjedan " + m.DAY_NAMES[item["tjedno"]] if "tjedno" in item
               else m.fmt_day(date.fromisoformat(item["datum"])))
        return f"{day} {item['od']}–{item['do']}"

    def _priority_text(self) -> str:
        items = m.load_priorities()
        if not items:
            return "Nema prioritetnih dana."
        return "Prioriteti:\n" + "\n".join("• " + self._describe(i) for i in items)

    def _status(self, now: datetime) -> str:
        until = cmd.paused_until()
        if until:
            first = "Pauza je uključena" + ("." if until == cmd.FOREVER else
                                            f" do {m.fmt_day(date.fromisoformat(until))}")
        elif self.blocked:
            first = "Playtomic odbija provjere, pa su usporene."
        elif self.fail_since:
            first = "Zadnje provjere ne uspijevaju."
        else:
            first = "Praćenje radi." + (" Noću (23–7 h) ne provjerava." if is_night(now) else "")
        last = (f"Zadnja provjera svih dana: {self.free_at:%d.%m. %H:%M}" if self.free_at
                else "Od pokretanja još nema provjere.")
        return f"{first}\n{last}\n{self._priority_text()}"

    def command(self, message: str, now: datetime) -> None:
        c = cmd.parse(message, now.date())
        say(f"Naredba s mobitela: {c.name}")
        if c.error:
            self._reply("Nisam razumio", c.error)
        elif c.name == "slobodno":
            fresh = self.free_at and (now - self.free_at).total_seconds() < 90
            if fresh or cmd.paused_until() or is_night(now) or time.monotonic() < self.wait_until:
                self._send_free()
            else:
                self.answer_free = True
        elif c.name == "status":
            self._reply("Status", self._status(now))
        elif c.name == "pauza":
            cmd.set_pause(c.day)
            self._reply("Pauza", f"Nastavljam {m.fmt_day(c.day)} ujutro." if c.day
                        else "Traje dok ne pošalješ „nastavi”.")
        elif c.name == "nastavi":
            cmd.clear_pause()
            self._reply("Nastavljam", "Provjere kreću u 7 h." if is_night(now) else "Provjere opet rade.")
        elif c.name == "prati":
            self._add(c, now)
        elif c.name == "makni":
            self._remove(c)
        else:
            self._reply("Naredbe", cmd.HELP)

    @staticmethod
    def _save_priorities(items: list[dict]) -> None:
        m.PRIORITY_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")

    def _add(self, c: cmd.Command, now: datetime) -> None:
        weekday = c.weekday if c.weekday is not None else c.day.weekday()
        window = c.window or m.WINDOWS[weekday]
        field, value = ("tjedno", weekday) if c.weekly else (
            "datum", (c.day or cmd.next_weekday(weekday, now, window[1])).isoformat())
        item = {field: value, "od": window[0], "do": window[1]}
        self._save_priorities([i for i in m.load_priorities() if i.get(field) != value] + [item])
        text = f"{self._describe(item)}, provjera svake minute."
        if cmd.paused_until():
            text += "\nKreće tek nakon pauze."
        self._reply("Pratim", text)

    def _remove(self, c: cmd.Command) -> None:
        items = m.load_priorities()
        weekday = c.weekday if c.weekday is not None else c.day.weekday()
        weekly = [i for i in items if i.get("tjedno") == weekday]
        dated = sorted((i for i in items if "datum" in i and (
            i["datum"] == c.day.isoformat() if c.day
            else date.fromisoformat(i["datum"]).weekday() == weekday)), key=lambda i: i["datum"])
        hit = weekly if c.weekly else dated or ([] if c.day else weekly)
        if not hit:
            self._reply("Nije na popisu", self._priority_text())
            return
        items.remove(hit[0])
        self._save_priorities(items)
        self._reply("Maknuto", f"{self._describe(hit[0])}\n{self._priority_text()}")

    def _paused(self, now: datetime) -> bool:
        until = cmd.paused_until()
        if not until:
            return False
        if now.date().isoformat() < until:
            return True
        cmd.clear_pause()
        self._reply("Pauza je gotova", "Provjere opet rade.")
        return False

    def tick(self) -> None:
        now = datetime.now(m.TZ)
        while not self.inbox.empty():
            self.command(self.inbox.get(), now)
        if is_night(now):
            self.reader.close()
            return
        if self._paused(now):
            self.reader.close()
            self.tracker.forget()  # nakon pauze stara dojava „nije slobodan” nema smisla
            CHECK_NOW.unlink(missing_ok=True)
            return
        what = self.due(now, time.monotonic())
        if what:
            self.check(what, now)


class Phone:
    """Naredbe sluša u Telegramu ako je u postavkama token, inače na ntfy topicu."""

    def __init__(self, loop: Loop) -> None:
        self.loop, self.token, self.listener, self.problem = loop, "", None, ""

    def refresh(self) -> None:
        config = m.load_config()
        token = config.get("telegram_token")
        if token != self.token:
            if isinstance(self.listener, telegram.Listener):
                self.listener.stopped = True
            self.token = token
            if token:
                self.listener = telegram.Listener(token)
            elif not isinstance(self.listener, cmd.Listener):
                self.loop.commands = cmd.command_topic()
                self.listener = cmd.Listener(self.loop.commands)
            self.loop.inbox = self.listener.inbox
            self.listener.start()
        problem = getattr(self.listener, "problem", "")
        if problem != self.problem:
            self.problem = problem
            if problem:
                say(f"Naredbe s mobitela: {problem}")


def single_instance() -> socket.socket | None:
    s = socket.socket()
    if sys.platform == "win32":
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        s.bind(("127.0.0.1", INSTANCE_PORT))
        s.listen(5)
    except OSError:
        s.close()
        return None

    def answer() -> None:  # prozor „Padel prioriteti” se spaja samo da vidi radi li program
        while True:
            try:
                s.accept()[0].close()
            except OSError:
                return

    threading.Thread(target=answer, daemon=True).start()
    return s


def main() -> int:
    if not BACKGROUND:
        for stream in (sys.stdout, sys.stderr):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--minuta", type=float, help="radi samo ovoliko minuta (za probu)")
    ap.add_argument("--show", action="store_true", help="prikaži prozor preglednika")
    args = ap.parse_args()

    guard = single_instance()
    if not guard:
        if not BACKGROUND:
            print("Stalni program već radi.")
        return 0
    say("Stalno praćenje je pokrenuto.")
    threading.Thread(target=watchdog, daemon=True).start()
    reader = Reader(args.show)
    loop = Loop(reader, m.load_config().get("ntfy_topic"))
    phone = Phone(loop)
    ticks = 0
    end = time.monotonic() + args.minuta * 60 if args.minuta else float("inf")
    awake = float("-inf")
    try:
        while time.monotonic() < end:
            touch()
            if time.monotonic() - awake > 60:
                keep_awake(True)
                awake = time.monotonic()
                if BACKGROUND and LOG_FILE.stat().st_size > 1_000_000:
                    sys.stdout.close()
                    open_log()
            try:
                if ticks % 5 == 0:
                    phone.refresh()
                ticks += 1
                loop.tick()
            except Exception as exc:  # npr. OneDrive nakratko zaključa datoteku
                say(f"Neočekivana greška: {type(exc).__name__}: {exc}")
                loop.last_end = time.monotonic()
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        reader.close()
        keep_awake(False)
        guard.close()
        say("Stalno praćenje je zaustavljeno.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
