# SPDX-License-Identifier: GPL-3.0-or-later
"""TOOL MEMORIES and the operator's CLIPBOARD for the audio console (docs/chantiers/CONSOLE_MEMOIRES.md, lot 2,
2026-10-17).

A tool is one processing element of a strip or bus chain (filter, eq4, comp, gate, duck, limiter, delay, gain, trim,
third-party plugin). The CONSOLE captures one and applies one (`GET /tools/capture`, `POST /tools/apply`, best-effort
rule in plugins/audio_console/src/tools.py); what lives HERE is what must follow the operator across consoles:

  - two LIBRARIES offered at recall: the COMMON one of the installation (every console; writing it needs
    `console.build`, like the shared layouts) and a PERSONAL one per operator (any logged-in operator writes their
    own; it follows them on every console). Reading both = login.
  - the CLIPBOARD, one per operator, server side: copy on one console, paste on another.

Storage: the generic `plugin_store` table (app/database.py), under TYPES that are deliberately NOT a plugin type —
the generic routes `/api/plugins/<type>/store` refuse them (`plugins.is_plugin`), so nobody reaches the common library
around `console.build` or reads someone else's personal one through them:
    type "audio_console:tool_memory:<key>"   scope "shared" | "user:<uid>"   name = memory name   value = {tool, author}
    type "audio_console:clipboard"           scope "user:<uid>"               name "clipboard"     value = {tool, source, at}
`<key>` = the tool type, or "plugin:<uri>": a plugin's memories live WITH the plugin, offered only where it is inserted.

LIBRARIES (2026-10-17, services/audio/console_library.py): favourites per user, tags, folder and recall counter are joined in by
row id (it survives rename, replace and moves between scopes). An owner may share a personal memory with given users
/ groups (« shared with me »: readable and recallable, never edited) or, with `console.build`, move it to the common
library (and back to its author).

Errors are CODES (`ToolMemError.code` + params), translated by the interface, never sentences. The tool's content is
checked for SHAPE only (the console re-checks it against its own catalogue): no plugin code runs here.
"""
import json
import logging
import time

log = logging.getLogger(__name__)

MEM_TYPE = "audio_console:tool_memory:"
CLIP_TYPE = "audio_console:clipboard"
CLIP_NAME = "clipboard"
SHARED = "shared"
WHICH = ("mine", "shared")
NAME_MAX = 60
KEY_MAX = 320
LIBRARY_MAX = 500                       # memories per library and per tool
TOOL_TYPES = ("filter", "eq4", "comp", "gate", "duck", "limiter", "limiter_tp", "delay", "gain", "trim", "plugin")
TOOL_LABELS = {"filter": "Filtre", "eq4": "EQ 4 bandes", "comp": "Compresseur", "gate": "Gate", "duck": "Ducker",
               "limiter": "Limiteur", "limiter_tp": "Limiteur TP", "delay": "Retard", "gain": "Gain", "trim": "Trim"}


class ToolMemError(ValueError):
    """`code` + `params`, and the HTTP status a route answers with."""

    def __init__(self, code, http=400, **params):
        super().__init__(code)
        self.code, self.http, self.params = code, http, params

    def body(self):
        return {"error": self.code, "error_code": self.code, "params": self.params}


# ── shape ────────────────────────────────────────────────────────────────────────────
def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v


