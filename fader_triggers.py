# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Fader start: opening (or closing) a console fader launches a macro — or runs ONE direct action.

A permanent trigger (`project_triggers`) whose condition is
    {kind: "fader", instance_uuid?/vmid?, target: <strip|bus id>, edge: "open"|"close",
     threshold_db: -120, hysteresis_db: 3, respect_mute: true, with_vca: false}
is NOT evaluated by the generic 1 s poller (`macros._triggers_tick` skips it): a fader start must
react within ~200 ms, so this module runs its own poller (FADER_POLL_S), one read per CONSOLE per
tick whatever the number of triggers on it.

What a plugin declares (manifest, `control.fader_start`):
    {"endpoint": "/doc?faders=1"}   — path whitelisted in control.read_endpoints
returning {options:[{value,label,kind}], faders:{id:{gain_db,mute,vcas,mute_safe}},
vcas:{id:{level_db,mute,vcas}}} (`vcas` = list since console 0.4.109; an older console sends a single `vca`,
still read). A container deployed before that view existed answers the same URL
with its whole document (the query is ignored): `_view_from_doc` derives the same view from it,
via the `param_tree.by_id` roots (lists carrying a `chain`), and the poll slows down (DOC_POLL_S) —
polling the full document at 10 Hz was measured to cost late audio blocks on a one-core console.

"Open", with hysteresis (no burst when a fader hovers around the threshold):
  - closed -> open   when level > threshold_db AND (not muted, if respect_mute);
  - open   -> closed when level <= max(threshold_db - hysteresis_db, -120) OR (muted, if respect_mute).
-120 dB is minus infinity: threshold_db = -120 means "open as soon as the fader leaves -inf".
"muted" = the strip's `mute` element, or a VCA mute it is subject to (not Mute Safe).
with_vca adds the VCA levels to the fader (the level actually applied), else the fader alone.

What fires: the trigger's macro (`macro_id`), or — when the row carries one — its direct `action`
    {instance_uuid (preferred) | vmid, action_id, params, link}
run by `macros.exec_action` exactly like a macro step. The console's one-step link « fader start →
player N » (services/audio/console_fader_links.py) writes such rows: no macro to create, name, keep in sync or
delete with it. The action runs in its own thread: a slow producer never delays the poller.

