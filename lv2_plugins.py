# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""Third-party audio plugins distributed by the controller (decided 2026-10-17: no plugin in the runtime image) —
LV2 bundles, and since 2026-10-18 CLAP files and VST3 bundles (the console's plugin host serves the three formats,
host/src/plugin.rs). The module keeps its historical name; the library is one, whatever the format.

    upload: an archive (.zip / .tar.gz / .tar) of `*.lv2` / `*.vst3` folders and `*.clap` files, or ONE bare `.clap`
      -> import_archive: validated, extracted under LV2_DIR/<item> (+ index.json)
      -> sync_node / sync_all: copied on each node to `<media root>/.bobi/<format>/<item>` (the media volume is the
         only place the node agent accepts files; the dot folder is ignored by the media registry)
      -> containers whose manifest declares `lv2_volume` get the three folders READ-ONLY at /usr/local/lib/lv2,
         /usr/local/lib/clap, /usr/local/lib/vst3 (app/docker_compute.py), where the audio console's sandboxed plugin
         host finds them (LV2_PATH, CLAP_PATH, VST3_PATH). One folder PER FORMAT: lilv takes every entry of an LV2
         folder for a bundle and complains about the others (seen with `.sync.json`, 2026-10-17).

Item layouts (Linux conventions): `X.lv2/` holds manifest.ttl; `X.clap` is ONE shared object (ELF); `X.vst3/` holds
`Contents/x86_64-linux/<name>.so`. Validation refuses what could escape or surprise: links, devices, absolute paths,
`..`, hidden entries, files outside an item, an item that does not have its format's layout, more than MAX_FILES files
or MAX_BYTES bytes. The code inside a plugin is NOT trusted for all that: it only ever runs in the plugin host's sandbox.
"""
import hashlib
import io
import json
import logging
import os
import re
import shlex
import shutil
import tarfile
import threading
import time
import zipfile

from app import config

log = logging.getLogger(__name__)

LV2_DIR = os.path.join(config.BASE_DIR, "lv2_plugins")
FORMATS = ("lv2", "clap", "vst3")
NODE_RELS = {f: ".bobi/" + f for f in FORMATS}         # relative to the node's media root
NODE_REL = NODE_RELS["lv2"]
# Sync state of a node: NEXT TO the bundles' folder, never inside it — that folder is lilv's LV2 path in the
# containers, and a `.sync.json` there was taken for a bundle (every host logged "failed to open
# .sync.json/manifest.ttl", 2026-10-17). The old location is read once (no re-upload) and removed at the next sync.
NODE_STATE_REL = ".bobi/lv2.sync.json"
OLD_STATE_REL = NODE_REL + "/.sync.json"
CONTAINER_DIRS = {f: "/usr/local/lib/" + f for f in FORMATS}
CONTAINER_DIR = CONTAINER_DIRS["lv2"]
MAX_BYTES = 512 << 20
MAX_FILES = 5000
# Item names: letters, digits, . _ + - and SINGLE inner spaces (« Surge XT Effects.clap »); never a quote, a slash,
# a leading dot. The shell commands of sync_node quote names with single quotes.
_BUNDLE_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._+-]| (?! )){0,95}(?<! )\.(?:lv2|clap|vst3)$")
_ELF = b"\x7fELF"
_lock = threading.Lock()


class Lv2Error(ValueError):
    """`code` is an i18n code; `params` fill its message."""

    def __init__(self, code, **params):
        super().__init__(code)
        self.code, self.params = code, params


def format_of(name):
    """'lv2', 'clap' or 'vst3' from an item name (its extension)."""
    ext = str(name or "").rsplit(".", 1)[-1].lower()
    return ext if ext in FORMATS else "lv2"


def _index_path():
    return os.path.join(LV2_DIR, "index.json")


def bundles():
    """[{name, format, sha256, bytes, files, imported_at, imported_by}] sorted by name."""
    try:
        with open(_index_path()) as f:
            idx = json.load(f)
    except (OSError, ValueError):
        idx = {}
    return [dict(v, name=k, format=format_of(k)) for k, v in sorted(idx.items())]


def _write_index(idx):
    os.makedirs(LV2_DIR, exist_ok=True)
    tmp = _index_path() + ".part"
    with open(tmp, "w") as f:
        json.dump({k: {x: y for x, y in v.items() if x != "format"} for k, v in idx.items()}, f, indent=1, sort_keys=True)
    os.replace(tmp, _index_path())


def _members(data, filename):
    """[(relative path, bytes or None for a directory)] of the archive, refusing anything but plain files/dirs.
    A bare `.clap` (one shared object, not an archive) is its own single member."""
    out = []
    low = filename.lower()
    if low.endswith(".clap"):
        return [(os.path.basename(filename.replace("\\", "/")), data)]
    if low.endswith(".zip"):
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise Lv2Error("lv2.bad_archive")
        for zi in z.infolist():
            mode = (zi.external_attr >> 16) & 0o170000
            if mode not in (0, 0o100000, 0o040000):          # symlink, device, fifo…
                raise Lv2Error("lv2.bad_member", path=zi.filename)
            out.append((zi.filename, None if zi.is_dir() else z.read(zi)))
    elif low.endswith((".tar.gz", ".tgz", ".tar")):
        try:
            t = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
        except tarfile.TarError:
            raise Lv2Error("lv2.bad_archive")
        for ti in t.getmembers():
            if not (ti.isfile() or ti.isdir()):
                raise Lv2Error("lv2.bad_member", path=ti.name)
            out.append((ti.name, None if ti.isdir() else t.extractfile(ti).read()))
    else:
        raise Lv2Error("lv2.bad_archive_type")
    return out


def _split(path):
    """Archive path -> (item, inner path) with every refusal rule applied. Leading folders before the item are
    tolerated (an archive of `plugins/foo.lv2/…`). A `.clap` file is an item with an empty inner path."""
    parts = [p for p in path.replace("\\", "/").split("/") if p not in ("", ".")]
    if path.startswith("/") or any(p == ".." or p.startswith(".") for p in parts):
        raise Lv2Error("lv2.bad_member", path=path)
    for i, p in enumerate(parts):
        if p.lower().endswith((".lv2", ".clap", ".vst3")):
            if not _BUNDLE_RE.match(p):
                raise Lv2Error("lv2.bad_bundle_name", name=p)
            return p, "/".join(parts[i + 1:])
    return None, None


def _check_item(b, files):
    """The item has its format's layout (raises Lv2Error otherwise)."""
    fmt = format_of(b)
    if fmt == "lv2":
        if "manifest.ttl" not in files:
            raise Lv2Error("lv2.no_manifest", name=b)
    elif fmt == "clap":
        # ONE file: the shared object itself (a folder named .clap is the macOS layout, not Linux's)
        if set(files) != {""} or not files[""].startswith(_ELF):
            raise Lv2Error("lv2.clap_not_elf", name=b)
    else:
        sos = [k for k, v in files.items() if k.startswith("Contents/x86_64-linux/") and k.endswith(".so")
               and "/" not in k[len("Contents/x86_64-linux/"):] and v.startswith(_ELF)]
        if not sos:
            raise Lv2Error("lv2.vst3_no_linux_binary", name=b)


