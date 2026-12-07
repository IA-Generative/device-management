"""Valeur des feature flags servie par /config, et d'où elle vient.

/config fusionne, par précédence croissante : les featureToggles du gabarit,
les flags forcés par l'admin (`default_value` non NULL), puis les surcharges
des cohortes du poste, où false l'emporte. Une version minimale, sur le flag
ou sur la surcharge, écarte la couche quand la version du plugin est inconnue
ou plus ancienne. La fiche d'un poste explique la même fusion (`explain`).

Les lignes lues peuvent être plus courtes que le SELECT : les tests de
/config simulent la base avec des tuples réduits.
"""
from __future__ import annotations

from .versions import parse_version_tuple


def blocked_by_version(min_version, plugin_version) -> bool:
    """La version minimale écarte-t-elle la couche ? Version du plugin inconnue : oui."""
    if not min_version:
        return False
    if not plugin_version:
        return True
    return parse_version_tuple(plugin_version) < parse_version_tuple(min_version)


def fetch_forced_rows(cur, plugin_slug: str) -> list[tuple]:
    """(nom, valeur forcée, version min. du flag) des flags forcés du plugin et des flags globaux."""
    cur.execute(
        """
        SELECT name, default_value, min_plugin_version
        FROM feature_flags
        WHERE default_value IS NOT NULL
          AND deprecated = false
          AND plugin_slug IN ('', %s)
        """,
        [plugin_slug or ""],
    )
    return cur.fetchall()


def fetch_override_rows(cur, cohort_ids: list[int], plugin_slug: str) -> list[tuple]:
    """(nom, valeur, version min. de la surcharge, version min. du flag, cohorte) des surcharges des cohortes."""
    if not cohort_ids:
        return []
    placeholders = ",".join(["%s"] * len(cohort_ids))
    cur.execute(
        f"""
        SELECT ff.name, ffo.value, ffo.min_plugin_version, ff.min_plugin_version, ffo.cohort_id
        FROM feature_flag_overrides ffo
        JOIN feature_flags ff ON ff.id = ffo.feature_id
        WHERE ffo.cohort_id IN ({placeholders})
          AND ff.deprecated = false
          AND ff.plugin_slug IN ('', %s)
        """,
        [*cohort_ids, plugin_slug or ""],
    )
    return cur.fetchall()


def _column(row, index: int):
    return row[index] if len(row) > index else None


def _forced_block(row, plugin_version) -> str | None:
    """La version minimale du flag qui écarte ce forçage, ou None."""
    min_flag = _column(row, 2)
    return min_flag if blocked_by_version(min_flag, plugin_version) else None


def _override_block(row, plugin_version) -> tuple[str, str] | None:
    """(« du flag » ou « », version minimale) qui écarte cette surcharge, ou None."""
    min_flag, min_override = _column(row, 3), _column(row, 2)
    if blocked_by_version(min_flag, plugin_version):
        return " du flag", min_flag
    if blocked_by_version(min_override, plugin_version):
        return "", min_override
    return None


def forced_values(rows, plugin_version) -> dict[str, bool]:
    """Les forçages que la version du plugin n'écarte pas."""
    return {str(row[0]): bool(row[1]) for row in rows if _forced_block(row, plugin_version) is None}


def override_values(rows, plugin_version) -> dict[str, bool]:
    """Les surcharges que la version du plugin n'écarte pas ; entre cohortes, false l'emporte."""
    flags: dict[str, bool] = {}
    for row in rows:
        if _override_block(row, plugin_version) is None:
            flags[row[0]] = flags.get(row[0], True) and bool(row[1])
    return flags


def _set_aside(of_flag: str, minimum, plugin_version) -> str:
    unknown = "" if plugin_version else "version du plugin inconnue, "
    return f"{unknown}version minimale{of_flag} {minimum}"


def explain(*, template_toggles, forced_rows, override_rows, plugin_version,
            cohort_names: dict[int, str]) -> list[dict]:
    """Une ligne par flag du gabarit, forcé ou surchargé, triée par nom.

    `value` est celle que /config sert (None : le flag n'est pas servi) ;
    `source` dit quelle couche la donne : « gabarit », « forcé », « cohorte »
    ou « aucune » ; `cohorts` nomme les cohortes dont la surcharge la donne ;
    `set_aside` dit, en français, quelles couches ont été écartées et pourquoi.
    """
    template = template_toggles if isinstance(template_toggles, dict) else {}
    forced = forced_values(forced_rows, plugin_version)
    overrides = override_values(override_rows, plugin_version)
    served = {**template, **forced, **overrides}
    names = set(template) | {str(row[0]) for row in forced_rows} | {row[0] for row in override_rows}

    lines = []
    for name in sorted(names, key=str):
        set_aside = []
        for row in forced_rows:
            minimum = _forced_block(row, plugin_version) if str(row[0]) == name else None
            if minimum:
                set_aside.append("forçage écarté : " + _set_aside(" du flag", minimum, plugin_version))
        cohorts = []
        for row in override_rows:
            if row[0] != name:
                continue
            cohort = cohort_names.get(_column(row, 4), "cohorte inconnue")
            block = _override_block(row, plugin_version)
            if block:
                set_aside.append(f"surcharge de « {cohort} » écartée : " + _set_aside(*block, plugin_version))
            elif bool(row[1]) != overrides[name]:
                set_aside.append(f"surcharge de « {cohort} » écartée : une autre cohorte désactive ce flag")
            elif _column(row, 4) is not None:
                cohorts.append(cohort)
        if name in overrides:
            source = "cohorte"
        elif name in forced:
            source = "forcé"
        elif name in template:
            source = "gabarit"
        else:
            source = "aucune"
        lines.append({"name": name, "value": served.get(name), "source": source,
                      "cohorts": sorted(set(cohorts)), "set_aside": set_aside})
    return lines
