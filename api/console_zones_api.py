# SPDX-License-Identifier: GPL-3.0-or-later
"""Attributions de ZONES d'une console (cf. app/plugin_zones.py) : qui opère quelle zone.

Clé = emplacement servi (sinon instance) : l'attribution suit la FONCTION, pas le conteneur.
Gérer les attributions = `settings.edit` (réglage d'exploitation) ; lire les siennes = login.
Sujets : utilisateur ou groupe (app/user_groups.py)."""
import logging

from flask import jsonify, request

from . import bp
from app.routes.shared import _load_dc
from app.auth import require_login, require_perm, current_user, has_perm
from app.database import db_get_container, db_get_containers, db_get_nodes, db_get_setting, db_set_setting
from app import plugin_zones, plugins
from .. import console_layouts, console_operator, console_synoptic
# routes /api/afv/* (audio suit la vidéo) enregistrées avec ce module : routes/__init__.py est en cours dans une autre
# session, on ne le touche pas — à déplacer là quand il sera libre
from . import afv_api as _afv_routes
from . import lv2_api as _lv2_routes
_REGISTERED_WITH = (_afv_routes, _lv2_routes)

log = logging.getLogger(__name__)


def _console(vmid):
    """(conteneur, manifeste, spec zones, document) ou (None, …) si ce n'est pas une console à zones."""
    c = db_get_container(vmid)
    dc = _load_dc(c) if c else None
    m = plugins.get((dc or {}).get("type")) or {}
    z = plugin_zones.spec(m)
    if not c or not z:
        return None, m, None, {}
    return c, m, z, plugin_zones.load_doc(vmid, z["param"])


@bp.route("/api/console-zones/<int:vmid>", methods=["GET"])
@require_perm("settings.edit")
def console_zones_get(vmid):
    c, _m, z, doc = _console(vmid)
    if not z:
        return jsonify({"error": "pas de zones sur ce conteneur"}), 404
    return jsonify({"scope": plugin_zones.scope_of(vmid), "zones": doc.get("zones") or [],
                    "grants": plugin_zones.grants(plugin_zones.scope_of(vmid))})


