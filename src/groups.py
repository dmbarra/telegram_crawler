"""Automatic groups from stored vectors: 'look' (CLIP image vectors) and 'face' (face vectors).

Look: each new item joins the closest group average if close enough, else starts a new group.
Afterwards, changed groups that came close to another group are merged. Only the group
centroids are compared. Face: each face joins the group of its most similar face (cluster_faces).
Rebuild regroups everything with the current match setting.
"""
import threading
import time

import numpy as np

KINDS = ("look", "face")
# Loose, Normal, Strict: minimum cosine to join. Face Normal is SFace's same-person line.
LEVELS = {"look": (0.75, 0.80, 0.85), "face": (0.32, 0.363, 0.45)}
DEFAULT_LEVEL = 2
# Two face groups merge when this many face pairs match across them (fewer if a group is smaller).
MERGE_PAIRS = 3


def _unit(v):
    return v / (np.linalg.norm(v) or 1.0)


class _State:
    """Centroids in one growing matrix, so each new item is a single matrix-vector product."""

    def __init__(self, dim):
        self.keys, self.sizes, self.vsums = [], [], []
        self.centroids = np.zeros((64, dim), np.float32)

    def add(self, key, vsum, size):
        if len(self.keys) == len(self.centroids):
            self.centroids = np.concatenate([self.centroids, np.zeros_like(self.centroids)])
        self.centroids[len(self.keys)] = _unit(vsum)
        self.keys.append(key)
        self.vsums.append(vsum.astype(np.float32))
        self.sizes.append(size)

    def closest(self, v):
        n = len(self.keys)
        if not n:
            return -1, -1.0
        sims = self.centroids[:n] @ v
        j = int(sims.argmax())
        return j, float(sims[j])

    def join(self, j, v):
        self.vsums[j] = self.vsums[j] + v
        self.sizes[j] += 1
        self.centroids[j] = _unit(self.vsums[j])

    def remove(self, j):
        """Swap-remove row j; returns nothing, indexes after the call change."""
        last = len(self.keys) - 1
        if j != last:
            self.centroids[j] = self.centroids[last]
            self.keys[j], self.sizes[j], self.vsums[j] = self.keys[last], self.sizes[last], self.vsums[last]
        self.centroids[last] = 0
        self.keys.pop(), self.sizes.pop(), self.vsums.pop()


def cluster(existing, items, threshold, progress=None) -> dict:
    """existing: [(id, vsum bytes, size)]; items: [(item, vector bytes)].
    Returns {"groups", "members", "merges", "created", "joined", "merged"} for Library.save_grouping."""
    vectors = [np.frombuffer(v, "<f4") for _, v in items]
    dim = len(vectors[0]) if vectors else (len(np.frombuffer(existing[0][1], "<f4")) if existing else 1)
    state = _State(dim)
    for gid, vsum, size in existing:
        state.add(gid, np.frombuffer(vsum, "<f4"), size)

    members, changed = [], set()
    created = joined = 0
    for n, ((item, _), v) in enumerate(zip(items, vectors)):
        j, score = state.closest(v)
        if j >= 0 and score >= threshold:
            state.join(j, v)
            key = state.keys[j]
            joined += 1
        else:
            key = f"new{n}"
            state.add(key, v, 1)
            score = 1.0
            created += 1
        members.append((item, key, score))
        changed.add(key)
        if progress and n % 200 == 0:
            progress(n, len(items))

    # Merge changed groups that are now close to another group.
    alias, merges, merged = {}, [], 0
    todo = list(changed)
    while todo:
        key = todo.pop()
        if key in alias or key not in state.keys:
            continue
        i = state.keys.index(key)
        sims = state.centroids[:len(state.keys)] @ state.centroids[i]
        sims[i] = -2
        j = int(sims.argmax())
        if sims[j] < threshold:
            continue
        a, b = state.keys[i], state.keys[j]
        # Keep existing groups (stable ids); else keep the bigger one.
        if isinstance(a, int) != isinstance(b, int):
            keep, drop = (a, b) if isinstance(a, int) else (b, a)
        else:
            keep, drop = (a, b) if state.sizes[i] >= state.sizes[j] else (b, a)
        ki, di = state.keys.index(keep), state.keys.index(drop)
        state.vsums[ki] = state.vsums[ki] + state.vsums[di]
        state.sizes[ki] += state.sizes[di]
        state.centroids[ki] = _unit(state.vsums[ki])
        state.remove(di)
        alias[drop] = keep
        if isinstance(drop, int):
            merges.append((drop, keep))
        changed.discard(drop)
        changed.add(keep)
        todo.append(keep)
        merged += 1

    def resolve(key):
        while key in alias:
            key = alias[key]
        return key

    merges = [(src, resolve(dst)) for src, dst in merges]
    groups = {}
    for key in changed:
        i = state.keys.index(key)
        groups[key] = (state.vsums[i].astype("<f4").tobytes(), state.sizes[i])
    return {
        "groups": groups,
        "members": [(item, resolve(key), score) for item, key, score in members],
        "merges": merges, "created": created, "joined": joined, "merged": merged,
    }


