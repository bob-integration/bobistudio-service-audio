# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Third-party LV2 plugins distributed by the controller (services/audio/lv2_plugins.py). Managing them is a DEDICATED
right (`audio_plugins.manage`, decided 2026-10-16): installing a plugin means running third-party code on the
nodes — sandboxed, but still a decision. Reading the list only needs a login."""
import threading

from flask import jsonify, request

from . import bp
from app.auth import current_user, require_login, require_perm
from .. import lv2_plugins

_sync = {"running": False, "result": None}


def _sync_bg():
    try:
        _sync["result"] = lv2_plugins.sync_all()
    finally:
        _sync["running"] = False


def _start_sync():
    if not _sync["running"]:
        _sync["running"] = True
        threading.Thread(target=_sync_bg, name="lv2-sync", daemon=True).start()


@bp.route("/api/lv2/bundles", methods=["GET"])
@require_login
def api_lv2_bundles():
    return jsonify({"bundles": lv2_plugins.bundles(), "sync": _sync})


@bp.route("/api/lv2/families", methods=["GET"])
@require_login
def api_lv2_families():
    """Plugins of each bundle with their FAMILY (filter of Settings > Signal > Audio plugins). Separate from
    /api/lv2/bundles: the first read of a big bundle takes seconds, the list must not wait for it."""
    return jsonify(lv2_plugins.families())


@bp.route("/api/lv2/upload", methods=["POST"])
@require_perm("audio_plugins.manage")
def api_lv2_upload():
    f = request.files.get("file")
    if f is None:
        return jsonify({"ok": False, "code": "lv2.no_file"}), 400
    data = f.read(lv2_plugins.MAX_BYTES + 1)
    try:
        names = lv2_plugins.import_archive(data, f.filename or "", (current_user() or {}).get("username", ""))
    except lv2_plugins.Lv2Error as e:
        return jsonify({"ok": False, "code": e.code, "params": e.params}), 422
    _start_sync()
    return jsonify({"ok": True, "installed": names})


@bp.route("/api/lv2/bundles/<name>", methods=["DELETE"])
@require_perm("audio_plugins.manage")
def api_lv2_delete(name):
    if not lv2_plugins.delete(name):
        return jsonify({"ok": False, "code": "lv2.unknown_bundle"}), 404
    _start_sync()
    return jsonify({"ok": True})


@bp.route("/api/lv2/sync", methods=["POST"])
@require_perm("audio_plugins.manage")
def api_lv2_sync():
    _start_sync()
    return jsonify({"ok": True, "sync": _sync})
