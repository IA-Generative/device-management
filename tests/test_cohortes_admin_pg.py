"""Intégration (vrai Postgres) — administrer les cohortes depuis l'écran, sans SQL.

L'écran Cohortes ne savait que créer une cohorte manuelle et lui ajouter des
membres : modifier une cohorte, en retirer un membre, créer une cohorte par
motif d'adresse ou supprimer une cohorte qui a servi passaient par SQL.

Marqué `integration`. Même montage que tests/test_cohortes_pg.py.
"""
# ruff: noqa: F811 — les fixtures importées sont redéclarées en paramètres de test
from __future__ import annotations

import json
import re

import pytest

from tests.test_cohortes_pg import (  # noqa: F401 — fixtures pytest
    _ALICE,
    _cohort_id,
    _create_cohort,
    base,
)
from tests.test_deploy_guidance_pg import (  # noqa: F401 — fixtures pytest
    _db_url,
    _page,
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


def _insert(site, name: str, type: str, config) -> int:
    [(cohort_id,)] = site.sql("INSERT INTO cohorts (name, description, type, config) "
                              "VALUES (%s, '', %s, %s) RETURNING id", (name, type, json.dumps(config)))
    return cohort_id


def _row(html: str, name: str) -> str:
    [row] = [r for r in re.findall(r"<tr>.*?</tr>", html, re.S) if f">{name}<" in r]
    return row


def _edit(site, cohort_id: int, **fields):
    _page(site, "/admin/cohorts")     # pose la session d'administration
    return site.http.post(f"/admin/cohorts/{cohort_id}", data=fields, follow_redirects=False)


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


def test_edit_changes_name_description_and_pattern(base):
    _create_cohort(base, "it-cohortes-motif", type="email_pattern", pattern=_PATTERN)
    cohort_id = _cohort_id(base, "it-cohortes-motif")
    res = _edit(base, cohort_id, name=" it-cohortes-motif-2 ", description="Agents de l'autre site",
                pattern=r".*@autre\.org")
    assert res.status_code == 303
    assert base.sql("SELECT name, description, type, config FROM cohorts WHERE id = %s", (cohort_id,)) == [
        ("it-cohortes-motif-2", "Agents de l'autre site", "email_pattern", {"pattern": r".*@autre\.org"})]
    [payload] = _audit(base, "cohort.update", cohort_id)
    assert payload["before"]["name"] == "it-cohortes-motif"
    assert payload["before"]["config"] == {"pattern": _PATTERN}
    assert payload["after"]["config"] == {"pattern": r".*@autre\.org"}


def test_edit_keeps_the_type(base):
    _create_cohort(base, "it-cohortes-motif", type="email_pattern", pattern=_PATTERN)
    cohort_id = _cohort_id(base, "it-cohortes-motif")
    assert _edit(base, cohort_id, name="it-cohortes-motif", type="manual", pattern=_PATTERN).status_code == 303
    assert base.sql("SELECT type FROM cohorts WHERE id = %s", (cohort_id,)) == [("email_pattern",)]


def test_edit_refuses_an_invalid_pattern(base):
    _create_cohort(base, "it-cohortes-motif", type="email_pattern", pattern=_PATTERN)
    cohort_id = _cohort_id(base, "it-cohortes-motif")
    assert "ne compile pas" in _detail(_edit(base, cohort_id, name="it-cohortes-motif", pattern="("), 400)
    assert base.sql("SELECT config FROM cohorts WHERE id = %s", (cohort_id,)) == [({"pattern": _PATTERN},)]


def test_retired_cohort_is_not_editable(base):
    cohort_id = _insert(base, "it-cohortes-retiree", "percentage", {"percentage": 10})
    assert "supprime" in _detail(_edit(base, cohort_id, name="it-cohortes-autre"), 400)
    assert base.sql("SELECT name FROM cohorts WHERE id = %s", (cohort_id,)) == [("it-cohortes-retiree",)]
    assert _audit(base, "cohort.update", cohort_id) == []


@pytest.mark.parametrize("type, config", [("keycloak_group", {"group_name": "pilotes"}), ("manual", {})])
def test_only_a_pattern_cohort_has_a_pattern(base, type, config):
    cohort_id = _insert(base, "it-cohortes-sans-motif", type, config)
    assert "motif" in _detail(_edit(base, cohort_id, name="it-cohortes-sans-motif", pattern=_PATTERN), 400)
    assert _edit(base, cohort_id, name="it-cohortes-renommee", description="d").status_code == 303
    assert base.sql("SELECT name, description, config FROM cohorts WHERE id = %s", (cohort_id,)) == [
        ("it-cohortes-renommee", "d", config)]


def test_edit_refuses_a_taken_name(base):
    _create_cohort(base, "it-cohortes-a")
    _create_cohort(base, "it-cohortes-b")
    cohort_id = _cohort_id(base, "it-cohortes-b")
    assert _detail(_edit(base, cohort_id, name="it-cohortes-a"), 400) == \
        "Une cohorte porte déjà ce nom : it-cohortes-a."
    assert _count(base, "it-cohortes-b") == 1


def test_editing_a_missing_cohort_is_404(base):
    [(missing,)] = base.sql("SELECT COALESCE(max(id), 0) + 1000 FROM cohorts")
    assert _edit(base, missing, name="it-cohortes-x").status_code == 404


@pytest.mark.parametrize("type, reason", [("email_pattern", "motif manquant"),
                                          ("keycloak_group", "groupe manquant")])
def test_incomplete_cohort_is_marked_with_its_reason(base, type, reason):
    cohort_id = _insert(base, "it-cohortes-vide", type, {})
    for html in (_row(_page(base, "/admin/cohorts"), "it-cohortes-vide"),
                 _page(base, f"/admin/cohorts/{cohort_id}")):
        assert "incomplète" in html and reason in html


def test_completing_the_pattern_removes_the_mark(base):
    cohort_id = _insert(base, "it-cohortes-vide", "email_pattern", {})
    assert _edit(base, cohort_id, name="it-cohortes-vide", pattern=_PATTERN).status_code == 303
    assert "incomplète" not in _page(base, f"/admin/cohorts/{cohort_id}")
    assert "incomplète" not in _row(_page(base, "/admin/cohorts"), "it-cohortes-vide")


def test_htmx_creation_answers_the_list_only(base):
    _page(base, "/admin/cohorts")
    res = base.http.post("/admin/cohorts", data={"name": "it-cohortes-htmx"},
                         headers={"HX-Request": "true"}, follow_redirects=False)
    assert res.status_code == 200
    assert 'id="cohort-list"' in res.text and ">it-cohortes-htmx<" in res.text
    assert "dm-page-title" not in res.text and "<html" not in res.text
    assert _create_cohort(base, "it-cohortes-sans-htmx").status_code == 303