def cluster_faces(existing, items, threshold, progress=None) -> dict:
    """existing: [(face id, group id, vector bytes)] already grouped; items: [(face id, vector bytes)].
    Each face joins the group of its most similar face, not the group average, so side views
    and different light still find the person. Same output as cluster()."""
    vecs = [np.frombuffer(v, "<f4") for _, _, v in existing] + [np.frombuffer(v, "<f4") for _, v in items]
    if not items:
        return {"groups": {}, "members": [], "merges": [], "created": 0, "joined": 0, "merged": 0}
    m = np.stack(vecs).astype(np.float32)
    base = len(existing)
    labels = [gid for _, gid, _ in existing] + [None] * len(items)
    scores = []
    created = joined = 0
    for n in range(len(items)):
        i = base + n
        j, score = -1, -1.0
        if i:
            sims = m[:i] @ m[i]
            j = int(sims.argmax())
            score = float(sims[j])
        if score >= threshold:
            labels[i] = labels[j]
            joined += 1
        else:
            labels[i] = f"new{n}"
            score = 1.0
            created += 1
        scores.append(score)
        if progress and n % 200 == 0:
            progress(n, len(items))

    keys = list(dict.fromkeys(labels))
    code_of = {k: c for c, k in enumerate(keys)}
    codes = np.array([code_of[k] for k in labels])
    sizes = np.bincount(codes, minlength=len(keys))

    # Count matching face pairs between different groups (each pair once, at least one new face).
    pairs = {}
    for start in range(base, len(labels), 1024):
        block = m[start:start + 1024] @ m.T
        for r, row in enumerate(block):
            i = start + r
            hit = (row[:i] >= threshold) & (codes[:i] != codes[i])
            others, counts = np.unique(codes[:i][hit], return_counts=True)
            for o, c in zip(others.tolist(), counts.tolist()):
                key = (min(o, codes[i]), max(o, codes[i]))
                pairs[key] = pairs.get(key, 0) + c

    parent = list(range(len(keys)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    merged = 0
    for (a, b), count in pairs.items():
        if count >= min(MERGE_PAIRS, sizes[a], sizes[b]):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb
                merged += 1

    comps = {}
    for c in range(len(keys)):
        comps.setdefault(find(c), []).append(c)
    resolve, merges, groups = {}, [], {}
    new_codes = set(codes[base:].tolist())
    for members_codes in comps.values():
        # Keep existing groups (stable ids), the biggest first.
        keep = max(members_codes, key=lambda c: (isinstance(keys[c], int), sizes[c]))
        for c in members_codes:
            resolve[keys[c]] = keys[keep]
            if c != keep and isinstance(keys[c], int):
                merges.append((keys[c], keys[keep]))
        if len(members_codes) > 1 or keep in new_codes:
            rows = np.isin(codes, members_codes)
            groups[keys[keep]] = (m[rows].sum(axis=0).astype("<f4").tobytes(), int(rows.sum()))

    return {
        "groups": groups,
        "members": [(item, resolve[labels[base + n]], scores[n]) for n, (item, _) in enumerate(items)],
        "merges": merges, "created": created, "joined": joined, "merged": merged,
    }


class Grouper:
    def __init__(self, library):
        self.library = library
        self._lock = threading.Lock()
        self.running = False
        self.mode = ""            # new | rebuild
        self.kind = ""
        self.done = self.total = 0
        self.started_at = self.finished_at = None
        self.results = {}
        self.error = ""

    def level(self, kind: str) -> int:
        try:
            level = int(self.library.setting(f"match_{kind}", DEFAULT_LEVEL))
        except ValueError:
            level = DEFAULT_LEVEL
        return level if 1 <= level <= len(LEVELS[kind]) else DEFAULT_LEVEL

    def set_level(self, kind: str, level: int) -> None:
        self.library.set_setting(f"match_{kind}", level)

    def snapshot(self) -> dict:
        with self._lock:
            state = {"running": self.running, "mode": self.mode, "kind": self.kind,
                     "done": self.done, "total": self.total, "started_at": self.started_at,
                     "finished_at": self.finished_at, "results": dict(self.results),
                     "error": self.error}
        state["levels"] = {k: self.level(k) for k in KINDS}
        state["summary"] = {k: self.library.group_summary(k) for k in KINDS}
        state["new"] = {k: self.library.group_items(k, new_only=True, count_only=True) for k in KINDS}
        return state

    def start(self, rebuild: bool):
        """Returns an error message, or None if the run started."""
        with self._lock:
            if self.running:
                return "Grouping is already running"
            self.running, self.mode, self.kind = True, "rebuild" if rebuild else "new", ""
            self.done = self.total = 0
            self.started_at, self.finished_at = time.time(), None
            self.results, self.error = {}, ""
        threading.Thread(target=self._run, args=(rebuild,), daemon=True, name="groups").start()
        return None

    def _progress(self, done, total):
        with self._lock:
            self.done, self.total = done, total

    def _run(self, rebuild):
        try:
            for kind in KINDS:
                items = self.library.group_items(kind, new_only=not rebuild)
                with self._lock:
                    self.kind, self.done, self.total = kind, 0, len(items)
                if not items:
                    self.results[kind] = {"items": 0, "created": 0, "joined": 0, "merged": 0}
                    continue
                threshold = LEVELS[kind][self.level(kind) - 1]
                if kind == "face":
                    existing = [] if rebuild else [tuple(r) for r in self.library.face_group_members()]
                    out = cluster_faces(existing, items, threshold, self._progress)
                else:
                    existing = [] if rebuild else [tuple(r) for r in self.library.groups_state(kind)]
                    out = cluster(existing, items, threshold, self._progress)
                self.library.save_grouping(kind, out["groups"], out["members"], out["merges"], rebuild)
                with self._lock:
                    self.done = len(items)
                    self.results[kind] = {"items": len(items), "created": out["created"],
                                          "joined": out["joined"], "merged": out["merged"]}
        except Exception as e:  # shown in the UI; the next run starts clean
            self.error = f"{type(e).__name__}: {e}"
        finally:
            with self._lock:
                self.running = False
                self.finished_at = time.time()