def import_archive(data, filename, user=""):
    """Validates and installs the items of an upload (an item already present is REPLACED). Returns the names
    installed. Raises Lv2Error (nothing installed) on any refusal."""
    if len(data) > MAX_BYTES:
        raise Lv2Error("lv2.too_big", max_mb=MAX_BYTES >> 20)
    members = _members(data, filename)
    if len(members) > MAX_FILES:
        raise Lv2Error("lv2.too_many_files", max=MAX_FILES)
    found, total = {}, 0
    for path, content in members:
        b, inner = _split(path)
        if b is None:
            if content is not None:
                raise Lv2Error("lv2.outside_bundle", path=path)
            continue
        if format_of(b) == "clap" and inner:
            raise Lv2Error("lv2.clap_not_elf", name=b)       # something INSIDE a .clap: not the Linux layout
        found.setdefault(b, {})
        if content is not None and (inner or format_of(b) == "clap"):
            total += len(content)
            found[b][inner] = content
    if total > MAX_BYTES:
        raise Lv2Error("lv2.too_big", max_mb=MAX_BYTES >> 20)
    if not found:
        raise Lv2Error("lv2.no_bundle")
    for b, files in found.items():
        _check_item(b, files)
    with _lock:
        idx = {x["name"]: {k: v for k, v in x.items() if k != "name"} for x in bundles()}
        os.makedirs(LV2_DIR, exist_ok=True)
        for b, files in found.items():
            stage = os.path.join(LV2_DIR, ".stage-" + b)
            _remove(stage)
            h = hashlib.sha256()
            for inner in sorted(files):
                dst = os.path.join(stage, inner) if inner else stage
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "wb") as f:
                    f.write(files[inner])
                os.chmod(dst, 0o644)
                h.update(inner.encode() + b"\0" + hashlib.sha256(files[inner]).digest())
            final = os.path.join(LV2_DIR, b)
            _remove(final)
            os.replace(stage, final)
            idx[b] = {"sha256": h.hexdigest(), "bytes": sum(len(c) for c in files.values()), "files": len(files),
                      "imported_at": int(time.time()), "imported_by": user}
        _write_index(idx)
    log.info("audio plugins: imported %s (by %s)", ", ".join(sorted(found)), user or "?")
    return sorted(found)


