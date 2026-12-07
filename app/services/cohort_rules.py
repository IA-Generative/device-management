"""Règles d'appartenance à une cohorte — implémentation unique.

`/config` (app.main._resolve_device_cohorts) et l'administration (postes
éligibles d'une campagne, aperçu d'un déploiement :
app.admin.services.campaigns ; écran Cohortes ; fiche d'un poste) décident
avec les mêmes fonctions, pour que ce qu'affiche l'admin ne dérive pas de ce
que `/config` sert.

Un motif d'adresse couvre l'adresse entière, sans tenir compte de la casse.

Une cohorte désigne des personnes, connues par leur adresse : un poste sans
adresse n'appartient à aucune. Le pourcentage n'est plus une cohorte mais un
palier de campagne (app.services.update_rules).

Module neutre : importable par app.main et app.admin.services sans cycle.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable

# Type retiré : une cohorte « pourcentage » restée en base (un flag, une
# communication ou une expérimentation la vise encore) n'admet plus personne.
RETIRED_TYPE = "percentage"

# Une adresse membre tient en 255 caractères (cohort_members.identifier_value).
PATTERN_MAX_LENGTH = 255

# Les motifs (stables, journalisés) pour lesquels une config n'est pas lisible,
# tels que l'écran Cohortes les affiche.
_INCOMPLETE_LABELS = {
    "pattern is missing": "motif manquant",
    "pattern does not compile": "motif invalide",
    "group_name is missing": "groupe manquant",
    "config is not a JSON object": "configuration illisible",
}


def normalize_address(address) -> str:
    """L'adresse telle qu'on la compare : sans espaces autour, en minuscules."""
    return str(address or "").strip().lower()


def _nobody(*, address, client_uuid, manual_member) -> bool:
    return False


def _manual(*, address, client_uuid, manual_member) -> bool:
    return bool(manual_member) and bool(normalize_address(address))


def membership(ctype: str, config) -> tuple[Callable[..., bool], str | None]:
    """(admits, motif) pour une cohorte de type `ctype` et de config `config`.

    `admits(address=, client_uuid=, manual_member=)` dit si le poste appartient
    à la cohorte ; `manual_member` est la réponse de la table des membres pour
    l'adresse du poste (voir manual_cohorts_admitting, manual_member_addresses).

    `motif` est None, ou la raison (stable : journalisée et testée) pour
    laquelle la config n'est pas lisible pour ce type : la cohorte n'admet
    alors personne.
    """
    if ctype == "manual":
        return _manual, None
    if ctype == RETIRED_TYPE:
        return _nobody, None

    config = config or {}
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except (ValueError, RecursionError):
            pass
    if not isinstance(config, dict):
        return _nobody, "config is not a JSON object"

    if ctype == "email_pattern":
        matcher, reason = compile_pattern(config.get("pattern"))
        if reason:
            return _nobody, reason

        def matches_pattern(*, address, client_uuid, manual_member) -> bool:
            return matcher(address)
        return matches_pattern, None

    if ctype == "keycloak_group":
        raw_group = config.get("group_name")
        if raw_group is None or not str(raw_group):
            return _nobody, "group_name is missing"
        # L'appartenance à un groupe Keycloak n'est pas encore évaluée.
        return _nobody, None

    return _nobody, None


def compile_pattern(pattern) -> tuple[Callable[[str], bool] | None, str | None]:
    """(matcher, motif) pour un motif d'adresse.

    `matcher(adresse)` dit si le motif couvre l'adresse entière, sans espaces
    autour et sans tenir compte de la casse ; une adresse vide n'est couverte
    par rien. `motif` est None, ou la raison stable pour laquelle le motif est
    inutilisable (matcher est alors None). Un motif qui n'est pas du texte est
    lu comme son écriture.
    """
    pattern = "" if pattern is None else str(pattern)
    if not pattern:
        return None, "pattern is missing"
    try:
        compiled = re.compile(pattern, re.IGNORECASE)
    except Exception:
        # Pas seulement re.error : un compteur de répétition énorme lève
        # OverflowError, une imbrication profonde RecursionError.
        return None, "pattern does not compile"

    def matcher(address) -> bool:
        address = str(address or "").strip()
        return bool(address) and compiled.fullmatch(address) is not None
    return matcher, None


def pattern_refusal(pattern) -> str | None:
    """Pourquoi un formulaire refuse ce motif d'adresse, en français ; None s'il convient."""
    pattern = "" if pattern is None else str(pattern).strip()
    if not pattern:
        return "Motif d'adresse : saisissez une expression."
    if len(pattern) > PATTERN_MAX_LENGTH:
        return f"Motif d'adresse : {PATTERN_MAX_LENGTH} caractères au plus."
    _, reason = compile_pattern(pattern)
    if reason:
        return "Motif d'adresse : l'expression ne compile pas."
    return None


def incomplete_reason(ctype: str, config) -> str | None:
    """Pourquoi une cohorte n'admet personne faute de config lisible, tel que l'écran l'affiche."""
    _, reason = membership(ctype, config)
    return _INCOMPLETE_LABELS.get(reason) if reason else None


def manual_cohorts_admitting(cur, cohort_ids: list[int], address: str) -> set[int]:
    """Parmi les cohortes manuelles `cohort_ids`, celles dont `address` est membre."""
    address = normalize_address(address)
    if not cohort_ids or not address:
        return set()
    placeholders = ",".join(["%s"] * len(cohort_ids))
    # La comparaison se fait ici et non par lower() de PostgreSQL : son résultat
    # dépend de la locale de la base, et l'administration compare en Python.
    cur.execute(
        f"""
        SELECT cohort_id, identifier_value FROM cohort_members
        WHERE cohort_id IN ({placeholders}) AND identifier_type = 'email'
        """,
        list(cohort_ids),
    )
    return {cohort_id for cohort_id, member in cur.fetchall() if normalize_address(member) == address}


def manual_member_addresses(cur, cohort_id: int) -> frozenset[str]:
    """Adresses membres d'une cohorte manuelle, telles que normalize_address les rend."""
    cur.execute(
        "SELECT identifier_value FROM cohort_members WHERE cohort_id = %s AND identifier_type = 'email'",
        (cohort_id,),
    )
    return frozenset(normalize_address(row[0]) for row in cur.fetchall())
