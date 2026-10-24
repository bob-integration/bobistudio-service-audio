# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""AUDIO SUIT LA VIDÉO (AFV) — l'observateur qui ouvre les tranches de console quand leur source vidéo passe
au programme d'un mélangeur, et les referme quand elle le quitte.

★ OÙ VIT LA CORRESPONDANCE. Dans le DOCUMENT de la console, tranche par tranche : `strips.<id>.afv.sources`
= [{mixer, input}] (cf. plugins/audio_console/src/console_model.py). Pas de table ici, et c'est voulu :
  · supprimer une tranche supprime sa correspondance (aucune ligne orpheline à balayer) ;
  · la correspondance voyage avec la console (instantané de projet, export, restauration) ;
  · une seule écriture, une seule validation : le document passe par /structure/validate comme le reste.
L'orchestrateur la LIT dans `deploy_config.params.console` (persisté par app/plugin_persist.py avant
chaque application de structure), jamais dans le conteneur.

★ IDENTITÉ DU MÉLANGEUR : jamais le vmid (jetable). `mixer` = "role:<clé d'emplacement>" (3e barreau,
survit au REMPLACEMENT du mélangeur) ou "uuid:<instance_uuid>" (2e barreau, survit au recreate / à la
restauration). L'écran propose l'emplacement quand le mélangeur en sert un.

