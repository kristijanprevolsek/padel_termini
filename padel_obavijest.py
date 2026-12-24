#!/usr/bin/env python3
"""Obavijest o slobodnim padel terminima u Padel Embassyju (Playtomic).

Program otvori javnu stranicu kluba u pravom pregledniku (Edge ili Chrome na
tvom računalu), prebaci tablicu na traženi dan, pročita slobodne termine koje
stranica prikaže i pošalje ti obavijest na mobitel preko aplikacije ntfy.
Ništa ne rezervira i ne zove Playtomic API izravno: čita samo ono što stranica
sama učita, kao da je otvoriš ti.

Primjeri:
    python padel_obavijest.py --test-notify          # probna obavijest
    python padel_obavijest.py --show --debug         # pokaži preglednik i spremi dijagnostiku
    python padel_obavijest.py --any --days-ahead 2   # bilo koji termin za 2 dana (test)
    python padel_obavijest.py --start-at 08:00       # pričekaj 8:00 pa javi termine za 7 dana
"""

from __future__ import annotations

import sys

if sys.stdout is None:  # pythonw.exe (Task Scheduler): bez konzole – sve odmah u zapis.txt
    import os as _os
    _log = open(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "zapis.txt"),
                "a", encoding="utf-8", errors="replace", buffering=1)
    sys.stdout = sys.stderr = _log
    print("\n--- pokrenuto bez konzole:", " ".join(sys.argv))

import argparse
import json
import os
import re
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urlparse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

# --- postavke -----------------------------------------------------------------
CLUB_URL = "https://playtomic.com/clubs/padel-embassy"
TENANT_ID = "2ea46d91-f7ed-4e4a-aa5c-392ee5995ad9"
# gumb na obavijesti s ostalim terminima: otvara klub u Playtomicu (može se promijeniti
# u postavke.json pod "link")
CLUB_LINK = f"https://playtomic.com/tenant/{TENANT_ID}"
# raspon početka termina po danu u tjednu (0 = pon ... 6 = ned); dan koji nije naveden se preskače
WORKDAY = ("17:00", "21:00")
WEEKEND = ("09:00", "12:00")
WINDOWS = {0: WORKDAY, 1: WORKDAY, 2: WORKDAY, 3: WORKDAY, 4: WORKDAY, 5: WEEKEND, 6: WEEKEND}
DURATION = 90               # minuta
DAYS_AHEAD = 7              # termini se otvaraju 7 dana unaprijed

TZ = ZoneInfo("Europe/Zagreb")
HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "postavke.json"
STATE_FILE = HERE / "stanje.json"     # termini javljeni u prethodnoj provjeri
LOCK_FILE = HERE / "provjera.lock"    # sprječava dvije provjere istovremeno
PRIORITY_FILE = HERE / "prioriteti.json"  # prioritetni dani (uređuje se u prioriteti.pyw)
NIGHT = (23, 7)                       # noću (23–7 h) se ne provjerava
FAIL_NOTIFY_AFTER = 3                 # grešku javi tek nakon ovoliko neuspjelih provjera zaredom
REAPPEAR_HOURS = 3                    # termin koji nestane pa se vrati unutar ovoliko sati nije "nov"
PRIORITY_REAPPEAR_MIN = 30            # isto, za prioritetnu provjeru (--date)
DEBUG_DIR = HERE / "debug"
DAY_NAMES = ["pon", "uto", "sri", "čet", "pet", "sub", "ned"]


@dataclass
class Slot:
    court: str
    start: str      # "HH:MM", zagrebačko vrijeme
    duration: int
    price: str
    resource_id: str = ""
    start_utc: datetime | None = None


def booking_url(slot: Slot) -> str:
    """Link koji otvara plaćanje točno ovog termina (u aplikaciji ako je instalirana, inače web)."""
    return "https://app.playtomic.com/payments?" + urlencode({
        "type": "CUSTOMER_MATCH", "tenant_id": TENANT_ID, "resource_id": slot.resource_id,
        "start": slot.start_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "duration": str(slot.duration), "sport_id": "PADEL",
    })


