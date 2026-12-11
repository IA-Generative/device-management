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
    _cohort,
    _load_migration,
    base,
)
from tests.test_deploy_guidance_pg import (  # noqa: F401 — fixtures pytest
    _SLUG,
    _db_url,
    _page,
    fixt,
    mod,
    site,
)
from tests.test_fiche_poste_pg import (  # noqa: F401 — fixtures pytest
    _blocks,
    _connect,
    _features,
    device,
)

pytestmark = pytest.mark.integration

_PILOTES = {"groups": [{"id": "g-pilotes", "path": "/pilotes"}], "include_subgroups": False}

_ADD_MEMBER = ("INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value, source) "
               "VALUES (%s, 'email', %s, %s)")
_MARK_READ = "INSERT INTO cohort_keycloak_sync (cohort_id, synced_at) VALUES (%s, now())"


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


def test_config_and_admin_counts_admit_the_listed_address_of_a_keycloak_cohort(fixt, mod):
    from app.admin.services import campaigns
    _, artifact_id = fixt.version("1.0.0")
    alice = fixt.device("0.9.0", email="Alice@Example.org")
    bob = fixt.device("0.9.0", email="bob@example.org")
    without_address = fixt.device("0.9.0")
    cohort = _cohort(fixt.cur, "it-cohortes-groupe", "keycloak_group", _PILOTES)
    fixt.cur.execute(_ADD_MEMBER, (cohort, "alice@example.org", "keycloak"))
    fixt.cur.execute(_MARK_READ, (cohort,))

    reach = campaigns.campaign_reach(fixt.cur, fixt.campaign(artifact_id, target_cohort_id=cohort))

    assert cohort in mod._resolve_device_cohorts(fixt.cur, email="Alice@Example.org", client_uuid=alice)
    assert cohort not in mod._resolve_device_cohorts(fixt.cur, email="bob@example.org", client_uuid=bob)
    assert cohort not in mod._resolve_device_cohorts(fixt.cur, email="", client_uuid=without_address)
    assert reach["eligible"] == 1
    assert not any("Keycloak" in note for note in reach["notes"])


def test_keycloak_cohort_never_read_admits_nobody_and_says_so(fixt, mod):
    from app.admin.services import campaigns
    _, artifact_id = fixt.version("1.0.0")
    alice = fixt.device("0.9.0", email=_ALICE)
    never_read = _cohort(fixt.cur, "it-cohortes-groupe", "keycloak_group", _PILOTES)
    without_group = _cohort(fixt.cur, "it-cohortes-sans-groupe", "keycloak_group", {})

    def reach(cohort) -> dict:
        return campaigns.campaign_reach(fixt.cur, fixt.campaign(artifact_id, target_cohort_id=cohort))

    assert reach(never_read)["eligible"] == 0
    assert any("pas encore été lus" in note for note in reach(never_read)["notes"])
    assert reach(without_group)["eligible"] == 0
    assert any("n'a pas de groupe" in note for note in reach(without_group)["notes"])
    assert mod._resolve_device_cohorts(fixt.cur, email=_ALICE, client_uuid=alice) == []

    fixt.cur.execute(_ADD_MEMBER, (never_read, _ALICE, "manual"))

    assert reach(never_read)["eligible"] == 1
    assert any("pas encore été lus" in note for note in reach(never_read)["notes"])
    assert mod._resolve_device_cohorts(fixt.cur, email=_ALICE, client_uuid=alice) == [never_read]


def test_device_page_lists_the_keycloak_cohort_of_a_listed_address(base, device):
    member = _insert(base, "it-cohortes-groupe", "keycloak_group", _PILOTES)
    other = _insert(base, "it-cohortes-autre-groupe", "keycloak_group",
                    {"groups": [{"id": "g-dsi", "path": "/dsi"}], "include_subgroups": False})
    base.sql(_ADD_MEMBER, (member, _ALICE.upper(), "keycloak"))
    base.sql(_ADD_MEMBER, (other, "bob@example.org", "keycloak"))
    _connect(base, device)
    _features(base, device, email=_ALICE)

    block = _blocks(_page(base, f"/admin/devices/{device}"))[_SLUG]

    assert f'href="/admin/cohorts/{member}"' in block and "it-cohortes-groupe" in block
    assert f'/admin/cohorts/{other}"' not in block and "it-cohortes-autre-groupe" not in block