★ CE QUE L'OBSERVATEUR POUSSE : `open` par chemin `/set`, rien d'autre. La TRANSITION (attentes et durées
d'ouverture / de fermeture, loi de courbe, niveau fermé — réglable depuis le 2026-10-18), l'interrupteur
général et le `on` de chaque tranche sont des réglages de la CONSOLE : elle les applique seule, à chaque bloc,
sans attendre personne. ★ Plus de `ramp_ms` tiré du temps restant d'un fondu vidéo (2026-10-18, décision de
l'exploitant : « on ne suit pas une transition vidéo ») : la transition est toujours celle qui est réglée,
déclenchée par le changement d'état. `open` est
MOMENTANÉ côté console (jamais persisté) : un redémarrage de console la rouvre FERMÉE, la
resynchronisation périodique (RESYNC_S) la remet d'aplomb. Fermé par défaut est le côté sûr : un micro
ouvert à tort s'entend à l'antenne, un micro fermé deux secondes ne fait que manquer.

★ `open` EST POUSSÉ POUR TOUT NŒUD QUI A DES SOURCES, `on` OU PAS. Sinon passer `on` à vrai (macro,
pupitre) fermerait une tranche à l'antenne le temps que la persistance remonte jusqu'ici (1 à 5 s).

★ MÉLANGEUR INJOIGNABLE : on GARDE l'état (comme le tally, app/tally.py) — un hoquet réseau ne doit pas
couper un micro à l'antenne. Mélangeur DISPARU (référence qui ne résout plus) : ses sources sont hors
antenne. Alerte (une fois) au-delà de UNREACHABLE_ALERT_S.

Règles (document de la console, `afv`) : `mode` "pgm" (au programme) | "pgm_pvw" (et en préparation).
Lecture directe d'un mélangeur ("mixer") : au départ d'un fondu enchaîné AUTO, l'entrant s'ouvre et le sortant
se ferme (chacun avec sa transition réglée) ; pendant un mix MANUEL (T-bar) les deux sont ouverts —
l'interrogation (POLL_S) est trop lente pour suivre une main ; c'est aussi ce que fait le tally.
Une source au keyer ACTIF (ou en transition de keyer) est à l'antenne : c'est l'incrustation d'un duplex.

★ CE QUE SUIT UNE TRANCHE (2026-10-18) : le TALLY d'une SOURCE VIDÉO, sur un niveau choisi. La source est
  · celle que la page Libellés rattache au flux audio de son entrée (`source_labels.parent_shm`, ou la règle de
    suffixe de la page) — un micro de caméra suit sa caméra sans rien régler ; ou
  · une ou plusieurs sources vidéo choisies dans la fiche (`afv.follow` = références STABLES du modèle de tally :
    nom de flux ou "port:<id>", jamais un vmid) ; ou
  · l'ANCIENNE forme `sources` = [{mixer, input}], toujours suivie telle quelle (rien à migrer, rien ne casse).
Le flux audio HÉRITE du tally de sa vidéo parente (app/tally.py:flux_tally, à la lecture, un cran) — ce n'est
pas l'observateur qui l'invente.

★ SOURCE DE TALLY (2026-10-18) : `afv.tally` (console, défaut) et `<nœud>.afv.tally` (tranche, groupe, aux ;
"" = celui de la console). "mixer" = ce qui précède (le /state du mélangeur de chaque source, fondus compris).
"level:<uuid>" = un NIVEAU du modèle de tally de l'orchestrateur (app/tally.py) : la source est à l'antenne quand
le signal de l'entrée du mélangeur (son flux, `params.input<n>`) y est rouge — ou ambre, le cumul rouge + vert ; le
vert aussi en « pgm_pvw ». Ce niveau cumule TOUS ses écrivains (TSL d'un contrôleur broadcast, IS-07, mélangeurs
qui émettent) : c'est le moyen de suivre l'antenne RÉELLE quand le mélangeur local n'est qu'une préparation. Le
mélangeur ne sert alors qu'à désigner le signal ; il n'est pas interrogé. Pas de durée de transition dans un tally :
le fondu est celui de la console.

Contrôleur ACTIF seul (main.py) : deux observateurs se disputeraient les mêmes consoles.
"""
import json
import logging
import threading
import time

log = logging.getLogger(__name__)

POLL_S = 0.25                 # cadence d'interrogation des mélangeurs (le tally : 0,3 s)
RESYNC_S = 2.0                # tout `open` repoussé au moins aussi souvent (console redémarrée, réglage perdu)
MIXER_TIMEOUT_S = 0.6
CONSOLE_TIMEOUT_S = 1.0
UNREACHABLE_ALERT_S = 10.0
CONTROL_PORT = 8082
CONSOLE_TYPE, MIXER_TYPE, DOC_PARAM = "audio_console", "mixer", "console"
AFV_COLLS = ("strips", "buses")

UNKNOWN, GONE = "unknown", "gone"          # vue d'un mélangeur : injoignable (on garde) / disparu (hors antenne)


# ═══ FONCTIONS PURES (tests/verif_afv_observer.py) ═════════════════════════════════════════════

def parse_ref(ref):
    """("role", clé) | ("uuid", instance_uuid) | (None, None)."""
    if not isinstance(ref, str):
        return None, None
    kind, _, val = ref.partition(":")
    if kind in ("role", "uuid") and val:
        return kind, val
    return None, None


def parse_tally(v):
    """Source de tally d'une console / d'un nœud (`afv.tally`, document de la console) :
    "mixer" → ("mixer", None) ; "level:<uuid>" → ("level", uuid) ; "" ou invalide → (None, None) = hériter."""
    if v == "mixer":
        return "mixer", None
    if isinstance(v, str) and v.startswith("level:") and len(v) > 6:
        return "level", v[6:]
    return None, None


def console_links(doc):
    """Ce que l'observateur lit d'un document de console : règles + nœuds qui suivent quelque chose.
    {mode, enabled, tally, nodes: {id: {coll, on, tally, sources: [(mixer, input)], follow: [ref], inputs: [flux]}}}.
    · `sources` : ANCIENNE forme (mélangeur + entrée), suivie telle quelle ;
    · `follow`  : références de SOURCES VIDÉO choisies dans la fiche (2026-10-18) ;
    · `inputs`  : flux audio des entrées A / B d'une tranche — l'observateur y cherche la source vidéo à laquelle
                  la page Libellés les rattache (cf. resolve_videos) ; un nœud qui n'a QUE ça n'est gardé que si le
                  rattachement existe.
    ★ NIVEAU DE TALLY (2026-10-18) : par nœud le sien, sinon celui de la console, sinon "mixer" (lecture directe
    des mélangeurs, le comportement d'avant) — ("mixer", None) ou ("level", uuid)."""
    doc = doc if isinstance(doc, dict) else {}
    a = doc.get("afv") if isinstance(doc.get("afv"), dict) else {}
    dflt = parse_tally(a.get("tally"))
    if not dflt[0]:
        dflt = ("mixer", None)
    nodes = {}
    for coll in AFV_COLLS:
        for o in doc.get(coll) or []:
            if not isinstance(o, dict) or not isinstance(o.get("afv"), dict) or not o.get("id"):
                continue
            src = []
            for x in o["afv"].get("sources") or []:
                if isinstance(x, dict) and parse_ref(x.get("mixer"))[0] and isinstance(x.get("input"), int):
                    src.append((x["mixer"], x["input"]))
            fol = [r for r in o["afv"].get("follow") or [] if isinstance(r, str) and r and not r.isdigit()]
            inputs = []
            if coll == "strips":
                for k in ("input", "input_b"):
                    i = o.get(k)
                    if isinstance(i, dict) and i.get("kind") == "flow" and isinstance(i.get("flow"), str) and i["flow"]:
                        if i["flow"] not in inputs:
                            inputs.append(i["flow"])
            if src or fol or inputs:
                own = parse_tally(o["afv"].get("tally"))
                nodes[o["id"]] = {"coll": coll, "on": bool(o["afv"].get("on")), "sources": src, "follow": fol,
                                  "inputs": inputs, "tally": own if own[0] else dflt}
    return {"mode": a.get("mode") if a.get("mode") in ("pgm", "pgm_pvw") else "pgm",
            "enabled": a.get("enabled", True) is not False, "tally": dflt, "nodes": nodes}


def resolve_videos(links, parent_of):
    """Complète chaque nœud de `links` avec `flows` = [(flux suivi, source vidéo parente | None)] : ses sources
    vidéo choisies (`follow`, sans parent), et le flux audio de chaque entrée que la page Libellés rattache à une
    source vidéo (`parent_of(flux)` → vidéo | None ; un flux sans rattachement n'est pas suivi). Retire les nœuds
    qui ne suivent plus rien. Modifie et rend `links`."""
    for nid in list(links["nodes"]):
        n = links["nodes"][nid]
        flows = [(r, None) for r in n.get("follow") or []]
        for f in n.get("inputs") or []:
            p = parent_of(f)
            if p and p != f and (f, p) not in flows and not any(r == p for r, _ in flows):
                flows.append((f, p))
        n["flows"] = flows
        if not (n["sources"] or flows):
            del links["nodes"][nid]
    return links


def tally_on_air(color, mode="pgm"):
    """Une couleur du modèle de tally (app/tally.py, cumul d'un niveau) dit-elle « à l'antenne » ?
    Rouge (programme) ou ambre (le cumul rouge + vert) ; en mode « pgm_pvw », le vert (préparation) aussi.
    → None quand la couleur est inconnue (UNKNOWN : garder l'état, comme pour un mélangeur injoignable)."""
    if color == UNKNOWN:
        return None
    if color in ("red", "amber"):
        return True
    return mode == "pgm_pvw" and color == "green"


def _remaining_ms(tr, wall_now):
    dur = float(tr.get("duration_ms") or 0)
    if tr.get("elapsed_ms") is not None:
        el = float(tr["elapsed_ms"])
    elif tr.get("start") is not None:                  # mélangeur d'avant `elapsed_ms` : horloges comparées
        el = (wall_now - float(tr["start"])) * 1000.0
    else:
        el = 0.0
    return int(round(max(0.0, min(dur, dur - el))))


def on_air(st, mode="pgm", follow_transition=True, wall_now=None):
    """Entrées (1-based) d'un mélangeur à l'antenne, d'après son /state.
    → (ouvertes {entrée: ramp_ms}, fermées en fondu imposé {entrée: ramp_ms}). ramp_ms 0 = fondu de la console."""
    if not isinstance(st, dict) or not isinstance(st.get("pgm"), int):
        return {}, {}
    wall_now = time.time() if wall_now is None else wall_now
    opens, closes = {}, {}

    def put(d, idx, ramp=0):
        if isinstance(idx, int) and idx >= 0:
            d[idx + 1] = max(d.get(idx + 1, 0), int(ramp))

    pgm, pvw = st["pgm"], st.get("pvw")
    tr = st.get("transition") if isinstance(st.get("transition"), dict) else None
    tt = st.get("transition_targets") if isinstance(st.get("transition_targets"), dict) else {}
    mm = st.get("manual_mix") if isinstance(st.get("manual_mix"), dict) else None
    if tr is not None and tt.get("bgd"):
        src = tr.get("from_idx") if isinstance(tr.get("from_idx"), int) else pgm
        dst = tr.get("to_idx") if isinstance(tr.get("to_idx"), int) else pvw
        if follow_transition:
            rem = _remaining_ms(tr, wall_now)
            put(opens, dst, rem)
            if src != dst:
                put(closes, src, rem)
        else:
            put(opens, src)
            put(opens, dst)
    elif mm is not None and isinstance(mm.get("bgd"), dict):
        put(opens, mm["bgd"].get("from_idx"))          # T-bar : les deux à l'image, donc les deux ouverts
        put(opens, mm["bgd"].get("to_idx"))
    else:
        put(opens, pgm)
    k = st.get("keyer") if isinstance(st.get("keyer"), dict) else {}
    keyer_moving = (tr is not None and tt.get("keyer")) or (mm is not None and isinstance(mm.get("keyer"), dict))
    if k.get("active") or keyer_moving:
        put(opens, k.get("input"))
    if mode == "pgm_pvw" and isinstance(pvw, int):
        put(opens, pvw)
    for i in list(closes):
        if i in opens:                                 # ouverte par ailleurs (keyer, préparation) : reste ouverte
            del closes[i]
    return opens, closes


def desired_opens(links, views, wall_now=None, tallies=None, flow_colors=None, mixer_inputs=None):
    """{id du nœud: ouvert ?} pour une console ; un nœud ABSENT = garder son état (une de ses sources est
    injoignable / inconnue et aucune autre ne l'ouvre).
    · niveau de tally ("level") : `tallies` = {(référence de mélangeur, entrée, niveau): couleur} pour les anciennes
      `sources`, `flow_colors` = {(flux, parent, niveau): couleur} pour les flux suivis (cf. resolve_videos ;
      couleur lue par tally.flux_tally : reçu ⊕ déduit ⊕ hérité de la vidéo parente). GONE / absent = hors antenne.
    · "mixer" : le /state des mélangeurs (`views` : {référence: /state | UNKNOWN | GONE}) ; un flux suivi y est
      cherché parmi les entrées des mélangeurs qui le portent (`mixer_inputs` = {flux vidéo: [(référence, entrée)]}).
    ★ PLUS AUCUNE DURÉE ICI (2026-10-18) : la transition est celle de la CONSOLE, déclenchée par le changement
    d'état ; l'observateur ne pousse plus de `ramp_ms` tiré d'un fondu vidéo."""
    cache = {}
    out = {}
    tallies = tallies or {}
    flow_colors = flow_colors or {}
    mixer_inputs = mixer_inputs or {}
    for nid, n in links["nodes"].items():
        is_open, hold = False, False
        kind, level = n.get("tally") or ("mixer", None)
        if kind == "level":
            colors = [tallies.get((ref, inp, level), GONE) for ref, inp in n["sources"]]
            colors += [flow_colors.get((f, p, level), GONE) for f, p in n.get("flows") or []]
            for c in colors:
                v = tally_on_air(c, links["mode"])
                if v is None:
                    hold = True
                elif v:
                    is_open = True
        else:
            pairs = list(n["sources"])
            for f, p in n.get("flows") or []:
                for x in mixer_inputs.get(p or f, ()):
                    if x not in pairs:
                        pairs.append(x)
            for ref, inp in pairs:
                v = views.get(ref, GONE)
                if v == UNKNOWN:
                    hold = True
                    continue
                if v == GONE:
                    continue
                if ref not in cache:
                    cache[ref] = on_air(v, links["mode"], True, wall_now)
                if inp in cache[ref][0]:
                    is_open = True
        if is_open:
            out[nid] = True
        elif not hold:
            out[nid] = False
    return out


def plan_sets(links, want, last, resync):
    """Lot `/set` : `open` de chaque nœud dont l'état change ; en resynchronisation, `open` pour tous (sans toucher
    à un mouvement en cours : la console ne repart que si la cible change). Plus de `ramp_ms` (2026-10-18).
    → (sets, nouvel état {id: ouvert})."""
    sets, new = [], dict(last)
    for nid in sorted(want):
        is_open = bool(want[nid])
        path = "%s.%s.afv.open" % (links["nodes"][nid]["coll"], nid)
        if last.get(nid) is not is_open:
            sets.append({"path": path, "value": is_open})
            new[nid] = is_open
        elif resync:
            sets.append({"path": path, "value": is_open})
    for nid in list(new):
        if nid not in links["nodes"]:
            del new[nid]                               # nœud retiré / sans source : on l'oublie
    return sets, new


# ═══ L'OBSERVATEUR ═════════════════════════════════════════════════════════════════════════════

def _load(raw):
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}


class Observer:
    """Une passe = `tick()`. Les accès au monde (base, réseau) sont des méthodes, remplacées dans le banc."""

    def __init__(self):
        self.lock = threading.Lock()
        self._docs = {}            # vmid -> (deploy_config brut, liens) — on ne re-parse que ce qui a changé
        self._last = {}            # identité de console -> {id du nœud: (ouvert, ramp)}
        self._resync_at = {}       # identité de console -> prochaine resynchronisation (monotone)
        self._mixers = {}          # référence -> {vmid, reachable, since, last_ok, alerted, pgm, pvw}
        self._consoles = {}        # identité -> statut publié
        self._views = {}           # référence -> dernier /state connu (gardé si injoignable)
        self._journaled = {}       # identité de console -> {id du nœud: ouvert} DÉJÀ journalisé
        self.forced = False
        # ABONNÉS hors consoles (groupes de lecture, app/playout_groups.py) : [(refs(), on_views(views))].
        # Un seul interrogateur par mélangeur — le même /state sert l'AFV et les abonnés. `on_views` est
        # appelé SOUS le verrou de l'observateur : il copie et rend la main, il ne pilote rien lui-même.
        self.subscribers = []
        self.ticks = 0
        self.errors = 0
        self.last_error = None

    # ── accès au monde (remplacés dans le banc) ──────────────────────────────────────────────
    def containers(self):
        from app.database import db_get_containers
        return db_get_containers() or []

    def resolve(self, ref):
        """Conteneur (dict) du mélangeur désigné, ou None s'il n'existe plus."""
        from app.database import db_container_by_instance, db_role_get_by_key
        kind, val = parse_ref(ref)
        if kind == "role":
            r = db_role_get_by_key(val)
            val = (r or {}).get("instance_uuid")
        return db_container_by_instance(val) if val else None

    def ip(self, vmid):
        from app.addressing import get_container_ip
        return get_container_ip(vmid)

    def http_get(self, url, timeout):
        import requests
        r = requests.get(url, timeout=timeout)
        return r.status_code, r.json()

    def http_post(self, url, body, timeout):
        import requests
        r = requests.post(url, json=body, timeout=timeout)
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {}

    def alert(self, message, vmid=None, params=None):
        try:
            from app.database import db_add_alert
            db_add_alert(message, "warning", vmid=vmid, params=params)
        except Exception:
            pass

    def journal(self, vmid, sets):
        """Journal d'exploitation (auteur « automatique · afv »). Remplacé dans le banc."""
        from app import plugins, ops_journal
        ops_journal.record_post(vmid, plugins.get(CONSOLE_TYPE) or {}, "/set", {"sets": sets}, 200,
                                actor=ops_journal.auto_actor("afv"))

    def tally_color(self, ref, inp, level):
        """Couleur, sur le niveau de tally `level`, du signal de l'entrée `inp` (1-based) du mélangeur `ref` —
        lue dans le modèle de tally de l'orchestrateur (app/tally.py : TSL, IS-07, mélangeurs émetteurs, tous
        cumulés). GONE si le mélangeur n'existe plus ou si l'entrée n'a pas de signal. Remplacé dans le banc."""
        c = self.resolve(ref)
        if not c:
            return GONE
        dc = _load(c.get("deploy_config"))
        if dc.get("type") != MIXER_TYPE:
            return GONE
        from app.numerotation import cle_input
        shm = str((dc.get("params") or {}).get(cle_input(inp - 1)) or "")
        if not shm:
            return GONE
        from app import tally
        return tally.flux_tally(shm, level)

    def parent_of(self, flow):
        """Source vidéo à laquelle la page Libellés rattache ce flux (app/tally.py:parent_video_de), ou None."""
        from app import tally
        return tally.parent_video_de(flow)

    def _parent_of(self, flow):
        try:
            return self.parent_of(flow)
        except Exception:
            log.exception("AFV: video parent lookup failed")
            return None

    def flow_color(self, flow, parent, level):
        """Couleur du flux suivi sur le niveau : reçu ⊕ déduit ⊕ hérité de sa vidéo parente (app/tally.py)."""
        from app import tally
        return tally.flux_tally(flow, level, parent)

    def mixer_inputs(self):
        """{flux vidéo: [(référence stable du mélangeur, entrée 1-based)]} — les entrées des mélangeurs qui portent
        chaque flux (configuration persistée) : le chemin « mixer » d'un flux suivi."""
        from app.database import db_role_for_instance
        from app.numerotation import cle_input
        out = {}
        for c in self.containers():
            dc = _load(c.get("deploy_config"))
            if dc.get("type") != MIXER_TYPE or not c.get("instance_uuid"):
                continue
            role = db_role_for_instance(c["instance_uuid"])
            ref = ("role:%s" % role["key"]) if role else "uuid:%s" % c["instance_uuid"]
            params = dc.get("params") or {}
            for i in range(int(params.get("n_inputs") or 2)):
                shm = str(params.get(cle_input(i)) or "").strip()
                if shm:
                    out.setdefault(shm, []).append((ref, i + 1))
        return out

    def now(self):
        return time.monotonic()

    # ── une passe ────────────────────────────────────────────────────────────────────────────
    def _console_list(self):
        out, live = [], set()
        for c in self.containers():
            raw = c.get("deploy_config")
            live.add(c["vmid"])
            hit = self._docs.get(c["vmid"])
            if hit is not None and hit[0] == raw:      # document inchangé : pas de re-lecture (89 tranches = gros JSON)
                links = hit[1]
            else:
                dc = _load(raw)
                links = console_links((dc.get("params") or {}).get(DOC_PARAM)) if dc.get("type") == CONSOLE_TYPE else None
                self._docs[c["vmid"]] = (raw, links)
            if not links or not links["nodes"]:
                continue
            # rattachements vidéo relus À CHAQUE PASSE (la page Libellés change sans toucher au document), sur une
            # COPIE : les liens mis en cache restent ceux du document
            links = resolve_videos(dict(links, nodes={k: dict(v) for k, v in links["nodes"].items()}), self._parent_of)
            if not links["nodes"]:
                continue
            out.append({"vmid": c["vmid"], "id": c.get("instance_uuid") or "vmid:%s" % c["vmid"],
                        "label": c.get("hostname") or str(c["vmid"]), "status": c.get("status"), "links": links})
        for vm in list(self._docs):                    # conteneurs détruits : oubliés
            if vm not in live:
                del self._docs[vm]
        return out

    def _view(self, ref, now):
        m = self._mixers.setdefault(ref, {"vmid": None, "reachable": False, "since": now, "last_ok": None,
                                          "alerted": False, "pgm": None, "pvw": None, "error": None})
        c = self.resolve(ref)
        if not c:
            m.update(vmid=None, reachable=False, error="gone")
            self._views.pop(ref, None)
            return GONE
        dc = _load(c.get("deploy_config"))
        if dc.get("type") != MIXER_TYPE:
            m.update(vmid=c.get("vmid"), reachable=False, error="not_a_mixer")
            return GONE
        m["vmid"] = c["vmid"]
        ip = self.ip(c["vmid"])
        try:
            if not ip:
                raise ConnectionError("no IP")
            code, st = self.http_get("http://%s:%d/state" % (ip, CONTROL_PORT), MIXER_TIMEOUT_S)
            if code != 200 or not isinstance(st, dict):
                raise ConnectionError("HTTP %s" % code)
        except Exception as e:
            if m["reachable"]:
                m["since"] = now
            m.update(reachable=False, error=type(e).__name__)
            if not m["alerted"] and now - m["since"] >= UNREACHABLE_ALERT_S:
                m["alerted"] = True
                log.warning("AFV: mixer %s (#%s) unreachable for %.0f s — audio follow video holds its state",
                            ref, c["vmid"], now - m["since"])
                self.alert("alert.afv.mixer_unreachable", c["vmid"],
                           params={"m": c.get("hostname") or ref, "s": int(now - m["since"])})
            return UNKNOWN
        if not m["reachable"]:
            m["since"] = now
        m.update(reachable=True, last_ok=now, alerted=False, error=None, pgm=st.get("pgm"), pvw=st.get("pvw"))
        self._views[ref] = st
        return st

    def tick(self):
        with self.lock:
            return self._tick()

    def _tick(self):
        now = self.now()
        self.ticks += 1
        consoles = self._console_list()
        # un nœud suivi par un NIVEAU de tally n'interroge pas le mélangeur : le modèle de tally répond
        refs = {ref for c in consoles for n in c["links"]["nodes"].values()
                if (n.get("tally") or ("mixer",))[0] != "level" for ref, _ in n["sources"]}
        mixer_inputs = {}
        if any((n.get("tally") or ("mixer",))[0] != "level" and n.get("flows")
               for c in consoles for n in c["links"]["nodes"].values()):
            try:
                mixer_inputs = self.mixer_inputs()
            except Exception:
                log.exception("AFV: mixer inputs read failed")
            refs |= {ref for c in consoles for n in c["links"]["nodes"].values()
                     if (n.get("tally") or ("mixer",))[0] != "level"
                     for f, p in n.get("flows") or [] for ref, _ in mixer_inputs.get(p or f, ())}
        flow_colors = {}
        for c in consoles:
            for n in c["links"]["nodes"].values():
                if (n.get("tally") or ("mixer",))[0] != "level":
                    continue
                for f, p in n.get("flows") or []:
                    key = (f, p, n["tally"][1])
                    if key not in flow_colors:
                        try:
                            flow_colors[key] = self.flow_color(*key)
                        except Exception:
                            log.exception("AFV: flow tally read failed")
                            flow_colors[key] = UNKNOWN
        tallies = {}
        for c in consoles:
            for n in c["links"]["nodes"].values():
                if (n.get("tally") or ("mixer",))[0] != "level":
                    continue
                for ref, inp in n["sources"]:
                    key = (ref, inp, n["tally"][1])
                    if key not in tallies:
                        try:
                            tallies[key] = self.tally_color(*key)
                        except Exception:
                            log.exception("AFV: tally level read failed")
                            tallies[key] = UNKNOWN
        wanted = []
        for refs_fn, _cb in list(self.subscribers):
            try:
                w = {r for r in (refs_fn() or ()) if parse_ref(r)[0]}
            except Exception:
                log.exception("AFV: subscriber refs failed")
                w = set()
            wanted.append(w)
            refs |= w
        views = {ref: self._view(ref, now) for ref in sorted(refs)}
        for (_refs_fn, cb), w in zip(list(self.subscribers), wanted):
            if not w:
                continue
            try:
                cb({r: views.get(r, GONE) for r in w})
            except Exception:
                log.exception("AFV: subscriber callback failed")
        for ref in list(self._mixers):
            if ref not in refs:
                del self._mixers[ref]
        force, self.forced = self.forced, False
        alive = set()
        for c in consoles:
            cid = c["id"]
            alive.add(cid)
            st = self._consoles.setdefault(cid, {"vmid": c["vmid"], "label": c["label"], "reachable": None,
                                                 "last_push": None, "error": None, "pushes": 0})
            dt = c["links"].get("tally") or ("mixer", None)
            st.update(vmid=c["vmid"], label=c["label"], enabled=c["links"]["enabled"], mode=c["links"]["mode"],
                      tally="level:%s" % dt[1] if dt[0] == "level" else "mixer")
            if c.get("status") not in (None, "running"):
                st.update(reachable=False, error="container %s" % c.get("status"))
                self._last.pop(cid, None)
                continue
            want = desired_opens(c["links"], views, tallies=tallies, flow_colors=flow_colors, mixer_inputs=mixer_inputs)
            last = self._last.get(cid, {})
            resync = force or now >= self._resync_at.get(cid, 0.0)
            sets, new = plan_sets(c["links"], want, last, resync)
            st["open"] = sorted(n for n, v in new.items() if v)
            st["follows"] = {nid: [p or f for f, p in n.get("flows") or []] for nid, n in c["links"]["nodes"].items()
                             if n.get("flows")}
            st["held"] = sorted(n for n in c["links"]["nodes"] if n not in want)
            if not sets:
                continue
            ip = self.ip(c["vmid"])
            try:
                if not ip:
                    raise ConnectionError("no IP")
                code, body = self.http_post("http://%s:%d/set" % (ip, CONTROL_PORT), {"sets": sets}, CONSOLE_TIMEOUT_S)
                if code != 200:
                    raise RuntimeError("HTTP %s %s" % (code, (body or {}).get("error") or ""))
            except Exception as e:
                # ★ ÉCHEC = TOUT REPOUSSER au prochain tour : l'état de la console est inconnu (redémarrée,
                # document changé entre-temps…). Oublier `last` force le lot complet.
                self._last.pop(cid, None)
                self._resync_at[cid] = 0.0
                self.errors += 1
                self.last_error = "%s: %s" % (c["label"], e)
                if st.get("reachable") is not False:
                    log.warning("AFV: console %s (#%s) did not take the open/close batch: %s", c["label"], c["vmid"], e)
                st.update(reachable=False, error=str(e)[:200])
                continue
            self._last[cid] = new
            st.update(reachable=True, error=None, last_push=time.time(), pushes=st["pushes"] + 1)
            # Journal : les OUVERTURES / FERMETURES seulement, une fois chacune. La resynchronisation
            # (toutes les RESYNC_S) repousse le même `open` : ce n'est pas un nouveau fait, et un
            # oubli de `_last` après un échec ne doit pas réécrire tout l'état.
            done = self._journaled.setdefault(cid, {})
            changed = [s for s in sets if s["path"].endswith(".afv.open")
                       and done.get(s["path"]) is not s["value"]]
            if changed:
                for s in changed:
                    done[s["path"]] = s["value"]
                try:
                    self.journal(c["vmid"], changed)
                except Exception:
                    log.exception("AFV: journal line not written")
            if resync:
                self._resync_at[cid] = now + RESYNC_S
        for cid in list(self._consoles):
            if cid not in alive:
                del self._consoles[cid]
                self._last.pop(cid, None)
                self._journaled.pop(cid, None)
                self._resync_at.pop(cid, None)
        return {"consoles": len(consoles), "mixers": len(refs)}

    def status(self):
        with self.lock:
            return {"consoles": {k: dict(v) for k, v in self._consoles.items()},
                    "mixers": {k: {kk: vv for kk, vv in v.items() if kk not in ("since", "last_ok")}
                               for k, v in self._mixers.items()},
                    "ticks": self.ticks, "errors": self.errors, "last_error": self.last_error,
                    "running": _thread is not None and _thread.is_alive()}

    def resync(self):
        self.forced = True


OBSERVER = Observer()
_thread = None
_stop = threading.Event()


def _loop():
    while not _stop.is_set():
        try:
            OBSERVER.tick()
        except Exception as e:
            OBSERVER.errors += 1
            OBSERVER.last_error = "%s: %s" % (type(e).__name__, e)
            log.exception("AFV: observer pass failed")
        _stop.wait(POLL_S)


def start():
    """Lance l'observateur (contrôleur ACTIF seul, cf. main.py). Idempotent."""
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, daemon=True, name="afv-observer")
    _thread.start()
    log.info("AFV: observer started (poll %.2f s, resync %.1f s)", POLL_S, RESYNC_S)