def _remove(path):
    """A file or a folder, gone (absent: nothing to do)."""
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, ignore_errors=True)
    elif os.path.lexists(path):
        os.unlink(path)


def delete(name):
    with _lock:
        idx = {x["name"]: {k: v for k, v in x.items() if k != "name"} for x in bundles()}
        if name not in idx:
            return False
        _remove(os.path.join(LV2_DIR, name))
        del idx[name]
        _write_index(idx)
    log.info("audio plugins: deleted %s", name)
    return True


# ---------------------------------------------------------------------------- nodes
def node_root(node):
    return (node.get("media_mount") or "/srv/mxl-media").rstrip("/")


def host_dir(node, fmt="lv2"):
    """Absolute folder of one format on the node, bind-mounted read-only by docker_compute."""
    return "%s/%s" % (node_root(node), NODE_RELS[fmt])


def container_mounts(node):
    """The read-only binds of a plugin-hosting container: one per format (docker_compute)."""
    return [{"host": host_dir(node, f), "container": CONTAINER_DIRS[f], "options": "ro"} for f in FORMATS]


def _node_state(node):
    from app import node_driver
    root = node_root(node)
    for rel in (NODE_STATE_REL, OLD_STATE_REL):          # the old place only until the next sync has run
        rc, out, _ = node_driver.host_exec(node, "cat %s 2>/dev/null" % shlex.quote("%s/%s" % (root, rel)), timeout=20)
        try:
            st = json.loads(out) if rc == 0 and out.strip() else None
        except ValueError:
            st = None
        if isinstance(st, dict):
            return st
    return {}


def sync_node(node):
    """Brings the node's folders to the controller's set: removes items gone or changed, uploads the missing
    ones, then records the state (NODE_STATE_REL, outside the folders the plugin host reads). Returns {ok, added,
    removed, error}."""
    from app import node_driver
    want = {b["name"]: b["sha256"] for b in bundles()}
    have = _node_state(node)
    added, removed = [], []
    stale = [b for b in have if want.get(b) != have.get(b)]
    for b in stale:
        if not _BUNDLE_RE.match(b):                      # never rm something we did not name ourselves
            continue
        rc, _, err = node_driver.host_exec(
            node, "rm -r -- %s" % shlex.quote("%s/%s" % (host_dir(node, format_of(b)), b)), timeout=60)
        if rc not in (0, 1):
            return {"ok": False, "added": added, "removed": removed, "error": "rm %s: %s" % (b, err[:200])}
        removed.append(b)
    root = node_root(node)
    # The media mount is a value typed by an administrator: every path is one quoted word.
    node_driver.host_exec(node, "mkdir -p %s && rm -f %s %s" % (
        " ".join(shlex.quote(host_dir(node, f)) for f in FORMATS),
        shlex.quote("%s/%s" % (root, NODE_STATE_REL)), shlex.quote("%s/%s" % (root, OLD_STATE_REL))), timeout=20)
    for b, sha in want.items():
        if have.get(b) == sha:
            continue
        src = os.path.join(LV2_DIR, b)
        rel_base = "%s/%s" % (NODE_RELS[format_of(b)], b)
        if os.path.isfile(src):                          # a .clap: one file
            todo = [(src, rel_base)]
        else:
            todo = [(os.path.join(dp, fn), "%s/%s" % (rel_base, os.path.relpath(os.path.join(dp, fn), src)))
                    for dp, _, files in os.walk(src) for fn in files]
        for full, rel in todo:
            with open(full, "rb") as f:
                ok, msg = node_driver.upload_file(node, rel, f, os.path.getsize(full), timeout=600)
            if not ok:
                return {"ok": False, "added": added, "removed": removed, "error": "%s: %s" % (rel, msg)}
        added.append(b)
    st = json.dumps(want, sort_keys=True).encode()
    ok, msg = node_driver.upload_file(node, NODE_STATE_REL, io.BytesIO(st), len(st), timeout=60)
    return {"ok": bool(ok), "added": added, "removed": removed, "error": None if ok else msg}


