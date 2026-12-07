"""Intégration (vrai Postgres) — administrer les cohortes depuis l'écran, sans SQL.

L'écran Cohortes ne savait que créer une cohorte manuelle et lui ajouter des
membres : modifier une cohorte, en retirer un membre, créer une cohorte par
motif d'adresse ou supprimer une cohorte qui a servi passaient par SQL.

Marqué `integration`. Même montage que tests/test_cohortes_pg.py.
"""
# ruff: noqa: F811 — les fixtures importées sont redéclarées en paramètres de test
from __future__ import annotations

import pytest

from tests.test_cohortes_pg import (  # noqa: F401 — fixtures pytest
    _ALICE,
    _cohort_id,
    _create_cohort,
    base,
)
from tests.test_deploy_guidance_pg import (  # noqa: F401 — fixtures pytest
    _db_url,
    mod,
    site,
)

pytestmark = pytest.mark.integration

_PATTERN = r".*@example\.org"


def _count(site, name: str) -> int:
    [(count,)] = site.sql("SELECT count(*) FROM cohorts WHERE name = %s", (name,))
    return count


def _audit(site, action: str, cohort_id: int) -> list:
    return [payload for (payload,) in site.sql(
        "SELECT payload FROM admin_audit_log WHERE action = %s AND resource_id = %s ORDER BY id",
        (action, str(cohort_id)))]


def _detail(res, status: int) -> str:
    assert res.status_code == status, res.text
    detail = res.json()["detail"]
    assert not detail.startswith(str(status))
    return detail


def test_screen_creates_an_address_pattern_cohort(base):
    res = _create_cohort(base, "it-cohortes-motif", type="email_pattern", pattern=f"  {_PATTERN}  ")
    assert res.status_code == 303
    cohort_id = _cohort_id(base, "it-cohortes-motif")
    assert base.sql("SELECT type, config FROM cohorts WHERE id = %s", (cohort_id,)) == [
        ("email_pattern", {"pattern": _PATTERN})]
    assert [p["type"] for p in _audit(base, "cohort.create", cohort_id)] == ["email_pattern"]


@pytest.mark.parametrize("pattern, refusal", [
    ("", "saisissez"),
    ("(", "ne compile pas"),
    ("a" * 256, "255"),
])
def test_invalid_pattern_is_refused_and_nothing_is_created(base, pattern, refusal):
    res = _create_cohort(base, "it-cohortes-motif", type="email_pattern", pattern=pattern)
    assert refusal in _detail(res, 400)
    assert _count(base, "it-cohortes-motif") == 0


def test_pattern_cohort_takes_no_members(base):
    res = _create_cohort(base, "it-cohortes-motif", type="email_pattern", pattern=_PATTERN, members=_ALICE)
    assert "membre" in _detail(res, 400)
    assert _count(base, "it-cohortes-motif") == 0


def test_name_is_stripped_and_checked(base):
    assert _create_cohort(base, "  it-cohortes-nom  ").status_code == 303
    assert _count(base, "it-cohortes-nom") == 1

    assert "nom" in _detail(_create_cohort(base, "   "), 400)
    too_long = "it-cohortes-" + "x" * 89
    assert "100" in _detail(_create_cohort(base, too_long), 400)
    assert _count(base, too_long) == 0

    taken = _create_cohort(base, "it-cohortes-nom", type="email_pattern", pattern=_PATTERN)
    assert _detail(taken, 400) == "Une cohorte porte déjà ce nom : it-cohortes-nom."
    assert _count(base, "it-cohortes-nom") == 1
