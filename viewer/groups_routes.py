"""Viewer tabs for automatic groups: by look (CLIP), by face, and cross-group person + package view."""
from urllib.parse import quote
from flask import Blueprint, abort, current_app, jsonify, render_template, request

from src.faces import MIN_SCORES, SAME_PERSON, distinct_faces, same_person
from src.groups import KINDS, LEVELS
from viewer import config
from viewer.download_routes import _json_body
from viewer.helpers import face_crop, file_item, group_card, paginate
from viewer.routes import _per_page

bp = Blueprint("groups", __name__)

TITLES = {"look": "By look", "face": "By face"}
LEVEL_LABELS = ("Fewer, bigger groups", "Bigger groups", "Normal", "Smaller groups",
                "More, smaller groups")
MIN_IMAGES = 3


def _tg():
    return current_app.extensions["telegram"]


def _kind(kind):
    if kind not in KINDS:
        abort(404)
    return kind


@bp.route("/viewer/groups/<kind>")
def groups_page(kind):
    lib, grouper = _tg().library, _tg().grouper
    show_all = request.args.get("all") == "1"
    rows = lib.group_cards(_kind(kind), 1)
    shown = [r for r in rows if show_all or r["images"] >= MIN_IMAGES]
    paged = paginate(shown, _per_page(), request.args.get("page", 1, type=int))
    return render_template(
        "groups.html", kind=kind, titles=TITLES, cards=[group_card(r, kind) for r in paged.pop("items")],
        **paged, total=len(shown),
        pager_endpoint="groups.groups_page", pager_args={"kind": kind, **({"all": "1"} if show_all else {})},
        hidden=len(rows) - len(shown), show_all=show_all, min_images=MIN_IMAGES,
        level=grouper.level(kind), levels=list(zip(range(1, 6), LEVEL_LABELS, LEVELS[kind])))


@bp.route("/viewer/groups/<kind>/<int:gid>")
def group_page(kind, gid):
    lib = _tg().library
    matches = lib.group_paths(_kind(kind), gid)
    if not matches:
        abort(404)
    paged = paginate(matches, _per_page(), request.args.get("page", 1, type=int))
    page_matches = paged.pop("items")
    scores = dict(page_matches)
    files = [file_item(r) for r in lib.kept_rows([p for p, _ in page_matches])]
    for f in files:
        f["score"] = scores.get(f["rel"])
    group_faces = [
        {
            "id": gf["id"],
            "count": gf["count"],
            "src": "/media?p=" + quote(gf["path"]),
            "crop": face_crop(gf),
        }
        for gf in distinct_faces(lib.group_faces(kind, gid))
    ]
    return render_template(
        "group.html", kind=kind, gid=gid, titles=TITLES, files=files, total=len(matches), **paged,
        group_faces=group_faces,
        pager_endpoint="groups.group_page", pager_args={"kind": kind, "gid": gid},
        empty_text="This group has no files left.", tile_size=config.TILE_SIZE)


PERSON_SORTS = {
    "grouped": "Grouped with match",
    "faces": "Faces first",
    "newest": "Newest first",
}


