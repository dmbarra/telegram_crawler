"""Detect images (.jpg/.png/.webp) that have a fake video play-button icon overlay.

Uses the ML service (/detect-play: OpenCV centered triangle geometry + CLIP) when available,
with fast pre-screening on already-stored CLIP vectors, and falls back to a local
ffmpeg + numpy centered right-triangle detector if the ML container is not running.
"""
import base64
import json
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from src.config import DOWNLOADS_DIR
from src.mediainfo import FFMPEG_BIN
from src.ml import ML_URL, ServiceDown, _call, health

WORKERS = 4
SENSITIVITIES = ("strict", "normal", "broad")


def _play_vectors():
    data = _call("GET", "/play-vectors", timeout=5)
    pos = np.frombuffer(base64.b64decode(data["pos"]), "<f4")
    neg = np.frombuffer(base64.b64decode(data["neg"]), "<f4")
    return pos, neg


def _detect_remote(path, sensitivity: str) -> dict | None:
    raw = path.read_bytes()
    req = urllib.request.Request(
        f"{ML_URL}/detect-play?sensitivity={sensitivity}",
        data=raw,
        method="POST",
        headers={"Content-Type": "application/octet-stream"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise FileNotFoundError("ML service missing /detect-play")
        if e.code in (400, 413, 422):
            return None
        raise ServiceDown(f"ML HTTP {e.code}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ServiceDown(str(e))


def _triangle_kernel(r: int) -> np.ndarray:
    """Zero-mean right-pointing triangle (▶) + surround ring kernel."""
    w = max(4, int(round(r * 1.55)))
    pad = max(3, r // 3)
    h_tot = 2 * r + 1 + 2 * pad
    w_tot = w + 1 + 2 * pad
    yy, xx = np.mgrid[0:h_tot, 0:w_tot]
    cy, x0 = r + pad, pad
    # Right-pointing triangle: x in [x0, x0 + w], |y - cy| <= r * (1 - (x - x0)/w)
    dx = xx - x0
    dy = np.abs(yy - cy)
    inside = (dx >= 0) & (dx <= w) & (dy <= r * (1.0 - dx / float(w)))
    # Border ring (1..pad px around triangle)
    ring = (dx >= -pad) & (dx <= w + pad) & (dy <= r * (1.0 - (dx - pad * 0.5) / float(w)) + pad) & (~inside)
    k = np.zeros((h_tot, w_tot), dtype=np.float32)
    n_in = int(inside.sum())
    n_ring = int(ring.sum())
    if n_in == 0 or n_ring == 0:
        return k
    k[inside] = 1.0 / n_in
    k[ring] = -1.0 / n_ring
    return k


_KERNELS = {r: _triangle_kernel(r) for r in (8, 12, 16, 22, 28)}


def _detect_play_ffmpeg(path, sensitivity: str = "normal") -> dict | None:
    """Local CPU fallback: crop center 50% at 160x160 via ffmpeg and correlate ▶ kernels."""
    try:
        raw = subprocess.run(
            [FFMPEG_BIN, "-v", "error", "-i", str(path), "-frames:v", "1",
             "-vf", "crop=iw*0.5:ih*0.5:iw*0.25:ih*0.25,scale=160:160,format=gray",
             "-f", "rawvideo", "-"],
            capture_output=True, timeout=20, check=True,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    if len(raw) != 160 * 160:
        return None
    img = np.frombuffer(raw, dtype=np.uint8).reshape(160, 160).astype(np.float32)

    best_score = 0.0
    f_img = np.fft.rfft2(img)
    for r, k in _KERNELS.items():
        kh, kw = k.shape
        pad_k = np.zeros_like(img)
        pad_k[:kh, :kw] = k
        corr = np.fft.irfft2(f_img * np.conj(np.fft.rfft2(pad_k)), s=(160, 160))
        # Restrict top-left origin so kernel center stays inside [30..130] (inner 62% of center crop)
        y_max = 160 - kh
        x_max = 160 - kw
        valid = corr[16:max(17, y_max - 16), 16:max(17, x_max - 16)]
        if valid.size == 0:
            continue
        idx = int(np.argmax(np.abs(valid)))
        vy, vx = np.unravel_index(idx, valid.shape)
        vy += 16
        vx += 16
        contrast = abs(float(valid[vy - 16, vx - 16]))
        if contrast < 32.0:
            continue
        patch = img[vy:vy + kh, vx:vx + kw]
        in_vals = patch[k > 0]
        ring_vals = patch[k < 0]
        if in_vals.size < 10 or ring_vals.size < 10:
            continue
        in_std = float(in_vals.std())
        if in_std > 0.65 * contrast:
            continue
        # Check left vertical edge & top/bottom symmetry inside triangle
        half_h = kh // 2
        sym_diff = abs(float(patch[:half_h][k[:half_h] > 0].mean()) - float(patch[-half_h:][k[-half_h:] > 0].mean()))
        if sym_diff > 0.45 * contrast:
            continue
        score = min(1.0, 0.50 + (contrast - 32.0) / 140.0)
        best_score = max(best_score, score)

    thresh = {"strict": 0.78, "normal": 0.65, "broad": 0.54}.get(sensitivity, 0.65)
    return {"fake_play": best_score >= thresh, "score": round(best_score, 3)}


class FakePlayFinder:
    def __init__(self, library):
        self.library = library
        self._lock = threading.Lock()
        self.running = False
        self.done = self.total = self.errors = 0
        self.sensitivity = "normal"
        self.mode = ""
        self.results = []
        self.error = ""
        self.started_at = self.finished_at = None

    def snapshot(self) -> dict:
        with self._lock:
            total_bytes = sum(r["size"] for r in self.results)
            return {
                "running": self.running,
                "done": self.done,
                "total": self.total,
                "errors": self.errors,
                "found": len(self.results),
                "size_bytes": total_bytes,
                "sensitivity": self.sensitivity,
                "mode": self.mode,
                "error": self.error,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
            }

    def start(self, sensitivity: str = "normal"):
        if sensitivity not in SENSITIVITIES:
            sensitivity = "normal"
        with self._lock:
            if self.running:
                return "A fake-play scan is already running"
            todo = [dict(r) for r in self.library.image_candidates_for_play()]
            if not todo:
                return "No images found to check"
            self.running = True
            self.done, self.total, self.errors = 0, len(todo), 0
            self.sensitivity = sensitivity
            self.mode = ""
            self.results = []
            self.error = ""
            self.started_at, self.finished_at = time.time(), None
        threading.Thread(target=self._run, args=(todo, sensitivity), daemon=True, name="fake-play").start()
        return None

    def apply(self) -> tuple:
        with self._lock:
            if self.running:
                return None, "Wait until the scan finishes"
            items = [
                (r["path"], json.dumps({
                    "type": "fake_play",
                    "label": "fake play",
                    "score": r["score"],
                    "method": r["method"],
                }))
                for r in self.results
            ]
            self.results = []
            self.finished_at = None
        if items:
            self.library.mark_to_delete(items)
        return len(items), None

    def _run(self, todo, sensitivity: str):
        use_ml = False
        pos = neg = None
        try:
            health()
            pos, neg = _play_vectors()
            use_ml = True
            with self._lock:
                self.mode = "ML + OpenCV"
        except (ServiceDown, FileNotFoundError, Exception):
            with self._lock:
                self.mode = "Local ffmpeg"

        try:
            if use_ml:
                # Screen stored CLIP vectors in memory first when available
                margin = {"strict": -0.02, "normal": -0.06, "broad": -0.10}[sensitivity]
                verify_list = []
                skipped = 0
                for row in todo:
                    raw_clip = row.get("clip")
                    if raw_clip:
                        vec = np.frombuffer(raw_clip, dtype="<f4")
                        diff = float((pos - neg) @ vec)
                        if diff < margin:
                            skipped += 1
                            continue
                    verify_list.append(row)
                with self._lock:
                    self.done += skipped

                for idx, row in enumerate(verify_list):
                    path = DOWNLOADS_DIR / row["path"]
                    if not path.is_file():
                        with self._lock:
                            self.done += 1
                        continue
                    try:
                        res = _detect_remote(path, sensitivity)
                        if res and res.get("fake_play"):
                            with self._lock:
                                self.results.append({
                                    "path": row["path"],
                                    "size": row.get("size") or 0,
                                    "score": res.get("score", 0.0),
                                    "method": "ml+cv",
                                })
                    except FileNotFoundError:
                        # Older ML container without /detect-play: fall back locally for remaining
                        use_ml = False
                        with self._lock:
                            self.mode = "Local ffmpeg"
                        self._run_local(verify_list[idx:], sensitivity)
                        return
                    except ServiceDown as e:
                        with self._lock:
                            self.error = f"ML disconnected ({e}); switched to local scan"
                            self.mode = "Local ffmpeg"
                        self._run_local(verify_list[idx:], sensitivity)
                        return
                    except OSError:
                        with self._lock:
                            self.errors += 1
                    with self._lock:
                        self.done += 1
            else:
                self._run_local(todo, sensitivity)
        except Exception as e:
            with self._lock:
                self.error = str(e)
        finally:
            with self._lock:
                self.running = False
                self.finished_at = time.time()

    def _run_local(self, rows, sensitivity: str):
        def _one(row):
            path = DOWNLOADS_DIR / row["path"]
            if not path.is_file():
                return None
            res = _detect_play_ffmpeg(path, sensitivity)
            if res and res.get("fake_play"):
                return {
                    "path": row["path"],
                    "size": row.get("size") or 0,
                    "score": res.get("score", 0.0),
                    "method": "ffmpeg",
                }
            return False

        with ThreadPoolExecutor(WORKERS) as pool:
            for out in pool.map(_one, rows):
                with self._lock:
                    self.done += 1
                    if isinstance(out, dict):
                        self.results.append(out)
                    elif out is None:
                        self.errors += 1
