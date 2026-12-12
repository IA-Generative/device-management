"""Lecture des groupes Keycloak et de leurs membres par un compte de service (#181)."""
from __future__ import annotations

import logging
import threading

import httpx
import pytest

from app.services import cohort_sync, keycloak_groups
from tests.keycloak_utils import CLIENT_SECRET, FakeKeycloak, group_id, set_setting

_TREE = {
    "dsi": {"members": ["chef@example.org"], "children": {
        "equipe-a": {"members": ["alice@example.org"], "children": {
            "stagiaires": {"members": ["zoe@example.org"]}}},
        "equipe-b": {"members": ["bob@example.org"]}}},
    "pilotes": {"members": ["alice@example.org", "carl@example.org"]},
}


@pytest.fixture(autouse=True)
def _no_transport_left():
    yield
    keycloak_groups.set_transport_for_tests(None)


@pytest.fixture(params=[True, False], ids=["avant-23", "depuis-23"])
def keycloak(request, monkeypatch):
    return FakeKeycloak(_TREE, legacy=request.param).install(monkeypatch)


def test_lists_the_tree_in_both_forms(keycloak):
    groups, truncated = keycloak_groups.list_groups()

    assert [(g.path, g.depth) for g in groups] == [
        ("/dsi", 0), ("/dsi/equipe-a", 1), ("/dsi/equipe-a/stagiaires", 2), ("/dsi/equipe-b", 1), ("/pilotes", 0)]
    assert groups[1].id == group_id("/dsi/equipe-a")
    assert truncated is False


def test_children_and_members_beyond_one_page_are_all_read(monkeypatch):
    tree = {"grand": {"members": [f"membre{n}@example.org" for n in range(101)],
                      "children": {f"enfant{n:02d}": {"members": [f"enfant{n}@example.org"]} for n in range(11)}}}
    FakeKeycloak(tree).install(monkeypatch)

    groups, _ = keycloak_groups.list_groups()
    direct = keycloak_groups.member_addresses(group_id("/grand"), include_subgroups=False)
    everyone = keycloak_groups.member_addresses(group_id("/grand"), include_subgroups=True)

    assert len(groups) == 12
    assert len(direct) == 101
    assert len(everyone) == 112


def test_members_are_enabled_accounts_with_an_address(monkeypatch):
    members = [
        {"id": "1", "username": "alice", "email": "  Alice@Example.org ", "enabled": True},
        {"id": "2", "username": "parti", "email": "parti@example.org", "enabled": False},
        {"id": "3", "username": "sans-adresse", "enabled": True},
        {"id": "4", "username": "vide", "email": "", "enabled": True},
        {"id": "5", "username": "espace", "email": "deux mots@example.org", "enabled": True},
        {"id": "6", "username": "long", "email": "a" * 244 + "@example.org", "enabled": True},
        {"id": "7", "username": "pas-une-adresse", "email": "pas-une-adresse", "enabled": True},
    ]
    FakeKeycloak({"pilotes": {"members": members}}).install(monkeypatch)

    assert keycloak_groups.member_addresses(group_id("/pilotes"), include_subgroups=False) == {"alice@example.org"}


def test_subgroups_count_only_with_the_option(keycloak):
    dsi = group_id("/dsi")

    assert keycloak_groups.member_addresses(dsi, include_subgroups=False) == {"chef@example.org"}
    assert keycloak_groups.member_addresses(dsi, include_subgroups=True) == {
        "chef@example.org", "alice@example.org", "zoe@example.org", "bob@example.org"}


def test_group_is_found_by_id_or_by_path_and_a_missing_one_is_not_found(keycloak):
    by_id = keycloak_groups.find_group(group_id=group_id("/dsi/equipe-a"), path="/ancien-chemin")
    by_path = keycloak_groups.find_group(group_id=None, path="/dsi/equipe-b")

    assert (by_id.id, by_id.path) == (group_id("/dsi/equipe-a"), "/dsi/equipe-a")
    assert (by_path.id, by_path.path) == (group_id("/dsi/equipe-b"), "/dsi/equipe-b")
    with pytest.raises(keycloak_groups.GroupNotFound):
        keycloak_groups.find_group(group_id="g-disparu", path="/disparu")
    with pytest.raises(keycloak_groups.GroupNotFound):
        keycloak_groups.find_group(group_id=None, path="/disparu")
    with pytest.raises(keycloak_groups.GroupNotFound):
        keycloak_groups.member_addresses("g-disparu", include_subgroups=True)


