# SPDX-License-Identifier: GPL-3.0-or-later
"""Routes of the audio console's TOOL MEMORIES and the operator's CLIPBOARD (services/audio/console_tools.py).

    GET    /api/console-tools/<vmid>/memories?key=<key>   {key, label, shared[], mine[], shared_with_me[], compact[],
                                                           factory[], factory_available, can_share}         login
                                                           (each entry: favorite, tags, folder, use_count, last_used_at;
                                                           compact = favourites then last used, 8 at most)
    POST   /api/console-tools/memories/<id>/share         {to: all} | {users[], groups[]}   -> {ok, memory | shares}
    DELETE /api/console-tools/memories/<id>/share         {to: all} | {subject_kind, subject_id} | {} -> {ok, ...}
    GET    /api/console-tools/memories/export?which=      exchange file                   login
    POST   /api/console-tools/memories/import             {document, which, overwrite?} -> {ok, created, replaced, skipped}
    POST   /api/console-tools/<vmid>/memories             {which: mine|shared, name, element, replace?} -> {ok, memory}
                                                           (mine: login + plugins.operate ; shared: console.build)
    PATCH  /api/console-tools/memories/<id>               {name} -> {ok, memory}      (owner, or console.build if shared)
    DELETE /api/console-tools/memories/<id>               -> {ok}                     (same)
    POST   /api/console-tools/<vmid>/recall               {memory, targets[], dry_run?, with_state?} -> report
    POST   /api/console-tools/<vmid>/copy                 {element} -> {ok, clipboard}
    GET    /api/console-tools/clipboard                   {clipboard | null}          login
    POST   /api/console-tools/<vmid>/paste                {targets[], dry_run?, with_state?} -> report

A report is the console's `POST /tools/apply` answer (per target: same, passed, kept, ignored, clamped, latency, state,
or an error code), plus `state` when a plugin state had to be loaded. Applying goes through the zone filter exactly like a
setting (`control.zones.scoped` of the manifest). Errors: {error, error_code, params}, translated by the interface."""
import logging

from flask import jsonify, request

from . import bp
from app.routes.shared import _load_dc
from app.auth import require_login, current_user, current_permissions
from app.database import db_get_container
from app import plugins
from .. import console_tools as ct

log = logging.getLogger(__name__)


def _ctx(vmid):
    """(manifest, user, uid, perms) for an audio console, else raises ToolMemError(not_a_console)."""
    c = db_get_container(vmid)
    dc = _load_dc(c) if c else None
    m = plugins.get((dc or {}).get("type")) or {}
    if not c or not any(a.get("core") == "tool_memory" for a in m.get("actions") or [] if isinstance(a, dict)):
        raise ct.ToolMemError("not_a_console", 404)
    u = current_user() or {}
    return m, u, u.get("id"), set(current_permissions())


def _author():
    u = current_user() or {}
    return " ".join(x for x in (u.get("prenom"), u.get("nom")) if x) or u.get("username") or ""


def _err(e):
    return jsonify(e.body()), e.http


def _body():
    b = request.get_json(force=True, silent=True)
    return b if isinstance(b, dict) else {}


def _operate(perms):
    if "plugins.operate" not in perms:
        raise ct.ToolMemError("forbidden", 403, missing_permission="plugins.operate")


@bp.route("/api/console-tools/<int:vmid>/memories", methods=["GET"])
@require_login
def console_tool_memories(vmid):
    try:
        _m, _u, uid, perms = _ctx(vmid)
        key = request.args.get("key") or ""
        out = ct.list_memories(key, uid)
    except ct.ToolMemError as e:
        return _err(e)
    # factory presets: the sandboxed plugin host does not enumerate LV2 presets yet — said, never faked
    return jsonify(dict(out, key=key, label=ct.key_label(key), factory=[], factory_available=False,
                        can_share="console.build" in perms))


@bp.route("/api/console-tools/<int:vmid>/memories", methods=["POST"])
@require_login
def console_tool_memory_save(vmid):
    b = _body()
    try:
        _m, _u, uid, perms = _ctx(vmid)
        _operate(perms)
        cap = ct.capture(vmid, str(b.get("element") or ""))
        mem = ct.save_memory(cap.get("tool"), b.get("which"), uid, _author(), b.get("name"),
                             replace=bool(b.get("replace")), can_share="console.build" in perms)
    except ct.ToolMemError as e:
        return _err(e)
    return jsonify({"ok": True, "memory": dict(mem, tool=None)})


@bp.route("/api/console-tools/memories/<int:mid>", methods=["PATCH", "DELETE"])
@require_login
def console_tool_memory_edit(mid):
    uid, perms = (current_user() or {}).get("id"), set(current_permissions())
    try:
        if request.method == "DELETE":
            return jsonify({"ok": ct.delete_memory(mid, uid, can_share="console.build" in perms)})
        mem = ct.rename_memory(mid, uid, _body().get("name"), can_share="console.build" in perms)
    except ct.ToolMemError as e:
        return _err(e)
    return jsonify({"ok": True, "memory": dict(mem, tool=None)})


