"""Files manager: channels and files from the library, delete files or whole channels."""
import math
import shutil

from flask import Blueprint, abort, current_app, jsonify, render_template, request

from src.config import DOWNLOADS_DIR
from src.db import MARK_TYPES
from src.dedup import find_visual_duplicates
from viewer.download_routes import _json_body
from viewer.helpers import card, file_item, fmt_size, page_window

bp = Blueprint("files", __name__)

FILE_SORTS = {"newest": "Newest", "oldest": "Oldest", "size_desc": "Largest", "name_asc": "Name"}
CHANNEL_SORTS = {"name": "Name", "size": "Size", "files": "Files"}
PER_PAGE = 100


def _library():
    return current_app.extensions["telegram"].library


MARK_LABELS = {"duplicate": "Duplicates", "download_copy": "Download copies", "fake_play": "Fake play",
               "short_video": "Short videos", "converted": "Converted", "manual": "Manual"}


def _mark_type_arg(value):
    if value in (None, "", "all"):
        return None
    if value not in MARK_TYPES:
        abort(400)
    return value


def _mark_views(lib):
    counts = lib.marked_counts()
    return [{"type": t, "label": MARK_LABELS[t], "count": counts[t]["count"],
             "size_str": fmt_size(counts[t]["size"])} for t in MARK_TYPES]


@bp.route("/files")
def files_page():
    lib = _library()
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    disk = shutil.disk_usage(DOWNLOADS_DIR)
    marked = lib.marked_summary()
    common = {"free_str": fmt_size(disk.free), "disk_str": fmt_size(disk.total),
              "marked": marked["count"], "marked_size": fmt_size(marked["size"]),
              "mark_views": _mark_views(lib)}

    channel = request.args.get("c", type=int)
    if channel is None:
        sort_key = request.args.get("sort", "name")
        if sort_key not in CHANNEL_SORTS:
            sort_key = "name"
        channels = [card(r) for r in lib.channel_cards()]
        if sort_key == "size":
            channels.sort(key=lambda c: c["size"], reverse=True)
        elif sort_key == "files":
            channels.sort(key=lambda c: c["count"], reverse=True)
        else:
            channels.sort(key=lambda c: c["title"].lower())
        return render_template(
            "files.html", channel=None, channels=channels, current_sort=sort_key,
            sort_options=CHANNEL_SORTS,
            total_str=fmt_size(sum(c["size"] for c in channels)), **common)

    sort_key = request.args.get("sort", "newest")
    if sort_key not in FILE_SORTS:
        sort_key = "newest"
    _, total = lib.channel_files(channel, limit=0)
    if not total:
        abort(404)
    pages = max(1, math.ceil(total / PER_PAGE))
    page = min(max(request.args.get("page", 1, type=int), 1), pages)
    rows, _ = lib.channel_files(channel, sort=sort_key, limit=PER_PAGE, offset=(page - 1) * PER_PAGE)
    return render_template(
        "files.html", channel=channel,
        channel_title=lib.channel_titles().get(str(channel), f"Channel {channel}"),
        entries=[file_item(r) for r in rows], total=total, page=page, pages=pages,
        window=page_window(page, pages), current_sort=sort_key, sort_options=FILE_SORTS, **common)


@bp.get("/api/scan/status")
def scan_status():
    tg = current_app.extensions["telegram"]
    s = tg.scanner.snapshot()
    ml = tg.analyzer.snapshot()
    return jsonify({
        **s,
        "running": s["running"] or ml["running"],
        "scanner_running": s["running"],
        "ml_running": ml["running"],
        "ml_done": ml["done"],
        "ml_total": ml["total"],
        "ml_faces": ml["faces"],
        "ml_errors": ml["errors"],
        "ml_result": ml["result"],
        "ml_message": ml["message"],
    })


@bp.post("/api/scan/start")
def scan_start():
    body = _json_body()
    force = bool(body.get("force"))
    run_ml = bool(body.get("run_ml"))
    tg = current_app.extensions["telegram"]
    if run_ml:
        err = tg.scan_and_analyze(force=force)
    elif tg.analyzer.running:
        err = "A scan or ML analysis is already running"
    else:
        err = tg.scanner.start(force=force)
    if err:
        return jsonify(error=err), 409
    return jsonify(ok=True)


@bp.post("/api/ml/start-all")
def ml_start_all():
    body = _json_body()
    tg = current_app.extensions["telegram"]
    if tg.scanner.running or tg.converter.running:
        return jsonify(error="Wait until the conversion or media info scan finishes"), 409
    err = tg.analyzer.start(force=bool(body.get("force")), require_study=False)
    if err:
        return jsonify(error=err), 409
    return jsonify(ok=True, total=tg.analyzer.total)


@bp.get("/api/convert/status")
def convert_status():
    tg = current_app.extensions["telegram"]
    return jsonify({**tg.converter.snapshot(), "marked": tg.library.marked_summary()["count"]})


@bp.post("/api/convert/start")
def convert_start():
    body = _json_body()
    tg = current_app.extensions["telegram"]
    if tg.progress.running:
        return jsonify(error="Wait until the download finishes"), 409
    if tg.scanner.running or tg.analyzer.running:
        return jsonify(error="Wait until the scan or ML analysis finishes"), 409
    err = tg.converter.start(force=bool(body.get("force")))
    if err:
        return jsonify(error=err), 409
    return jsonify(ok=True, total=tg.converter.total)


@bp.post("/api/convert/stop")
def convert_stop():
    _json_body()
    current_app.extensions["telegram"].converter.stop()
    return jsonify(ok=True)