Like the generic triggers: a trigger that appears (or whose condition is edited) is only
INITIALISED on its first reading — enabling a fader start on an open fader fires nothing; an
unreadable console keeps the last state (no false edge on reconnection); cooldown_ms applies.
"""

import json
import logging
import threading
import time

import requests

from app import plugins
from app.addressing import get_container_ip

log = logging.getLogger(__name__)

MINUS_INF_DB = -120.0
FADER_POLL_S = 0.1          # reaction ≤ ~100 ms + read (≈ 5 ms) — the target is ≤ 200 ms
DOC_POLL_S = 0.25           # fallback on the full document (console not redeployed yet)
READ_TIMEOUT_S = 0.4
BACKOFF_S = 2.0             # unreachable console: retry after this
TRIGGERS_REFRESH_S = 1.0    # trigger list re-read from the database
DEFAULT_HYSTERESIS_DB = 3.0


# ─── Manifest declaration ──────────────────────────────────────────────────

def fader_spec(manifest):
    """{endpoint, port, lists} when the plugin declares `control.fader_start`, else None.
    The endpoint must be a declared read endpoint (same whitelist as fetch_state)."""
    m = manifest or {}
    ctrl = m.get("control") or {}
    fs = ctrl.get("fader_start")
    if not isinstance(fs, dict) or not fs.get("endpoint"):
        return None
    ep = str(fs["endpoint"])
    if ep.split("?", 1)[0] not in set(ctrl.get("read_endpoints") or []):
        return None
    by_id = (m.get("param_tree") or {}).get("by_id") or {}
    lists = [[r["list"], r.get("kind") or r["list"]] for r in (by_id.get("roots") or [])
             if isinstance(r, dict) and r.get("list")
             and any(isinstance(ch, dict) and ch.get("chain") for ch in (r.get("children") or []))]
    return {"endpoint": ep, "port": int(ctrl.get("port") or 8082),
            "lists": lists or [["strips", "strip"], ["buses", "bus"]]}


def _container_spec(vmid):
    from app.database import db_get_container
    c = db_get_container(vmid)
    if not c:
        return None
    dc = c.get("deploy_config")
    dc = json.loads(dc) if isinstance(dc, str) else (dc or {})
    return fader_spec(plugins.get(dc.get("type")) or {})


# ─── Reading ───────────────────────────────────────────────────────────────

def _view_from_doc(doc, lists):
    """Same view as the plugin's `/doc?faders=1`, derived from a whole document.
    `lists` = [[document list, kind], …] (the `param_tree.by_id` roots carrying a chain)."""
    opts, faders = [], {}
    for lst, kind in lists:
        for it in doc.get(lst) or []:
            if not isinstance(it, dict) or not it.get("id"):
                continue
            gain = mute = None
            for el in it.get("chain") or []:
                if not isinstance(el, dict):
                    continue
                if el.get("kind") == "fader" and gain is None:
                    gain = float((el.get("params") or {}).get("gain_db", 0.0))
                elif el.get("kind") == "mute" and mute is None:
                    mute = bool((el.get("params") or {}).get("on"))
            if gain is None:
                continue
            opts.append({"value": it["id"], "label": it.get("label") or it["id"], "kind": kind})
            vl = vca_ids(it)
            faders[it["id"]] = {"gain_db": gain, "mute": bool(mute), "vcas": vl, "vca": vl[0] if vl else None,
                                "mute_safe": bool(it.get("mute_safe"))}
    vcas = {v["id"]: {"level_db": float(v.get("level_db", 0.0)), "mute": bool(v.get("mute")),
                      "vcas": vca_ids(v), "vca": (vca_ids(v) or [None])[0]}
            for v in doc.get("vcas") or [] if isinstance(v, dict) and v.get("id")}
    return {"version": doc.get("version"), "options": opts, "faders": faders, "vcas": vcas}


def normalize(resp, lists):
    """(view, is_fallback) from what the endpoint answered; (None, False) if unusable."""
    if not isinstance(resp, dict):
        return None, False
    if isinstance(resp.get("faders"), dict):
        return resp, False
    if any(isinstance(resp.get(lst), list) for lst, _kind in lists):
        return _view_from_doc(resp, lists), True
    return None, False


def read_view(vmid, spec=None):
    """(view, is_fallback) of one console, or (None, False)."""
    spec = spec or _container_spec(vmid)
    if not spec:
        return None, False
    ip = get_container_ip(vmid)
    if not ip:
        return None, False
    try:
        r = requests.get(f"http://{ip}:{spec['port']}{spec['endpoint']}", timeout=READ_TIMEOUT_S)
        return normalize(r.json(), spec["lists"])
    except Exception:
        return None, False


def vca_ids(o):
    """VCAs of a fader / VCA entry: the `vcas` list (console 0.4.109+, several VCAs per element), else the
    former single `vca` (an older console, or an older view). Same rule as `console_model.vca_parents`."""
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


def _vca_effect(vcas, vids):
    """(sum in dB of the levels of every VCA of the element and of their ancestors, EACH ONCE — a common
    ancestor of two paths too —, or None if one is at -inf; muted if ONE is) — same rule as the console's
    `console_model.vca_effect` (same breadth-first order, bounded against cycles)."""
    if isinstance(vids, str):
        vids = [vids]
    total, muted, seen, todo = 0.0, False, [], list(vids or [])
    while todo:
        vid = todo.pop(0)
        if vid in seen or vid not in vcas:
            continue
        seen.append(vid)
        v = vcas[vid] or {}
        lv = float(v.get("level_db", 0.0))
        if lv <= MINUS_INF_DB:
            total = None
        elif total is not None:
            total += lv
        muted = muted or bool(v.get("mute"))
        todo += vca_ids(v)
    return total, muted


def reading(view, target, with_vca=False):
    """(level_db, muted) of `target` in a view, or None (unknown target / no fader)."""
    f = ((view or {}).get("faders") or {}).get(target)
    if not isinstance(f, dict):
        return None
    try:
        level = float(f.get("gain_db"))
    except (TypeError, ValueError):
        return None
    total, vmuted = _vca_effect((view or {}).get("vcas") or {}, vca_ids(f))
    if with_vca:
        level = MINUS_INF_DB if (total is None or level <= MINUS_INF_DB) else level + total
    muted = bool(f.get("mute")) or (vmuted and not f.get("mute_safe"))
    return max(level, MINUS_INF_DB), muted


def _num(v, default):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def thresholds(cond):
    """(open_above, close_at_or_below) in dB."""
    thr = max(MINUS_INF_DB, _num(cond.get("threshold_db"), MINUS_INF_DB))
    hyst = max(0.0, _num(cond.get("hysteresis_db"), DEFAULT_HYSTERESIS_DB))
    return thr, max(thr - hyst, MINUS_INF_DB)


def next_open(prev, level, muted, cond):
    """New open/closed state. prev=None (first reading) = the instantaneous state."""
    open_above, close_below = thresholds(cond)
    blocked = muted and cond.get("respect_mute", True) is not False
    if blocked:
        return False
    if prev is None:
        return level > open_above
    if prev:
        return level > close_below
    return level > open_above


def is_open_now(cond, resolve_vmid=None):
    """Instantaneous state (no hysteresis) — `macros.eval_cond` on a fader condition, so that
    « wait until fader open » also works in a macro. None if unreadable."""
    from app.macros import _resolve_vmid
    vmid = (resolve_vmid or _resolve_vmid)(cond)
    if not vmid:
        return None
    view, _fb = read_view(vmid)
    rd = reading(view, cond.get("target"), bool(cond.get("with_vca"))) if view else None
    if rd is None:
        return None
    return next_open(None, rd[0], rd[1], cond)


def fader_options(vmid):
    """Live list for the trigger editor: {options:[{value,label,kind}], fallback, ok}."""
    spec = _container_spec(vmid)
    if not spec:
        return {"options": [], "ok": False, "supported": False}
    view, fb = read_view(vmid, spec)
    return {"options": (view or {}).get("options") or [], "ok": view is not None,
            "supported": True, "fallback": fb}


# ─── Poller ────────────────────────────────────────────────────────────────

_thread = None
_stop = threading.Event()
_state = {}       # trigger id -> (condition signature, open?)
_last_fire = {}   # trigger id -> time.monotonic() of the last fire
_backoff = {}     # vmid -> time.monotonic() before which the console is not polled
_last_read = {}   # vmid -> time.monotonic() of the last read (fallback pacing)
_fallback = {}    # vmid -> bool (console answered with its whole document)
_cache = {"at": float("-inf"), "items": []}


def is_fader_condition(cond):
    return isinstance(cond, dict) and cond.get("kind") == "fader"


def _load_triggers(now):
    """[(trigger, vmid, spec)] of the enabled fader triggers (re-read every TRIGGERS_REFRESH_S)."""
    if now - _cache["at"] < TRIGGERS_REFRESH_S:
        return _cache["items"]
    from app.database import db_all_enabled_triggers, db_get_containers
    by_uuid = None
    specs = {}
    items = []
    for tr in db_all_enabled_triggers():
        cond = tr.get("condition") or {}
        if not is_fader_condition(cond) or not cond.get("target") \
                or not (tr.get("macro_id") or direct_action(tr)):
            continue
        vmid = None
        if cond.get("instance_uuid"):
            if by_uuid is None:
                by_uuid = {c.get("instance_uuid"): c["vmid"] for c in db_get_containers()}
            vmid = by_uuid.get(cond["instance_uuid"])
        vmid = vmid or cond.get("vmid")
        if not vmid:
            continue
        if vmid not in specs:
            specs[vmid] = _container_spec(vmid)
        if specs[vmid]:
            items.append((tr, vmid, specs[vmid]))
    _cache.update(at=now, items=items)
    return items


def direct_action(tr):
    """The trigger's direct action {instance_uuid|vmid, action_id, params} if it carries a usable one, else None."""
    a = (tr or {}).get("action")
    if not isinstance(a, dict) or not isinstance(a.get("action_id"), str) or not a["action_id"]:
        return None
    if not (a.get("instance_uuid") or a.get("vmid")):
        return None
    return a