# --- obavijesti ---------------------------------------------------------------
def load_config() -> dict:
    if CONFIG_FILE.exists():
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
    return {}


def notify(topic: str | None, title: str, message: str, high: bool = False,
           buttons: list[tuple[str, str]] | None = None, urgent: bool = False,
           quiet: bool = False) -> None:
    """buttons: do 3 gumba (natpis, link) ispod obavijesti – samo za udarne termine.
    Dodir same obavijesti otvara aplikaciju ntfy (namjerno bez linka), pa termin biraš gumbom."""
    actions = "; ".join(f"view, {label.replace(',', ' ')}, {url}" for label, url in (buttons or [])[:3])
    print(f"\n=== {title} ===\n{message}\n")
    if not topic:
        print("(ntfy topic nije postavljen u postavke.json – obavijest nije poslana)")
        return
    r = requests.post(
        f"https://ntfy.sh/{topic}",
        data=message.encode("utf-8"),
        headers={
            "Title": title.encode("utf-8"),
            "Tags": "rotating_light,tennis" if urgent else "tennis",
            "Priority": "urgent" if urgent else "high" if high else "low" if quiet else "default",
            **({"Actions": actions.encode("utf-8")} if actions else {}),
        },
        timeout=15,
    )
    r.raise_for_status()
    print("Obavijest poslana.")


# --- čitanje podataka sa stranice ------------------------------------------------
def courts_from_html(html: str) -> dict[str, tuple[str, bool]]:
    """{resource_id: (naziv, je_li_double)} iz podataka ugrađenih u stranicu."""
    q = r'\\?"'  # navodnik, možda escapean unutar Next.js podataka
    pattern = (
        rf'{q}resourceId{q}:{q}([0-9a-f-]{{36}}){q},{q}name{q}:{q}(.*?){q},'
        rf'{q}sport{q}:{q}PADEL{q},{q}features{q}:\[(.*?)\]'
    )
    courts = {}
    for rid, name, features in re.findall(pattern, html):
        courts[rid] = (name.replace("\\/", "/"), "double" in features.lower())
    return courts


def find_availability(obj) -> list[dict]:
    """Iz bilo kojeg JSON odgovora izvuci zapise oblika {resource_id, start_date, slots:[...]}."""
    found = []
    if isinstance(obj, dict):
        rid = obj.get("resource_id") or obj.get("resourceId")
        if rid and isinstance(obj.get("slots"), list):
            found.append(obj)
        else:
            for v in obj.values():
                found += find_availability(v)
    elif isinstance(obj, list):
        for v in obj:
            found += find_availability(v)
    return found


def local_start(start_date: str, start_time: str) -> datetime:
    """Playtomic šalje vrijeme u UTC-u; pretvori u zagrebačko (zimi +1, ljeti +2)."""
    utc = datetime.fromisoformat(f"{start_date[:10]}T{start_time[:8]}").replace(tzinfo=ZoneInfo("UTC"))
    return utc.astimezone(TZ)


def slots_for_day(entries: list[dict], courts: dict, day: date, any_slot: bool,
                  window: tuple[str, str] | None = None) -> list[Slot]:
    lo, hi = ("00:00", "23:59") if any_slot else window or WINDOWS[day.weekday()]
    out = {}
    for e in entries:
        rid = e.get("resource_id") or e.get("resourceId")
        name, is_double = courts.get(rid, (rid[:8], True))
        if not is_double:
            continue
        for s in e["slots"]:
            try:
                start_dt = local_start(str(e.get("start_date", "")), str(s.get("start_time", "")))
            except ValueError:
                continue
            start = start_dt.strftime("%H:%M")
            dur = int(s.get("duration", 0))
            if start_dt.date() != day or dur != DURATION or not (lo <= start <= hi):
                continue
            out[(name, start)] = Slot(name, start, dur, str(s.get("price", "")), rid, start_dt)
    return sorted(out.values(), key=lambda s: (s.start, s.court))