def stop():
    _stop.set()


def subscribe(refs_fn, on_views):
    """Un autre suiveur du programme (groupes de lecture) s'abonne aux vues des mélangeurs : `refs_fn()` rend
    les références voulues ("role:…" / "uuid:…"), `on_views({ref: /state | UNKNOWN | GONE})` reçoit la vue à
    chaque passe (POLL_S). Idempotent par couple de fonctions."""
    with OBSERVER.lock:
        if (refs_fn, on_views) not in OBSERVER.subscribers:
            OBSERVER.subscribers.append((refs_fn, on_views))


# ═══ MÉLANGEURS PROPOSÉS À L'ÉCRAN ═════════════════════════════════════════════════════════════

def mixers():
    """[{ref, label, vmid, role, n_inputs, inputs: [{n, label}]}] — de quoi choisir une source dans la carte
    d'une tranche. Référence = l'emplacement si le mélangeur en sert un (survit au remplacement), sinon
    l'instance."""
    from app.database import db_get_containers, db_role_for_instance
    from app.numerotation import cle_input
    out = []
    for c in db_get_containers() or []:
        dc = _load(c.get("deploy_config"))
        if dc.get("type") != MIXER_TYPE:
            continue
        params = dc.get("params") or {}
        role = db_role_for_instance(c.get("instance_uuid")) if c.get("instance_uuid") else None
        ref = ("role:%s" % role["key"]) if role else ("uuid:%s" % c["instance_uuid"]) if c.get("instance_uuid") else None
        if not ref:
            continue                                   # sans identité stable : pas adressable
        n = int(params.get("n_inputs") or 2)
        labels = []
        for i in range(n):
            shm = str(params.get(cle_input(i)) or "")
            lab = ""
            try:                                       # port du projet du mélangeur, même entrée vide
                from app.tally import libelle_de, _label_ref_for
                ref = _label_ref_for(c, shm, slot=i)
                lab = (libelle_de(ref, 2) or "") if ref else ""
            except Exception:
                lab = ""
            labels.append({"n": i + 1, "label": lab or shm})
        out.append({"ref": ref, "label": (role or {}).get("label") or c.get("hostname") or str(c["vmid"]),
                    "vmid": c["vmid"], "role": (role or {}).get("key"), "n_inputs": n, "inputs": labels})
    return sorted(out, key=lambda m: m["label"].lower())