def check_tool(tool):
    """Shape of a captured tool (cf. src/tools.py): {type, params} or {type: plugin, uri, values, state?}."""
    if not isinstance(tool, dict) or tool.get("type") not in TOOL_TYPES:
        raise ToolMemError("bad_tool", field="type")
    if tool["type"] == "plugin":
        uri, vals, st = tool.get("uri"), tool.get("values") or {}, tool.get("state")
        if not isinstance(uri, str) or not uri or len(uri) > 300:
            raise ToolMemError("bad_tool", field="uri")
        if not isinstance(vals, dict) or len(vals) > 256 or not all(isinstance(k, str) and len(k) <= 64 and _num(v)
                                                                    for k, v in vals.items()):
            raise ToolMemError("bad_tool", field="values")
        out = {"type": "plugin", "uri": uri, "values": {k: float(v) for k, v in vals.items()}}
        if st not in (None, ""):
            if not isinstance(st, str) or len(st) > 1500000:
                raise ToolMemError("bad_tool", field="state")
            out["state"] = st
        return out
    ps = tool.get("params")
    if not isinstance(ps, dict) or len(ps) > 64 or not all(
            isinstance(k, str) and len(k) <= 64 and (isinstance(v, (str, bool)) or _num(v)) for k, v in ps.items()):
        raise ToolMemError("bad_tool", field="params")
    return {"type": tool["type"], "params": dict(ps)}


def tool_key(tool):
    return ("plugin:" + tool["uri"]) if tool.get("type") == "plugin" else tool.get("type")


def check_key(key):
    if not isinstance(key, str) or not key or len(key) > KEY_MAX:
        raise ToolMemError("bad_key")
    if key.startswith("plugin:"):
        if len(key) <= len("plugin:"):
            raise ToolMemError("bad_key")
    elif key not in TOOL_TYPES or key == "plugin":
        raise ToolMemError("bad_key")
    return key


def check_name(name):
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > NAME_MAX:
        raise ToolMemError("bad_name", max_len=NAME_MAX)
    return name.strip()


def key_label(key):
    if key.startswith("plugin:"):
        uri = key[len("plugin:"):]
        return uri.rstrip("/#").rsplit("/", 1)[-1].rsplit("#", 1)[-1] or uri
    return TOOL_LABELS.get(key, key)


# ── storage ──────────────────────────────────────────────────────────────────────────
def _db():
    from app import database
    return database


def _scope(which, uid):
    if which == "shared":
        return SHARED
    if which == "mine":
        if uid is None:
            raise ToolMemError("login_required", 401)
        return "user:%s" % int(uid)
    raise ToolMemError("bad_which")


def _entry(row, key, scope, uid, with_tool=False):
    v = row.get("value") if isinstance(row.get("value"), dict) else {}
    e = {"id": row["id"], "name": row["name"], "key": key, "which": "shared" if scope == SHARED else "mine",
         "author": v.get("author") or {}, "created_at": row.get("created_at"), "updated_at": row.get("updated_at"),
         "tool_type": (v.get("tool") or {}).get("type")}
    if with_tool:
        e["tool"] = v.get("tool")
    return e


def _lib():
    from . import console_library
    return console_library


def _shared_with_rows(uid, key=None):
    """plugin_store rows of OTHER operators' personal memories shared with `uid` (directly or by a group)."""
    out = []
    for ref in sorted(_lib().shared_with("tool_memory", uid), key=lambda x: int(x) if x.isdigit() else 0):
        r = _db().plugin_store_get(int(ref)) if ref.isdigit() else None
        if not r or not str(r.get("type") or "").startswith(MEM_TYPE) or r["scope"] in (SHARED, "user:%s" % uid):
            continue                       # gone, back in the common library, or my own: not « shared with me »
        if key is not None and r["type"] != MEM_TYPE + key:
            continue
        out.append(r)
    return out


