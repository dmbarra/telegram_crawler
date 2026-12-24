"""Media info scan: size, duration, audio and a perceptual hash, read with ffprobe/ffmpeg.

Runs on demand on its own thread. Only files without a media_info row are scanned.
"""
import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from src.config import DOWNLOADS_DIR

FFPROBE_BIN = os.getenv("FFPROBE_BIN", "ffprobe")
FFMPEG_BIN = os.getenv("FFMPEG_BIN", "ffmpeg")
WORKERS = 4
VIDEO_DHASH_SHARES = (0.1, 0.3, 0.5, 0.7, 0.9)
MIN_DHASH_CONTRAST = 12


def probe(path) -> dict:
    out = subprocess.run(
        [FFPROBE_BIN, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True, timeout=30, check=True,
    ).stdout
    data = json.loads(out or b"{}")
    streams = data.get("streams", [])
    fmt = data.get("format", {})
    video = next(
        (s for s in streams
         if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")),
        next((s for s in streams if s.get("codec_type") == "video"), {}),
    )
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = fmt.get("duration")
    raw_fmt = fmt.get("format_name") or ""
    fmt_parts = [p.strip() for p in raw_fmt.split(",") if p.strip()]
    container = "mp4" if "mp4" in fmt_parts else (fmt_parts[0] if fmt_parts else None)
    return {
        "width": video.get("width"),
        "height": video.get("height"),
        "duration": float(duration) if duration not in (None, "N/A") else None,
        "has_audio": int(audio is not None),
        "codec": video.get("codec_name") or next((s.get("codec_name") for s in streams), None),
        "pix_fmt": video.get("pix_fmt"),
        "audio_codec": audio.get("codec_name") if audio else None,
        "container": container,
        "video_index": video.get("index"),
        "audio_index": audio.get("index") if audio else None,
    }


def _dhash_from_raw(raw: bytes, min_contrast: int = 0):
    """64-bit difference hash from a 9x8 grayscale buffer; None if too flat."""
    if len(raw) != 72:
        raise ValueError("could not read pixels")
    if min_contrast and (max(raw) - min(raw)) < min_contrast:
        return None
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (raw[row * 9 + col] > raw[row * 9 + col + 1])
    return f"{bits:016x}"


def _grab_dhash(path, seek_sec=None, min_contrast: int = 0):
    cmd = [FFMPEG_BIN, "-v", "error"]
    if seek_sec and seek_sec > 0:
        cmd += ["-ss", f"{seek_sec:.2f}"]
    cmd += [
        "-i", str(path), "-frames:v", "1",
        "-vf", "scale=9:8:flags=area,format=gray", "-f", "rawvideo", "-",
    ]
    raw = subprocess.run(cmd, capture_output=True, timeout=30, check=True).stdout
    return _dhash_from_raw(raw, min_contrast=min_contrast)


def dhash(path) -> str:
    """64-bit difference hash as 16 hex chars: close hashes = similar pictures."""
    return _grab_dhash(path)


def video_dhash(path, duration=None) -> str | None:
    """Comma-separated 64-bit difference hashes sampled across a video, skipping flat frames."""
    shares = VIDEO_DHASH_SHARES if (duration and duration > 0.5) else (0.0,)
    hashes = []
    for share in shares:
        try:
            h = _grab_dhash(path, seek_sec=(duration * share if duration else 0.0),
                            min_contrast=MIN_DHASH_CONTRAST)
        except (subprocess.SubprocessError, OSError, ValueError):
            continue
        if h and h not in hashes:
            hashes.append(h)
    return ",".join(hashes) if hashes else None


class Scanner:
    def __init__(self, library):
        self.library = library
        self._lock = threading.Lock()
        self.running = False
        self.done = self.total = self.errors = 0
        self.started_at = self.finished_at = None

    def snapshot(self) -> dict:
        with self._lock:
            state = {"running": self.running, "done": self.done, "total": self.total,
                     "errors": self.errors, "started_at": self.started_at,
                     "finished_at": self.finished_at}
        return {**state, **self.library.media_info_summary()}

    def start(self, force: bool = False, on_done=None):
        """Returns an error message, or None if the scan started."""
        with self._lock:
            if self.running:
                return "A scan is already running"
            todo = self.library.unscanned(force=force)
            if not todo:
                return "Nothing to scan: every file already has media info"
            self.running = True
            self.done, self.total, self.errors = 0, len(todo), 0
            self.started_at, self.finished_at = time.time(), None
        threading.Thread(target=self._run, args=(todo, on_done), daemon=True, name="mediainfo").start()
        return None

    def _run(self, todo, on_done=None):
        try:
            with ThreadPoolExecutor(WORKERS) as pool:
                for ok in pool.map(self._scan_one, todo):
                    with self._lock:
                        self.done += 1
                        self.errors += not ok
        finally:
            with self._lock:
                self.running = False
                self.finished_at = time.time()
            if on_done:
                try:
                    on_done()
                except Exception:
                    pass

    def _scan_one(self, row) -> bool:
        path = DOWNLOADS_DIR / row["path"]
        if not path.is_file():
            return False
        info = {"width": None, "height": None, "duration": None, "has_audio": None,
                "codec": None, "pix_fmt": None, "audio_codec": None, "container": None,
                "phash": None, "error": None}
        try:
            probed = probe(path)
            for k in ("width", "height", "duration", "has_audio", "codec", "pix_fmt", "audio_codec", "container"):
                info[k] = probed.get(k)
            if row["kind"] == "images":
                info["phash"] = dhash(path)
            elif row["kind"] == "videos":
                info["phash"] = video_dhash(path, info.get("duration"))
        except (subprocess.SubprocessError, OSError, ValueError) as e:
            info["error"] = str(e)[:300] or type(e).__name__
        self.library.save_media_info(row["path"], **info)
        return info["error"] is None