# --- preglednik --------------------------------------------------------------------
def launch(p, show: bool, headless: bool):
    # Playtomic skrivenom (headless) pregledniku ne prikazuje termine, pa se otvara
    # normalan prozor; bez --show se postavi izvan ekrana da ne smeta.
    args = [] if show or headless else ["--window-position=-3000,-3000"]
    last = None
    for channel in ("msedge", "chrome", None):
        try:
            kwargs = {"headless": headless, "args": args}
            if channel:
                kwargs["channel"] = channel
            browser = p.chromium.launch(**kwargs)
            print(f"Preglednik: {channel or 'chromium (playwright)'}")
            return browser
        except Exception as exc:  # preglednik nije instaliran
            last = exc
    raise SystemExit(f"Ne mogu pokrenuti preglednik: {last}")


DATE_RE_JS = r"/[^\s,\d]{2,12},\s*\d{1,2}\.?\s*[^\s\d]{2,12}/"

DATE_LABEL_JS = r"""() => {
  // najmanji element čiji tekst sadrži datum iznad tablice, npr. "sub, 21. stu" ili "Sat, 21 Nov"
  const re = """ + DATE_RE_JS + r""";
  let best = null;
  for (const el of document.querySelectorAll('body *')) {
    if (!el.offsetWidth) continue;
    const t = (el.innerText || '').trim();
    if (t.length > 40 || !re.test(t)) continue;
    if (!best || best.contains(el)) best = el;
  }
  if (!best) return null;
  // strelica za sljedeći dan = prvi gumb samo s ikonom (bez teksta) iza natpisa
  // referentna točka je sam tekst s brojem dana (ne cijeli blok, koji može sadržavati i strelice)
  const walker = document.createTreeWalker(best, NodeFilter.SHOW_TEXT);
  let ref = best;
  for (let n = walker.nextNode(); n; n = walker.nextNode()) if (/\d/.test(n.textContent)) { ref = n; break; }
  const iconOnly = b => b.offsetWidth > 0 && !/[\p{L}\d]/u.test(b.innerText || '') && !b.contains(ref);
  document.querySelectorAll('[data-padel-next]').forEach(b => b.removeAttribute('data-padel-next'));
  let box = best.parentElement;
  for (let i = 0; i < 5 && box; i++, box = box.parentElement) {
    const after = [...box.querySelectorAll('button,[role=button],a')].filter(iconOnly)
      .filter(b => ref.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    if (after.length) {
      after[0].setAttribute('data-padel-next', '1');
      break;
    }
  }
  return best.innerText.trim().match(re)[0];
}"""

DATE_AREA_JS = r"""() => {
  const re = """ + DATE_RE_JS + r""";
  let best = null;
  for (const el of document.querySelectorAll('body *')) {
    const t = (el.innerText || '').trim();
    if (t.length <= 40 && re.test(t) && (!best || best.contains(el))) best = el;
  }
  let box = best;
  for (let i = 0; i < 3 && box && box.parentElement; i++) box = box.parentElement;
  return box ? box.outerHTML.slice(0, 3000) : 'datum nije pronađen';
}"""


def accept_cookies(page) -> None:
    for label in ("Accept all", "Accept", "Prihvati sve", "Prihvati", "Allow all", "Agree"):
        btn = page.get_by_role("button", name=re.compile(rf"^\s*{label}", re.I))
        try:
            if btn.count() and btn.first.is_visible():
                btn.first.click()
                page.wait_for_timeout(1000)
                return
        except Exception:
            pass


def click_next_day(page) -> str | None:
    """Klikni strelicu za sljedeći dan; vrati natpis datuma nakon klika."""
    if page.evaluate(DATE_LABEL_JS) is None or not page.locator("[data-padel-next='1']").count():
        return None
    arrow = page.locator("[data-padel-next='1']").first
    try:
        arrow.click(timeout=10000)
    except Exception:
        # strelicu je nešto prekrilo (npr. banner kolačića) – makni ga i klikni ponovno
        accept_cookies(page)
        page.keyboard.press("Escape")
        page.evaluate(DATE_LABEL_JS)
        page.locator("[data-padel-next='1']").first.click(timeout=10000, force=True)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(800)
    return page.evaluate(DATE_LABEL_JS)