def catalog():
    """De quoi choisir et afficher ce qu'une tranche suit (fiche de la console) :
    {videos: [{ref, label}], parents: {flux audio: flux vidéo}, labels: {ref: libellé}}.
    `videos` = les flux VIDÉO produits par la flotte et les ports source de projet ("port:<id>") — les références du
    modèle de tally et de la page Libellés ; `parents` = le rattachement audio → vidéo de la page Libellés pour les
    flux audio produits (pour montrer « Source vidéo suivie : … (liée dans Libellés) »)."""
    from app.database import db_get_containers
    from app import plugins as _plg
    from app.tally import colonnes_de, parent_video_de, _labels_snapshot
    videos, audios = [], []
    for c in db_get_containers() or []:
        dc = _load(c.get("deploy_config"))
        typ = dc.get("type")
        if not typ or not _plg.is_plugin(typ):
            continue
        p = dc.get("params") or {}
        try:
            prods = (_plg.derive_wiring(typ, p.get("hostname") or c.get("hostname"), p) or {}).get("produces") or []
        except Exception:
            continue
        for x in prods:
            shm = (x.get("shm") or "").strip()
            if not shm:
                continue
            ess = x.get("essence") or "video"
            if ess == "video":
                videos.append((shm, c.get("hostname") or ""))
            elif ess == "audio":
                audios.append(shm)
    try:
        from app.database import db_project_ports
        for pt in db_project_ports(None) or []:
            if pt.get("kind") == "source":
                videos.append(("port:%s" % pt["id"], "%s / %s" % (pt.get("project_name") or pt.get("project_id"),
                                                                 pt.get("name") or "")))
    except Exception:
        pass
    snap = _labels_snapshot()
    known = {v for v, _ in videos} | set(audios)
    parents = {}
    for a in audios + [k for k, r in snap.items() if (r.get("parent_shm") or "").strip()]:
        pv = parent_video_de(a, snap, known | set(snap))
        if pv:
            parents[a] = pv
    seen, out = set(), []
    for ref, host in videos:
        if ref in seen:
            continue
        seen.add(ref)
        lab = ""
        try:                                           # le premier libellé SAISI (colonnes 2 à 9), sinon hôte · flux
            cols, _ = colonnes_de(ref, snap)
            lab = next((cols[k] for k in sorted(cols, key=int) if cols[k]), "")
        except Exception:
            pass
        out.append({"ref": ref, "label": lab or (host + " · " + ref if host else ref)})
    out.sort(key=lambda v: v["label"].lower())
    return {"videos": out, "parents": parents, "labels": {v["ref"]: v["label"] for v in out}}