@bp.route("/viewer/person")
def person_page():
    """Cross-channel / cross-group face view, optionally aggregated with same-package metadata."""
    lib = _tg().library
    face_id = request.args.get("face", type=int)
    if face_id is None:
        abort(404)
    query = lib.face(face_id)
    if not query:
        abort(404)

    min_score = request.args.get("min", SAME_PERSON, type=float)
    if min_score not in MIN_SCORES:
        min_score = SAME_PERSON
    include_pkg = request.args.get("pkg", "1") != "0"
    sort_mode = request.args.get("sort", "grouped")
    if sort_mode not in PERSON_SORTS:
        sort_mode = "grouped"
    from_kind = request.args.get("from_kind", "")
    if from_kind not in KINDS:
        from_kind = ""
    from_gid = request.args.get("from_gid", type=int)

    matches = same_person(query["vector"], lib.all_faces(), min_score)
    face_scores = {p: s for p, s, _ in matches}
    sibs = lib.package_siblings([p for p, _, _ in matches]) if include_pkg else {}

    if sort_mode == "faces":
        entries = [(p, face_scores[p], None) for p, _, _ in matches]
        entries += [(p, None, info["reason"]) for p, info in sorted(sibs.items())]
    elif sort_mode == "newest":
        all_paths = list({*face_scores.keys(), *sibs.keys()})
        rows_by_date = sorted(lib.kept_rows(all_paths), key=lambda r: r["at"] or "", reverse=True)
        entries = [
            (r["path"], face_scores.get(r["path"]), sibs[r["path"]]["reason"] if r["path"] in sibs else None)
            for r in rows_by_date
        ]
    else:
        by_anchor = {}
        for sib_path, info in sibs.items():
            by_anchor.setdefault(info["anchor"], []).append((sib_path, info["reason"]))
        entries = []
        placed = set()
        for p, s, _ in matches:
            entries.append((p, s, None))
            placed.add(p)
            for sib_path, reason in sorted(by_anchor.get(p, [])):
                if sib_path not in placed:
                    entries.append((sib_path, None, reason))
                    placed.add(sib_path)
        for sib_path, info in sorted(sibs.items()):
            if sib_path not in placed:
                entries.append((sib_path, None, info["reason"]))
                placed.add(sib_path)

    per = _per_page()
    paged = paginate(entries, per, request.args.get("page", 1, type=int))
    page_entries = paged.pop("items")
    entry_meta = {p: (s, r) for p, s, r in page_entries}
    titles = lib.channel_titles()
    rows = lib.kept_rows([p for p, _, _ in page_entries])
    files = []
    channels_seen = set()
    for r in rows:
        channels_seen.add(r["channel_id"])
        item = file_item(r)
        s, reason = entry_meta[item["rel"]]
        item["score"] = s
        item["pkg_reason"] = reason
        ch_title = titles.get(str(item["channel"]), f"Channel {item['channel']}")
        item["channel_title"] = ch_title
        item["label"] = f"{ch_title} · {item['label']}"
        if reason:
            item["ml"] = (f"{item['ml']} · " if item["ml"] else "") + f"Same package ({reason})"
        files.append(item)

    all_channels = {r["channel_id"] for r in lib.kept_rows([p for p, _, _ in entries])}
    pager_args = {
        "face": face_id, "min": min_score, "pkg": "1" if include_pkg else "0", "sort": sort_mode,
        **({"from_kind": from_kind, "from_gid": from_gid} if from_kind and from_gid is not None else {}),
    }
    return render_template(
        "person.html",
        files=files,
        total=len(entries),
        face_count=len(matches),
        pkg_count=len(sibs),
        channel_count=len(all_channels),
        **paged,
        pager_endpoint="groups.person_page",
        pager_args=pager_args,
        query_face={
            "id": face_id,
            "name": query["path"].rsplit("/", 1)[-1],
            "src": "/media?p=" + quote(query["path"]),
            "crop": face_crop(query),
            "min": min_score,
        },
        min_scores=MIN_SCORES,
        include_pkg=include_pkg,
        sort_mode=sort_mode,
        sort_options=PERSON_SORTS,
        from_kind=from_kind,
        from_gid=from_gid,
        titles=TITLES,
        empty_text="No matching faces found. Try a lower match score.",
        tile_size=config.TILE_SIZE,
    )


@bp.get("/api/groups/status")
def status():
    return jsonify(_tg().grouper.snapshot())


@bp.post("/api/groups/start")
def start():
    rebuild = _json_body().get("rebuild") is True
    err = _tg().grouper.start(rebuild)
    if err:
        return jsonify(error=err), 409
    return jsonify(ok=True)


@bp.post("/api/groups/tightness")
def tightness():
    body = _json_body()
    kind, level = body.get("kind"), body.get("level")
    if kind not in KINDS or isinstance(level, bool) or level not in range(1, 6):
        abort(400)
    _tg().grouper.set_level(kind, level)
    return jsonify(kind=kind, level=_tg().grouper.level(kind))
