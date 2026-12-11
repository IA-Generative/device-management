"""Intégration (vrai Postgres) — cohortes qui suivent des groupes Keycloak.

Une cohorte `keycloak_group` n'admettait personne : le DM n'interrogeait jamais
Keycloak. Ses membres sont désormais lus dans Keycloak et rangés en base, où
`/config` les lit comme ceux d'une cohorte manuelle ; l'écran exclut, réintègre
et ajoute des adresses à la main.

Marqué `integration`. Même montage que tests/test_cohortes_pg.py.
"""
# ruff: noqa: F811 — les fixtures importées sont redéclarées en paramètres de test
from __future__ import annotations

import os

import pytest

from tests.test_cohortes_admin_pg import _insert
from tests.test_cohortes_pg import (  # noqa: F401 — fixtures pytest
    _ALICE,
    _REPO_ROOT,
    _load_migration,
    base,
)
from tests.test_deploy_guidance_pg import (  # noqa: F401 — fixtures pytest
    _db_url,
    mod,
    site,
)

pytestmark = pytest.mark.integration


def test_schema_sql_carries_the_statements_of_migration_018():
    migration = _load_migration("018_cohortes_keycloak.py", None)
    with open(os.path.join(_REPO_ROOT, "db", "schema.sql"), encoding="utf-8") as f:
        schema = " ".join(f.read().split())
    assert len(migration._STATEMENTS) == 3
    for statement in migration._STATEMENTS:
        assert " ".join(statement.split()) + ";" in schema


def test_member_rows_are_manual_by_default(base):
    cohort_id = _insert(base, "it-cohortes-origine", "manual", {})
    base.sql("INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value) VALUES (%s, 'email', %s)",
             (cohort_id, _ALICE))
    assert base.sql("SELECT source FROM cohort_members WHERE cohort_id = %s", (cohort_id,)) == [("manual",)]


def test_deleting_a_cohort_drops_its_exclusions_and_read_state(base):
    cohort_id = _insert(base, "it-cohortes-suivie", "keycloak_group", {"group_name": "pilotes"})
    base.sql("INSERT INTO cohort_exclusions (cohort_id, address) VALUES (%s, %s)", (cohort_id, _ALICE))
    base.sql("INSERT INTO cohort_keycloak_sync (cohort_id, synced_at) VALUES (%s, now())", (cohort_id,))

    base.sql("DELETE FROM cohorts WHERE id = %s", (cohort_id,))

    assert base.sql("SELECT count(*) FROM cohort_exclusions WHERE cohort_id = %s", (cohort_id,)) == [(0,)]
    assert base.sql("SELECT count(*) FROM cohort_keycloak_sync WHERE cohort_id = %s", (cohort_id,)) == [(0,)]