# ═══ MACROS (fournisseur du cœur, app/core_plugins.py:CORE_PROVIDERS) ══════════════════════════
MACRO_PROVIDER = {
    "id": "afv",
    "label": "Audio suit la vidéo",
    "actions": [
        {"id": "console_enable", "label": "Activer / désactiver le suivi vidéo d'une console", "availability": "project",
         "params": [{"key": "console", "label": "Console", "type": "select", "options_hook": True},
                    {"key": "enabled", "label": "En service", "type": "bool", "default": "true"}]},
        {"id": "node_follow", "label": "Une tranche suit / ne suit plus la vidéo", "availability": "project",
         "params": [{"key": "node", "label": "Console · tranche", "type": "select", "options_hook": True},
                    {"key": "on", "label": "Suit la vidéo", "type": "bool", "default": "true"}]},
        {"id": "resync", "label": "Resynchroniser le suivi vidéo (toutes les consoles)", "availability": "system",
         "params": []},
    ],
    "states": [
        {"id": "consoles", "label": "Consoles qui suivent la vidéo", "type": "number"},
        {"id": "open_nodes", "label": "Tranches ouvertes par la vidéo", "type": "number"},
        {"id": "mixers_unreachable", "label": "Mélangeurs suivis injoignables", "type": "number"},
    ],
}


