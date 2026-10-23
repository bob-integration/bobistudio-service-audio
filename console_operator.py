# SPDX-License-Identifier: GPL-3.0-or-later
"""What ONE OPERATOR of a console gets: their monitoring, their screen choice, their arrangements.

Decisions of the operator of the product (docs/chantiers/CONSOLE_MEMOIRES.md, « Répartitions par opérateur
et monitoring », 2026-10-17):
  - MONITORING: the admin (`settings.edit`) ASSIGNS a monitoring (a `kind: "listen"` bus of the document) to a
    user; the operator SWITCHES between that one and the console's default monitoring, nothing else. The choice
    is kept here, server side: the operator finds it on any screen, and their control surface follows it.
  - SCREEN: « whole console » (default) / « my arrangement » / « my surface's arrangement », per operator.
  - ARRANGEMENTS (stored by services/audio/console_layouts.py): resolved here against the live document — ordered pages
    cut to the arrangement's page size, plus the COMPUTED « rest » pages (nothing placed nowhere disappears).

Everything is keyed by the console scope (`plugin_zones.scope_of`: production slot, else instance) and stored
in settings (one key per kind and console). All storage is injectable (`get` / `put`, `doc`, `granted`): the
tests never open the production database.

READ CONTRACT FOR THE CONTROL-SURFACE SERVICE (no request context needed):
    monitor_for(vmid, user_id)         -> {assigned, default, current, choice, listens:[{id, label}]}
    arrangements_for(vmid, user_id)    -> [resolved arrangement, …]  (shared offered to the user, then theirs)
    whole_console_for(vmid, user_id, page_size=8) -> one resolved pseudo-arrangement: the console in its order
    screen_for(vmid, user_id)          -> {mode, arrangement, surface}
    vcas_for(vmid, user_id)            -> {vcas: [{id, label, short, level_db, mute, vcas, members, operable}],
                                           members: {"<strip|bus id>": [vca id, …]}}   (see vca_map)
    selection_for(vmid, user_id)       -> {id, seq}: the strip the operator has selected (memory only)
    select_for(vmid, user_id, id)      -> the same, after selecting `id` (None: nothing)
The surface service publishes « the arrangement of my surface » by writing the settings key
`console_surface_arrangement:<scope>` = {"<user id>": "<arrangement id>"}; until it exists, that screen choice
is offered greyed out.
"""
import re
import threading

from . import console_layouts

MON_PREFIX = "console_monitors:"
SCREEN_PREFIX = "console_screen:"
SURFACE_PREFIX = "console_surface_arrangement:"
CHOICES = ("assigned", "default")
SCREEN_MODES = ("all", "mine", "surface")
_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_lock = threading.Lock()


class OperatorError(ValueError):
    """`code` + `params`: translated by the UI (never a sentence sent to the screen)."""

    def __init__(self, code, **params):
        super().__init__(code)
        self.code, self.params = code, params


def _settings():
    from app.database import db_get_setting, db_set_setting
    return db_get_setting, db_set_setting


def _dict(v):
    return v if isinstance(v, dict) else {}


# ── document ─────────────────────────────────────────────────────────────────────────
def listens(doc):
    """Monitorings of the console, in document order: [{id, label}]."""
    return [{"id": b["id"], "label": b.get("label") or b["id"]} for b in (doc or {}).get("buses") or []
            if isinstance(b, dict) and b.get("kind") == "listen" and isinstance(b.get("id"), str)]


def _elements(doc):
    """Every placeable element in console order: strips, buses, VCAs → [(kind, id, label)]."""
    out = []
    for kind, coll in (("strip", "strips"), ("bus", "buses"), ("vca", "vcas")):
        for o in (doc or {}).get(coll) or []:
            if isinstance(o, dict) and isinstance(o.get("id"), str):
                out.append((kind, o["id"], o.get("label") or o["id"]))
    return out


def _doc_of(vmid):
    """Persisted document of a console with zones (same source as the zone filter), {} otherwise."""
    import json
    from app import database, plugins, plugin_zones
    c = database.db_get_container(vmid) or {}
    dc = c.get("deploy_config")
    try:
        dc = json.loads(dc) if isinstance(dc, str) else (dc or {})
    except ValueError:
        dc = {}
    z = plugin_zones.spec(plugins.get(dc.get("type")) or {})
    return plugin_zones.load_doc(vmid, z["param"]) if z else {}