def list_memories(key, uid):
    """{shared, mine, shared_with_me, compact} for tool `key` — without the tool content (a list is for choosing).
    Each entry carries its classification (favourite of `uid`, tags, folder, uses); favourites come first, and
    `compact` = the compact row of the tool (favourites, then the last used, 8 at most)."""
    key = check_key(key)
    db = _db()
    lib = _lib()
    out = {}
    for which in WHICH:
        if which == "mine" and uid is None:
            out[which] = []
            continue
        sc = _scope(which, uid)
        out[which] = [_entry(r, key, sc, uid) for r in db.plugin_store_list(MEM_TYPE + key, sc)]
    out["shared_with_me"] = [dict(_entry(r, key, r["scope"], uid), which="shared_with_me")
                             for r in _shared_with_rows(uid, key)]
    every = []
    for which in WHICH + ("shared_with_me",):
        for e in out[which]:
            e["ref"] = str(e["id"])
        lib.decorate("tool_memory", out[which], uid)
        out[which] = lib.sort_items(out[which], "name")
        every += out[which]
    out["compact"] = [{k: e.get(k) for k in ("id", "name", "which", "favorite", "last_used_at", "use_count",
                                                 "my_last_used_at", "my_use_count")}
                      for e in lib.compact(every)]
    return out


def list_all(uid):
    """Every memory `uid` sees, every tool: the common library, theirs, and the ones shared with them."""
    db = _db()
    rows = [(r, SHARED) for r in db.plugin_store_list_scope(SHARED) if str(r.get("type") or "").startswith(MEM_TYPE)]
    if uid is not None:
        rows += [(r, "user:%s" % int(uid)) for r in db.plugin_store_list_scope("user:%s" % int(uid))
                 if str(r.get("type") or "").startswith(MEM_TYPE)]
    out = [_entry(r, r["type"][len(MEM_TYPE):], sc, uid) for r, sc in rows]
    out += [dict(_entry(r, r["type"][len(MEM_TYPE):], r["scope"], uid), which="shared_with_me")
            for r in _shared_with_rows(uid)]
    return out


def _find(mid):
    r = _db().plugin_store_get(int(mid))
    if not r or not str(r.get("type") or "").startswith(MEM_TYPE):
        raise ToolMemError("memory_not_found", 404, id=mid)
    return r, r["type"][len(MEM_TYPE):]


def _visible(r, uid):
    if r["scope"] == SHARED or (uid is not None and r["scope"] == "user:%s" % uid):
        return True
    return uid is not None and str(r["id"]) in _lib().shared_with("tool_memory", uid)


def get_memory(mid, uid):
    """A memory WITH its tool, if visible to `uid` (the common library, their own, or one shared with them by its
    owner); memory_not_found otherwise."""
    r, key = _find(mid)
    if not _visible(r, uid):
        raise ToolMemError("memory_not_found", 404, id=mid)
    e = _entry(r, key, r["scope"], uid, with_tool=True)
    if r["scope"] not in (SHARED, "user:%s" % uid):
        e["which"] = "shared_with_me"
    return e


def _may_write(scope, uid, can_share):
    if scope == SHARED:
        if not can_share:
            raise ToolMemError("forbidden", 403, missing_permission="console.build")
    elif scope != "user:%s" % uid:
        raise ToolMemError("forbidden", 403)


def save_memory(tool, which, uid, author, name, replace=False, can_share=False):
    """Stores `tool` under `name` in `which` library. A name already taken for THIS tool in THIS library: refused
    (`name_taken`, with the id) unless `replace`. Returns the entry."""
    tool = check_tool(tool)
    key = check_key(tool_key(tool))
    name = check_name(name)
    sc = _scope(which, uid)
    _may_write(sc, uid, can_share)
    db = _db()
    rows = db.plugin_store_list(MEM_TYPE + key, sc)
    same = next((r for r in rows if r["name"] == name), None)
    val = {"tool": tool, "author": {"id": uid, "name": str(author or "")[:80]}}
    if same is not None:
        if not replace:
            raise ToolMemError("name_taken", 409, id=same["id"], name=name)
        db.plugin_store_update(same["id"], value=val)
        mid = same["id"]
    else:
        if len(rows) >= LIBRARY_MAX:
            raise ToolMemError("library_full", 409, max=LIBRARY_MAX)
        mid = db.plugin_store_create(MEM_TYPE + key, sc, name, val)
    return get_memory(mid, uid)


