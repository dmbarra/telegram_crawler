"""Channel Manager: per-channel records, forget deleted records or fully reset a channel."""
from flask import Blueprint, abort, current_app, jsonify, render_template

from viewer.download_routes import _json_body
from viewer.helpers import fmt_size

bp = Blueprint("channels", __name__)

MODES = ("forget_deleted", "reset")


@bp.route("/channels")
def channels_page():
    return render_template("channels.html", channels=current_app.extensions["telegram"].channel_manager())


@bp.get("/api/channels")
def channels_list():
    return jsonify(channels=current_app.extensions["telegram"].channel_manager())


@bp.post("/api/channels/reset")
def reset():
    body = _json_body()
    mode = body.get("mode")
    ids = body.get("channels")
    if mode not in MODES:
        abort(400)
    if not isinstance(ids, list) or not ids or not all(isinstance(c, int) and not isinstance(c, bool) for c in ids):
        abort(400)
    summary, err = current_app.extensions["telegram"].reset_channels(ids, mode)
    if err:
        return jsonify(error=err), 409
    return jsonify(forgotten=summary["forgotten"], removed=summary["removed"],
                   freed=fmt_size(summary["freed"]), failed=summary["failed"])