def read_page(target: date, show: bool, debug: bool,
              headless: bool = False) -> tuple[list[dict], dict, str, set[str]]:
    """Vrati (zapisi o terminima, tereni, prikazani dan, datumi za koje je stranica dobila
    odgovor – i kad je prazan, npr. navečer za danas ili prije 8:00 za dan +7)."""
    from playwright.sync_api import sync_playwright

    responses: list[tuple[str, object]] = []
    fetched: set[str] = set()

    def on_response(resp):
        if debug and "availability" in resp.url:
            print(f"  [{resp.status}] {resp.url[:120]}")
        if "json" not in resp.headers.get("content-type", ""):
            return
        try:
            data = resp.json()
            responses.append((resp.url, data))
            if "availability" in resp.url and resp.ok:
                fetched.update(parse_qs(urlparse(resp.url).query).get("date", []))
        except Exception:
            pass

    with sync_playwright() as p:
        browser = launch(p, show, headless)
        ctx = browser.new_context(locale="hr-HR", timezone_id="Europe/Zagreb",
                                  viewport={"width": 1366, "height": 900})
        page = ctx.new_page()
        page.on("response", on_response)
        page.goto(CLUB_URL, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=30000)
        except Exception:
            pass
        accept_cookies(page)
        label = page.evaluate(DATE_LABEL_JS)
        print(f"Prikazani dan: {label}")

        clicks = (target - datetime.now(TZ).date()).days
        for _ in range(max(clicks, 0)):
            try:
                label = click_next_day(page)
            except Exception as exc:  # zadrži dane koji su već pročitani
                print(f"Pomicanje na sljedeći dan nije uspjelo: {str(exc).splitlines()[0]}")
                break
            if label is None:
                print("Ne mogu pronaći strelicu za sljedeći dan.")
                if debug:
                    print("--- HTML oko datuma ---\n" + page.evaluate(DATE_AREA_JS) + "\n---")
                break
        print(f"Nakon pomicanja ({clicks}x): {label}")

        html = page.content()
        if debug:
            DEBUG_DIR.mkdir(exist_ok=True)
            page.screenshot(path=str(DEBUG_DIR / "stranica.png"), full_page=True)
            (DEBUG_DIR / "stranica.html").write_text(html, encoding="utf-8")
            (DEBUG_DIR / "odgovori.json").write_text(
                json.dumps([{"url": u, "data": d} for u, d in responses], ensure_ascii=False,
                           indent=1)[:5_000_000], encoding="utf-8")
            print(f"Dijagnostika spremljena u {DEBUG_DIR}")
        browser.close()

    entries = []
    for url, data in responses:
        found = find_availability(data)
        entries += found
        if debug:
            days = sorted({str(e.get("start_date", "?"))[:10] for e in found})
            print(f"  JSON {url[:110]} -> termina: {len(found)} {days if found else ''}")
    fetched |= {str(e.get("start_date", ""))[:10] for e in entries}
    return entries, courts_from_html(html), label or "", fetched


# --- glavni dio ------------------------------------------------------------------------
def wait_until(hhmm: str) -> None:
    h, m = map(int, hhmm.split(":"))
    target = datetime.now(TZ).replace(hour=h, minute=m, second=5, microsecond=0)
    while (left := (target - datetime.now(TZ)).total_seconds()) > 0:
        print(f"Čekam do {hhmm} ({left:.0f} s)...", end="\r")
        time.sleep(min(left, 20))
    print()


def fmt_day(d: date) -> str:
    return f"{DAY_NAMES[d.weekday()]} {d.strftime('%d.%m.')}"


MAX_NOTIFICATIONS = 5  # najviše obavijesti po provjeri (ostatak ide popisom u zadnjoj)


def is_prime(s: Slot) -> bool:
    """Udarni termin: pon–pet s početkom 17–21 h. Samo oni dobivaju gumb s linkom."""
    return s.start_utc.astimezone(TZ).weekday() < 5 and WORKDAY[0] <= s.start <= WORKDAY[1]


