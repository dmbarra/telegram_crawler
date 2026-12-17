"""Video compatibility check & conversion to browser-safe MP4 (H.264 + AAC + faststart).

Incompatible videos are converted to <name>_h264.mp4, verified with ffprobe, registered in
library.db, and the original file is queued in To delete (type 'converted') for final verification.
"""
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from src.config import DOWNLOADS_DIR
from src.dedup import hash_file
from src.mediainfo import FFMPEG_BIN, FFPROBE_BIN, probe

COMPATIBLE_PIX_FMTS = {"yuv420p", "yuvj420p"}
COMPATIBLE_AUDIO = {None, "aac", "mp3"}
COMPATIBLE_EXTS = (".mp4", ".m4v")


def ffmpeg_available() -> bool:
    return bool(shutil.which(FFMPEG_BIN) and shutil.which(FFPROBE_BIN))


def is_browser_compatible(info: dict, rel_path: str) -> bool:
    """True when the file is already an 8-bit H.264 MP4 with browser-safe audio."""
    return (
        rel_path.lower().endswith(COMPATIBLE_EXTS)
        and info.get("container") == "mp4"
        and info.get("codec") == "h264"
        and info.get("pix_fmt") in COMPATIBLE_PIX_FMTS
        and info.get("audio_codec") in COMPATIBLE_AUDIO
    )


def _converted_dest(src: Path) -> Path:
    stem = src.stem
    candidate = src.with_name(f"{stem}_h264.mp4")
    idx = 1
    while candidate.exists():
        candidate = src.with_name(f"{stem}_h264_{idx}.mp4")
        idx += 1
    return candidate


def _format_codec(codec, pix_fmt) -> str:
    if codec and pix_fmt:
        return f"{codec} ({pix_fmt})"
    return codec or "unknown"


