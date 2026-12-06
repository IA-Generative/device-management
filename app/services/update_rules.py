"""Règles de la directive de mise à jour — implémentation unique.

`/config` (app.main._build_update_directive) et l'administration (postes
éligibles d'une campagne, app.admin.services.campaigns.campaign_reach)
décident avec les mêmes fonctions, pour que le compte affiché à l'admin ne
dérive pas de ce que `/config` sert (issue #132).

Module neutre : importable par app.main et app.admin.services sans cycle.
"""

from __future__ import annotations

import datetime
import hashlib
import time

from .cohort_rules import normalize_address
from .versions import update_sort_key

# Raisons renvoyées par decide_update (stables : affichées et testées).
UPDATE = "update"
ROLLBACK = "rollback"
NO_VERSION = "no_version"        # version installée inconnue du serveur
NO_TARGET = "no_target"          # campagne sans artefact / sans version
UP_TO_DATE = "up_to_date"        # déjà sur la version cible
AHEAD = "ahead"                  # version installée postérieure, pas de rollback

_UNKNOWN_VERSIONS = ("", "unknown", "0")


def decide_update(*, plugin_version: str, target_version: str,
                  is_experiment: bool = False, has_rollback: bool = False) -> tuple[str | None, str]:
    """(action, raison) pour un poste face à une campagne, hors cohorte et palier.

    action ∈ {"update", "rollback", None}. Campagne d'expérimentation : la cible
    est épinglée, servie dès que le poste n'y est pas (pas d'ordre exigé).
    Campagne ordinaire : servie si installée < cible, pré-versions comprises
    (« 0.24.0-rc.3 » < « 0.24.0 ») ; installée > cible → rollback s'il existe.
    """
    plugin_version = str(plugin_version or "").strip()
    target_version = str(target_version or "").strip()
    if plugin_version in _UNKNOWN_VERSIONS:
        return None, NO_VERSION
    if not target_version:
        return None, NO_TARGET
    if plugin_version == target_version:
        return None, UP_TO_DATE
    if is_experiment:
        return UPDATE, UPDATE
    installed, target = update_sort_key(plugin_version), update_sort_key(target_version)
    if installed < target:
        return UPDATE, UPDATE
    if installed == target:
        # Même version à l'écriture près (« 1.2.0 » / « 1.2.0+build ») : rien à servir.
        return None, UP_TO_DATE
    if has_rollback:
        return ROLLBACK, ROLLBACK
    return None, AHEAD


def current_rollout_percent(started_at, stages: list) -> int:
    """Pourcentage du palier en cours, d'après le temps écoulé depuis `started_at`."""
    if started_at is None:
        return 100
    if hasattr(started_at, "timestamp"):
        start_ts = started_at.timestamp()
    else:
        try:
            start_ts = datetime.datetime.fromisoformat(str(started_at)).timestamp()
        except Exception:
            return 100
    elapsed_hours = (time.time() - start_ts) / 3600
    cumulative_hours = 0
    for stage in stages:
        cumulative_hours += stage.get("duration_hours", 0)
        if elapsed_hours < cumulative_hours or stage.get("percent", 100) == 100:
            return stage.get("percent", 100)
    return 100


# Durée du palier écrit à côté de `fixed_percent` : cent ans. La version
# précédente ne connaît que `stages` et repasse à 100 % une fois les durées
# écoulées ; elle lit des campagnes à palier fixe pendant une montée de version
# et après un retour arrière.
FIXED_STAGE_HOURS = 876000


def fixed_stage_config(percent: int) -> dict | None:
    """`rollout_config` d'un palier fixe à `percent` %, qui ne s'élargit pas avec le temps.

    None à 100 % : une campagne sans palier.
    """
    if percent >= 100:
        return None
    percent = max(0, percent)
    return {"fixed_percent": percent,
            "stages": [{"percent": percent, "duration_hours": FIXED_STAGE_HOURS, "label": "Palier fixe"}]}


def fixed_stage_percent(rollout_config) -> int | None:
    """Pourcentage du palier fixe d'une campagne, ou None si elle n'en a pas."""
    if not isinstance(rollout_config, dict):
        return None
    fixed = rollout_config.get("fixed_percent")
    if isinstance(fixed, bool) or not isinstance(fixed, int):
        return None
    return max(0, min(100, fixed))


def campaign_rollout_percent(rollout_config, started_at) -> int:
    """Palier courant d'une campagne ; 100 sans déploiement progressif."""
    if not isinstance(rollout_config, dict):
        return 100
    fixed = fixed_stage_percent(rollout_config)
    if fixed is not None:
        return fixed
    stages = rollout_config.get("stages") or []
    if not stages:
        return 100
    return current_rollout_percent(started_at, stages)


def rollout_admits(address: str, percent: int) -> bool:
    """La personne est-elle dans le palier `percent` ?

    Le tirage porte sur l'adresse : deux installations d'une même personne
    reçoivent la même réponse. Sans adresse, pas de tirage : le poste n'est
    servi qu'à 100 %.
    """
    if percent >= 100:
        return True
    address = normalize_address(address)
    if not address:
        return False
    bucket = int(hashlib.md5(address.encode(), usedforsecurity=False).hexdigest()[:8], 16) % 100
    return bucket < percent
