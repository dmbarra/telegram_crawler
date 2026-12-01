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