def sync_all():
    """{node name: sync_node result} for every node with an agent."""
    from app.database import db_get_nodes
    out = {}
    for n in db_get_nodes():
        if not (n.get("agent_url") or "").strip():
            continue
        try:
            out[n.get("name") or str(n.get("id"))] = sync_node(n)
        except Exception as e:                           # one dead node must not stop the others
            out[n.get("name") or str(n.get("id"))] = {"ok": False, "error": str(e)[:200]}
    return out


# ---------------------------------------------------------------------------- HA standby
# The standby controller gets the same set (app/ha.py pushes it over the mTLS replication channel when it
# changes): a promoted standby must not show an empty library, nor — at its first sync — remove from the nodes
# the plugins the consoles are using. Body = 4-byte big-endian length + index JSON + tar.gz of the items.
def digest():
    """Identity of the installed set (names + content hashes): what the active compares before pushing."""
    h = hashlib.sha256()
    for b in bundles():
        h.update(("%s\0%s\0" % (b["name"], b["sha256"])).encode())
    return h.hexdigest()


def pack():
    """(body bytes, digest) of the whole set, for the standby."""
    with _lock:
        idx = bundles()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            for b in idx:
                root = os.path.join(LV2_DIR, b["name"])
                if os.path.isfile(root):                 # a .clap: the file itself
                    t.add(root, arcname=b["name"], recursive=False)
                    continue
                for dirpath, dirs, files in os.walk(root):
                    dirs.sort()
                    for fn in sorted(files):
                        full = os.path.join(dirpath, fn)
                        t.add(full, arcname=os.path.relpath(full, LV2_DIR), recursive=False)
    meta = json.dumps(idx).encode()
    return len(meta).to_bytes(4, "big") + meta + buf.getvalue(), digest()


def mirror(body):
    """Standby side: makes the local set EXACTLY the active's — same validation as an upload, every bundle hash
    checked against the active's index, the others removed. Returns the names kept. Raises Lv2Error."""
    if len(body) < 4 or 4 + int.from_bytes(body[:4], "big") > len(body):
        raise Lv2Error("lv2.bad_archive")
    n = int.from_bytes(body[:4], "big")
    try:
        peer = {b["name"]: b for b in json.loads(body[4:4 + n]) if isinstance(b, dict) and b.get("name")}
    except (ValueError, TypeError):
        raise Lv2Error("lv2.bad_archive")
    names = import_archive(body[4 + n:], "ha.tar.gz", "ha") if peer else []
    if set(names) != set(peer):
        raise Lv2Error("lv2.ha_mismatch", name=", ".join(sorted(set(names) ^ set(peer))))
    with _lock:
        idx = {x["name"]: {k: v for k, v in x.items() if k != "name"} for x in bundles()}
        for b in list(idx):
            if b not in peer:
                _remove(os.path.join(LV2_DIR, b))
                del idx[b]
            elif idx[b]["sha256"] != peer[b].get("sha256"):
                raise Lv2Error("lv2.ha_mismatch", name=b)
            else:                                        # who installed it, and when: the active's record
                idx[b].update(imported_at=peer[b].get("imported_at"), imported_by=peer[b].get("imported_by"))
        _write_index(idx)
    log.info("lv2: mirrored from the active controller (%d bundles)", len(names))
    return sorted(names)


