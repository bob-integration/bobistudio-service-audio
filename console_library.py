# SPDX-License-Identifier: GPL-3.0-or-later
"""LIBRARIES of the audio console (docs/chantiers/CONSOLE_MEMOIRES.md, « Bibliothèques et affichage compact des
mémoires », 2026-10-17): one page (console Settings › Libraries) and one CLASSIFICATION layer for every kind of saved
thing of the console — tool memories, scenes, shows, arrangements, rows layouts.

The CONTENT stays where it lives, untouched:
    tool_memory   plugin_store row (services/audio/console_tools.py)            ref = "<plugin_store id>"
    show          plugin_shows row (app/plugin_shows.py)             ref = "<show id>"
    template      plugin_shows row of kind « template » (« Mes modèles » of the creation wizard, 2026-10-18), ref = "<id>"
    scene         the console's own document (scenes[])              ref = "<instance>/<scene id>"
    arrangement   settings key console_arrangements:<scope>          ref = "<scope>/<owner>/<id>"
    layout        settings key console_layouts:<scope>               ref = "<scope>/<owner>/<id>"
(<instance> = containers.instance_uuid, or "vmid:<n>" without one; <scope> = plugin_zones.scope_of, the very key the
layouts are stored under; <owner> = "shared" or "u<uid>").

What is stored HERE is only the classification, generic for every kind, keyed by (kind, ref):
    library_meta       (kind, ref) → folder, tags, use_count, last_used_at        one row per element (shared by all)
    library_favorites  (kind, ref, user_id)                                     the star is PER USER
    library_shares     (kind, ref, subject_kind user|group, subject_id)         targeted shares (tool memories, arrangements)
    library_user_use   (kind, ref, user_id) → use_count, last_used_at             MY recalls (2026-10-17)

The global counter (library_meta) stays the one the « most used / last used » sorts read; the per-user one feeds the
compact row of a tool (my favourites, then MY last recalls). A recall without a user (a macro, a control surface)
feeds only the global one. No back-fill: the per-user history starts with its table.

Why tables and not a settings key per element: the favourites and the targeted shares are queried by USER (« my
favourites », « shared with me »), the counters are written at every recall from several threads — three small
indexed tables do that with one statement each, a settings JSON blob would be a read-modify-write per recall.
Why a ref and not a foreign key: the five libraries have three different stores (two tables, a settings key, a
document inside a container), and ids that are stable where they live: a plugin_store row keeps its id when renamed,
replaced or moved between scopes; a show keeps its id on overwrite; a scene id is stable inside its console; an
arrangement / layout id is chosen once by the editor. A deleted element leaves an orphan row, never shown (the lists
are built from the libraries, the classification is only joined in); tool memories and shows clean theirs on delete.

Targeted sharing makes sense for a PERSONAL element: the tool memories, and the arrangements (2026-10-17: an operator
shares one of theirs with given users / groups; a SHARED-list arrangement with targeted rows is offered to those only —
what the former `for_user` field did for one user, migrated here, services/audio/console_layouts.py). A scene belongs to the console
(every operator of it already sees it), a show to the installation — not offered for those.

Errors are CODES (LibraryError.code + params), translated by the interface.
"""
import datetime
import json
import threading

from app import database

KINDS = ("tool_memory", "scene", "show", "template", "arrangement", "layout")
SHAREABLE = ("tool_memory", "arrangement")
SORTS = ("name", "date", "author", "last_used", "use_count")
TAG_MAX, TAGS_MAX, FOLDER_MAX = 32, 12, 60
_ready = set()
_ready_lock = threading.Lock()


class LibraryError(ValueError):
    def __init__(self, code, http=400, **params):
        super().__init__(code)
        self.code, self.http, self.params = code, http, params

    def body(self):
        return {"error": self.code, "error_code": self.code, "params": self.params}