ACTION_ASYNC = True   # tests: False runs the action inline


def _exec_direct(a, name):
    from app.macros import exec_action, _resolve_vmid
    vmid = _resolve_vmid(a)
    if not vmid:
        log.info("fader start %s: target %s not found", name, a.get("instance_uuid") or a.get("vmid"))
        return False
    try:
        params = dict(a.get("params") or {})
        # fermeture du fader : l'arrêt ne vaut que si la lecture a eu lieu — un élément chargé, pas encore lu, reste chargé
        # (2026-10-18 : charger fader ouvert puis fermer pour lancer déchargeait l'élément). Vaut aussi pour les liens d'avant.
        if a.get("link") == "fader_start" and a["action_id"] == "player_stop":
            params.setdefault("if_played", True)
        exec_action(vmid, a["action_id"], params, actor=f"trigger:{name}")
    except Exception as e:   # noqa: BLE001 — a dead producer must not kill the poller
        log.info("fader start %s: action %s on #%s failed (%s)", name, a["action_id"], vmid, e)
        return False
    log.info("fader start %s: action %s on #%s", name, a["action_id"], vmid)
    return True


def _fire(tr, now):
    cd = max(0, int(tr.get("cooldown_ms") or 0)) / 1000.0
    tid = tr["id"]
    if now - _last_fire.get(tid, float("-inf")) < cd:
        return False
    _last_fire[tid] = now
    name = tr.get("name") or f"#{tid}"
    a = direct_action(tr)
    if a:
        if ACTION_ASYNC:
            threading.Thread(target=_exec_direct, args=(a, name), daemon=True, name="fader-start-action").start()
            return True
        return _exec_direct(a, name)
    from app.macros import run_macro
    run, err = run_macro(tr["macro_id"], user=f"trigger:{name}")
    if err:
        log.info("fader start %s: macro %s not launched (%s)", name, tr["macro_id"], err)
        return False
    # An alert per fire would flood the journal (a radio show opens faders hundreds of times):
    # the macro run (status/journal) is the trace, plus this log line.
    log.info("fader start %s: macro %s launched", name, tr["macro_id"])
    return True