def macro_available():
    from app import plugins
    return bool(plugins.get(CONSOLE_TYPE)) and bool(plugins.get(MIXER_TYPE))


def _consoles_db(pid=None):
    from app.database import db_get_containers
    out = []
    for c in db_get_containers() or []:
        dc = _load(c.get("deploy_config"))
        if dc.get("type") != CONSOLE_TYPE or not c.get("instance_uuid"):
            continue
        if pid is not None and c.get("project_id") != pid:
            continue
        out.append((c, (dc.get("params") or {}).get(DOC_PARAM) or {}))
    return out


def action_options(action_id, key, pid=None):
    if action_id == "console_enable" and key == "console":
        return [{"value": c["instance_uuid"], "label": c.get("hostname") or str(c["vmid"])} for c, _ in _consoles_db(pid)]
    if action_id == "node_follow" and key == "node":
        out = []
        for c, doc in _consoles_db(pid):
            for coll in AFV_COLLS:
                for o in doc.get(coll) or []:
                    if isinstance(o, dict) and isinstance(o.get("afv"), dict) and \
                            (o["afv"].get("sources") or o["afv"].get("follow") or coll == "strips"):
                        out.append({"value": "%s/%s.%s" % (c["instance_uuid"], coll, o["id"]),
                                    "label": "%s · %s" % (c.get("hostname") or c["vmid"], o.get("label") or o["id"])})
        return out
    return []


