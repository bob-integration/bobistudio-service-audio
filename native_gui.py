# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""NATIVE interfaces of a console's LV2 plugins (decided by the operator on 2026-10-18), orchestrator side.

The interfaces are shown by a `plugin_gui` container — a separate plugin, so that the display stack (Xvfb, x11vnc,
suil) never enters the console nor bobi-compute. That container's own control port refuses nothing on its own: the
orchestrator is the door, and EVERYTHING goes through the routes of services/audio/api/native_gui_api.py, under the
CONSOLE's vmid, with the user's session:

    GET  /api/containers/<console>/native-gui              is a plugin_gui reachable, which plugins it can show
    POST /api/containers/<console>/native-gui/open         {path} -> {sid, w, h, name, replaced}
    POST /api/containers/<console>/native-gui/heartbeat    {sid}
    POST /api/containers/<console>/native-gui/close        {sid}
    GET  /api/containers/<console>/native-gui/view?sid=    the picture (relayed stream, app/plugin_streams.relay_get)
    POST /api/containers/<console>/native-gui/input?sid=   pointer / keyboard (relay_post)

Rights: login, project access to the CONSOLE (viewer to see the button, operator for the rest) and
`plugins.operate` — the same right as setting the values in the plugin's fiche. A zone-restricted user may open
only an element he may set (the console's zones, app/plugin_zones.py, asked about the element's /set path).
The orchestrator — never the browser — sets the console key and IP sent to the container; a session id is only
honoured for the console it was opened on.

ONE native interface per console: the container enforces it among its sessions; here, a console whose previous
interface lives on ANOTHER plugin_gui container is closed there first.

THE BINDING sid -> (console, container, user) SURVIVES A CONTROLLER CHANGE (2026-10-18). Two layers, both needed:
  1. the table `native_gui_sessions` in the controller's database (memory is only a cache in front of it): an
     orchestrator restart loses nothing, and a standby promoted with a FRESH replica knows the open sessions;
  2. but the HA replica is a snapshot every `ha_replicate_interval_min` minutes (HA.md): a session opened since the
     last one is unknown to the promoted standby. So a sid this controller does not know is asked to the
     plugin_gui containers (POST /lookup {sid, console}), which hold their sessions: the binding is rebuilt, ONLY
     for the console the route checked the rights on, and ONLY when the user asking is the one who opened it (the
     container keeps the opener's name). An unknown sid is remembered as unknown for a few seconds (no storm of
     lookups from a stale tab).
A container that restarted has lost its sessions: nothing to rebuild, the panel reads 410 as before.
Limit, not fixed here: the container stops an interface 15 s after its last heartbeat. A switchover longer than
that (the HA failover is manual) ends the interface anyway — the binding survives, the session does not.

The table also gives the operations journal its AUTHOR: each session has a non-secret `tag` (the sid is a
secret: whoever holds it, with the console key, drives the interface), sent to the container at /open, which
passes it to the console with every set (/set, /plugins/atoms). The console publishes one event per gesture
(code native_set, params.gui = tag) and app/ops_journal.py asks `author(console, tag)` who opened that session.

