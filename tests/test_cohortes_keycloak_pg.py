"""Intégration (vrai Postgres) — cohortes qui suivent des groupes Keycloak.

Une cohorte `keycloak_group` n'admettait personne : le DM n'interrogeait jamais
Keycloak. Ses membres sont désormais lus dans Keycloak et rangés en base, où
`/config` les lit comme ceux d'une cohorte manuelle ; l'écran exclut, réintègre
et ajoute des adresses à la main.

Marqué `integration`. Même montage que tests/test_cohortes_pg.py.
"""
# ruff: noqa: F811 — les fixtures importées sont redéclarées en paramètres de test
from __future__ import annotations

import logging
import os

import pytest

from tests.keycloak_utils import FakeKeycloak, group_id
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

_TREE = {
    "pilotes": {"members": ["alice@example.org", "bob@example.org"]},
    "dsi": {"members": ["chef@example.org"], "children": {
        "equipe-a": {"members": ["alice@example.org", "zoe@example.org"]}}},
}


@pytest.fixture
def keycloak(monkeypatch):
    from app.services import keycloak_groups
    try:
        yield FakeKeycloak(_TREE).install(monkeypatch)
    finally:
        keycloak_groups.set_transport_for_tests(None)


@pytest.fixture
def conn(base, _db_url):
    import psycopg2
    connection = psycopg2.connect(_db_url)
    try:
        yield connection
    finally:
        connection.close()


def _followed(*paths: str, include_subgroups: bool = False) -> dict:
    return {"groups": [{"id": group_id(path), "path": path} for path in paths],
            "include_subgroups": include_subgroups}


def _members(site, cohort_id: int) -> dict:
    """{adresse: origine} des membres de la cohorte."""
    return dict(site.sql("SELECT identifier_value, source FROM cohort_members WHERE cohort_id = %s", (cohort_id,)))


def _state(site, cohort_id: int) -> tuple | None:
    rows = site.sql("SELECT synced_at, error, error_at, missing_groups FROM cohort_keycloak_sync "
                    "WHERE cohort_id = %s", (cohort_id,))
    return rows[0] if rows else None


def _config(site, cohort_id: int) -> dict:
    [(config,)] = site.sql("SELECT config FROM cohorts WHERE id = %s", (cohort_id,))
    return config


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


def test_read_brings_new_members_in_and_takes_leavers_out(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", _followed("/pilotes"))

    first = cohort_sync.sync_cohort(conn, cohort)

    assert first == {"status": "done", "entered": 2, "left": 0, "missing": [], "error": None}
    assert _members(base, cohort) == {"alice@example.org": "keycloak", "bob@example.org": "keycloak"}
    synced_at, error, error_at, missing = _state(base, cohort)
    assert synced_at is not None and error is None and error_at is None and missing == []

    keycloak.set_tree({"pilotes": {"members": ["alice@example.org", "carl@example.org"]}})
    second = cohort_sync.sync_cohort(conn, cohort)

    assert (second["status"], second["entered"], second["left"]) == ("done", 1, 1)
    assert _members(base, cohort) == {"alice@example.org": "keycloak", "carl@example.org": "keycloak"}


@pytest.mark.parametrize("include_subgroups, expected", [
    (True, ["alice@example.org", "bob@example.org", "chef@example.org", "zoe@example.org"]),
    (False, ["alice@example.org", "bob@example.org", "chef@example.org"]),
])
def test_a_person_in_two_groups_counts_once(base, conn, keycloak, include_subgroups, expected):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group",
                     _followed("/pilotes", "/dsi", include_subgroups=include_subgroups))

    result = cohort_sync.sync_cohort(conn, cohort)

    assert result["entered"] == len(expected)
    assert sorted(_members(base, cohort)) == expected