def rename_memory(mid, uid, name, can_share=False):
    r, key = _find(mid)
    _may_write(r["scope"], uid, can_share)
    name = check_name(name)
    other = next((x for x in _db().plugin_store_list(r["type"], r["scope"]) if x["name"] == name and x["id"] != r["id"]), None)
    if other is not None:
        raise ToolMemError("name_taken", 409, id=other["id"], name=name)
    _db().plugin_store_update(r["id"], name=name)
    return get_memory(mid, uid)


def delete_memory(mid, uid, can_share=False):
    r, _key = _find(mid)
    _may_write(r["scope"], uid, can_share)
    done = _db().plugin_store_delete(r["id"])
    if done:
        _lib().forget("tool_memory", r["id"])
    return done


# ── sharing (docs/chantiers/CONSOLE_MEMOIRES.md, « Bibliothèques ») ─────────────────────────
def _set_scope(mid, scope):
    """Moves a memory between libraries KEEPING its row id (classification, stars and counters follow it).
    plugin_store_update has no scope argument: the one statement is written here."""
    c = _db().get_db()
    c.execute("UPDATE plugin_store SET scope=?, updated_at=? WHERE id=?",
              (scope, time.strftime("%Y-%m-%dT%H:%M:%S"), int(mid)))
    c.commit()


def _name_free(type_, scope, name, mid):
    other = next((x for x in _db().plugin_store_list(type_, scope) if x["name"] == name and x["id"] != mid), None)
    if other is not None:
        raise ToolMemError("name_taken", 409, id=other["id"], name=name)


def share_all(mid, uid, can_share=False):
    """My personal memory goes to the COMMON library (console.build): every operator sees it. Its targeted shares
    become pointless and are dropped. The author stays."""
    r, _key = _find(mid)
    if r["scope"] == SHARED:
        raise ToolMemError("already_common", 409)
    if r["scope"] != "user:%s" % uid:
        raise ToolMemError("forbidden", 403)
    if not can_share:
        raise ToolMemError("forbidden", 403, missing_permission="console.build")
    _name_free(r["type"], SHARED, r["name"], r["id"])
    _set_scope(r["id"], SHARED)
    _lib().unshare("tool_memory", r["id"])
    return get_memory(mid, uid)


def unshare_all(mid, uid, can_share=False):
    """A common memory goes back to its AUTHOR's personal library (console.build)."""
    r, _key = _find(mid)
    if r["scope"] != SHARED:
        raise ToolMemError("not_common", 409)
    if not can_share:
        raise ToolMemError("forbidden", 403, missing_permission="console.build")
    author = ((r.get("value") or {}).get("author") or {}).get("id")
    if not isinstance(author, int) or isinstance(author, bool):
        raise ToolMemError("no_author", 409)
    _name_free(r["type"], "user:%s" % author, r["name"], r["id"])
    _set_scope(r["id"], "user:%s" % author)
    return {"id": r["id"], "author": author}


def share_to(mid, uid, users=(), groups=()):
    """The OWNER shares a personal memory with given users / groups (they see it in « shared with me », read and
    recall it, never edit it). A common memory is already everyone's."""
    r, _key = _find(mid)
    if r["scope"] == SHARED:
        raise ToolMemError("already_common", 409)
    if r["scope"] != "user:%s" % uid:
        raise ToolMemError("forbidden", 403)
    lib = _lib()
    try:
        for u in users or ():
            if str(u) != str(uid):
                lib.share("tool_memory", r["id"], "user", u, by=uid)
        for g in groups or ():
            lib.share("tool_memory", r["id"], "group", g, by=uid)
    except lib.LibraryError as e:
        raise ToolMemError(e.code, e.http, **e.params)
    return lib.shares_of("tool_memory", r["id"])


