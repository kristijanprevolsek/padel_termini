"""Padel prioriteti – prozor za uređivanje prioritetnih dana.

Dvoklik na ovu datoteku otvara prozor u kojem:
  * dodaješ dan i raspon početka termina koji te posebno zanima,
  * brišeš dane koji ti više ne trebaju (prošli se brišu sami),
  * jednim klikom postaviš automatsku provjeru svake 2 minute (Task Scheduler),
  * pokreneš provjeru odmah i vidiš zadnje zapise.

Popis se sprema u prioriteti.json; čita ga padel_obavijest.py --watch --priority.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tkinter as tk
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import messagebox, ttk

HERE = Path(__file__).resolve().parent
PRIORITY_FILE = HERE / "prioriteti.json"
LOG_FILE = HERE / "zapis_prioritet.txt"
SCRIPT = HERE / "padel_obavijest.py"
TASK = "Padel prioritet"
INTERVAL_MIN = 2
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


def register_task() -> str:
    """Postavi (ili zamijeni) zadatak koji svake 2 minute pokreće prioritetnu provjeru."""
    cmd = f"""
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -WakeToRun -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew
$a = New-ScheduledTaskAction -Execute {ps_quote(pythonw())} -Argument 'padel_obavijest.py --watch --priority --log zapis_prioritet.txt' -WorkingDirectory {ps_quote(str(HERE))}
$t = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes {INTERVAL_MIN})
Register-ScheduledTask -TaskName {ps_quote(TASK)} -Action $a -Trigger $t -Settings $set -Force | Out-Null
"""
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
                       capture_output=True, text=True, creationflags=NO_WINDOW)
    return (r.stderr or "").strip()


def task_status() -> str:
    cmd = (f"$i = Get-ScheduledTaskInfo {ps_quote(TASK)} -ErrorAction SilentlyContinue; "
           "if ($i) { 'Zadnja: ' + $i.LastRunTime.ToString('dd.MM. HH:mm') + "
           "'   Sljedeća: ' + $i.NextRunTime.ToString('dd.MM. HH:mm') } else { 'NIJE POSTAVLJENA' }")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True,
                           text=True, timeout=20, creationflags=NO_WINDOW)
        return r.stdout.strip() or "nepoznato"
    except Exception:
        return "nepoznato"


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

        lst = ttk.LabelFrame(self, text="Prioritetni dani (provjera svake 2 minute, hitna obavijest)")
        lst.pack(fill="both", expand=True, **pad)
        self.tree = ttk.Treeview(lst, columns=("dan", "od", "do"), show="headings", height=6)
        for col, text, w in (("dan", "Dan", 220), ("od", "Početak od", 120), ("do", "do", 120)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=w, anchor="w")
        self.tree.pack(fill="both", expand=True, padx=8, pady=4)
        ttk.Button(lst, text="Obriši odabrano", command=self.delete).pack(anchor="e", padx=8, pady=4)

        run = ttk.LabelFrame(self, text="Automatska provjera")
        run.pack(fill="x", **pad)
        self.status = ttk.Label(run, text="…")
        self.status.grid(row=0, column=0, columnspan=3, sticky="w", **pad)
        ttk.Button(run, text="Postavi / obnovi automatsku provjeru",
                   command=self.setup_task).grid(row=1, column=0, **pad)
        ttk.Button(run, text="Provjeri sad", command=self.run_now).grid(row=1, column=1, **pad)
        ttk.Button(run, text="Osvježi", command=self.refresh_status).grid(row=1, column=2, **pad)

        logf = ttk.LabelFrame(self, text="Zadnje provjere (zapis_prioritet.txt)")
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
    def setup_task(self) -> None:
        err = register_task()
        if err:
            messagebox.showerror("Padel prioriteti", f"Zadatak nije postavljen:\n{err[:800]}")
        else:
            messagebox.showinfo("Padel prioriteti",
                                f"Automatska provjera je postavljena (svake {INTERVAL_MIN} minute).")
        self.refresh_status()

    def run_now(self) -> None:
        subprocess.Popen([pythonw(), str(SCRIPT), "--watch", "--priority", "--log", LOG_FILE.name],
                         cwd=str(HERE), creationflags=NO_WINDOW)
        self.status.config(text="Provjera pokrenuta – rezultat se pojavi dolje za minutu-dvije.")

    def refresh_status(self) -> None:
        self.status.config(text="Automatska provjera: " + task_status())

    def refresh_log(self) -> None:
        try:
            lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
        except OSError:
            lines = ["(još nema zapisa)"]
        self.log.delete("1.0", "end")
        self.log.insert("end", "\n".join(lines))
        self.log.see("end")
        self.after(15000, self.refresh_log)


if __name__ == "__main__":
    App().mainloop()
