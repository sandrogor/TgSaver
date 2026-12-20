"""Tkinter window: Chats / Downloads / Log / Settings tabs and a login dialog."""
from __future__ import annotations

import io
import logging
import logging.handlers
import os
import queue
import subprocess
import sys
import tkinter as tk
import webbrowser
from tkinter import filedialog, messagebox, ttk

from . import core, guard

log = logging.getLogger("tgsaver")


class QueueLogHandler(logging.Handler):
    def __init__(self, events):
        super().__init__()
        self.events = events

    def emit(self, record):
        try:
            self.events.put(("log", (record.levelname, self.format(record))))
        except Exception:  # noqa: BLE001
            pass


def open_path(path):
    if sys.platform == "win32":
        os.startfile(path)  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{core.APP_NAME} {core.APP_VERSION} — только чтение")
        self.geometry("1100x700")
        self.minsize(900, 560)
        try:
            import sv_ttk
            sv_ttk.set_theme("light")
        except Exception:  # noqa: BLE001
            pass

        self.events: queue.Queue = queue.Queue()
        self.settings = core.Settings()
        self._setup_logging()
        self.svc = core.Service(self.settings, self.events)
        self.dialogs: list[dict] = []

        self._build()
        self.after(100, self._pump)
        self.after(500, self._refresh_jobs)
        self.after(200, self._connect)

    # ------------------------------------------------------------ logging
    def _setup_logging(self):
        root = logging.getLogger()
        root.setLevel(logging.DEBUG)
        fmt = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%H:%M:%S")
        fh = logging.handlers.RotatingFileHandler(core.data_dir() / "tgsaver.log", maxBytes=2_000_000,
                                                  backupCount=3, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        fh.setLevel(logging.DEBUG)
        qh = QueueLogHandler(self.events)
        qh.setFormatter(fmt)
        qh.setLevel(logging.DEBUG)
        root.addHandler(fh)
        root.addHandler(qh)
        logging.getLogger("telethon").setLevel(logging.WARNING)

    # ------------------------------------------------------------ layout
    def _build(self):
        top = ttk.Frame(self, padding=(12, 8))
        top.pack(fill="x")
        ttk.Label(top, text=core.APP_NAME, font=("Segoe UI", 14, "bold")).pack(side="left")
        ttk.Label(top, text="  🔒 режим «только чтение»", foreground="#2e7d32").pack(side="left")
        self.account_var = tk.StringVar(value="не подключено")
        self.login_btn = ttk.Button(top, text="Войти", command=self._login_dialog)
        self.login_btn.pack(side="right")
        ttk.Label(top, textvariable=self.account_var).pack(side="right", padx=10)

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self._build_chats()
        self._build_jobs()
        self._build_log()
        self._build_settings()

    def _build_chats(self):
        f = ttk.Frame(self.nb, padding=8)
        self.nb.add(f, text="Чаты")
        left = ttk.Frame(f)
        left.pack(side="left", fill="both", expand=True)

        bar = ttk.Frame(left)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Label(bar, text="Поиск:").pack(side="left")
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", lambda *_: self._fill_dialogs())
        ttk.Entry(bar, textvariable=self.filter_var, width=28).pack(side="left", padx=6)
        ttk.Button(bar, text="Обновить", command=self._load_dialogs).pack(side="left")

        bar2 = ttk.Frame(left)
        bar2.pack(fill="x", pady=(0, 6))
        ttk.Label(bar2, text="Ссылка / @username:").pack(side="left")
        self.link_var = tk.StringVar()
        e = ttk.Entry(bar2, textvariable=self.link_var, width=34)
        e.pack(side="left", padx=6)
        e.bind("<Return>", lambda _e: self._resolve())
        ttk.Button(bar2, text="Найти", command=self._resolve).pack(side="left")

        cols = ("title", "kind", "flag")
        self.tree = ttk.Treeview(left, columns=cols, show="headings", selectmode="extended")
        for c, t, w in (("title", "Название", 420), ("kind", "Тип", 110), ("flag", "", 160)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, stretch=(c == "title"))
        sb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")

        right = ttk.LabelFrame(f, text="Что скачать", padding=10)
        right.pack(side="left", fill="y", padx=(10, 0))
        self.kind_vars = {}
        for k, (label, _folder) in core.KINDS.items():
            v = tk.BooleanVar(value=k in self.settings["kinds"])
            self.kind_vars[k] = v
            ttk.Checkbutton(right, text=label, variable=v).pack(anchor="w", pady=1)
        ttk.Separator(right).pack(fill="x", pady=8)
        ttk.Label(right, text="Дата с (ГГГГ-ММ-ДД):").pack(anchor="w")
        self.from_var = tk.StringVar()
        ttk.Entry(right, textvariable=self.from_var, width=16).pack(anchor="w", pady=(0, 4))
        ttk.Label(right, text="Дата по:").pack(anchor="w")
        self.to_var = tk.StringVar()
        ttk.Entry(right, textvariable=self.to_var, width=16).pack(anchor="w", pady=(0, 4))
        ttk.Label(right, text="Текст в подписи:").pack(anchor="w")
        self.search_var = tk.StringVar()
        ttk.Entry(right, textvariable=self.search_var, width=22).pack(anchor="w", pady=(0, 8))
        ttk.Button(right, text="⬇ Скачать выбранные чаты", style="Accent.TButton",
                   command=self._start_download).pack(fill="x", pady=(6, 0))
        ttk.Label(right, text="Файлы с «запретом копирования»\nпропускаются и отмечаются\nв журнале.",
                  foreground="#777", justify="left").pack(anchor="w", pady=(10, 0))

    def _build_jobs(self):
        f = ttk.Frame(self.nb, padding=8)
        self.nb.add(f, text="Загрузки")
        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(0, 6))
        for text, fn in (("Пауза", self.svc.pause), ("Продолжить", self.svc.resume), ("Отменить", self.svc.cancel)):
            ttk.Button(bar, text=text, command=lambda fn=fn: self._each_job(fn)).pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="Открыть папку", command=self._open_job_folder).pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="Убрать завершённые", command=self._clear_jobs).pack(side="left")

        cols = ("chat", "status", "files", "size", "speed")
        self.jobs_tree = ttk.Treeview(f, columns=cols, show="headings", selectmode="extended")
        for c, t, w in (("chat", "Чат", 330), ("status", "Состояние", 170), ("files", "Файлы", 230),
                        ("size", "Объём", 190), ("speed", "Скорость", 110)):
            self.jobs_tree.heading(c, text=t)
            self.jobs_tree.column(c, width=w, stretch=(c == "chat"))
        self.jobs_tree.pack(fill="both", expand=True)

    def _build_log(self):
        f = ttk.Frame(self.nb, padding=8)
        self.nb.add(f, text="Журнал")
        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Label(bar, text="Показывать:").pack(side="left")
        self.level_var = tk.StringVar(value=self.settings["log_level"])
        cb = ttk.Combobox(bar, textvariable=self.level_var, values=["DEBUG", "INFO", "WARNING", "ERROR"],
                          state="readonly", width=10)
        cb.pack(side="left", padx=6)
        cb.bind("<<ComboboxSelected>>", lambda _e: self.settings.update(log_level=self.level_var.get()))
        ttk.Button(bar, text="Очистить", command=lambda: self.log_text.delete("1.0", "end")).pack(side="left")
        ttk.Button(bar, text="Папка журналов", command=lambda: open_path(str(core.data_dir()))).pack(side="left", padx=6)
        self.log_text = tk.Text(f, wrap="word", font=("Consolas", 10), state="normal", height=10)
        sb = ttk.Scrollbar(f, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        for lvl, color in (("WARNING", "#b26a00"), ("ERROR", "#c62828"), ("DEBUG", "#888")):
            self.log_text.tag_configure(lvl, foreground=color)

    def _build_settings(self):
        f = ttk.Frame(self.nb, padding=16)
        self.nb.add(f, text="Настройки")
        s = self.settings
        g = ttk.LabelFrame(f, text="Доступ к Telegram API", padding=10)
        g.pack(fill="x")
        self.api_id_var = tk.StringVar(value=str(s["api_id"]))
        self.api_hash_var = tk.StringVar(value=s["api_hash"])
        ttk.Label(g, text="api_id").grid(row=0, column=0, sticky="w")
        ttk.Entry(g, textvariable=self.api_id_var, width=20).grid(row=0, column=1, sticky="w", padx=8, pady=3)
        ttk.Label(g, text="api_hash").grid(row=1, column=0, sticky="w")
        ttk.Entry(g, textvariable=self.api_hash_var, width=40, show="•").grid(row=1, column=1, sticky="w", padx=8, pady=3)
        link = ttk.Label(g, text="Получить на my.telegram.org → API development tools", foreground="#1565c0",
                         cursor="hand2")
        link.grid(row=2, column=1, sticky="w", padx=8)
        link.bind("<Button-1>", lambda _e: webbrowser.open("https://my.telegram.org/apps"))

        g2 = ttk.LabelFrame(f, text="Загрузка", padding=10)
        g2.pack(fill="x", pady=12)
        self.dir_var = tk.StringVar(value=s["download_dir"])
        ttk.Label(g2, text="Папка").grid(row=0, column=0, sticky="w")
        ttk.Entry(g2, textvariable=self.dir_var, width=60).grid(row=0, column=1, sticky="w", padx=8, pady=3)
        ttk.Button(g2, text="Обзор…", command=self._pick_dir).grid(row=0, column=2)
        ttk.Label(g2, text="Файлов одновременно").grid(row=1, column=0, sticky="w")
        self.par_var = tk.IntVar(value=int(s["parallel"]))
        ttk.Spinbox(g2, from_=1, to=8, textvariable=self.par_var, width=5).grid(row=1, column=1, sticky="w", padx=8, pady=3)
        self.org_var = tk.BooleanVar(value=s["organize_by_type"])
        ttk.Checkbutton(g2, text="Раскладывать по папкам: Фото, Видео, Документы…",
                        variable=self.org_var).grid(row=2, column=1, sticky="w", padx=8, pady=3)
        self.skip_var = tk.BooleanVar(value=s["skip_existing"])
        ttk.Checkbutton(g2, text="Пропускать уже скачанные файлы", variable=self.skip_var).grid(
            row=3, column=1, sticky="w", padx=8, pady=3)

        g3 = ttk.LabelFrame(f, text="Режим «только чтение»", padding=10)
        g3.pack(fill="x")
        ttk.Label(g3, justify="left", text=(
            f"Программа отправляет в Telegram только {len(guard.ALLOWED)} типов запросов: вход, чтение чатов и "
            "сообщений, скачивание файлов.\nЛюбой другой запрос (отправка, удаление, вступление в чат, отметка "
            "«прочитано»…) блокируется до отправки и попадает в журнал.\nНикаких других серверов программа не "
            "использует. Данные хранятся только здесь: " + str(core.data_dir()))).pack(anchor="w")

        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=14)
        ttk.Button(bar, text="Сохранить", style="Accent.TButton", command=self._save_settings).pack(side="left")
        ttk.Button(bar, text="Выйти из аккаунта", command=self._logout).pack(side="right")

    # ------------------------------------------------------------ actions
    def _pick_dir(self):
        d = filedialog.askdirectory(initialdir=self.dir_var.get() or os.path.expanduser("~"))
        if d:
            self.dir_var.set(d)

    def _save_settings(self):
        creds_changed = (self.api_id_var.get().strip() != str(self.settings["api_id"])
                         or self.api_hash_var.get().strip() != self.settings["api_hash"])
        self.settings.update(
            api_id=self.api_id_var.get().strip(), api_hash=self.api_hash_var.get().strip(),
            download_dir=self.dir_var.get().strip(), parallel=max(1, min(8, int(self.par_var.get() or 3))),
            organize_by_type=self.org_var.get(), skip_existing=self.skip_var.get(),
            kinds=[k for k, v in self.kind_vars.items() if v.get()],
        )
        log.info("Настройки сохранены")
        if creds_changed:
            self._connect()

    def _connect(self):
        self.account_var.set("подключение…")
        self.svc.submit(self.svc.connect(), self._on_connected)

    def _on_connected(self, authorized, err):
        if err:
            self.account_var.set("не подключено")
            log.error("%s", err)
            if isinstance(err, ValueError):
                self.nb.select(3)
            return
        if not authorized:
            self.account_var.set("не выполнен вход")
            self._login_dialog()

    def _login_dialog(self):
        if self.svc.client is None:
            self._connect()
            return
        if self.svc.me is not None:
            messagebox.showinfo(core.APP_NAME, f"Вы уже вошли как {self.account_var.get()}.")
            return
        LoginDialog(self)

    def _logout(self):
        if self.svc.me is None:
            return
        if messagebox.askyesno(core.APP_NAME, "Выйти из аккаунта в этой программе?\n"
                                              "Сеанс программы будет завершён, на телефоне ничего не изменится."):
            self.svc.submit(self.svc.logout(), lambda _r, e: (self._after_logout(), e and log.error("%s", e)))

    def _after_logout(self):
        self.account_var.set("не выполнен вход")
        self.tree.delete(*self.tree.get_children())
        self.dialogs = []
        self._connect()

    def _load_dialogs(self):
        if self.svc.me is None:
            log.warning("Сначала войдите в аккаунт")
            return
        log.info("Загрузка списка чатов…")
        self.filter_var.set("")
        self.svc.submit(self.svc.dialogs(), self._on_dialogs)

    def _on_dialogs(self, res, err):
        if err:
            log.error("Не удалось получить чаты: %s: %s", type(err).__name__, err,
                      exc_info=(type(err), err, err.__traceback__))
            messagebox.showerror(core.APP_NAME, f"Не удалось получить список чатов:\n{type(err).__name__}: {err}\n\n"
                                                f"Подробности: вкладка «Журнал» и файл tgsaver.log")
            return
        self.dialogs = res
        self._fill_dialogs()
        if not res:
            log.warning("Telegram вернул пустой список чатов")

    def _fill_dialogs(self):
        q = self.filter_var.get().lower().strip()
        self.tree.delete(*self.tree.get_children())
        for d in self.dialogs:
            if q and q not in d["title"].lower():
                continue
            self.tree.insert("", "end", iid=str(d["id"]),
                             values=(d["title"], d["kind"], "🔒 запрет копирования" if d["restricted"] else ""))

    def _resolve(self):
        text = self.link_var.get().strip()
        if not text or self.svc.me is None:
            return
        self.svc.submit(self.svc.resolve(text), self._on_resolved)

    def _on_resolved(self, d, err):
        if err:
            log.error("Чат не найден: %s", err)
            messagebox.showwarning(core.APP_NAME, str(err))
            return
        self.dialogs = [d] + [x for x in self.dialogs if x["id"] != d["id"]]
        self.filter_var.set("")
        self._fill_dialogs()
        self.tree.selection_set(str(d["id"]))
        self.tree.see(str(d["id"]))
        log.info("Найден чат: %s", d["title"])

    def _start_download(self):
        sel = self.tree.selection()
        kinds = [k for k, v in self.kind_vars.items() if v.get()]
        if not sel:
            messagebox.showinfo(core.APP_NAME, "Выберите один или несколько чатов в списке.")
            return
        if not kinds:
            messagebox.showinfo(core.APP_NAME, "Отметьте хотя бы один тип файлов.")
            return
        try:
            core.parse_date(self.from_var.get())
            core.parse_date(self.to_var.get())
        except ValueError:
            messagebox.showwarning(core.APP_NAME, "Даты нужно вводить в виде ГГГГ-ММ-ДД, например 2026-01-31.")
            return
        by_id = {str(d["id"]): d for d in self.dialogs}
        for iid in sel:
            d = by_id[iid]
            self.svc.new_job(d["id"], d["title"], kinds, self.from_var.get(), self.to_var.get(), self.search_var.get())
            log.info("Задание: %s (%s)", d["title"], ", ".join(core.KINDS[k][0] for k in kinds))
        self.nb.select(1)

    def _each_job(self, fn):
        for iid in self.jobs_tree.selection():
            fn(int(iid))

    def _open_job_folder(self):
        for iid in self.jobs_tree.selection()[:1]:
            j = self.svc.jobs.get(int(iid))
            path = j.folder if j and j.folder else self.settings["download_dir"]
            if os.path.isdir(path):
                open_path(path)

    def _clear_jobs(self):
        for jid, j in list(self.svc.jobs.items()):
            if j.task is not None and j.task.done():
                del self.svc.jobs[jid]
                if self.jobs_tree.exists(str(jid)):
                    self.jobs_tree.delete(str(jid))

    # ------------------------------------------------------------ loops
    _LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40}

    def _pump(self):
        try:
            for _ in range(500):
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    level, text = payload
                    if self._LEVELS.get(level, 20) >= self._LEVELS.get(self.level_var.get(), 20):
                        self.log_text.insert("end", text + "\n", level)
                        self.log_text.see("end")
                elif kind == "callback":
                    fn, res, err = payload
                    fn(res, err)
                elif kind == "auth":
                    self.account_var.set(payload)
                    self.login_btn.configure(text="Аккаунт")
                    self._load_dialogs()
        except queue.Empty:
            pass
        self.after(100, self._pump)

    def _refresh_jobs(self):
        for jid, j in list(self.svc.jobs.items()):
            files = f"{j.done + j.skipped} из {j.total}"
            extra = []
            if j.skipped:
                extra.append(f"было {j.skipped}")
            if j.restricted:
                extra.append(f"🔒 {j.restricted}")
            if j.failed:
                extra.append(f"ошибок {j.failed}")
            if extra:
                files += " (" + ", ".join(extra) + ")"
            size = f"{core.human_size(j.bytes_done)} / {core.human_size(j.bytes_total)}"
            speed = f"{core.human_size(j.speed)}/с" if j.status == "загрузка" and j.speed else ""
            vals = (j.title, j.status, files, size, speed)
            if self.jobs_tree.exists(str(jid)):
                self.jobs_tree.item(str(jid), values=vals)
            else:
                self.jobs_tree.insert("", "end", iid=str(jid), values=vals)
        self.after(500, self._refresh_jobs)