class VideoConverter:
    def __init__(self, library):
        self.library = library
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.running = False
        self.done = self.total = self.converted = self.skipped = self.errors = 0
        self.started_at = self.finished_at = None
        self.result = ""          # done | stopped | failed
        self.message = ""

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "running": self.running,
                "done": self.done,
                "total": self.total,
                "converted": self.converted,
                "skipped": self.skipped,
                "errors": self.errors,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "result": self.result,
                "message": self.message,
                "ffmpeg_available": ffmpeg_available(),
            }

    def start(self, force: bool = False, on_done=None):
        """Returns an error message, or None if conversion started."""
        if not ffmpeg_available():
            return "ffmpeg / ffprobe not found"
        with self._lock:
            if self.running:
                return "Video conversion is already running"
            todo = [dict(r) for r in self.library.videos_to_check(force=force)]
            if not todo:
                return "Nothing to convert: every video is already compatible"
            self._stop.clear()
            self.running = True
            self.done = self.converted = self.skipped = self.errors = 0
            self.total = len(todo)
            self.started_at, self.finished_at = time.time(), None
            self.result, self.message = "", ""
        threading.Thread(target=self._run, args=(todo, on_done), daemon=True, name="convert").start()
        return None

    def stop(self) -> None:
        self._stop.set()

    def _run(self, todo: list, on_done=None) -> None:
        result, message = "done", ""
        try:
            root = DOWNLOADS_DIR.resolve()
            for row in todo:
                if self._stop.is_set():
                    result = "stopped"
                    break
                try:
                    outcome = self._process_one(row, root)
                    with self._lock:
                        if outcome == "converted":
                            self.converted += 1
                        else:
                            self.skipped += 1
                except InterruptedError:
                    result = "stopped"
                    break
                except Exception as e:
                    with self._lock:
                        self.errors += 1
                        message = f"{row['path']}: {e}"
                with self._lock:
                    self.done += 1
        except Exception as e:
            result, message = "failed", str(e)
        finally:
            with self._lock:
                self.running = False
                self.finished_at = time.time()
                self.result = result
                self.message = message
            if on_done and result != "stopped":
                try:
                    on_done()
                except Exception:
                    pass

    def _run_ffmpeg(self, cmd: list) -> None:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        while proc.poll() is None:
            if self._stop.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise InterruptedError("stopped by user")
            time.sleep(0.25)
        if proc.returncode != 0:
            err = (proc.stderr.read() if proc.stderr else b"").decode(errors="replace").strip()
            raise ValueError(err[-300:] or f"ffmpeg exited with code {proc.returncode}")

    def _verify_output(self, tmp: Path, orig_info: dict) -> dict:
        if not tmp.is_file() or tmp.stat().st_size <= 0:
            raise ValueError("Converted file is empty")
        new_info = probe(tmp)
        if not is_browser_compatible(new_info, tmp.name):
            raise ValueError(
                f"Output failed compatibility check ({_format_codec(new_info.get('codec'), new_info.get('pix_fmt'))})"
            )
        if not (new_info.get("width") and new_info.get("height")):
            raise ValueError("Converted video has invalid dimensions")
        new_dur = new_info.get("duration") or 0
        if new_dur <= 0:
            raise ValueError("Converted video has zero duration")
        orig_dur = orig_info.get("duration") or 0
        if orig_dur > 1.0 and new_dur < orig_dur * 0.9:
            raise ValueError(f"Converted video duration truncated ({new_dur:.1f}s vs {orig_dur:.1f}s)")
        if orig_info.get("has_audio") and not new_info.get("has_audio"):
            raise ValueError("Converted video is missing its audio stream")
        return new_info

    def _process_one(self, row: dict, root: Path) -> str:
        rel = row["path"]
        src = DOWNLOADS_DIR / rel
        if not src.is_file():
            return "skipped"

        info = probe(src)
        self.library.save_media_info(
            rel,
            info.get("width"),
            info.get("height"),
            info.get("duration"),
            info.get("has_audio"),
            info.get("codec"),
            None,
            None,
            pix_fmt=info.get("pix_fmt"),
            audio_codec=info.get("audio_codec"),
            container=info.get("container"),
        )
        if is_browser_compatible(info, rel):
            return "skipped"

        vid_idx = info.get("video_index")
        if vid_idx is None:
            raise ValueError("No video stream found")

        dest = _converted_dest(src)
        tmp = dest.with_name(dest.stem + ".tmp.mp4")

        v_ok = info.get("codec") == "h264" and info.get("pix_fmt") in COMPATIBLE_PIX_FMTS
        v_args = ["-c:v", "copy"] if v_ok else [
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast", "-crf", "22",
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        ]
        if not info.get("has_audio") or info.get("audio_index") is None:
            a_map, a_args = [], ["-an"]
        elif info.get("audio_codec") in ("aac", "mp3"):
            a_map, a_args = ["-map", f"0:{info['audio_index']}"], ["-c:a", "copy"]
        else:
            a_map, a_args = ["-map", f"0:{info['audio_index']}"], ["-c:a", "aac", "-b:a", "128k"]

        cmd = [
            FFMPEG_BIN, "-y", "-loglevel", "error",
            "-i", str(src),
            "-map", f"0:{vid_idx}", *a_map,
            *v_args, *a_args,
            "-movflags", "+faststart",
            str(tmp),
        ]

        try:
            self._run_ffmpeg(cmd)
            new_info = self._verify_output(tmp, info)
            os.replace(tmp, dest)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

        try:
            new_size = dest.stat().st_size
            new_sha = hash_file(dest)
            new_rel = dest.resolve().relative_to(root).as_posix()
            reason = json.dumps({
                "type": "converted",
                "converted_path": new_rel,
                "from_codec": _format_codec(info.get("codec"), info.get("pix_fmt")),
                "to_codec": _format_codec(new_info.get("codec"), new_info.get("pix_fmt")),
                "orig_size": src.stat().st_size,
                "new_size": new_size,
            })
            if not self.library.save_converted_video(rel, new_rel, new_size, new_sha, new_info, reason):
                dest.unlink(missing_ok=True)
                return "skipped"
        except Exception:
            dest.unlink(missing_ok=True)
            raise
        return "converted"