# ---------------------------------------------------------------------------- families (Settings filter)
# Which plugins a bundle holds, and their FAMILY, for the filter of Settings > Signal > Audio plugins. The console
# lists plugins with lilv inside its sandbox; the controller does not run lilv on third-party files, so it reads
# the Turtle itself with the small tokenizer below (data only: no code, no include, no network) and keeps two
# facts per plugin: its rdf:type list and its doap:name. The family rules are the audio console's table
# (manifest key `lv2_categories`, src/lv2_categories.json) — ONE table; `classify` below mirrors the console's
# src/plugin_catalog.py evaluation and tests/verif_plugins_categories.py checks both agree on real bundles.
# Not known here: the audio ports (a plugin without audio input is a generator in the console, by its ports).
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
DOAP_NAME = "http://usefulinc.com/ns/doap#name"
LV2_CORE = "http://lv2plug.in/ns/lv2core#"
_TOK = re.compile(r'''
    (?P<ws>\s+|\#[^\n]*)
  | (?P<lstr>"""(?:[^"\\]|\\.|"(?!""))*"""|\'\'\'(?:[^'\\]|\\.|'(?!''))*\'\'\')
  | (?P<str>"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')
  | (?P<iri><[^<>"{}|^`\\\s]*>)
  | (?P<at>@[A-Za-z]+(?:-[A-Za-z0-9]+)*)
  | (?P<dt>\^\^)
  | (?P<num>[+-]?(?:\d*\.\d+|\d+)(?:[eE][+-]?\d+)?)
  | (?P<punct>[;,.\[\]()])
  | (?P<pname>(?:[A-Za-z_][\w-]*(?:\.+[\w-]+)*)?:(?:[\w%-]+(?:[.:]+[\w%-]+)*)?|[A-Za-z_]\w*)
''', re.X)
TTL_MAX_BYTES = 4 << 20                 # one Turtle file read at most
_FAM = {"key": None, "table": None}
_FAM_CACHE = {}                         # (bundle, sha256) -> [{uri, name, classes, category}]


def _unescape(s):
    try:
        return s.encode("latin-1", "backslashreplace").decode("unicode_escape") if "\\" in s else s
    except UnicodeError:
        return s


def ttl_facts(text, facts):
    """Adds to `facts` {subject IRI: {"types": [...], "names": [(lang, name)]}} the rdf:type / doap:name triples
    whose subject is a named resource. Tolerant: an unexpected token skips to the end of its statement."""
    toks = []
    for m in _TOK.finditer(text):
        k = m.lastgroup
        if k != "ws":
            toks.append((k, m.group()))
    prefixes, base, n = {}, "", len(toks)

    def iri(tok):
        k, v = tok
        if k == "iri":
            v = v[1:-1]
            return v if (":" in v or not base) else base + v
        if k == "pname" and ":" in v and not v.startswith("_:"):
            p, _, local = v.partition(":")
            if p in prefixes:
                return prefixes[p] + local.replace("\\", "")
        return None

    class Bad(Exception):
        pass

    def obj(i, depth):
        """-> (index after the object, value): value = IRI / ('lit', text, lang) / None."""
        if i >= n:
            raise Bad()
        k, v = toks[i]
        if k == "punct" and v == "[":
            i = pol(i + 1, None, depth + 1)
            if i >= n or toks[i] != ("punct", "]"):
                raise Bad()
            return i + 1, None
        if k == "punct" and v == "(":
            i += 1
            while i < n and toks[i] != ("punct", ")"):
                i, _ = obj(i, depth + 1)
            return i + 1, None
        if k in ("str", "lstr"):
            q = 3 if k == "lstr" else 1
            text_, lang, i = _unescape(v[q:-q]), "", i + 1
            if i < n and toks[i][0] == "at":
                lang, i = toks[i][1][1:].lower(), i + 1
            elif i < n and toks[i][0] == "dt":
                i += 2
            return i, ("lit", text_, lang)
        if k in ("iri", "pname"):
            return i + 1, iri(toks[i]) if not (k == "pname" and v in ("true", "false")) else None
        if k == "num":
            return i + 1, None
        raise Bad()

    def pol(i, subj, depth):
        """predicateObjectList; records the triples of a NAMED top-level subject."""
        if depth > 32:
            raise Bad()
        while i < n and toks[i] not in (("punct", "."), ("punct", "]")):
            if toks[i] == ("punct", ";"):
                i += 1
                continue
            pred = RDF_TYPE if toks[i] == ("pname", "a") else iri(toks[i])
            if toks[i][0] not in ("iri", "pname"):
                raise Bad()
            i += 1
            while True:
                i, val = obj(i, depth)
                if subj is not None and depth == 0:
                    f = facts.setdefault(subj, {"types": [], "names": []})
                    if pred == RDF_TYPE and isinstance(val, str) and val not in f["types"]:
                        f["types"].append(val)
                    elif pred == DOAP_NAME and isinstance(val, tuple):
                        f["names"].append((val[2], val[1]))
                if i < n and toks[i] == ("punct", ","):
                    i += 1
                    continue
                break
        return i

    i = 0
    while i < n:
        k, v = toks[i]
        try:
            if k == "at" and v == "@prefix" and i + 2 < n:
                p = toks[i + 1][1].rstrip(":")
                u = toks[i + 2][1][1:-1] if toks[i + 2][0] == "iri" else ""
                prefixes[p] = u if (":" in u or not base) else base + u
                i += 3
                if i < n and toks[i] == ("punct", "."):
                    i += 1
                continue
            if k == "pname" and v.upper() == "PREFIX" and i + 2 < n:
                prefixes[toks[i + 1][1].rstrip(":")] = toks[i + 2][1][1:-1]
                i += 3
                continue
            if (k == "at" and v == "@base") or (k == "pname" and v.upper() == "BASE"):
                if i + 1 < n and toks[i + 1][0] == "iri":
                    base = toks[i + 1][1][1:-1]
                i += 2
                if i < n and toks[i] == ("punct", "."):
                    i += 1
                continue
            if k == "punct" and v == "[":
                i, _ = obj(i, 0)
                subj = None
            elif k in ("iri", "pname"):
                subj, i = iri(toks[i]), i + 1
            else:
                raise Bad()
            i = pol(i, subj, 0)
            if i < n and toks[i] == ("punct", "."):
                i += 1
            else:
                raise Bad()
        except (Bad, IndexError):
            i += 1
            while i < n and toks[i] != ("punct", "."):
                i += 1
            i += 1
    return facts