def notify_slots(topic: str | None, title: str, slots: list[Slot], priority: bool = False,
                 note: str = "", send=None, per: int = 3) -> None:
    """Udarni termini po 3 u obavijesti (ntfy dopušta 3 gumba), svaki s gumbom za plaćanje tog
    terena; ostali (vikend) u jednoj obavijesti samo kao popis, bez gumba.
    send i per mijenjaju način slanja i broj termina po poruci (odgovori u Telegramu)."""
    send = send or notify
    slots = sorted(slots, key=lambda s: (s.start_utc, s.court))
    tail = f"\n{note}" if note else ""
    # prioritetna provjera: svi termini s gumbom i hitnom obavijesti
    prime = slots if priority else [s for s in slots if is_prime(s)]
    other = [] if priority else [s for s in slots if not is_prime(s)]

    def describe(s: Slot) -> tuple[str, str]:
        d = s.start_utc.astimezone(TZ).date()
        court = s.court.split(" ///")[0]
        short = court.replace("Court ", "C")
        return f"{fmt_day(d)} {s.start} – {court}", f"{DAY_NAMES[d.weekday()]} {s.start} {short}"

    chunks = [prime[i:i + per] for i in range(0, len(prime), per)]
    if len(chunks) > MAX_NOTIFICATIONS:  # previše – ostatak udarnih ide u popis bez gumba
        other = [s for c in chunks[MAX_NOTIFICATIONS:] for s in c] + other
        chunks = chunks[:MAX_NOTIFICATIONS]
    for i, chunk in enumerate(chunks, 1):
        lines, buttons = [], []
        for s in chunk:
            text, label = describe(s)
            lines.append(f"🔥 {text}")
            buttons.append((label, booking_url(s)))
        suffix = f" ({i}/{len(chunks)})" if len(chunks) > 1 else ""
        send(topic, title + suffix, "\n".join(lines) + tail, buttons=buttons, urgent=priority)
    if other:
        club = load_config().get("link", CLUB_LINK)
        send(topic, f"{title} – ostali", "\n".join("🎾 " + describe(s)[0] for s in other) + tail,
             buttons=[("Otvori klub", club)])


