# SPDX-License-Identifier: GPL-3.0-or-later
"""Audio suit la vidéo (cf. services/audio/afv.py) : sources vidéo et mélangeurs proposés à la fiche d'une tranche, état de
l'observateur, resynchronisation forcée.

La CORRESPONDANCE ne passe pas par ici : elle vit dans le document de la console et s'écrit par
l'édition de structure (permission de la console), comme tout le reste du document."""
from flask import jsonify

from . import bp
from app.auth import require_login, require_perm
from .. import afv


@bp.route("/api/afv/mixers", methods=["GET"])
@require_login
def afv_mixers():
    return jsonify({"mixers": afv.mixers()})


@bp.route("/api/afv/status", methods=["GET"])
@require_login
def afv_status():
    return jsonify(afv.OBSERVER.status())


@bp.route("/api/afv/resync", methods=["POST"])
@require_perm("containers.deploy")
def afv_resync():
    afv.OBSERVER.resync()
    return jsonify({"ok": True})


@bp.route("/api/afv/catalog", methods=["GET"])
@require_login
def afv_catalog():
    """Sources vidéo proposées à « Suivre une source vidéo » et rattachements audio → vidéo de la page Libellés
    (2026-10-18) : cf. services/audio/afv.py:catalog."""
    return jsonify(afv.catalog())