def unshare_to(mid, uid, subject_kind=None, subject_id=None, can_share=False):
    """Withdraws a targeted share (or all of them, without a subject): the owner, or console.build."""
    r, _key = _find(mid)
    if r["scope"] != "user:%s" % uid and not can_share:
        raise ToolMemError("forbidden", 403)
    if subject_kind is not None and subject_kind not in ("user", "group"):
        raise ToolMemError("bad_subject")
    lib = _lib()
    try:
        lib.unshare("tool_memory", r["id"], subject_kind, subject_id)
    except (TypeError, ValueError):
        raise ToolMemError("bad_subject")
    return lib.shares_of("tool_memory", r["id"])


# ── export / import (a JSON file, one library) ───────────────────────────────────────────
EXCHANGE_FORMAT = "bobistudio.console-tool-memories"
EXCHANGE_VERSION = 1


def export_library(which, uid):
    """{format, version, memories:[{name, key, tool, author, folder, tags}]} — the classification travels (folder,
    tags), never the per-user stars nor the counters."""
    sc = _scope(which, uid)
    rows = [r for r in _db().plugin_store_list_scope(sc) if str(r.get("type") or "").startswith(MEM_TYPE)]
    meta = _lib().meta_of("tool_memory", [r["id"] for r in rows])
    mems = []
    for r in rows:
        v = r.get("value") if isinstance(r.get("value"), dict) else {}
        m = meta[str(r["id"])]
        mems.append({"name": r["name"], "key": r["type"][len(MEM_TYPE):], "tool": v.get("tool"),
                     "author": (v.get("author") or {}).get("name") or "", "folder": m["folder"], "tags": m["tags"]})
    return {"format": EXCHANGE_FORMAT, "version": EXCHANGE_VERSION, "which": which, "memories": mems}


def import_library(doc, which, uid, author, can_share=False, overwrite=False):
    """Imports an exported file into `which` library. Each memory is checked like a saved one; a name taken is
    skipped (or replaced with `overwrite`). Returns {created, replaced, skipped:[{name, error}]}."""
    if not isinstance(doc, dict) or doc.get("format") != EXCHANGE_FORMAT:
        raise ToolMemError("bad_format")
    if doc.get("version") != EXCHANGE_VERSION:
        raise ToolMemError("bad_format_version", found=doc.get("version"))
    mems = doc.get("memories")
    if not isinstance(mems, list):
        raise ToolMemError("bad_format")
    _may_write(_scope(which, uid), uid, can_share)
    rep = {"created": 0, "replaced": 0, "skipped": []}
    lib = _lib()
    for m in mems[:LIBRARY_MAX]:
        name = m.get("name") if isinstance(m, dict) else None
        try:
            if not isinstance(m, dict):
                raise ToolMemError("bad_tool", field="memory")
            try:
                mem = save_memory(m.get("tool"), which, uid, author, name, can_share=can_share)
                rep["created"] += 1
            except ToolMemError as e:
                if e.code != "name_taken" or not overwrite:
                    raise
                mem = save_memory(m.get("tool"), which, uid, author, name, replace=True, can_share=can_share)
                rep["replaced"] += 1
            try:
                lib.set_meta("tool_memory", mem["id"], folder=m.get("folder"), tags=m.get("tags") or [])
            except lib.LibraryError:
                pass                       # a bad classification never refuses the memory itself
        except ToolMemError as e:
            rep["skipped"].append({"name": str(name or "")[:NAME_MAX], "error": e.code})
    return rep


def shared_options():
    """Macro options (`options_from: "tool_memories"`): the COMMON library, every tool. A macro runs with nobody at
    the desk: an operator's personal memories are theirs, not the installation's."""
    rows = [r for r in _db().plugin_store_list_scope(SHARED) if str(r.get("type") or "").startswith(MEM_TYPE)]
    rows.sort(key=lambda r: (key_label(r["type"][len(MEM_TYPE):]).lower(), r["name"].lower()))
    return [{"value": r["id"], "label": "%s · %s" % (key_label(r["type"][len(MEM_TYPE):]), r["name"])} for r in rows]


