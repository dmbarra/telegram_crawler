"""Runs the Telegram client on its own event-loop thread so the web app can drive it.

Web request threads call the public methods; all Telethon work happens on
the loop thread. Only one download job runs at a time.
"""
import asyncio
import atexit
import shutil
import sys
import threading
import time

from telethon import TelegramClient
from telethon.sessions import SQLiteSession
from telethon.tl.functions.channels import LeaveChannelRequest
from telethon.tl.functions.messages import DeleteChatUserRequest, DeleteHistoryRequest
from telethon.tl.types import (
    Channel, ChannelForbidden, Chat, ChatForbidden, InputUserSelf, PeerChannel, PeerChat,
)

from src.config import API_ID, API_HASH, DATA_DIR, DB_PATH, DOWNLOADS_DIR, SESSION_PATH, THUMB_CACHE_DIR, validate
from src.converter import VideoConverter
from src.db import Library
from src.dedup import find_duplicates
from src.discover import Discovery
from src.mediainfo import Scanner
from src.groups import Grouper
from src.ml import Analyzer, ServiceDown, health
from src.fake_play import FakePlayFinder
from src.progress import Progress
from src.runner import MEDIA_LABELS, build_filter, fetch_channels, normalize_entity, run_job
from src.utils import describe_error, thumb_cache_path

_ALREADY_LEFT_CODES = {
    "USER_NOT_PARTICIPANT",
    "CHANNEL_PRIVATE",
    "CHANNEL_INVALID",
    "CHAT_ID_INVALID",
    "PEER_ID_INVALID",
    "CHAT_FORBIDDEN",
    "CHANNEL_PUBLIC_GROUP_NA",
    "CHAT_INVALID",
    "USERNAME_NOT_OCCUPIED",
    "USERNAME_INVALID",
}


def _is_gone(e: Exception) -> bool:
    """True when Telegram says the group/channel no longer exists or we are not in it."""
    return getattr(e, "message", None) in _ALREADY_LEFT_CODES or getattr(e, "code", None) == 400


class _ResilientSession(SQLiteSession):
    """Telethon SQLiteSession with higher busy timeout and TRUNCATE journal mode."""

    def _cursor(self):
        cur = super()._cursor()
        if not getattr(self, "_pragmas_set", False) and getattr(self, "_conn", None) is not None:
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.execute("PRAGMA journal_mode=TRUNCATE")
            self._pragmas_set = True
        return cur


