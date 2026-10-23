# SPDX-License-Identifier: GPL-3.0-or-later
"""Free layout of a console's Synoptic view (decisions of the operator, 2026-10-18).

The Synoptic view draws strips, buses and the cables between them. Automatic mode (columns) needs nothing stored;
FREE mode lets each element be placed by hand, with titled zones (« Plateau », « Invités ») and the choice of the
information shown on every element (long / short name, label levels, source, latencies).

Same sharing model as the arrangements (« Répartition générale / Répartitions personnalisées »), on two levels, under
ONE settings key per console scope (`plugin_zones.scope_of`: it follows the production slot, not the container):
    {"shared": LAYOUT | None,                         the console's COMMON layout — written with `console.build`
     "users": {"<uid>": {"layout": LAYOUT | None,     an operator's PERSONAL layout — written by that operator only
                         "use": "shared" | "mine",    which one that operator looks at
                         "mode": "auto" | "free"}}}   the operator's choice of mode (a view setting, never shared)

    LAYOUT = {"rev": n, "pos": {"<element id>": [x, y]}, "zones": [{id, title, x, y, w, h, color}], "show": [key]}

NOT in the console's audio document: a layout has nothing to do in the engine, and moving a box must never create a
version of the structure. The server checks SHAPE only (bounds, vocabulary of colours): element ids and `show` keys
are the UI's vocabulary — an id the console no longer has is kept (and dropped by the UI's next save), an unknown
`show` key is kept and simply not drawn by an older UI.

`rev` is an optimistic guard: a write carrying `rev` is refused (`synoptic_conflict`) if the stored layout moved on
since — two people editing the common layout never silently erase each other."""
import copy
import re
import threading

KEY_PREFIX = "console_synoptic:"
WHICH = ("mine", "shared")
USES = ("shared", "mine")
MODES = ("auto", "free")
COLORS = ("red", "orange", "yellow", "green", "cyan", "blue", "violet", "pink", "gray")   # the --ident-* tokens
MAX_POS = 2048
MAX_ZONES = 64
MAX_SHOW = 32
COORD = (-1000, 100000)
SIZE = (40, 100000)
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,48}$")
_lock = threading.Lock()


class SynopticError(ValueError):
    """`code` + `params`: translated by the UI (never a sentence sent to the screen)."""

    def __init__(self, code, **params):
        super().__init__(code)
        self.code, self.params = code, params


_HTTP = {"forbidden": 403, "synoptic_conflict": 409, "synoptic_no_layout": 404}


def http_status(code):
    return _HTTP.get(code, 400)


def _num(v, field, lo, hi):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or not lo <= v <= hi:
        raise SynopticError("synoptic_bad_field", field=field)
    return int(round(v))


def check_layout(lay):
    """Canonical copy of one layout, or SynopticError."""
    if not isinstance(lay, dict):
        raise SynopticError("synoptic_not_object")
    pos = lay.get("pos") or {}
    if not isinstance(pos, dict) or len(pos) > MAX_POS:
        raise SynopticError("synoptic_bad_pos", max_pos=MAX_POS)
    out_pos = {}
    for k, v in pos.items():
        if not isinstance(k, str) or not _ID.match(k) or not isinstance(v, (list, tuple)) or len(v) != 2:
            raise SynopticError("synoptic_bad_pos", max_pos=MAX_POS)
        out_pos[k] = [_num(v[0], "pos", *COORD), _num(v[1], "pos", *COORD)]
    zones = lay.get("zones") or []
    if not isinstance(zones, list) or len(zones) > MAX_ZONES:
        raise SynopticError("synoptic_bad_zones", max_zones=MAX_ZONES)
    out_z, seen = [], set()
    for i, z in enumerate(zones):
        if not isinstance(z, dict) or not isinstance(z.get("id"), str) or not _ID.match(z["id"]) or z["id"] in seen:
            raise SynopticError("synoptic_bad_zone", index=i)
        seen.add(z["id"])
        title = z.get("title")
        if title is None:
            title = ""
        if not isinstance(title, str) or len(title) > 40:
            raise SynopticError("synoptic_bad_zone", index=i)
        color = z.get("color")
        if color not in (None, "") and color not in COLORS:
            raise SynopticError("synoptic_bad_zone", index=i)
        out_z.append({"id": z["id"], "title": title.strip(), "x": _num(z.get("x"), "zones.x", *COORD),
                      "y": _num(z.get("y"), "zones.y", *COORD), "w": _num(z.get("w"), "zones.w", *SIZE),
                      "h": _num(z.get("h"), "zones.h", *SIZE), "color": color or None})
    show = lay.get("show")
    out_show = None
    if show is not None:
        if not isinstance(show, list) or len(show) > MAX_SHOW or not all(isinstance(s, str) and _ID.match(s) for s in show):
            raise SynopticError("synoptic_bad_show", max_show=MAX_SHOW)
        out_show = list(dict.fromkeys(show))
    rev = lay.get("rev", 0)
    if isinstance(rev, bool) or not isinstance(rev, int) or rev < 0:
        rev = 0
    return {"rev": rev, "pos": out_pos, "zones": out_z, "show": out_show}


