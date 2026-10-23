# SPDX-License-Identifier: GPL-3.0-or-later
"""Layouts of a console's Console view: which rows each strip shows, in which order, and which
elements each row carries (EQ on/off, band gains, compressor threshold…).

Two kinds, stored together under ONE settings key per console scope (`plugin_zones.scope_of`, so
they follow the production slot, not the container):
  - `shared`: offered to every operator of the console, edited with `console.build`;
  - `users[<uid>]`: an operator's own layouts, edited by that operator only.

The server checks SHAPE only (ids, lengths, vocabulary of widths and forms). Row and element keys
are the UI's vocabulary: an unknown key is kept and simply not drawn by an older UI, rather than
refused — a layout must survive a plugin update in both directions."""
import re
import threading

KEY_PREFIX = "console_layouts:"
SEL_PREFIX = "console_selections:"   # named strip selections (multi-select mode), same storage model
ARR_PREFIX = "console_arrangements:"  # operator arrangements (ordered pages of strips / buses / VCAs), same model
ARR_KINDS = ("strip", "bus", "vca")
MASTER_KINDS = ARR_KINDS + ("monitor",)   # "monitor" = the operator's own monitoring, resolved per user
MAX_ARRANGEMENTS = 20
MAX_PAGES = 32
MAX_PAGE_ITEMS = 128
PAGE_SIZES = (1, 64)                     # bounds of an arrangement's page size (8, 12, 16… in practice)
MAX_SELECTIONS = 50
MAX_MEMBERS = 256
WIDTHS = ("narrow", "normal", "wide")
FORMS = ("knob", "value", "button")
MAX_LAYOUTS = 20
MAX_ROWS = 32
MAX_ITEMS = 16
_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_KEY = re.compile(r"^[A-Za-z0-9_.:-]{1,48}$")
_lock = threading.Lock()          # read-modify-write of one settings key: serialized in-process


class LayoutError(ValueError):
    """`code` + `params`: translated by the UI (never a sentence sent to the screen)."""

    def __init__(self, code, **params):
        super().__init__(code)
        self.code, self.params = code, params


def _str(v, field, max_len, required=True):
    if v is None and not required:
        return None
    if not isinstance(v, str) or not v.strip() or len(v) > max_len:
        raise LayoutError("layout_bad_field", field=field, max_len=max_len)
    return v.strip()


def _int_or_none(v, field):
    if v is None or v == "":
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 10000:
        raise LayoutError("layout_bad_field", field=field)
    return v


def check_layout(lay):
    """Canonical copy of one layout, or LayoutError."""
    if not isinstance(lay, dict):
        raise LayoutError("layout_not_object")
    lid = lay.get("id")
    if not isinstance(lid, str) or not _ID.match(lid):
        raise LayoutError("layout_bad_field", field="id")
    out = {"id": lid, "name": _str(lay.get("name"), "name", 60)}
    width = lay.get("width", "normal")
    if width not in WIDTHS:
        raise LayoutError("layout_bad_field", field="width")
    out["width"] = width
    out["auto_min"] = _int_or_none(lay.get("auto_min"), "auto_min")
    out["auto_max"] = _int_or_none(lay.get("auto_max"), "auto_max")
    rows = lay.get("rows")
    if not isinstance(rows, list) or not rows or len(rows) > MAX_ROWS:
        raise LayoutError("layout_bad_rows", max_rows=MAX_ROWS)
    out["rows"] = []
    for i, r in enumerate(rows):
        if not isinstance(r, dict) or not isinstance(r.get("k"), str) or not _KEY.match(r["k"]):
            raise LayoutError("layout_bad_row", index=i)
        row = {"k": r["k"]}
        if r.get("o") not in (None, ""):
            row["o"] = _str(r.get("o"), "rows[%d].o" % i, 80)
        items = r.get("items")
        if items is not None:
            if not isinstance(items, list) or len(items) > MAX_ITEMS:
                raise LayoutError("layout_bad_row", index=i)
            row["items"] = []
            for it in items:
                if (not isinstance(it, dict) or not isinstance(it.get("el"), str) or not _KEY.match(it["el"])
                        or it.get("form") not in (None,) + FORMS):
                    raise LayoutError("layout_bad_row", index=i)
                row["items"].append({"el": it["el"], "form": it.get("form")})
        out["rows"].append(row)
    return out


