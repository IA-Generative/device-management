"""Valeur d'un feature flag servie par /config, et d'où elle vient, sans base de données.

La fiche d'un poste explique la fusion que /config fait : gabarit, puis flag
forcé par l'admin, puis surcharges des cohortes du poste (false l'emporte).
Une couche bloquée par sa version minimale est écartée, avec sa raison.
"""
from __future__ import annotations

import pytest

from app.services import flag_rules

# (nom, valeur, version min. de la surcharge, version min. du flag, cohorte)
_OVERRIDES = [
    ("c", True, None, None, 1),
    ("d", True, None, None, 1),
    ("d", False, None, None, 2),
    ("e", True, "2.0", None, 1),
    ("f", False, None, "9.0", 2),
]
# (nom, valeur forcée, version min. du flag)
_FORCED = [("b", True, None), ("g", False, "2.0")]
_TEMPLATE = {"a": True, "b": False, "e": False}
_NAMES = {1: "pilotes", 2: "testeurs"}


def _explain(plugin_version="1.0", template=None, forced=None, overrides=None) -> dict:
    lines = flag_rules.explain(template_toggles=_TEMPLATE if template is None else template,
                               forced_rows=_FORCED if forced is None else forced,
                               override_rows=_OVERRIDES if overrides is None else overrides,
                               plugin_version=plugin_version, cohort_names=_NAMES)
    return {line["name"]: line for line in lines}


@pytest.mark.parametrize("plugin_version", ["1.0", "2.0", "10.0", ""])
def test_explain_matches_the_config_merge(plugin_version):
    merged = {**_TEMPLATE,
              **flag_rules.forced_values(_FORCED, plugin_version),
              **flag_rules.override_values(_OVERRIDES, plugin_version)}
    lines = _explain(plugin_version)
    assert sorted(lines) == ["a", "b", "c", "d", "e", "f", "g"]
    for name, line in lines.items():
        assert line["value"] == merged.get(name), name


def test_explain_names_the_source():
    lines = _explain("1.0")
    assert (lines["a"]["value"], lines["a"]["source"]) == (True, "gabarit")
    assert (lines["b"]["value"], lines["b"]["source"]) == (True, "forcé")
    assert (lines["c"]["value"], lines["c"]["source"], lines["c"]["cohorts"]) == (True, "cohorte", ["pilotes"])
    assert (lines["d"]["value"], lines["d"]["source"], lines["d"]["cohorts"]) == (False, "cohorte", ["testeurs"])
    assert any("pilotes" in reason for reason in lines["d"]["set_aside"])


def test_a_flag_known_only_by_a_set_aside_layer_has_no_value():
    line = _explain("1.0")["g"]
    assert (line["value"], line["source"]) == (None, "aucune")


def test_gated_layers_are_set_aside_with_their_reason():
    older = _explain("1.0")
    assert (older["e"]["value"], older["e"]["source"]) == (False, "gabarit")
    assert older["e"]["set_aside"] == ["surcharge de « pilotes » écartée : version minimale 2.0"]
    assert older["f"]["set_aside"] == ["surcharge de « testeurs » écartée : version minimale du flag 9.0"]
    assert older["g"]["set_aside"] == ["forçage écarté : version minimale du flag 2.0"]

    unknown = _explain("")
    assert unknown["e"]["set_aside"] == ["surcharge de « pilotes » écartée : version du plugin inconnue, "
                                         "version minimale 2.0"]

    newer = _explain("2.0")
    assert (newer["e"]["value"], newer["e"]["source"], newer["e"]["set_aside"]) == (True, "cohorte", [])


def test_short_rows_are_read():
    lines = _explain("1.0", forced=[("b", True)], overrides=[("c", False, None)])
    assert (lines["b"]["value"], lines["b"]["source"]) == (True, "forcé")
    assert (lines["c"]["value"], lines["c"]["source"], lines["c"]["cohorts"]) == (False, "cohorte", [])


@pytest.mark.parametrize("min_version, plugin_version, blocked", [
    (None, "", False), ("", "1.0", False), ("2.0", "", True), ("2.0", "1.9", True), ("2.0", "2.0", False),
])
def test_blocked_by_version(min_version, plugin_version, blocked):
    assert flag_rules.blocked_by_version(min_version, plugin_version) is blocked
