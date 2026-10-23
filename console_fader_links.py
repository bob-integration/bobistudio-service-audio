# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""One-step FADER START LINK of a console strip: « fader start → <producer> player N », and what closing the
fader does (stop | pause | nothing). Decisions: docs/chantiers/CARTOUCHIER.md, « Intégration dans la console ».

A link is not a new mechanism: it WRITES the permanent triggers (`project_triggers`, condition `kind: fader`)
that services/audio/fader_triggers.py already polls at ~10 Hz — one « open » trigger, plus one « close » trigger unless
closing does nothing. Each carries a DIRECT ACTION instead of a macro:

    action = {"instance_uuid": <producer>, "action_id": "player_play", "params": {"player": N},
              "link": "fader_start", "on_close": "stop"}

Why a direct action and not a small managed macro: the link IS one action per edge. A managed macro would be a
second object with its own life — listed in the macro editor, editable, deletable on its own (leaving a trigger
that fires nothing), renamed out of sync with the strip, exported with the project's macros — that the link
would have to keep consistent forever. With the action on the trigger row, the link is exactly its rows:
created together, read together, removed together. The macro machinery (run state, journal) is not needed for
one POST; `macros.exec_action` is the same code a macro step runs, so permissions, zones guard, persistence
and the operations journal behave identically.

Addressing: the producer by its `instance_uuid` (2nd rung, survives recreate), the console likewise in the
condition — never the vmid.

Where the triggers live — the rule (decision of the operator, 2026-10-18):
  1. a project holds BOTH the console and the producer → the triggers go in that project; right = project role
     `editor` (as /api/projects/<pid>/triggers);
  2. NEITHER the console NOR the producer is in any project → an INSTALLATION link: `project_id` NULL, polled,
     fired, kept across restarts and removed exactly like the others (services/audio/fader_triggers.py does not read the
     project); right = `role_ok(None)`, which the route maps to `console.build`;
  3. anything else (one in a project and not the other, or two different projects) → refused with a code that
     says which, never a guess: `console_in_project_only`, `target_in_project_only`, `different_projects`.
`role_ok(pid)` therefore takes `None` for « installation ».