def check_list(layouts):
    if not isinstance(layouts, list) or len(layouts) > MAX_LAYOUTS:
        raise LayoutError("layout_too_many", max_layouts=MAX_LAYOUTS)
    out, seen = [], set()
    for lay in layouts:
        c = check_layout(lay)
        if c["id"] in seen:
            raise LayoutError("layout_duplicate_id", id=c["id"])
        seen.add(c["id"])
        out.append(c)
    return out


def check_selection(sel):
    """Canonical copy of one named selection {id, name, members[]}, or LayoutError. Members are strip or
    bus ids of the console; ones that no longer exist are simply skipped by the UI."""
    if not isinstance(sel, dict):
        raise LayoutError("layout_not_object")
    sid = sel.get("id")
    if not isinstance(sid, str) or not _ID.match(sid):
        raise LayoutError("layout_bad_field", field="id")
    members = sel.get("members")
    if not isinstance(members, list) or not members or len(members) > MAX_MEMBERS:
        raise LayoutError("selection_bad_members", max_members=MAX_MEMBERS)
    out = []
    for m in members:
        if not isinstance(m, str) or not _KEY.match(m):
            raise LayoutError("selection_bad_members", max_members=MAX_MEMBERS)
        if m not in out:
            out.append(m)
    return {"id": sid, "name": _str(sel.get("name"), "name", 60), "members": out}


def check_selection_list(sels):
    if not isinstance(sels, list) or len(sels) > MAX_SELECTIONS:
        raise LayoutError("selection_too_many", max_selections=MAX_SELECTIONS)
    out, seen = [], set()
    for x in sels:
        c = check_selection(x)
        if c["id"] in seen:
            raise LayoutError("layout_duplicate_id", id=c["id"])
        seen.add(c["id"])
        out.append(c)
    return out


def _load(scope, get, prefix=KEY_PREFIX):
    v = get(prefix + scope, None)
    if not isinstance(v, dict):
        return {"shared": [], "users": {}}
    return {"shared": v.get("shared") if isinstance(v.get("shared"), list) else [],
            "users": v.get("users") if isinstance(v.get("users"), dict) else {}}


def read(scope, uid, get, prefix=KEY_PREFIX):
    """{shared, mine} for user `uid`."""
    v = _load(scope, get, prefix)
    return {"shared": v["shared"], "mine": v["users"].get(str(uid)) or []}


def write(scope, uid, which, layouts, get, put, prefix=KEY_PREFIX):
    """Replace the `which` list ("mine" | "shared") after checking it; returns the stored list."""
    if which not in ("mine", "shared"):
        raise LayoutError("layout_bad_field", field="which")
    clean = {SEL_PREFIX: check_selection_list, ARR_PREFIX: check_arrangement_list}.get(prefix, check_list)(layouts)
    with _lock:
        v = _load(scope, get, prefix)
        if which == "shared":
            v["shared"] = clean
        elif clean:
            v["users"][str(uid)] = clean
        else:
            v["users"].pop(str(uid), None)
        put(prefix + scope, v)
    return clean


def read_selections(scope, uid, get):
    return read(scope, uid, get, SEL_PREFIX)


def write_selections(scope, uid, which, sels, get, put):
    return write(scope, uid, which, sels, get, put, SEL_PREFIX)


# ── arrangements (docs/chantiers/CONSOLE_MEMOIRES.md, « Répartitions par opérateur ») ────────────
def _item(it, field):
    if (not isinstance(it, dict) or it.get("kind") not in ARR_KINDS
            or not isinstance(it.get("id"), str) or not _KEY.match(it["id"])):
        raise LayoutError("arrangement_bad_item", field=field)
    return {"kind": it["kind"], "id": it["id"]}