def _post_console(instance_uuid, path, value, pid=None, actor=None):
    """POST /set d'un réglage AFV sur la console désignée par son instance, persisté comme un geste humain."""
    from app.database import db_container_by_instance
    from app import plugins, plugin_persist
    c = db_container_by_instance(instance_uuid)
    if not c:
        raise RuntimeError("console introuvable (%s)" % instance_uuid)
    if pid is not None and c.get("project_id") != pid:
        raise RuntimeError("cette console n'est pas dans le projet de la macro")
    ip = OBSERVER.ip(c["vmid"])
    if not ip:
        raise RuntimeError("IP de la console #%s introuvable" % c["vmid"])
    code, body = OBSERVER.http_post("http://%s:%d/set" % (ip, CONTROL_PORT), {"path": path, "value": value}, 5.0)
    if code != 200:
        raise RuntimeError("/set %s → HTTP %s %s" % (path, code, (body or {}).get("error") or ""))
    plugin_persist.after_post(c["vmid"], plugins.get(CONSOLE_TYPE) or {}, "/set", code)
    from app import ops_journal                    # geste d'une macro : journalisé comme tel
    ops_journal.record_post(c["vmid"], plugins.get(CONSOLE_TYPE) or {}, "/set", {"path": path, "value": value},
                            code, actor=actor)
    OBSERVER.resync()
    return {"ok": True}