def tick(now=None, read=read_view):
    """One pass: read each console that has fader triggers, update states, fire on the edge.
    Returns the list of fired trigger ids (tests)."""
    now = time.monotonic() if now is None else now
    items = _load_triggers(now)
    fired, seen, views = [], set(), {}
    for tr, vmid, spec in items:
        tid = tr["id"]
        seen.add(tid)
        if vmid not in views:
            views[vmid] = None
            if _backoff.get(vmid, float("-inf")) > now:
                pass
            elif _fallback.get(vmid) and now - _last_read.get(vmid, float("-inf")) < DOC_POLL_S:
                pass
            else:
                _last_read[vmid] = now
                view, fb = read(vmid, spec)
                if view is None:
                    _backoff[vmid] = now + BACKOFF_S
                else:
                    _fallback[vmid] = fb
                    views[vmid] = view
        view = views[vmid]
        if view is None:
            continue   # unreadable or not polled this tick: keep the last state
        cond = tr.get("condition") or {}
        rd = reading(view, cond.get("target"), bool(cond.get("with_vca")))
        if rd is None:
            continue
        sig = json.dumps(cond, sort_keys=True)
        prev_sig, prev = _state.get(tid, (None, None))
        if prev_sig != sig:
            prev = None   # new or edited trigger: initialise, never fire
        cur = next_open(prev, rd[0], rd[1], cond)
        _state[tid] = (sig, cur)
        if prev is None or cur == prev:
            continue
        edge = "close" if cond.get("edge") == "close" else "open"
        if (edge == "open") == cur and _fire(tr, now):
            fired.append(tid)
    for tid in [k for k in _state if k not in seen]:
        _state.pop(tid, None)
    return fired


def reset():
    """Forget every state (tests; a trigger list change is otherwise picked up by refresh)."""
    _state.clear()
    _last_fire.clear()
    _backoff.clear()
    _last_read.clear()
    _fallback.clear()
    _cache.update(at=float("-inf"), items=[])


def start():
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()

    def _loop():
        while not _stop.wait(FADER_POLL_S):
            try:
                tick()
            except Exception as e:   # the poller survives everything
                log.debug("fader start: tick failed: %s", e)

    _thread = threading.Thread(target=_loop, daemon=True, name="fader-start-poller")
    _thread.start()


def stop():
    global _thread
    _stop.set()
    if _thread:
        _thread.join(timeout=3)
    _thread = None