def check_arrangement(arr):
    """Canonical copy of one arrangement, or LayoutError:
    {id, name, page_size, pages:[{name, items:[{kind, id}]}], rows_layout, master, for_user}.
    The « rest » page is COMPUTED when read (services/audio/console_operator.py), never stored. Items naming an
    element the console no longer has are kept (skipped when resolved): it survives a rebuild."""
    if not isinstance(arr, dict):
        raise LayoutError("layout_not_object")
    aid = arr.get("id")
    if not isinstance(aid, str) or not _ID.match(aid):
        raise LayoutError("layout_bad_field", field="id")
    out = {"id": aid, "name": _str(arr.get("name"), "name", 60)}
    ps = arr.get("page_size", 8)
    if isinstance(ps, bool) or not isinstance(ps, int) or not PAGE_SIZES[0] <= ps <= PAGE_SIZES[1]:
        raise LayoutError("layout_bad_field", field="page_size")
    out["page_size"] = ps
    pages = arr.get("pages")
    if not isinstance(pages, list) or len(pages) > MAX_PAGES:
        raise LayoutError("arrangement_bad_pages", max_pages=MAX_PAGES)
    out["pages"] = []
    for i, p in enumerate(pages):
        if not isinstance(p, dict) or not isinstance(p.get("items"), list) or len(p["items"]) > MAX_PAGE_ITEMS:
            raise LayoutError("arrangement_bad_pages", max_pages=MAX_PAGES)
        name = p.get("name")
        # emplacements VIDES permis (2026-10-17) : None = une case libre gardée à sa place ; les cases vides en fin de
        # page ne portent rien et sont retirées
        items = [None if it is None else _item(it, "pages[%d].items" % i) for it in p["items"]]
        while items and items[-1] is None:
            items.pop()
        out["pages"].append({"name": _str(name, "pages[%d].name" % i, 40) if name not in (None, "") else None,
                             "items": items})
    rl = arr.get("rows_layout")
    if rl not in (None, "") and (not isinstance(rl, str) or not _ID.match(rl)):
        raise LayoutError("layout_bad_field", field="rows_layout")
    out["rows_layout"] = rl or None
    m = arr.get("master")
    if m in (None, {}):
        out["master"] = None
    elif not isinstance(m, dict) or m.get("kind") not in MASTER_KINDS:
        raise LayoutError("layout_bad_field", field="master")
    elif m["kind"] == "monitor":
        out["master"] = {"kind": "monitor", "id": None}
    else:
        out["master"] = _item(m, "master")
    fu = arr.get("for_user")                 # shared list only: None = every operator, else that user id
    if fu is not None and (isinstance(fu, bool) or not isinstance(fu, int) or fu < 0):
        raise LayoutError("layout_bad_field", field="for_user")
    out["for_user"] = fu
    return out


def check_arrangement_list(arrs):
    if not isinstance(arrs, list) or len(arrs) > MAX_ARRANGEMENTS:
        raise LayoutError("arrangement_too_many", max_arrangements=MAX_ARRANGEMENTS)
    out, seen = [], set()
    for a in arrs:
        c = check_arrangement(a)
        if c["id"] in seen:
            raise LayoutError("layout_duplicate_id", id=c["id"])
        seen.add(c["id"])
        out.append(c)
    return out


# ── who an arrangement is offered to (targeted shares, 2026-10-17) ─────────────────────────────────
# One mechanism with the tool memories: rows of `library_shares` (services/audio/console_library.py), kind "arrangement",
# ref = "<scope>/shared/<id>" | "<scope>/u<owner>/<id>" (the very refs of console_library.owned_ref).
#   - a SHARED-list arrangement without rows is offered to every operator (as before); with rows, to those users /
#     groups only (the former `for_user`, one user, is migrated into one row — `_migrate_for_user`);
#   - a PERSONAL arrangement with rows is offered by its author to those users / groups: they see it (« shared by
#     <author> »), show it and copy it, never edit it — it stays in the author's list.
# Rights (aligned on the tool memories, services/audio/console_tools.py share_to / unshare_to / share_all): targeted share of a
# personal one = its author; withdrawal = its author, or `console.build`; anything on the SHARED list (to all, or
# restricted to people) = `console.build`.
SHARE_KIND = "arrangement"
_SHARE_HTTP = {"forbidden": 403, "arrangement_not_found": 404, "unknown_subject": 404}


def share_http(code):
    return _SHARE_HTTP.get(code, 400)


def _lib():
    from . import console_library
    return console_library


def share_ref(scope, which, owner, aid):
    return "%s/%s/%s" % (scope, "shared" if which == "shared" else "u%s" % owner, aid)


