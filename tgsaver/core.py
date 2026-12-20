"""Telegram side: settings, the Telethon client in its own thread, login,
chat listing and the download manager. Talks to the GUI only through
callbacks and a thread-safe event queue."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telethon import TelegramClient, errors, types, utils
from telethon.tl.types import (
    InputMessagesFilterDocument,
    InputMessagesFilterGif,
    InputMessagesFilterMusic,
    InputMessagesFilterPhotos,
    InputMessagesFilterRoundVoice,
    InputMessagesFilterVideo,
)

from . import guard

APP_NAME = "TgSaver"
APP_VERSION = "1.0.3"
log = logging.getLogger("tgsaver")


# ----------------------------------------------------------------- settings
def data_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    d = base / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


KINDS = {  # key: (label, folder)
    "photo": ("Фото", "Фото"),
    "video": ("Видео", "Видео"),
    "document": ("Документы", "Документы"),
    "audio": ("Аудио", "Аудио"),
    "voice": ("Голосовые и кружки", "Голосовые"),
    "gif": ("GIF", "GIF"),
}

DEFAULTS = {
    "api_id": "",
    "api_hash": "",
    "download_dir": str(Path.home() / "Downloads" / APP_NAME),
    "parallel": 3,
    "organize_by_type": True,
    "skip_existing": True,
    "kinds": ["photo", "video", "document"],
    "log_level": "INFO",
}


class Settings:
    def __init__(self):
        self.path = data_dir() / "settings.json"
        self.data = dict(DEFAULTS)
        try:
            self.data.update(json.loads(self.path.read_text("utf-8")))
        except (OSError, ValueError):
            pass

    def __getitem__(self, k):
        return self.data[k]

    def update(self, **kw):
        self.data.update(kw)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(self.path)


# ----------------------------------------------------------------- helpers
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_name(name: str, limit: int = 120) -> str:
    name = _ILLEGAL.sub("_", name).strip().rstrip(". ")
    name = re.sub(r"\s+", " ", name) or "_"
    if name.split(".")[0].upper() in _RESERVED:
        name = "_" + name
    if len(name) > limit:
        stem, dot, ext = name.rpartition(".")
        name = (stem[: limit - len(ext) - 1] + "." + ext) if dot and len(ext) < 10 else name[:limit]
    return name


def media_kind(msg) -> str | None:
    m = msg.media
    if m is None or isinstance(m, types.MessageMediaWebPage):
        return None
    if msg.photo:
        return "photo"
    if not msg.document or msg.sticker:
        return None
    if msg.gif:
        return "gif"
    if msg.video_note or msg.voice:
        return "voice"
    if msg.video:
        return "video"
    if msg.audio:
        return "audio"
    return "document"


FILTERS = {
    "photo": InputMessagesFilterPhotos,
    "video": InputMessagesFilterVideo,
    "document": InputMessagesFilterDocument,
    "audio": InputMessagesFilterMusic,
    "voice": InputMessagesFilterRoundVoice,
    "gif": InputMessagesFilterGif,
}


def is_restricted(msg, entity) -> bool:
    """Chat owner turned on 'Restrict saving content'."""
    return bool(getattr(msg, "noforwards", False) or getattr(entity, "noforwards", False))


def file_name_for(msg) -> str:
    f = msg.file
    ext = (f.ext or "") if f else ""
    name = f.name if f and f.name else None
    return safe_name(f"{msg.id}_{name}" if name else f"{msg.id}{ext}")


def human_size(n: float) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024 or unit == "ГБ":
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} ТБ"


def parse_date(s: str, end: bool = False):
    s = s.strip()
    if not s:
        return None
    d = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return d + timedelta(days=1) if end else d


# ----------------------------------------------------------------- jobs
@dataclass
class Job:
    id: int
    chat_id: int
    title: str
    kinds: list
    date_from: str = ""
    date_to: str = ""
    search: str = ""
    status: str = "в очереди"
    total: int = 0
    done: int = 0
    skipped: int = 0
    restricted: int = 0
    failed: int = 0
    bytes_total: int = 0
    bytes_done: int = 0
    started: float = 0.0
    folder: str = ""
    task: asyncio.Task | None = None
    resume_evt: asyncio.Event | None = None
    samples: list = field(default_factory=list)

    @property
    def speed(self) -> float:
        s = self.samples
        if len(s) < 2 or s[-1][0] == s[0][0]:
            return 0.0
        return (s[-1][1] - s[0][1]) / (s[-1][0] - s[0][0])


# ----------------------------------------------------------------- service
class Service:
    """Owns the asyncio loop thread and the Telethon client."""

    CHUNK = 512 * 1024

    def __init__(self, settings: Settings, events: "queue.Queue"):
        guard.install()
        self.settings = settings
        self.events = events          # (kind, payload) tuples for the GUI
        self.client: TelegramClient | None = None
        self.me = None
        self.jobs: dict[int, Job] = {}
        self._job_seq = 0
        self._entities: dict[int, object] = {}
        self._phone = None
        self._qr = None
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self._run_loop, daemon=True, name="telegram").start()

    # -- plumbing
    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coro, on_done=None):
        """Run a coroutine on the Telegram thread; on_done(result, error) is
        delivered back to the GUI thread through the event queue."""
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        if on_done:
            def _cb(f):
                try:
                    self.events.put(("callback", (on_done, f.result(), None)))
                except BaseException as e:  # noqa: BLE001 - shown to the user
                    self.events.put(("callback", (on_done, None, e)))
            fut.add_done_callback(_cb)
        return fut

    def emit(self, kind, payload=None):
        self.events.put((kind, payload))

    # -- connection / login
    async def connect(self):
        api_id, api_hash = str(self.settings["api_id"]).strip(), str(self.settings["api_hash"]).strip()
        if not api_id.isdigit() or len(api_hash) != 32:
            raise ValueError("Укажите api_id и api_hash в «Настройках» (получить: my.telegram.org → API development tools).")
        if self.client:
            await self.client.disconnect()
        self.client = TelegramClient(
            str(data_dir() / "session"), int(api_id), api_hash,
            device_model=f"{APP_NAME} (read-only)", app_version=APP_VERSION,
            flood_sleep_threshold=120,
        )
        await self.client.connect()
        log.info("Подключено к Telegram")
        if await self.client.is_user_authorized():
            await self._logged_in()
            return True
        return False

    async def _logged_in(self):
        self.me = await self.client.get_me()
        name = utils.get_display_name(self.me) or self.me.username or str(self.me.id)
        log.info("Вход выполнен: %s", name)
        self.emit("auth", name)

    async def qr_start(self):
        self._qr = await self.client.qr_login()
        return self._qr.url

    async def qr_wait(self):
        """Waits for the scan. Returns 'ok', 'expired' or 'password'."""
        try:
            await self._qr.wait(timeout=(self._qr.expires - datetime.now(timezone.utc)).total_seconds())
        except asyncio.TimeoutError:
            return "expired"
        except errors.SessionPasswordNeededError:
            return "password"
        await self._logged_in()
        return "ok"

    async def send_code(self, phone):
        self._phone = phone.strip()
        await self.client.send_code_request(self._phone)
        log.info("Код отправлен в Telegram")

    async def sign_in_code(self, code):
        try:
            await self.client.sign_in(self._phone, code.strip())
        except errors.SessionPasswordNeededError:
            return "password"
        await self._logged_in()
        return "ok"

    async def sign_in_password(self, password):
        await self.client.sign_in(password=password)
        await self._logged_in()
        return "ok"

    async def logout(self):
        if self.client:
            for j in self.jobs.values():
                if j.task and not j.task.done():
                    j.task.cancel()
            await self.client.log_out()
            log.info("Сеанс завершён, файл сессии удалён")
        self.me = None
        self._entities.clear()

    # -- chats
    async def dialogs(self):
        out = []
        log.debug("iter_dialogs start")
        async for d in self.client.iter_dialogs():
            e = d.entity
            if isinstance(e, types.User):
                kind = "Избранное" if e.is_self else ("Бот" if e.bot else "Личный")
            elif isinstance(e, types.Channel):
                kind = "Канал" if e.broadcast else "Группа"
            else:
                kind = "Группа"
            self._entities[d.id] = e
            out.append({
                "id": d.id,
                "title": "Избранное" if isinstance(e, types.User) and e.is_self else (d.name or "Без названия"),
                "kind": kind,
                "restricted": bool(getattr(e, "noforwards", False)),
            })
        log.info("Загружено чатов: %d", len(out))
        return out

    async def resolve(self, text):
        """@username / t.me/username / numeric id -> dialog dict. No joining."""
        t = text.strip()
        if re.search(r"t\.me/(\+|joinchat/)", t):
            raise ValueError("Это ссылка-приглашение. В режиме «только чтение» программа не вступает в чаты: "
                             "вступите в него сами в Telegram, затем нажмите «Обновить».")
        t = re.sub(r"^(https?://)?(www\.)?t(elegram)?\.me/(s/)?", "", t).split("/")[0].lstrip("@")
        target = int(t) if re.fullmatch(r"-?\d+", t) else t
        e = await self.client.get_entity(target)
        pid = utils.get_peer_id(e)
        self._entities[pid] = e
        kind = "Канал" if getattr(e, "broadcast", False) else ("Группа" if isinstance(e, (types.Channel, types.Chat)) else "Личный")
        return {"id": pid, "title": utils.get_display_name(e) or str(pid), "kind": kind,
                "restricted": bool(getattr(e, "noforwards", False))}

    async def _entity(self, chat_id):
        if chat_id not in self._entities:
            self._entities[chat_id] = await self.client.get_entity(chat_id)
        return self._entities[chat_id]

    # -- jobs
    def new_job(self, chat_id, title, kinds, date_from="", date_to="", search="") -> Job:
        self._job_seq += 1
        job = Job(self._job_seq, chat_id, title, list(kinds), date_from, date_to, search)
        self.jobs[job.id] = job
        self.submit(self._start_job(job))
        return job

    async def _start_job(self, job: Job):
        job.resume_evt = asyncio.Event()
        job.resume_evt.set()
        job.task = asyncio.create_task(self._run_job(job))

    def pause(self, job_id):
        j = self.jobs.get(job_id)
        if j and j.resume_evt and j.status.startswith("загрузка"):
            self.loop.call_soon_threadsafe(j.resume_evt.clear)
            j.status = "пауза"
            log.info("[%s] пауза", j.title)

    def resume(self, job_id):
        j = self.jobs.get(job_id)
        if j and j.resume_evt and j.status == "пауза":
            j.status = "загрузка"
            self.loop.call_soon_threadsafe(j.resume_evt.set)
            log.info("[%s] продолжено", j.title)

    def cancel(self, job_id):
        j = self.jobs.get(job_id)
        if j and j.task and not j.task.done():
            self.loop.call_soon_threadsafe(j.task.cancel)

    def chat_folder(self, job: Job) -> Path:
        return Path(self.settings["download_dir"]).expanduser() / safe_name(f"{job.title} ({abs(job.chat_id)})")

    async def _scan(self, job: Job, entity):
        start, end = parse_date(job.date_from), parse_date(job.date_to, end=True)
        if start and end and start >= end:
            raise ValueError("Дата «с» позже даты «по»")
        wanted = set(job.kinds)
        # one server-side filter when a single kind is chosen, else everything
        flt = FILTERS[next(iter(wanted))] if len(wanted) == 1 else None
        items = []
        async for msg in self.client.iter_messages(entity, offset_date=end, search=job.search or None, filter=flt):
            if start and msg.date < start:
                break
            kind = media_kind(msg)
            if kind not in wanted:
                continue
            if is_restricted(msg, entity):
                job.restricted += 1
                continue
            items.append((msg, kind))
            job.total = len(items)
            job.bytes_total += (msg.file.size or 0) if msg.file else 0
        return items

    async def _run_job(self, job: Job):
        job.status = "поиск файлов"
        job.started = time.monotonic()
        try:
            entity = await self._entity(job.chat_id)
            items = await self._scan(job, entity)
            folder = self.chat_folder(job)
            job.folder = str(folder)
            log.info("[%s] найдено файлов: %d (%s)%s", job.title, len(items), human_size(job.bytes_total),
                     f"; пропущено из-за запрета копирования: {job.restricted}" if job.restricted else "")
            if job.restricted:
                log.warning("[%s] %d файл(ов) пропущено: владелец чата запретил сохранение контента",
                            job.title, job.restricted)
            job.status = "загрузка"
            sem = asyncio.Semaphore(max(1, min(8, int(self.settings["parallel"]))))

            async def one(msg, kind):
                async with sem:
                    await job.resume_evt.wait()
                    await self._download(job, entity, msg, kind, folder)

            await asyncio.gather(*(one(m, k) for m, k in items))
            job.status = "готово" if not job.failed else f"готово, ошибок: {job.failed}"
            log.info("[%s] завершено: скачано %d, уже было %d, ошибок %d",
                     job.title, job.done, job.skipped, job.failed)
            self.emit("job_done", job.id)
        except asyncio.CancelledError:
            job.status = "отменено"
            log.info("[%s] отменено", job.title)
        except Exception as e:  # noqa: BLE001
            job.status = "ошибка"
            log.error("[%s] ошибка: %s", job.title, e)

    async def _download(self, job: Job, entity, msg, kind, folder: Path):
        target_dir = folder / KINDS[kind][1] if self.settings["organize_by_type"] else folder
        target = target_dir / file_name_for(msg)
        size = (msg.file.size or 0) if msg.file else 0
        if self.settings["skip_existing"] and target.exists() and (not size or target.stat().st_size == size):
            job.skipped += 1
            job.bytes_done += size
            return
        target_dir.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        for _attempt in range(5):
            await job.resume_evt.wait()
            cell = [0]                    # bytes this attempt added to the job total
            try:
                await self._fetch(job, msg, part, size, cell)
                os.replace(part, target)
                ts = msg.date.timestamp()
                os.utime(target, (ts, ts))
                job.done += 1
                log.debug("[%s] сохранён %s", job.title, target.name)
                return
            except (asyncio.CancelledError, guard.ReadOnlyViolation):
                raise
            except errors.FloodWaitError as e:
                job.bytes_done -= cell[0]
                log.warning("[%s] Telegram просит подождать %d с", job.title, e.seconds)
                await asyncio.sleep(e.seconds + 1)
            except (errors.FileReferenceExpiredError, errors.FileReferenceInvalidError):
                job.bytes_done -= cell[0]
                fresh = await self.client.get_messages(entity, ids=msg.id)
                if not fresh:
                    break
                msg = fresh
            except (ConnectionError, asyncio.TimeoutError, errors.ServerError, errors.TimedOutError) as e:
                job.bytes_done -= cell[0]
                log.warning("[%s] сеть: %s, повтор через 5 с", job.title, e)
                await asyncio.sleep(5)
            except OSError as e:
                job.bytes_done -= cell[0]
                log.error("[%s] не удалось записать %s: %s", job.title, target.name, e)
                break
            except errors.RPCError as e:
                job.bytes_done -= cell[0]
                log.error("[%s] ошибка Telegram для сообщения %d: %s", job.title, msg.id, e)
                break
        job.failed += 1
        log.error("[%s] не скачан: %s", job.title, target.name)

    async def _fetch(self, job: Job, msg, part: Path, size: int, cell: list):
        """Resumable download into a .part file."""
        if msg.photo or not size:
            data = await self.client.download_media(msg, file=bytes)
            part.write_bytes(data)
            self._progress(job, len(data), cell)
            return
        have = part.stat().st_size if part.exists() else 0
        have -= have % self.CHUNK                       # resume on a chunk boundary
        with open(part, "r+b" if part.exists() else "wb") as f:
            f.truncate(have)
            f.seek(have)
            self._progress(job, have, cell)
            async for chunk in self.client.iter_download(msg.media, offset=have,
                                                         request_size=self.CHUNK, file_size=size):
                await job.resume_evt.wait()
                f.write(chunk)
                self._progress(job, len(chunk), cell)
        got = part.stat().st_size
        if got != size:
            raise ConnectionError(f"неполный файл ({got} из {size} байт)")

    def _progress(self, job: Job, n: int, cell: list):
        job.bytes_done += n
        cell[0] += n
        now = time.monotonic()
        job.samples.append((now, job.bytes_done))
        while job.samples and now - job.samples[0][0] > 5:
            job.samples.pop(0)
