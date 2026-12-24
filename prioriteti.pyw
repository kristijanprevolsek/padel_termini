"""Padel prioriteti – prozor za uređivanje prioritetnih dana.

Dvoklik na ovu datoteku otvara prozor u kojem:
  * dodaješ dan i raspon početka termina koji te posebno zanima,
  * brišeš dane koji ti više ne trebaju (prošli se brišu sami),
  * jednim klikom uključiš stalno praćenje (padel_stalno.py) ili se vratiš na stare zadatke,
  * pokreneš provjeru odmah i vidiš zadnje zapise.

Popis se sprema u prioriteti.json; stalni program ga čita svake sekunde.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import tkinter as tk
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import messagebox, ttk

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
    return sorted((i for i in items if i.get("datum", "") >= today), key=lambda i: i["datum"])


def save(items: list[dict]) -> None:
    items = sorted(items, key=lambda i: i["datum"])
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


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Padel prioriteti")
        self.geometry("740x580")
        self.minsize(740, 500)
        pad = {"padx": 8, "pady": 4}

        add = ttk.LabelFrame(self, text="Dodaj prioritetni dan")
        add.pack(fill="x", **pad)
        today = date.today()
        self.day_values = {fmt(today + timedelta(days=i)): today + timedelta(days=i) for i in range(21)}
        ttk.Label(add, text="Dan:").grid(row=0, column=0, sticky="w", **pad)
        self.day = ttk.Combobox(add, values=list(self.day_values), state="readonly", width=18)
        self.day.current(min(7, len(self.day_values) - 1))
        self.day.grid(row=0, column=1, **pad)
        ttk.Label(add, text="Početak od:").grid(row=0, column=2, sticky="w", **pad)
        self.t_from = ttk.Combobox(add, values=TIMES, state="readonly", width=6)
        self.t_from.set("18:00")
        self.t_from.grid(row=0, column=3, **pad)
        ttk.Label(add, text="do:").grid(row=0, column=4, sticky="w", **pad)
        self.t_to = ttk.Combobox(add, values=TIMES, state="readonly", width=6)
        self.t_to.set("21:00")
        self.t_to.grid(row=0, column=5, **pad)
        ttk.Button(add, text="Dodaj", command=self.add).grid(row=0, column=6, **pad)
        ttk.Label(add, text="Playtomic otvara termine 7 dana unaprijed; dalji dan čeka dok se ne otvori.",
                  foreground="gray").grid(row=1, column=0, columnspan=7, sticky="w", padx=8)

        lst = ttk.LabelFrame(self, text="Prioritetni dani (provjera svake minute, hitna obavijest)")
        lst.pack(fill="both", expand=True, **pad)
        self.tree = ttk.Treeview(lst, columns=("dan", "od", "do"), show="headings", height=6)
        for col, text, w in (("dan", "Dan", 220), ("od", "Početak od", 120), ("do", "do", 120)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=w, anchor="w")
        self.tree.pack(fill="both", expand=True, padx=8, pady=4)
        ttk.Button(lst, text="Obriši odabrano", command=self.delete).pack(anchor="e", padx=8, pady=4)

        run = ttk.LabelFrame(self, text="Stalno praćenje")
        run.pack(fill="x", **pad)
        self.status = ttk.Label(run, text="…")
        self.status.grid(row=0, column=0, columnspan=3, sticky="w", **pad)
        ttk.Button(run, text="Uključi stalno praćenje",
                   command=self.enable).grid(row=1, column=0, **pad)
        ttk.Button(run, text="Provjeri sad", command=self.run_now).grid(row=1, column=1, **pad)
        ttk.Button(run, text="Vrati stare zadatke", command=self.restore).grid(row=1, column=2, **pad)

        logf = ttk.LabelFrame(self, text="Zadnje provjere (zapis_stalno.txt)")
        logf.pack(fill="both", expand=True, **pad)
        self.log = tk.Text(logf, height=9, wrap="none", font=("Consolas", 9))
        self.log.pack(fill="both", expand=True, padx=8, pady=4)

        self.items = load()
        save(self.items)  # makni prošle dane
        self.refresh_list()
        self.refresh_log()
        self.after(300, self.refresh_status)

    # --- popis -----------------------------------------------------------------------
    def refresh_list(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for i in self.items:
            self.tree.insert("", "end", iid=i["datum"],
                             values=(fmt(date.fromisoformat(i["datum"])), i["od"], i["do"]))

    def add(self) -> None:
        d = self.day_values[self.day.get()]
        t_from, t_to = self.t_from.get(), self.t_to.get()
        if t_from > t_to:
            messagebox.showwarning("Padel prioriteti", "Početak „od” mora biti prije „do”.")
            return
        self.items = [i for i in self.items if i["datum"] != d.isoformat()]
        self.items.append({"datum": d.isoformat(), "od": t_from, "do": t_to})
        save(self.items)
        self.items = load()
        self.refresh_list()

    def delete(self) -> None:
        sel = set(self.tree.selection())
        if not sel:
            return
        self.items = [i for i in self.items if i["datum"] not in sel]
        save(self.items)
        self.refresh_list()

    # --- provjera ----------------------------------------------------------------------
    def _switch(self, action, done: str) -> None:
        self.status.config(text="Samo trenutak…")
        self.update()
        err = action()
        if err:
            messagebox.showerror("Padel prioriteti", f"Nije uspjelo:\n{err[:800]}")
        else:
            messagebox.showinfo("Padel prioriteti", done)

    def enable(self) -> None:
        self._switch(enable_continuous, "Stalno praćenje je uključeno, a stari zadaci isključeni.")

    def restore(self) -> None:
        self._switch(restore_old, "Stari zadaci opet rade, a stalno praćenje je isključeno.")

    def run_now(self) -> None:
        if not running():
            messagebox.showinfo("Padel prioriteti", "Prvo klikni „Uključi stalno praćenje”.")
            return
        CHECK_NOW.touch()
        self.status.config(text="Provjera zatražena, rezultat se uskoro pojavi dolje.")

    def refresh_status(self) -> None:
        self.status.config(text="Stalno praćenje: " + ("RADI" if running() else "NE RADI"))
        self.after(10000, self.refresh_status)

    def refresh_log(self) -> None:
        try:
            lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
        except OSError:
            lines = ["(još nema zapisa)"]
        self.log.delete("1.0", "end")
        self.log.insert("end", "\n".join(lines))
        self.log.see("end")
        self.after(5000, self.refresh_log)


if __name__ == "__main__":
    App().mainloop()