def _apply(vmid, tool, b):
    m, u, _uid, perms = _ctx(vmid)
    _operate(perms)
    targets = b.get("targets")
    if not isinstance(targets, list) or not targets:
        raise ct.ToolMemError("bad_targets")
    return ct.apply_tool(vmid, m, tool, [str(t) for t in targets], user=u, perms=perms,
                         dry_run=bool(b.get("dry_run")), with_state=bool(b.get("with_state")))


@bp.route("/api/console-tools/<int:vmid>/recall", methods=["POST"])
@require_login
def console_tool_recall(vmid):
    b = _body()
    try:
        mid = int(b.get("memory"))
    except (TypeError, ValueError):
        return _err(ct.ToolMemError("memory_not_found", 404))
    try:
        mem = ct.get_memory(mid, (current_user() or {}).get("id"))
        rep = _apply(vmid, mem.get("tool"), b)
    except ct.ToolMemError as e:
        return _err(e)
    if not b.get("dry_run"):
        from .. import console_library
        console_library.record_use("tool_memory", mid, (current_user() or {}).get("id"))   # global + MY counter and date
    return jsonify(dict(rep, memory={k: mem[k] for k in ("id", "name", "which", "key")}))


@bp.route("/api/console-tools/memories/<int:mid>/share", methods=["POST", "DELETE"])
@require_login
def console_tool_memory_share(mid):
    """POST {to: "all"} (personal → common, console.build) | {users: [ids], groups: [ids]} (owner);
    DELETE {to: "all"} (common → its author's, console.build) | {subject_kind, subject_id} | {} (every targeted share).
    → {ok, shares[] | memory}"""
    uid, perms = (current_user() or {}).get("id"), set(current_permissions())
    can = "console.build" in perms
    b = _body()
    try:
        if request.method == "POST":
            if b.get("to") == "all":
                return jsonify({"ok": True, "memory": dict(ct.share_all(mid, uid, can_share=can), tool=None)})
            users, groups = b.get("users") or [], b.get("groups") or []
            if not isinstance(users, list) or not isinstance(groups, list) or not (users or groups):
                raise ct.ToolMemError("bad_subject")
            return jsonify({"ok": True, "shares": ct.share_to(mid, uid, users, groups)})
        if b.get("to") == "all":
            return jsonify({"ok": True, "moved": ct.unshare_all(mid, uid, can_share=can)})
        sk = b.get("subject_kind")
        return jsonify({"ok": True, "shares": ct.unshare_to(mid, uid, sk, b.get("subject_id") if sk else None,
                                                            can_share=can)})
    except ct.ToolMemError as e:
        return _err(e)


@bp.route("/api/console-tools/memories/export", methods=["GET"])
@require_login
def console_tool_memories_export():
    """?which=mine|shared → the exchange file (JSON attachment)."""
    which = request.args.get("which") or "mine"
    try:
        doc = ct.export_library(which, (current_user() or {}).get("id"))
    except ct.ToolMemError as e:
        return _err(e)
    r = jsonify(doc)
    r.headers["Content-Disposition"] = 'attachment; filename="tool-memories-%s.json"' % ("shared" if which == "shared" else "mine")
    return r


@bp.route("/api/console-tools/memories/import", methods=["POST"])
@require_login
def console_tool_memories_import():
    """{document, which: mine|shared, overwrite?} → {ok, created, replaced, skipped[]} (shared: console.build)."""
    b = _body()
    perms = set(current_permissions())
    try:
        _operate(perms)
        rep = ct.import_library(b.get("document"), b.get("which") or "mine", (current_user() or {}).get("id"),
                                _author(), can_share="console.build" in perms, overwrite=b.get("overwrite") is True)
    except ct.ToolMemError as e:
        return _err(e)
    return jsonify(dict(rep, ok=True))


@bp.route("/api/console-tools/<int:vmid>/copy", methods=["POST"])
@require_login
def console_tool_copy(vmid):
    b = _body()
    try:
        _m, _u, uid, _perms = _ctx(vmid)
        path = str(b.get("element") or "")
        cap = ct.capture(vmid, path)
        c = db_get_container(vmid) or {}
        clip = ct.set_clipboard(uid, cap.get("tool"), {"vmid": vmid, "console": c.get("hostname") or "", "path": path,
                                                       "label": cap.get("label") or ""})
    except ct.ToolMemError as e:
        return _err(e)
    return jsonify({"ok": True, "clipboard": ct.clipboard_public(clip)})


@bp.route("/api/console-tools/clipboard", methods=["GET"])
@require_login
def console_tool_clipboard():
    return jsonify({"clipboard": ct.clipboard_public(ct.get_clipboard((current_user() or {}).get("id")))})


@bp.route("/api/console-tools/<int:vmid>/paste", methods=["POST"])
@require_login
def console_tool_paste(vmid):
    b = _body()
    try:
        clip = ct.get_clipboard((current_user() or {}).get("id"))
        if not clip:
            raise ct.ToolMemError("clipboard_empty", 409)
        rep = _apply(vmid, clip["tool"], b)
    except ct.ToolMemError as e:
        return _err(e)
    return jsonify(dict(rep, source=clip.get("source")))
