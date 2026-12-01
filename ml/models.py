"""Models used by the ML service and the test script.

CLIP ViT-B-32 (open_clip, LAION-2B) → 512-number image vector.
YuNet (face detection) + SFace (face recognition, OpenCV) → box + 128-number face vector.
"""
import io
import json
import os
from pathlib import Path

import cv2
import numpy as np

CLIP_MODEL, CLIP_WEIGHTS = "ViT-B-32", "laion2b_s34b_b79k"
MODELS_DIR = Path(os.getenv("MODELS_DIR", "/models"))
FACE_MAX_SIDE = int(os.getenv("FACE_MAX_SIDE", "1920"))
FACE_MIN_SCORE = float(os.getenv("FACE_MIN_SCORE", "0.58"))
# SFace cosine score: >= 0.363 means same person (OpenCV's published threshold).
SAME_PERSON = 0.363
# Saved with every result; a new value means old results get processed again.
MODEL_ID = f"clip-{CLIP_MODEL}-{CLIP_WEIGHTS}+yunet-2023mar+sface-2021dec-v2"

DEFAULT_CATEGORIES = {
    "paris":  "a close-up portrait of a person's face",
    "tokyo":  "a person wearing everyday casual clothing",
    "rome":   "a person in summer swimwear or resort attire",
    "london": "an artistic studio figure study",
    "berlin": "a close-up detail shot without a face",
    "oslo":   "an indoor room, landscape, object, or screenshot without people",
}


def load_categories() -> dict:
    raw = (os.getenv("ML_CATEGORIES") or "").strip()
    if not raw:
        return dict(DEFAULT_CATEGORIES)
    parsed = json.loads(raw)
    if not isinstance(parsed, dict) or not parsed:
        raise ValueError("ML_CATEGORIES must be a non-empty JSON object mapping label -> prompt")
    return {str(k): str(v) for k, v in parsed.items()}


def load_score_weights() -> dict:
    raw = (os.getenv("ML_SCORE_WEIGHTS") or "").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        return {str(k): float(v) for k, v in json.loads(raw).items()}
    weights = {}
    for part in raw.split(","):
        if ":" in part:
            k, v = part.split(":", 1)
            weights[k.strip()] = float(v.strip())
        elif part.strip():
            weights[part.strip()] = 1.0
    return weights


def normalize(v: np.ndarray) -> np.ndarray:
    v = v.astype(np.float32)
    return v / np.maximum(np.linalg.norm(v, axis=-1, keepdims=True), 1e-12)


class Clip:
    def __init__(self, categories: dict | None = None):
        import open_clip
        import torch
        torch.set_num_threads(os.cpu_count() or 4)
        self.torch = torch
        self.model, _, self.preprocess = open_clip.create_model_and_transforms(
            CLIP_MODEL, pretrained=CLIP_WEIGHTS)
        self.model.eval()
        self.tokenizer = open_clip.get_tokenizer(CLIP_MODEL)
        cats = categories or load_categories()
        self.category_names = list(cats.keys())
        self.category_vectors = self.texts(list(cats.values()))
        self.score_weights = load_score_weights()
        self.play_pos = self.texts([
            "a video player thumbnail with a play button triangle icon in the center",
            "a fake video screenshot with a centered circular play button overlay",
        ]).mean(axis=0)
        self.play_pos /= max(float(np.linalg.norm(self.play_pos)), 1e-12)
        self.play_neg = self.texts([
            "a clean photograph without any play button icon or UI overlay",
            "a normal picture with no centered play icon or media player buttons",
        ]).mean(axis=0)
        self.play_neg /= max(float(np.linalg.norm(self.play_neg)), 1e-12)

    def embed(self, images) -> np.ndarray:
        """PIL images → (N, 512) normalized vectors."""
        batch = self.torch.stack([self.preprocess(im.convert("RGB")) for im in images])
        with self.torch.no_grad():
            return normalize(self.model.encode_image(batch).float().numpy())

    def texts(self, texts) -> np.ndarray:
        with self.torch.no_grad():
            return normalize(self.model.encode_text(self.tokenizer(texts)).float().numpy())

    def classify(self, vector: np.ndarray) -> tuple:
        """Zero-shot classification against category prompts.
        Returns (best_category, scores_dict, cat_score).
        """
        logits = 100.0 * (self.category_vectors @ vector)
        logits = logits - logits.max()
        probs = np.exp(logits)
        probs /= probs.sum()
        scores = {name: round(float(p), 4) for name, p in zip(self.category_names, probs)}
        best = self.category_names[int(probs.argmax())]
        if self.score_weights:
            cat_score = round(min(1.0, max(0.0, sum(scores.get(k, 0.0) * w for k, w in self.score_weights.items()))), 3)
        else:
            cat_score = round(float(scores[best]), 3)
        return best, scores, cat_score

    def play_score(self, vector: np.ndarray) -> float:
        """Probability [0..1] that CLIP sees a video play-button overlay."""
        logits = 100.0 * np.array([float(self.play_pos @ vector), float(self.play_neg @ vector)])
        logits -= logits.max()
        probs = np.exp(logits)
        return round(float(probs[0] / probs.sum()), 3)