def _db():
    c = database.get_db()
    key = (database.DB_PATH, id(c))
    if key not in _ready:
        with _ready_lock:
            c.execute("""CREATE TABLE IF NOT EXISTS library_meta (
                kind TEXT NOT NULL, ref TEXT NOT NULL, folder TEXT, tags TEXT,
                use_count INTEGER NOT NULL DEFAULT 0, last_used_at TEXT, updated_at TEXT,
                PRIMARY KEY (kind, ref))""")
            c.execute("""CREATE TABLE IF NOT EXISTS library_favorites (
                kind TEXT NOT NULL, ref TEXT NOT NULL, user_id INTEGER NOT NULL, at TEXT,
                PRIMARY KEY (kind, ref, user_id))""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_library_favorites_user ON library_favorites(user_id, kind)")
            c.execute("""CREATE TABLE IF NOT EXISTS library_shares (
                kind TEXT NOT NULL, ref TEXT NOT NULL, subject_kind TEXT NOT NULL, subject_id INTEGER NOT NULL,
                by_id INTEGER, at TEXT,
                PRIMARY KEY (kind, ref, subject_kind, subject_id))""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_library_shares_subject ON library_shares(subject_kind, subject_id, kind)")
            c.execute("""CREATE TABLE IF NOT EXISTS library_user_use (
                kind TEXT NOT NULL, ref TEXT NOT NULL, user_id INTEGER NOT NULL,
                use_count INTEGER NOT NULL DEFAULT 0, last_used_at TEXT,
                PRIMARY KEY (kind, ref, user_id))""")
            c.commit()
            _ready.add(key)
    return c


def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def check_kind(kind):
    if kind not in KINDS:
        raise LibraryError("bad_kind", kinds=list(KINDS))
    return kind


# ── classification ───────────────────────────────────────────────────────────────────
def check_tags(tags):
    """Free tags: trimmed, inner spaces collapsed, de-duplicated without regard to case, order kept."""
    if tags is None:
        return []
    if not isinstance(tags, list) or len(tags) > TAGS_MAX:
        raise LibraryError("bad_tags", max=TAGS_MAX, max_len=TAG_MAX)
    out, seen = [], set()
    for t in tags:
        if not isinstance(t, str):
            raise LibraryError("bad_tags", max=TAGS_MAX, max_len=TAG_MAX)
        t = " ".join(t.split())
        if not t:
            continue
        if len(t) > TAG_MAX:
            raise LibraryError("bad_tags", max=TAGS_MAX, max_len=TAG_MAX)
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def check_folder(folder):
    if folder in (None, ""):
        return None
    if not isinstance(folder, str) or len(" ".join(folder.split())) > FOLDER_MAX:
        raise LibraryError("bad_folder", max_len=FOLDER_MAX)
    return " ".join(folder.split()) or None


def set_meta(kind, ref, **fields):
    """Writes `folder` and/or `tags` of one element (the caller checked the right to)."""
    check_kind(kind)
    vals = {}
    if "folder" in fields:
        vals["folder"] = check_folder(fields["folder"])
    if "tags" in fields:
        vals["tags"] = json.dumps(check_tags(fields["tags"]), ensure_ascii=False)
    if not vals:
        return meta_of(kind, [ref]).get(ref) or {}
    c = _db()
    c.execute("INSERT OR IGNORE INTO library_meta (kind, ref, updated_at) VALUES (?,?,?)", (kind, str(ref), _now()))
    c.execute("UPDATE library_meta SET %s, updated_at=? WHERE kind=? AND ref=?" % ", ".join("%s=?" % k for k in vals),
              list(vals.values()) + [_now(), kind, str(ref)])
    c.commit()
    return meta_of(kind, [ref])[str(ref)]


def record_use(kind, ref, uid=None):
    """One RECALL of an element: counter + date, kept by the orchestrator (UI, macro or control surface alike), and
    the same for `uid` when a user made it (a macro has none: global counter only).
    Never raises: a counter must not fail a recall."""
    try:
        check_kind(kind)
        c = _db()
        now = _now()
        c.execute("INSERT OR IGNORE INTO library_meta (kind, ref, updated_at) VALUES (?,?,?)", (kind, str(ref), now))
        c.execute("UPDATE library_meta SET use_count = use_count + 1, last_used_at=? WHERE kind=? AND ref=?",
                  (now, kind, str(ref)))
        if uid is not None:
            c.execute("INSERT OR IGNORE INTO library_user_use (kind, ref, user_id) VALUES (?,?,?)", (kind, str(ref), int(uid)))
            c.execute("UPDATE library_user_use SET use_count = use_count + 1, last_used_at=? WHERE kind=? AND ref=? AND user_id=?",
                      (now, kind, str(ref), int(uid)))
        c.commit()
        return True
    except Exception:
        import logging
        logging.getLogger(__name__).exception("library: use of %s %s not counted", kind, ref)
        return False


def set_favorite(kind, ref, uid, on):
    check_kind(kind)
    if uid is None:
        raise LibraryError("login_required", 401)
    c = _db()
    if on:
        c.execute("INSERT OR IGNORE INTO library_favorites (kind, ref, user_id, at) VALUES (?,?,?,?)",
                  (kind, str(ref), int(uid), _now()))
    else:
        c.execute("DELETE FROM library_favorites WHERE kind=? AND ref=? AND user_id=?", (kind, str(ref), int(uid)))
    c.commit()
    return bool(on)


def forget(kind, ref):
    """The element is gone: its classification, stars and shares go with it."""
    c = _db()
    for t in ("library_meta", "library_favorites", "library_shares", "library_user_use"):
        c.execute("DELETE FROM %s WHERE kind=? AND ref=?" % t, (kind, str(ref)))
    c.commit()


def meta_of(kind, refs, uid=None):
    """{ref: {folder, tags, use_count, last_used_at, favorite, my_use_count, my_last_used_at}} for the given refs
    (absent rows → defaults; favorite and my_* are those of `uid`)."""
    refs = [str(r) for r in refs]
    out = {r: {"folder": None, "tags": [], "use_count": 0, "last_used_at": None, "favorite": False,
               "my_use_count": 0, "my_last_used_at": None} for r in refs}
    if not refs:
        return out
    c = _db()
    for i in range(0, len(refs), 500):
        part = refs[i:i + 500]
        q = ",".join("?" * len(part))
        for r in c.execute("SELECT * FROM library_meta WHERE kind=? AND ref IN (%s)" % q, [kind] + part):
            try:
                tags = json.loads(r["tags"] or "[]")
            except ValueError:
                tags = []
            out[r["ref"]].update(folder=r["folder"], tags=tags if isinstance(tags, list) else [],
                                 use_count=r["use_count"] or 0, last_used_at=r["last_used_at"])
        if uid is not None:
            for r in c.execute("SELECT ref FROM library_favorites WHERE kind=? AND user_id=? AND ref IN (%s)" % q,
                               [kind, int(uid)] + part):
                out[r["ref"]]["favorite"] = True
            for r in c.execute("SELECT ref, use_count, last_used_at FROM library_user_use WHERE kind=? AND user_id=? AND ref IN (%s)" % q,
                               [kind, int(uid)] + part):
                out[r["ref"]].update(my_use_count=r["use_count"] or 0, my_last_used_at=r["last_used_at"])
    return out


# ── targeted shares ──────────────────────────────────────────────────────────────────
def _shareable(kind):
    check_kind(kind)
    if kind not in SHAREABLE:
        raise LibraryError("not_shareable", kind=kind)


def share(kind, ref, subject_kind, subject_id, by=None, must_exist=True):
    """`must_exist` False: a MIGRATION keeps a share with a user / group deleted since (dropping it would widen the
    audience of what was restricted to them)."""
    _shareable(kind)
    if subject_kind not in ("user", "group"):
        raise LibraryError("bad_subject")
    try:
        sid = int(subject_id)
    except (TypeError, ValueError):
        raise LibraryError("bad_subject")
    c = _db()
    if not must_exist:
        pass
    elif subject_kind == "user":
        if not c.execute("SELECT 1 FROM users WHERE id=?", (sid,)).fetchone():
            raise LibraryError("unknown_subject", 404, subject_kind=subject_kind, subject_id=sid)
    else:
        from app import user_groups
        if not user_groups.get_group(sid):
            raise LibraryError("unknown_subject", 404, subject_kind=subject_kind, subject_id=sid)
    c.execute("INSERT OR IGNORE INTO library_shares (kind, ref, subject_kind, subject_id, by_id, at) VALUES (?,?,?,?,?,?)",
              (kind, str(ref), subject_kind, sid, by, _now()))
    c.commit()


def unshare(kind, ref, subject_kind=None, subject_id=None):
    """Removes one targeted share, or all of them (no subject)."""
    _shareable(kind)
    c = _db()
    if subject_kind is None:
        n = c.execute("DELETE FROM library_shares WHERE kind=? AND ref=?", (kind, str(ref))).rowcount
    else:
        n = c.execute("DELETE FROM library_shares WHERE kind=? AND ref=? AND subject_kind=? AND subject_id=?",
                      (kind, str(ref), subject_kind, int(subject_id))).rowcount
    c.commit()
    return n


def shares_of(kind, ref):
    """[{subject_kind, subject_id, label}] — a label from the user / group tables (a deleted one is skipped)."""
    from app import user_groups
    c = _db()
    out = []
    for r in c.execute("SELECT * FROM library_shares WHERE kind=? AND ref=? ORDER BY subject_kind, subject_id",
                       (kind, str(ref))):
        if r["subject_kind"] == "user":
            u = c.execute("SELECT id, username, prenom, nom FROM users WHERE id=?", (r["subject_id"],)).fetchone()
            if u:
                out.append({"subject_kind": "user", "subject_id": u["id"], "label": user_groups.display_name(dict(u))})
        else:
            g = user_groups.group_names([r["subject_id"]]).get(r["subject_id"])
            if g:
                out.append({"subject_kind": "group", "subject_id": r["subject_id"], "label": g})
    return out


def refs_with_shares(kind, prefix):
    """Refs of `kind` starting with `prefix` that carry at least one targeted share."""
    c = _db()
    return {r["ref"] for r in c.execute("SELECT DISTINCT ref FROM library_shares WHERE kind=? AND substr(ref, 1, ?)=?",
                                        (kind, len(prefix), prefix))}


def shared_with(kind, uid):
    """Refs shared with `uid`, directly or through one of their groups."""
    if uid is None:
        return set()
    from app import user_groups
    gids = sorted(user_groups.groups_of_user(uid))
    c = _db()
    q = "SELECT ref FROM library_shares WHERE kind=? AND ((subject_kind='user' AND subject_id=?)"
    args = [kind, int(uid)]
    if gids:
        q += " OR (subject_kind='group' AND subject_id IN (%s))" % ",".join("?" * len(gids))
        args += gids
    return {r["ref"] for r in c.execute(q + ")", args)}


# ── lists of every kind, in ONE shape ───────────────────────────────────────────────
def decorate(kind, items, uid):
    """Joins the classification into items carrying a `ref`."""
    m = meta_of(kind, [x["ref"] for x in items], uid)
    for x in items:
        x.update(m[str(x["ref"])])
    return items


def _date(x):
    return x.get("updated_at") or x.get("created_at") or ""


def sort_items(items, sort="name", desc=None):
    """Favourites first, always; then by `sort`. Default directions: name / author ascending, the others newest or
    most used first; `desc` reverses that choice explicitly."""
    if sort not in SORTS:
        raise LibraryError("bad_sort", sorts=list(SORTS))
    name = lambda x: (str(x.get("name") or "").lower(), str(x.get("ref")))
    if sort == "name":
        key, rev = name, False
    elif sort == "author":
        key, rev = (lambda x: (str((x.get("author") or {}).get("name") or "").lower(),) + name(x)), False
    elif sort == "date":
        key, rev = (lambda x: (_date(x),) + name(x)), True
    elif sort == "last_used":
        key, rev = (lambda x: (x.get("last_used_at") or "",) + name(x)), True
    else:
        key, rev = (lambda x: (x.get("use_count") or 0,) + name(x)), True
    if desc is not None:
        rev = bool(desc)
    out = sorted(items, key=key, reverse=rev)
    return [x for x in out if x.get("favorite")] + [x for x in out if not x.get("favorite")]


def filter_items(items, q=None, tag=None, folder=None, favorites=False, origin=None):
    q = (q or "").strip().lower()
    out = []
    for x in items:
        if favorites and not x.get("favorite"):
            continue
        if origin and x.get("origin") != origin:
            continue
        if tag and tag.lower() not in [t.lower() for t in x.get("tags") or []]:
            continue
        if folder is not None and folder != "*" and (x.get("folder") or "") != folder:
            continue
        if q and q not in " ".join([str(x.get("name") or ""), str(x.get("folder") or ""), " ".join(x.get("tags") or []),
                                    str((x.get("author") or {}).get("name") or ""),
                                    str(x.get("key_label") or "")]).lower():
            continue
        out.append(x)
    return out


def compact(items, n=8):
    """The compact row of a tool: MY favourites first, then MY most recent recalls (items decorated for that user:
    `my_last_used_at`, never the global `last_used_at` of everybody), `n` at most."""
    fav = sorted([x for x in items if x.get("favorite")], key=lambda x: str(x.get("name") or "").lower())
    used = sorted([x for x in items if not x.get("favorite") and x.get("my_last_used_at")],
                  key=lambda x: x["my_last_used_at"], reverse=True)
    return (fav + used)[:n]


def folders_tags(items):
    folders = sorted({x["folder"] for x in items if x.get("folder")}, key=str.lower)
    tags = {}
    for x in items:
        for t in x.get("tags") or []:
            tags.setdefault(t.lower(), t)
    return folders, sorted(tags.values(), key=str.lower)


# ── the five libraries, read where they live ────────────────────────────────────────
def _instance(vmid):
    c = database.db_get_container(vmid) or {}
    return c.get("instance_uuid") or "vmid:%s" % vmid


def scene_ref(vmid, sid):
    return "%s/%s" % (_instance(vmid), sid)


def owned_ref(scope, which, uid, iid):
    return "%s/%s/%s" % (scope, "shared" if which == "shared" else "u%s" % uid, iid)


def _tool_items(uid, perms):
    from . import console_tools as ct
    can_build = "console.build" in perms
    out = []
    for e in ct.list_all(uid):
        mine = e["which"] == "mine"
        out.append(dict(e, ref=str(e["id"]), origin=e["which"], key_label=ct.key_label(e["key"]),
                        can_edit=mine or (e["which"] == "shared" and can_build),
                        can_share=mine, can_share_all=mine and can_build,
                        can_unshare_all=e["which"] == "shared" and can_build))
    return out


def _show_items(type_, perms, kind="show"):
    from app import plugin_shows as ps
    try:
        sp = ps.type_spec(type_)
    except ps.ShowError:
        return []
    can = sp["permission"] in perms
    return [{"ref": str(s["id"]), "id": s["id"], "name": s["name"], "origin": "installation",
             "author": {"id": s.get("author_id"), "name": s.get("author") or ""}, "created_at": s.get("created_at"),
             "updated_at": s.get("updated_at"), "summary": s.get("summary") or {}, "can_edit": can}
            for s in ps.list_shows(type_, kind=kind)]


def _scene_items(vmid, manifest, perms):
    from app import plugin_zones
    z = plugin_zones.spec(manifest) or {}
    doc = plugin_zones.load_doc(vmid, z.get("param") or "console")
    inst = _instance(vmid)
    out = []
    for s in doc.get("scenes") or []:
        if not isinstance(s, dict) or not s.get("id"):
            continue
        out.append({"ref": "%s/%s" % (inst, s["id"]), "id": s["id"], "number": s.get("number"),
                    "name": s.get("name") or "", "origin": "console", "author": None, "created_at": None,
                    "updated_at": None, "can_edit": "plugins.operate" in perms})
    return out


def _owned_items(kind, vmid, uid, perms):
    from app import plugin_zones
    from . import console_layouts as cl
    scope = plugin_zones.scope_of(vmid)
    get = database.db_get_setting
    can_build = "console.build" in perms
    v = cl.read_arrangements(scope, uid, get, all_shared=can_build) if kind == "arrangement" else cl.read(scope, uid, get)
    out = []
    for which in ("mine", "shared"):
        for a in v.get(which) or []:
            if not isinstance(a, dict) or not a.get("id"):
                continue
            out.append({"ref": owned_ref(scope, which, uid, a["id"]), "id": a["id"], "name": a.get("name") or a["id"],
                        "origin": which, "author": None, "created_at": None, "updated_at": None,
                        "for_user": a.get("for_user"), "can_edit": which == "mine" or can_build})
    for a in v.get("with_me") or []:              # personal arrangements of others shared with me: read only
        out.append({"ref": owned_ref(scope, "mine", a["author"]["id"], a["id"]), "id": a["id"],
                    "name": a.get("name") or a["id"], "origin": "shared_with_me", "author": a["author"],
                    "created_at": None, "updated_at": None, "for_user": None, "can_edit": False})
    return out


def items(kind, vmid, manifest, uid, perms):
    """Every element of `kind` this user sees on console `vmid`, decorated with the classification."""
    check_kind(kind)
    perms = set(perms or ())
    if kind == "tool_memory":
        lst = _tool_items(uid, perms)
    elif kind in ("show", "template"):
        lst = _show_items((manifest or {}).get("type"), perms, kind)
    elif kind == "scene":
        lst = _scene_items(vmid, manifest, perms)
    else:
        lst = _owned_items(kind, vmid, uid, perms)
    decorate(kind, lst, uid)
    if kind in SHAREABLE:
        for x in lst:
            if x.get("can_share"):
                x["shares"] = shares_of(kind, x["ref"])
    return lst


def find(kind, vmid, manifest, uid, perms, ref):
    x = next((i for i in items(kind, vmid, manifest, uid, perms) if i["ref"] == str(ref)), None)
    if x is None:
        raise LibraryError("not_found", 404, ref=ref)
    return x


# ── usage hook for recalls that happen INSIDE the container (scenes) ─────────────────
def usage_spec(manifest):
    """`control.library.usage`: {endpoint: {kind, id_field}} — a successful POST on one of them is a recall of the
    element whose id the container answers in `id_field` (scene recall / next / previous)."""
    u = (((manifest or {}).get("control") or {}).get("library") or {}).get("usage")
    return u if isinstance(u, dict) else {}


def after_post(vmid, manifest, endpoint, status, text):
    """Called after every POST relayed to a plugin (proxy AND macros). Never raises."""
    try:
        u = usage_spec(manifest).get(endpoint)
        if not isinstance(u, dict) or not 200 <= int(status or 0) < 300 or u.get("kind") != "scene":
            return False
        j = json.loads(text) if isinstance(text, (str, bytes)) else (text or {})
        sid = j.get(u.get("id_field") or "id") if isinstance(j, dict) else None
        if not sid:
            return False
        return record_use("scene", scene_ref(vmid, sid))
    except Exception:
        import logging
        logging.getLogger(__name__).exception("library: usage after %s (#%s)", endpoint, vmid)
        return False
