"""Règles d'appartenance à une cohorte — implémentation unique.

`/config` (app.main._resolve_device_cohorts) et l'administration (postes
éligibles d'une campagne, aperçu d'un déploiement :
app.admin.services.campaigns) décident avec les mêmes fonctions, pour que le
compte affiché à l'admin ne dérive pas de ce que `/config` sert.

Une cohorte désigne des personnes, connues par leur adresse. Un poste sans
adresse n'appartient donc qu'aux cohortes « pourcentage », tirées sur
l'identifiant d'installation.

Module neutre : importable par app.main et app.admin.services sans cycle.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable

from . import update_rules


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

    config = config or {}
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except (ValueError, RecursionError):
            pass
    if not isinstance(config, dict):
        return _nobody, "config is not a JSON object"

    if ctype == "percentage":
        raw_percentage = config.get("percentage")
        if raw_percentage is None or raw_percentage == "":
            return _nobody, "percentage is missing"
        percentage = update_rules.cohort_percentage(raw_percentage)
        if percentage is None:
            return _nobody, "percentage is not an integer"

        def in_percentage(*, address, client_uuid, manual_member) -> bool:
            return update_rules.percentage_cohort_admits(client_uuid, percentage)
        return in_percentage, None

    if ctype == "email_pattern":
        raw_pattern = config.get("pattern")
        pattern = "" if raw_pattern is None else str(raw_pattern)
        if not pattern:
            return _nobody, "pattern is missing"
        try:
            compiled = re.compile(pattern, re.IGNORECASE)
        except Exception:
            # Pas seulement re.error : un compteur de répétition énorme lève
            # OverflowError, une imbrication profonde RecursionError.
            return _nobody, "pattern does not compile"

        def matches_pattern(*, address, client_uuid, manual_member) -> bool:
            address = str(address or "").strip()
            return bool(address) and compiled.match(address) is not None
        return matches_pattern, None

    if ctype == "keycloak_group":
        raw_group = config.get("group_name")
        if raw_group is None or not str(raw_group):
            return _nobody, "group_name is missing"
        # L'appartenance à un groupe Keycloak n'est pas encore évaluée.
        return _nobody, None

    return _nobody, None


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
