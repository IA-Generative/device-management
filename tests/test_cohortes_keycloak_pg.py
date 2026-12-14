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
import re
import threading

import httpx
import pytest

from tests.keycloak_utils import CLIENT_SECRET, FakeKeycloak, group_id, set_setting
from tests.test_cohortes_admin_pg import (
    _audit,
    _detail,
    _edit,
    _htmx,
    _insert,
    _missing_id,
    _pages_line,
    _post,
    _row,
)
from tests.test_cohortes_pg import (  # noqa: F401 — fixtures pytest
    _ALICE,
    _add_members,
    _campaign_form,
    _cohort,
    _cohort_id,
    _create_cohort,
    _load_migration,
    base,
    targets,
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


def _excluded(site, cohort_id: int) -> dict:
    """{adresse: origine au moment de l'exclusion} des adresses exclues de la cohorte."""
    return dict(site.sql("SELECT address, source FROM cohort_exclusions WHERE cohort_id = %s", (cohort_id,)))


def _read_cohort(site, conn, name: str = "it-cohortes-groupe") -> int:
    """Une cohorte qui suit /pilotes, lue une fois : alice et bob en sont membres."""
    from app.services import cohort_sync
    cohort = _insert(site, name, "keycloak_group", _followed("/pilotes"))
    assert cohort_sync.sync_cohort(conn, cohort)["status"] == "done"
    return cohort


def _ticked(*paths: str) -> list[str]:
    """Les cases du sélecteur, telles que le formulaire les envoie."""
    return [f"{group_id(path)}|{path}" for path in paths]


def _named(site, name: str) -> int:
    [(count,)] = site.sql("SELECT count(*) FROM cohorts WHERE name = %s", (name,))
    return count


def _reinstate(site, cohort_id: int, *addresses: str, htmx: bool = False):
    send = _htmx if htmx else _post
    return send(site, f"/admin/cohorts/{cohort_id}/exclusions/reinstate", {"selected": list(addresses)})


def _shape(cur) -> dict:
    """Colonnes et contraintes des objets de la migration 018, tels que la base les porte."""
    cur.execute("""
        SELECT table_name, column_name, data_type, character_maximum_length, is_nullable, column_default
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND (table_name IN ('cohort_exclusions', 'cohort_keycloak_sync')
               OR (table_name = 'cohort_members' AND column_name = 'source'))
        ORDER BY table_name, column_name
    """)
    columns = cur.fetchall()
    cur.execute("""
        SELECT conrelid::regclass::text, conname, contype, pg_get_constraintdef(oid)
        FROM pg_constraint
        WHERE conrelid IN ('cohort_exclusions'::regclass, 'cohort_keycloak_sync'::regclass)
           OR (conrelid = 'cohort_members'::regclass AND conkey @> ARRAY[
                 (SELECT attnum FROM pg_attribute WHERE attrelid = 'cohort_members'::regclass AND attname = 'source')])
        ORDER BY 1, 2
    """)
    return {"columns": columns, "constraints": cur.fetchall()}


def test_a_base_built_by_migration_018_has_the_tables_of_one_built_from_schema_sql(conn):
    try:
        with conn.cursor() as cur:
            from_schema = _shape(cur)
            cur.execute("DROP TABLE cohort_exclusions")
            cur.execute("DROP TABLE cohort_keycloak_sync")
            cur.execute("ALTER TABLE cohort_members DROP COLUMN source")
            migration = _load_migration("018_cohortes_keycloak.py", cur)
            for statement in migration._STATEMENTS:
                cur.execute(statement)
            from_migration = _shape(cur)
    finally:
        conn.rollback()

    assert from_schema["columns"] and from_schema["constraints"]
    assert from_migration == from_schema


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


def test_config_and_admin_counts_never_call_keycloak(base, conn, keycloak):
    from app.admin.services import campaigns
    cohort = _read_cohort(base, conn)
    # La lecture a atteint le double : sans cet appel, les comptes ci-dessous ne prouveraient rien.
    assert keycloak.requests
    assert base.upload("1.0.0", target_mode="existing", cohort_id=str(cohort)).status_code == 303
    calls, tokens = len(keycloak.requests), keycloak.token_requests

    member = base.config_update("0.9.0", email="Alice@Example.org")
    outsider = base.config_update("0.9.0", email="chef@example.org")
    [(campaign_id,)] = base.sql("SELECT id FROM campaigns WHERE plugin_id = %s", (base.plugin_id,))
    with conn.cursor() as cur:
        reach = campaigns.campaign_reach(cur, campaign_id)

    assert member["target_version"] == "1.0.0" and outsider is None
    assert reach["eligible"] == 1
    assert (len(keycloak.requests), keycloak.token_requests) == (calls, tokens)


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
    # Une lecture de Keycloak range l'adresse en minuscules ; le poste la présente comme il veut.
    base.sql(_ADD_MEMBER, (member, _ALICE.lower(), "keycloak"))
    base.sql(_ADD_MEMBER, (other, "bob@example.org", "keycloak"))
    _connect(base, device)
    _features(base, device, email=_ALICE.upper())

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


def test_read_that_changes_the_members_leaves_one_log_line_with_its_counts(base, conn, keycloak, caplog):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", _followed("/pilotes"))

    with caplog.at_level(logging.INFO):
        cohort_sync.sync_cohort(conn, cohort)
        cohort_sync.sync_cohort(conn, cohort)

    lines = [r.getMessage() for r in caplog.records if "it-cohortes-groupe" in r.getMessage()]
    assert len(lines) == 1 and "2 entered, 0 left" in lines[0]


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


@pytest.mark.parametrize("path, include_subgroups, vanished", [
    ("/pilotes", False, "/groups/g-pilotes/members"),
    ("/dsi", True, "/groups/g-dsi-equipe-a/members"),
], ids=["groupe-disparu", "sous-groupe-disparu"])
def test_group_vanished_during_the_read_keeps_the_list_and_records_the_error(base, conn, keycloak, path,
                                                                            include_subgroups, vanished):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group",
                     _followed(path, include_subgroups=include_subgroups))
    assert cohort_sync.sync_cohort(conn, cohort)["status"] == "done"
    before = _members(base, cohort)
    read_at = _state(base, cohort)[0]

    keycloak.fail(vanished, 404)
    result = cohort_sync.sync_cohort(conn, cohort)

    message = "Un groupe Keycloak a changé pendant la lecture."
    assert result == {"status": "failed", "entered": 0, "left": 0, "missing": [], "error": message}
    assert _members(base, cohort) == before
    synced_at, error, error_at, missing = _state(base, cohort)
    assert synced_at == read_at and error == message and error_at is not None and missing == []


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


