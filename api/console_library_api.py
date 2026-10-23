# SPDX-License-Identifier: GPL-3.0-or-later
"""Routes of the console LIBRARIES page (services/audio/console_library.py): one list shape for the five kinds, the per-user
favourite, tags, folder, and the use counter of the kinds recalled from the screen (rows layouts, arrangements).

    GET  /api/console-library/<vmid>/<kind>?sort=&desc=&q=&tag=&folder=&fav=&origin=
         → {kind, items[], folders[], tags[], sorts[], shareable, can_share, can_build}                       login
           item = {ref, id, name, origin, author, created_at, updated_at, folder, tags, favorite, use_count,
                   last_used_at, can_edit, …kind extras (key, key_label, number, summary, shares[], can_share…)}
    PUT  /api/console-library/<vmid>/<kind>/meta       {ref, folder?, tags?} → {ok, meta}     the element's writers
    PUT  /api/console-library/<vmid>/<kind>/favorite   {ref, on} → {ok, favorite}            whoever sees it
    POST /api/console-library/<vmid>/use               {kind: layout|arrangement, id, which} → {ok}   login
    GET  /api/console-library/recipients?q=            {users[], groups[]} for « Share with… »               login

`ref` is opaque to the page: it comes from the list and is sent back as is; every write re-reads the list of THIS
user on THIS console, so a ref one does not see cannot be classified. Rights of the element apply (services/audio/console_library
docstring). Errors: {error, error_code, params}, translated by the interface."""
from flask import jsonify, request

from . import bp
from app.routes.shared import _load_dc
from app.auth import require_login, current_user, current_permissions
from app.database import db_get_container
from app import plugins
from .. import console_library as lib


def _err(e):
    return jsonify(e.body()), e.http


def _body():
    b = request.get_json(force=True, silent=True)
    return b if isinstance(b, dict) else {}


def _ctx(vmid):
    c = db_get_container(vmid)
    dc = _load_dc(c) if c else None
    m = plugins.get((dc or {}).get("type")) or {}
    if not c or not any(a.get("core") == "tool_memory" for a in m.get("actions") or [] if isinstance(a, dict)):
        raise lib.LibraryError("not_a_console", 404)
    u = current_user() or {}
    return m, u.get("id"), set(current_permissions())


@bp.route("/api/console-library/<int:vmid>/<kind>", methods=["GET"])
@require_login
def console_library_list(vmid, kind):
    a = request.args
    try:
        m, uid, perms = _ctx(vmid)
        every = lib.items(kind, vmid, m, uid, perms)
        folders, tags = lib.folders_tags(every)
        desc = a.get("desc")
        lst = lib.filter_items(every, q=a.get("q"), tag=a.get("tag") or None,
                               folder=a.get("folder") if "folder" in a else None,
                               favorites=a.get("fav") in ("1", "true"), origin=a.get("origin") or None)
        lst = lib.sort_items(lst, a.get("sort") or "name", None if desc in (None, "") else desc in ("1", "true"))
    except lib.LibraryError as e:
        return _err(e)
    return jsonify({"kind": kind, "items": lst, "folders": folders, "tags": tags, "sorts": list(lib.SORTS),
                    "shareable": kind in lib.SHAREABLE, "can_share": "console.build" in perms,
                    "can_build": "console.build" in perms})


@bp.route("/api/console-library/<int:vmid>/<kind>/meta", methods=["PUT"])
@require_login
def console_library_meta(vmid, kind):
    b = _body()
    try:
        m, uid, perms = _ctx(vmid)
        x = lib.find(kind, vmid, m, uid, perms, b.get("ref"))
        if not x.get("can_edit"):
            raise lib.LibraryError("forbidden", 403)
        meta = lib.set_meta(kind, x["ref"], **{k: b[k] for k in ("folder", "tags") if k in b})
    except lib.LibraryError as e:
        return _err(e)
    return jsonify({"ok": True, "meta": meta})


@bp.route("/api/console-library/<int:vmid>/<kind>/favorite", methods=["PUT"])
@require_login
def console_library_favorite(vmid, kind):
    b = _body()
    try:
        m, uid, perms = _ctx(vmid)
        x = lib.find(kind, vmid, m, uid, perms, b.get("ref"))
        fav = lib.set_favorite(kind, x["ref"], uid, bool(b.get("on")))
    except lib.LibraryError as e:
        return _err(e)
    return jsonify({"ok": True, "favorite": fav})


@bp.route("/api/console-library/<int:vmid>/use", methods=["POST"])
@require_login
def console_library_use(vmid):
    """A rows layout or an arrangement picked on screen (their recall happens in the page, not in a container)."""
    b = _body()
    kind, which = b.get("kind"), b.get("which")
    try:
        _m, uid, _perms = _ctx(vmid)
        if kind not in ("layout", "arrangement") or which not in ("mine", "shared") or not isinstance(b.get("id"), str):
            raise lib.LibraryError("bad_use")
        from app import plugin_zones
        lib.record_use(kind, lib.owned_ref(plugin_zones.scope_of(vmid), which, uid, b["id"]), uid)
    except lib.LibraryError as e:
        return _err(e)
    return jsonify({"ok": True})


@bp.route("/api/console-library/recipients", methods=["GET"])
@require_login
def console_library_recipients():
    from app.database import db_list_users
    from app import user_groups as ug
    q = (request.args.get("q") or "").strip().lower()
    uid = (current_user() or {}).get("id")

    def hit(*xs):
        return not q or any(q in (x or "").lower() for x in xs)
    users = [{"kind": "user", "id": u["id"], "label": ug.display_name(u)} for u in db_list_users()
             if u["id"] != uid and hit(u.get("username"), u.get("prenom"), u.get("nom"))]
    groups = [{"kind": "group", "id": g["id"], "label": g["name"], "members": len(g["members"])}
              for g in ug.list_groups() if hit(g["name"])]
    return jsonify({"users": users[:200], "groups": groups[:200]})
