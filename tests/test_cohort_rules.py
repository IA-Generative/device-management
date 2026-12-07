"""Règles d'une cohorte par motif d'adresse, sans base de données.

Le motif couvre l'adresse entière : ancré au seul début, `.*@x\\.fr` admettait
aussi `bob@x.fr.autre.com`, et `alice` toute adresse qui commence par alice.
Les formulaires de l'administration refusent un motif que `/config` ne saurait
pas évaluer, et l'écran marque « incomplète » une cohorte dont la config ne
dit pas qui elle admet.
"""
from __future__ import annotations

import pytest

from app.services import cohort_rules


def _admits(pattern: str, address: str) -> bool:
    matcher, reason = cohort_rules.compile_pattern(pattern)
    assert reason is None
    return matcher(address)


@pytest.mark.parametrize("pattern, address, admitted", [
    (r".*@x\.fr", "bob@x.fr", True),
    (r".*@x\.fr", "bob@x.fr.autre.com", False),
    ("alice", "alice.martin@x.fr", False),
    ("alice", "alice", True),
    (r"ALICE@X\.FR", "alice@x.fr", True),
    (r".*@x\.fr", "  bob@x.fr  ", True),
    (r"a@x\.fr|b@x\.fr", "b@x.fr", True),
    (r"a@x\.fr|b@x\.fr", "b@x.fr.autre", False),
    (".*", "", False),
])
def test_pattern_must_cover_the_whole_address(pattern, address, admitted):
    assert _admits(pattern, address) is admitted


def test_membership_uses_the_whole_address_rule():
    admits, reason = cohort_rules.membership("email_pattern", {"pattern": r".*@x\.fr"})
    assert reason is None
    assert admits(address="bob@x.fr", client_uuid="", manual_member=False)
    assert not admits(address="bob@x.fr.autre.com", client_uuid="", manual_member=False)


@pytest.mark.parametrize("pattern, expected", [
    ("", "saisissez"),
    ("   ", "saisissez"),
    (None, "saisissez"),
    ("(", "ne compile pas"),
    ("a{99999999999}", "ne compile pas"),
    ("a" * 256, "255"),
])
def test_pattern_refusal_names_the_problem(pattern, expected):
    refusal = cohort_rules.pattern_refusal(pattern)
    assert refusal is not None and expected in refusal


@pytest.mark.parametrize("pattern", [r".*@x\.fr", "a" * 255])
def test_a_usable_pattern_is_not_refused(pattern):
    assert cohort_rules.pattern_refusal(pattern) is None


@pytest.mark.parametrize("ctype, config, reason", [
    ("email_pattern", {}, "motif manquant"),
    ("email_pattern", None, "motif manquant"),
    ("email_pattern", {"pattern": "("}, "motif invalide"),
    ("keycloak_group", {}, "groupe manquant"),
    ("email_pattern", "pas un objet", "configuration illisible"),
    ("manual", {}, None),
    ("percentage", {}, None),
    ("email_pattern", {"pattern": r".*@x\.fr"}, None),
    ("keycloak_group", {"group_name": "pilotes"}, None),
])
def test_incomplete_reason(ctype, config, reason):
    assert cohort_rules.incomplete_reason(ctype, config) == reason