# ── clipboard ────────────────────────────────────────────────────────────────────────
def set_clipboard(uid, tool, source):
    """The operator's clipboard (one, server side). `source` = {vmid, console, path, label}."""
    if uid is None:
        raise ToolMemError("login_required", 401)
    tool = check_tool(tool)
    src = {k: source.get(k) for k in ("vmid", "console", "path", "label") if isinstance(source, dict) and k in source}
    val = {"tool": tool, "key": tool_key(tool), "source": src, "at": int(time.time())}
    _db().db_plugin_store_set(CLIP_TYPE, CLIP_NAME, val, scope="user:%s" % int(uid))
    return val


def get_clipboard(uid):
    if uid is None:
        return None
    v = _db().db_plugin_store_get(CLIP_TYPE, CLIP_NAME, scope="user:%s" % int(uid))
    if not isinstance(v, dict) or not isinstance(v.get("tool"), dict):
        return None
    return v


def clipboard_public(v):
    """The clipboard without the plugin state (can weigh a megabyte; the UI needs to know it is there)."""
    if not v:
        return None
    t = dict(v["tool"])
    has_state = bool(t.pop("state", None))
    return dict(v, tool=t, has_state=has_state)


# ── applying (container) ─────────────────────────────────────────────────────────────
TIMEOUT_S = 8.0


def _container(vmid, path, body=None, params=None):
    """(status, json) of the console's control API."""
    import requests
    from app import plugin_persist
    url = plugin_persist._url(vmid, path)
    if not url:
        raise ToolMemError("no_address", 503)
    try:
        r = requests.post(url, json=body, timeout=TIMEOUT_S) if body is not None else \
            requests.get(url, params=params, timeout=TIMEOUT_S)
    except Exception as e:
        log.warning("console tools: %s on #%s failed: %s", path, vmid, e)
        raise ToolMemError("unreachable", 502)
    try:
        j = r.json()
    except ValueError:
        j = {}
    return r.status_code, j if isinstance(j, dict) else {}


def capture(vmid, path):
    """Captured tool of element `path` on console `vmid` (live values)."""
    st, j = _container(vmid, "/tools/capture", params={"path": path})
    if st != 200:
        raise ToolMemError(j.get("error") or "capture_failed", st if 400 <= st < 500 else 502, target=path)
    return j


def set_state(doc, path, state):
    """Writes `params.state` of the plugin element at `path` in a document copy; False if it does not resolve."""
    cur = doc
    for p in path.split("."):
        if isinstance(cur, list):
            cur = next((x for x in cur if isinstance(x, dict) and x.get("id") == p), None)
        elif isinstance(cur, dict):
            cur = cur.get(p)
        else:
            return False
        if cur is None:
            return False
    if not isinstance(cur, dict) or not isinstance(cur.get("params"), dict):
        return False
    cur["params"]["state"] = state
    return True


def apply_tool(vmid, manifest, tool, targets, user=None, perms=None, dry_run=False, with_state=False, macro=False):
    """Pastes / recalls `tool` on `targets` (element paths) of console `vmid`, the way a setting goes: through the
    zone filter of the proxy (`control.zones.scoped`, unless `macro`), then `POST /tools/apply`, then the declared
    persistence. A plugin state to load is a STRUCTURE application (console.build, never a macro): done when
    `with_state` and allowed, otherwise reported in `state: {ok: false, error}`. Returns the console's report."""
    from app import plugin_persist, plugin_zones
    tool = check_tool(tool)
    body = {"tool": tool, "targets": list(targets or []), "dry_run": bool(dry_run)}
    if not macro:
        body, _ref, err = plugin_zones.filter_request(vmid, manifest, user or {}, "/tools/apply", body, perms=perms or set())
        if err:
            raise ToolMemError(err[1].get("error") or "forbidden", err[0], **{k: v for k, v in err[1].items() if k != "error"})
    st, rep = _container(vmid, "/tools/apply", body=body)
    if st != 200:
        raise ToolMemError(rep.get("error") or "apply_failed", st if 400 <= st < 500 else 502,
                           **{k: v for k, v in rep.items() if k != "error"})
    if not dry_run:
        try:
            plugin_persist.after_post(vmid, manifest, "/tools/apply", st)
        except Exception:
            log.exception("console tools: persistence after apply (#%s)", vmid)
    want = rep.get("state_targets") or []
    if want and not dry_run:
        rep["state"] = _apply_state(vmid, manifest, tool, want, perms, with_state, macro)
    return rep


