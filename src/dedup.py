"""Content fingerprints (SHA-256) and the duplicates report, from the library."""
import hashlib
from pathlib import Path


def hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def find_duplicates(library, downloads_dir: Path) -> list:
    """[{group, sha, keep, dups: [rel...], size}] — keep = oldest file (first downloaded).
    A group is one channel (its id, as text)."""
    by_key = {}
    seen = set()
    for r in library.kept_files():
        rel = r["path"]
        if not r["sha256"] or r["channel_id"] is None or rel in seen \
                or not (downloads_dir / rel).is_file():
            continue
        seen.add(rel)
        by_key.setdefault((str(r["channel_id"]), r["sha256"]), []).append((r["downloaded_at"], rel, r["size"] or 0))
    out = []
    for (group, sha), files in by_key.items():
        if len(files) < 2:
            continue
        files.sort()
        out.append({
            "group": group,
            "sha": sha,
            "keep": files[0][1],
            "dups": [r for _, r, _ in files[1:]],
            "size": files[0][2],
        })
    out.sort(key=lambda d: (d["group"].lower(), d["keep"]))
    return out


def _parse_hashes(raw_hash, kind: str) -> list[int]:
    if not raw_hash or not isinstance(raw_hash, str):
        return []
    parts = [raw_hash] if kind == "images" else raw_hash.split(",")
    hashes = []
    for p in parts:
        p = p.strip()
        if len(p) != 16:
            continue
        try:
            val = int(p, 16)
        except ValueError:
            continue
        # Ignore flat all-0 / all-1 frame hashes in videos to avoid matching blank frames.
        if kind == "videos" and val in (0, (1 << 64) - 1):
            continue
        hashes.append(val)
    return hashes


def _video_hashes_match(h_i: list[int], h_j: list[int], max_hamming: int) -> bool:
    if not h_i or not h_j:
        return False
    needed = min(2, len(h_i), len(h_j))
    hits_i = sum(1 for a in h_i if any((a ^ b).bit_count() <= max_hamming for b in h_j))
    if hits_i < needed:
        return False
    hits_j = sum(1 for b in h_j if any((a ^ b).bit_count() <= max_hamming for a in h_i))
    return hits_j >= needed


def _fmt_duration(seconds) -> str:
    if seconds is None:
        return ""
    s = float(seconds)
    if s < 60:
        return f"{s:.1f}s"
    m, rem = divmod(int(round(s)), 60)
    if m < 60:
        return f"{m}m{rem:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m{rem:02d}s"


def _fmt_res(item: dict, kind: str) -> str:
    res = f"{item.get('width') or '?'}x{item.get('height') or '?'}"
    if kind == "videos" and item.get("duration") is not None:
        return f"{res} · {_fmt_duration(item['duration'])}"
    return res


def find_visual_duplicates(candidates: list, max_hamming: int = 4, min_clip_sim: float = 0.96, scope: str = "channel") -> dict:
    """Detect perceptual and semantic duplicate images and videos using hybrid pHash + CLIP embeddings.

    Images are compared only against images; videos only against videos (without restricting by
    duration, so shorter preview clips still match full videos). Among matched copies, keeps the
    longest video (within ~5% / 2s tolerance) and highest resolution, then audio/size/earliest date.
    Returns: {"count", "size", "duplicates": [...], "clusters_count"}
    """
    try:
        import numpy as np
    except ImportError:
        np = None

    # Group candidates by (scope, kind) so images and videos are never compared against each other.
    grouped = {}
    for c in candidates:
        kind = c.get("kind") or "images"
        scope_key = str(c.get("channel_id") or "all") if scope == "channel" else "global"
        grouped.setdefault((scope_key, kind), []).append(c)

    all_duplicates = []
    total_clusters = 0

    for (_scope_key, kind), items in grouped.items():
        if len(items) < 2:
            continue

        # Pre-parse pHash list and CLIP embeddings
        for item in items:
            item["_hashes"] = _parse_hashes(item.get("phash"), kind)

            raw_clip = item.get("clip")
            if raw_clip and isinstance(raw_clip, (bytes, memoryview)) and np is not None:
                try:
                    vec = np.frombuffer(raw_clip, dtype="<f4")
                    norm = np.linalg.norm(vec)
                    item["_clip"] = (vec / norm) if norm > 0 else None
                except Exception:
                    item["_clip"] = None
            else:
                item["_clip"] = None

        n = len(items)
        parent = list(range(n))

        def find(i):
            path = []
            while parent[i] != i:
                path.append(i)
                i = parent[i]
            for node in path:
                parent[node] = i
            return i

        def union(i, j):
            ri, rj = find(i), find(j)
            if ri != rj:
                parent[ri] = rj

        # Compare pairs
        for i in range(n):
            item_i = items[i]
            h_i = item_i["_hashes"]
            c_i = item_i["_clip"]
            for j in range(i + 1, n):
                item_j = items[j]
                h_j = item_j["_hashes"]
                c_j = item_j["_clip"]

                is_dup = False
                # 1. Check pHash difference
                if kind == "images":
                    if h_i and h_j and (h_i[0] ^ h_j[0]).bit_count() <= max_hamming:
                        is_dup = True
                elif _video_hashes_match(h_i, h_j, max_hamming):
                    is_dup = True

                # 2. Check CLIP cosine similarity if not already matched
                if not is_dup and c_i is not None and c_j is not None:
                    sim = float(np.dot(c_i, c_j))
                    if sim >= min_clip_sim:
                        is_dup = True

                if is_dup:
                    union(i, j)

        # Build clusters
        clusters = {}
        for idx in range(n):
            root = find(idx)
            clusters.setdefault(root, []).append(items[idx])

        for root, cluster in clusters.items():
            if len(cluster) < 2:
                continue
            total_clusters += 1

            if kind == "videos":
                max_dur = max((float(x.get("duration") or 0.0) for x in cluster), default=0.0)
                dur_tol = max(2.0, 0.05 * max_dur)

                def _rank(x):
                    w = x.get("width") or 0
                    h = x.get("height") or 0
                    sz = x.get("size") or 0
                    dur = float(x.get("duration") or 0.0)
                    near_longest = (max_dur - dur) <= dur_tol if max_dur > 0 else True
                    return (
                        0 if near_longest else 1,
                        -(w * h),
                        -(1 if x.get("has_audio") else 0),
                        -sz,
                        -dur,
                        str(x.get("at") or ""),
                    )
            else:
                def _rank(x):
                    w = x.get("width") or 0
                    h = x.get("height") or 0
                    sz = x.get("size") or 0
                    dt = str(x.get("at") or "")
                    return (-(w * h), -sz, dt)

            cluster.sort(key=_rank)
            keeper = cluster[0]
            keeper_res = _fmt_res(keeper, kind)

            for dup in cluster[1:]:
                all_duplicates.append({
                    "path": dup["path"],
                    "size": dup.get("size") or 0,
                    "keeper": keeper["path"],
                    "keeper_res": keeper_res,
                    "dup_res": _fmt_res(dup, kind),
                    "channel_id": dup.get("channel_id"),
                })

    return {
        "count": len(all_duplicates),
        "size": sum(d["size"] for d in all_duplicates),
        "duplicates": all_duplicates,
        "clusters_count": total_clusters,
    }

