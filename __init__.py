# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Audio console service: the orchestrator side of the audio console, moved out of the core (2026-10-23).

What lives here is the part of the orchestrator that only exists FOR the audio console plugin:
    afv.py                  audio follows video (observer of the mixers, opens / closes console strips)
    console_tools.py        tool memories (common / personal libraries) and the per-operator clipboard
    console_operator.py     operator view: monitoring, screen, arrangements, selection (read by control_surface)
    console_layouts.py      layouts and arrangements storage
    console_synoptic.py     free synoptic layout
    console_library.py      Libraries page (favourites, tags, folders, uses, shares)
    console_fader_links.py  one-step fader start links (writes permanent triggers)
    fader_triggers.py       fader start poller (macro condition `kind: fader`)
    native_gui.py           native interfaces of the console's LV2 plugins (plugin_gui)
    lv2_plugins.py          third-party LV2 / CLAP / VST3 library distributed to the nodes
    api/                    the HTTP routes (same URLs as before the move)
    settings_lv2.html       Settings > Signal > Audio plugins (included by templates/settings.html)

What STAYS in the core: the generic, manifest-declared mechanisms the console uses but does not own
(plugin_persist, plugin_zones, param_tree_id, plugin_streams, plugin_shows, plugin_library, playout_groups,
macros) and the permissions `console.build` / `audio_plugins.manage` (app/auth.py).

★ THE CORE MUST RUN WITHOUT THIS SERVICE. Every core call into it imports `services.audio.<module>` lazily
and treats an ImportError as « no console feature » (no-op, empty list). Audio follows video stays a CORE
macro provider (`app/core_plugins.CORE_PROVIDERS` names `services.audio.afv`), so its action ids
(`afv.console_enable`, …) are unchanged and the macros already stored still resolve.

No Settings tab of its own (`tab_template` empty): the LV2 tab keeps its place in the Signal group.
"""
import importlib
import logging

log = logging.getLogger(__name__)

ROUTE_MODULES = ("console_zones_api", "afv_api", "lv2_api", "console_tools_api", "console_library_api",
                 "console_sources_api", "native_gui_api")


def register_routes(bp):
    """Routes of the audio console, on the core blueprint (same endpoints, same URLs as in app/routes/)."""
    from . import api
    api.bp = bp
    for name in ROUTE_MODULES:
        importlib.import_module(f"{__name__}.api.{name}")


def start():
    """Background work of the service. ACTIVE controller only (main.py calls it in the active branch,
    exactly where it started the AFV observer before the move): two observers would fight over the consoles."""
    from . import afv
    afv.start()