def test_hand_added_row_survives_whatever_keycloak_says(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", _followed("/pilotes"))
    base.sql(_ADD_MEMBER, (cohort, "dora@example.org", "manual"))
    base.sql(_ADD_MEMBER, (cohort, "alice@example.org", "manual"))

    cohort_sync.sync_cohort(conn, cohort)
    keycloak.set_tree({"pilotes": {"members": []}})
    result = cohort_sync.sync_cohort(conn, cohort)

    assert (result["status"], result["left"]) == ("done", 1)
    assert _members(base, cohort) == {"dora@example.org": "manual", "alice@example.org": "manual"}


def test_other_case_of_a_hand_added_address_is_not_duplicated(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", _followed("/pilotes"))
    base.sql(_ADD_MEMBER, (cohort, "Alice@Example.org", "manual"))

    result = cohort_sync.sync_cohort(conn, cohort)

    assert result["entered"] == 1
    assert _members(base, cohort) == {"Alice@Example.org": "manual", "bob@example.org": "keycloak"}


def test_excluded_address_never_comes_back(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", _followed("/pilotes"))
    base.sql("INSERT INTO cohort_exclusions (cohort_id, address) VALUES (%s, %s)", (cohort, "bob@example.org"))

    for _ in range(2):
        result = cohort_sync.sync_cohort(conn, cohort)
        assert result["status"] == "done"
        assert _members(base, cohort) == {"alice@example.org": "keycloak"}

    assert base.sql("SELECT address FROM cohort_exclusions WHERE cohort_id = %s", (cohort,)) == [("bob@example.org",)]


@pytest.mark.parametrize("failing", ["/groups/g-pilotes/members", "/groups/g-dsi/members"],
                         ids=["premier-groupe", "second-groupe"])
def test_unavailable_keeps_the_list_and_records_the_error(base, conn, keycloak, caplog, failing):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", _followed("/pilotes", "/dsi"))
    cohort_sync.sync_cohort(conn, cohort)
    before = _members(base, cohort)
    read_at = _state(base, cohort)[0]

    keycloak.set_tree({"pilotes": {"members": ["nouvelle@example.org"]}, "dsi": {"members": ["nouveau@example.org"]}})
    keycloak.fail(failing, 503)
    with caplog.at_level(logging.WARNING):
        result = cohort_sync.sync_cohort(conn, cohort)

    message = "Réponse inattendue de Keycloak (503)."
    assert result == {"status": "failed", "entered": 0, "left": 0, "missing": [], "error": message}
    assert _members(base, cohort) == before
    synced_at, error, error_at, _ = _state(base, cohort)
    assert synced_at == read_at and error == message and error_at is not None
    assert len([r for r in caplog.records if r.levelno == logging.WARNING and "it-cohortes-groupe" in r.getMessage()
                and message in r.getMessage()]) == 1

    keycloak.failures.clear()
    assert cohort_sync.sync_cohort(conn, cohort)["status"] == "done"
    synced_at, error, error_at, _ = _state(base, cohort)
    assert synced_at > read_at and error is None and error_at is None
    assert sorted(_members(base, cohort)) == ["nouveau@example.org", "nouvelle@example.org"]


def test_failure_before_any_read_is_recorded_too(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", _followed("/pilotes"))
    keycloak.token_status = 401

    result = cohort_sync.sync_cohort(conn, cohort)

    assert result["status"] == "failed"
    synced_at, error, error_at, _ = _state(base, cohort)
    assert synced_at is None and error == "Keycloak a refusé le compte de service (401)." and error_at is not None
    assert _members(base, cohort) == {}


def test_missing_group_brings_nobody_and_is_recorded_while_others_count(base, conn, keycloak):
    from app.services import cohort_sync
    followed = _followed("/pilotes", "/dsi")
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", followed)
    base.sql(_ADD_MEMBER, (cohort, "dora@example.org", "manual"))
    cohort_sync.sync_cohort(conn, cohort)

    keycloak.set_tree({"dsi": _TREE["dsi"]})
    result = cohort_sync.sync_cohort(conn, cohort)

    assert (result["status"], result["missing"], result["left"]) == ("done", ["/pilotes"], 2)
    assert _members(base, cohort) == {"chef@example.org": "keycloak", "dora@example.org": "manual"}
    assert _state(base, cohort)[3] == ["/pilotes"]
    assert _config(base, cohort) == followed

    keycloak.set_tree({})
    result = cohort_sync.sync_cohort(conn, cohort)

    assert (result["status"], result["missing"]) == ("done", ["/pilotes", "/dsi"])
    assert _members(base, cohort) == {"dora@example.org": "manual"}

    keycloak.set_tree(_TREE)
    result = cohort_sync.sync_cohort(conn, cohort)

    assert (result["missing"], result["entered"]) == ([], 3)
    assert _state(base, cohort)[3] == []


@pytest.mark.parametrize("body", ["<html>maintenance</html>", '{"membres": []}'])
def test_unexpected_answer_keeps_the_list(base, conn, keycloak, body):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", _followed("/pilotes"))
    cohort_sync.sync_cohort(conn, cohort)

    keycloak.fail("/groups/g-pilotes/members", (200, body))
    result = cohort_sync.sync_cohort(conn, cohort)

    assert (result["status"], result["error"]) == ("failed", "Réponse inattendue de Keycloak (200).")
    assert sorted(_members(base, cohort)) == ["alice@example.org", "bob@example.org"]


@pytest.mark.parametrize("change", [
    "UPDATE cohorts SET config = '{\"groups\": [{\"id\": \"g-dsi\", \"path\": \"/dsi\"}]}' WHERE id = %s",
    "UPDATE cohorts SET type = 'manual', config = '{}' WHERE id = %s",
    "DELETE FROM cohorts WHERE id = %s",
], ids=["autres-groupes", "autre-type", "supprimee"])
def test_read_is_dropped_when_the_cohort_changed_meanwhile(base, conn, keycloak, change):
    from app.services import cohort_sync
    config = _followed("/pilotes")
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", config)
    reading = cohort_sync.read_groups(config)

    base.sql(change, (cohort,))
    with conn.cursor() as cur:
        applied = cohort_sync.apply(cur, cohort, reading, expected_config=config)
    conn.commit()

    assert reading.addresses == {"alice@example.org", "bob@example.org"}
    assert applied is None
    assert _members(base, cohort) == {} and _state(base, cohort) is None


def test_renamed_group_gets_its_new_path(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", _followed("/pilotes", include_subgroups=True))
    cohort_sync.sync_cohort(conn, cohort)

    keycloak.groups[group_id("/pilotes")].update(name="pionniers", path="/pionniers")
    result = cohort_sync.sync_cohort(conn, cohort)

    assert (result["status"], result["missing"]) == ("done", [])
    assert _config(base, cohort) == {"groups": [{"id": group_id("/pilotes"), "path": "/pionniers"}],
                                     "include_subgroups": True}
    assert sorted(_members(base, cohort)) == ["alice@example.org", "bob@example.org"]


def test_old_group_name_config_follows_the_top_level_group(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", {"group_name": "pilotes"})

    result = cohort_sync.sync_cohort(conn, cohort)

    assert (result["status"], result["entered"]) == ("done", 2)
    assert sorted(_members(base, cohort)) == ["alice@example.org", "bob@example.org"]
    assert _config(base, cohort) == _followed("/pilotes")


def test_only_a_keycloak_cohort_with_a_group_is_read(base, conn, keycloak):
    from app.services import cohort_sync
    manual = _insert(base, "it-cohortes-manuelle", "manual", {})
    without_group = _insert(base, "it-cohortes-sans-groupe", "keycloak_group", {})
    skipped = {"status": "skipped", "entered": 0, "left": 0, "missing": [], "error": None}

    assert cohort_sync.sync_cohort(conn, manual) == skipped
    assert cohort_sync.sync_cohort(conn, without_group) == skipped
    assert cohort_sync.sync_cohort(conn, 2_000_000_000) == skipped
    assert keycloak.requests == []
    assert _state(base, manual) is None and _state(base, without_group) is None


def test_state_tells_the_last_read_and_the_last_error(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", _followed("/pilotes", "/disparu"))
    with conn.cursor() as cur:
        assert cohort_sync.state(cur, cohort) is None
    cohort_sync.sync_cohort(conn, cohort)
    keycloak.fail("/groups/g-pilotes", 403)
    cohort_sync.sync_cohort(conn, cohort)

    with conn.cursor() as cur:
        state = cohort_sync.state(cur, cohort)
    conn.commit()

    assert state["synced_at"] is not None and state["error_at"] > state["synced_at"]
    assert state["error"] == "Le compte de service n'a pas les droits de lecture (403)."
    assert state["missing_groups"] == ["/disparu"]