def _load(scope, get):
    v = get(KEY_PREFIX + scope, None)
    if not isinstance(v, dict):
        return {"shared": None, "users": {}}
    return {"shared": v.get("shared") if isinstance(v.get("shared"), dict) else None,
            "users": v.get("users") if isinstance(v.get("users"), dict) else {}}


def _me(v, uid):
    m = v["users"].get(str(uid))
    return m if isinstance(m, dict) else {}


def read(scope, uid, get, can_build=False):
    """{shared, mine, use, mode, can_share}. `use` defaults to the personal layout when there is one, else the
    common one; a personal choice pointing at a layout that is gone falls back on the other."""
    v = _load(scope, get)
    me = _me(v, uid)
    mine = me.get("layout") if isinstance(me.get("layout"), dict) else None
    use = me.get("use") if me.get("use") in USES else ("mine" if mine else "shared")
    if use == "mine" and not mine and v["shared"]:
        use = "shared"
    mode = me.get("mode") if me.get("mode") in MODES else "auto"
    return {"shared": v["shared"], "mine": mine, "use": use, "mode": mode, "can_share": bool(can_build)}


def write(scope, uid, which, layout, get, put, can_build=False):
    """Replaces the `which` layout (None = removed: back to the automatic placement). `shared` = `console.build`.
    A `rev` sent must be the stored one (else `synoptic_conflict`); the stored copy gets rev + 1. → stored layout."""
    if which not in WHICH:
        raise SynopticError("synoptic_bad_field", field="which")
    if which == "shared" and not can_build:
        raise SynopticError("forbidden", missing_permission="console.build")
    if which == "mine" and uid is None:
        raise SynopticError("synoptic_no_user")
    sent_rev = layout.get("rev") if isinstance(layout, dict) else None
    clean = None if layout is None else check_layout(layout)
    with _lock:
        v = _load(scope, get)
        me = dict(_me(v, uid))
        cur = v["shared"] if which == "shared" else me.get("layout")
        cur_rev = (cur or {}).get("rev", 0) if isinstance(cur, dict) else 0
        if isinstance(sent_rev, int) and not isinstance(sent_rev, bool) and cur is not None and sent_rev != cur_rev:
            raise SynopticError("synoptic_conflict", rev=cur_rev)
        if clean is not None:
            clean["rev"] = cur_rev + 1
        if which == "shared":
            v["shared"] = clean
        else:
            me["layout"] = clean
            if clean is None and me.get("use") == "mine":
                me.pop("use", None)
            v["users"][str(uid)] = me
        put(KEY_PREFIX + scope, v)
    return clean


def set_choice(scope, uid, get, put, use=None, mode=None):
    """The operator's own choices: which layout they look at, and the mode. → read()."""
    if uid is None:
        raise SynopticError("synoptic_no_user")
    if use is not None and use not in USES:
        raise SynopticError("synoptic_bad_field", field="use")
    if mode is not None and mode not in MODES:
        raise SynopticError("synoptic_bad_field", field="mode")
    with _lock:
        v = _load(scope, get)
        me = dict(_me(v, uid))
        if use is not None:
            me["use"] = use
        if mode is not None:
            me["mode"] = mode
        v["users"][str(uid)] = me
        put(KEY_PREFIX + scope, v)
    return read(scope, uid, get)


def copy_layout(scope, uid, src, get, put, can_build=False):
    """Sharing between the two levels.
    src="mine"   → the personal layout becomes the COMMON one (`console.build`); the personal one stays.
    src="shared" → the common layout is copied into the caller's personal one (anyone), which they then look at.
    → the stored copy."""
    if src not in WHICH:
        raise SynopticError("synoptic_bad_field", field="from")
    if src == "mine" and not can_build:
        raise SynopticError("forbidden", missing_permission="console.build")
    if uid is None:
        raise SynopticError("synoptic_no_user")
    with _lock:
        v = _load(scope, get)
        me = dict(_me(v, uid))
        lay = me.get("layout") if src == "mine" else v["shared"]
        if not isinstance(lay, dict):
            raise SynopticError("synoptic_no_layout")
        c = copy.deepcopy(lay)
        if src == "mine":
            c["rev"] = ((v["shared"] or {}).get("rev", 0) if isinstance(v["shared"], dict) else 0) + 1
            v["shared"] = c
        else:
            c["rev"] = ((me.get("layout") or {}).get("rev", 0) if isinstance(me.get("layout"), dict) else 0) + 1
            me["layout"] = c
            me["use"] = "mine"
            v["users"][str(uid)] = me
        put(KEY_PREFIX + scope, v)
    return c