class LoginDialog(tk.Toplevel):
    def __init__(self, app: App):
        super().__init__(app)
        self.app, self.svc = app, app.svc
        self.title("Вход в Telegram")
        self.geometry("440x520")
        self.resizable(False, False)
        self.transient(app)
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=10, pady=10)

        qr = ttk.Frame(nb, padding=12)
        nb.add(qr, text="QR-код")
        ttk.Label(qr, justify="left", text="Telegram на телефоне → Настройки → Устройства →\n"
                                            "Подключить устройство, и наведите камеру на код.").pack(anchor="w")
        self.qr_label = ttk.Label(qr)
        self.qr_label.pack(pady=10)
        ttk.Button(qr, text="Новый код", command=self._qr).pack()

        ph = ttk.Frame(nb, padding=12)
        nb.add(ph, text="По номеру телефона")
        ttk.Label(ph, text="Телефон (с кодом страны, например +380…)").pack(anchor="w")
        self.phone = tk.StringVar()
        ttk.Entry(ph, textvariable=self.phone, width=30).pack(anchor="w", pady=4)
        ttk.Button(ph, text="Получить код", command=self._send_code).pack(anchor="w")
        ttk.Label(ph, text="Код из Telegram").pack(anchor="w", pady=(12, 0))
        self.code = tk.StringVar()
        ttk.Entry(ph, textvariable=self.code, width=14).pack(anchor="w", pady=4)
        ttk.Button(ph, text="Войти", command=self._sign_in).pack(anchor="w")

        self.pw_frame = ttk.Frame(self, padding=(22, 0, 22, 10))
        ttk.Label(self.pw_frame, text="Облачный пароль (двухэтапная проверка)").pack(anchor="w")
        self.pw = tk.StringVar()
        e = ttk.Entry(self.pw_frame, textvariable=self.pw, show="•", width=30)
        e.pack(anchor="w", pady=4)
        e.bind("<Return>", lambda _e: self._password())
        ttk.Button(self.pw_frame, text="Подтвердить", command=self._password).pack(anchor="w")

        self.status = tk.StringVar()
        self.status_label = ttk.Label(self, textvariable=self.status, foreground="#c62828", wraplength=400)
        self.status_label.pack(pady=(0, 10))
        self._qr()

    def _done(self, res, err, retry_qr=False):
        if err:
            self.status.set(str(err))
            log.error("Вход: %s", err)
        elif res == "password":
            self.status.set("")
            self.pw_frame.pack(fill="x", before=self.status_label)
        elif res == "expired" and retry_qr and self.winfo_exists():
            self._qr()
        elif res == "ok":
            self.destroy()

    def _qr(self):
        def got_url(url, err):
            if err:
                self.status.set(str(err))
                return
            import qrcode
            from PIL import ImageTk
            img = qrcode.make(url, box_size=7, border=2).get_image()
            self._img = ImageTk.PhotoImage(img)
            self.qr_label.configure(image=self._img)
            self.svc.submit(self.svc.qr_wait(), lambda r, e: self.winfo_exists() and self._done(r, e, retry_qr=True))
        self.svc.submit(self.svc.qr_start(), got_url)

    def _send_code(self):
        self.svc.submit(self.svc.send_code(self.phone.get()),
                        lambda r, e: self.status.set(str(e) if e else "Код отправлен — смотрите Telegram."))

    def _sign_in(self):
        self.svc.submit(self.svc.sign_in_code(self.code.get()), self._done)

    def _password(self):
        self.svc.submit(self.svc.sign_in_password(self.pw.get()), self._done)


def main():
    App().mainloop()