@pytest.mark.parametrize("fragment, how", [
    ("/groups", httpx.ReadTimeout("trop long")),
    ("/groups", httpx.ConnectError("refusé")),
    ("/groups", 500),
    ("/groups", 403),
    ("/groups", (200, "<html>Connexion</html>")),
    ("/groups", (200, '{"groupes": "un objet, pas une liste"}')),
    ("/protocol/openid-connect/token", 401),
    ("/protocol/openid-connect/token", (200, "pas du JSON")),
])
def test_failures_mean_unavailable(monkeypatch, fragment, how):
    fake = FakeKeycloak(_TREE).install(monkeypatch)
    fake.fail(fragment, how)

    with pytest.raises(keycloak_groups.Unavailable):
        keycloak_groups.list_groups()
    with pytest.raises(keycloak_groups.Unavailable):
        keycloak_groups.member_addresses(group_id("/pilotes"), include_subgroups=False)


def test_a_404_that_does_not_come_from_the_realm_is_unavailable_not_a_vanished_group(monkeypatch):
    fake = FakeKeycloak(_TREE).install(monkeypatch)
    fake.fail("/admin/", (404, "default backend - 404"))

    with pytest.raises(keycloak_groups.Unavailable):
        keycloak_groups.find_group(group_id=group_id("/pilotes"), path="/pilotes")
    with pytest.raises(keycloak_groups.Unavailable):
        keycloak_groups.find_group(group_id=None, path="/pilotes")


def test_a_realm_keycloak_does_not_know_is_unavailable_not_an_empty_list(monkeypatch):
    FakeKeycloak(_TREE).install(monkeypatch)
    set_setting(monkeypatch, "keycloak_groups_realm_url", "http://keycloak.test/realms/autre")

    with pytest.raises(keycloak_groups.Unavailable):
        keycloak_groups.list_groups()


def test_without_settings_nothing_is_called(monkeypatch):
    fake = FakeKeycloak(_TREE).install(monkeypatch)
    set_setting(monkeypatch, "keycloak_groups_client_secret", "")

    assert keycloak_groups.configured() is False
    with pytest.raises(keycloak_groups.Unavailable):
        keycloak_groups.list_groups()
    assert fake.requests == []


_REALM_ENV = ("DM_KEYCLOAK_GROUPS_REALM_URL", "ADMIN_OIDC_ISSUER_URL", "KEYCLOAK_ISSUER_URL", "KEYCLOAK_REALM")


def _settings_with(monkeypatch, env: dict):
    from app.settings import Settings
    for name in _REALM_ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Settings()


@pytest.mark.parametrize("env, realm_url", [
    ({"ADMIN_OIDC_ISSUER_URL": "https://sso.example.invalid/realms/a"},
     "https://sso.example.invalid/realms/a"),
    ({"KEYCLOAK_ISSUER_URL": "https://sso.example.invalid", "KEYCLOAK_REALM": "a"},
     "https://sso.example.invalid/realms/a"),
    ({"KEYCLOAK_ISSUER_URL": "https://sso.example.invalid/", "KEYCLOAK_REALM": "a"},
     "https://sso.example.invalid/realms/a"),
    ({"ADMIN_OIDC_ISSUER_URL": "https://sso.example.invalid/realms/a",
      "KEYCLOAK_ISSUER_URL": "https://autre.example.invalid", "KEYCLOAK_REALM": "b"},
     "https://sso.example.invalid/realms/a"),
], ids=["adresse-admin", "issuer-et-realm", "issuer-avec-barre", "adresse-admin-prioritaire"])
def test_realm_url_is_derived_from_the_admin_issuer_then_from_the_keycloak_issuer(monkeypatch, env, realm_url):
    assert _settings_with(monkeypatch, env).keycloak_groups_realm_url == realm_url


def test_explicit_realm_url_wins_over_the_derived_one(monkeypatch):
    settings = _settings_with(monkeypatch, {
        "DM_KEYCLOAK_GROUPS_REALM_URL": "https://sso.example.invalid/realms/explicite",
        "ADMIN_OIDC_ISSUER_URL": "https://sso.example.invalid/realms/a"})

    assert settings.keycloak_groups_realm_url == "https://sso.example.invalid/realms/explicite"


def test_token_is_reused_then_renewed_after_a_401(monkeypatch):
    fake = FakeKeycloak(_TREE).install(monkeypatch)

    keycloak_groups.list_groups()
    keycloak_groups.list_groups()
    assert fake.token_requests == 1

    fake.revoke_tokens()
    with pytest.raises(keycloak_groups.Unavailable, match="401"):
        keycloak_groups.list_groups()
    assert len(keycloak_groups.list_groups()[0]) == 5
    assert fake.token_requests == 2