def _apply_state(vmid, manifest, tool, paths, perms, with_state, macro):
    """Loads the plugin `state` into the target inserts by a structure application (validate → persist → apply)."""
    from app import plugin_persist
    if macro:
        return {"ok": False, "error": "state_needs_structure", "targets": paths}
    if not with_state:
        return {"ok": False, "error": "state_not_requested", "targets": paths}
    if "console.build" not in (perms or set()):
        return {"ok": False, "error": "forbidden", "missing_permission": "console.build", "targets": paths}
    st, doc = _container(vmid, "/doc", params={})
    if st != 200 or not isinstance(doc.get("version"), int):
        return {"ok": False, "error": "doc_unavailable", "targets": paths}
    done = [p for p in paths if set_state(doc, p, tool.get("state") or "")]
    if not done:
        return {"ok": False, "error": "unknown_target", "targets": paths}
    r = plugin_persist.structure_apply(vmid, manifest, "/structure/apply", {"doc": doc, "base_version": doc["version"]})
    if r is None:
        return {"ok": False, "error": "no_structure_apply", "targets": paths}
    text, status = r[0], r[1]
    try:
        j = json.loads(text)
    except (TypeError, ValueError):
        j = {}
    if status != 200:
        return {"ok": False, "error": j.get("error") or "structure_refused", "status": status, "targets": done,
                "latency_jump": j.get("latency_jump")}
    return {"ok": True, "targets": done, "version": j.get("version")}


def run_macro_action(vmid, manifest, act, params, variables=None):
    """Plugin action `core: "tool_memory"` (app/macros.exec_action): recall a memory of the COMMON library on one
    tool. With nobody to confirm, a memory of ANOTHER shape is refused (`shape_mismatch`) instead of pasted « at
    best »; a plugin state is never loaded (structure) and fails the step after the values went in. RuntimeError."""
    from app.macros import _tmpl
    variables = variables or {}
    p = params or {}
    target = str(_tmpl(p.get("target"), variables) or "")
    raw = _tmpl(p.get("memory"), variables)
    try:
        mid = int(float(raw))
    except (TypeError, ValueError):
        raise RuntimeError("tool_memory: bad memory %r" % (raw,))
    try:
        r, _key = _find(mid)
        if r["scope"] != SHARED:
            raise ToolMemError("memory_not_found", 404, id=mid)
        tool = (r.get("value") or {}).get("tool")
        if not target:
            raise ToolMemError("bad_targets")
        dry = apply_tool(vmid, manifest, tool, [target], dry_run=True, macro=True)
        t0 = (dry.get("targets") or [{}])[0]
        if t0.get("error"):
            raise ToolMemError(t0["error"])
        if not t0.get("same"):
            raise ToolMemError("shape_mismatch")
        rep = apply_tool(vmid, manifest, tool, [target], macro=True)
    except ToolMemError as e:
        raise RuntimeError("tool_memory: %s %s" % (e.code, json.dumps(e.params, ensure_ascii=False)))
    _lib().record_use("tool_memory", mid)       # a recall by a macro counts like one from the desk (no user: global only)
    if (rep.get("state") or {}).get("error"):
        raise RuntimeError("tool_memory: %s (values applied)" % rep["state"]["error"])
    return True
