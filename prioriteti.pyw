"""Padel prioriteti – prozor za uređivanje prioritetnih dana.

Dvoklik na ovu datoteku otvara prozor u kojem:
  * u kalendaru odabereš dan i raspon početka termina koji te posebno zanima,
  * brišeš dane koji ti više ne trebaju (prošli se brišu sami),
  * jednim klikom uključiš stalno praćenje (padel_stalno.py) ili se vratiš na stare zadatke,
  * pokreneš provjeru odmah i vidiš zadnje zapise.

Popis se sprema u prioriteti.json; stalni program ga čita svake sekunde.
"""

from __future__ import annotations

import ctypes
import json
import re
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import font as tkfont
from tkinter import messagebox, ttk

import padel_naredbe as cmd
import padel_telegram as telegram

HERE = Path(__file__).resolve().parent
PRIORITY_FILE = HERE / "prioriteti.json"
LOG_FILE = HERE / "zapis_stalno.txt"
SCRIPT = HERE / "padel_stalno.py"
CHECK_NOW = HERE / "provjeri_sad"
TASK = "Padel stalno"
OLD_TASKS = ["Padel provjera", "Padel obavijest", "Padel prioritet"]
INSTANCE_PORT = 47653  # isti kao u padel_stalno.py
DAY_NAMES = ["pon", "uto", "sri", "čet", "pet", "sub", "ned"]
TIMES = [f"{h:02d}:{m:02d}" for h in range(7, 24) for m in (0, 30)]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def pythonw() -> str:
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


def fmt(d: date) -> str:
    return f"{DAY_NAMES[d.weekday()]} {d.strftime('%d.%m.%Y.')}"


def load() -> list[dict]:
    try:
        items = json.loads(PRIORITY_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    today = date.today().isoformat()
    items = [i for i in items if {"od", "do"} <= set(i)]
    weekly = sorted((i for i in items if "tjedno" in i), key=lambda i: i["tjedno"])
    dated = sorted((i for i in items if i.get("datum", "") >= today), key=lambda i: i["datum"])
    return weekly + dated


def save(items: list[dict]) -> None:
    PRIORITY_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")


def ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def powershell(cmd: str) -> str:
    """Pokreni naredbe; vrati tekst greške (prazno = uspjelo)."""
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                        "$ErrorActionPreference = 'Stop'\n" + cmd],
                       capture_output=True, text=True, creationflags=NO_WINDOW)
    return (r.stderr or "").strip() or ("" if r.returncode == 0 else f"kod {r.returncode}")


def old_tasks(verb: str) -> str:
    names = ", ".join(ps_quote(t) for t in OLD_TASKS)
    return (f"foreach ($n in {names}) {{ if (Get-ScheduledTask $n -ErrorAction SilentlyContinue) "
            f"{{ {verb}-ScheduledTask $n | Out-Null }} }}\n")


def enable_continuous() -> str:
    """Postavi i pokreni stalni program pa tek onda isključi (ne briši) stare zadatke.
    Zadatak se javlja svakih 5 min samo da ponovno pokrene program ako je stao."""
    return powershell(f"""
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$a = New-ScheduledTaskAction -Execute {ps_quote(pythonw())} -Argument '{SCRIPT.name}' -WorkingDirectory {ps_quote(str(HERE))}
$t = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
if (Get-ScheduledTask {ps_quote(TASK)} -ErrorAction SilentlyContinue) {{ Stop-ScheduledTask {ps_quote(TASK)} }}
Register-ScheduledTask -TaskName {ps_quote(TASK)} -Action $a -Trigger $t -Settings $set -Force | Out-Null
Start-ScheduledTask {ps_quote(TASK)}
""" + old_tasks("Disable"))


def restore_old() -> str:
    return powershell(old_tasks("Enable") + f"""
if (Get-ScheduledTask {ps_quote(TASK)} -ErrorAction SilentlyContinue) {{
  Stop-ScheduledTask {ps_quote(TASK)}
  Disable-ScheduledTask {ps_quote(TASK)} | Out-Null
}}
""")