def test_token_is_renewed_once_its_lifetime_minus_the_margin_has_passed(monkeypatch):
    fake = FakeKeycloak(_TREE).install(monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(keycloak_groups.time, "monotonic", lambda: clock[0])

    keycloak_groups.list_groups()
    clock[0] = 1269.0
    keycloak_groups.list_groups()
    assert fake.token_requests == 1

    clock[0] = 1271.0
    assert len(keycloak_groups.list_groups()[0]) == 5
    assert fake.token_requests == 2


def test_a_refused_token_is_told_apart_from_a_refused_account(monkeypatch):
    fake = FakeKeycloak(_TREE).install(monkeypatch)
    keycloak_groups.list_groups()

    fake.revoke_tokens()
    with pytest.raises(keycloak_groups.Unavailable, match=r"a refusé le jeton du compte de service \(401\)"):
        keycloak_groups.list_groups()
    fake.token_status = 401
    with pytest.raises(keycloak_groups.Unavailable, match=r"a refusé le compte de service \(401\)"):
        keycloak_groups.list_groups()


def test_no_secret_in_the_error_or_the_log(monkeypatch, caplog):
    fake = FakeKeycloak(_TREE).install(monkeypatch)
    keycloak_groups.list_groups()
    fake.revoke_tokens()
    fake.token_status = 401

    with caplog.at_level(logging.DEBUG):
        errors = []
        for _ in range(2):
            with pytest.raises(keycloak_groups.Unavailable) as caught:
                keycloak_groups.list_groups()
            errors.append(str(caught.value))

    said = " ".join(errors) + caplog.text
    assert CLIENT_SECRET not in said and "jeton-de-service" not in said
    assert any(record.levelno == logging.WARNING for record in caplog.records)


def test_list_is_cut_at_the_cap(monkeypatch):
    FakeKeycloak(_TREE).install(monkeypatch)
    monkeypatch.setattr(keycloak_groups, "MAX_GROUPS", 3)

    groups, truncated = keycloak_groups.list_groups()

    assert [g.path for g in groups] == ["/dsi", "/dsi/equipe-a", "/dsi/equipe-a/stagiaires"]
    assert truncated is True


@pytest.mark.parametrize("mode, reads", [("admin", True), ("all", True), (" Admin ", True), ("api", False),
                                         ("worker", False), ("llm", False), ("telemetry-relay", False)])
def test_only_the_admin_roles_read_in_the_background(mode, reads):
    assert cohort_sync.runs_here(mode) is reads


@pytest.mark.parametrize("mode, configured", [("admin", False), ("api", True)])
def test_no_thread_without_a_service_account_or_outside_the_admin(monkeypatch, mode, configured):
    monkeypatch.setattr(cohort_sync, "run_cycle", lambda: pytest.fail("aucun cycle ne doit tourner"))
    if configured:
        FakeKeycloak(_TREE).install(monkeypatch)
    else:
        set_setting(monkeypatch, "keycloak_groups_client_secret", "")

    assert cohort_sync.start_background(threading.Event(), mode) is None


def test_admin_with_a_service_account_reads_until_stopped(monkeypatch):
    FakeKeycloak(_TREE).install(monkeypatch)
    cycles = threading.Semaphore(0)
    monkeypatch.setattr(cohort_sync, "run_cycle", cycles.release)
    monkeypatch.setattr(cohort_sync, "_FIRST_DELAY_SECONDS", 0)
    stop = threading.Event()

    thread = cohort_sync.start_background(stop, "admin")

    try:
        assert thread.name == "dm-cohort-sync" and thread.daemon
        assert cycles.acquire(timeout=5), "un premier cycle tourne peu après le démarrage"
        assert not cycles.acquire(timeout=0.2), "le suivant attend la période"
    finally:
        stop.set()
        thread.join(timeout=5)
    assert not thread.is_alive()


def test_a_failing_cycle_is_logged_once_and_the_loop_goes_on(monkeypatch, caplog):
    calls = threading.Semaphore(0)

    def broken():
        calls.release()
        raise RuntimeError("base indisponible")

    monkeypatch.setattr(cohort_sync, "run_cycle", broken)
    monkeypatch.setattr(cohort_sync, "_FIRST_DELAY_SECONDS", 0)
    monkeypatch.setattr(cohort_sync, "PERIOD_SECONDS", 0.01)
    stop = threading.Event()
    thread = threading.Thread(target=cohort_sync.background_loop, args=(stop,), daemon=True)

    with caplog.at_level(logging.ERROR):
        thread.start()
        try:
            for _ in range(3):
                assert calls.acquire(timeout=5)
        finally:
            stop.set()
            thread.join(timeout=5)

    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1
