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
import socket
import threading
import time
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import padel_obavijest as m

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
PRIME_REAPPEAR_MIN = 30      # udarni termin koji se vrati nakon ovoliko minuta opet je nov
INSTANCE_PORT = 47653        # sprječava dva stalna programa istovremeno

PRIORITY_STATE = HERE / "stanje_prioritet.json"
REGULAR_STATE = HERE / "stanje.json"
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
            d = s.start_utc.astimezone(m.TZ).date()
            key = f"{d.isoformat()}|{s.start}|{s.court}"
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


def priorities(today: date) -> dict[date, tuple[str, str]]:
    args = argparse.Namespace(date=None)
    horizon = today + timedelta(days=m.DAYS_AHEAD)
    return {d: w for d, w in m.active_priorities(args, today) if d <= horizon}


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
    def __init__(self, reader, topic: str | None) -> None:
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

    def tick(self) -> None:
        now = datetime.now(m.TZ)
        if is_night(now):
            self.reader.close()
            return
        what = self.due(now, time.monotonic())
        if what:
            self.check(what, now)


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