def offered_to(arr, uid):
    """Legacy test of the `for_user` field alone (a stored copy not migrated yet); the server decides with the
    targeted shares (read_arrangements)."""
    if not isinstance(arr, dict):
        return False
    fu = arr.get("for_user")
    return fu is None or (uid is not None and str(fu) == str(uid))


def _absorb_for_user(scope, arrs):
    """`for_user` of shared arrangements -> one targeted share each (kept even for a user deleted since: dropping it
    would offer to EVERYBODY what was offered to one). Returns True when something was absorbed."""
    lib, done = _lib(), False
    for a in arrs:
        fu = a.get("for_user") if isinstance(a, dict) else None
        if fu is None or isinstance(fu, bool) or not isinstance(fu, int) or not a.get("id"):
            continue
        lib.share(SHARE_KIND, share_ref(scope, "shared", None, a["id"]), "user", fu, must_exist=False)
        a["for_user"] = None
        done = True
    return done


def _migrate_for_user(scope, get, put):
    """Once per scope, lazily: the stored `for_user` fields become targeted shares, then are cleared."""
    v = _load(scope, get, ARR_PREFIX)
    if not any(isinstance(a, dict) and a.get("for_user") is not None for a in v["shared"]):
        return
    if put is None:
        from app.database import db_set_setting as put
    with _lock:
        v = _load(scope, get, ARR_PREFIX)
        if _absorb_for_user(scope, v["shared"]):
            put(ARR_PREFIX + scope, v)


def _user_label(uid):
    from app import database, user_groups
    try:
        with database.get_db() as c:
            u = c.execute("SELECT id, username, prenom, nom FROM users WHERE id=?", (int(uid),)).fetchone()
    except Exception:
        u = None
    return user_groups.display_name(dict(u)) if u else "#%s" % uid


def read_arrangements(scope, uid, get, all_shared=False, put=None):
    """{shared, mine, offered, with_me}.
    `shared` keeps only the ones offered to `uid` (no targeted share, or one reaching them), unless `all_shared` (the
    editor of someone allowed to share must see the whole list it rewrites); `offered` = ids of the shared ones offered
    to `uid`; `with_me` = personal arrangements of OTHER operators shared with `uid` (directly or through a group), each
    with `author` {id, name} — read only."""
    _migrate_for_user(scope, get, put)
    v = read(scope, uid, get, ARR_PREFIX)
    lib = _lib()
    restricted = lib.refs_with_shares(SHARE_KIND, scope + "/shared/")
    mine_refs = lib.shared_with(SHARE_KIND, uid)

    def offered(a):
        ref = share_ref(scope, "shared", None, a.get("id"))
        return ref not in restricted or ref in mine_refs
    off = [a for a in v["shared"] if isinstance(a, dict) and offered(a)]
    v["offered"] = [a.get("id") for a in off]
    if not all_shared:
        v["shared"] = off
    users = _load(scope, get, ARR_PREFIX)["users"]
    with_me, pre = [], scope + "/u"
    for ref in sorted(mine_refs):
        if not ref.startswith(pre):
            continue
        owner, _s, aid = ref[len(pre):].partition("/")
        if not owner.isdigit() or owner == str(uid):
            continue
        a = next((x for x in users.get(owner) or [] if isinstance(x, dict) and x.get("id") == aid), None)
        if a:
            with_me.append(dict(a, author={"id": int(owner), "name": _user_label(owner)}))
    v["with_me"] = with_me
    return v


def _forget_removed(scope, which, owner, before, after):
    """Arrangements gone from a list take their targeted shares with them (a later one reusing the id must not
    inherit an audience)."""
    keep = {a.get("id") for a in after if isinstance(a, dict)}
    lib = _lib()
    for a in before:
        if isinstance(a, dict) and a.get("id") and a["id"] not in keep:
            lib.unshare(SHARE_KIND, share_ref(scope, which, owner, a["id"]))