@bp.post("/api/rules/short-videos")
def short_videos():
    """Find videos shorter than `seconds`; with apply=true, mark them all To delete."""
    body = _json_body()
    seconds = body.get("seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds <= 3600:
        return jsonify(error="Seconds must be a number from 1 to 3600"), 400
    lib = _library()
    rows = lib.short_videos(seconds)
    if body.get("apply") is True:
        import json
        items = [
            (r["path"], json.dumps({
                "type": "short_video",
                "duration": round(float(r["duration"]), 1) if r["duration"] is not None else None,
                "limit": seconds,
            }))
            for r in rows
        ]
        lib.mark_to_delete(items)
    return jsonify(count=len(rows), size=fmt_size(sum(r["size"] or 0 for r in rows)),
                   applied=body.get("apply") is True, marked=lib.marked_summary()["count"])


@bp.post("/api/rules/visual-duplicates")
def visual_duplicates():
    """Find visual duplicate images and/or videos (pHash + CLIP); with apply=true, mark copies as To delete."""
    body = _json_body()
    scope = body.get("scope", "channel")
    if scope not in ("channel", "all"):
        scope = "channel"
    kind = body.get("kind", "all")
    if kind not in ("all", "images", "videos"):
        kind = "all"
    kinds = ("images", "videos") if kind == "all" else (kind,)
    max_hamming = int(body.get("max_hamming", 4))
    if not (0 <= max_hamming <= 16):
        max_hamming = 4

    lib = _library()
    candidates = [dict(r) for r in lib.visual_duplicate_candidates(kinds)]
    result = find_visual_duplicates(candidates, max_hamming=max_hamming, scope=scope)
    dups = result["duplicates"]

    if body.get("apply") is True and dups:
        import json
        items = [
            (d["path"], json.dumps({
                "type": "duplicate",
                "keeper": d["keeper"],
                "keeper_res": d.get("keeper_res"),
                "dup_res": d.get("dup_res"),
            }))
            for d in dups
        ]
        lib.mark_to_delete(items)

    return jsonify(
        count=result["count"],
        size=fmt_size(result["size"]),
        applied=body.get("apply") is True,
        marked=lib.marked_summary()["count"],
        candidates=len(candidates),
        images=sum(1 for c in candidates if c.get("kind") == "images"),
        videos=sum(1 for c in candidates if c.get("kind") == "videos"),
        clusters=result["clusters_count"],
    )


@bp.get("/api/rules/fake-play/status")
def fake_play_status():
    s = current_app.extensions["telegram"].fake_play.snapshot()
    return jsonify({**s, "size": fmt_size(s["size_bytes"])})


@bp.post("/api/rules/fake-play/start")
def fake_play_start():
    body = _json_body()
    sensitivity = body.get("sensitivity", "normal")
    err = current_app.extensions["telegram"].fake_play.start(sensitivity)
    if err:
        return jsonify(error=err), 409
    return jsonify(ok=True)


@bp.post("/api/rules/fake-play/apply")
def fake_play_apply():
    _json_body()
    count, err = current_app.extensions["telegram"].fake_play.apply()
    if err:
        return jsonify(error=err), 409
    return jsonify(count=count, marked=_library().marked_summary()["count"])


@bp.route("/files/marked")
def marked_page():
    import json
    lib = _library()
    mark_type = _mark_type_arg(request.args.get("type"))
    entries = []
    for r in lib.marked_files(mark_type):
        item = file_item(r)
        item["channel_title"] = r["title"]
        item["duration"] = r["duration"]
        raw_reason = r["reason"]
        reason_obj = None
        if raw_reason:
            try:
                reason_obj = json.loads(raw_reason)
            except Exception:
                reason_obj = {"type": "text", "text": raw_reason}
        item["reason"] = reason_obj
        entries.append(item)
    total = lib.marked_summary()
    return render_template("marked.html", entries=entries, count=len(entries),
                           size_str=fmt_size(sum(e["size"] for e in entries)),
                           mark_type=mark_type, mark_label=MARK_LABELS.get(mark_type, "All"),
                           mark_views=_mark_views(lib), total=total["count"],
                           total_str=fmt_size(total["size"]))


@bp.get("/api/files/marked/counts")
def marked_counts():
    return jsonify(views=_mark_views(_library()))


@bp.post("/api/files/marked/clear")
def clear_marked():
    body = _json_body()
    lib = _library()
    cleared = lib.clear_marked(_mark_type_arg(body.get("type")))
    return jsonify(cleared=cleared, marked=lib.marked_summary()["count"])


@bp.post("/api/files/delete")
def delete_files():
    body = _json_body()
    paths = body.get("paths") or []
    if body.get("marked") is True:
        paths = [r["path"] for r in _library().marked_files(_mark_type_arg(body.get("type")))]
        if not paths:
            return jsonify(error="No files are marked to delete"), 409
    channels = body.get("channels") or []
    if not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths):
        abort(400)
    if not isinstance(channels, list) or not all(isinstance(c, int) and not isinstance(c, bool) for c in channels):
        abort(400)
    if not paths and not channels:
        abort(400)
    summary, err = current_app.extensions["telegram"].delete_files(paths, channels)
    if err:
        return jsonify(error=err), 409
    return jsonify(removed=summary["removed"], freed=fmt_size(summary["freed"]),
                   left=summary["left"], channels_deleted=summary["channels_deleted"],
                   failed=summary["failed"], marked=_library().marked_summary()["count"])