def _truthy(v):
    return str(v).strip().lower() in ("1", "true", "yes", "oui", "on")


def run_action(action_id, params, ctx):
    pid = (ctx or {}).get("project_id")
    p = params or {}
    # Auteur du journal : la macro qui appelle (ctx.user = `_Run.user`) ; sans lui (shotbox, test
    # d'étape depuis l'éditeur), déduit du contexte de requête.
    from app import ops_journal
    actor = ops_journal.macro_actor((ctx or {}).get("user")) if (ctx or {}).get("user") else None
    if action_id == "console_enable":
        cons = str(p.get("console") or "").strip()
        if not cons:
            raise RuntimeError("console à choisir")
        return _post_console(cons, "afv.enabled", _truthy(p.get("enabled", "true")), pid, actor=actor)
    if action_id == "node_follow":
        cons, _, node = str(p.get("node") or "").partition("/")
        if not cons or "." not in node or node.split(".", 1)[0] not in AFV_COLLS:
            raise RuntimeError("tranche à choisir")
        return _post_console(cons, node + ".afv.on", _truthy(p.get("on", "true")), pid, actor=actor)
    if action_id == "resync":
        OBSERVER.resync()
        return {"ok": True}
    raise RuntimeError("action inconnue : %s" % action_id)


def read_state(state_id, ctx):
    s = OBSERVER.status()
    if state_id == "consoles":
        return len(s["consoles"])
    if state_id == "open_nodes":
        return sum(len(c.get("open") or []) for c in s["consoles"].values())
    if state_id == "mixers_unreachable":
        return sum(1 for m in s["mixers"].values() if not m.get("reachable"))
    return None