def write_arrangements(scope, uid, which, arrs, get, put):
    """`mine`: personal (for_user forced to None); `shared`: the list offered to every operator, an arrangement
    restricted to people by its targeted shares. A `for_user` still sent by an older interface is stored as it comes
    and migrated into a targeted share by the next read (`_migrate_for_user`), like any stored one."""
    if which == "mine" and isinstance(arrs, list):
        arrs = [dict(a, for_user=None) if isinstance(a, dict) else a for a in arrs]
    before = (read(scope, uid, get, ARR_PREFIX).get(which) or []) if which in ("mine", "shared") else []
    out = write(scope, uid, which, arrs, get, put, ARR_PREFIX)
    _forget_removed(scope, which, uid, before, out)
    return out


def _find(scope, which, owner, aid, get):
    v = _load(scope, get, ARR_PREFIX)
    lst = v["shared"] if which == "shared" else (v["users"].get(str(owner)) or [])
    a = next((x for x in lst if isinstance(x, dict) and x.get("id") == aid), None) if isinstance(aid, str) else None
    if a is None:
        raise LayoutError("arrangement_not_found", id=aid)
    return a


def arrangement_shares(scope, which, owner, aid):
    """[{subject_kind, subject_id, label}] — empty for a shared one = offered to every operator."""
    return _lib().shares_of(SHARE_KIND, share_ref(scope, which, owner, aid))


def share_arrangement(scope, uid, which, aid, get, users=(), groups=(), can_build=False):
    """Targeted share. `mine`: the caller's own arrangement (its author), to users / groups — they see it read only.
    `shared`: restricts a shared one to those users / groups (`console.build`)."""
    if which not in ("mine", "shared"):
        raise LayoutError("layout_bad_field", field="which")
    if which == "shared" and not can_build:
        raise LayoutError("forbidden", missing_permission="console.build")
    if not isinstance(users, (list, tuple)) or not isinstance(groups, (list, tuple)) or not (users or groups):
        raise LayoutError("bad_subject")
    _find(scope, which, uid, aid, get)
    lib, ref = _lib(), share_ref(scope, which, uid, aid)
    try:
        for u in users:
            if str(u) != str(uid):
                lib.share(SHARE_KIND, ref, "user", u, by=uid)
        for g in groups:
            lib.share(SHARE_KIND, ref, "group", g, by=uid)
    except lib.LibraryError as e:
        raise LayoutError(e.code, **e.params)
    return lib.shares_of(SHARE_KIND, ref)


def unshare_arrangement(scope, uid, which, aid, get, subject_kind=None, subject_id=None, can_build=False, owner=None):
    """Withdraws one targeted share (or all of them, without a subject). `mine`: the author, or `console.build`
    naming the `owner`; `shared`: `console.build` (no share left = offered to every operator again)."""
    if which not in ("mine", "shared"):
        raise LayoutError("layout_bad_field", field="which")
    if owner is None or str(owner) == str(uid):
        owner = uid
    elif not can_build:
        raise LayoutError("forbidden", missing_permission="console.build")
    if which == "shared" and not can_build:
        raise LayoutError("forbidden", missing_permission="console.build")
    if subject_kind is not None and subject_kind not in ("user", "group"):
        raise LayoutError("bad_subject")
    _find(scope, which, owner, aid, get)
    lib, ref = _lib(), share_ref(scope, which, owner, aid)
    try:
        lib.unshare(SHARE_KIND, ref, subject_kind, subject_id)
    except (TypeError, ValueError):
        raise LayoutError("bad_subject")
    return lib.shares_of(SHARE_KIND, ref)


def share_arrangement_all(scope, uid, which, aid, get, put, can_build=False):
    """« To every operator » (`console.build`, as before). `mine`: a COPY goes to the shared list (new id; the
    personal one stays, with its own targeted shares); `shared`: its targeted shares are lifted. → the shared one."""
    if not can_build:
        raise LayoutError("forbidden", missing_permission="console.build")
    if which == "shared":
        a = _find(scope, "shared", uid, aid, get)
        _lib().unshare(SHARE_KIND, share_ref(scope, "shared", None, aid))
        return a
    if which != "mine":
        raise LayoutError("layout_bad_field", field="which")
    import secrets
    src = _find(scope, "mine", uid, aid, get)
    with _lock:
        v = _load(scope, get, ARR_PREFIX)
        c = dict(src, id="r" + secrets.token_hex(5), for_user=None)
        v["shared"] = check_arrangement_list(v["shared"] + [c])
        put(ARR_PREFIX + scope, v)
    return c