# --- praćenje svakih 10 minuta -------------------------------------------------------
def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def acquire_lock() -> bool:
    for _ in range(2):
        try:
            os.close(os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return True
        except FileExistsError:
            # zaostala brava od srušene provjere
            if time.time() - LOCK_FILE.stat().st_mtime < 15 * 60:
                return False
            LOCK_FILE.unlink(missing_ok=True)
    return False


def wait_for_internet(seconds: int = 90) -> bool:
    """Nakon buđenja iz sleepa ili prekida Wi-Fija pričekaj da mreža proradi."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            requests.head("https://playtomic.com", timeout=5)
            return True
        except requests.RequestException:
            if time.monotonic() >= deadline:
                return False
            time.sleep(10)


def is_network_error(exc: Exception) -> bool:
    return "net::ERR_" in str(exc) or isinstance(exc, requests.RequestException)


def ping_alarm() -> None:
    """Javi vanjskom servisu (healthchecks.io) da provjera radi; kad javljanja stanu, on šalje
    alarm. Adresa je u postavke.json pod "alarm_url"; bez nje se ništa ne šalje."""
    url = load_config().get("alarm_url")
    if not url:
        return
    try:
        requests.get(url, timeout=10).raise_for_status()
    except requests.RequestException as exc:
        print(f"Alarm servis nije dostupan: {type(exc).__name__}")


def record_failure(topic: str | None, state: dict, message: str) -> None:
    """Grešku javi tek kad se ponovi FAIL_NOTIFY_AFTER puta zaredom (jednom, dok ne proradi)."""
    state["failures"] = state.get("failures", 0) + 1
    print(f"Neuspjela provjera {state['failures']}. zaredom: {message}")
    if state["failures"] == FAIL_NOTIFY_AFTER:
        try:
            notify(topic, "❌ Padel – greška",
                   f"Zadnjih {FAIL_NOTIFY_AFTER} provjera nije uspjelo.\n{message}", high=True)
        except Exception as exc:
            print(f"Ni obavijest o grešci nije poslana: {exc}")
    save_state(state)


def load_priorities() -> list[dict]:
    """[{"datum": "2026-12-18", "od": "18:00", "do": "21:00"},
    {"tjedno": 0, "od": "20:00", "do": "21:30"}, ...]; tjedno: 0 = svaki ponedjeljak."""
    try:
        items = json.loads(PRIORITY_FILE.read_text(encoding="utf-8-sig"))
        return [i for i in items if {"od", "do"} <= set(i) and ("datum" in i or "tjedno" in i)]
    except (OSError, ValueError):
        return []


def active_priorities(args, today: date) -> list[tuple[date, tuple[str, str]]]:
    """Prioritetni dani koji još nisu prošli (prošle odmah briše iz prioriteti.json)."""
    if args.date:
        items = [{"datum": args.date, "od": args.time_from, "do": args.time_to}]
    else:
        items = load_priorities()
        keep = [i for i in items if "tjedno" in i or i["datum"] >= today.isoformat()]
        if len(keep) != len(items):
            PRIORITY_FILE.write_text(json.dumps(keep, ensure_ascii=False, indent=1), encoding="utf-8")
        items = keep
    days: dict[date, tuple[str, str]] = {}
    for i in items:  # tjedni: svaki takav dan dokle Playtomic otvara termine
        for n in range(DAYS_AHEAD + 1):
            d = today + timedelta(days=n)
            if d.weekday() == i.get("tjedno"):
                days[d] = (i["od"], i["do"])
    for i in items:  # točan datum ima prednost pred tjednim
        if i.get("datum", "") >= today.isoformat():
            days[date.fromisoformat(i["datum"])] = (i["od"], i["do"])
    return sorted(days.items())


def watch(args, topic: str | None) -> int:
    global STATE_FILE, LOCK_FILE
    if args.date or args.priority:  # prioritetna provjera ima svoje stanje i bravu
        STATE_FILE = HERE / "stanje_prioritet.json"
        LOCK_FILE = HERE / "prioritet.lock"
    now = datetime.now(TZ)
    if not args.start_at and (now.hour >= NIGHT[0] or now.hour < NIGHT[1]):
        print("Noć je – preskačem provjeru.")
        return 0
    if args.priority and not args.date:
        horizon = now.date() + timedelta(days=args.days_ahead)
        if not any(d <= horizon for d, _ in active_priorities(args, now.date())):
            print("Nema aktivnih prioritetnih dana.")
            return 0
    if not acquire_lock():
        print("Druga provjera je upravo u tijeku – preskačem.")
        return 0
    try:
        return _watch(args, topic)
    finally:
        LOCK_FILE.unlink(missing_ok=True)


def _watch(args, topic: str | None) -> int:
    if args.start_at:
        wait_until(args.start_at)
    state = load_state()
    if not wait_for_internet():
        print("Nema interneta – preskačem provjeru.")
        return 0

    now = datetime.now(TZ)
    today = now.date()
    windows: dict[date, tuple[str, str]] = {}
    priority = bool(args.date or args.priority)
    if priority:
        horizon = today + timedelta(days=args.days_ahead)  # dalje Playtomic još nije otvorio
        pr = active_priorities(args, today)
        windows = {d: w for d, w in pr if d <= horizon}
        for d, w in pr:
            note = "" if d <= horizon else " (još nije otvoren – čeka)"
            print(f"PRIORITET: {fmt_day(d)}, početak {w[0]}–{w[1]}{note}")
        if not windows:
            print("Nema aktivnih prioritetnih dana.")
            return 0
        days = sorted(windows)
        last = days[-1]
    else:
        last = today + timedelta(days=args.days_ahead)
        days = [today + timedelta(days=i) for i in range(args.days_ahead + 1)]
        days = [d for d in days if args.any or d.weekday() in WINDOWS]

    deadline = time.monotonic() + args.retry_minutes * 60
    attempts = 0
    while True:
        attempts += 1
        try:
            entries, courts, label, fetched = read_page(last, args.show, args.debug, args.headless)
            error = None
        except Exception as exc:
            if is_network_error(exc):
                print(f"Mreža je pala tijekom provjere – preskačem ({str(exc).splitlines()[0]}).")
                return 0
            entries, courts, label, fetched = [], {}, "", set()
            error = f"Program nije uspio pročitati stranicu: {str(exc).splitlines()[0]}"
        have = [d for d in days if d.isoformat() in fetched]
        with_slots = {str(e.get("start_date", ""))[:10] for e in entries}
        if not have and attempts < 2:  # jedan ponovni pokušaj prije nego što se računa kao greška
            print("Nisam dobio podatke – pokušavam ponovno za 30 s.")
            time.sleep(30)
            continue
        # u 8:00 pričekaj da se otvori zadnji dan
        if (not args.start_at or not days or days[-1].isoformat() in with_slots
                or time.monotonic() >= deadline):
            break
        print("Novi dan još nije otvoren – pokušavam ponovno za 20 s.")
        time.sleep(20)

    if not have:
        record_failure(topic, state, error or f"Nisam uspio pročitati termine (prikazano: {label}).")
        return 1

    # seen: {"datum|HH:MM|teren": zadnji put viđen (unix vrijeme)}
    seen: dict[str, float] = state.get("seen", {})
    if not seen and "slots" in state:  # prijelaz sa starog oblika stanja – bez ponovnog javljanja
        seen = {f"{d}|{k}": time.time() for d, ks in state["slots"].items() for k in ks}
    ts = time.time()
    present: list[str] = []
    new_slots: list[Slot] = []
    for d in have:
        slots = slots_for_day(entries, courts, d, args.any, windows.get(d))
        if d == today:  # termini koji su već počeli
            slots = [s for s in slots if s.start > now.strftime("%H:%M")]
        new = []
        for s in slots:
            key = f"{d.isoformat()}|{s.start}|{s.court}"
            present.append(key)
            reappear = PRIORITY_REAPPEAR_MIN * 60 if priority else REAPPEAR_HOURS * 3600
            if ts - seen.get(key, 0) > reappear:
                new.append(s)
        print(f"{fmt_day(d)}: slobodno {len(slots)}, novo {len(new)}")
        new_slots += new
    missing = [fmt_day(d) for d in days if d not in have]
    if missing:
        print(f"Nema podataka za: {', '.join(missing)}")

    sent = True
    if new_slots:
        try:
            if priority:
                notify_slots(topic, f"🚨 PRIORITET – slobodan termin ({DURATION} min)", new_slots,
                             priority=True)
            else:
                notify_slots(topic, f"🆕 Padel – novi termini ({DURATION} min)", new_slots)
        except Exception as exc:  # termini ostaju "novi" pa se javljaju u idućoj provjeri
            print(f"Obavijest nije poslana, pokušat ću u idućoj provjeri: {exc}")
            sent = False
    else:
        print("Nema novih termina.")

    new_keys = {f"{s.start_utc.astimezone(TZ).date().isoformat()}|{s.start}|{s.court}"
                for s in new_slots}
    for key in present:
        if sent or key not in new_keys:
            seen[key] = ts
    state["seen"] = {k: v for k, v in seen.items() if k[:10] >= today.isoformat()}
    state.pop("slots", None)
    state.pop("last_error_notified", None)
    state["failures"] = 0
    save_state(state)
    if not priority and sent:  # prioritetna ne smije prikriti da je redovna stala
        ping_alarm()
    return 0


def start_log(path: Path) -> None:
    """Preusmjeri ispis u datoteku (pythonw.exe iz Task Schedulera nema konzolu)."""
    if not path.is_absolute():  # Task Scheduler pokreće program iz drugog foldera
        path = HERE / path
    if path.exists() and path.stat().st_size > 1_000_000:  # drži zapis malim
        tail = path.read_bytes()[-300_000:]
        path.write_bytes(tail[tail.find(b"\n") + 1:])
    f = open(path, "a", encoding="utf-8", errors="replace", buffering=1)
    sys.stdout = sys.stderr = f
    print(f"\n--- {datetime.now(TZ):%Y-%m-%d %H:%M:%S}  {' '.join(sys.argv[1:])}")


def main() -> int:
    # Windows konzola/datoteka inače ne zna ispisati emoji i hrvatska slova
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # pythonw.exe nema konzolu (stdout je None)
            pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days-ahead", type=int, default=DAYS_AHEAD, help="za koliko dana unaprijed")
    ap.add_argument("--any", action="store_true", help="bilo koji dan i sat (za testiranje)")
    ap.add_argument("--start-at", help="pričekaj do HH:MM pa kreni (npr. 08:00)")
    ap.add_argument("--retry-minutes", type=int, default=5,
                    help="ako termini još nisu otvoreni, pokušavaj ovoliko minuta")
    ap.add_argument("--show", action="store_true", help="prikaži prozor preglednika")
    ap.add_argument("--headless", action="store_true",
                    help="skriveni preglednik (Playtomic mu možda ne prikaže termine)")
    ap.add_argument("--debug", action="store_true", help="spremi screenshot i podatke u mapu debug")
    ap.add_argument("--log", help="ispis dodaj u ovu datoteku (za pokretanje iz Task Schedulera)")
    ap.add_argument("--date", help="uz --watch: prioritetno prati samo ovaj datum (YYYY-MM-DD), "
                                   "hitne obavijesti s gumbom za svaki teren")
    ap.add_argument("--from", dest="time_from", default="17:00", help="uz --date: najraniji početak")
    ap.add_argument("--to", dest="time_to", default="21:00", help="uz --date: najkasniji početak")
    ap.add_argument("--priority", action="store_true",
                    help="uz --watch: prati prioritetne dane iz prioriteti.json (aplikacija prioriteti.pyw)")
    ap.add_argument("--watch", action="store_true",
                    help="provjeri sve dane do --days-ahead i javi samo NOVE termine")
    ap.add_argument("--test-notify", action="store_true", help="pošalji probnu obavijest i izađi")
    args = ap.parse_args()
    if args.log:
        start_log(Path(args.log))

    topic = load_config().get("ntfy_topic")
    if args.test_notify:
        notify(topic, "🎾 Padel – probna obavijest", "Obavijesti rade!")
        return 0
    if args.watch:
        return watch(args, topic)

    if args.start_at:
        wait_until(args.start_at)
    target = datetime.now(TZ).date() + timedelta(days=args.days_ahead)
    if not args.any and target.weekday() not in WINDOWS:
        print(f"{fmt_day(target)} se ne prati – ništa za javiti.")
        return 0

    deadline = time.monotonic() + args.retry_minutes * 60
    try:
        while True:
            entries, courts, label, _ = read_page(target, args.show, args.debug, args.headless)
            day_entries = [e for e in entries if str(e.get("start_date", ""))[:10] == target.isoformat()]
            if day_entries or time.monotonic() >= deadline:
                break
            print("Termini za taj dan još nisu učitani/otvoreni – pokušavam ponovno za 20 s.")
            time.sleep(20)
    except Exception as exc:
        notify(topic, "❌ Padel – greška", f"Program nije uspio pročitati stranicu: {exc}", high=True)
        raise

    print(f"Tereni: {', '.join(n + (' (double)' if d else '') for n, d in courts.values()) or '?'}")
    print(f"Zapisa o terminima: {len(entries)}, za {target}: {len(day_entries)}")

    if not day_entries:
        notify(topic, "❌ Padel – nema podataka",
               f"Nisam uspio pročitati termine za {fmt_day(target)} (prikazano: {label}). "
               "Pokreni s --show --debug i pošalji mapu debug.", high=True)
        return 1

    slots = slots_for_day(entries, courts, target, args.any)
    if not slots:
        rng = "" if args.any else ", početak {}–{}".format(*WINDOWS[target.weekday()])
        notify(topic, "🎾 Padel – nema slobodnih termina",
               f"{fmt_day(target)}: nema slobodnog double terena ({DURATION} min{rng}).")
        return 0

    notify_slots(topic, f"🎾 Padel – slobodni termini ({DURATION} min)", slots)
    return 0


if __name__ == "__main__":
    sys.exit(main())