The sets made in the native interface go from the container to the console's /set directly (container to
container on the cluster network), like the console's own control traffic. The plugin's LV2 messages (atoms:
meters, curves, patch:Set) take the same direct path, the console's POST /plugins/atoms
(plugins/audio_console/src/atom_wire.py, 2026-10-18).
"""
import json
import logging
import re
import secrets
import threading
import time

log = logging.getLogger("bobistudio.native_gui")

GUI_TYPE = "plugin_gui"
PATH_RE = re.compile(r"^(strips|buses)\.[A-Za-z0-9_-]{1,64}\.chain\.[A-Za-z0-9_-]{1,64}$")
SID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
CATALOG_TTL_S = 30.0
VIEW = {"path": "/view", "method": "GET", "perm": "operate", "content_type": "application/octet-stream"}
INPUT = {"path": "/input", "method": "POST", "perm": "operate", "max_bytes": 8192}

TAG_RE = re.compile(r"^[0-9a-f]{12}$")
UNKNOWN_TTL_S = 10.0            # an unknown sid is not looked up again before that (stale tab, forged sid)
UNKNOWN_MAX = 1024
KEEP_CLOSED_S = 2 * 86400       # closed bindings kept that long: the journal attributes late events (gesture
                                # closed after the panel, events re-read 24 h back by a newly active controller)
PURGE_EVERY_S = 3600.0

_lock = threading.Lock()
_sessions = {}          # CACHE of the table: sid -> (console vmid, gui vmid)
_by_console = {}        # CACHE: console vmid -> sid
_unknown = {}           # sid -> monotonic time it was found nowhere
_catalog = {}           # gui vmid -> (time, {uri: {...}})


class DbStore:
    """The bindings, in the controller's database (replicated with it in HA). Every method swallows nothing: the
    callers decide (an open whose binding cannot be written is still served from memory, and logged)."""

    def __init__(self):
        self._ready = set()
        self._purged = 0.0

    def _db(self):
        from app.database import get_db, DB_PATH
        db = get_db()
        if DB_PATH not in self._ready:
            db.execute("""CREATE TABLE IF NOT EXISTS native_gui_sessions (
                sid TEXT PRIMARY KEY,            -- secret of the session (with the console key, drives the interface)
                tag TEXT NOT NULL,               -- NOT secret: carried by the console's journal events
                console_vmid INTEGER NOT NULL,
                gui_vmid INTEGER NOT NULL,
                user_id INTEGER,
                username TEXT,
                element_path TEXT,
                uri TEXT,
                opened_at REAL NOT NULL,         -- unix time
                closed_at REAL,                  -- NULL while open
                closed_reason TEXT,
                rebuilt INTEGER DEFAULT 0        -- 1: rebuilt from the container (/lookup), not written at /open
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS ix_native_gui_tag ON native_gui_sessions(tag)")
            db.execute("CREATE INDEX IF NOT EXISTS ix_native_gui_console ON native_gui_sessions(console_vmid, closed_at)")
            db.commit()
            self._ready.add(DB_PATH)
        return db

    def put(self, sid, tag, console, gui, user_id, username, path, uri, rebuilt=False, now=None):
        now = time.time() if now is None else now
        db = self._db()
        db.execute("INSERT OR REPLACE INTO native_gui_sessions (sid, tag, console_vmid, gui_vmid, user_id, username, "
                   "element_path, uri, opened_at, closed_at, closed_reason, rebuilt) VALUES (?,?,?,?,?,?,?,?,?,NULL,NULL,?)",
                   (sid, tag, int(console), int(gui), user_id, username, path, uri, now, 1 if rebuilt else 0))
        db.commit()
        if now - self._purged > PURGE_EVERY_S:
            self._purged = now
            db.execute("DELETE FROM native_gui_sessions WHERE closed_at IS NOT NULL AND closed_at < ?",
                       (now - KEEP_CLOSED_S,))
            db.commit()

    def get(self, sid):
        """Open binding of `sid` as a dict, or None."""
        r = self._db().execute("SELECT * FROM native_gui_sessions WHERE sid = ? AND closed_at IS NULL", (sid,)).fetchone()
        return dict(r) if r else None

    def open_on(self, console):
        r = self._db().execute("SELECT sid FROM native_gui_sessions WHERE console_vmid = ? AND closed_at IS NULL "
                               "ORDER BY opened_at DESC LIMIT 1", (int(console),)).fetchone()
        return r["sid"] if r else None

    def close(self, sid, reason, now=None):
        db = self._db()
        db.execute("UPDATE native_gui_sessions SET closed_at = ?, closed_reason = ? WHERE sid = ? AND closed_at IS NULL",
                   (time.time() if now is None else now, str(reason)[:32], sid))
        db.commit()

    def by_tag(self, console, tag):
        """Binding (open or closed) carrying `tag` on `console`, or None."""
        r = self._db().execute("SELECT * FROM native_gui_sessions WHERE tag = ? AND console_vmid = ? "
                               "ORDER BY opened_at DESC LIMIT 1", (tag, int(console))).fetchone()
        return dict(r) if r else None


_store = DbStore()      # seam (tests/verif_native_gui_ha.py: a fresh database, then a "promoted" one)


# ── seams (replaced by tests/verif_plugin_gui.py) ──────────────────────────────────────────────────
def _containers():
    from app.database import db_get_containers
    return db_get_containers()


def _container(vmid):
    from app.database import db_get_container
    return db_get_container(vmid)


def _ip(vmid):
    from app.addressing import get_container_ip
    return get_container_ip(vmid)


def _manifest(type_):
    from app import plugins
    return plugins.get(type_)


def _http(method, url, body=None, timeout=5.0):
    from app.plugin_streams import _session              # shared keep-alive pool (same as the stream relays)
    try:
        r = _session().request(method, url, json=body, timeout=timeout)
    except Exception as e:                                            # noqa: BLE001
        return 0, {"error": "unreachable", "detail": str(e)[:200]}
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {}


def _zone_refused(console_vmid, manifest, user, path):
    """True when the console's zones forbid this user to set the element (app/plugin_zones.py)."""
    from app import plugin_zones
    from app.auth import ROLES
    probe = {"path": path + ".params.values.x", "value": 0}
    body, refused, err = plugin_zones.filter_request(console_vmid, manifest, user, "/set", probe,
                                                     perms=ROLES.get((user or {}).get("role"), set()))
    return bool(err or refused or body is None)


# ── helpers ────────────────────────────────────────────────────────────────────────────────────────
def _type_of(c):
    dc = (c or {}).get("deploy_config")
    try:
        dc = json.loads(dc) if isinstance(dc, str) else (dc or {})
    except (ValueError, TypeError):
        dc = {}
    return dc.get("type") or (c or {}).get("type")


def is_console(manifest):
    """A plugin whose control API can feed a native interface: per-element port values and /set."""
    ep = set(((manifest or {}).get("control") or {}).get("endpoints") or [])
    return "/plugins/params" in ep and "/set" in ep


def gui_containers(console):
    """Running plugin_gui containers, the console's own node first (shortest path), then by vmid."""
    out = [c for c in _containers() if _type_of(c) == GUI_TYPE and (c.get("status") or "") == "running"]
    nid = (console or {}).get("node_id")
    return sorted(out, key=lambda c: (c.get("node_id") != nid, c.get("vmid") or 0))


def _catalog_of(gui_vmid, ip):
    now = time.monotonic()
    with _lock:
        c = _catalog.get(gui_vmid)
        if c and now - c[0] < CATALOG_TTL_S:
            return c[1]
    st, r = _http("GET", "http://%s:8082/catalog" % ip, timeout=3.0)
    plugins = (r.get("plugins") or {}) if st == 200 and isinstance(r, dict) else None
    if plugins is not None:
        with _lock:
            _catalog[gui_vmid] = (now, plugins)
    return plugins


def _pick(console):
    """(gui container, ip, catalog) of the first reachable plugin_gui, or (None, None, None)."""
    for g in gui_containers(console):
        ip = _ip(g["vmid"])
        if not ip:
            continue
        cat = _catalog_of(g["vmid"], ip)
        if cat is not None:
            return g, ip, cat
    return None, None, None


def _console(vmid):
    """(container, manifest) of a console, or (None, None)."""
    c = _container(vmid)
    m = _manifest(_type_of(c)) if c else None
    return (c, m) if c and is_console(m) else (None, None)


# ── API (each returns (status, body)) ───────────────────────────────────────────────────────────────
def availability(console_vmid, can_operate):
    c, _m = _console(console_vmid)
    if not c:
        return 404, {"available": False, "error": "not_a_console"}
    g, _ip_, cat = _pick(c)
    if not g:
        return 200, {"available": False, "uris": [], "can_open": False}
    return 200, {"available": True, "gui_vmid": g["vmid"], "uris": sorted(cat), "can_open": bool(can_operate)}


def open_session(console_vmid, path, user):
    """`user` = the orchestrator's current user (rights already checked by the route)."""
    if not isinstance(path, str) or not PATH_RE.match(path):
        return 400, {"error": "bad_path"}
    c, m = _console(console_vmid)
    if not c:
        return 404, {"error": "not_a_console"}
    if _zone_refused(console_vmid, m, user, path):
        return 403, {"error": "zone"}
    cip = _ip(console_vmid)
    if not cip:
        return 502, {"error": "unreachable"}
    eid = path.rsplit(".", 1)[1]
    st, r = _http("GET", "http://%s:8082/plugins/params?id=%s&values=1" % (cip, eid), timeout=3.0)
    if st == 404:
        return 404, {"error": "no_plugin_host"}
    if st != 200 or not isinstance(r, dict) or not r.get("uri"):
        return 502, {"error": "unreachable"}
    if not r.get("ready"):
        return 409, {"error": "not_ready"}
    uri = r["uri"]
    g, gip, cat = _pick(c)
    if not g:
        return 503, {"error": "no_gui"}
    if uri not in cat:
        return 404, {"error": "no_native_ui", "uri": uri}
    # one interface per console, ACROSS plugin_gui containers: a previous one elsewhere is closed first
    with _lock:
        prev = _by_console.get(console_vmid)
        prev_gui = _sessions.get(prev, (None, None))[1] if prev else None
    if not prev:
        b = _stored_open_on(console_vmid)
        if b:
            prev, prev_gui = b["sid"], b["gui_vmid"]
    if prev and prev_gui is not None and prev_gui != g["vmid"]:
        pip = _ip(prev_gui)
        if pip:
            _http("POST", "http://%s:8082/close" % pip, {"sid": prev, "console": key(console_vmid)}, timeout=3.0)
        _forget(prev, "replaced")
    name = user_name(user)
    tag = secrets.token_hex(6)
    st, r = _http("POST", "http://%s:8082/open" % gip,
                  {"console": key(console_vmid), "console_ip": cip, "element": eid, "path": path, "uri": uri,
                   "user": name, "tag": tag}, timeout=30.0)
    if st != 200 or not isinstance(r, dict) or not SID_RE.match(str(r.get("sid") or "")):
        return (st if st in (404, 409, 502, 503) else 502), (r if isinstance(r, dict) and r.get("error")
                                                              else {"error": "start_failed"})
    if prev and prev != r["sid"]:
        _forget(prev, "replaced")
    _bind(r["sid"], tag, console_vmid, g["vmid"], (user or {}).get("id"), name, path, uri)
    rep = r.get("replaced")
    if isinstance(rep, dict):
        rep = dict(rep, name=(cat.get(rep.get("uri")) or {}).get("name") or rep.get("uri"))
    log.info("native gui: console %s, %s opened %s (%s) on plugin_gui %s", console_vmid, name, uri, eid, g["vmid"])
    return 200, {"sid": r["sid"], "w": r.get("w"), "h": r.get("h"), "name": r.get("name") or uri,
                 "replaced": rep, "gui_vmid": g["vmid"]}


def key(console_vmid):
    return "vmid:%d" % int(console_vmid)


def user_name(user):
    """The name a session is opened under (sent to the container, kept with the binding, compared at a rebuild)."""
    return (user or {}).get("username") or (user or {}).get("name") or str((user or {}).get("id") or "?")


def _store_call(what, *a, **kw):
    """The table must never make a gesture fail: a database error is logged, the memory cache keeps serving."""
    try:
        return getattr(_store, what)(*a, **kw)
    except Exception:                                                 # noqa: BLE001
        log.exception("native gui: binding table %s failed", what)
        return None


def _stored_open_on(console_vmid):
    sid = _store_call("open_on", console_vmid)
    return _store_call("get", sid) if sid else None


def _bind(sid, tag, console_vmid, gui_vmid, user_id, username, path, uri, rebuilt=False):
    with _lock:
        _sessions[sid] = (console_vmid, gui_vmid)
        _by_console[console_vmid] = sid
        _unknown.pop(sid, None)
    _store_call("put", sid, tag, console_vmid, gui_vmid, user_id, username, path, uri, rebuilt=rebuilt)


def _forget(sid, reason="closed"):
    with _lock:
        v = _sessions.pop(sid, None)
        if v and _by_console.get(v[0]) == sid:
            _by_console.pop(v[0], None)
    _store_call("close", sid, reason)


def _binding(sid):
    """(console vmid, gui vmid) of an OPEN session: the memory cache, else the table (a restarted or newly active
    controller fills its cache from it), else None."""
    with _lock:
        v = _sessions.get(sid)
    if v:
        return v
    b = _store_call("get", sid)
    if not b:
        return None
    v = (int(b["console_vmid"]), int(b["gui_vmid"]))
    with _lock:
        _sessions[sid] = v
        _by_console.setdefault(v[0], sid)
    return v


def _rebuild(console_vmid, sid, user):
    """Binding unknown here (HA replica older than the session): ask the plugin_gui containers. Rebuilt only for
    THIS console and for the user who opened it. -> (console, gui) or None."""
    now = time.monotonic()
    with _lock:
        t = _unknown.get(sid)
        if t is not None and now - t < UNKNOWN_TTL_S:
            return None
    want = user_name(user)
    for g in gui_containers({"node_id": (_container(console_vmid) or {}).get("node_id")}):
        ip = _ip(g["vmid"])
        if not ip:
            continue
        st, r = _http("POST", "http://%s:8082/lookup" % ip, {"sid": sid, "console": key(console_vmid)}, timeout=3.0)
        if st != 200 or not isinstance(r, dict) or not r.get("ok"):
            continue
        if str(r.get("user") or "") != want:
            log.warning("native gui: console %s, session of %r presented by %r: not rebuilt", console_vmid,
                        r.get("user"), want)
            break
        tag = str(r.get("tag") or "")
        if not TAG_RE.match(tag):
            tag = secrets.token_hex(6)            # a container from before the tags: the journal will say "unknown"
        _bind(sid, tag, console_vmid, g["vmid"], (user or {}).get("id"), want, r.get("path"), r.get("uri"),
              rebuilt=True)
        log.info("native gui: console %s, session of %s rebuilt from plugin_gui %s", console_vmid, want, g["vmid"])
        return console_vmid, g["vmid"]
    with _lock:
        if len(_unknown) >= UNKNOWN_MAX:
            _unknown.clear()
        _unknown[sid] = now
    return None


def target(console_vmid, sid, user=None):
    """URL base of the container serving (console, sid), or None (unknown sid, other console, container gone).
    `user` (the route's current user) allows rebuilding a binding this controller does not know."""
    if not isinstance(sid, str) or not SID_RE.match(sid):
        return None
    v = _binding(sid)
    if v is None and user is not None:
        v = _rebuild(console_vmid, sid, user)
    if not v or v[0] != console_vmid:
        return None
    ip = _ip(v[1])
    return ("http://%s:8082" % ip) if ip else None


def heartbeat(console_vmid, sid, user=None):
    base = target(console_vmid, sid, user)
    if not base:
        return 410, {"ok": False, "closed": {"reason": "unknown"}}
    st, r = _http("POST", base + "/heartbeat", {"sid": sid, "console": key(console_vmid)}, timeout=3.0)
    if st == 410:
        closed = r.get("closed") if isinstance(r, dict) else None
        _forget(sid, (closed.get("reason") if isinstance(closed, dict) else None) or "ended")
    return (st if st in (200, 410) else 502), (r if isinstance(r, dict) else {})


def close(console_vmid, sid, user=None):
    base = target(console_vmid, sid, user)
    if not base:
        return 200, {"ok": False}
    st, r = _http("POST", base + "/close", {"sid": sid, "console": key(console_vmid)}, timeout=3.0)
    _forget(sid, "closed")
    return 200, {"ok": bool(isinstance(r, dict) and r.get("ok"))}


def author(console_vmid, tag):
    """Who opened the native-interface session `tag` on this console (operations journal), or None. Read from
    THIS controller's table only — never from the container nor the console, which merely carry the tag."""
    if not isinstance(tag, str) or not TAG_RE.match(tag):
        return None
    b = _store_call("by_tag", console_vmid, tag)
    if not b:
        return None
    return {"username": b.get("username"), "user_id": b.get("user_id"), "element": b.get("element_path"),
            "uri": b.get("uri")}


def stream_args(console_vmid, sid):
    """Query args the container gets for /view and /input: the sid AND the console key set here (whatever the
    browser sent is dropped)."""
    return {"sid": sid, "console": key(console_vmid)}