# ── monitoring ───────────────────────────────────────────────────────────────────────
def resolve_monitor(doc, store, uid):
    """{assigned, default, current, choice, listens} for user `uid` from the stored `console_monitors` value.
    - default: the designated default if it is still a monitoring of the console, else the FIRST one;
    - assigned: the user's assignment if it still exists (a deleted bus = no assignment, never a dead id);
    - current: the assigned one when the choice says so — and when nothing was chosen yet (the admin
      assigned it for a reason) — else the default."""
    ls = listens(doc)
    ids = [x["id"] for x in ls]
    store = _dict(store)
    d = store.get("default")
    default = d if d in ids else (ids[0] if ids else None)
    a = _dict(store.get("assigned")).get(str(uid)) if uid is not None else None
    assigned = a if a in ids and a != default else None
    choice = _dict(store.get("choice")).get(str(uid)) if uid is not None else None
    choice = choice if choice in CHOICES else None
    current = assigned if assigned and choice != "default" else default
    return {"assigned": assigned, "default": default, "current": current,
            "choice": choice or ("assigned" if assigned else "default"), "listens": ls}


def monitor_state(scope, doc, uid, get):
    return resolve_monitor(doc, get(MON_PREFIX + scope, None), uid)


def monitor_admin(scope, get):
    """What the admin edits: {default, assigned: {"<uid>": bus}} (raw, ids possibly stale)."""
    v = _dict(get(MON_PREFIX + scope, None))
    return {"default": v.get("default"), "assigned": dict(_dict(v.get("assigned")))}


def _update(scope, get, put, fn):
    with _lock:
        v = _dict(get(MON_PREFIX + scope, None))
        v = {"default": v.get("default"), "assigned": dict(_dict(v.get("assigned"))), "choice": dict(_dict(v.get("choice")))}
        fn(v)
        put(MON_PREFIX + scope, v)


def set_monitor_choice(scope, doc, uid, choice, get, put):
    """The operator's switch: « assigned » | « default ». Nothing else (decided)."""
    if choice not in CHOICES:
        raise OperatorError("monitor_bad_choice")
    if uid is None:
        raise OperatorError("monitor_no_user")
    if choice == "assigned" and not monitor_state(scope, doc, uid, get)["assigned"]:
        raise OperatorError("monitor_not_assigned")
    _update(scope, get, put, lambda v: v["choice"].__setitem__(str(uid), choice))
    return monitor_state(scope, doc, uid, get)


def assign_monitor(scope, doc, user_id, bus, get, put):
    """Admin: give `user_id` the monitoring `bus` (None = take it back)."""
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        raise OperatorError("monitor_bad_user")
    if bus not in (None, "") and bus not in [x["id"] for x in listens(doc)]:
        raise OperatorError("monitor_unknown_bus", bus=bus)

    def fn(v):
        if bus:
            v["assigned"][str(user_id)] = bus
        else:
            v["assigned"].pop(str(user_id), None)
            v["choice"].pop(str(user_id), None)
    _update(scope, get, put, fn)
    return monitor_admin(scope, get)


def claim_monitor(scope, doc, uid, bus, get, put):
    """The operator who CREATES their own monitoring gets it assigned at once (decided 2026-10-17: « il peut
    utiliser son monitoring, qui doit lui être attribué automatiquement »). Only a monitoring nobody holds:
    never the console's default, never one assigned to someone else. The choice goes to « assigned »."""
    if uid is None:
        raise OperatorError("monitor_no_user")
    if bus not in [x["id"] for x in listens(doc)]:
        raise OperatorError("monitor_unknown_bus", bus=bus)
    st = monitor_state(scope, doc, None, get)
    if bus == st["default"]:
        raise OperatorError("monitor_claim_default", bus=bus)
    held = {u for u, b in _dict(_dict(get(MON_PREFIX + scope, None)).get("assigned")).items() if b == bus}
    if held - {str(uid)}:
        raise OperatorError("monitor_claim_taken", bus=bus)

    def fn(v):
        v["assigned"][str(uid)] = bus
        v["choice"][str(uid)] = "assigned"
    _update(scope, get, put, fn)
    return monitor_state(scope, doc, uid, get)


