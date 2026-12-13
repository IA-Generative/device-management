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

# Les types dont la table des membres décide : la liste saisie à la main, et
# celle qu'une lecture de Keycloak range en base (app.services.cohort_sync).
MEMBER_LIST_TYPES = ("manual", "keycloak_group")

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

    config = _config_object(config)
    if config is None:
        return _nobody, "config is not a JSON object"

    if ctype == "email_pattern":
        matcher, reason = compile_pattern(config.get("pattern"))
        if reason:
            return _nobody, reason

        def matches_pattern(*, address, client_uuid, manual_member) -> bool:
            return matcher(address)
        return matches_pattern, None

    if ctype == "keycloak_group":
        groups, _ = keycloak_config(config)
        if not groups:
            return _nobody, "group_name is missing"
        return _manual, None

    return _nobody, None


def _config_object(config) -> dict | None:
    """La config en dictionnaire (lue du JSON s'il le faut), None si elle n'en est pas un."""
    config = config or {}
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except (ValueError, RecursionError):
            pass
    return config if isinstance(config, dict) else None


def keycloak_config(config) -> tuple[list[dict], bool]:
    """(groupes suivis, sous-groupes inclus) d'une cohorte Keycloak.

    Un groupe est {"id": son identifiant Keycloak ou None, "path": son chemin}.
    L'ancienne config {"group_name": "pilotes"} désigne le groupe de premier
    niveau /pilotes. Sans rien de lisible : ([], False).
    """
    config = _config_object(config)
    if config is None:
        return [], False
    include_subgroups = config.get("include_subgroups") is True
    if "groups" not in config:
        name = config.get("group_name")
        name = "" if name is None else str(name)
        if not name:
            return [], False
        return [{"id": None, "path": name if name.startswith("/") else "/" + name}], include_subgroups
    raw_groups = config["groups"]
    groups = []
    for entry in raw_groups if isinstance(raw_groups, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("path"), str) and entry["path"]:
            group_id = entry.get("id")
            groups.append({"id": group_id if isinstance(group_id, str) and group_id else None,
                           "path": entry["path"]})
    return groups, include_subgroups if groups else False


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
    """Parmi les cohortes à liste de membres `cohort_ids`, celles dont `address` est membre."""
    address = normalize_address(address)
    if not cohort_ids or not address:
        return set()
    placeholders = ",".join(["%s"] * len(cohort_ids))
    # La comparaison se fait ici et non par lower() de PostgreSQL : son résultat
    # dépend de la locale de la base, et l'administration compare en Python.
    # Une ligne lue dans Keycloak est rangée déjà normalisée : PostgreSQL ne
    # renvoie que celle de l'adresse, pas tout un annuaire à chaque appel. Il
    # parcourt encore les lignes de ces cohortes, faute d'index sur l'origine.
    cur.execute(
        f"""
        SELECT cohort_id, identifier_value FROM cohort_members
        WHERE cohort_id IN ({placeholders}) AND identifier_type = 'email'
          AND (source = 'manual' OR identifier_value = %s)
        """,
        [*cohort_ids, address],
    )
    return {cohort_id for cohort_id, member in cur.fetchall() if normalize_address(member) == address}


def manual_member_addresses(cur, cohort_id: int) -> frozenset[str]:
    """Adresses membres d'une cohorte à liste de membres, telles que normalize_address les rend."""
    cur.execute(
        "SELECT identifier_value FROM cohort_members WHERE cohort_id = %s AND identifier_type = 'email'",
        (cohort_id,),
    )
    return frozenset(normalize_address(row[0]) for row in cur.fetchall())