class Faces:
    def __init__(self, min_score: float = FACE_MIN_SCORE):
        self.detector = cv2.FaceDetectorYN.create(
            str(MODELS_DIR / "yunet.onnx"), "", (320, 320), score_threshold=min_score)
        self.recognizer = cv2.FaceRecognizerSF.create(str(MODELS_DIR / "sface.onnx"), "")

    def find(self, img) -> list:
        """BGR image → [{"box": [x, y, w, h] in original pixels, "score", "vector" (128,)}]."""
        scale = min(1.0, FACE_MAX_SIDE / max(img.shape[:2]))
        if scale < 1:
            img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        self.detector.setInputSize((img.shape[1], img.shape[0]))
        _, found = self.detector.detect(img)
        faces = []
        for row in found if found is not None else []:
            vector = self.recognizer.feature(self.recognizer.alignCrop(img, row))
            faces.append({
                "box": [round(float(v) / scale, 1) for v in row[:4]],
                "score": float(row[-1]),
                "vector": normalize(vector[0]),
            })
        return faces


def decode(data: bytes):
    """Image bytes → (PIL image, BGR array). Raises ValueError if unreadable."""
    from PIL import Image
    try:
        pil = Image.open(io.BytesIO(data))
        pil.load()
    except OSError as e:
        raise ValueError(f"not an image: {e}") from e
    bgr = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if bgr is None:
        bgr = cv2.cvtColor(np.asarray(pil.convert("RGB")), cv2.COLOR_RGB2BGR)
    return pil, bgr


