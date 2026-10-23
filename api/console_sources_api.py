# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""What feeds a console's strips, read for the console page (phase 2 of the cart machine,
docs/chantiers/CARTOUCHIER.md « Intégration dans la console »).

  GET    /api/console-zones/<vmid>/sources            {<port id>: {title, remaining_ms, …, producer_vmid, ts}}
  GET    /api/console-zones/<vmid>/sources/producers  ports → producer, producers, cart panel (pinned, candidates)
  PUT    /api/console-zones/<vmid>/sources/panel      {pinned: [instance_uuid]} — console.build
  GET    /api/console-zones/<vmid>/fader-links        {links: {strip: …}, targets, can_edit}
  PUT    /api/console-zones/<vmid>/fader-links/<strip> {target: instance_uuid, player, on_close}
  DELETE /api/console-zones/<vmid>/fader-links/<strip>

Reading = login + access to the console's project (`check_vmid_access`). Fader links = triggers, so writing
needs the project role `editor` (as /api/projects/<pid>/triggers) — or, for an INSTALLATION link (neither the
console nor the player in any project, decision 2026-10-18), `console.build`: the right this file already asks
for the other piece of console wiring that has no project (the cart panel), and the one that edits the console's
structure. Not `containers.deploy`: a link deploys nothing, and it would let a deployer rewire every console of
the site without being allowed to touch one. Mechanisms: app/flow_status.py, services/audio/console_fader_links.py.
Errors are codes.
"""
import json

from flask import jsonify, request

from . import bp
from app.routes.shared import _load_dc
from app.auth import (require_login, check_vmid_access, current_user, has_global_access, has_perm,
                    project_role_for, project_role_at_least, vmid_project_ids, scoped_project_ids)
from app.database import (db_get_container, db_get_containers, db_get_setting, db_set_setting,
                        db_all_triggers, db_create_trigger, db_delete_trigger)
from .. import console_fader_links as links
from app import flow_status, plugins, plugin_zones

PANEL_KEY = "console_cart_panel:%s"
PANEL_MAX = 16


def _console(vmid):
    """(container, manifest, document) of a document plugin (console), or (None, None, None)."""
    c = db_get_container(vmid)
    dc = _load_dc(c) if c else None
    m = plugins.get((dc or {}).get("type")) if dc else None
    if not c or not m:
        return None, None, None
    z = plugin_zones.spec(m)
    param = (z or {}).get("param") or ((m.get("control") or {}).get("persist") or {}).get("param")
    if not param:
        return None, None, None
    return c, m, plugin_zones.load_doc(vmid, param)


def _guard(vmid):
    err = check_vmid_access(vmid, "viewer")
    if err:
        return None, None, None, err
    c, m, doc = _console(vmid)
    if not c:
        return None, None, None, (jsonify({"error": "not_a_console", "error_code": "not_a_console"}), 404)
    return c, m, doc, None


def _accessible(c):
    pids = scoped_project_ids()
    return pids is None or bool(vmid_project_ids(c["vmid"]) & pids)


def _role_ok(pid):
    """May write fader start triggers of project `pid`; `None` = an installation link (no project)."""
    if pid is None:
        return has_perm("console.build")
    return project_role_at_least(project_role_for(pid, current_user()), "editor")


def _pinned(vmid):
    try:
        v = json.loads(db_get_setting(PANEL_KEY % plugin_zones.scope_of(vmid)) or "[]")
    except (TypeError, ValueError):
        v = []
    return [u for u in v if isinstance(u, str)] if isinstance(v, list) else []


@bp.route("/api/console-zones/<int:vmid>/sources", methods=["GET"])
@require_login
def console_sources(vmid):
    _c, _m, doc, err = _guard(vmid)
    if err:
        return err
    # a producer this user cannot open (another project) is not read for them: same rule as the plugin proxy
    return jsonify(flow_status.console_sources(doc, [c for c in db_get_containers() if _accessible(c)]))


@bp.route("/api/console-zones/<int:vmid>/sources/producers", methods=["GET"])
@require_login
def console_sources_producers(vmid):
    _c, _m, doc, err = _guard(vmid)
    if err:
        return err
    conts = db_get_containers()
    out = flow_status.console_producers(doc, conts)
    out["producers"] = [p for p in out["producers"] if _accessible({"vmid": p["vmid"]})]
    pinned = _pinned(vmid)
    cands = [flow_status.describe(c, m, sp) for c, m, sp in flow_status.declaring(conts)
             if sp.get("panel") and _accessible(c)]
    out["candidates"] = cands
    out["pinned"] = pinned
    feeding = {p["vmid"] for p in out["producers"] if p.get("panel")}
    out["panel"] = [p for p in cands if p["vmid"] in feeding or p.get("instance_uuid") in pinned]
    out["can_pin"] = has_perm("console.build")
    return jsonify(out)


@bp.route("/api/console-zones/<int:vmid>/sources/panel", methods=["PUT"])
@require_login
def console_sources_panel(vmid):
    _c, _m, _doc, err = _guard(vmid)
    if err:
        return err
    if not has_perm("console.build"):
        return jsonify({"error": "forbidden", "error_code": "forbidden"}), 403
    b = request.get_json(force=True, silent=True) or {}
    v = b.get("pinned")
    if not isinstance(v, list) or len(v) > PANEL_MAX or not all(isinstance(u, str) and 0 < len(u) <= 80 for u in v):
        return jsonify({"error": "bad_pinned", "error_code": "bad_pinned"}), 400
    db_set_setting(PANEL_KEY % plugin_zones.scope_of(vmid), json.dumps(list(dict.fromkeys(v))))
    return jsonify({"ok": True, "pinned": _pinned(vmid)})


def _can_edit_links(vmid):
    """Same rule as links.choose_project: a console in projects → editor of one of them; in none → installation."""
    pids = vmid_project_ids(vmid)
    return any(_role_ok(p) for p in pids) if pids else _role_ok(None)


@bp.route("/api/console-zones/<int:vmid>/fader-links", methods=["GET"])
@require_login
def console_fader_links(vmid):
    c, _m, _doc, err = _guard(vmid)
    if err:
        return err
    conts = db_get_containers()
    lk = links.summarize(db_all_triggers(), c.get("instance_uuid"), conts) if c.get("instance_uuid") else {}
    tg = [t for t in links.targets(vmid, conts, vmid_project_ids) if _accessible(t)]
    cp = vmid_project_ids(vmid)
    # why there is nothing to link, for the strip card (one place for every caller of fsRow)
    why = None if tg else links.no_target_reason(
        cp, [vmid_project_ids(p["vmid"]) for p, _m in links.players(conts) if _accessible(p)])
    return jsonify({"links": lk, "targets": tg, "can_edit": _can_edit_links(vmid),
                    "scope": "project" if cp else "installation", "no_target": why})


_DB = {"triggers_all": db_all_triggers, "create": db_create_trigger, "delete": db_delete_trigger}


def _strip_label(doc, sid):
    for coll in ("strips", "buses"):
        for o in doc.get(coll) or []:
            if isinstance(o, dict) and o.get("id") == sid:
                return o.get("label") or sid
    return None


@bp.route("/api/console-zones/<int:vmid>/fader-links/<strip>", methods=["PUT", "DELETE"])
@require_login
def console_fader_link(vmid, strip):
    c, _m, doc, err = _guard(vmid)
    if err:
        return err
    try:
        if request.method == "DELETE":
            removed = links.remove_link(c, strip, _role_ok, _DB)
            return jsonify({"ok": True, "removed": removed})
        label = _strip_label(doc, strip)
        if label is None:
            raise links.LinkError("unknown_strip", 404)
        b = request.get_json(force=True, silent=True) or {}
        uuid = b.get("target")
        target = next((x for x in db_get_containers() if uuid and x.get("instance_uuid") == uuid), None)
        if not target or not (has_global_access() or _accessible(target)):
            raise links.LinkError("unknown_target", 404)
        ids = links.set_link(c, strip, label, target, b.get("player"), b.get("on_close") or "stop",
                             vmid_project_ids, _role_ok, _DB)
    except links.LinkError as e:
        return jsonify(e.body()), e.status
    return jsonify({"ok": True, "trigger_ids": ids})