def unshare_arrangement_all(scope, uid, aid, get, put, can_build=False):
    """A shared arrangement leaves the shared list for the caller's own (`console.build`): nobody else sees it any
    more. Its targeted shares go with it."""
    if not can_build:
        raise LayoutError("forbidden", missing_permission="console.build")
    _find(scope, "shared", uid, aid, get)
    with _lock:
        v = _load(scope, get, ARR_PREFIX)
        a = next(x for x in v["shared"] if isinstance(x, dict) and x.get("id") == aid)
        mine = v["users"].get(str(uid)) or []
        if any(isinstance(x, dict) and x.get("id") == aid for x in mine):
            raise LayoutError("layout_duplicate_id", id=aid)
        v["users"][str(uid)] = check_arrangement_list(mine + [dict(a, for_user=None)])
        v["shared"] = [x for x in v["shared"] if x is not a]
        put(ARR_PREFIX + scope, v)
    _lib().unshare(SHARE_KIND, share_ref(scope, "shared", None, aid))
    return dict(a, for_user=None)


# ── export / import to a FILE (2026-10-17) ────────────────────────────────────────────────────────
# One or several arrangements / rows layouts in a versioned JSON file:
#   {format: "bobistudio.console-arrangements" | "bobistudio.console-layouts", format_version: 1, which, items: [...]}
# Rights = those of creating in each library: my own list for anyone logged in, the shared list with `console.build`
# (export AND import). What travels is the element itself, never its audience (targeted shares, `for_user`) nor its
# classification (stars, counters: per installation). On import nothing already there is touched: a name taken gets
# « (2) », « (3) »…, an id taken a new id; for an arrangement, a strip / bus / VCA this console does not have is
# REPORTED and skipped (the master too) — never a blocking error; an item that fails its own check is reported and
# the others still go in.
EXCHANGE_FORMATS = {ARR_PREFIX: "bobistudio.console-arrangements", KEY_PREFIX: "bobistudio.console-layouts"}
EXCHANGE_VERSION = 1
_NOT_FOUND = {ARR_PREFIX: "arrangement_not_found", KEY_PREFIX: "layout_not_found"}
_TOO_MANY = {ARR_PREFIX: ("arrangement_too_many", "max_arrangements", MAX_ARRANGEMENTS),
             KEY_PREFIX: ("layout_too_many", "max_layouts", MAX_LAYOUTS)}


def _may_exchange(which, can_build, prefix):
    if prefix not in EXCHANGE_FORMATS:
        raise LayoutError("bad_format")
    if which not in ("mine", "shared"):
        raise LayoutError("layout_bad_field", field="which")
    if which == "shared" and not can_build:
        raise LayoutError("forbidden", missing_permission="console.build")


def _own_list(v, which, uid):
    return [a for a in (v["shared"] if which == "shared" else v["users"].get(str(uid)) or []) if isinstance(a, dict)]


def export_items(scope, uid, which, get, prefix=KEY_PREFIX, ids=None, can_build=False):
    """The exchange file of `which` list (all of it, or the `ids` given, in the list's order)."""
    _may_exchange(which, can_build, prefix)
    lst = _own_list(_load(scope, get, prefix), which, uid)
    if ids is not None:
        have = {a.get("id") for a in lst}
        missing = [i for i in ids if i not in have]
        if missing:
            raise LayoutError(_NOT_FOUND[prefix], id=missing[0])
        lst = [a for a in lst if a.get("id") in set(ids)]
    items = []
    for a in lst:
        a = dict(a)
        if prefix == ARR_PREFIX:
            a["for_user"] = None              # an audience never travels
        items.append(a)
    return {"format": EXCHANGE_FORMATS[prefix], "format_version": EXCHANGE_VERSION, "which": which, "items": items}


def _free_name(name, taken):
    """`name`, or « name (2) », « name (3) »… — the first one not in `taken` (casefolded), 60 characters at most."""
    if name.casefold() not in taken:
        return name
    n = 2
    while True:
        sfx = " (%d)" % n
        cand = name[:60 - len(sfx)].rstrip() + sfx
        if cand.casefold() not in taken:
            return cand
        n += 1


