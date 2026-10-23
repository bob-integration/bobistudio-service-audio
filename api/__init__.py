# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""HTTP routes of the audio console service. Each module does `from . import bp` (as it did in app/routes/):
`bp` is the CORE blueprint, set by `services.audio.register_routes(bp)` before the modules are imported."""

import importlib

bp = None

# Imported on its own (a test importing one route module): loading the core routes registers the services, and
# our register_routes sets `bp` before importing the route modules. During the normal boot app.routes is already
# being imported (it is what calls register_routes), so this import returns at once.
importlib.import_module("app.routes")