def test_admin_api_that_answers_404_everywhere_keeps_the_list(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _read_cohort(base, conn)
    keycloak.fail("/admin/", (404, "default backend - 404"))

    result = cohort_sync.sync_cohort(conn, cohort)

    assert result["status"] == "failed"
    assert _members(base, cohort) == {"alice@example.org": "keycloak", "bob@example.org": "keycloak"}
    _, error, _, missing = _state(base, cohort)
    assert error and missing == []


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


def test_the_three_removals_exclude_on_a_keycloak_cohort(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group",
                     _followed("/pilotes", "/dsi", include_subgroups=True))
    cohort_sync.sync_cohort(conn, cohort)
    members = f"/admin/cohorts/{cohort}/members"

    assert _post(base, f"{members}/remove", {"mode": "addresses", "addresses": "ALICE@example.org"}).status_code == 303
    preview = _htmx(base, f"{members}/preview", {"pattern": "bob@.*"})
    assert "bob@example.org" in preview.text and _excluded(base, cohort) == {"alice@example.org": "keycloak"}
    assert _post(base, f"{members}/remove", {"mode": "pattern", "pattern": "bob@.*"}).status_code == 303
    assert _post(base, f"{members}/remove-selected", {"selected": ["email:chef@example.org"]}).status_code == 303

    gone = {"alice@example.org": "keycloak", "bob@example.org": "keycloak", "chef@example.org": "keycloak"}
    assert _members(base, cohort) == {"zoe@example.org": "keycloak"}
    assert _excluded(base, cohort) == gone
    assert _audit(base, "cohort.remove_members", cohort) == [
        {"removed": 1, "mode": "addresses"}, {"removed": 1, "mode": "pattern"}, {"removed": 1, "mode": "selection"}]

    result = cohort_sync.sync_cohort(conn, cohort)

    assert (result["status"], result["entered"]) == ("done", 0)
    assert _members(base, cohort) == {"zoe@example.org": "keycloak"}
    listed, excluded = _page(base, f"/admin/cohorts/{cohort}").split("Exclus (3)")
    for address in gone:
        assert f"<code>{address}</code>" in excluded and f"<code>{address}</code>" not in listed
    assert "<code>zoe@example.org</code>" in listed


def test_excluding_one_spelling_of_an_address_takes_the_others_out_too(base, conn, keycloak):
    cohort = _read_cohort(base, conn)
    _page(base, "/admin/cohorts")
    _add_members(base, cohort, "Alice@Example.org")
    assert set(_members(base, cohort)) == {"alice@example.org", "Alice@Example.org", "bob@example.org"}

    res = _post(base, f"/admin/cohorts/{cohort}/members/remove-selected", {"selected": ["email:alice@example.org"]})

    assert res.status_code == 303
    assert _members(base, cohort) == {"bob@example.org": "keycloak"}
    assert _excluded(base, cohort) == {"alice@example.org": "manual"}


@pytest.mark.parametrize("type, config", [("manual", {}), ("email_pattern", {"pattern": ".*"})])
def test_removal_on_another_type_writes_no_exclusion(base, type, config):
    cohort = _insert(base, "it-cohortes-autre", type, config)
    base.sql(_ADD_MEMBER, (cohort, _ALICE, "manual"))

    res = _post(base, f"/admin/cohorts/{cohort}/members/remove", {"mode": "addresses", "addresses": _ALICE})

    assert res.status_code == 303
    assert _members(base, cohort) == {} and _excluded(base, cohort) == {}
    assert "Exclus (" not in _page(base, f"/admin/cohorts/{cohort}")


def test_reinstating_lifts_the_exclusion_and_reads_the_member_back(base, conn, keycloak):
    cohort = _read_cohort(base, conn)
    _post(base, f"/admin/cohorts/{cohort}/members/remove-selected", {"selected": ["email:alice@example.org"]})
    assert "alice@example.org" not in _members(base, cohort)

    res = _reinstate(base, cohort, "Alice@Example.org")

    assert res.status_code == 303
    assert _excluded(base, cohort) == {}
    assert _members(base, cohort) == {"alice@example.org": "keycloak", "bob@example.org": "keycloak"}
    assert _audit(base, "cohort.reinstate_members", cohort) == [{"reinstated": 1}]


def test_reinstating_one_address_leaves_the_other_exclusions_in_place(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _read_cohort(base, conn)
    _post(base, f"/admin/cohorts/{cohort}/members/remove-selected",
          {"selected": ["email:alice@example.org", "email:bob@example.org"]})
    assert _excluded(base, cohort) == {"alice@example.org": "keycloak", "bob@example.org": "keycloak"}

    res = _reinstate(base, cohort, "alice@example.org")

    assert res.status_code == 303
    assert _excluded(base, cohort) == {"bob@example.org": "keycloak"}
    assert _audit(base, "cohort.reinstate_members", cohort) == [{"reinstated": 1}]
    cohort_sync.sync_cohort(conn, cohort)
    assert _members(base, cohort) == {"alice@example.org": "keycloak"}


def test_reinstating_while_keycloak_is_down_waits_for_the_next_read(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _read_cohort(base, conn)
    _post(base, f"/admin/cohorts/{cohort}/members/remove-selected", {"selected": ["email:alice@example.org"]})
    keycloak.fail("/groups/", 503)

    res = _reinstate(base, cohort, "alice@example.org", htmx=True)

    assert res.status_code == 200 and 'id="cohort-members"' in res.text
    assert "1 adresse réintégrée." in res.text and "Réponse inattendue de Keycloak (503)." in res.text
    assert _excluded(base, cohort) == {} and "alice@example.org" not in _members(base, cohort)

    keycloak.failures.clear()
    cohort_sync.sync_cohort(conn, cohort)

    assert _members(base, cohort)["alice@example.org"] == "keycloak"


def test_reinstating_a_hand_added_address_makes_it_a_member_at_once(base, conn, keycloak):
    cohort = _read_cohort(base, conn)
    _page(base, "/admin/cohorts")
    _add_members(base, cohort, "dora@example.org")
    _post(base, f"/admin/cohorts/{cohort}/members/remove", {"mode": "addresses", "addresses": "dora@example.org"})
    assert _excluded(base, cohort) == {"dora@example.org": "manual"}
    keycloak.fail("/groups/", 503)

    res = _reinstate(base, cohort, "dora@example.org", htmx=True)

    assert res.status_code == 200 and "2 adresses" not in res.text
    assert _excluded(base, cohort) == {}
    assert _members(base, cohort)["dora@example.org"] == "manual"
    assert _row(res.text, "dora@example.org")


def test_empty_reinstatement_is_refused(base, conn, keycloak):
    cohort = _read_cohort(base, conn)

    assert "Cochez" in _detail(_post(base, f"/admin/cohorts/{cohort}/exclusions/reinstate", {}), 400)
    assert _reinstate(base, _missing_id(base), "alice@example.org").status_code == 404
    assert _audit(base, "cohort.reinstate_members", cohort) == []


def test_hand_addition_to_a_keycloak_cohort(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _read_cohort(base, conn)
    _page(base, "/admin/cohorts")

    res = _add_members(base, cohort, "dora@example.org")

    assert res.status_code == 303
    assert _audit(base, "cohort.add_members", cohort) == [{"added": 1}]
    cohort_sync.sync_cohort(conn, cohort)
    assert _members(base, cohort) == {"alice@example.org": "keycloak", "bob@example.org": "keycloak",
                                      "dora@example.org": "manual"}


def test_trial_invite_adds_by_hand_to_a_keycloak_cohort(base, conn, keycloak):
    cohort = _read_cohort(base, conn)
    assert base.upload("1.0.0", target_mode="existing", cohort_id=str(cohort)).status_code == 303
    base.sql("UPDATE campaigns SET is_experiment = true WHERE target_cohort_id = %s", (cohort,))
    [(version_id,)] = base.sql("SELECT version_id FROM campaigns WHERE target_cohort_id = %s", (cohort,))
    base.sql("UPDATE plugin_versions SET status = 'experimental' WHERE id = %s", (version_id,))
    invite = f"/admin/catalog/{base.plugin_id}/versions/{version_id}/invite"

    page = _page(base, f"/admin/catalog/{base.plugin_id}?tab=versions")
    res = _post(base, invite, {"emails": "dora@example.org"})

    assert f'action="{invite}"' in page
    assert res.status_code == 303, res.text
    assert _members(base, cohort)["dora@example.org"] == "manual"
    assert base.config_update("0.9.0", email="dora@example.org")["target_version"] == "1.0.0"


def test_trial_invite_refuses_a_keycloak_cohort_without_group(base, keycloak):
    cohort = _insert(base, "it-cohortes-sans-groupe", "keycloak_group", {})
    assert base.upload("1.0.0", target_mode="existing", cohort_id=str(cohort)).status_code == 303
    base.sql("UPDATE campaigns SET is_experiment = true WHERE target_cohort_id = %s", (cohort,))
    [(version_id,)] = base.sql("SELECT version_id FROM campaigns WHERE target_cohort_id = %s", (cohort,))
    base.sql("UPDATE plugin_versions SET status = 'experimental' WHERE id = %s", (version_id,))
    invite = f"/admin/catalog/{base.plugin_id}/versions/{version_id}/invite"

    page = _page(base, f"/admin/catalog/{base.plugin_id}?tab=versions")
    res = _post(base, invite, {"emails": "dora@example.org"})

    # Sans groupe, la cohorte n'admet personne : l'ajout serait annoncé et resterait sans effet.
    assert f'action="{invite}"' not in page and "est incomplète (groupe manquant)" in page
    assert "incomplète (groupe manquant)" in _detail(res, 409)
    assert _members(base, cohort) == {}


@pytest.mark.parametrize("function, argument", [
    # alice vient de Keycloak : l'ajouter à la main en ferait une adresse « ajoutée à la main ».
    ("add_members", [("email", "alice@example.org")]),
    ("remove_addresses", "alice@example.org"),
    # Pas de membre à exclure : aucune exclusion n'est écrite, seul le verrou peut bloquer.
    ("remove_addresses", "dora@example.org"),
], ids=["ajout-a-la-main", "exclusion", "retrait-sans-membre"])
def test_hand_change_waits_for_the_read_that_holds_the_cohort(base, conn, keycloak, _db_url, function, argument):
    import psycopg2

    from app.admin.services import cohorts as cohorts_svc
    from app.services import cohort_sync
    cohort = _read_cohort(base, conn)
    admin = psycopg2.connect(_db_url)
    try:
        with conn.cursor() as reading:
            applied = cohort_sync.apply(reading, cohort, cohort_sync.read_groups(_followed("/pilotes")),
                                        expected_config=_followed("/pilotes"))
        assert applied == (0, 0)
        with admin.cursor() as cur:
            cur.execute("SET lock_timeout = '200ms'")
            with pytest.raises(psycopg2.OperationalError, match="lock timeout"):
                getattr(cohorts_svc, function)(cur, cohort, argument)
    finally:
        admin.close()
        conn.rollback()


def test_adding_an_excluded_address_lifts_its_exclusion(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _read_cohort(base, conn)
    _post(base, f"/admin/cohorts/{cohort}/members/remove", {"mode": "addresses", "addresses": "bob@example.org"})
    assert _excluded(base, cohort) == {"bob@example.org": "keycloak"}

    res = _add_members(base, cohort, "Bob@Example.org")

    assert res.status_code == 303
    assert _excluded(base, cohort) == {}
    cohort_sync.sync_cohort(conn, cohort)
    assert _members(base, cohort) == {"alice@example.org": "keycloak", "Bob@Example.org": "manual"}


def test_adding_by_hand_an_address_keycloak_lists_keeps_it_after_it_leaves_the_group(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _read_cohort(base, conn)
    _page(base, "/admin/cohorts")

    res = _add_members(base, cohort, "alice@example.org")

    assert res.status_code == 303
    assert _members(base, cohort) == {"alice@example.org": "manual", "bob@example.org": "keycloak"}
    keycloak.set_tree({"pilotes": {"members": []}})
    cohort_sync.sync_cohort(conn, cohort)
    assert _members(base, cohort) == {"alice@example.org": "manual"}


def test_members_page_tells_the_origin_and_lists_the_excluded(base, conn, keycloak):
    cohort = _read_cohort(base, conn)
    _page(base, "/admin/cohorts")
    _add_members(base, cohort, "dora@example.org")
    _post(base, f"/admin/cohorts/{cohort}/members/remove", {"mode": "addresses", "addresses": "bob@example.org"})

    html = _page(base, f"/admin/cohorts/{cohort}")
    listed, excluded = html.split("Exclus (1)")

    assert "<th>Origine</th>" in listed
    assert "Keycloak" in _row(listed, "alice@example.org") and "à la main" not in _row(listed, "alice@example.org")
    assert "ajoutée à la main" in _row(listed, "dora@example.org")
    assert 'name="members"' in listed
    assert 'name="selected" value="bob@example.org"' in excluded
    assert f'hx-post="/admin/cohorts/{cohort}/exclusions/reinstate"' in html

    manual = _insert(base, "it-cohortes-manuelle", "manual", {})
    base.sql(_ADD_MEMBER, (manual, _ALICE, "manual"))
    assert "<th>Origine</th>" not in _page(base, f"/admin/cohorts/{manual}")


_AGENTS = [f"agent{n:03d}@example.org" for n in range(120)]


def _keycloak_cohort_of_120(site, conn, keycloak) -> int:
    keycloak.set_tree({"pilotes": {"members": _AGENTS}})
    return _read_cohort(site, conn)


def _manual_cohort_of_120(site, conn, keycloak) -> int:
    _create_cohort(site, "it-cohortes-manuelle", type="manual", members="\n".join(_AGENTS))
    return _cohort_id(site, "it-cohortes-manuelle")


@pytest.mark.parametrize("crowded", [_keycloak_cohort_of_120, _manual_cohort_of_120],
                         ids=["keycloak", "manual"])
def test_page_counts_every_member_beyond_the_addresses_it_lists(base, conn, keycloak, crowded):
    cohort = crowded(base, conn, keycloak)

    html = _page(base, f"/admin/cohorts/{cohort}")

    assert "Membres (120)" in html
    assert html.count('name="selected" value="email:') == 100
    assert "1 à 100 sur 120 adresses" in html


def test_sync_and_reinstatement_answer_the_first_page(base, conn, keycloak):
    cohort = _keycloak_cohort_of_120(base, conn, keycloak)

    synced = _htmx(base, f"/admin/cohorts/{cohort}/sync", {})
    assert _pages_line(synced.text) == "1 à 100 sur 120 adresses Suivant"

    assert _post(base, f"/admin/cohorts/{cohort}/members/remove",
                 {"mode": "addresses", "addresses": _AGENTS[0]}).status_code == 303
    reinstated = _reinstate(base, cohort, _AGENTS[0], htmx=True)
    assert _pages_line(reinstated.text) == "1 à 100 sur 120 adresses Suivant"


def test_forms_of_a_keycloak_cohort_show_their_refusal(base, conn, keycloak):
    cohort = _read_cohort(base, conn)
    _post(base, f"/admin/cohorts/{cohort}/members/remove", {"mode": "addresses", "addresses": "bob@example.org"})

    html = _page(base, f"/admin/cohorts/{cohort}")
    forms = re.findall(r'<form\b[^>]*hx-(?:post|delete)="/admin/cohorts[^"]*"[^>]*>', html, re.S)

    assert any("exclusions/reinstate" in form for form in forms)
    assert any(f'hx-post="/admin/cohorts/{cohort}/sync"' in form for form in forms)
    assert all("data-refusal-alert" in form for form in forms), forms


def test_creation_form_offers_the_keycloak_type(base):
    form = _page(base, "/admin/cohorts").split('hx-post="/admin/cohorts"')[1].split("</form>")[0]

    assert re.findall(r'<option value="([a-z_]+)"', form) == ["manual", "email_pattern", "keycloak_group"]
    [row] = re.findall(r'<div\b[^>]*data-for-type="keycloak_group"[^>]*>', form)
    assert 'data-groups-url="/admin/cohorts/keycloak-groups"' in row and "hidden" in row


def test_picker_lists_the_groups_of_the_realm_indented_with_their_path(base, keycloak):
    html = _page(base, "/admin/cohorts/keycloak-groups")

    labels = re.findall(r'<label\b([^>]*)data-group\b[^>]*>\s*<input type="checkbox" name="groups" '
                        r'value="([^"]+)"([^>]*)>\s*([^<]+?)\s*</label>', html)
    assert [(value, text) for _, value, _, text in labels] == [
        ("g-pilotes|/pilotes", "/pilotes"), ("g-dsi|/dsi", "/dsi"), ("g-dsi-equipe-a|/dsi/equipe-a", "/dsi/equipe-a")]
    assert ["padding-left: 1.25rem" in attrs for attrs, _, _, _ in labels] == [False, False, True]
    assert not any("checked" in rest for _, _, rest, _ in labels)
    assert 'name="groups_loaded"' in html and "data-group-filter" in html
    assert re.search(r'<input type="checkbox" name="include_subgroups"[^>]*>', html).group(0).count("checked") == 0
    assert "<html" not in html


def test_picker_says_when_the_service_account_is_missing(base, keycloak, monkeypatch):
    set_setting(monkeypatch, "keycloak_groups_client_secret", "")

    html = _page(base, "/admin/cohorts/keycloak-groups")

    assert "Le compte de service Keycloak n'est pas configuré sur ce déploiement" in html.replace("&#39;", "'")
    assert 'name="groups"' not in html and 'name="groups_loaded"' not in html
    assert keycloak.requests == []


def test_picker_says_when_keycloak_does_not_answer(base, keycloak):
    keycloak.fail("/groups", httpx.ConnectError("connexion refusée"))

    html = _page(base, "/admin/cohorts/keycloak-groups")

    assert "Keycloak est injoignable." in html and "Réessayez" in html
    assert 'name="groups"' not in html and 'name="groups_loaded"' not in html


def test_creating_a_keycloak_cohort_reads_its_members_at_once(base, keycloak):
    res = _create_cohort(base, "it-cohortes-groupe", type="keycloak_group",
                         groups=_ticked("/pilotes", "/pilotes", "/dsi"))

    assert res.status_code == 303
    cohort = _cohort_id(base, "it-cohortes-groupe")
    assert base.sql("SELECT type, config FROM cohorts WHERE id = %s", (cohort,)) == [
        ("keycloak_group", _followed("/pilotes", "/dsi"))]
    assert _members(base, cohort) == {"alice@example.org": "keycloak", "bob@example.org": "keycloak",
                                      "chef@example.org": "keycloak"}
    synced_at, error, _, missing = _state(base, cohort)
    assert synced_at is not None and error is None and missing == []
    assert _audit(base, "cohort.create", cohort) == [{"name": "it-cohortes-groupe", "type": "keycloak_group"}]


def test_subgroups_option_is_stored_and_applied(base, keycloak):
    res = _create_cohort(base, "it-cohortes-groupe", type="keycloak_group", groups=_ticked("/dsi"),
                         include_subgroups="1")

    assert res.status_code == 303
    cohort = _cohort_id(base, "it-cohortes-groupe")
    assert _config(base, cohort) == _followed("/dsi", include_subgroups=True)
    assert sorted(_members(base, cohort)) == ["alice@example.org", "chef@example.org", "zoe@example.org"]


@pytest.mark.parametrize("fields, refusal", [
    ({}, "cochez au moins un groupe"),
    ({"groups": ["sans-separateur", "|/pilotes", "g-pilotes|"]}, "cochez au moins un groupe"),
    ({"groups": ["g-disparu|/disparu", "g-pilotes|/pilotes"]}, "Groupe introuvable dans Keycloak : /disparu."),
    ({"groups": ["g-pilotes|/pilotes"], "members": _ALICE}, "sans membres"),
])
def test_creation_is_refused_without_a_group_or_with_a_vanished_group(base, keycloak, fields, refusal):
    res = _create_cohort(base, "it-cohortes-groupe", type="keycloak_group", **fields)

    assert refusal in _detail(res, 400)
    assert _named(base, "it-cohortes-groupe") == 0


def test_creation_is_refused_without_a_service_account_and_other_types_still_work(base, keycloak, monkeypatch):
    set_setting(monkeypatch, "keycloak_groups_client_id", "")

    res = _create_cohort(base, "it-cohortes-groupe", type="keycloak_group", groups=_ticked("/pilotes"))

    assert "n'est pas configuré" in _detail(res, 400)
    assert _named(base, "it-cohortes-groupe") == 0 and keycloak.requests == []
    assert _create_cohort(base, "it-cohortes-manuelle", members=_ALICE).status_code == 303
    assert _create_cohort(base, "it-cohortes-motif", type="email_pattern", pattern=".*@x\\.fr").status_code == 303


def test_creation_survives_keycloak_being_down(base, keycloak):
    keycloak.fail("/groups/", 503)

    res = _create_cohort(base, "it-cohortes-groupe", type="keycloak_group", groups=_ticked("/pilotes"))

    assert res.status_code == 303
    cohort = _cohort_id(base, "it-cohortes-groupe")
    assert _config(base, cohort) == _followed("/pilotes")
    assert _members(base, cohort) == {}
    synced_at, error, error_at, _ = _state(base, cohort)
    assert synced_at is None and error == "Réponse inattendue de Keycloak (503)." and error_at is not None


def test_campaign_form_offers_a_keycloak_cohort_and_a_campaign_targets_it(targets):
    cohort = _insert(targets, "it-cohortes-groupe", "keycloak_group", _followed("/pilotes"))
    targets.targets["keycloak"] = cohort

    select = _page(targets, "/admin/campaigns/new").split('name="target_cohort_id"')[1].split("</select>")[0]
    assert f'<option value="{cohort}">it-cohortes-groupe (keycloak_group, ' in select

    assert _campaign_form(targets, "keycloak").status_code == 303
    assert targets.sql("SELECT target_cohort_id FROM campaigns WHERE target_cohort_id = %s", (cohort,)) == [(cohort,)]


def _picker(site, cohort_id: int) -> dict:
    """{valeur de la case: cochée ?} du sélecteur ouvert pour modifier la cohorte, et son html."""
    html = _page(site, f"/admin/cohorts/keycloak-groups?cohort_id={cohort_id}")
    boxes = re.findall(r'<input type="checkbox" name="groups" value="([^"]+)"([^>]*)>', html)
    return {value: "checked" in rest for value, rest in boxes}, html


def test_edit_changes_the_groups_and_the_option_and_reads_at_once(base, conn, keycloak):
    cohort = _read_cohort(base, conn)
    _post(base, f"/admin/cohorts/{cohort}/members/remove", {"mode": "addresses", "addresses": "alice@example.org"})

    res = _htmx(base, f"/admin/cohorts/{cohort}", {
        "name": "it-cohortes-groupe", "description": "la DSI", "groups_loaded": "1",
        "groups": _ticked("/dsi"), "include_subgroups": "1"})

    assert res.status_code == 200, res.text
    wanted = _followed("/dsi", include_subgroups=True)
    assert _config(base, cohort) == wanted
    assert _members(base, cohort) == {"chef@example.org": "keycloak", "zoe@example.org": "keycloak"}
    assert _excluded(base, cohort) == {"alice@example.org": "keycloak"}
    assert _audit(base, "cohort.update", cohort)[-1]["after"] == {
        "name": "it-cohortes-groupe", "description": "la DSI", "config": wanted}
    header, members = res.text.split('id="cohort-members" hx-swap-oob="true"')
    assert 'id="cohort-header"' in header and "<code>/dsi</code>" in header and "/pilotes" not in header
    assert "<code>zoe@example.org</code>" in members and "<code>bob@example.org</code>" not in members
    assert "Cohorte modifiée." in header and "Cohorte modifiée." not in members


def test_edit_without_the_picker_keeps_the_groups(base, conn, keycloak):
    cohort = _read_cohort(base, conn)
    calls = len(keycloak.requests)

    res = _edit(base, cohort, name="it-cohortes-renommee", description="")

    assert res.status_code == 303
    assert base.sql("SELECT name, config FROM cohorts WHERE id = %s", (cohort,)) == [
        ("it-cohortes-renommee", _followed("/pilotes"))]
    assert sorted(_members(base, cohort)) == ["alice@example.org", "bob@example.org"]
    assert len(keycloak.requests) == calls


def test_edit_with_the_same_groups_does_not_ask_keycloak(base, conn, keycloak):
    cohort = _read_cohort(base, conn)
    keycloak.fail("/groups", 503)

    res = _edit(base, cohort, name="it-cohortes-renommee", description="", groups_loaded="1",
                groups=_ticked("/pilotes"))

    assert res.status_code == 303
    assert base.sql("SELECT name, config FROM cohorts WHERE id = %s", (cohort,)) == [
        ("it-cohortes-renommee", _followed("/pilotes"))]
    assert _state(base, cohort)[1] is None


def test_edit_that_leaves_the_picker_untouched_saves_whatever_the_order_of_its_boxes(base, keycloak):
    config = {"groups": [{"id": "g-dsi", "path": "/dsi"}, {"id": "g-disparu", "path": "/disparu"}],
              "include_subgroups": False}
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", config)
    boxes, _ = _picker(base, cohort)
    ticked = [value for value, checked in boxes.items() if checked]
    calls = len(keycloak.requests)

    res = _edit(base, cohort, name="it-cohortes-groupe", description="la DSI", groups_loaded="1", groups=ticked)

    assert ticked == ["g-disparu|/disparu", "g-dsi|/dsi"]
    assert res.status_code == 303, res.text
    assert base.sql("SELECT description, config FROM cohorts WHERE id = %s", (cohort,)) == [("la DSI", config)]
    assert len(keycloak.requests) == calls


def test_edit_keeps_an_old_style_group_that_keycloak_does_not_list(base, keycloak):
    config = {"group_name": "direction-si"}
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", config)
    boxes, _ = _picker(base, cohort)
    ticked = [value for value, checked in boxes.items() if checked]
    calls = len(keycloak.requests)

    res = _edit(base, cohort, name="it-cohortes-groupe", description="la DSI", groups_loaded="1", groups=ticked)

    assert ticked == ["|/direction-si"]
    assert res.status_code == 303, res.text
    assert base.sql("SELECT description, config FROM cohorts WHERE id = %s", (cohort,)) == [("la DSI", config)]
    assert len(keycloak.requests) == calls


@pytest.mark.parametrize("fields, down, refusal", [
    ({}, False, "cochez au moins un groupe"),
    ({"groups": ["g-disparu|/disparu", "g-dsi|/dsi"]}, False, "Groupe introuvable dans Keycloak : /disparu."),
    ({"groups": ["g-dsi|/dsi"]}, True, "la cohorte n'est pas modifiée"),
])
def test_edit_is_refused_with_no_group_ticked_a_vanished_group_or_keycloak_down(base, conn, keycloak,
                                                                             fields, down, refusal):
    cohort = _read_cohort(base, conn)
    if down:
        keycloak.fail("/groups/", 503)

    res = _edit(base, cohort, name="it-cohortes-renommee", description="", groups_loaded="1", **fields)

    assert refusal in _detail(res, 400)
    assert base.sql("SELECT name, config FROM cohorts WHERE id = %s", (cohort,)) == [
        ("it-cohortes-groupe", _followed("/pilotes"))]
    assert sorted(_members(base, cohort)) == ["alice@example.org", "bob@example.org"]
    assert _audit(base, "cohort.update", cohort) == []


def test_picker_of_the_edit_form_ticks_the_current_groups(base, keycloak):
    followed = _insert(base, "it-cohortes-groupe", "keycloak_group", {
        "groups": [{"id": "g-dsi", "path": "/dsi"}, {"id": "g-disparu", "path": "/disparu"}],
        "include_subgroups": True})
    legacy = _insert(base, "it-cohortes-ancienne", "keycloak_group", {"group_name": "pilotes"})

    boxes, html = _picker(base, followed)

    assert boxes == {"g-disparu|/disparu": True, "g-pilotes|/pilotes": False, "g-dsi|/dsi": True,
                     "g-dsi-equipe-a|/dsi/equipe-a": False}
    assert "absent de Keycloak" in html
    assert "checked" in re.search(r'<input type="checkbox" name="include_subgroups"[^>]*>', html).group(0)

    boxes, html = _picker(base, legacy)

    assert boxes == {"g-pilotes|/pilotes": True, "g-dsi|/dsi": False, "g-dsi-equipe-a|/dsi/equipe-a": False}
    assert "checked" not in re.search(r'<input type="checkbox" name="include_subgroups"[^>]*>', html).group(0)


def test_page_and_list_show_the_groups_the_option_and_a_missing_group(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group",
                     _followed("/pilotes", "/dsi", include_subgroups=True))
    cohort_sync.sync_cohort(conn, cohort)
    keycloak.set_tree({"dsi": _TREE["dsi"]})
    cohort_sync.sync_cohort(conn, cohort)

    header = _page(base, f"/admin/cohorts/{cohort}").split('id="cohort-header"')[1].split("<details")[0]

    assert "<th>Groupes</th>" in header and "<th>Config</th>" not in header
    assert "<code>/pilotes</code>" in header and "<code>/dsi</code>" in header
    assert "sous-groupes inclus" in header
    assert header.count("groupe introuvable") == 1 and "groupe introuvable : /pilotes" in header
    assert "groupe introuvable : /pilotes" in _row(_page(base, "/admin/cohorts"), "it-cohortes-groupe")

    manual = _insert(base, "it-cohortes-manuelle", "manual", {})
    assert "<th>Config</th>" in _page(base, f"/admin/cohorts/{manual}")


def test_incomplete_keycloak_cohort_is_completed_by_ticking_groups(base, keycloak):
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", {})

    html = _page(base, f"/admin/cohorts/{cohort}")

    assert "incomplète : groupe manquant" in html and "Cochez ses groupes ci-dessous." in html
    assert "#181" not in html
    [(attrs, form)] = re.findall(r"<details\b([^>]*)>(.*?)</details>", html.split('id="cohort-members"')[0], re.S)
    assert "open" in attrs.split()
    assert f'data-groups-url="/admin/cohorts/keycloak-groups?cohort_id={cohort}"' in form

    res = _edit(base, cohort, name="it-cohortes-groupe", description="", groups_loaded="1",
                groups=_ticked("/pilotes"))

    assert res.status_code == 303
    assert "incomplète" not in _page(base, f"/admin/cohorts/{cohort}")
    assert sorted(_members(base, cohort)) == ["alice@example.org", "bob@example.org"]


def _state_block(html: str) -> str:
    """L'état de lecture de Keycloak, tel que la région des membres l'affiche."""
    [block] = re.findall(r"<div\b[^>]*data-keycloak-state[^>]*>(.*?)</div>", html, re.S)
    return " ".join(re.sub(r"<[^>]+>", " ", block).split())


def test_sync_now_reads_at_once_and_answers_the_refreshed_page(base, conn, keycloak):
    cohort = _read_cohort(base, conn)
    keycloak.set_tree({"pilotes": {"members": ["alice@example.org", "carl@example.org"]}})

    res = _htmx(base, f"/admin/cohorts/{cohort}/sync", {})

    assert res.status_code == 200, res.text
    assert 'id="cohort-members"' in res.text and "<html" not in res.text
    assert "Synchronisée : 1 entrée, 1 sortie." in res.text
    assert "<code>carl@example.org</code>" in res.text and "<code>bob@example.org</code>" not in res.text
    assert _members(base, cohort) == {"alice@example.org": "keycloak", "carl@example.org": "keycloak"}
    assert _audit(base, "cohort.sync", cohort) == [{"entered": 1, "left": 1, "missing": []}]
    assert _post(base, f"/admin/cohorts/{cohort}/sync", {}).status_code == 303


def test_sync_now_with_keycloak_down_keeps_the_members_and_shows_the_error_and_the_date(base, conn, keycloak):
    cohort = _read_cohort(base, conn)
    read_at = _state(base, cohort)[0]
    keycloak.revoke_tokens()
    keycloak.fail("openid-connect/token", (401, f"refus du secret {CLIENT_SECRET}"))

    first = _htmx(base, f"/admin/cohorts/{cohort}/sync", {})
    second = _htmx(base, f"/admin/cohorts/{cohort}/sync", {})

    # Le jeton gardé est refusé d'abord ; à la lecture suivante, c'est le compte qui l'est.
    for res, refused in ((first, "le jeton du compte de service"), (second, "le compte de service")):
        assert res.status_code == 200, res.text
        state = _state_block(res.text)
        assert f"Dernière lecture réussie de Keycloak : {read_at.strftime('%d/%m/%Y %H:%M')}" in state
        assert "Dernière erreur" in state and f"Keycloak a refusé {refused} (401)." in state
        assert "<code>alice@example.org</code>" in res.text and "<code>bob@example.org</code>" in res.text
        assert "Synchronisée" not in res.text
        assert CLIENT_SECRET not in res.text and "jeton-de-service" not in res.text
    assert _audit(base, "cohort.sync", cohort) == []
    assert sorted(_members(base, cohort)) == ["alice@example.org", "bob@example.org"]


def test_sync_is_refused_on_another_type_a_cohort_without_group_and_a_missing_cohort(base, keycloak):
    manual = _insert(base, "it-cohortes-manuelle", "manual", {})
    without_group = _insert(base, "it-cohortes-sans-groupe", "keycloak_group", {})

    assert "Seule une cohorte Keycloak" in _detail(_post(base, f"/admin/cohorts/{manual}/sync", {}), 409)
    assert "ne suit aucun groupe" in _detail(_post(base, f"/admin/cohorts/{without_group}/sync", {}), 409)
    assert _post(base, f"/admin/cohorts/{_missing_id(base)}/sync", {}).status_code == 404
    assert keycloak.requests == []
    assert _audit(base, "cohort.sync", manual) == [] and _audit(base, "cohort.sync", without_group) == []


def test_without_a_service_account_the_page_says_so_and_nothing_is_called(base, conn, keycloak, monkeypatch):
    cohort = _read_cohort(base, conn)
    calls = len(keycloak.requests)
    set_setting(monkeypatch, "keycloak_groups_client_secret", "")

    html = _page(base, f"/admin/cohorts/{cohort}")

    assert "n'est pas configuré" in _state_block(html).replace("&#39;", "'")
    assert f"/admin/cohorts/{cohort}/sync" not in html
    assert "<code>alice@example.org</code>" in html
    assert "n'est pas configuré" in _detail(_post(base, f"/admin/cohorts/{cohort}/sync", {}), 409)
    assert len(keycloak.requests) == calls


def test_page_of_a_cohort_never_read_says_so(base, keycloak):
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", _followed("/pilotes"))

    html = _page(base, f"/admin/cohorts/{cohort}")

    assert "Jamais lue dans Keycloak" in _state_block(html) and "Dernière erreur" not in _state_block(html)
    assert f'hx-post="/admin/cohorts/{cohort}/sync"' in html
    manual = _insert(base, "it-cohortes-manuelle", "manual", {})
    assert "data-keycloak-state" not in _page(base, f"/admin/cohorts/{manual}")


def test_state_block_names_the_groups_the_last_read_did_not_find(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", _followed("/pilotes", "/disparu"))
    cohort_sync.sync_cohort(conn, cohort)

    res = _htmx(base, f"/admin/cohorts/{cohort}/sync", {})

    assert "Groupe introuvable dans Keycloak : /disparu" in _state_block(res.text)
    assert _audit(base, "cohort.sync", cohort) == [{"entered": 0, "left": 0, "missing": ["/disparu"]}]


def test_cycle_reads_every_keycloak_cohort_and_one_failure_does_not_stop_the_others(base, conn, keycloak,
                                                                                    monkeypatch):
    from app.services import cohort_sync
    broken = _insert(base, "it-cohortes-cassee", "keycloak_group", _followed("/dsi/equipe-a"))
    down = _insert(base, "it-cohortes-en-panne", "keycloak_group", _followed("/dsi"))
    read = _insert(base, "it-cohortes-groupe", "keycloak_group", _followed("/pilotes"))
    manual = _insert(base, "it-cohortes-manuelle", "manual", {})
    keycloak.fail("/groups/g-dsi/members", 503)
    read_groups = cohort_sync.read_groups

    def flaky(config):
        if config == _followed("/dsi/equipe-a"):
            raise RuntimeError("panne inattendue")
        return read_groups(config)

    monkeypatch.setattr(cohort_sync, "read_groups", flaky)

    result = cohort_sync.run_cycle()

    assert result["status"] == "done"
    assert (result["cohorts"][broken], result["cohorts"][down], result["cohorts"][read]) == ("error", "failed", "done")
    assert manual not in result["cohorts"]
    assert sorted(_members(base, read)) == ["alice@example.org", "bob@example.org"]
    assert _state(base, down)[1] == "Réponse inattendue de Keycloak (503)."
    assert _members(base, broken) == {} and _members(base, down) == {}


def test_cycle_does_nothing_while_another_holds_the_lock(base, conn, keycloak):
    from app.services import cohort_sync
    cohort = _insert(base, "it-cohortes-groupe", "keycloak_group", _followed("/pilotes"))
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(%s)", (cohort_sync._LOCK_ID,))
    conn.commit()

    try:
        assert cohort_sync.run_cycle() == {"status": "busy"}
        assert keycloak.requests == [] and _members(base, cohort) == {}
    finally:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (cohort_sync._LOCK_ID,))
        conn.commit()

    assert cohort_sync.run_cycle()["cohorts"][cohort] == "done"


def test_startup_hook_starts_the_background_read_and_shutdown_stops_it(mod, keycloak, monkeypatch):
    from app.services import cohort_sync
    cycles = threading.Semaphore(0)
    monkeypatch.setattr(cohort_sync, "run_cycle", cycles.release)
    monkeypatch.setattr(cohort_sync, "_FIRST_DELAY_SECONDS", 0)
    monkeypatch.setattr(mod, "_RUNTIME_MODE", "admin")
    assert mod._startup_cohort_sync in mod.app.router.on_startup

    try:
        mod._startup_cohort_sync()
        assert cycles.acquire(timeout=5), "la lecture tourne dès le démarrage de l'application"
        [thread] = [t for t in threading.enumerate() if t.name == "dm-cohort-sync"]
        assert thread.is_alive()
    finally:
        mod._shutdown_cohort_sync()
    assert not thread.is_alive()