MODULEINFO_MAX_BYTES = 1 << 20


def _json5ish(text):
    """moduleinfo.json is written by the VST3 SDK's moduleinfotool as JSON5 (comments, trailing commas allowed):
    strip those two, then the standard parser. Data only."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
            out.append(c)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        else:
            out.append(c)
        i += 1
    return json.loads(re.sub(r",(\s*[\]}])", r"\1", "".join(out)))


def item_plugins(name, path):
    """[{uri, name, classes}] of an item of the library, whatever its format. The controller never RUNS plugin code:
    LV2 is read from its Turtle, VST3 from Contents/Resources/moduleinfo.json when the bundle ships one (VST SDK
    >= 3.7.5), CLAP has no metadata file — its plugins are known only once a console has listed them (its own
    sandbox), so the library shows the file with its name."""
    fmt = format_of(name)
    stem = name.rsplit(".", 1)[0]
    if fmt == "lv2":
        return bundle_plugins(path)
    if fmt == "vst3":
        try:
            with open(os.path.join(path, "Contents", "Resources", "moduleinfo.json"), "rb") as f:
                mi = _json5ish(f.read(MODULEINFO_MAX_BYTES).decode("utf-8", "replace"))
            out = []
            for c in (mi.get("Classes") or [])[:512]:
                if not isinstance(c, dict) or c.get("Category") != "Audio Module Class":
                    continue
                subs = c.get("Sub Categories") or []
                subs = subs.split("|") if isinstance(subs, str) else [str(s) for s in subs if isinstance(s, str)]
                out.append({"uri": "vst3:%s#%s" % (name, str(c.get("CID") or "")[:32]),
                            "name": str(c.get("Name") or stem)[:120], "classes": ["vst3:" + s for s in subs[:16] if s]})
            if out:
                return sorted(out, key=lambda p: p["name"].lower())
        except (OSError, ValueError, AttributeError, TypeError):
            pass
    return [{"uri": "%s:%s#" % (fmt, name), "name": stem, "classes": []}]


def bundle_plugins(path):
    """[{uri, name, classes}] of the plugins a bundle folder describes (every *.ttl read, bounded)."""
    facts = {}
    try:
        names = sorted(f for f in os.listdir(path) if f.endswith(".ttl"))[:MAX_FILES]
    except OSError:
        return []
    for fn in names:
        try:
            with open(os.path.join(path, fn), "rb") as f:
                ttl_facts(f.read(TTL_MAX_BYTES).decode("utf-8", "replace"), facts)
        except OSError:
            continue
    out = []
    for uri, f in facts.items():
        if not any(t.startswith(LV2_CORE) and t.endswith("Plugin") for t in f["types"]):
            continue
        nm = sorted(f["names"], key=lambda x: (x[0] not in ("", "en"), x[0]))
        out.append({"uri": uri, "name": nm[0][1] if nm else uri.rstrip("/#").rsplit("/", 1)[-1],
                    "classes": [t[len(LV2_CORE):] if t.startswith(LV2_CORE) else t for t in f["types"]
                                if not t.endswith("doap#Project")]})
    return sorted(out, key=lambda p: p["name"].lower())


def category_table():
    """The family rules of the installed plugin that declares `lv2_categories` in its manifest (the audio console),
    compiled; None when no such plugin is installed (the Settings page then shows no filter)."""
    from app import plugins
    path = None
    for m in list(plugins.REGISTRY.values()):
        rel = m.get("lv2_categories")
        d = m.get("_dir")
        if isinstance(rel, str) and d:
            p = os.path.realpath(os.path.join(d, rel))
            if p.startswith(os.path.realpath(d) + os.sep) and os.path.isfile(p):
                path = p
                break
    if not path:
        return None
    key = (path, os.path.getmtime(path))
    if _FAM["key"] != key:
        with open(path, encoding="utf-8") as f:
            t = json.load(f)
        rx = lambda s: re.compile(s, re.I)
        _FAM.update(key=key, table={
            "order": list(t["order"]), "strip_re": rx(t["channel_strip"]["name_re"]),
            "strip_uris": set(t["channel_strip"].get("uris") or []), "uris": [(rx(r), c) for r, c in t["uris"]],
            "classes": list(map(tuple, t["classes"])), "names": [(rx(r), c) for r, c in t["names"]],
            "generic": list(map(tuple, t["generic_classes"])), "formats": format_rules(t)})
    return _FAM["table"]


def format_rules(t):
    """CLAP features / VST3 sub-categories of the table, as the console reads them (prefixed, table order)."""
    return ([("clap:" + k, c) for k, c in t.get("clap_features") or []]
            + [("vst3:" + k, c) for k, c in t.get("vst3_subcategories") or []])


def classify(t, name, uri, classes, audio_in=1):
    """Family of one plugin — the SAME evaluation as plugins/audio_console/src/plugin_catalog.py:classify."""
    loc = set(c[len(LV2_CORE):] if c.startswith(LV2_CORE) else c for c in classes or [])
    name, uri = str(name or ""), str(uri or "")
    if not audio_in:
        return "generator"
    if uri in t["strip_uris"] or t["strip_re"].search(name):
        return "channel_strip"
    for r, c in t["uris"]:
        if r.search(uri):
            return c
    for k, c in t["classes"]:
        if k in loc:
            return c
    low = set(x.lower() for x in loc)
    for k, c in t.get("formats") or []:
        if k.lower() in low:
            return c
    for r, c in t["names"]:
        if r.search(name):
            return c
    for k, c in t["generic"]:
        if k in loc:
            return c
    return "utility"


def _families_path():
    # Dot file: never a bundle name (_BUNDLE_RE), never in an archive (_split refuses hidden entries), not synced.
    return os.path.join(LV2_DIR, ".families.json")


def families():
    """{"categories": [...] or None, "bundles": {bundle: [{uri, name, classes, category}]}} — each bundle read ONCE
    per content hash (LSP: 185 Turtle files, ~4 s), kept in memory and in LV2_DIR/.families.json (facts only: the
    family is recomputed from the table every time, so editing the table needs no re-read)."""
    t = category_table()
    with _lock:
        if not _FAM_CACHE:
            try:
                with open(_families_path()) as f:
                    _FAM_CACHE.update({tuple(k.split("\0", 1)): v for k, v in json.load(f).items() if "\0" in k})
            except (OSError, ValueError, AttributeError):
                pass
        dirty, out = False, {}
        for b in bundles():
            key = (b["name"], b.get("sha256") or "")
            if key not in _FAM_CACHE:
                _FAM_CACHE[key] = item_plugins(b["name"], os.path.join(LV2_DIR, b["name"]))
                dirty = True
            out[b["name"]] = [dict(p, category=classify(t, p["name"], p["uri"], p["classes"]) if t else None)
                              for p in _FAM_CACHE[key]]
        if dirty:
            keep = {"%s\0%s" % k: v for k, v in _FAM_CACHE.items() if k[0] in out}
            try:
                tmp = _families_path() + ".part"
                with open(tmp, "w") as f:
                    json.dump(keep, f)
                os.replace(tmp, _families_path())
            except OSError as e:
                log.warning("lv2: families cache not written: %s", e)
    return {"categories": t["order"] if t else None, "bundles": out}