def running() -> bool:
    """Stalni program dok radi drži zauzet lokalni port."""
    try:
        socket.create_connection(("127.0.0.1", INSTANCE_PORT), timeout=1).close()
        return True
    except OSError:
        return False


# --- izgled -------------------------------------------------------------------------------
COURT = "#1B4FA0"      # plava podloge terena
COURT_DARK = "#143C7B"
BALL = "#D9F04A"       # žuta loptice: samo za ono što je aktivno
INK = "#1C2738"
MUTED = "#5F6B7D"
LINE = "#D8DEE8"
PAGE = "#EEF2F7"
CARD = "#FFFFFF"
SOFT = "#E3EBF7"
RED = "#B3261E"
OPEN_DAYS = 7          # Playtomic otvara termine ovoliko dana unaprijed
PRESETS = [("17:00", "21:00"), ("18:00", "21:00"), ("20:00", "21:30"), ("09:00", "12:00")]


def sharp_text() -> None:
    """Bez ovoga Windows na većem mjerilu razvuče i zamuti prozor."""
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass


def log_tail(size: int = 12_000) -> list[str]:
    try:
        with open(LOG_FILE, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - size))
            return f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


def summary(lines: list[str]) -> tuple[str, bool]:
    """Zadnja provjera običnim riječima; drugo polje je True kad nešto nije u redu."""
    today = date.today().isoformat()
    for line in reversed(lines):
        m = re.match(r"(\d{4}-\d\d-\d\d) (\d\d:\d\d):\d\d  (.*)", line)
        if not m:
            continue
        when = m[2] if m[1] == today else f"{fmt(date.fromisoformat(m[1]))} u {m[2]}"
        ok = re.match(r"(?:sve|prioritet): .*slobodno (\d+), novo (\d+)", m[3])
        if ok:
            free = "nema slobodnih termina" if ok[1] == "0" else f"slobodnih termina: {ok[1]}"
            return f"Zadnja provjera {when}, {free}", False
        if "nije uspjela" in m[3]:
            return f"Provjera {when} nije uspjela, program pokušava ponovno", True
        if "odbija provjere" in m[3]:
            return f"Playtomic od {when} odbija provjere, program je usporio", True
    return "Još nema nijedne provjere", False


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Padel prioriteti")
        self.configure(bg=PAGE)
        self.k = max(1.0, self.winfo_fpixels("1i") / 96)
        family = "Segoe UI" if "Segoe UI" in tkfont.families() else "Inter"
        self.f = {name: tkfont.Font(family=family, size=size, weight=weight) for name, size, weight in (
            ("title", 16, "bold"), ("head", 11, "bold"), ("body", 10, "normal"),
            ("strong", 10, "bold"), ("small", 9, "normal"))}
        self.geometry(f"{self.px(560)}x{self.px(740)}")
        self.minsize(self.px(520), self.px(620))
        self._style()

        self.items = load()
        self.selected = date.today() + timedelta(days=OPEN_DAYS)
        self.alive: bool | None = None
        self.busy = False

        self._header()
        body = tk.Frame(self, bg=PAGE)
        body.pack(fill="both", expand=True, padx=self.px(16), pady=self.px(14))
        self._picker(body)
        self._list(body)
        self._footer(body)

        self.pick(self.selected)
        self.refresh_list()
        threading.Thread(target=self._poll, daemon=True).start()
        self.refresh_status()

    # --- pomoćno ---------------------------------------------------------------------
    def px(self, n: float) -> int:
        return round(n * self.k)

    def _style(self) -> None:
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure("TCombobox", fieldbackground=CARD, background=CARD, foreground=INK,
                     bordercolor=LINE, lightcolor=CARD, darkcolor=CARD, arrowcolor=COURT,
                     padding=self.px(5))
        st.map("TCombobox", fieldbackground=[("readonly", CARD)], foreground=[("readonly", INK)],
               selectbackground=[("readonly", CARD)], selectforeground=[("readonly", INK)],
               bordercolor=[("focus", COURT)])
        self.option_add("*TCombobox*Listbox.font", self.f["body"])
        self.option_add("*TCombobox*Listbox.selectBackground", COURT)

    def text(self, parent, text="", font="body", fg=INK, **kw) -> tk.Label:
        return tk.Label(parent, text=text, font=self.f[font], fg=fg, bg=parent["bg"], anchor="w", **kw)

    def button(self, parent, text, command, kind="quiet") -> tk.Button:
        bg, fg, over = {"main": (COURT, "white", COURT_DARK), "quiet": (SOFT, COURT_DARK, "#D2DFF2"),
                        "bare": (parent["bg"], MUTED, SOFT)}[kind]
        b = tk.Button(parent, text=text, command=command, bg=bg, fg=fg, activebackground=over,
                      activeforeground=fg, font=self.f["strong" if kind == "main" else "body"],
                      relief="flat", bd=0, cursor="hand2", padx=self.px(12), pady=self.px(6),
                      highlightthickness=self.px(2), highlightbackground=parent["bg"],
                      highlightcolor=COURT_DARK, disabledforeground=MUTED)
        b.bind("<Enter>", lambda _: b["state"] == "normal" and b.config(bg=over))
        b.bind("<Leave>", lambda _: b.config(bg=bg))
        return b

    def card(self, parent, **pack) -> tk.Frame:
        outer = tk.Frame(parent, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        outer.pack(fill="x", **pack)
        inner = tk.Frame(outer, bg=CARD)
        inner.pack(fill="both", expand=True, padx=self.px(14), pady=self.px(12))
        return inner

    # --- zaglavlje: radi li program -----------------------------------------------------
    def _header(self) -> None:
        top = tk.Frame(self, bg=COURT)
        top.pack(fill="x")
        row = tk.Frame(top, bg=COURT)
        row.pack(fill="x", padx=self.px(18), pady=(self.px(14), 0))
        self.text(row, "Padel prioriteti", "title", "white").pack(side="left")
        d = self.px(12)
        self.dot = tk.Canvas(row, width=d, height=d, bg=COURT, highlightthickness=0)
        self.dot_id = self.dot.create_oval(1, 1, d - 1, d - 1, fill=COURT, outline="white")
        self.state = self.text(row, "Provjeravam…", "strong", "white")
        self.state.pack(side="right")
        self.dot.pack(side="right", padx=self.px(8))
        self.last = self.text(top, "", "body", "#DCE7F8")
        self.last.pack(fill="x", padx=self.px(18), pady=(self.px(2), self.px(14)))

    # --- kalendar i raspon --------------------------------------------------------------
    def _picker(self, parent) -> None:
        c = self.card(parent)
        self.text(c, "Odaberi dan", "head").pack(fill="x")
        grid = tk.Frame(c, bg=CARD)
        grid.pack(fill="x", pady=(self.px(8), self.px(10)))
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        self.cells: dict[date, tk.Button] = {}
        for col, name in enumerate(DAY_NAMES):
            grid.columnconfigure(col, weight=1, uniform="dan")
            tk.Label(grid, text=name, font=self.f["small"], fg=MUTED, bg=CARD).grid(row=0, column=col)
        for i in range(21):
            d = monday + timedelta(days=i)
            if d < today:
                continue
            b = tk.Button(grid, text=f"{d.day}.{d.month}.", command=lambda d=d: self.pick(d),
                          font=self.f["body"], relief="flat", bd=0, cursor="hand2",
                          pady=self.px(5), highlightthickness=self.px(2), highlightcolor=COURT_DARK)
            b.grid(row=1 + i // 7, column=i % 7, sticky="ew", padx=self.px(2), pady=self.px(2))
            self.cells[d] = b

        row = tk.Frame(c, bg=CARD)
        row.pack(fill="x")
        self.text(row, "Početak termina od").pack(side="left")
        self.t_from = self._time(row, "18:00")
        self.text(row, "do").pack(side="left")
        self.t_to = self._time(row, "21:00")
        self.save_btn = self.button(row, "Dodaj", self.add, "main")
        self.save_btn.pack(side="right")

        quick = tk.Frame(c, bg=CARD)
        quick.pack(fill="x", pady=(self.px(8), 0))
        for a, b in PRESETS:
            self.button(quick, f"{a}–{b}", lambda a=a, b=b: self.set_range(a, b)).pack(
                side="left", padx=(0, self.px(6)))
        self.weekly = tk.BooleanVar()
        self.weekly_box = tk.Checkbutton(
            c, variable=self.weekly, command=self._label_save, font=self.f["body"], bg=CARD, fg=INK,
            activebackground=CARD, selectcolor=CARD, anchor="w", bd=0, highlightthickness=0, cursor="hand2")
        self.weekly_box.pack(fill="x", pady=(self.px(8), 0))
        self.hint = self.text(c, "", "small", MUTED)
        self.hint.pack(fill="x", pady=(self.px(8), 0))

    def _time(self, parent, value: str) -> ttk.Combobox:
        box = ttk.Combobox(parent, values=TIMES, state="readonly", width=6, font=self.f["body"])
        box.set(value)
        box.pack(side="left", padx=self.px(8))
        box.bind("<<ComboboxSelected>>", lambda _: box.selection_clear())
        return box

    def set_range(self, a: str, b: str) -> None:
        self.t_from.set(a)
        self.t_to.set(b)

    def pick(self, d: date) -> None:
        self.selected = d
        dates = {i["datum"] for i in self.items if "datum" in i}
        weekdays = {i["tjedno"] for i in self.items if "tjedno" in i}
        for day, b in self.cells.items():
            on, has = day == d, day.isoformat() in dates or day.weekday() in weekdays
            bg, fg = (COURT, "white") if on else (BALL, INK) if has else (PAGE, INK)
            b.config(bg=bg, fg=fg, activebackground=COURT_DARK if on else SOFT,
                     activeforeground=fg if on else INK, highlightbackground=CARD,
                     font=self.f["strong" if on or has else "body"])
        item = self._find("datum", d.isoformat()) or self._find("tjedno", d.weekday())
        if item:
            self.set_range(item["od"], item["do"])
        self.weekly.set(bool(item and "tjedno" in item))
        self.weekly_box.config(text=f"Ponavljaj svaki tjedan ({DAY_NAMES[d.weekday()]})")
        self._label_save()
        opens = d - timedelta(days=OPEN_DAYS)
        self.hint.config(fg=MUTED, text=(
            f"{fmt(d)} je već otvoren za rezervacije."
            if datetime.now() >= datetime(opens.year, opens.month, opens.day, 8)
            else f"{fmt(d)} Playtomic otvara {'danas' if opens == date.today() else fmt(opens)} u 8:00."))

    def _find(self, field: str, value) -> dict | None:
        return next((i for i in self.items if i.get(field) == value), None)

    def _target(self) -> tuple[str, str | int]:
        return ("tjedno", self.selected.weekday()) if self.weekly.get() else (
            "datum", self.selected.isoformat())

    def _label_save(self) -> None:
        self.save_btn.config(text="Spremi promjenu" if self._find(*self._target()) else "Dodaj")

    def add(self) -> None:
        a, b = self.t_from.get(), self.t_to.get()
        if a > b:
            self.hint.config(text="Vrijeme „od” mora biti prije vremena „do”.", fg=RED)
            return
        field, value = self._target()
        self._store([i for i in load() if i.get(field) != value] + [{field: value, "od": a, "do": b}])

    def delete(self, item: dict) -> None:
        self._store([i for i in load() if i != item])

    def _store(self, items: list[dict]) -> None:
        try:
            save(items)
        except OSError as exc:  # npr. OneDrive nakratko zaključa datoteku
            messagebox.showerror("Padel prioriteti", f"Popis nije spremljen, pokušaj ponovno.\n{exc}")
            return
        self.items = load()
        self.refresh_list()
        self.pick(self.selected)

    # --- popis --------------------------------------------------------------------------
    def _list(self, parent) -> None:
        outer = tk.Frame(parent, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        outer.pack(fill="both", expand=True, pady=self.px(12))
        self.count = self.text(outer, "", "head")
        self.count.pack(fill="x", padx=self.px(14), pady=(self.px(12), self.px(4)))
        wrap = tk.Frame(outer, bg=CARD)
        wrap.pack(fill="both", expand=True, padx=(self.px(14), self.px(4)), pady=(0, self.px(8)))
        self.canvas = tk.Canvas(wrap, bg=CARD, highlightthickness=0, height=self.px(90))
        self.bar = ttk.Scrollbar(wrap, command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.bar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.rows = tk.Frame(self.canvas, bg=CARD)
        win = self.canvas.create_window(0, 0, window=self.rows, anchor="nw")
        self.canvas.bind("<Configure>", lambda e: (self.canvas.itemconfig(win, width=e.width), self._scroll()))
        self.rows.bind("<Configure>", lambda _: self._scroll())
        self.bind_all("<MouseWheel>", self._wheel)

    def _fits(self) -> bool:
        return self.rows.winfo_reqheight() <= self.canvas.winfo_height()

    def _scroll(self) -> None:
        self.canvas.configure(scrollregion=(0, 0, 0, self.rows.winfo_reqheight()))
        if self._fits():
            self.bar.pack_forget()
        else:
            self.bar.pack(side="right", fill="y")

    def _wheel(self, event) -> None:
        if not self._fits() and str(event.widget).startswith(str(self.canvas)):
            self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def refresh_list(self) -> None:
        for w in self.rows.winfo_children():
            w.destroy()
        self.count.config(text=f"Prioritetni dani ({len(self.items)})" if self.items
                          else "Nema prioritetnih dana")
        if not self.items:
            self.text(self.rows, "Odaberi dan u kalendaru i klikni „Dodaj”. Ostali dani i dalje se\n"
                                 "prate redovno, od 17 do 21 h, a vikendom od 9 do 12 h.",
                      fg=MUTED, justify="left").pack(fill="x", pady=self.px(4))
        for i in self.items:
            d = None if "tjedno" in i else date.fromisoformat(i["datum"])
            row = tk.Frame(self.rows, bg=CARD)
            row.pack(fill="x", pady=self.px(2))
            waiting = d is not None and (d - date.today()).days > OPEN_DAYS
            tk.Frame(row, bg=LINE if waiting else BALL, width=self.px(5)).pack(
                side="left", fill="y", padx=(0, self.px(10)))
            self.text(row, fmt(d) if d else f"svaki tjedan {DAY_NAMES[i['tjedno']]}", "strong", width=16).pack(side="left")
            self.text(row, f"{i['od']}–{i['do']}").pack(side="left")
            self.button(row, "Obriši", lambda i=i: self.delete(i), "bare").pack(side="right")
            if waiting:
                self.text(row, f"od {(d - timedelta(days=OPEN_DAYS)).strftime('%d.%m.')}", "small",
                          MUTED).pack(side="right", padx=self.px(6))

    # --- upravljanje ----------------------------------------------------------------------
    def _footer(self, parent) -> None:
        row = tk.Frame(parent, bg=PAGE)
        row.pack(fill="x", side="bottom")
        self.check_btn = self.button(row, "Provjeri sad", self.run_now)
        self.check_btn.pack(side="left")
        self.log_btn = self.button(row, "Prikaži zapis", self.show_log, "bare")
        self.log_btn.pack(side="left", padx=self.px(6))
        self.button(row, "Telegram", self.show_phone, "bare").pack(side="left")
        self.on_btn = self.button(row, "Uključi praćenje", self.switch, "main")
        self.off_btn = self.button(row, "Vrati stare zadatke", self.switch, "bare")

    def _poll(self) -> None:
        while True:  # izvan glavne niti: Windows na zatvoreni port čeka i do sekunde
            self.alive = running()
            time.sleep(3)

    def refresh_status(self) -> None:
        if not self.busy and self.alive is not None:
            until = cmd.paused_until() if self.alive else None
            pause = "Pauza" if until == cmd.FOREVER else until and f"Pauza do {fmt(date.fromisoformat(until))}"
            self.state.config(text=pause or ("Praćenje radi" if self.alive else "Praćenje ne radi"))
            self.dot.itemconfig(self.dot_id, fill=BALL if self.alive and not until else COURT)
            self.check_btn.config(text="Prekini pauzu" if until else "Provjeri sad")
            if load() != self.items:  # popis je promijenjen s mobitela
                self.items = load()
                self.refresh_list()
                self.pick(self.selected)
            show, hide = (self.off_btn, self.on_btn) if self.alive else (self.on_btn, self.off_btn)
            hide.pack_forget()
            show.pack(side="right")
            self.check_btn.config(state="normal" if self.alive else "disabled")
            text, bad = summary(log_tail())
            self.last.config(text=text, fg=BALL if bad else "#DCE7F8")
        self.after(1500, self.refresh_status)

    def run_now(self) -> None:
        try:
            if cmd.paused_until():
                cmd.clear_pause()
                self.last.config(text="Pauza je prekinuta.")
                return
            CHECK_NOW.touch()
            self.last.config(text="Provjera je zatražena…")
        except OSError as exc:
            messagebox.showerror("Padel prioriteti", f"Provjera nije zatražena.\n{exc}")

    def switch(self) -> None:
        if self.busy or self.alive is None:
            return
        if self.alive and not messagebox.askyesno(
                "Padel prioriteti", "Isključiti stalno praćenje i vratiti stare zadatke?"):
            return
        action = restore_old if self.alive else enable_continuous
        self.busy = True
        self.state.config(text="Vraćam stare zadatke…" if self.alive else "Uključujem…")
        for b in (self.on_btn, self.off_btn):
            b.config(state="disabled")
        result: list[str] = []

        def work() -> None:
            try:
                result.append(action())
                time.sleep(4)  # program se treba pokrenuti, odnosno ugasiti
                self.alive = running()
            except Exception as exc:
                result.append(str(exc))

        thread = threading.Thread(target=work, daemon=True)
        thread.start()

        def wait() -> None:
            if thread.is_alive():
                self.after(200, wait)
                return
            self.busy = False
            for b in (self.on_btn, self.off_btn):
                b.config(state="normal")
            if result and result[-1]:
                messagebox.showerror("Padel prioriteti", f"Nije uspjelo:\n{result[-1][:800]}")

        wait()

    def show_phone(self) -> None:
        win = tk.Toplevel(self, bg=CARD)
        win.title("Telegram")
        c = tk.Frame(win, bg=CARD)
        c.pack(padx=self.px(18), pady=self.px(16))
        self._phone_step(win, c)

    def _phone_step(self, win, c, bot: str = "") -> None:
        """Nacrtaj korak koji odgovara postavkama: upis tokena, slanje koda ili povezano."""
        if not win.winfo_exists():
            return
        try:
            config = telegram.config()
        except (OSError, ValueError) as exc:
            win.destroy()
            messagebox.showerror("Padel prioriteti", f"postavke.json se ne može pročitati.\n{exc}")
            return
        for w in c.winfo_children():
            w.destroy()
        if telegram.linked(config):
            self._phone_linked(win, c)
        elif config.get("telegram_token") and config.get("telegram_kod"):
            self._phone_code(win, c, config["telegram_kod"], bot)
        else:
            self._phone_token(win, c)

    def _phone_token(self, win, c) -> None:
        self.text(c, "Poveži Telegram", "head").pack(fill="x")
        self.text(c, "1.  U Telegramu otvori @BotFather i pošalji mu /newbot.\n"
                     "2.  Upiši ime bota, pa korisničko ime koje završava na „bot”.\n"
                     "3.  Token koji ti pošalje zalijepi ovdje:",
                  justify="left").pack(fill="x", pady=self.px(8))
        row = tk.Frame(c, bg=CARD)
        row.pack(fill="x")
        box = tk.Entry(row, font=self.f["body"], fg=INK, bg=PAGE, width=44, relief="flat", show="•",
                       highlightthickness=self.px(1), highlightbackground=LINE, highlightcolor=COURT)
        box.pack(side="left", ipady=self.px(6), fill="x", expand=True)
        box.focus_set()
        note = self.text(c, "Token je kao lozinka bota. Nemoj ga nikome slati.", "small", MUTED)

        def link() -> None:
            token, done = re.sub(r"\s+", "", box.get()), []  # pri kopiranju se zna prelomiti
            if not re.fullmatch(r"\d+:[\w-]{30,}", token):
                note.config(text="To ne izgleda kao token. Kopiraj cijeli redak iz BotFathera.", fg=RED)
                return
            btn.config(state="disabled", text="Provjeravam…")

            def work() -> None:
                try:
                    done.append((telegram.start_linking(token)[0], ""))
                except Exception as exc:
                    done.append(("", str(exc)))

            def wait() -> None:
                if not win.winfo_exists():
                    return
                if not done:
                    self.after(150, wait)
                elif done[0][1]:
                    btn.config(state="normal", text="Poveži")
                    note.config(text=f"Nije uspjelo. {done[0][1]}", fg=RED)
                else:
                    self._phone_step(win, c, done[0][0])

            threading.Thread(target=work, daemon=True).start()
            wait()

        btn = self.button(row, "Poveži", link, "main")
        btn.pack(side="left", padx=(self.px(8), 0))
        note.pack(fill="x", pady=(self.px(8), 0))

    def _phone_code(self, win, c, code: str, bot: str) -> None:
        self.text(c, "Pošalji botu ovaj kod", "head").pack(fill="x")
        self.text(c, f"Na mobitelu otvori razgovor s @{bot}," if bot else "Na mobitelu otvori razgovor sa svojim botom,",
                  ).pack(fill="x", pady=(self.px(8), 0))
        self.text(c, "dodirni Start i pošalji mu:").pack(fill="x")
        self.text(c, code, "title", COURT).pack(fill="x", pady=self.px(8))
        note = self.text(c, "", "small", MUTED)
        note.pack(fill="x")
        self.button(c, "Odustani", lambda: self._unlink(win, c), "bare").pack(anchor="w", pady=(self.px(8), 0))

        def wait() -> None:
            if not win.winfo_exists() or not note.winfo_exists():
                return
            try:
                if telegram.linked(telegram.config()):
                    self._phone_step(win, c)
                    return
            except (OSError, ValueError):
                pass
            note.config(text="Čekam kod…" if self.alive else
                        "Prvo klikni „Uključi praćenje” u glavnom prozoru, bez njega se kod ne može primiti.",
                        fg=MUTED if self.alive else RED)
            self.after(1500, wait)

        wait()

    def _phone_linked(self, win, c) -> None:
        self.text(c, "Telegram je povezan", "head").pack(fill="x")
        self.text(c, "Botu šalješ naredbe, a obavijesti o terminima i dalje stižu u ntfy.").pack(
            fill="x", pady=(self.px(8), 0))
        for line in cmd.HELP.splitlines():
            what, _, why = line.partition(" – ")
            r = tk.Frame(c, bg=CARD)
            r.pack(fill="x", pady=(self.px(6), 0))
            self.text(r, what, "strong", width=25).pack(side="left")
            self.text(r, why, fg=MUTED).pack(side="left")
        self.button(c, "Odspoji Telegram", lambda: self._unlink(win, c), "bare").pack(
            anchor="w", pady=(self.px(10), 0))

    def _unlink(self, win, c) -> None:
        try:
            telegram.update_config(telegram_token=None, telegram_chat=None, telegram_kod=None)
        except (OSError, ValueError) as exc:
            messagebox.showerror("Padel prioriteti", f"Postavke nisu spremljene.\n{exc}")
        self._phone_step(win, c)

    def show_log(self) -> None:
        win = tk.Toplevel(self, bg=CARD)
        win.title("Zapis provjera")
        win.geometry(f"{self.px(760)}x{self.px(420)}")
        box = tk.Text(win, wrap="word", font=self.f["small"], fg=INK, bg=CARD, bd=0,
                      padx=self.px(12), pady=self.px(10))
        box.pack(fill="both", expand=True)
        box.insert("end", "\n".join(log_tail(60_000)) or "Još nema zapisa.")
        box.config(state="disabled")
        box.see("end")


if __name__ == "__main__":
    sharp_text()
    App().mainloop()