def geo_play_score(bgr: np.ndarray) -> float:
    """Detect a centered right-pointing play triangle (▶) overlay in [0.0 .. 1.0]."""
    h, w = bgr.shape[:2]
    if h < 40 or w < 40:
        return 0.0
    # Crop central 60% where video play overlays are placed
    y0, y1 = int(h * 0.20), int(h * 0.80)
    x0, x1 = int(w * 0.20), int(w * 0.80)
    crop = bgr[y0:y1, x0:x1]
    ch, cw = crop.shape[:2]
    scale = min(1.0, 320.0 / max(ch, cw))
    if scale < 1.0:
        crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    gh, gw = gray.shape
    crop_area = float(gh * gw)

    masks = [
        cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 21, -8),
        cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 21, 8),
        cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1],
        cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1],
        cv2.dilate(cv2.Canny(gray, 50, 150), np.ones((2, 2), np.uint8), iterations=1),
    ]

    best = 0.0
    for mask in masks:
        contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        # Collect bounding boxes of larger circular/badge contours to reward enclosed triangles
        badges = []
        for cnt in contours:
            a = cv2.contourArea(cnt)
            if 150 <= a <= 0.55 * crop_area:
                bx, by, bw, bh = cv2.boundingRect(cnt)
                if 0.65 <= bw / max(bh, 1) <= 1.55:
                    badges.append((bx, by, bw, bh))

        for cnt in contours:
            area = cv2.contourArea(cnt)
            if area < 45 or area > 0.25 * crop_area:
                continue
            bx, by, bw, bh = cv2.boundingRect(cnt)
            if not (0.50 <= bw / max(bh, 1) <= 1.45):
                continue
            # Must be near center of the image
            cx, cy = bx + bw * 0.5, by + bh * 0.5
            dist_center = ((cx - gw * 0.5) / gw) ** 2 + ((cy - gh * 0.5) / gh) ** 2
            if dist_center > 0.09:  # ~30% radius from image center
                continue

            peri = cv2.arcLength(cnt, True)
            if peri <= 0:
                continue
            approx = cv2.approxPolyDP(cnt, 0.045 * peri, True)
            if len(approx) != 3:
                continue
            hull = cv2.convexHull(cnt)
            hull_area = cv2.contourArea(hull)
            if hull_area <= 0 or area / hull_area < 0.85:
                continue

            pts = sorted(approx.reshape(3, 2).tolist(), key=lambda p: p[0])
            p0, p1, p2 = pts
            # Left edge near-vertical, right tip centered vertically
            left_dx = abs(p0[0] - p1[0])
            left_dy = abs(p0[1] - p1[1])
            mid_y = 0.5 * (p0[1] + p1[1])
            if left_dx > 0.26 * bw or left_dy < 0.70 * bh:
                continue
            if p2[0] < max(p0[0], p1[0]) + 0.52 * bw:
                continue
            if abs(p2[1] - mid_y) > 0.24 * bh:
                continue

            # Verify interior vs border contrast
            tri_mask = np.zeros((gh, gw), dtype=np.uint8)
            cv2.drawContours(tri_mask, [approx], -1, 255, -1)
            ring_mask = cv2.dilate(tri_mask, np.ones((7, 7), np.uint8)) - tri_mask
            in_px = gray[tri_mask > 0]
            ring_px = gray[ring_mask > 0]
            if len(in_px) < 10 or len(ring_px) < 10:
                continue
            contrast = abs(float(in_px.mean()) - float(ring_px.mean()))
            if contrast < 20.0:
                continue

            enclosed = any(
                ex <= cx <= ex + ew and ey <= cy <= ey + eh
                and 1.25 * bw <= ew <= 5.0 * bw and 1.25 * bh <= eh <= 5.0 * bh
                for ex, ey, ew, eh in badges
            )
            score = 0.55
            score += min(0.20, (contrast - 20.0) / 160.0)
            score += max(0.0, 0.15 * (1.0 - dist_center / 0.09))
            if enclosed:
                score += 0.15
            best = max(best, min(1.0, score))
    return round(best, 3)


def detect_play_icon(bgr: np.ndarray, clip_obj: Clip | None = None, clip_vec: np.ndarray | None = None,
                     sensitivity: str = "normal") -> dict:
    """Combined OpenCV geometry + CLIP play-button detection."""
    geo = geo_play_score(bgr)
    p_play = clip_obj.play_score(clip_vec) if (clip_obj is not None and clip_vec is not None) else None

    if sensitivity == "strict":
        hit = (geo >= 0.78 and (p_play is None or p_play >= 0.45)) or (geo >= 0.90)
    elif sensitivity == "broad":
        hit = (geo >= 0.55) or (p_play is not None and p_play >= 0.78 and geo >= 0.35) or (p_play is not None and p_play >= 0.92)
    else:  # normal
        hit = (geo >= 0.65 and (p_play is None or p_play >= 0.30)) or (geo >= 0.85) or (p_play is not None and p_play >= 0.88 and geo >= 0.45)

    combined = round(max(geo, p_play or 0.0) if hit else min(geo, p_play if p_play is not None else geo), 3)
    return {"fake_play": bool(hit), "score": combined, "geo": geo, "clip_play": p_play}
