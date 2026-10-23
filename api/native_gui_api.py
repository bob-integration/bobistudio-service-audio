# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Native interfaces of a console's LV2 plugins (services/audio/native_gui.py): the ONLY door to a plugin_gui container's
sessions. Every route is under the CONSOLE's vmid and checks, in this order: a session (401), the project access
to that console (viewer to see the button, operator for the rest), then `plugins.operate` (403) — the right that
sets the values in the plugin's fiche."""
from flask import jsonify, request

from . import bp
from app.auth import check_vmid_access, current_user, has_perm, require_login
from app import plugin_streams
from .. import native_gui as ng


def _guard(vmid):
    """None when the current user may operate the native interfaces of console `vmid`, else a Flask response."""
    err = check_vmid_access(vmid, "operator")
    if err:
        return err
    if not has_perm("plugins.operate"):
        return jsonify({"error": "forbidden", "missing_permission": "plugins.operate"}), 403
    return None


def _sid():
    b = request.get_json(force=True, silent=True)
    return str((b or {}).get("sid") or request.args.get("sid") or "")


@bp.route("/api/containers/<int:vmid>/native-gui", methods=["GET"])
@require_login
def native_gui_availability(vmid):
    err = check_vmid_access(vmid, "viewer")
    if err:
        return err
    st, body = ng.availability(vmid, has_perm("plugins.operate"))
    return jsonify(body), st


@bp.route("/api/containers/<int:vmid>/native-gui/open", methods=["POST"])
@require_login
def native_gui_open(vmid):
    err = _guard(vmid)
    if err:
        return err
    b = request.get_json(force=True, silent=True) or {}
    st, body = ng.open_session(vmid, b.get("path"), current_user())
    return jsonify(body), st


@bp.route("/api/containers/<int:vmid>/native-gui/heartbeat", methods=["POST"])
@require_login
def native_gui_heartbeat(vmid):
    err = _guard(vmid)
    if err:
        return err
    st, body = ng.heartbeat(vmid, _sid(), current_user())
    return jsonify(body), st


@bp.route("/api/containers/<int:vmid>/native-gui/close", methods=["POST"])
@require_login
def native_gui_close(vmid):
    err = _guard(vmid)
    if err:
        return err
    st, body = ng.close(vmid, _sid(), current_user())
    return jsonify(body), st


@bp.route("/api/containers/<int:vmid>/native-gui/view", methods=["GET"])
@require_login
def native_gui_view(vmid):
    err = _guard(vmid)
    if err:
        return err
    sid = request.args.get("sid", "")
    base = ng.target(vmid, sid, current_user())
    if not base:
        return jsonify({"error": "gone"}), 410
    return plugin_streams.relay_get(base + "/view", ng.VIEW, ng.stream_args(vmid, sid))


@bp.route("/api/containers/<int:vmid>/native-gui/input", methods=["POST"])
@require_login
def native_gui_input(vmid):
    err = _guard(vmid)
    if err:
        return err
    sid = request.args.get("sid", "")
    base = ng.target(vmid, sid, current_user())
    if not base:
        return jsonify({"error": "gone"}), 410

    class _Req:                                      # relay_post reads .args / .content_length / data
        args = ng.stream_args(vmid, sid)
        content_length = request.content_length
        stream = request.stream

        @staticmethod
        def get_data(cache=False):
            return request.get_data(cache=cache)
    return plugin_streams.relay_post(base + "/input", ng.INPUT, _Req)