Errors are CODES (the interface translates them).
"""
from app import plugins

LINK = "fader_start"
ON_CLOSE = ("stop", "pause", "none")
OPEN_ACTION = "player_play"
CLOSE_ACTIONS = {"stop": "player_stop", "pause": "player_pause"}
THRESHOLD_DB = -120.0         # open as soon as the fader leaves -inf
HYSTERESIS_DB = 3.0
COOLDOWN_MS = 300             # hysteresis already prevents bursts; a fader re-opened at once must fire again
PLAYER_MAX = 64


class LinkError(Exception):
    def __init__(self, code, status=400, **extra):
        super().__init__(code)
        self.code, self.status, self.extra = code, status, extra

    def body(self):
        return dict(self.extra, error=self.code, error_code=self.code)


def _actions(manifest):
    return {a.get("id"): a for a in (manifest or {}).get("actions") or [] if isinstance(a, dict)}


def can_target(manifest):
    """A producer can be a fader start target when it exposes the player actions (play, and stop or pause)."""
    acts = _actions(manifest)
    return OPEN_ACTION in acts and any(a in acts for a in CLOSE_ACTIONS.values())


def is_link(tr, console_uuid=None, strip=None):
    a = (tr or {}).get("action") or {}
    c = (tr or {}).get("condition") or {}
    if a.get("link") != LINK or c.get("kind") != "fader":
        return False
    if console_uuid is not None and c.get("instance_uuid") != console_uuid:
        return False
    return strip is None or c.get("target") == strip


def build(console_uuid, strip, target_uuid, player, on_close, names=None):
    """[(name, condition, action)] of a link — pure. `names` = (strip label, producer label)."""
    if on_close not in ON_CLOSE:
        raise LinkError("bad_on_close")
    try:
        player = int(player)
    except (TypeError, ValueError):
        raise LinkError("bad_player")
    if not 1 <= player <= PLAYER_MAX:
        raise LinkError("bad_player")
    sl, pl = names or (strip, target_uuid)
    cond = {"kind": "fader", "instance_uuid": console_uuid, "target": strip, "edge": "open",
            "threshold_db": THRESHOLD_DB, "hysteresis_db": HYSTERESIS_DB, "respect_mute": True, "with_vca": False}
    base = {"instance_uuid": target_uuid, "params": {"player": player}, "link": LINK, "on_close": on_close}
    out = [("Fader start · %s → %s #%d" % (sl, pl, player), cond, dict(base, action_id=OPEN_ACTION))]
    if on_close != "none":
        out.append(("Fader stop · %s → %s #%d" % (sl, pl, player), dict(cond, edge="close"),
                    dict(base, action_id=CLOSE_ACTIONS[on_close],
                         # arrêt seulement si la lecture a eu lieu : un élément chargé reste chargé (2026-10-18)
                         params=dict(base["params"], **({"if_played": True} if on_close == "stop" else {})))))
    return out


def summarize(triggers, console_uuid, containers):
    """{strip id: {target_uuid, target_vmid, target_label, player, on_close, project_id, trigger_ids, enabled}}."""
    by_uuid = {c.get("instance_uuid"): c for c in containers if c.get("instance_uuid")}
    out = {}
    for tr in triggers:
        if not is_link(tr, console_uuid):
            continue
        c, a = tr["condition"], tr["action"]
        e = out.setdefault(c["target"], {"target_uuid": a.get("instance_uuid"), "player": (a.get("params") or {}).get("player"),
                                         "on_close": a.get("on_close") or "none", "project_id": tr.get("project_id"),
                                         "installation": tr.get("project_id") is None,
                                         "trigger_ids": [], "enabled": True})
        e["trigger_ids"].append(tr["id"])
        e["enabled"] = e["enabled"] and bool(tr.get("enabled"))
        tc = by_uuid.get(e["target_uuid"])
        e["target_vmid"] = tc["vmid"] if tc else None
        e["target_label"] = (tc or {}).get("hostname") or ""
    return out


def _dc_type(c):
    import json
    dc = c.get("deploy_config")
    if isinstance(dc, str):
        try:
            dc = json.loads(dc)
        except ValueError:
            dc = None
    return (dc or {}).get("type") if isinstance(dc, dict) else None


def players(containers):
    """[(container, manifest)] of every producer that could be a fader start target, projects aside."""
    out = []
    for c in containers:
        m = plugins.get(_dc_type(c))
        if m and can_target(m) and c.get("instance_uuid"):
            out.append((c, m))
    return out


def eligible(console_pids, target_pids):
    """The rule, on two sets of project ids: a common project, or neither in any project."""
    return bool(console_pids & target_pids) or (not console_pids and not target_pids)


def targets(console_vmid, containers, project_ids_of):
    """Producers a link may target from this console: they expose the player actions and either share a project
    with it, or — the console being in no project — are in no project either (installation link)."""
    pids = project_ids_of(console_vmid)
    out = []
    for c, m in players(containers):
        if not eligible(pids, project_ids_of(c["vmid"])):
            continue
        out.append({"vmid": c["vmid"], "instance_uuid": c["instance_uuid"], "hostname": c.get("hostname") or "",
                    "type": m["type"], "label": m.get("label") or m["type"],
                    "players_endpoint": next((p.get("options_endpoint") for p in (_actions(m)[OPEN_ACTION].get("params") or [])
                                              if p.get("key") == "player"), None)})
    return out


def no_target_reason(console_pids, player_pids):
    """Why a console has no eligible target, as a code for the interface — or None when it has one.
    `player_pids` = [set of project ids] of each producer that could be a target (already filtered by access)."""
    if any(eligible(console_pids, p) for p in player_pids):
        return None
    if not player_pids:
        return "no_player"
    # console in a project: the players are outside it (in no project, or in another one)
    return "console_in_project" if console_pids else "players_in_project"


def choose_project(console_vmid, target_vmid, project_ids_of, role_ok):
    """The project that will hold the link's triggers: one holding the console AND the producer where the user
    may write triggers (lowest id first, stable) — or None for an INSTALLATION link, when neither is in any
    project. Every other case is refused with a code naming it."""
    cp, tp = project_ids_of(console_vmid), project_ids_of(target_vmid)
    common = sorted(cp & tp)
    if not common:
        if not cp and not tp:
            if role_ok(None):
                return None
            raise LinkError("forbidden", 403, reason="console_build_required")
        if cp and not tp:
            raise LinkError("console_in_project_only", 409)
        if tp and not cp:
            raise LinkError("target_in_project_only", 409)
        raise LinkError("different_projects", 409)
    for pid in common:
        if role_ok(pid):
            return pid
    raise LinkError("forbidden", 403, reason="editor_required")


def _may_remove(tr, role_ok):
    pid = tr.get("project_id")
    if not role_ok(pid):
        raise LinkError("forbidden", 403, reason="console_build_required" if pid is None else "editor_required")


def set_link(console, strip, strip_label, target, player, on_close, project_ids_of, role_ok, db):
    """Replace the link of `strip` (all projects) by a new one. `console`/`target` = container rows.
    `db` = {triggers_all, create, delete} (injectable). Returns the new trigger ids."""
    cu, tu = console.get("instance_uuid"), target.get("instance_uuid")
    if not cu:
        raise LinkError("console_without_uuid", 409)
    if not tu:
        raise LinkError("target_without_uuid", 409)
    m = plugins.get(_dc_type(target))
    if not m or not can_target(m):
        raise LinkError("target_not_player")
    rows = build(cu, strip, tu, player, on_close, names=(strip_label or strip, target.get("hostname") or tu))
    missing = [a["action_id"] for _n, _c, a in rows if a["action_id"] not in _actions(m)]
    if missing:
        raise LinkError("target_action_missing", action=missing[0])
    pid = choose_project(console["vmid"], target["vmid"], project_ids_of, role_ok)
    old = [tr for tr in db["triggers_all"]() if is_link(tr, cu, strip)]
    for tr in old:                      # every old row must be removable by this user before anything changes
        _may_remove(tr, role_ok)
    for tr in old:
        db["delete"](tr["id"])
    return [db["create"](pid, name=n, condition=c, action=a, cooldown_ms=COOLDOWN_MS, enabled=True)
            for n, c, a in rows]


def remove_link(console, strip, role_ok, db):
    cu = console.get("instance_uuid")
    old = [tr for tr in db["triggers_all"]() if is_link(tr, cu, strip)] if cu else []
    for tr in old:
        _may_remove(tr, role_ok)
    for tr in old:
        db["delete"](tr["id"])
    return [tr["id"] for tr in old]