@bp.route("/api/console-zones/<int:vmid>/grants", methods=["POST", "DELETE"])
@require_perm("settings.edit")
def console_zones_grant(vmid):
    c, _m, z, doc = _console(vmid)
    if not z:
        return jsonify({"error": "pas de zones sur ce conteneur"}), 404
    b = request.get_json(force=True, silent=True) or {}
    zone, kind = str(b.get("zone_id") or ""), b.get("subject_kind")
    try:
        sid = int(b.get("subject_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "subject_id invalide"}), 400
    if kind not in ("user", "group"):
        return jsonify({"error": "subject_kind : user ou group"}), 400
    if request.method == "POST" and zone not in {x.get("id") for x in doc.get("zones") or []}:
        return jsonify({"error": "zone inconnue", "zone_id": zone}), 400
    scope = plugin_zones.scope_of(vmid)
    if request.method == "POST":
        plugin_zones.grant(scope, zone, kind, sid)
        return jsonify({"ok": True})
    return jsonify({"ok": plugin_zones.revoke(scope, zone, kind, sid)})


@bp.route("/api/console-zones/<int:vmid>/grants/plan", methods=["POST"])
@require_perm("settings.edit")
def console_zones_grant_plan(vmid):
    """What recalling a saved console (show or template `show_id` of the library of this console's type) means for the
    zone grants HERE: {recorded, plan: [{zone_id, zone_label, subject_kind, name, label, match}], users, groups}.
    `zones` = [{id, label}] of the document about to be applied (the wizard's build). `recorded` false = saved before
    grants were kept (nothing to restore). Nothing is changed."""
    c, m, z, _doc = _console(vmid)
    if not z:
        return jsonify({"error": "not a console", "error_code": "not_a_console"}), 404
    b = request.get_json(force=True, silent=True) or {}
    from app import plugin_shows, user_groups
    try:
        show = plugin_shows.get_show(m.get("type"), int(b.get("show_id")))
    except (TypeError, ValueError):
        show = None
    if not show:
        return jsonify({"error": "not_found", "error_code": "not_found"}), 404
    saved = show.get("zone_grants")
    zones = b.get("zones") if isinstance(b.get("zones"), list) else []
    from app.database import db_list_users
    return jsonify({"recorded": isinstance(saved, list),
                    "plan": plugin_zones.plan_grants(saved, zones) if isinstance(saved, list) else [],
                    "users": [{"id": u["id"], "label": user_groups.display_name(u)} for u in db_list_users()],
                    "groups": [{"id": g["id"], "name": g["name"]} for g in user_groups.list_groups()]})


@bp.route("/api/console-zones/<int:vmid>/grants", methods=["PUT"])
@require_perm("settings.edit")
def console_zones_grants_replace(vmid):
    """The grants of the zones `zones` become exactly `grants` ([{zone_id, subject_kind, subject_id}]) — the wizard's
    restoration of a recalled console's rights. Every zone must exist in the console's (persisted) document."""
    c, _m, z, doc = _console(vmid)
    if not z:
        return jsonify({"error": "not a console", "error_code": "not_a_console"}), 404
    b = request.get_json(force=True, silent=True) or {}
    zones = b.get("zones") if isinstance(b.get("zones"), list) else None
    if zones is None or not all(isinstance(x, str) for x in zones):
        return jsonify({"error": "bad_zones", "error_code": "bad_zones"}), 400
    have = {x.get("id") for x in doc.get("zones") or [] if isinstance(x, dict)}
    if any(x not in have for x in zones):
        return jsonify({"error": "zone_unknown", "error_code": "zone_unknown",
                        "zones": [x for x in zones if x not in have]}), 400
    try:
        n = plugin_zones.replace_grants(plugin_zones.scope_of(vmid), zones, b.get("grants"))
    except ValueError as e:
        return jsonify({"error": str(e), "error_code": str(e)}), 400
    return jsonify({"ok": True, "written": n, "grants": plugin_zones.grants(plugin_zones.scope_of(vmid))})


@bp.route("/api/console-zones/<int:vmid>/me", methods=["GET"])
@require_login
def console_zones_me(vmid):
    """Zones que l'utilisateur courant peut opérer (`restricted` faux = tout est ouvert), et son nom (`user`) :
    la console nomme d'après lui le monitoring qu'il se crée."""
    c, _m, z, doc = _console(vmid)
    u = current_user() or {}
    who = " ".join(x for x in (u.get("prenom"), u.get("nom")) if x) or u.get("username") or ""
    if not z:
        return jsonify({"restricted": False, "zones": [], "user": who})
    scope, uid = plugin_zones.scope_of(vmid), u.get("id")
    mine = plugin_zones.granted_zones(scope, uid)
    # the operator's monitoring and screen choice (services/audio/console_operator.py), kept server side
    mon = console_operator.monitor_state(scope, doc, uid, db_get_setting)
    mon.pop("listens", None)
    return jsonify({"restricted": bool(mine), "zones": sorted(mine), "user": who, "user_id": uid,
                    "monitor": mon, "screen": console_operator.screen_state(scope, uid, db_get_setting),
                    "can_assign": has_perm("settings.edit"), "surfaces": _surfaces_on(vmid, uid)})


def _surfaces_on(vmid, uid):
    """Control surfaces driving this console, and whose selection each follows (services/panel_audio;
    the service is optional: absent or failing = no surface shown, never a failed /me)."""
    try:
        from services import panel_audio as control_surface
        rows = control_surface.surfaces_on_console(vmid)
    except Exception as e:
        log.debug("console %s: control surfaces unreadable: %s", vmid, e)
        return []
    return [dict(r, mine=r["operator_id"] == uid) for r in rows]


def _op_error(e):
    return jsonify({"error": e.code, "error_code": e.code, "params": e.params}), 400


@bp.route("/api/console-zones/<int:vmid>/monitor", methods=["PUT"])
@require_login
def console_monitor_choice(vmid):
    """The operator switches between the monitoring assigned to them and the console's default one, nothing
    else: {choice: "assigned" | "default"} → {monitor: {assigned, default, current, choice}}."""
    c, _m, z, doc = _console(vmid)
    if not z:
        return jsonify({"error": "not a console", "error_code": "not_a_console"}), 404
    b = request.get_json(force=True, silent=True) or {}
    try:
        mon = console_operator.set_monitor_choice(plugin_zones.scope_of(vmid), doc, (current_user() or {}).get("id"),
                                                  b.get("choice"), db_get_setting, db_set_setting)
    except console_operator.OperatorError as e:
        return _op_error(e)
    mon.pop("listens", None)
    return jsonify({"ok": True, "monitor": mon})


@bp.route("/api/console-zones/<int:vmid>/monitor/claim", methods=["POST"])
@require_login
def console_monitor_claim(vmid):
    """The operator just created their own monitoring: {bus} → assigned to them, and chosen. Refused for the
    console's default or a monitoring already assigned to someone else."""
    c, _m, z, doc = _console(vmid)
    if not z:
        return jsonify({"error": "not a console", "error_code": "not_a_console"}), 404
    b = request.get_json(force=True, silent=True) or {}
    try:
        mon = console_operator.claim_monitor(plugin_zones.scope_of(vmid), doc, (current_user() or {}).get("id"),
                                             b.get("bus"), db_get_setting, db_set_setting)
    except console_operator.OperatorError as e:
        return _op_error(e)
    mon.pop("listens", None)
    return jsonify({"ok": True, "monitor": mon})


@bp.route("/api/console-zones/<int:vmid>/monitors", methods=["GET", "PUT"])
@require_perm("settings.edit")
def console_monitors_admin(vmid):
    """Admin: monitorings assigned to users. GET {default, assigned: {"<uid>": bus}, listens}.
    PUT {user_id, bus | null} assigns (null = takes back); PUT {default: bus | null} designates the default."""
    c, _m, z, doc = _console(vmid)
    if not z:
        return jsonify({"error": "not a console", "error_code": "not_a_console"}), 404
    scope = plugin_zones.scope_of(vmid)
    if request.method == "PUT":
        b = request.get_json(force=True, silent=True) or {}
        try:
            if "default" in b:
                console_operator.set_default_monitor(scope, doc, b.get("default"), db_get_setting, db_set_setting)
            else:
                console_operator.assign_monitor(scope, doc, b.get("user_id"), b.get("bus"), db_get_setting, db_set_setting)
        except console_operator.OperatorError as e:
            return _op_error(e)
    return jsonify(dict(console_operator.monitor_admin(scope, db_get_setting), listens=console_operator.listens(doc)))


@bp.route("/api/console-zones/<int:vmid>/screen", methods=["PUT"])
@require_login
def console_screen(vmid):
    """The operator's screen: {mode: "all" | "mine" | "surface", arrangement: id | null} → {screen}."""
    c, _m, z, _doc = _console(vmid)
    if not c:
        return jsonify({"error": "not a console", "error_code": "not_a_console"}), 404
    b = request.get_json(force=True, silent=True) or {}
    try:
        sc = console_operator.set_screen(plugin_zones.scope_of(vmid), (current_user() or {}).get("id"),
                                         b.get("mode"), b.get("arrangement"), db_get_setting, db_set_setting)
    except console_operator.OperatorError as e:
        return _op_error(e)
    return jsonify({"ok": True, "screen": sc})


@bp.route("/api/console-zones/<int:vmid>/selection", methods=["GET", "PUT"])
@require_login
def console_selection(vmid):
    """The strip the operator has selected, shared with their other browsers and their control surface
    (services/audio/console_operator.py, in memory). GET ?since=<seq> → 204 while nothing changed, else {id, seq}: the
    browser asks every few hundred ms (no long poll: it would hold one of the server's few threads per screen).
    PUT {id} → {id, seq}."""
    uid = (current_user() or {}).get("id")
    if request.method == "GET":
        st = console_operator.selection_for(vmid, uid)
        if request.args.get("since") == str(st["seq"]):
            return "", 204
        return jsonify(st)
    b = request.get_json(force=True, silent=True) or {}
    try:
        return jsonify(console_operator.select_for(vmid, uid, b.get("id")))
    except console_operator.OperatorError as e:
        return _op_error(e)


@bp.route("/api/console-zones/<int:vmid>/arrangements", methods=["GET", "PUT"])
@require_login
def console_arrangements_api(vmid):
    """Operator arrangements (services/audio/console_layouts.py storage, services/audio/console_operator.py resolution).
    GET: {mine, shared, can_share} — `shared` = the ones offered to me, or ALL of them for `console.build`
    (whose editor rewrites the whole list); `offered` = ids of the shared ones offered to me; `with_me` = personal
    arrangements other operators shared with me (read only, `author`); `shares` = {"<which>:<id>": [targets]};
    `?resolved=1` adds `resolved` (pages cut, « rest » computed).
    PUT {which, arrangements}: `mine` = any logged-in operator; `shared` = `console.build`."""
    c, _m, z, doc = _console(vmid)
    if not c:
        return jsonify({"error": "not a console", "error_code": "not_a_console"}), 404
    scope, uid = plugin_zones.scope_of(vmid), (current_user() or {}).get("id")
    can_share = has_perm("console.build")
    if request.method == "GET":
        out = dict(console_layouts.read_arrangements(scope, uid, db_get_setting, all_shared=can_share), can_share=can_share)
        # who has access: « mine:<id> » for my own, « shared:<id> » for the shared ones (console.build) — no entry or an
        # empty list on a shared one = every operator
        sh = {}
        for which in ("mine", "shared") if can_share else ("mine",):
            for a in out.get(which) or []:
                if isinstance(a, dict) and a.get("id"):
                    lst = console_layouts.arrangement_shares(scope, which, uid, a["id"])
                    if lst:
                        sh["%s:%s" % (which, a["id"])] = lst
        out["shares"] = sh
        if request.args.get("resolved"):
            out["resolved"] = console_operator.arrangements_for(vmid, uid, doc=doc, scope=scope, get=db_get_setting)
        return jsonify(out)
    b = request.get_json(force=True, silent=True) or {}
    which = b.get("which")
    if which == "shared" and not can_share:
        return jsonify({"error": "console.build required", "error_code": "forbidden"}), 403
    try:
        stored = console_layouts.write_arrangements(scope, uid, which, b.get("arrangements"), db_get_setting, db_set_setting)
    except console_layouts.LayoutError as e:
        return jsonify({"error": e.code, "error_code": e.code, "params": e.params}), 400
    return jsonify({"ok": True, "arrangements": stored})


@bp.route("/api/console-zones/<int:vmid>/arrangements/share", methods=["POST", "DELETE"])
@require_login
def console_arrangement_share(vmid):
    """Sharing of ONE arrangement (services/audio/console_layouts.py, same vocabulary as the tool memories):
    POST   {which, id, to: "all"}                 mine: a copy goes to the shared list; shared: restriction lifted
                                                  (console.build) -> {ok, arrangement}
    POST   {which, id, users: [ids], groups: [ids]}   mine: its author; shared: console.build -> {ok, shares}
    DELETE {which: "shared", id, to: "all"}       leaves the shared list for my own (console.build) -> {ok, arrangement}
    DELETE {which, id, subject_kind, subject_id} | {which, id}   one targeted share, or all of them: the author, or
                                                  console.build (`owner` = the author of a personal one) -> {ok, shares}"""
    c, _m, _z, _doc = _console(vmid)
    if not c:
        return jsonify({"error": "not a console", "error_code": "not_a_console"}), 404
    scope, uid = plugin_zones.scope_of(vmid), (current_user() or {}).get("id")
    can = has_perm("console.build")
    b = request.get_json(force=True, silent=True) or {}
    which, aid = b.get("which"), b.get("id")
    try:
        if request.method == "POST":
            if b.get("to") == "all":
                a = console_layouts.share_arrangement_all(scope, uid, which, aid, db_get_setting, db_set_setting, can_build=can)
                return jsonify({"ok": True, "arrangement": a})
            return jsonify({"ok": True, "shares": console_layouts.share_arrangement(
                scope, uid, which, aid, db_get_setting, b.get("users") or [], b.get("groups") or [], can_build=can)})
        if b.get("to") == "all":
            if which != "shared":
                raise console_layouts.LayoutError("layout_bad_field", field="which")
            return jsonify({"ok": True, "arrangement": console_layouts.unshare_arrangement_all(
                scope, uid, aid, db_get_setting, db_set_setting, can_build=can)})
        sk = b.get("subject_kind")
        return jsonify({"ok": True, "shares": console_layouts.unshare_arrangement(
            scope, uid, which, aid, db_get_setting, sk, b.get("subject_id") if sk else None, can_build=can,
            owner=b.get("owner"))})
    except console_layouts.LayoutError as e:
        return jsonify({"error": e.code, "error_code": e.code, "params": e.params}), console_layouts.share_http(e.code)


@bp.route("/api/console-zones/<int:vmid>/layouts", methods=["GET", "PUT"])
@require_login
def console_layouts_api(vmid):
    """Layouts of the Console view (services/audio/console_layouts.py). GET: shared + mine. PUT {which, layouts}:
    `mine` = any logged-in operator for their own; `shared` = `console.build`."""
    c, _m, z, _doc = _console(vmid)
    if not c:
        return jsonify({"error": "not a console", "error_code": "not_a_console"}), 404
    scope, uid = plugin_zones.scope_of(vmid), (current_user() or {}).get("id")
    if request.method == "GET":
        return jsonify(dict(console_layouts.read(scope, uid, db_get_setting), can_share=has_perm("console.build")))
    b = request.get_json(force=True, silent=True) or {}
    which = b.get("which")
    if which == "shared" and not has_perm("console.build"):
        return jsonify({"error": "console.build required", "error_code": "forbidden"}), 403
    try:
        stored = console_layouts.write(scope, uid, which, b.get("layouts"), db_get_setting, db_set_setting)
    except console_layouts.LayoutError as e:
        return jsonify({"error": e.code, "error_code": e.code, "params": e.params}), 400
    return jsonify({"ok": True, "layouts": stored})


# ── export / import to a file (2026-10-17): arrangements and rows layouts ─────────────────────────
_EXCHANGE = {"arrangements": (console_layouts.ARR_PREFIX, "console-arrangements"),
             "layouts": (console_layouts.KEY_PREFIX, "console-layouts")}
_EXCHANGE_HTTP = {"forbidden": 403, "arrangement_not_found": 404, "layout_not_found": 404}


def _layout_err(e):
    return jsonify({"error": e.code, "error_code": e.code, "params": e.params}), _EXCHANGE_HTTP.get(e.code, 400)


@bp.route("/api/console-zones/<int:vmid>/<any(arrangements, layouts):what>/export", methods=["GET"])
@require_login
def console_layouts_export(vmid, what):
    """?which=mine|shared[&ids=a,b] → the exchange file (JSON attachment) of one, several or all of a list.
    `shared` = console.build, as for creating there (services/audio/console_layouts.py export_items)."""
    c, _m, _z, _doc = _console(vmid)
    if not c:
        return jsonify({"error": "not a console", "error_code": "not_a_console"}), 404
    prefix, fname = _EXCHANGE[what]
    which = request.args.get("which") or "mine"
    ids = [x for x in (request.args.get("ids") or "").split(",") if x] or None
    try:
        doc = console_layouts.export_items(plugin_zones.scope_of(vmid), (current_user() or {}).get("id"), which,
                                           db_get_setting, prefix, ids=ids, can_build=has_perm("console.build"))
    except console_layouts.LayoutError as e:
        return _layout_err(e)
    r = jsonify(doc)
    r.headers["Content-Disposition"] = 'attachment; filename="%s-%s.json"' % (fname, "shared" if which == "shared" else "mine")
    return r


@bp.route("/api/console-zones/<int:vmid>/<any(arrangements, layouts):what>/import", methods=["POST"])
@require_login
def console_layouts_import(vmid, what):
    """{which: mine|shared, document} → {ok, created, renamed, new_ids, skipped, errors} (shared: console.build).
    An arrangement is checked against THIS console's document: an absent strip / bus / VCA is reported and skipped."""
    c, _m, _z, doc = _console(vmid)
    if not c:
        return jsonify({"error": "not a console", "error_code": "not_a_console"}), 404
    prefix, _f = _EXCHANGE[what]
    b = request.get_json(force=True, silent=True) or {}
    try:
        rep = console_layouts.import_items(plugin_zones.scope_of(vmid), (current_user() or {}).get("id"),
                                           b.get("which") or "mine", b.get("document"), db_get_setting, db_set_setting,
                                           prefix, console_doc=doc or {}, can_build=has_perm("console.build"))
    except console_layouts.LayoutError as e:
        return _layout_err(e)
    return jsonify(dict(rep, ok=True))

@bp.route("/api/console-zones/<int:vmid>/selections", methods=["GET", "PUT"])
@require_login
def console_selections_api(vmid):
    """Named strip selections of the Console view's multi-select mode (services/audio/console_layouts.py, same
    model as the layouts). GET: shared + mine. PUT {which, selections}: `mine` = any logged-in operator,
    `shared` = `console.build`."""
    c, _m, z, _doc = _console(vmid)
    if not c:
        return jsonify({"error": "not a console", "error_code": "not_a_console"}), 404
    scope, uid = plugin_zones.scope_of(vmid), (current_user() or {}).get("id")
    if request.method == "GET":
        return jsonify(dict(console_layouts.read_selections(scope, uid, db_get_setting), can_share=has_perm("console.build")))
    b = request.get_json(force=True, silent=True) or {}
    which = b.get("which")
    if which == "shared" and not has_perm("console.build"):
        return jsonify({"error": "console.build required", "error_code": "forbidden"}), 403
    try:
        stored = console_layouts.write_selections(scope, uid, which, b.get("selections"), db_get_setting, db_set_setting)
    except console_layouts.LayoutError as e:
        return jsonify({"error": e.code, "error_code": e.code, "params": e.params}), 400
    return jsonify({"ok": True, "selections": stored})


# ── free layout of the Synoptic view (2026-10-18): common + personal, services/audio/console_synoptic.py ─────────────
def _syn_err(e):
    return jsonify({"error": e.code, "error_code": e.code, "params": e.params}), console_synoptic.http_status(e.code)


@bp.route("/api/console-zones/<int:vmid>/synoptic", methods=["GET", "PUT"])
@require_login
def console_synoptic_api(vmid):
    """GET → {shared, mine, use, mode, can_share}. PUT {which: mine|shared, layout: {...} | null}: `mine` = any
    logged-in operator for their own, `shared` = console.build; null = back to the automatic placement; a `rev` in
    the layout that is not the stored one → 409 synoptic_conflict. Never written into the console's document."""
    c, _m, _z, _doc = _console(vmid)
    if not c:
        return jsonify({"error": "not a console", "error_code": "not_a_console"}), 404
    scope, uid, can = plugin_zones.scope_of(vmid), (current_user() or {}).get("id"), has_perm("console.build")
    if request.method == "GET":
        return jsonify(console_synoptic.read(scope, uid, db_get_setting, can_build=can))
    b = request.get_json(force=True, silent=True) or {}
    try:
        stored = console_synoptic.write(scope, uid, b.get("which"), b.get("layout"), db_get_setting, db_set_setting, can_build=can)
    except console_synoptic.SynopticError as e:
        return _syn_err(e)
    return jsonify({"ok": True, "layout": stored})


@bp.route("/api/console-zones/<int:vmid>/synoptic/choice", methods=["PUT"])
@require_login
def console_synoptic_choice(vmid):
    """The operator's own view choices: {use: shared|mine, mode: auto|free} (either) → the GET payload."""
    c, _m, _z, _doc = _console(vmid)
    if not c:
        return jsonify({"error": "not a console", "error_code": "not_a_console"}), 404
    b = request.get_json(force=True, silent=True) or {}
    scope, uid = plugin_zones.scope_of(vmid), (current_user() or {}).get("id")
    try:
        console_synoptic.set_choice(scope, uid, db_get_setting, db_set_setting, use=b.get("use"), mode=b.get("mode"))
    except console_synoptic.SynopticError as e:
        return _syn_err(e)
    return jsonify(dict(console_synoptic.read(scope, uid, db_get_setting, can_build=has_perm("console.build")), ok=True))


@bp.route("/api/console-zones/<int:vmid>/synoptic/copy", methods=["POST"])
@require_login
def console_synoptic_copy(vmid):
    """Sharing between the two levels: {from: "mine"} = my layout becomes the common one (console.build);
    {from: "shared"} = the common one copied into mine (anyone) → {ok, layout}."""
    c, _m, _z, _doc = _console(vmid)
    if not c:
        return jsonify({"error": "not a console", "error_code": "not_a_console"}), 404
    b = request.get_json(force=True, silent=True) or {}
    try:
        lay = console_synoptic.copy_layout(plugin_zones.scope_of(vmid), (current_user() or {}).get("id"), b.get("from"),
                                           db_get_setting, db_set_setting, can_build=has_perm("console.build"))
    except console_synoptic.SynopticError as e:
        return _syn_err(e)
    return jsonify({"ok": True, "layout": lay})


def flow_producers(flows, containers, nodes):
    """{flux: {producer, node}} : le producteur d'un flux MXL est le conteneur dont le hostname le préfixe
    (`<hostname>_<suffixe>`, le plus long gagne), son nœud celui qui l'héberge. Inconnu : chaînes vides."""
    nname = {n.get("id"): n.get("name") or n.get("hostname") or str(n.get("id")) for n in nodes}
    hosts = sorted(((c.get("hostname") or "", c) for c in containers if c.get("hostname")), key=lambda x: -len(x[0]))
    out = {}
    for f in flows:
        c = next((c for h, c in hosts if f.startswith(h + "_")), None)
        out[f] = {"producer": (c or {}).get("hostname", ""), "node": nname.get((c or {}).get("node_id"), "") if c else ""}
    return out


@bp.route("/api/console-zones/<int:vmid>/flows", methods=["GET"])
@require_login
def console_zones_flows(vmid):
    """Producteur et nœud de chaque flux d'entrée de la console (tri de la grille de patch)."""
    c = db_get_container(vmid)
    dc = _load_dc(c) if c else None
    doc = ((dc or {}).get("params") or {}).get("console") or {}
    flows = [i.get("flow") for i in doc.get("inputs") or [] if isinstance(i, dict) and i.get("flow")]
    return jsonify(flow_producers(flows, db_get_containers(), db_get_nodes()))


@bp.route("/api/console-zones/<int:vmid>/ident", methods=["POST"])
@require_perm("plugins.operate")
def console_zones_ident(vmid):
    """Identification vocale (générateur « voix ») : synthétise `text` par le service tts (optionnel, cache par
    texte) et pousse le clip à la console (`/ident.pcm`, float32 48 kHz). {node, text, lang}. Les zones
    s'appliquent : un exploitant restreint n'identifie que les tranches / bus de ses zones."""
    from app import voice_ident
    d = request.get_json(silent=True) or {}
    node, text, lang = str(d.get("node") or ""), str(d.get("text") or ""), (d.get("lang") or "fr")
    c = db_get_container(vmid)
    dc = _load_dc(c) if c else None
    m = plugins.get((dc or {}).get("type")) or {}
    if not node or not text.strip():
        return jsonify({"error": "bad_request"}), 400
    kind = "buses" if node.startswith("b_") else "strips"
    _b, _ref, err = plugin_zones.filter_request(vmid, m, current_user(), "/set",
                                                {"path": "%s.%s.gen.text" % (kind, node), "value": text})
    if err:
        return jsonify(err[1]), err[0]
    try:
        res = voice_ident.push(vmid, node, text, lang)     # same code path as the macro action
    except voice_ident.IdentError as e:
        return jsonify(e.body()), e.http_status
    return jsonify(dict(res, ok=True))