class TelegramService:
    def __init__(self, on_job_done=None):
        self.progress = Progress()
        self.status = "starting"        # starting | connecting | ready | error
        self.error = ""
        self.account = ""
        self.channels = []
        self.failed_extras = []
        self.library = Library(DB_PATH)
        self.discovery = Discovery(self)
        self.converter = VideoConverter(self.library)
        self.scanner = Scanner(self.library)
        self.analyzer = Analyzer(self.library)
        self.grouper = Grouper(self.library)
        self.fake_play = FakePlayFinder(self.library)
        self._on_job_done = on_job_done
        self._client = None
        self._job = None
        self._lock = threading.Lock()
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._run_loop, daemon=True, name="telegram").start()

    def _run_loop(self):
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    # ─── connection ─────────────────────────────────────────────
    def start(self) -> None:
        if not validate():
            self.status, self.error = "error", "API_ID / API_HASH missing or invalid in .env"
            return
        self._submit(self._connect())
        atexit.register(self._shutdown)

    async def _connect(self):
        self.status = "connecting"
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            # No event handlers exist; skipping updates avoids idle CPU from busy groups.
            self._client = TelegramClient(_ResilientSession(str(SESSION_PATH)), API_ID, API_HASH,
                                          receive_updates=False)
            await self._client.connect()
            if not await self._client.is_user_authorized():
                if not sys.stdin.isatty():
                    raise RuntimeError("Not logged in. Run once: python main.py --login")
                # First login only: Telethon asks for phone + code in the terminal.
                await self._client.start()
            me = await self._client.get_me()
            self.account = me.username and f"@{me.username}" or me.first_name or str(me.id)
            await self._load_channels()
            self.status = "ready"
        except Exception as e:
            self.status, self.error = "error", str(e)

    async def _load_channels(self):
        self.channels, self.failed_extras = await fetch_channels(
            self._client, self.progress.log, self.library.extra_idents())

    async def _add_channel(self, ident):
        try:
            entity = await self._client.get_entity(ident)
        except Exception as e:
            return None, f"Could not find '{ident}': {e}"
        if not hasattr(entity, "title"):
            return None, f"'{ident}' is a user, not a channel or group"
        if any(c["id"] == entity.id for c in self.channels):
            return entity.id, "Already in your list"
        self.library.add_extra(entity.id, getattr(entity, "title", None),
                               getattr(entity, "username", None), ident)
        # New lists instead of in-place edits: web threads may be reading them.
        self.channels = self.channels + [normalize_entity(entity, ident, "file")]
        self.failed_extras = [f for f in self.failed_extras if f["ident"] != ident]
        return entity.id, None

    async def _remove_channel(self, ident):
        self.library.remove_extra(ident)
        kept = []
        for c in self.channels:
            if c["extra"] == ident and c["extra_source"] == "file":
                if not c["member"]:
                    continue
                c = {**c, "extra": None, "extra_source": None}
            kept.append(c)
        self.channels = kept
        self.failed_extras = [f for f in self.failed_extras if f["ident"] != ident]

    def _shutdown(self):
        # Let a running job cancel cleanly (removes half-downloaded files).
        self.stop_job()
        deadline = time.time() + 10
        while self.progress.running and time.time() < deadline:
            time.sleep(0.1)
        if self._client:
            try:
                self._submit(self._client.disconnect()).result(timeout=5)
            except Exception:
                pass

    # ─── public API (called from web threads) ───────────────────
    def refresh_channels(self):
        """Returns an error message, or None on success."""
        if self.status != "ready":
            return "Telegram is not connected"
        if self.progress.running:
            return "Wait until the download finishes"
        try:
            self._submit(self._load_channels()).result(timeout=120)
        except Exception as e:
            return f"Refresh failed: {e}"
        return None

    def add_channel(self, ident):
        """Returns (channel_id or None, error message or None)."""
        if self.status != "ready":
            return None, "Telegram is not connected"
        return self._submit(self._add_channel(ident)).result(timeout=60)

    def remove_channel(self, ident):
        """Returns an error message, or None on success."""
        if ident not in self.library.extra_idents():
            return "Only channels added on this page can be removed"
        self._submit(self._remove_channel(ident)).result(timeout=10)
        return None

    def start_job(self, channel_ids, media, batch_size, max_messages):
        """Returns an error message, or None if the job started."""
        built = build_filter(media)
        if not built:
            return "Invalid media type"
        if not 1 <= batch_size <= 20:
            return "Files at the same time must be 1 to 20"
        if max_messages < 0:
            return "Max messages must be 0 or more"
        with self._lock:
            if self.status != "ready":
                return "Telegram is not connected"
            if self.progress.running:
                return "A download is already running"
            wanted = set(channel_ids)
            selected = [c for c in self.channels if c["id"] in wanted]
            if not selected:
                return "No channels selected"
            self.progress.begin(len(selected), MEDIA_LABELS[media])
            self._job = self._submit(self._run(selected, *built, batch_size, max_messages))
        return None

    def stop_job(self) -> None:
        with self._lock:
            if self.progress.running and self._job:
                self.progress.request_stop()
                self._job.cancel()

    def remove_duplicates(self, rels):
        """Delete the given copies (only files that really are duplicates).
        Returns (summary dict, None) or (None, error message)."""
        with self._lock:
            if self.progress.running:
                return None, "Wait until the download finishes"
            keep_for = {r: d["keep"] for d in find_duplicates(self.library, DOWNLOADS_DIR)
                        for r in d["dups"]}
            removed = freed = 0
            for rel in rels:
                keep = keep_for.get(rel)
                if not keep:
                    continue
                path = DOWNLOADS_DIR / rel
                try:
                    size = path.stat().st_size
                    path.unlink()
                except OSError:
                    continue
                removed += 1
                freed += size
                # Point history at the kept copy, so the file is not downloaded again.
                self.library.repoint(rel, keep)
        if self._on_job_done:
            self._on_job_done()
        return {"removed": removed, "freed": freed}, None

    @staticmethod
    def _remove_thumb(rel: str, path) -> None:
        try:
            thumb_cache_path(THUMB_CACHE_DIR, rel, path).unlink(missing_ok=True)
        except OSError:
            pass

    def _unlink_file(self, root, rel: str):
        """Delete one file under `root` and its cached thumbnail.
        Returns (existed_on_disk, freed_bytes, error_or_None)."""
        path = DOWNLOADS_DIR / rel
        try:
            path.resolve().relative_to(root)
        except (ValueError, OSError):
            return False, 0, f"{rel}: outside the downloads folder"
        try:
            if path.is_file():
                size = path.stat().st_size
                self._remove_thumb(rel, path)
                path.unlink()
                return True, size, None
            path.unlink(missing_ok=True)
            return False, 0, None
        except OSError as e:
            return False, 0, f"{rel}: {e}"

    async def _resolve_entity_for_leave(self, channel_id: int):
        """Return (channel_dict_or_None, entity_or_None) for leaving on Telegram."""
        ch = next((c for c in self.channels if c["id"] == channel_id), None)
        if ch is not None:
            return ch, ch["entity"]
        info = self.library.channel_info(channel_id)
        candidates = [PeerChannel(channel_id), PeerChat(channel_id)]
        if info:
            for key in ("username", "ident"):
                if info[key]:
                    candidates.append(info[key])
        for target in candidates:
            try:
                entity = await self._client.get_entity(target)
                if hasattr(entity, "title"):
                    return None, entity
            except ValueError:
                continue
            except Exception as e:
                if _is_gone(e):
                    continue
                raise
        return None, None

    async def _leave_entity(self, entity) -> bool:
        """Quit a Telegram channel, supergroup, or basic group. False if there was nothing to leave."""
        if isinstance(entity, (ChannelForbidden, ChatForbidden)):
            return False
        if getattr(entity, "left", False) or getattr(entity, "deactivated", False):
            return False
        if isinstance(entity, Channel):
            await self._client(LeaveChannelRequest(entity))
            return True
        if isinstance(entity, Chat):
            await self._client(DeleteChatUserRequest(chat_id=entity.id, user_id=InputUserSelf()))
            try:
                await self._client(DeleteHistoryRequest(peer=entity, max_id=0, just_clear=False, revoke=False))
            except Exception:
                pass
            return True
        await self._client.delete_dialog(entity)
        return True

    async def _leave_channels(self, channel_ids):
        """Leave the given channels/groups on Telegram and drop them from in-memory lists.
        Returns (succeeded_ids, left_count, failed_messages).
        """
        succeeded, failed = [], []
        left_count = 0
        for cid in channel_ids:
            cached = next((c for c in self.channels if c["id"] == cid), None)
            try:
                ch, entity = await self._resolve_entity_for_leave(cid)
                if entity is not None and (ch is None or ch["member"]):
                    if await self._leave_entity(entity):
                        left_count += 1
                succeeded.append(cid)
            except Exception as e:
                if _is_gone(e):
                    succeeded.append(cid)
                else:
                    label = cached["title"] if cached else f"Channel {cid}"
                    failed.append(f"{label}: could not leave on Telegram ({describe_error(e)})")

        if succeeded:
            drop = set(succeeded)
            dropped_idents = {c["extra"] for c in self.channels if c["id"] in drop and c["extra"]}
            for cid in succeeded:
                info = self.library.channel_info(cid)
                if info and info["ident"]:
                    dropped_idents.add(info["ident"])
            self.channels = [c for c in self.channels if c["id"] not in drop]
            if dropped_idents:
                self.failed_extras = [f for f in self.failed_extras if f["ident"] not in dropped_idents]
            for cid in succeeded:
                self.discovery._entities.pop(cid, None)

        return succeeded, left_count, failed

    def _delete_channel_folder(self, root, cid: int) -> tuple[int, int, str | None]:
        """Remove DOWNLOADS_DIR/<cid> and any remaining files/thumbnails inside it."""
        channel_dir = DOWNLOADS_DIR / str(cid)
        try:
            resolved = channel_dir.resolve()
            resolved.relative_to(root)
        except (ValueError, OSError):
            return 0, 0, f"Channel {cid}: folder is outside the downloads directory"
        if resolved == root or not resolved.exists():
            return 0, 0, None
        extra_removed = extra_freed = 0
        if resolved.is_dir():
            for item in resolved.rglob("*"):
                if item.is_file():
                    rel = item.relative_to(root).as_posix()
                    self._remove_thumb(rel, item)
                    try:
                        extra_freed += item.stat().st_size
                        extra_removed += 1
                    except OSError:
                        pass
            try:
                shutil.rmtree(resolved)
            except OSError as e:
                return extra_removed, extra_freed, f"Channel {cid}: {e}"
        return extra_removed, extra_freed, None

    def delete_files(self, paths=(), channel_ids=()):
        """Delete individual files (marked deleted; a re-download flags them To delete),
        or delete whole channels (files + folder + thumbnails + all DB records + leave on Telegram).
        Returns (summary dict, None) or (None, error message)."""
        root = DOWNLOADS_DIR.resolve()
        unique_channels = list(dict.fromkeys(channel_ids))
        with self._lock:
            if self.progress.running:
                return None, "Wait until the download finishes"
            if self.converter.running:
                return None, "Wait until video conversion finishes"
            if unique_channels and (self.status != "ready" or not self._client):
                return None, "Telegram is not connected — connect first to leave groups/channels"

            removed = freed = left_count = channels_deleted = 0
            gone, failed = [], []

            if paths:
                known = self.library.known_paths(set(paths))
                for rel in sorted(set(paths)):
                    if rel not in known:
                        failed.append(f"{rel}: not in the database")
                        continue
                    existed, size, err = self._unlink_file(root, rel)
                    if err:
                        failed.append(err)
                        continue
                    gone.append(rel)
                    if existed:
                        removed += 1
                        freed += size
                    for parent in (DOWNLOADS_DIR / rel).parents:
                        if parent.resolve() == root:
                            break
                        try:
                            parent.rmdir()
                        except OSError:
                            break
                if gone:
                    self.library.mark_deleted(gone)

            if unique_channels:
                for cid in unique_channels:
                    self.analyzer.stop_channel(cid)
                try:
                    succeeded, left_count, leave_failed = self._submit(
                        self._leave_channels(unique_channels)
                    ).result(timeout=60)
                except Exception as e:
                    return None, f"Failed while leaving on Telegram: {e}"
                failed.extend(leave_failed)

                for cid in succeeded:
                    for rel in self.library.all_channel_paths(cid):
                        existed, size, err = self._unlink_file(root, rel)
                        if err:
                            failed.append(err)
                        elif existed:
                            removed += 1
                            freed += size
                    extra_n, extra_bytes, dir_err = self._delete_channel_folder(root, cid)
                    removed += extra_n
                    freed += extra_bytes
                    if dir_err:
                        failed.append(dir_err)
                        continue
                    self.library.delete_channel(cid)
                    channels_deleted += 1

        if self._on_job_done:
            self._on_job_done()
        return {
            "removed": removed,
            "freed": freed,
            "left": left_count,
            "channels_deleted": channels_deleted,
            "failed": failed,
        }, None

    def channel_manager(self) -> list:
        """One dict per known channel: kept, missing on disk, deleted, last download."""
        out = {}
        for r in self.library.channel_manager_rows():
            c = out.setdefault(r["id"], {"id": r["id"], "title": r["title"], "last": r["last_downloaded_at"],
                                         "kept": 0, "missing": 0, "deleted": 0})
            if r["status"] == "deleted":
                c["deleted"] += 1
            elif r["status"] == "downloaded":
                c["kept" if (DOWNLOADS_DIR / r["path"]).is_file() else "missing"] += 1
        return sorted(out.values(), key=lambda c: c["title"].lower())

    def reset_channels(self, channel_ids, mode: str):
        """mode 'forget_deleted': drop deleted records so they download again.
        mode 'reset': delete the channel's files, folder and records; the channel stays.
        Returns (summary dict, None) or (None, error message)."""
        root = DOWNLOADS_DIR.resolve()
        titles = self.library.channel_titles()
        with self._lock:
            if self.progress.running:
                return None, "Wait until the download finishes"
            if self.converter.running:
                return None, "Wait until video conversion finishes"
            forgotten = removed = freed = 0
            failed = []
            for cid in dict.fromkeys(channel_ids):
                label = titles.get(str(cid), f"Channel {cid}")
                if mode == "forget_deleted":
                    n = self.library.forget_deleted(cid)
                    forgotten += n
                    self.progress.log(f"Channel Manager: {label}: forgot {n} deleted record(s). "
                                      "They download again next time.", "ok")
                    continue
                self.analyzer.stop_channel(cid)
                errs = []
                for rel in self.library.all_channel_paths(cid):
                    existed, size, err = self._unlink_file(root, rel)
                    if err:
                        errs.append(err)
                    elif existed:
                        removed += 1
                        freed += size
                extra_n, extra_bytes, dir_err = self._delete_channel_folder(root, cid)
                removed += extra_n
                freed += extra_bytes
                if dir_err:
                    errs.append(dir_err)
                if errs:
                    failed.extend(errs)
                    self.progress.log(f"Channel Manager: {label}: reset stopped, {len(errs)} error(s). "
                                      "Records kept.", "error")
                    continue
                n = self.library.reset_channel(cid)
                forgotten += n
                self.progress.log(f"Channel Manager: {label}: reset, {n} record(s) forgotten. "
                                  "Everything downloads again next time.", "ok")

        if self._on_job_done:
            self._on_job_done()
        return {"forgotten": forgotten, "removed": removed, "freed": freed, "failed": failed}, None

    def scan_and_analyze(self, force: bool = False, log=None):
        """Media info scan, then ML on every channel. Returns an error message, or None if started."""
        if self.converter.running or self.scanner.running or self.analyzer.running:
            return "A conversion, scan or ML analysis is already running"
        try:
            health()
        except ServiceDown as e:
            return f"Cannot run ML: {e}"

        def start_ml():
            err = self.analyzer.start(force=force, require_study=False)
            if log:
                log(f"Auto ML not started: {err}" if err else
                    f"Auto ML: analyzing {self.analyzer.total} file(s). Progress is on the Files page.",
                    "warn" if err else "ok")

        err = self.scanner.start(force=force, on_done=start_ml)
        if err and "Nothing to scan" in err:
            err = self.analyzer.start(force=force, require_study=False)
        return err

    def snapshot(self, since: int = 0) -> dict:
        return {
            "telegram": {"status": self.status, "error": self.error, "account": self.account},
            "job": self.progress.snapshot(since),
        }

    # ─── job body (runs on the loop thread) ─────────────────────
    async def _run(self, channels, filter_type, folder_name, mime, batch_size, max_messages):
        p = self.progress
        try:
            await run_job(self._client, channels, filter_type, folder_name, mime,
                          batch_size, max_messages, self.library, p)
            p.log(f"Done. {p.downloaded} downloaded, {p.skipped} already had, "
                  f"{p.duplicates} flagged to delete, {p.errors} errors.", "ok")
        except asyncio.CancelledError:
            p.log("Stopped by user.", "warn")
        except Exception as e:
            p.log(f"Job failed: {e}", "error")
        finally:
            p.finish()
            if self._on_job_done:
                self._on_job_done()
            if p.downloaded or p.duplicates:
                threading.Thread(target=self._auto_post_download, daemon=True, name="auto-post").start()

    def _auto_post_download(self):
        p = self.progress
        err = self.converter.start(on_done=lambda: self._auto_ml(log_convert=True))
        if err is None:
            p.log("Auto convert: checking downloaded videos for browser compatibility. Progress is on the Files page.", "ok")
            return
        if "Nothing to convert" not in err:
            p.log(f"Auto convert not started: {err}", "warn")
        self._auto_ml(log_convert=False)

    def _auto_ml(self, log_convert: bool = False):
        p = self.progress
        if log_convert:
            snap = self.converter.snapshot()
            p.log(
                f"Auto convert finished: {snap['converted']} converted (originals queued in To delete → Converted), "
                f"{snap['skipped']} already compatible, {snap['errors']} error(s).",
                "warn" if snap["errors"] else "ok",
            )
        err = self.scan_and_analyze(log=p.log)
        if err:
            p.log(f"Auto ML not started: {err}", "warn")
        else:
            p.log("Auto ML: media scan of new files, then ML on all channels. Progress is on the Files page.", "ok")