def set_default_monitor(scope, doc, bus, get, put):
    """Admin: designate the console's default monitoring (None = the first one)."""
    if bus not in (None, "") and bus not in [x["id"] for x in listens(doc)]:
        raise OperatorError("monitor_unknown_bus", bus=bus)
    _update(scope, get, put, lambda v: v.__setitem__("default", bus or None))
    return monitor_admin(scope, get)


# ── screen ───────────────────────────────────────────────────────────────────────────
def screen_state(scope, uid, get):
    """{mode, arrangement, surface}: `surface` = the arrangement id the user's surface uses (written by the
    control-surface service), None while there is none — the « surface » choice is then unavailable."""
    me = _dict(_dict(get(SCREEN_PREFIX + scope, None)).get(str(uid))) if uid is not None else {}
    mode = me.get("mode") if me.get("mode") in SCREEN_MODES else "all"
    arr = me.get("arrangement") if isinstance(me.get("arrangement"), str) and _ID.match(me["arrangement"]) else None
    surf = _dict(get(SURFACE_PREFIX + scope, None)).get(str(uid)) if uid is not None else None
    surf = surf if isinstance(surf, str) and _ID.match(surf) else None
    return {"mode": mode, "arrangement": arr, "surface": surf}


def set_screen(scope, uid, mode, arrangement, get, put):
    if uid is None:
        raise OperatorError("monitor_no_user")
    if mode not in SCREEN_MODES:
        raise OperatorError("screen_bad_mode")
    if arrangement not in (None, "") and (not isinstance(arrangement, str) or not _ID.match(arrangement)):
        raise OperatorError("screen_bad_arrangement")
    if mode == "surface" and not screen_state(scope, uid, get)["surface"]:
        raise OperatorError("screen_no_surface")
    with _lock:
        v = dict(_dict(get(SCREEN_PREFIX + scope, None)))
        v[str(uid)] = {"mode": mode, "arrangement": arrangement or None}
        put(SCREEN_PREFIX + scope, v)
    return screen_state(scope, uid, get)


# ── arrangements, resolved ───────────────────────────────────────────────────────────
def _operable(doc, eid, granted):
    """Zone rule of app/plugin_zones.py: no grant = everything; else granted zones + elements in no zone."""
    if not granted:
        return True
    from app.plugin_zones import element_zones
    zs = element_zones(doc, eid)
    return not zs or bool(zs & set(granted))


def vca_ids(o):
    """VCAs of a strip / bus / VCA: the `vcas` list (console 0.4.112+: an element may belong to SEVERAL VCAs), else
    the former single `vca` (an older document). Same rule as the console's `console_model.vca_parents`."""
    if not isinstance(o, dict):
        return []
    v = o.get("vcas")
    if not isinstance(v, list):
        v = [o.get("vca")] if isinstance(o.get("vca"), str) else []
    out = []
    for x in v:
        if isinstance(x, str) and x and x not in out:
            out.append(x)
    return out


def vca_map(doc, granted=()):
    """VCA membership as a control surface needs it (the VCA spill, the « member of » marks):
    {vcas: [{id, label, short, level_db, mute, vcas (its parent VCAs), members (strip / bus ids, DIRECT and through a
    child VCA, console order), operable}], members: {"<strip|bus id>": [its VCA ids, in order]}} — VCAs that no longer
    exist are dropped from the lists."""
    vl = [v for v in (doc or {}).get("vcas") or [] if isinstance(v, dict) and isinstance(v.get("id"), str)]
    known = {v["id"] for v in vl}
    els = [o for coll in ("strips", "buses") for o in (doc or {}).get(coll) or [] if isinstance(o, dict) and isinstance(o.get("id"), str)]
    members = {o["id"]: [x for x in vca_ids(o) if x in known] for o in els}
    members = {k: v for k, v in members.items() if v}
    out = []
    for v in vl:
        kids, grew = {v["id"]}, True
        while grew:
            grew = False
            for w in vl:
                if w["id"] not in kids and kids & set(vca_ids(w)):
                    kids.add(w["id"])
                    grew = True
        out.append({"id": v["id"], "label": v.get("label") or v["id"], "short": v.get("short") or "",
                    "level_db": v.get("level_db", 0.0), "mute": bool(v.get("mute")),
                    "vcas": [x for x in vca_ids(v) if x in known],
                    "members": [o["id"] for o in els if kids & set(members.get(o["id"], []))],
                    "operable": _operable(doc, v["id"], granted)})
    return {"vcas": out, "members": members}