def _absent_elements(it, present):
    """Drops from an arrangement (in place) what `present` does not have → [{item, kind, id[, master]}]."""
    out = []
    pages = it.get("pages")
    if isinstance(pages, list):
        new = []
        for p in pages:
            if isinstance(p, dict) and isinstance(p.get("items"), list):
                keep = []
                for e in p["items"]:
                    if isinstance(e, dict) and e.get("kind") in ARR_KINDS and (e.get("kind"), e.get("id")) not in present:
                        out.append({"item": it.get("name"), "kind": e.get("kind"), "id": e.get("id")})
                        continue
                    keep.append(e)
                p = dict(p, items=keep)
            new.append(p)
        it["pages"] = new
    m = it.get("master")
    if isinstance(m, dict) and m.get("kind") in ARR_KINDS and (m.get("kind"), m.get("id")) not in present:
        out.append({"item": it.get("name"), "kind": m.get("kind"), "id": m.get("id"), "master": True})
        it["master"] = None
    return out


def import_items(scope, uid, which, doc, get, put, prefix=KEY_PREFIX, console_doc=None, can_build=False):
    """Adds the items of an exchange file to `which` list. → {created:[{id, name}], renamed:[{from, to}],
    new_ids:[{from, to}], skipped:[{item, kind, id}], errors:[{index, name, error, params}]}.
    `console_doc` (the console's document) checks what an arrangement places; None = not checked."""
    import secrets
    _may_exchange(which, can_build, prefix)
    if not isinstance(doc, dict) or doc.get("format") != EXCHANGE_FORMATS[prefix]:
        raise LayoutError("bad_format")
    if doc.get("format_version") != EXCHANGE_VERSION:
        raise LayoutError("bad_format_version", found=doc.get("format_version"))
    items = doc.get("items")
    if not isinstance(items, list):
        raise LayoutError("bad_format")
    present = None
    if prefix == ARR_PREFIX and isinstance(console_doc, dict):
        present = {(k, o["id"]) for k, coll in (("strip", "strips"), ("bus", "buses"), ("vca", "vcas"))
                   for o in console_doc.get(coll) or [] if isinstance(o, dict) and isinstance(o.get("id"), str)}
    check = check_arrangement if prefix == ARR_PREFIX else check_layout
    code_many, field_many, max_many = _TOO_MANY[prefix]
    rep = {"created": [], "renamed": [], "new_ids": [], "skipped": [], "errors": []}
    with _lock:
        v = _load(scope, get, prefix)
        cur = _own_list(v, which, uid)
        ids = {a.get("id") for a in cur}
        names = {str(a.get("name") or "").casefold() for a in cur}
        added = []
        for i, it in enumerate(items):
            nm = it.get("name") if isinstance(it, dict) else None
            try:
                if not isinstance(it, dict):
                    raise LayoutError("layout_not_object")
                if len(cur) + len(added) >= max_many:
                    raise LayoutError(code_many, **{field_many: max_many})
                it, renamed, new_id, skipped = dict(it), None, None, []
                if isinstance(nm, str) and nm.strip():
                    nm = nm.strip()[:60]
                    it["name"] = _free_name(nm, names)
                    if it["name"] != nm:
                        renamed = {"from": nm, "to": it["name"]}
                old = it.get("id")
                if not isinstance(old, str) or not _ID.match(old) or old in ids:
                    new = None
                    while new is None or new in ids:
                        new = ("r" if prefix == ARR_PREFIX else "l") + secrets.token_hex(5)
                    it["id"] = new
                    if isinstance(old, str) and old:
                        new_id = {"from": old, "to": new}
                if prefix == ARR_PREFIX:
                    it["for_user"] = None
                    if present is not None:
                        skipped = _absent_elements(it, present)
                c = check(it)
            except LayoutError as e:
                rep["errors"].append({"index": i, "name": str(nm or "")[:60], "error": e.code, "params": e.params})
                continue
            added.append(c)
            ids.add(c["id"])
            names.add(c["name"].casefold())
            rep["created"].append({"id": c["id"], "name": c["name"]})
            rep["renamed"] += [renamed] if renamed else []
            rep["new_ids"] += [new_id] if new_id else []
            rep["skipped"] += skipped
        if added:
            if which == "shared":
                v["shared"] = cur + added
            else:
                v["users"][str(uid)] = cur + added
            put(prefix + scope, v)
    return rep
