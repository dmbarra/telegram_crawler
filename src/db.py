"""SQLite library: what was downloaded (and deleted), and the channels you added.

One connection shared by the loop thread and web threads, guarded by a lock.
Paths are stored relative to DOWNLOADS_DIR, as posix strings.
"""
import json
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    id                  INTEGER PRIMARY KEY,
    title               TEXT,
    username            TEXT,
    ident               TEXT,
    first_downloaded_at TEXT,
    last_downloaded_at  TEXT
);

CREATE TABLE IF NOT EXISTS channel_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    ident      TEXT,
    event      TEXT NOT NULL CHECK (event IN ('added', 'removed')),
    at         TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS files (
    media_key     TEXT PRIMARY KEY,
    channel_id    INTEGER,
    message_id    INTEGER,
    grouped_id    INTEGER,
    path          TEXT NOT NULL,
    kind          TEXT,
    mime          TEXT,
    size          INTEGER,
    sha256        TEXT,
    caption       TEXT,
    msg_date      TEXT,
    status        TEXT NOT NULL DEFAULT 'downloaded' CHECK (status IN ('downloaded', 'deleted')),
    downloaded_at TEXT NOT NULL DEFAULT (datetime('now')),
    deleted_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_files_path ON files(path);
CREATE INDEX IF NOT EXISTS idx_files_sha ON files(channel_id, sha256);
CREATE INDEX IF NOT EXISTS idx_files_channel_msg ON files(channel_id, message_id);

CREATE TABLE IF NOT EXISTS ratings (
    path     TEXT PRIMARY KEY,
    rating   TEXT NOT NULL CHECK (rating IN ('good', 'bad', 'delete')),
    reason   TEXT,
    rated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS media_info (
    path       TEXT PRIMARY KEY,
    width      INTEGER,
    height     INTEGER,
    duration   REAL,
    has_audio  INTEGER,
    codec      TEXT,
    phash      TEXT,
    error      TEXT,
    scanned_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS study_sources (
    channel_id INTEGER PRIMARY KEY,
    since      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Vectors are float32 little-endian BLOBs, normalized (cosine = dot product).
CREATE TABLE IF NOT EXISTS ml_results (
    path            TEXT PRIMARY KEY,
    model           TEXT NOT NULL,
    clip            BLOB,
    width           INTEGER,
    height          INTEGER,
    face_count      INTEGER,
    category        TEXT,
    cat_score       REAL,
    category_scores TEXT,
    error           TEXT,
    processed_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS faces (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    path   TEXT NOT NULL,
    x REAL, y REAL, w REAL, h REAL,
    score  REAL,
    vector BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_faces_path ON faces(path);

-- Automatic groups. kind 'look' = CLIP image vectors, 'face' = face vectors.
-- vsum = sum of member vectors (centroid = vsum normalized), so joins update in one step.
CREATE TABLE IF NOT EXISTS ml_groups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL CHECK (kind IN ('look', 'face')),
    vsum       BLOB NOT NULL,
    size       INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS look_members (
    path     TEXT PRIMARY KEY,
    group_id INTEGER NOT NULL,
    score    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_look_members_group ON look_members(group_id);
CREATE TABLE IF NOT EXISTS face_members (
    face_id  INTEGER PRIMARY KEY,
    group_id INTEGER NOT NULL,
    score    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_face_members_group ON face_members(group_id);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

# One row per file on disk: several records can share a path (forwards, kept copies).
KEPT = """kept AS (
    SELECT f.path, MIN(f.channel_id) AS channel_id, MAX(f.kind) AS kind, MAX(f.size) AS size,
           MAX(f.caption) AS caption, MIN(COALESCE(f.msg_date, f.downloaded_at)) AS at,
           MAX(r.rating) AS rating, MAX(r.reason) AS reason, MAX(m.width) AS width, MAX(m.height) AS height,
           MAX(m.duration) AS duration, MAX(ml.path IS NOT NULL) AS analyzed,
           MAX(ml.face_count) AS face_count, MAX(ml.category) AS category,
           MAX(ml.cat_score) AS cat_score, MAX(ml.error) AS ml_error
    FROM files f LEFT JOIN ratings r ON r.path = f.path LEFT JOIN media_info m ON m.path = f.path
         LEFT JOIN ml_results ml ON ml.path = f.path
    WHERE f.status = 'downloaded' AND f.channel_id IS NOT NULL GROUP BY f.path
)"""

RATINGS = ("good", "bad", "delete")
MARK_TYPES = ("duplicate", "download_copy", "fake_play", "short_video", "converted", "manual")
# Rule marks store JSON with a "type"; anything else (Viewer marks, plain text) counts as manual.
MARK_TYPE_SQL = """CASE WHEN json_valid(k.reason)
     AND json_extract(k.reason, '$.type') IN ('duplicate', 'download_copy', 'fake_play', 'short_video', 'converted')
     THEN json_extract(k.reason, '$.type') ELSE 'manual' END"""
ML_KINDS = "('images', 'videos')"

# Everything ML knows about one path; run inside a transaction.
FORGET_ML = (
    "DELETE FROM face_members WHERE face_id IN (SELECT id FROM faces WHERE path = ?)",
    "DELETE FROM faces WHERE path = ?",
    "DELETE FROM look_members WHERE path = ?",
    "DELETE FROM ml_results WHERE path = ?",
)

FACE_FILTERS = {
    "yes": " AND k.face_count > 0",
    "no": " AND k.face_count = 0",
    "none": f" AND k.kind IN {ML_KINDS} AND k.analyzed IS NOT 1",
}

SORTS = {
    "newest": "at DESC", "oldest": "at ASC",
    "name_asc": "path ASC", "name_desc": "path DESC",
    "size_desc": "size DESC", "size_asc": "size ASC",
}


_TRANSIENT_SQLITE_ERRORS = ("locking protocol", "database is locked", "disk i/o error")


class Library:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = db_path
        self._lock = threading.Lock()
        self._conn = self._connect()
        self._conn.executescript(SCHEMA)
        try:
            self._conn.execute("ALTER TABLE ratings ADD COLUMN reason TEXT")
        except sqlite3.OperationalError:
            pass
        for col in ("category TEXT", "cat_score REAL", "category_scores TEXT"):
            try:
                self._conn.execute(f"ALTER TABLE ml_results ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass
        try:
            self._conn.execute("ALTER TABLE files ADD COLUMN grouped_id INTEGER")
        except sqlite3.OperationalError:
            pass
        for col in ("pix_fmt TEXT", "audio_codec TEXT", "container TEXT"):
            try:
                self._conn.execute(f"ALTER TABLE media_info ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_files_channel_msg ON files(channel_id, message_id)")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=TRUNCATE")
        return conn

    def _reopen(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        self._conn = self._connect()

    @staticmethod
    def _is_transient(err: sqlite3.OperationalError) -> bool:
        msg = str(err).lower()
        return any(s in msg for s in _TRANSIENT_SQLITE_ERRORS)

    def _with_retry(self, fn, write: bool = False):
        with self._lock:
            for attempt in range(2):
                if self._conn is None:
                    self._reopen()
                try:
                    if write:
                        with self._conn:
                            return fn(self._conn)
                    return fn(self._conn)
                except sqlite3.OperationalError as e:
                    if attempt == 0 and self._is_transient(e):
                        self._reopen()
                        continue
                    raise

    def _all(self, sql, args=()):
        return self._with_retry(lambda c: c.execute(sql, args).fetchall())

    def _one(self, sql, args=()):
        return self._with_retry(lambda c: c.execute(sql, args).fetchone())

    def _run(self, sql, args=()):
        return self._with_retry(lambda c: c.execute(sql, args).rowcount, write=True)

    # ─── files ──────────────────────────────────────────────────
    def get_file(self, media_key: str):
        return self._one("SELECT * FROM files WHERE media_key = ?", (media_key,))

    def message_file(self, channel_id: int, message_id: int):
        return self._one(
            """SELECT * FROM files WHERE channel_id = ? AND message_id = ?
               ORDER BY status = 'downloaded' DESC LIMIT 1""", (channel_id, message_id))

    def save_file(self, media_key, channel_id, message_id, path, kind, mime, size,
                  sha256, caption, msg_date, grouped_id=None) -> None:
        self._run(
            """INSERT INTO files (media_key, channel_id, message_id, grouped_id, path, kind, mime, size,
                                  sha256, caption, msg_date)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (media_key) DO UPDATE SET
                   channel_id = excluded.channel_id, message_id = excluded.message_id,
                   grouped_id = COALESCE(excluded.grouped_id, files.grouped_id),
                   path = excluded.path, kind = excluded.kind, mime = excluded.mime,
                   size = excluded.size, sha256 = excluded.sha256, caption = excluded.caption,
                   msg_date = excluded.msg_date, status = 'downloaded',
                   downloaded_at = datetime('now'), deleted_at = NULL""",
            (media_key, channel_id, message_id, grouped_id, path, kind, mime, size, sha256, caption, msg_date),
        )

    def find_copy(self, sha256: str, exclude: str):
        """Paths of kept files in any channel with the same content."""
        rows = self._all(
            """SELECT DISTINCT path FROM files
               WHERE sha256 = ? AND status = 'downloaded' AND path != ?
               ORDER BY downloaded_at""",
            (sha256, exclude),
        )
        return [r["path"] for r in rows]

    def mark_deleted(self, paths) -> None:
        def _tx(c):
            c.executemany(
                """UPDATE files SET status = 'deleted', deleted_at = datetime('now')
                   WHERE path = ? AND status = 'downloaded'""",
                [(p,) for p in paths],
            )
            c.executemany("DELETE FROM ratings WHERE path = ?", [(p,) for p in paths])
            c.executemany("DELETE FROM media_info WHERE path = ?", [(p,) for p in paths])
            for sql in FORGET_ML:
                c.executemany(sql, [(p,) for p in paths])
        self._with_retry(_tx, write=True)

    def repoint(self, old: str, new: str) -> None:
        def _tx(c):
            c.execute("UPDATE files SET path = ? WHERE path = ?", (new, old))
            # The kept copy keeps its own rating if it has one.
            c.execute("UPDATE OR IGNORE ratings SET path = ? WHERE path = ?", (new, old))
            c.execute("DELETE FROM ratings WHERE path = ?", (old,))
            c.execute("DELETE FROM media_info WHERE path = ?", (old,))
            for sql in FORGET_ML:
                c.execute(sql, (old,))
        self._with_retry(_tx, write=True)

    def kept_files(self):
        return self._all(
            """SELECT path, channel_id, sha256, size, caption, downloaded_at FROM files
               WHERE status = 'downloaded'"""
        )

    # ─── viewer + files manager ─────────────────────────────────
    def channel_cards(self, kinds=None) -> list:
        where, args = _kinds_filter(kinds)
        return self._all(
            f"""WITH {KEPT}
                SELECT k.channel_id, COALESCE(c.title, 'Channel ' || k.channel_id) AS title,
                       COUNT(*) AS n, SUM(k.size) AS size, MAX(k.at) AS last,
                       SUM(k.kind = 'images') AS images, SUM(k.kind = 'videos') AS videos,
                       SUM(k.kind = 'audio') AS audio,
                       (SELECT k2.path || '|' || k2.kind FROM kept k2 WHERE k2.channel_id = k.channel_id
                          AND k2.kind IN ('images', 'videos') ORDER BY k2.at DESC LIMIT 1) AS cover
                FROM kept k LEFT JOIN channels c ON c.id = k.channel_id
                WHERE 1 {where} GROUP BY k.channel_id""",
            args,
        )

    def channel_files(self, channel_id: int, kinds=None, kind="", q="", sort="newest",
                      limit=50, offset=0, rating="", faces="", category=""):
        """(rows, total) for one channel page."""
        where, args = _kinds_filter(kinds)
        where += " AND k.channel_id = ?"
        args.append(channel_id)
        if kind:
            where += " AND k.kind = ?"
            args.append(kind)
        if q:
            where += " AND (k.path LIKE ? OR k.caption LIKE ?)"
            args += [f"%{q}%", f"%{q}%"]
        if rating == "none":
            where += " AND k.rating IS NULL"
        elif rating:
            where += " AND k.rating = ?"
            args.append(rating)
        where += FACE_FILTERS.get(faces, "")
        if category == "high":
            where += " AND k.cat_score >= 0.6"
        elif category:
            where += " AND k.category = ?"
            args.append(category)
        total = self._one(f"WITH {KEPT} SELECT COUNT(*) AS n FROM kept k WHERE 1 {where}", args)["n"]
        rows = self._all(
            f"WITH {KEPT} SELECT * FROM kept k WHERE 1 {where} "
            f"ORDER BY {SORTS.get(sort, SORTS['newest'])} LIMIT ? OFFSET ?",
            args + [limit, offset],
        )
        return rows, total

    def channel_paths(self, channel_ids) -> list:
        marks = ",".join("?" * len(channel_ids))
        return [r["path"] for r in self._all(
            f"""SELECT DISTINCT path FROM files
                WHERE status = 'downloaded' AND channel_id IN ({marks})""", list(channel_ids))]

    def all_channel_paths(self, channel_id: int) -> list:
        """All tracked paths (downloaded or deleted) for a channel."""
        return [r["path"] for r in self._all(
            "SELECT DISTINCT path FROM files WHERE channel_id = ?", (channel_id,))]

    def channel_info(self, channel_id: int):
        """Return the channels row (title, username, ident) for `channel_id`, or None."""
        return self._one("SELECT id, title, username, ident FROM channels WHERE id = ?", (channel_id,))

    def delete_channel(self, channel_id: int) -> None:
        """Remove all database records and references for a channel."""
        def _tx(c):
            self._forget_channel_files(c, channel_id)
            c.execute("DELETE FROM study_sources WHERE channel_id = ?", (channel_id,))
            c.execute("DELETE FROM channel_events WHERE channel_id = ?", (channel_id,))
            c.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
        self._with_retry(_tx, write=True)

    def reset_channel(self, channel_id: int) -> int:
        """Forget every file record of a channel; the channel itself stays. Returns records removed."""
        return self._with_retry(lambda c: self._forget_channel_files(c, channel_id), write=True)

    def forget_deleted(self, channel_id: int) -> int:
        return self._run("DELETE FROM files WHERE channel_id = ? AND status = 'deleted'", (channel_id,))

    def channel_manager_rows(self) -> list:
        """Every known channel with its file records: (id, title, last_downloaded_at, status, path)."""
        return self._all(
            """SELECT ids.id, COALESCE(c.title, 'Channel ' || ids.id) AS title, c.last_downloaded_at,
                      f.status, f.path
               FROM (SELECT id FROM channels UNION SELECT DISTINCT channel_id FROM files
                     WHERE channel_id IS NOT NULL) ids
               LEFT JOIN channels c ON c.id = ids.id
               LEFT JOIN files f ON f.channel_id = ids.id""")

    def _forget_channel_files(self, c: sqlite3.Connection, channel_id: int) -> int:
        """Run inside `_with_retry(..., write=True)`."""
        prefix = f"{channel_id}/%"
        paths = [r["path"] for r in c.execute(
            "SELECT DISTINCT path FROM files WHERE channel_id = ?", (channel_id,)).fetchall()]
        for p in paths:
            c.execute("DELETE FROM ratings WHERE path = ?", (p,))
            c.execute("DELETE FROM media_info WHERE path = ?", (p,))
            for sql in FORGET_ML:
                c.execute(sql, (p,))
        # Clean any leftover path-keyed rows under <channel_id>/ even if files row was missing.
        c.execute("DELETE FROM ratings WHERE path LIKE ?", (prefix,))
        c.execute("DELETE FROM media_info WHERE path LIKE ?", (prefix,))
        c.execute(
            "DELETE FROM face_members WHERE face_id IN (SELECT id FROM faces WHERE path LIKE ?)",
            (prefix,),
        )
        c.execute("DELETE FROM faces WHERE path LIKE ?", (prefix,))
        c.execute("DELETE FROM look_members WHERE path LIKE ?", (prefix,))
        c.execute("DELETE FROM ml_results WHERE path LIKE ?", (prefix,))
        # Drop automatic groups that no longer have any members.
        c.execute(
            "DELETE FROM ml_groups WHERE kind = 'look' AND id NOT IN (SELECT DISTINCT group_id FROM look_members)"
        )
        c.execute(
            "DELETE FROM ml_groups WHERE kind = 'face' AND id NOT IN (SELECT DISTINCT group_id FROM face_members)"
        )
        return c.execute("DELETE FROM files WHERE channel_id = ?", (channel_id,)).rowcount

    def known_paths(self, paths) -> set:
        known = set()
        for p in paths:
            if self._one("SELECT 1 FROM files WHERE path = ? AND status = 'downloaded'", (p,)):
                known.add(p)
        return known

    # ─── ratings ────────────────────────────────────────────────
    def set_rating(self, path: str, rating) -> None:
        if rating is None:
            self._run("DELETE FROM ratings WHERE path = ?", (path,))
        else:
            self._run(
                """INSERT INTO ratings (path, rating) VALUES (?, ?)
                   ON CONFLICT (path) DO UPDATE SET rating = excluded.rating,
                                                    rated_at = datetime('now')""",
                (path, rating),
            )

    def marked_files(self, mark_type=None) -> list:
        """Kept files rated 'delete', with their channel title."""
        return self._all(
            f"""WITH {KEPT}, m AS (SELECT k.*, {MARK_TYPE_SQL} AS mark_type FROM kept k)
                SELECT m.*, COALESCE(c.title, 'Channel ' || m.channel_id) AS title
                FROM m LEFT JOIN channels c ON c.id = m.channel_id
                WHERE m.rating = 'delete' AND (? IS NULL OR m.mark_type = ?)
                ORDER BY title, m.at DESC""", (mark_type, mark_type))

    def mark_to_delete(self, items) -> None:
        pairs = []
        for it in items:
            if isinstance(it, tuple):
                pairs.append((it[0], it[1]))
            elif isinstance(it, dict):
                pairs.append((it["path"], it.get("reason")))
            else:
                pairs.append((it, None))
        self._with_retry(
            lambda c: c.executemany(
                """INSERT INTO ratings (path, rating, reason) VALUES (?, 'delete', ?)
                   ON CONFLICT (path) DO UPDATE SET rating = 'delete',
                       reason = COALESCE(excluded.reason, ratings.reason),
                       rated_at = datetime('now')""",
                pairs,
            ),
            write=True,
        )

    def marked_summary(self) -> dict:
        row = self._one(f"WITH {KEPT} SELECT COUNT(*) AS n, SUM(size) AS size "
                        "FROM kept WHERE rating = 'delete'")
        return {"count": row["n"], "size": row["size"] or 0}

    def marked_counts(self) -> dict:
        """Count and size of marked files per mark type."""
        rows = self._all(f"""WITH {KEPT}
            SELECT {MARK_TYPE_SQL} AS t, COUNT(*) AS n, SUM(k.size) AS size
            FROM kept k WHERE k.rating = 'delete' GROUP BY t""")
        out = {t: {"count": 0, "size": 0} for t in MARK_TYPES}
        for r in rows:
            out[r["t"]] = {"count": r["n"], "size": r["size"] or 0}
        return out

    def clear_marked(self, mark_type=None) -> int:
        if mark_type is None:
            return self._run("DELETE FROM ratings WHERE rating = 'delete'")
        return self._run(
            f"DELETE FROM ratings AS k WHERE k.rating = 'delete' AND {MARK_TYPE_SQL} = ?",
            (mark_type,))

    # ─── media info ─────────────────────────────────────────────
    def unscanned(self, force: bool = False) -> list:
        where = "k.kind IN ('images', 'videos', 'audio')"
        if not force:
            where += " AND NOT EXISTS (SELECT 1 FROM media_info m WHERE m.path = k.path)"
        return self._all(f"""WITH {KEPT} SELECT k.path, k.kind FROM kept k WHERE {where}""")

    def save_media_info(self, path, width, height, duration, has_audio, codec, phash, error,
                        pix_fmt=None, audio_codec=None, container=None) -> None:
        self._run(
            """INSERT OR REPLACE INTO media_info
                   (path, width, height, duration, has_audio, codec, pix_fmt, audio_codec, container, phash, error)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (path, width, height, duration, has_audio, codec, pix_fmt, audio_codec, container, phash, error),
        )

    def videos_to_check(self, force: bool = False) -> list:
        """Kept videos that need browser-compatibility probing or conversion."""
        compat_sql = (
            "m.path IS NOT NULL AND m.error IS NULL "
            "AND m.codec = 'h264' AND m.pix_fmt IN ('yuv420p', 'yuvj420p') "
            "AND (m.audio_codec IS NULL OR m.audio_codec IN ('aac', 'mp3')) "
            "AND m.container = 'mp4' AND (LOWER(f.path) LIKE '%.mp4' OR LOWER(f.path) LIKE '%.m4v')"
        )
        where = "" if force else f"AND NOT ({compat_sql})"
        return self._all(
            f"""SELECT f.path, MIN(f.media_key) AS media_key, MIN(f.channel_id) AS channel_id,
                       MIN(f.message_id) AS message_id, MAX(f.grouped_id) AS grouped_id,
                       MAX(f.size) AS size, MAX(f.caption) AS caption, MAX(f.msg_date) AS msg_date
                FROM files f
                LEFT JOIN media_info m ON m.path = f.path
                WHERE f.status = 'downloaded' AND f.kind = 'videos' AND f.channel_id IS NOT NULL
                  AND f.media_key NOT LIKE 'converted:%'
                  AND NOT EXISTS (
                      SELECT 1 FROM files f2
                      WHERE f2.media_key = 'converted:' || f.media_key AND f2.status = 'downloaded'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM ratings r
                      WHERE r.path = f.path AND r.rating = 'delete'
                        AND json_valid(r.reason) AND json_extract(r.reason, '$.type') = 'converted'
                  )
                  {where}
                GROUP BY f.path
                ORDER BY MIN(f.downloaded_at) DESC"""
        )

    def save_converted_video(self, orig_path: str, new_path: str, new_size: int,
                             new_sha256: str, info: dict, reason_json: str) -> bool:
        """Register the verified converted MP4 and queue the original to To delete (converted)."""
        def _tx(c):
            orig = c.execute(
                """SELECT media_key, channel_id, message_id, grouped_id, caption, msg_date
                   FROM files WHERE path = ? AND status = 'downloaded'
                   ORDER BY CASE WHEN media_key LIKE 'converted:%' THEN 1 ELSE 0 END LIMIT 1""",
                (orig_path,),
            ).fetchone()
            if not orig:
                return False
            conv_key = f"converted:{orig['media_key']}"
            c.execute(
                """INSERT INTO files (media_key, channel_id, message_id, grouped_id, path, kind, mime, size,
                                      sha256, caption, msg_date)
                   VALUES (?, ?, ?, ?, ?, 'videos', 'video/mp4', ?, ?, ?, ?)
                   ON CONFLICT (media_key) DO UPDATE SET
                       channel_id = excluded.channel_id, message_id = excluded.message_id,
                       grouped_id = COALESCE(excluded.grouped_id, files.grouped_id),
                       path = excluded.path, kind = 'videos', mime = 'video/mp4',
                       size = excluded.size, sha256 = excluded.sha256, caption = excluded.caption,
                       msg_date = excluded.msg_date, status = 'downloaded',
                       downloaded_at = datetime('now'), deleted_at = NULL""",
                (conv_key, orig["channel_id"], orig["message_id"], orig["grouped_id"],
                 new_path, new_size, new_sha256, orig["caption"], orig["msg_date"]),
            )
            c.execute(
                """INSERT OR REPLACE INTO media_info
                       (path, width, height, duration, has_audio, codec, pix_fmt, audio_codec, container, phash, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)""",
                (new_path, info.get("width"), info.get("height"), info.get("duration"),
                 info.get("has_audio"), info.get("codec"), info.get("pix_fmt"),
                 info.get("audio_codec"), info.get("container")),
            )
            c.execute(
                """INSERT INTO ratings (path, rating, reason) VALUES (?, 'delete', ?)
                   ON CONFLICT (path) DO UPDATE SET rating = 'delete',
                       reason = excluded.reason, rated_at = datetime('now')""",
                (orig_path, reason_json),
            )
            return True
        return self._with_retry(_tx, write=True)

    def media_info_summary(self) -> dict:
        row = self._one(
            f"""WITH {KEPT} SELECT
                    COUNT(*) AS total,
                    SUM(EXISTS (SELECT 1 FROM media_info m WHERE m.path = k.path)) AS scanned,
                    SUM(EXISTS (SELECT 1 FROM media_info m WHERE m.path = k.path
                                AND m.error IS NOT NULL)) AS failed
                FROM kept k WHERE k.kind IN ('images', 'videos', 'audio')""")
        return {"files": row["total"], "scanned": row["scanned"] or 0, "failed": row["failed"] or 0}

    def short_videos(self, seconds: float) -> list:
        """Kept videos shorter than `seconds` that are not marked to delete yet."""
        return self._all(
            f"""WITH {KEPT} SELECT path, size, duration FROM kept
                WHERE kind = 'videos' AND duration IS NOT NULL AND duration < ?
                  AND rating IS NOT 'delete'""", (seconds,))

    def image_candidates_for_play(self) -> list:
        """Kept images not yet marked To delete, with optional cached CLIP vector."""
        return self._all(
            f"""WITH {KEPT}
                SELECT k.path, k.size, ml.clip
                FROM kept k
                LEFT JOIN ml_results ml ON ml.path = k.path
                WHERE k.kind = 'images'
                  AND (k.rating IS NULL OR k.rating != 'delete')
                ORDER BY k.channel_id, k.at DESC"""
        )

    def visual_duplicate_candidates(self, kinds=None) -> list:
        """Kept images/videos that have phash (media_info) or clip (ml_results), not rated 'delete'."""
        wanted = tuple(k for k in (kinds or ("images", "videos")) if k in ("images", "videos"))
        if not wanted:
            return []
        marks = ",".join("?" * len(wanted))
        return self._all(
            f"""WITH {KEPT}
                SELECT k.path, k.kind, k.channel_id, k.size, k.at,
                       COALESCE(m.width, ml.width, k.width) AS width,
                       COALESCE(m.height, ml.height, k.height) AS height,
                       COALESCE(m.duration, k.duration) AS duration,
                       m.has_audio, m.phash, ml.clip
                FROM kept k
                LEFT JOIN media_info m ON m.path = k.path
                LEFT JOIN ml_results ml ON ml.path = k.path
                WHERE k.kind IN ({marks})
                  AND (m.phash IS NOT NULL OR ml.clip IS NOT NULL)
                  AND (k.rating IS NULL OR k.rating != 'delete')
                ORDER BY k.channel_id, k.at ASC""",
            wanted,
        )

    # ─── study sources + ML results ─────────────────────────────
    def is_study_source(self, channel_id: int) -> bool:
        return self._one("SELECT 1 FROM study_sources WHERE channel_id = ?", (channel_id,)) is not None

    def set_study_source(self, channel_id: int, on: bool) -> None:
        if on:
            self._run("INSERT OR IGNORE INTO study_sources (channel_id) VALUES (?)", (channel_id,))
        else:
            self._run("DELETE FROM study_sources WHERE channel_id = ?", (channel_id,))

    def ml_todo(self, channel_id: int | None, model: str, force: bool = False, require_study: bool = True) -> list:
        """Images and videos to analyze with this model."""
        clauses = [
            f"k.kind IN {ML_KINDS}",
            """NOT EXISTS (SELECT 1 FROM ratings r2 WHERE r2.path = k.path AND r2.rating = 'delete'
                           AND json_valid(r2.reason) AND json_extract(r2.reason, '$.type') = 'converted')""",
        ]
        params = []
        if channel_id is not None:
            clauses.append("k.channel_id = ?")
            params.append(channel_id)
        if require_study:
            clauses.append("EXISTS (SELECT 1 FROM study_sources s WHERE s.channel_id = k.channel_id)")
        if not force:
            clauses.append("NOT EXISTS (SELECT 1 FROM ml_results r WHERE r.path = k.path AND r.model = ?)")
            params.append(model)
        where = " AND ".join(clauses)
        return self._all(f"WITH {KEPT} SELECT k.path, k.kind, k.duration FROM kept k WHERE {where} ORDER BY k.at", params)

    def ml_summary(self, channel_id: int, model=None) -> dict:
        """Counts for one channel; with a model, only results from that model count as done."""
        row = self._one(
            f"""WITH {KEPT} SELECT COUNT(*) AS images,
                    COUNT(r.path) AS done,
                    SUM(r.error IS NOT NULL) AS errors,
                    SUM(r.face_count > 0) AS with_faces,
                    SUM(r.face_count) AS faces
                FROM kept k LEFT JOIN ml_results r
                     ON r.path = k.path AND (? IS NULL OR r.model = ?)
                WHERE k.channel_id = ? AND k.kind IN {ML_KINDS}""", (model, model, channel_id))
        return {"images": row["images"], "done": row["done"], "errors": row["errors"] or 0,
                "with_faces": row["with_faces"] or 0, "faces": row["faces"] or 0}

    def channel_categories(self, channel_id: int) -> list:
        """Distinct ML category tags present in one channel."""
        rows = self._all(
            f"""WITH {KEPT} SELECT DISTINCT k.category FROM kept k
                WHERE k.channel_id = ? AND k.category IS NOT NULL AND k.category != ''
                ORDER BY k.category""",
            (channel_id,),
        )
        return [r["category"] for r in rows]

    def save_ml_result(self, path, model, clip=None, width=None, height=None, faces=(),
                       error=None, category=None, cat_score=None, category_scores=None) -> None:
        """Replace the result for one image. faces: [(x, y, w, h, score, vector bytes)]."""
        def _tx(c):
            if not c.execute(
                    "SELECT 1 FROM files WHERE path = ? AND status = 'downloaded'", (path,)).fetchone():
                return  # deleted while it was being analyzed
            for sql in FORGET_ML:
                c.execute(sql, (path,))
            c.execute(
                """INSERT OR REPLACE INTO ml_results
                       (path, model, clip, width, height, face_count,
                        category, cat_score, category_scores, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (path, model, clip, width, height, None if error else len(faces),
                 category, cat_score, category_scores, error))
            c.executemany(
                "INSERT INTO faces (path, x, y, w, h, score, vector) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(path, *f) for f in faces])
        self._with_retry(_tx, write=True)

    def face_boxes(self, path: str) -> list:
        return self._all("SELECT id, x, y, w, h, score FROM faces WHERE path = ? ORDER BY x", (path,))

    def face(self, face_id: int):
        return self._one(
            """SELECT fc.id, fc.path, fc.x, fc.y, fc.w, fc.h, fc.vector, r.width, r.height
               FROM faces fc LEFT JOIN ml_results r ON r.path = fc.path
               WHERE fc.id = ?""",
            (face_id,),
        )

    def channel_faces(self, channel_id: int) -> list:
        """(id, path, vector) of every face in the kept files of one channel."""
        return self._all(
            """SELECT id, path, vector FROM faces WHERE path IN
                   (SELECT path FROM files WHERE status = 'downloaded' AND channel_id = ?)""",
            (channel_id,))

    def all_faces(self) -> list:
        """(id, path, vector) of every face across all kept files in all channels."""
        return self._all(
            """SELECT id, path, vector FROM faces WHERE path IN
                   (SELECT path FROM files WHERE status = 'downloaded' AND channel_id IS NOT NULL)"""
        )

    def group_faces(self, kind: str, group_id: int) -> list:
        """Face records belonging to files in the given automatic group."""
        if kind == "look":
            paths_sql = "SELECT path FROM look_members WHERE group_id = ?"
        else:
            paths_sql = "SELECT DISTINCT fc.path FROM face_members m JOIN faces fc ON fc.id = m.face_id WHERE m.group_id = ?"
        return self._all(
            f"""SELECT fc.id, fc.path, fc.x, fc.y, fc.w, fc.h, fc.score, fc.vector,
                       r.width, r.height
                FROM faces fc
                JOIN files f ON f.path = fc.path AND f.status = 'downloaded'
                LEFT JOIN ml_results r ON r.path = fc.path
                WHERE fc.path IN ({paths_sql})
                GROUP BY fc.id
                ORDER BY fc.score DESC""",
            (group_id,),
        )

    def group_members_of(self, kind: str, paths) -> list:
        """(path, group_id, face_id) rows for the given paths; face_id is NULL for look groups."""
        if not paths:
            return []
        if kind == "look":
            sql = "SELECT path, group_id, NULL AS face_id FROM look_members WHERE path IN (SELECT value FROM json_each(?))"
        else:
            sql = """SELECT fc.path, m.group_id, fc.id AS face_id
                     FROM face_members m JOIN faces fc ON fc.id = m.face_id
                     WHERE fc.path IN (SELECT value FROM json_each(?))"""
        return self._all(sql, (json.dumps(list(paths)),))

    def package_siblings(self,matched_paths: list, max_msg_gap: int = 12, max_seconds: int = 10) -> dict:
        """Find kept images/videos in the same Telegram package/post as any path in `matched_paths`.

        Uses: (1) Telegram grouped_id (album), (2) tight (channel_id, message_id, msg_date) burst,
        and (3) non-generic shared caption within the same channel.
        Returns {path: {"anchor": anchor_path, "reason": "album"|"burst"|"caption"}}.
        """
        if not matched_paths:
            return {}
        from datetime import datetime

        def _parse_dt(raw):
            if not raw:
                return None
            try:
                return datetime.fromisoformat(raw).replace(tzinfo=None)
            except ValueError:
                return None

        matched_set = set(matched_paths)
        marks = ",".join("?" * len(matched_paths))
        anchors = self._all(
            f"""SELECT path, channel_id, message_id, grouped_id, msg_date, caption, sha256
                FROM files
                WHERE status = 'downloaded' AND channel_id IS NOT NULL AND path IN ({marks})""",
            list(matched_paths),
        )
        # Also include cross-channel forwards of the exact same file (matching sha256) as anchors
        shas = sorted({a["sha256"] for a in anchors if a["sha256"]})
        if shas:
            sha_marks = ",".join("?" * len(shas))
            extra_anchors = self._all(
                f"""SELECT path, channel_id, message_id, grouped_id, msg_date, caption, sha256
                    FROM files
                    WHERE status = 'downloaded' AND channel_id IS NOT NULL AND sha256 IN ({sha_marks})""",
                shas,
            )
            anchors = list(anchors) + list(extra_anchors)

        by_channel = {}
        for a in anchors:
            by_channel.setdefault(a["channel_id"], []).append({
                "path": a["path"],
                "msg_id": a["message_id"],
                "grouped_id": a["grouped_id"],
                "dt": _parse_dt(a["msg_date"]),
                "caption": (a["caption"] or "").strip(),
            })

        out = {}
        for ch_id, ch_anchors in by_channel.items():
            rows = self._all(
                f"""SELECT path, message_id, grouped_id, msg_date, caption
                    FROM files
                    WHERE status = 'downloaded' AND channel_id = ? AND kind IN {ML_KINDS}""",
                (ch_id,),
            )
            cap_counts = {}
            for r in rows:
                cap = (r["caption"] or "").strip()
                if len(cap) >= 8:
                    cap_counts[cap] = cap_counts.get(cap, 0) + 1

            by_grouped = {}
            by_cap = {}
            burst_anchors = []
            for a in ch_anchors:
                if a["grouped_id"] is not None:
                    by_grouped.setdefault(a["grouped_id"], a["path"])
                cap = a["caption"]
                if len(cap) >= 8 and cap_counts.get(cap, 999) <= 25:
                    by_cap.setdefault(cap, a["path"])
                if a["msg_id"] is not None and a["dt"] is not None:
                    burst_anchors.append(a)

            for r in rows:
                p = r["path"]
                if p in matched_set or p in out:
                    continue
                gid = r["grouped_id"]
                if gid is not None and gid in by_grouped:
                    out[p] = {"anchor": by_grouped[gid], "reason": "album"}
                    continue
                mid, dt = r["message_id"], _parse_dt(r["msg_date"])
                if mid is not None and dt is not None:
                    hit = next(
                        (a["path"] for a in burst_anchors
                         if abs(mid - a["msg_id"]) <= max_msg_gap
                         and abs((dt - a["dt"]).total_seconds()) <= max_seconds),
                        None,
                    )
                    if hit:
                        out[p] = {"anchor": hit, "reason": "burst"}
                        continue
                cap = (r["caption"] or "").strip()
                if cap and cap in by_cap:
                    out[p] = {"anchor": by_cap[cap], "reason": "caption"}
        return out

    def kept_rows(self, paths) -> list:
        """Kept rows for the given paths, in the same order."""
        if not paths:
            return []
        marks = ",".join("?" * len(paths))
        by_path = {r["path"]: r for r in self._all(
            f"WITH {KEPT} SELECT * FROM kept WHERE path IN ({marks})", list(paths))}
        return [by_path[p] for p in paths if p in by_path]

    # ─── automatic groups ───────────────────────────────────────
    def setting(self, key: str, default=None):
        row = self._one("SELECT value FROM settings WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value) -> None:
        self._run("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))

    def group_items(self, kind: str, new_only: bool, count_only: bool = False):
        """(item, vector) to group, oldest first: kept files of study-source channels.
        look: item = path, vector = CLIP; face: item = face id, vector = face vector."""
        study = """SELECT DISTINCT f.path FROM files f JOIN study_sources s ON s.channel_id = f.channel_id
                   WHERE f.status = 'downloaded'"""
        if kind == "look":
            cols, order = "r.path AS item, r.clip AS vector", "ORDER BY r.processed_at, r.path"
            sql = f"""FROM ml_results r WHERE r.clip IS NOT NULL AND r.path IN ({study})
                      {"AND r.path NOT IN (SELECT path FROM look_members)" if new_only else ""}"""
        else:
            cols, order = "fc.id AS item, fc.vector", "ORDER BY fc.id"
            sql = f"""FROM faces fc WHERE fc.path IN ({study})
                      {"AND fc.id NOT IN (SELECT face_id FROM face_members)" if new_only else ""}"""
        if count_only:
            return self._one(f"SELECT COUNT(*) AS n {sql}")["n"]
        return self._all(f"SELECT {cols} {sql} {order}")

    def groups_state(self, kind: str) -> list:
        return self._all("SELECT id, vsum, size FROM ml_groups WHERE kind = ?", (kind,))

    def face_group_members(self) -> list:
        """(face id, group id, vector) of every grouped face."""
        return self._all("""SELECT m.face_id, m.group_id, fc.vector
                            FROM face_members m JOIN faces fc ON fc.id = m.face_id ORDER BY m.face_id""")

    def save_grouping(self, kind: str, groups: dict, members: list, merges: list, rebuild: bool) -> dict:
        """Write one grouping run in a single transaction.
        groups: {key: (vsum bytes, size)} where an int key is an existing group and a str key is new.
        members: [(item, group key, score)]; merges: [(from id, into id)] of existing groups.
        Returns {group key: group id}."""
        table, col = ("look_members", "path") if kind == "look" else ("face_members", "face_id")
        def _tx(c):
            if rebuild:
                c.execute(f"DELETE FROM {table}")
                c.execute("DELETE FROM ml_groups WHERE kind = ?", (kind,))
            for src, dst in merges:
                c.execute(f"UPDATE {table} SET group_id = ? WHERE group_id = ?", (dst, src))
                c.execute("DELETE FROM ml_groups WHERE id = ?", (src,))
            ids = {}
            for key, (vsum, size) in groups.items():
                if isinstance(key, int):
                    c.execute("""UPDATE ml_groups SET vsum = ?, size = ?, updated_at = datetime('now')
                                 WHERE id = ?""", (vsum, size, key))
                    ids[key] = key
                else:
                    ids[key] = c.execute("INSERT INTO ml_groups (kind, vsum, size) VALUES (?, ?, ?)",
                                         (kind, vsum, size)).lastrowid
            c.executemany(f"INSERT OR REPLACE INTO {table} ({col}, group_id, score) VALUES (?, ?, ?)",
                          [(item, ids[key], score) for item, key, score in members])
            return ids
        return self._with_retry(_tx, write=True)

    def group_cards(self, kind: str, min_images: int) -> list:
        """Groups with at least `min_images` kept images, biggest first, with a cover."""
        if kind == "look":
            members = """SELECT m.group_id, m.path, m.score, NULL AS face_id FROM look_members m"""
        else:
            members = """SELECT m.group_id, fc.path, m.score, fc.id AS face_id
                         FROM face_members m JOIN faces fc ON fc.id = m.face_id"""
        return self._all(
            f"""WITH {KEPT}, mem AS ({members}),
                live AS (SELECT mem.*, k.kind AS file_kind, k.channel_id FROM mem JOIN kept k ON k.path = mem.path),
                stats AS (SELECT group_id, COUNT(DISTINCT path) AS images,
                                 COUNT(DISTINCT channel_id) AS channels FROM live GROUP BY group_id),
                best AS (SELECT group_id, path, face_id, file_kind,
                                ROW_NUMBER() OVER (PARTITION BY group_id ORDER BY score DESC) AS rn
                         FROM live)
                SELECT s.group_id AS id, s.images, s.channels, b.path AS cover, b.file_kind AS cover_kind,
                       fc.x, fc.y, fc.w, fc.h, r.width, r.height
                FROM stats s JOIN best b ON b.group_id = s.group_id AND b.rn = 1
                LEFT JOIN faces fc ON fc.id = b.face_id
                LEFT JOIN ml_results r ON r.path = b.path
                WHERE s.images >= ? ORDER BY s.images DESC, s.group_id""", (min_images,))

    def group_summary(self, kind: str) -> dict:
        table = "look_members" if kind == "look" else "face_members"
        row = self._one(f"""SELECT COUNT(*) AS items, COUNT(DISTINCT group_id) AS n_groups FROM {table}""")
        return {"items": row["items"], "groups": row["n_groups"]}

    def group_paths(self, kind: str, group_id: int) -> list:
        """[(path, score)] of the kept files in a group, best first."""
        if kind == "look":
            members = "SELECT path, score FROM look_members WHERE group_id = ?"
        else:
            members = """SELECT fc.path, MAX(m.score) AS score FROM face_members m
                         JOIN faces fc ON fc.id = m.face_id WHERE m.group_id = ? GROUP BY fc.path"""
        return [(r["path"], r["score"]) for r in self._all(
            f"""SELECT m.path, m.score FROM ({members}) m
                WHERE EXISTS (SELECT 1 FROM files f WHERE f.path = m.path AND f.status = 'downloaded')
                ORDER BY m.score DESC, m.path""", (group_id,))]

    # ─── channels ───────────────────────────────────────────────
    def channel_titles(self) -> dict:
        return {str(r["id"]): r["title"] for r in self._all("SELECT id, title FROM channels")}

    def save_channel(self, channel_id: int, title, username) -> None:
        self._run(
            """INSERT INTO channels (id, title, username) VALUES (?, ?, ?)
               ON CONFLICT (id) DO UPDATE SET title = excluded.title, username = excluded.username""",
            (channel_id, title, username),
        )

    def channel_downloaded(self, channel_id: int, title, username) -> None:
        self.save_channel(channel_id, title, username)
        self._run(
            """UPDATE channels SET last_downloaded_at = datetime('now'),
                   first_downloaded_at = COALESCE(first_downloaded_at, datetime('now'))
               WHERE id = ?""",
            (channel_id,),
        )

    def extra_idents(self) -> list:
        return [r["ident"] for r in
                self._all("SELECT ident FROM channels WHERE ident IS NOT NULL ORDER BY rowid")]

    def add_extra(self, channel_id: int, title, username, ident: str) -> None:
        self.save_channel(channel_id, title, username)
        def _tx(c):
            c.execute("UPDATE channels SET ident = ? WHERE id = ?", (ident, channel_id))
            c.execute(
                "INSERT INTO channel_events (channel_id, ident, event) VALUES (?, ?, 'added')",
                (channel_id, ident),
            )
        self._with_retry(_tx, write=True)

    def remove_extra(self, ident: str) -> None:
        def _tx(c):
            for r in c.execute("SELECT id FROM channels WHERE ident = ?", (ident,)).fetchall():
                c.execute(
                    "INSERT INTO channel_events (channel_id, ident, event) VALUES (?, ?, 'removed')",
                    (r["id"], ident),
                )
            c.execute("UPDATE channels SET ident = NULL WHERE ident = ?", (ident,))
        self._with_retry(_tx, write=True)


def _kinds_filter(kinds):
    if not kinds:
        return "", []
    return f" AND k.kind IN ({','.join('?' * len(kinds))})", list(kinds)