def resolve_arrangement(arr, doc, granted=(), monitor=None, origin="mine"):
    """One stored arrangement against the live document:
    {id, name, origin, for_user, page_size, rows_layout,
     master: {kind, id, label, operable, monitor} | None,
     pages: [{name, part, rest, items: [{kind, id, label, operable}]}]}
    - elements that no longer exist are skipped; a stored page longer than `page_size` is CUT into
      several pages (`part` 1, 2…; `part` None when it fits); pages left empty are dropped; an EMPTY slot (None
      stored) is kept in place as {kind: "empty", id: None} — a free fader on a surface — trailing ones are trimmed;
    - the « rest » pages (`rest: true`, name None) carry, in console order, every element placed in no page
      and not the master — a strip added to the console shows there without touching the arrangement;
    - master `{kind: "monitor"}` = the operator's own monitoring (`monitor` = its bus id)."""
    els = _elements(doc)
    lab = {(k, i): n for k, i, n in els}
    ps = arr.get("page_size") or 8

    def entry(kind, eid):
        return {"kind": kind, "id": eid, "label": lab[(kind, eid)], "operable": _operable(doc, eid, granted)}
    master = None
    m = arr.get("master")
    if isinstance(m, dict):
        if m.get("kind") == "monitor":
            if monitor and ("bus", monitor) in lab:
                master = dict(entry("bus", monitor), monitor=True)
        elif (m.get("kind"), m.get("id")) in lab:
            master = dict(entry(m["kind"], m["id"]), monitor=False)
    placed, pages = set(), []
    for p in arr.get("pages") or []:
        items = []
        for it in p.get("items") or []:
            if it is None:                       # emplacement vide gardé à sa place (fader libre sur une surface)
                items.append({"kind": "empty", "id": None, "label": "", "operable": False})
                continue
            key = (it.get("kind"), it.get("id"))
            if key in lab:
                placed.add(key)
                items.append(entry(*key))
        while items and items[-1]["kind"] == "empty":
            items.pop()
        chunks = [items[k:k + ps] for k in range(0, len(items), ps)]
        for n, ch in enumerate(chunks):
            pages.append({"name": p.get("name"), "part": (n + 1) if len(chunks) > 1 else None, "rest": False, "items": ch})
    mkey = (master["kind"], master["id"]) if master else None
    rest = [entry(k, i) for k, i, _n in els if (k, i) not in placed and (k, i) != mkey]
    for k in range(0, len(rest), ps):
        pages.append({"name": None, "part": (k // ps + 1) if len(rest) > ps else None, "rest": True, "items": rest[k:k + ps]})
    return {"id": arr.get("id"), "name": arr.get("name"), "origin": origin, "for_user": arr.get("for_user"),
            "page_size": ps, "rows_layout": arr.get("rows_layout"), "master": master, "pages": pages}


def _granted(scope, user_id):
    from app import plugin_zones
    try:
        return plugin_zones.granted_zones(scope, user_id) if user_id is not None else set()
    except Exception:
        return set()


def _ctx(vmid, user_id, doc, scope, get, granted):
    if scope is None:
        from app.plugin_zones import scope_of
        scope = scope_of(vmid)
    if doc is None:
        doc = _doc_of(vmid)
    if get is None:
        get = _settings()[0]
    if granted is None:
        granted = _granted(scope, user_id)
    return doc, scope, get, granted


def monitor_for(vmid, user_id, *, doc=None, scope=None, get=None):
    """The monitoring user `user_id` listens to on console `vmid` (see resolve_monitor)."""
    doc, scope, get, _g = _ctx(vmid, user_id, doc, scope, get, ())
    return monitor_state(scope, doc, user_id, get)


def screen_for(vmid, user_id, *, scope=None, get=None):
    _d, scope, get, _g = _ctx(vmid, user_id, {}, scope, get, ())
    return screen_state(scope, user_id, get)


def arrangements_for(vmid, user_id, *, doc=None, scope=None, get=None, granted=None):
    """Arrangements user `user_id` can use on console `vmid`, resolved: the shared ones offered to them (to
    everybody, or to them by a targeted share, directly or through a group), then the personal ones other operators
    shared with them (origin « shared » too), then their own. Same shape for all: `for_user` = `user_id` when the
    arrangement reaches them by a targeted share, None when it is offered to everybody or is theirs."""
    doc, scope, get, granted = _ctx(vmid, user_id, doc, scope, get, granted)
    mon = monitor_state(scope, doc, user_id, get)["current"]
    v = console_layouts.read_arrangements(scope, user_id, get)
    restricted = console_layouts._lib().refs_with_shares(console_layouts.SHARE_KIND, scope + "/shared/")
    out = []
    for a in v["shared"]:
        if isinstance(a, dict):
            fu = user_id if console_layouts.share_ref(scope, "shared", None, a.get("id")) in restricted else None
            out.append(resolve_arrangement(dict(a, for_user=fu), doc, granted, mon, "shared"))
    for a in v["with_me"]:
        out.append(resolve_arrangement(dict(a, for_user=user_id), doc, granted, mon, "shared"))
    for a in v["mine"]:
        if isinstance(a, dict):
            out.append(resolve_arrangement(a, doc, granted, mon, "mine"))
    return out


def vcas_for(vmid, user_id, *, doc=None, scope=None, get=None, granted=None):
    """VCA membership of console `vmid` for user `user_id` (see vca_map; `operable` follows their zones)."""
    doc, scope, get, granted = _ctx(vmid, user_id, doc, scope, get, granted)
    return vca_map(doc, granted)


def whole_console_for(vmid, user_id, page_size=8, *, doc=None, scope=None, get=None, granted=None):
    """« Whole console » (the default screen, and a surface's default): the console in its own order, paged."""
    doc, scope, get, granted = _ctx(vmid, user_id, doc, scope, get, granted)
    r = resolve_arrangement({"id": None, "name": None, "page_size": int(page_size), "pages": []}, doc, granted, None, "console")
    for p in r["pages"]:
        p["rest"] = False
    return r


# ── selection ────────────────────────────────────────────────────────────────────────
# The strip an operator has selected on a console (decided 2026-10-19 with the operator of the product): ONE
# selection per operator and console, shared by their browsers and their control surface — Select on the surface
# selects the same strip as a click in the browser, and the Select LED follows a click. It opens nothing: the
# browser keeps its own panel state. Kept in memory only (a selection does not survive a restart, on purpose:
# it is a gesture, not a setting). `seq` changes on every change: a reader asks « newer than mine? ».
_SEL = {}                                         # (scope, uid) -> element id
_sel_seq = [0]
_SCOPES = {}                                      # vmid -> (scope, read at): scope_of reads the database
SCOPE_TTL_S = 5.0


def selection_state(scope, uid):
    """{id, seq}: `id` = the selected element (None: nothing), `seq` = the registry's change counter."""
    with _lock:
        return {"id": _SEL.get((scope, str(uid))) if uid is not None else None, "seq": _sel_seq[0]}


def set_selection(scope, uid, eid):
    if uid is None:
        raise OperatorError("monitor_no_user")
    if eid not in (None, "") and (not isinstance(eid, str) or not _ID.match(eid)):
        raise OperatorError("selection_bad_id")
    with _lock:
        key = (scope, str(uid))
        if _SEL.get(key) != (eid or None):
            if eid:
                _SEL[key] = eid
            else:
                _SEL.pop(key, None)
            _sel_seq[0] += 1
    return selection_state(scope, uid)


def _scope_cached(vmid, now=None):
    import time
    now = time.monotonic() if now is None else now
    hit = _SCOPES.get(vmid)
    if hit and now - hit[1] < SCOPE_TTL_S:
        return hit[0]
    from app import plugin_zones
    scope = plugin_zones.scope_of(vmid)
    _SCOPES[vmid] = (scope, now)
    return scope


def selection_for(vmid, user_id, *, scope=None):
    """The element user `user_id` has selected on console `vmid` (see selection_state)."""
    return selection_state(scope or _scope_cached(vmid), user_id)


def select_for(vmid, user_id, eid, *, scope=None):
    return set_selection(scope or _scope_cached(vmid), user_id, eid)
