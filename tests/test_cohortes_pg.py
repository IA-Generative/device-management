"""Intégration (vrai Postgres) — le ciblage par cohorte ne tombe plus en panne en silence.

Une cohorte mal configurée retirait la directive de mise à jour, les flags et
les communications à tous les postes, sans journal : `/config` évalue toutes
les cohortes pour chaque poste, et l'erreur de l'une emportait la réponse.

Une cohorte désigne des personnes, par leur adresse : `/config` et
l'administration décident de l'appartenance avec la même règle, où
l'identifiant d'installation n'entre plus. Le type « pourcentage » est retiré :
une telle cohorte restée en base n'admet personne.

Marqué `integration`. Même montage que tests/test_deploy_guidance_pg.py.
"""
# ruff: noqa: F811 — les fixtures importées sont redéclarées en paramètres de test
from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tests.test_deploy_guidance_pg import (  # noqa: F401 — fixtures pytest
    _DEVICE_TYPE,
    _REPO_ROOT,
    _SCHEMA_PATH,
    _SLUG,
    _TOKEN,
    _db_url,
    _Fixt,
    _page,
    _wizard,
    _xpi,
    fixt,
    mod,
    site,
)

pytestmark = pytest.mark.integration

_ALICE = "alice@example.org"

# (type, config illisible pour ce type, motif journalisé)
_INVALID = [
    ("email_pattern", {}, "pattern is missing"),
    ("email_pattern", {"pattern": ""}, "pattern is missing"),
    ("email_pattern", {"pattern": None}, "pattern is missing"),
    ("email_pattern", {"pattern": "("}, "pattern does not compile"),
    # Refusé par `re` avec une autre exception que re.error.
    ("email_pattern", {"pattern": "a{99999999999}"}, "pattern does not compile"),
    ("email_pattern", "pas un objet", "config is not a JSON object"),
    ("keycloak_group", {}, "group_name is missing"),
    ("keycloak_group", {"group_name": ""}, "group_name is missing"),
]

# (type, config lisible, adresse du poste, admis ?) : aucune n'est journalisée.
_READABLE = [
    ("email_pattern", {"pattern": r".*@example\.org"}, "alice@example.org", True),
    ("email_pattern", {"pattern": r".*@example\.org"}, "bob@example.com", False),
    # Un motif qui n'est pas du texte est lu comme son écriture, et couvre
    # l'adresse entière.
    ("email_pattern", {"pattern": 123}, "123", True),
    ("email_pattern", {"pattern": 123}, "123.alice@example.org", False),
    ("email_pattern", {"pattern": r".*@example\.org"}, "alice@example.org.autre.net", False),
    ("keycloak_group", {"group_name": "pilotes"}, "alice@example.org", False),
]

# Type retiré : quelle que soit sa config, lisible ou non.
_RETIRED = [{"percentage": 100}, {"percentage": "100"}, {"percentage": 12.5}, {}, [5]]


def _cohort(cur, name: str, type: str, config, members=()) -> int:
    cur.execute("INSERT INTO cohorts (name, description, type, config) VALUES (%s, '', %s, %s) RETURNING id",
                (name, type, json.dumps(config)))
    cohort_id = cur.fetchone()[0]
    for id_type, value in members:
        cur.execute("INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value) VALUES (%s, %s, %s)",
                    (cohort_id, id_type, value))
    return cohort_id


@pytest.mark.parametrize("ctype, config", [(ctype, config) for ctype, config, _ in _INVALID])
def test_invalid_cohort_is_left_out_and_the_valid_ones_still_match(fixt, mod, ctype, config):
    # Lue en premier : les cohortes qui la suivent doivent rester évaluées.
    broken = _cohort(fixt.cur, "it-cohortes-invalide", ctype, config)
    manual = _cohort(fixt.cur, "it-cohortes-manuelle", "manual", {}, members=[("email", _ALICE)])
    pattern = _cohort(fixt.cur, "it-cohortes-motif", "email_pattern", {"pattern": r".*@example\.org"})

    matched = mod._resolve_device_cohorts(fixt.cur, email=_ALICE, client_uuid=str(uuid.uuid4()))

    assert {manual, pattern} <= set(matched)
    assert broken not in matched


def _warnings_about(caplog, cohort_name: str) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.name == "device-management" and r.levelno == logging.WARNING
            and cohort_name in r.getMessage()]


@pytest.mark.parametrize("ctype, config, reason", _INVALID)
def test_invalid_cohort_is_logged_once_per_ten_minutes(fixt, mod, caplog, monkeypatch, ctype, config, reason):
    clock = [50_000.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])
    broken = _cohort(fixt.cur, "it-cohortes-invalide", ctype, config)
    client_uuid = str(uuid.uuid4())

    def resolve():
        mod._resolve_device_cohorts(fixt.cur, email=_ALICE, client_uuid=client_uuid)

    with caplog.at_level(logging.WARNING, logger="device-management"):
        resolve()
        resolve()
        [message] = _warnings_about(caplog, "it-cohortes-invalide")
        assert message == f"cohort {broken} (it-cohortes-invalide, type {ctype}) ignored: {reason}"
        assert _ALICE not in message and client_uuid not in message

        clock[0] += 599
        resolve()
        assert len(_warnings_about(caplog, "it-cohortes-invalide")) == 1
        clock[0] += 2
        resolve()
        assert len(_warnings_about(caplog, "it-cohortes-invalide")) == 2


@pytest.mark.parametrize("ctype, config, email, admitted", _READABLE)
def test_readable_config_is_evaluated_without_a_warning(fixt, mod, caplog, ctype, config, email, admitted):
    cohort = _cohort(fixt.cur, "it-cohortes-lisible", ctype, config)
    with caplog.at_level(logging.WARNING, logger="device-management"):
        matched = mod._resolve_device_cohorts(fixt.cur, email=email, client_uuid=str(uuid.uuid4()))
    assert (cohort in matched) is admitted
    assert _warnings_about(caplog, "it-cohortes-lisible") == []


@pytest.mark.parametrize("config", _RETIRED)
def test_percentage_cohort_admits_nobody_and_logs_nothing(fixt, mod, caplog, config):
    cohort = _cohort(fixt.cur, "it-cohortes-retiree", "percentage", config)
    with caplog.at_level(logging.WARNING, logger="device-management"):
        matched = mod._resolve_device_cohorts(fixt.cur, email=_ALICE, client_uuid=str(uuid.uuid4()))
    assert cohort not in matched
    assert _warnings_about(caplog, "it-cohortes-retiree") == []


def test_two_installations_with_the_same_address_get_the_same_cohorts(fixt, mod):
    manual = _cohort(fixt.cur, "it-cohortes-manuelle", "manual", {}, members=[("email", _ALICE)])
    pattern = _cohort(fixt.cur, "it-cohortes-motif", "email_pattern", {"pattern": r".*@example\.org"})

    first, second = (mod._resolve_device_cohorts(fixt.cur, email=_ALICE, client_uuid=str(uuid.uuid4()))
                     for _ in range(2))

    assert {manual, pattern} <= set(first)
    assert {manual, pattern} <= set(second)


def test_uuid_member_admits_nobody(fixt, mod):
    client_uuid = str(uuid.uuid4())
    cohort = _cohort(fixt.cur, "it-cohortes-manuelle", "manual", {}, members=[("client_uuid", client_uuid)])

    assert cohort not in mod._resolve_device_cohorts(fixt.cur, email=_ALICE, client_uuid=client_uuid)


@pytest.mark.parametrize("address", ["", "   "])
def test_device_without_address_is_outside_manual_pattern_and_keycloak_cohorts(fixt, mod, address):
    client_uuid = str(uuid.uuid4())
    manual = _cohort(fixt.cur, "it-cohortes-manuelle", "manual", {},
                     members=[("client_uuid", client_uuid), ("email", "")])
    pattern = _cohort(fixt.cur, "it-cohortes-motif", "email_pattern", {"pattern": ".*"})
    keycloak = _cohort(fixt.cur, "it-cohortes-groupe", "keycloak_group", {"group_name": "pilotes"})

    matched = mod._resolve_device_cohorts(fixt.cur, email=address, client_uuid=client_uuid)

    assert manual not in matched
    assert pattern not in matched
    assert keycloak not in matched


def test_invalid_pattern_cohort_is_still_reported_for_a_device_without_address(fixt, mod, caplog):
    broken = _cohort(fixt.cur, "it-cohortes-invalide", "email_pattern", {"pattern": "("})

    with caplog.at_level(logging.WARNING, logger="device-management"):
        matched = mod._resolve_device_cohorts(fixt.cur, email="", client_uuid=str(uuid.uuid4()))

    assert matched == []
    assert _warnings_about(caplog, "it-cohortes-invalide") == [
        f"cohort {broken} (it-cohortes-invalide, type email_pattern) ignored: pattern does not compile"]


def test_reach_count_of_a_percentage_cohort_is_zero_with_a_note(fixt, mod):
    from app.admin.services import campaigns
    _, artifact_id = fixt.version("1.0.0")
    devices = [(fixt.device("0.9.0", email=f"agent-{i}@example.org"), f"agent-{i}@example.org") for i in range(40)]
    cohort = _cohort(fixt.cur, "it-cohortes-retiree", "percentage", {"percentage": 100})
    campaign_id = fixt.campaign(artifact_id, target_cohort_id=cohort)

    served = [u for u, email in devices
              if cohort in mod._resolve_device_cohorts(fixt.cur, email=email, client_uuid=u)]
    reach = campaigns.campaign_reach(fixt.cur, campaign_id)

    assert served == []
    assert reach["eligible"] == 0
    assert any("retirée" in note for note in reach["notes"])


def test_reach_count_agrees_with_config_on_a_null_pattern(fixt, mod):
    from app.admin.services import campaigns
    _, artifact_id = fixt.version("1.0.0")
    # Lu comme du texte, un motif nul deviendrait l'expression « None », que cette adresse satisfait.
    email = "none.dupont@example.org"
    device = fixt.device("0.9.0", email=email)
    cohort = _cohort(fixt.cur, "it-cohortes-invalide", "email_pattern", {"pattern": None})
    campaign_id = fixt.campaign(artifact_id, target_cohort_id=cohort)

    served = cohort in mod._resolve_device_cohorts(fixt.cur, email=email, client_uuid=device)
    reach = campaigns.campaign_reach(fixt.cur, campaign_id)

    assert not served
    assert reach["eligible"] == 0
    assert any("vide ou invalide" in note for note in reach["notes"])


def test_address_pattern_decides_alike_on_config_and_in_the_admin(fixt, mod):
    from app.admin.services import campaigns
    _, artifact_id = fixt.version("1.0.0")
    inside = fixt.device("0.9.0", email="alice@example.org")
    outside = fixt.device("0.9.0", email="alice@example.org.autre.net")
    cohort = _cohort(fixt.cur, "it-cohortes-motif", "email_pattern", {"pattern": r".*@example\.org"})
    campaign_id = fixt.campaign(artifact_id, target_cohort_id=cohort)

    assert cohort in mod._resolve_device_cohorts(fixt.cur, email="alice@example.org", client_uuid=inside)
    assert cohort not in mod._resolve_device_cohorts(fixt.cur, email="alice@example.org.autre.net",
                                                     client_uuid=outside)
    assert campaigns.campaign_reach(fixt.cur, campaign_id)["eligible"] == 1
    assert campaigns.preview_deployment(fixt.cur, plugin_id=fixt.plugin_id, version="1.1.0",
                                        target=("cohort", cohort))["eligible"] == 1


def test_config_reach_and_preview_agree_on_an_address_whatever_its_case(fixt, mod):
    from app.admin.services import campaigns, cohorts
    _, artifact_id = fixt.version("1.0.0")
    device = fixt.device("0.9.0", email="ALICE@example.org")
    fixt.device("0.9.0", email="bob@example.org")
    cohort = _cohort(fixt.cur, "it-cohortes-manuelle", "manual", {})
    cohorts.add_members(fixt.cur, cohort, cohorts.parse_member_lines("  Alice@Example.org \n"))
    campaign_id = fixt.campaign(artifact_id, target_cohort_id=cohort)

    def previewed(target) -> int:
        return campaigns.preview_deployment(fixt.cur, plugin_id=fixt.plugin_id, version="1.1.0",
                                            target=target)["eligible"]

    assert cohort in mod._resolve_device_cohorts(fixt.cur, email=" alice@EXAMPLE.org ", client_uuid=device)
    assert campaigns.campaign_reach(fixt.cur, campaign_id)["eligible"] == 1
    assert previewed(("cohort", cohort)) == 1
    assert previewed(("emails", ["Alice@Example.org"])) == 1


@pytest.fixture
def fixt_locale_c(_db_url):
    """`fixt` sur une base de locale C, celle du déploiement compose : le lower() de
    PostgreSQL n'y met en minuscules que l'ASCII, à la différence de str.lower()."""
    import psycopg2
    from psycopg2.extensions import make_dsn

    from app.services.db import apply_schema
    name = f"it_cohortes_c_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(_db_url)
    admin.autocommit = True
    admin_cur = admin.cursor()
    admin_cur.execute(f"CREATE DATABASE {name} TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C'")
    conn = None
    try:
        url = make_dsn(_db_url, dbname=name)
        apply_schema(url, _SCHEMA_PATH)
        conn = psycopg2.connect(url)
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO plugins (slug, name, device_type, status)
            VALUES (%s, 'IT cohortes locale C', %s, 'active') RETURNING id
        """, (_SLUG + "-c", _DEVICE_TYPE))
        yield _Fixt(cur, cur.fetchone()[0])
    finally:
        if conn is not None:
            conn.close()
        admin_cur.execute(f"DROP DATABASE IF EXISTS {name}")
        admin.close()


def test_addresses_differing_by_an_accented_capital_are_one_person_everywhere(fixt_locale_c, mod):
    from app.admin.services import campaigns
    fixt = fixt_locale_c
    _, artifact_id = fixt.version("1.0.0")
    elodie = fixt.device("0.9.0", email="élodie.martin@example.org")
    zoe = fixt.device("0.9.0", email="ZOÉ.Durand@example.org")
    fixt.device("0.9.0", email="bob@example.org")
    cohort = _cohort(fixt.cur, "it-cohortes-manuelle", "manual", {},
                     members=[("email", "Élodie.Martin@Example.org"), ("email", "zoé.durand@example.org")])
    campaign_id = fixt.campaign(artifact_id, target_cohort_id=cohort)

    def previewed(target) -> int:
        return campaigns.preview_deployment(fixt.cur, plugin_id=fixt.plugin_id, version="1.1.0",
                                            target=target)["eligible"]

    assert cohort in mod._resolve_device_cohorts(fixt.cur, email="élodie.martin@example.org", client_uuid=elodie)
    assert cohort in mod._resolve_device_cohorts(fixt.cur, email="ZOÉ.Durand@example.org", client_uuid=zoe)
    assert campaigns.campaign_reach(fixt.cur, campaign_id)["eligible"] == 2
    assert previewed(("cohort", cohort)) == 2
    assert previewed(("emails", ["ÉLODIE.MARTIN@example.org", "Zoé.Durand@Example.org"])) == 2


def test_reach_counts_nobody_for_a_keycloak_group_and_says_why(fixt, mod):
    from app.admin.services import campaigns
    _, artifact_id = fixt.version("1.0.0")
    devices = {email: fixt.device("0.9.0", email=email) for email in (_ALICE, "bob@example.org")}
    cohort = _cohort(fixt.cur, "it-cohortes-groupe", "keycloak_group", {"group_name": "pilotes"})

    reach = campaigns.campaign_reach(fixt.cur, fixt.campaign(artifact_id, target_cohort_id=cohort))

    assert reach["eligible"] == 0
    assert any("pas encore évaluée" in note for note in reach["notes"])
    for email, client_uuid in devices.items():
        assert cohort not in mod._resolve_device_cohorts(fixt.cur, email=email, client_uuid=client_uuid)


def test_reach_counts_nobody_for_a_device_without_address_in_a_pattern_cohort(fixt, mod):
    from app.admin.services import campaigns
    _, artifact_id = fixt.version("1.0.0")
    device = fixt.device("0.9.0")
    cohort = _cohort(fixt.cur, "it-cohortes-motif", "email_pattern", {"pattern": ".*"})

    reach = campaigns.campaign_reach(fixt.cur, fixt.campaign(artifact_id, target_cohort_id=cohort))

    assert reach["eligible"] == 0
    assert cohort not in mod._resolve_device_cohorts(fixt.cur, email="", client_uuid=device)


@pytest.fixture
def base(site):
    """`site`, débarrassé avant et après de ce que ces tests écrivent hors de son plugin."""
    def clean():
        site.sql("DELETE FROM communications WHERE title LIKE %s", ("it-cohortes-%",))
        site.sql("DELETE FROM feature_flags WHERE plugin_slug = %s", (_SLUG,))
        site.sql("DELETE FROM campaigns WHERE target_cohort_id IN (SELECT id FROM cohorts WHERE name LIKE %s)",
                 ("it-cohortes-%",))
        site.sql("DELETE FROM cohorts WHERE name LIKE %s", ("it-cohortes-%",))
    clean()
    try:
        yield site
    finally:
        clean()


def _config(site, *, email: str = "", plugin_version: str = "0.9.0") -> dict:
    headers = {"X-Plugin-Version": plugin_version, "X-Platform-Type": "thunderbird",
               "X-Platform-Version": "140.0", "X-Client-UUID": str(uuid.uuid4())}
    if email:
        headers["X-User-Email"] = email
    res = site.http.get(f"/config/{_SLUG}/config.json", headers=headers)
    assert res.status_code == 200, res.text
    return res.json()


def test_config_still_serves_a_device_when_another_cohort_is_invalid(base):
    # Créée avant les autres, donc lue en premier.
    base.sql("INSERT INTO cohorts (name, description, type, config) VALUES ('it-cohortes-invalide', '', 'email_pattern', %s)",
             (json.dumps({"pattern": "("}),))
    assert base.upload("1.0.0", target_mode="emails", emails=_ALICE).status_code == 303
    [(pilots,)] = base.sql("SELECT target_cohort_id FROM campaigns WHERE plugin_id = %s", (base.plugin_id,))
    [(flag,)] = base.sql("INSERT INTO feature_flags (name, plugin_slug) VALUES ('it_cohortes_pilote', %s) RETURNING id",
                         (_SLUG,))
    base.sql("INSERT INTO feature_flag_overrides (feature_id, cohort_id, value) VALUES (%s, %s, true)", (flag, pilots))
    base.sql("""INSERT INTO communications (type, title, body, target_cohort_id, status)
                VALUES ('announcement', 'it-cohortes-annonce', 'Pour les pilotes', %s, 'active')""", (pilots,))

    body = _config(base, email=_ALICE)

    assert body["update"]["target_version"] == "1.0.0"
    assert body["features"]["it_cohortes_pilote"] is True
    assert "it-cohortes-annonce" in [c["title"] for c in body["communications"]]


def test_flag_override_and_communication_on_a_percentage_cohort_no_longer_apply(base):
    [(retired,)] = base.sql("INSERT INTO cohorts (name, description, type, config) "
                            "VALUES ('it-cohortes-retiree', '', 'percentage', %s) RETURNING id",
                            (json.dumps({"percentage": 100}),))
    [(flag,)] = base.sql("INSERT INTO feature_flags (name, plugin_slug) VALUES ('it_cohortes_pilote', %s) RETURNING id",
                         (_SLUG,))
    base.sql("INSERT INTO feature_flag_overrides (feature_id, cohort_id, value) VALUES (%s, %s, true)", (flag, retired))
    base.sql("""INSERT INTO communications (type, title, body, target_cohort_id, status)
                VALUES ('announcement', 'it-cohortes-annonce', 'Pour dix pour cent', %s, 'active')""", (retired,))
    assert base.upload("1.0.0").status_code == 303

    body = _config(base, email=_ALICE)

    assert body["update"]["target_version"] == "1.0.0"
    assert body["features"].get("it_cohortes_pilote") is not True
    assert "it-cohortes-annonce" not in [c["title"] for c in body["communications"]]


def test_config_serves_an_untargeted_campaign_to_a_device_without_address(base):
    [(pattern,)] = base.sql("INSERT INTO cohorts (name, description, type, config) "
                            "VALUES ('it-cohortes-motif', '', 'email_pattern', %s) RETURNING id",
                            (json.dumps({"pattern": ".*"}),))
    [(flag,)] = base.sql("INSERT INTO feature_flags (name, plugin_slug) VALUES ('it_cohortes_pilote', %s) RETURNING id",
                         (_SLUG,))
    base.sql("INSERT INTO feature_flag_overrides (feature_id, cohort_id, value) VALUES (%s, %s, true)", (flag, pattern))
    assert base.upload("1.0.0").status_code == 303

    body = _config(base)

    assert body["update"]["target_version"] == "1.0.0"
    assert body["features"].get("it_cohortes_pilote") is not True
    assert _config(base, email=_ALICE)["features"]["it_cohortes_pilote"] is True


# Plus de 30 caractères et des tirets : rangée comme UUID d'installation avant.
_LONG_ADDRESS = "jean-pierre.dupont-martin@interieur.gouv.fr"
_UUID = "3f2b8c1e-9d4a-4e6f-8a1b-2c3d4e5f6a7b"
_MEMBER_LINES = f"{_LONG_ADDRESS}\n  alice@example.org  \n\n"
_MEMBERS = {("email", _LONG_ADDRESS), ("email", "alice@example.org")}
_REFUSED_LINES = f"bob@example.org\npilote\n{_UUID}\n"


def _create_cohort(site, name: str, **fields):
    _page(site, "/admin/cohorts")     # pose la session d'administration
    return site.http.post("/admin/cohorts", data={"name": name, **fields}, follow_redirects=False)


def _cohort_id(site, name: str) -> int:
    [(cohort_id,)] = site.sql("SELECT id FROM cohorts WHERE name = %s", (name,))
    return cohort_id


def _members_shown(site, cohort_id: int) -> set:
    html = _page(site, f"/admin/cohorts/{cohort_id}")
    return set(re.findall(r"<td>(email|client_uuid)</td>\s*<td><code>([^<]+)</code></td>", html))


def _add_members(site, cohort_id: int, members: str):
    return site.http.post(f"/admin/cohorts/{cohort_id}/members", data={"members": members},
                          follow_redirects=False)


def _refusal(res) -> str:
    assert res.status_code == 400, res.text
    detail = res.json()["detail"]
    assert "pilote" in detail and _UUID in detail and "bob@example.org" not in detail
    assert not detail.startswith("400")
    return detail


def test_member_lines_are_stored_as_addresses_when_the_cohort_is_created(base):
    assert _create_cohort(base, "it-cohortes-saisie", type="manual", members=_MEMBER_LINES).status_code == 303
    cohort_id = _cohort_id(base, "it-cohortes-saisie")
    assert _members_shown(base, cohort_id) == _MEMBERS

    assert base.upload("1.0.0", target_mode="existing", cohort_id=str(cohort_id)).status_code == 303
    assert _config(base, email=_LONG_ADDRESS)["update"]["target_version"] == "1.0.0"
    assert _config(base, email="bob@example.org")["update"] is None


def test_member_lines_are_stored_as_addresses_when_members_are_added(base):
    assert _create_cohort(base, "it-cohortes-saisie", type="manual").status_code == 303
    cohort_id = _cohort_id(base, "it-cohortes-saisie")
    assert _add_members(base, cohort_id, _MEMBER_LINES).status_code == 303
    assert _members_shown(base, cohort_id) == _MEMBERS


def test_cohort_creation_refuses_a_line_without_an_at_sign_and_creates_nothing(base):
    _refusal(_create_cohort(base, "it-cohortes-saisie", members=_REFUSED_LINES))
    assert base.sql("SELECT count(*) FROM cohorts WHERE name = 'it-cohortes-saisie'") == [(0,)]


def test_member_addition_refuses_a_line_without_an_at_sign_and_adds_nobody(base):
    assert _create_cohort(base, "it-cohortes-saisie", members=_ALICE).status_code == 303
    cohort_id = _cohort_id(base, "it-cohortes-saisie")
    _refusal(_add_members(base, cohort_id, _REFUSED_LINES))
    assert _members_shown(base, cohort_id) == {("email", _ALICE)}


def test_deploy_refuses_an_address_list_with_a_line_without_an_at_sign(base):
    before = base.sql("SELECT count(*) FROM cohorts")

    _refusal(base.upload("1.0.0", target_mode="emails", emails=_REFUSED_LINES))
    preview = base.http.post(f"/admin/catalog/{base.plugin_id}/deploy-preview", headers={"x-admin-token": _TOKEN},
                             json={"version": "1.0.0", "target_mode": "emails", "emails": _REFUSED_LINES}).json()

    assert preview["ok"] is False and "pilote" in preview["error"] and _UUID in preview["error"]
    assert (base.versions(), base.active_campaigns(), base.stored_files()) == ({}, [], [])
    assert base.sql("SELECT count(*) FROM cohorts") == before


def test_refusal_names_five_lines_at_most_and_cuts_a_long_one():
    from app.admin.services import cohorts
    lines = ["x" * 500] + [f"ligne-{n}" for n in range(6)]
    with pytest.raises(cohorts.MemberError) as refused:
        cohorts.parse_member_lines("\n".join(lines))
    message = str(refused.value)
    assert "x" * 40 + "…" in message and "x" * 41 not in message
    assert "ligne-3" in message and "ligne-4" not in message


def test_cohort_page_marks_a_uuid_member_as_ignored(base):
    assert _create_cohort(base, "it-cohortes-saisie", members=_ALICE).status_code == 303
    cohort_id = _cohort_id(base, "it-cohortes-saisie")
    base.sql("INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value) VALUES (%s, 'client_uuid', %s)",
             (cohort_id, _UUID))

    rows = re.findall(r"<tr>.*?</tr>", _page(base, f"/admin/cohorts/{cohort_id}"), flags=re.S)

    [uuid_row] = [row for row in rows if _UUID in row]
    [address_row] = [row for row in rows if _ALICE in row]
    assert "ignoré" in uuid_row and "ignoré" not in address_row


def test_cohort_page_shows_an_ignored_member_older_than_the_members_it_lists(base):
    assert _create_cohort(base, "it-cohortes-saisie", members=_ALICE).status_code == 303
    cohort_id = _cohort_id(base, "it-cohortes-saisie")
    base.sql("""INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value, added_at)
                VALUES (%s, 'client_uuid', %s, now() - interval '1 year')""", (cohort_id, _UUID))
    base.sql("""INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value)
                SELECT %s, 'email', 'membre' || n || '@example.org' FROM generate_series(1, 150) n""", (cohort_id,))

    rows = re.findall(r"<tr>.*?</tr>", _page(base, f"/admin/cohorts/{cohort_id}"), flags=re.S)

    [uuid_row] = [row for row in rows if _UUID in row]
    assert "ignoré" in uuid_row


def test_cohort_page_shows_every_ignored_member_and_still_the_latest_addresses(base):
    assert _create_cohort(base, "it-cohortes-saisie", members=_ALICE).status_code == 303
    cohort_id = _cohort_id(base, "it-cohortes-saisie")
    base.sql("""INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value)
                SELECT %s, 'client_uuid', 'installation-' || n FROM generate_series(1, 120) n""", (cohort_id,))
    assert _add_members(base, cohort_id, "bob@example.org").status_code == 303

    rows = re.findall(r"<tr>.*?</tr>", _page(base, f"/admin/cohorts/{cohort_id}"), flags=re.S)

    assert sum("ignoré" in row for row in rows) == 120
    assert [row for row in rows if "bob@example.org" in row] and [row for row in rows if _ALICE in row]


def test_cohort_form_offers_no_type_choice_and_creates_a_manual_cohort(base):
    form = _page(base, "/admin/cohorts").split('hx-post="/admin/cohorts"')[1].split("</form>")[0]
    assert re.findall(r'<option value="([a-z_]+)"', form) == ["manual", "email_pattern"]
    assert 'name="name"' in form and 'name="members"' in form

    assert _create_cohort(base, "it-cohortes-saisie", members=_ALICE).status_code == 303
    assert base.sql("SELECT type FROM cohorts WHERE name = 'it-cohortes-saisie'") == [("manual",)]
    assert _members_shown(base, _cohort_id(base, "it-cohortes-saisie")) == {("email", _ALICE)}


@pytest.mark.parametrize("type", ["percentage", "keycloak_group", "inconnu"])
def test_cohort_of_another_type_is_refused_and_nothing_is_created(base, type):
    res = _create_cohort(base, "it-cohortes-refusee", type=type, members=_ALICE)
    assert res.status_code == 400
    assert "manuelle" in res.json()["detail"]
    assert base.sql("SELECT count(*) FROM cohorts WHERE name = 'it-cohortes-refusee'") == [(0,)]


_REFUSED_TARGETS = [
    ("none", "pas tout le parc"),
    ("unknown", "Cohorte introuvable"),
    ("percentage", "cohorte en pourcentage"),
]


@pytest.fixture
def targets(base):
    """Un artefact publié et les cibles possibles d'une campagne : {nom: target_cohort_id}."""
    assert base.upload("1.0.0", action="publish_only").status_code == 303
    [(base.artifact_id,)] = base.sql("SELECT artifact_id FROM plugin_versions WHERE plugin_id = %s",
                                     (base.plugin_id,))
    insert = "INSERT INTO cohorts (name, description, type, config) VALUES (%s, '', %s, %s) RETURNING id"
    [(pilots,)] = base.sql(insert, ("it-cohortes-pilotes", "manual", "{}"))
    [(share,)] = base.sql(insert, ("it-cohortes-dix", "percentage", json.dumps({"percentage": 10})))
    base.targets = {"none": None, "unknown": 2147483000, "percentage": share, "manual": pilots}
    return base


def _campaigns_created(site) -> list:
    return site.sql("""SELECT status, is_experiment, target_cohort_id FROM campaigns
                       WHERE name = 'it-cohortes-essai'""")


def _campaign_form(site, target: str, **fields):
    cohort_id = site.targets[target]
    _page(site, "/admin/campaigns")     # pose la session d'administration
    return site.http.post("/admin/campaigns", follow_redirects=False, data={
        "name": "it-cohortes-essai", "artifact_id": str(site.artifact_id),
        "target_cohort_id": "" if cohort_id is None else str(cohort_id), **fields})


@pytest.mark.parametrize("start_status", ["draft", "active"])
@pytest.mark.parametrize("target, message", _REFUSED_TARGETS)
def test_campaign_form_refuses_an_experiment_without_an_explicit_cohort(targets, target, message, start_status):
    res = _campaign_form(targets, target, is_experiment="true", start_status=start_status)
    assert res.status_code == 400
    assert message in res.json()["detail"]
    assert _campaigns_created(targets) == []


def test_campaign_form_creates_an_experiment_on_a_manual_cohort_and_ordinary_campaigns(targets):
    assert _campaign_form(targets, "manual", is_experiment="true", start_status="active").status_code == 303
    assert _campaigns_created(targets) == [("active", True, targets.targets["manual"])]
    targets.sql("DELETE FROM campaigns WHERE name = 'it-cohortes-essai'")

    for target in ("none", "manual"):
        assert _campaign_form(targets, target).status_code == 303
    assert sorted(_campaigns_created(targets), key=str) == sorted(
        [("draft", False, None), ("draft", False, targets.targets["manual"])], key=str)


# Une campagne ordinaire aussi : sa cohorte doit exister et ne pas être du type retiré.
_REFUSED_ORDINARY_TARGETS = [("percentage", "cohorte en pourcentage"), ("unknown", "Cohorte introuvable")]


@pytest.mark.parametrize("start_status", ["draft", "active"])
@pytest.mark.parametrize("target, message", _REFUSED_ORDINARY_TARGETS)
def test_campaign_form_refuses_an_ordinary_campaign_on_a_percentage_cohort(targets, target, message, start_status):
    res = _campaign_form(targets, target, start_status=start_status)
    assert res.status_code == 400
    assert message in res.json()["detail"]
    assert _campaigns_created(targets) == []


def _campaign_api(site, target: str, **body):
    return site.http.post("/api/campaigns", headers={"X-Admin-Token": _TOKEN}, json={
        "name": "it-cohortes-essai", "plugin_id": site.plugin_id, "artifact_id": site.artifact_id,
        "target_cohort_id": site.targets[target], **body})


@pytest.mark.parametrize("status", ["draft", "active"])
@pytest.mark.parametrize("target, message", [*_REFUSED_TARGETS, ("not-a-number", "Cohorte invalide")])
def test_campaign_api_refuses_an_experiment_without_an_explicit_cohort(targets, target, message, status):
    targets.targets["not-a-number"] = "pilotes"
    res = _campaign_api(targets, target, is_experiment=True, status=status)
    assert res.status_code == 400
    body = res.json()
    assert body["ok"] is False and message in body["error"]
    assert _campaigns_created(targets) == []


def test_campaign_api_creates_an_experiment_on_a_manual_cohort_and_ordinary_campaigns(targets):
    assert _campaign_api(targets, "manual", is_experiment=True, status="active").status_code == 201
    assert _campaigns_created(targets) == [("active", True, targets.targets["manual"])]
    targets.sql("DELETE FROM campaigns WHERE name = 'it-cohortes-essai'")

    for target in ("none", "manual"):
        assert _campaign_api(targets, target).status_code == 201
    assert sorted(_campaigns_created(targets), key=str) == sorted(
        [("draft", False, None), ("draft", False, targets.targets["manual"])], key=str)


@pytest.mark.parametrize("status", ["draft", "active"])
@pytest.mark.parametrize("target, message", _REFUSED_ORDINARY_TARGETS)
def test_campaign_api_refuses_an_ordinary_campaign_on_a_percentage_cohort(targets, target, message, status):
    res = _campaign_api(targets, target, status=status)
    assert res.status_code == 400
    body = res.json()
    assert body["ok"] is False and message in body["error"]
    assert _campaigns_created(targets) == []


def test_plugin_deploy_api_refuses_a_percentage_cohort(targets):
    res = targets.http.post(
        f"/api/plugins/{_SLUG}/deploy", headers={"X-Admin-Token": _TOKEN},
        data={"version": "2.0.0", "strategy": "immediate", "cohort_id": str(targets.targets["percentage"])},
        files={"binary": (f"{_SLUG}-2.0.0.xpi", _xpi("2.0.0"), "application/octet-stream")})
    assert res.status_code == 400
    assert "cohorte en pourcentage" in res.json()["error"]
    assert targets.versions() == {"1.0.0": "published"}
    assert targets.sql("SELECT count(*) FROM campaigns WHERE plugin_id = %s", (targets.plugin_id,)) == [(0,)]
    assert len(targets.stored_files()) == 1


def test_deploy_forms_refuse_a_percentage_cohort_and_leave_nothing_behind(targets):
    retired = str(targets.targets["percentage"])
    _page(targets, "/admin/campaigns")     # pose la session d'administration
    refusals = [
        targets.upload("2.0.0", target_mode="existing", cohort_id=retired),
        _wizard(targets, target_mode="existing", cohort_id=retired, deploy_type="urgent"),
    ]
    for res in refusals:
        assert res.status_code == 400
        assert "cohorte en pourcentage" in res.json()["detail"]
    assert targets.versions() == {"1.0.0": "published"}
    assert targets.sql("SELECT count(*) FROM campaigns WHERE plugin_id = %s", (targets.plugin_id,)) == [(0,)]
    assert len(targets.stored_files()) == 1


def test_cohort_screens_show_a_percentage_cohort_as_retired(targets):
    rows = re.findall(r"<tr>.*?</tr>", _page(targets, "/admin/cohorts"), flags=re.S)
    [retired] = [row for row in rows if "it-cohortes-dix" in row]
    [manual] = [row for row in rows if "it-cohortes-pilotes" in row]
    assert "retirée" in retired and "retirée" not in manual
    assert "retirée" in _page(targets, f"/admin/cohorts/{targets.targets['percentage']}")
    assert "retirée" not in _page(targets, f"/admin/cohorts/{targets.targets['manual']}")


@pytest.mark.parametrize("path", ["/admin/campaigns/new", "/admin/deploy", "/admin/catalog/{plugin}",
                                  "/admin/flags/{flag}", "/admin/communications/new"])
def test_select_lists_do_not_offer_a_percentage_cohort(targets, path):
    [(flag,)] = targets.sql("INSERT INTO feature_flags (name, plugin_slug) VALUES ('it_cohortes_pilote', %s) "
                            "RETURNING id", (_SLUG,))
    html = _page(targets, path.format(plugin=targets.plugin_id, flag=flag))
    assert "it-cohortes-pilotes" in html
    assert "it-cohortes-dix" not in html


class _Op:
    """Tient lieu d'alembic.op : les ordres de la migration partent sur le curseur du test."""
    as_sql = False

    def __init__(self, cur):
        self.cur = cur

    def get_context(self):
        return self

    def get_bind(self):
        return self

    def exec_driver_sql(self, sql):
        self.cur.execute(sql)
        return self

    def first(self):
        return self.cur.fetchone()


def _load_migration(file_name: str, cur):
    path = os.path.join(_REPO_ROOT, "alembic", "versions", file_name)
    spec = importlib.util.spec_from_file_location(f"it_migration_{file_name[:3]}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.op = _Op(cur)
    return module


@pytest.fixture
def migration(fixt):
    """La migration 016, branchée sur la transaction du test, sur une base qui ne l'a pas reçue
    et ne tient aucun autre membre UUID."""
    module = _load_migration("016_cohort_members_addresses.py", fixt.cur)
    fixt.cur.execute("DELETE FROM cohort_members WHERE identifier_type = 'client_uuid'")
    fixt.cur.execute("DELETE FROM admin_audit_log WHERE action = 'cohort.uuid_members_replaced'")
    return module


def _relay_pair(cur, client_uuid: str, email: str, *, age_days: int, revoked: bool = False) -> None:
    cur.execute("""
        INSERT INTO relay_clients (client_uuid, email, relay_client_id, relay_key_hash, created_at, revoked_at)
        VALUES (%s, %s, %s, 'x', now() - make_interval(days => %s), CASE WHEN %s THEN now() END)
    """, (client_uuid, email, f"it-cohortes-{uuid.uuid4()}", age_days, revoked))


def _members(cur, cohort_id: int) -> set:
    cur.execute("SELECT identifier_type, identifier_value FROM cohort_members WHERE cohort_id = %s", (cohort_id,))
    return set(cur.fetchall())


def _installation(cur, plugin_id: int, client_uuid: str, email: str, last_seen_at) -> None:
    cur.execute("""
        INSERT INTO plugin_installations (plugin_id, client_uuid, email, installed_version, status, last_seen_at)
        VALUES (%s, %s, %s, '0.9.0', 'active', %s)
    """, (plugin_id, client_uuid, email, last_seen_at))


def _migration_log(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "alembic.runtime.migration"]


def test_migration_replaces_uuid_members_by_the_known_address(fixt, migration, caplog):
    enrolled, revoked, seen, known_member, unknown, upper, no_address, twin_a, twin_b = (
        str(uuid.uuid4()) for _ in range(9))
    not_a_uuid = "poste-de-recette-sans-arobase-0001"
    # La paire en cours l'emporte sur une paire révoquée plus récente et sur l'adresse vue par /config.
    _relay_pair(fixt.cur, enrolled, "Enrolled@Example.org", age_days=10)
    _relay_pair(fixt.cur, enrolled, "old@example.org", age_days=1, revoked=True)
    fixt.device("0.9.0", email="other@example.org", client_uuid=enrolled)
    _relay_pair(fixt.cur, revoked, "older@example.org", age_days=5, revoked=True)
    _relay_pair(fixt.cur, revoked, "latest@example.org", age_days=1, revoked=True)
    fixt.device("0.9.0", email="seen@example.org", client_uuid=seen)
    _relay_pair(fixt.cur, known_member, "alice@example.org", age_days=1)
    _relay_pair(fixt.cur, upper, "upper@example.org", age_days=1)
    fixt.device("0.9.0", email="", client_uuid=no_address)
    _relay_pair(fixt.cur, twin_a, "twin@example.org", age_days=1)
    _relay_pair(fixt.cur, twin_b, "Twin@example.org", age_days=2)
    cohort = _cohort(fixt.cur, "it-cohortes-migration", "manual", {}, members=[
        ("email", "ALICE@example.org"), ("client_uuid", enrolled), ("client_uuid", revoked), ("client_uuid", seen),
        ("client_uuid", known_member), ("client_uuid", unknown), ("client_uuid", upper.upper()),
        ("client_uuid", no_address), ("client_uuid", twin_a), ("client_uuid", twin_b), ("client_uuid", not_a_uuid)])
    other_cohort = _cohort(fixt.cur, "it-cohortes-migration-bis", "manual", {}, members=[("client_uuid", seen)])
    left = {("client_uuid", unknown), ("client_uuid", no_address), ("client_uuid", not_a_uuid)}

    with caplog.at_level(logging.INFO, logger="alembic.runtime.migration"):
        migration.upgrade()

        members = _members(fixt.cur, cohort)
        assert {m for m in members if m[0] == "client_uuid"} == left
        addresses = {value for kind, value in members if kind == "email"}
        assert sorted(a.lower() for a in addresses) == [
            "alice@example.org", "enrolled@example.org", "latest@example.org",
            "seen@example.org", "twin@example.org", "upper@example.org"]
        assert {"ALICE@example.org", "Enrolled@Example.org"} <= addresses
        assert _members(fixt.cur, other_cohort) == {("email", "seen@example.org")}
        assert _migration_log(caplog) == [
            "cohort_members: 8 UUID member(s) replaced by an address, 3 left without a known address"]

        fixt.cur.execute("SELECT actor_email, resource_type, payload FROM admin_audit_log "
                         "WHERE action = 'cohort.uuid_members_replaced'")
        assert fixt.cur.fetchall() == [("migration", "cohort", {"replaced": 8, "left": 3})]

        # Rejouée, elle ne lit plus les membres UUID restés : une adresse apprise depuis n'y change rien.
        fixt.device("0.9.0", email="later@example.org", client_uuid=unknown)
        migration.upgrade()

        assert _members(fixt.cur, cohort) == members
        assert _migration_log(caplog)[1:] == [
            "cohort_members: UUID members were already replaced on this base, nothing changed"]

    migration.downgrade()
    assert _members(fixt.cur, cohort) == members


def test_migrated_member_is_served_and_the_one_left_is_not(fixt, mod, migration):
    enrolled, unknown = str(uuid.uuid4()), str(uuid.uuid4())
    _relay_pair(fixt.cur, enrolled, _ALICE, age_days=1)
    cohort = _cohort(fixt.cur, "it-cohortes-migration", "manual", {},
                     members=[("client_uuid", enrolled), ("client_uuid", unknown)])

    migration.upgrade()

    assert cohort in mod._resolve_device_cohorts(fixt.cur, email=_ALICE, client_uuid=enrolled)
    assert cohort not in mod._resolve_device_cohorts(fixt.cur, email="bob@example.org", client_uuid=unknown)


def test_migration_turns_an_address_filed_as_a_uuid_into_an_address_member(fixt, mod, migration):
    # Une adresse longue à tiret a longtemps été rangée comme UUID d'installation.
    cohort = _cohort(fixt.cur, "it-cohortes-migration", "manual", {}, members=[
        ("client_uuid", _LONG_ADDRESS), ("email", _ALICE), ("client_uuid", "ALICE@example.org")])

    migration.upgrade()

    assert _members(fixt.cur, cohort) == {("email", _LONG_ADDRESS), ("email", _ALICE)}
    assert cohort in mod._resolve_device_cohorts(fixt.cur, email=_LONG_ADDRESS, client_uuid=str(uuid.uuid4()))


def test_migration_keeps_the_date_the_member_was_added(fixt, migration):
    # La page de la cohorte liste les adresses de la plus récente à la plus ancienne : l'adresse
    # de remplacement garde la date à laquelle la personne a été ajoutée.
    installation = fixt.device("0.9.0", email=_ALICE)
    cohort = _cohort(fixt.cur, "it-cohortes-migration", "manual", {}, members=[("client_uuid", installation)])
    fixt.cur.execute("UPDATE cohort_members SET added_at = '2026-01-15T10:00:00+00' WHERE cohort_id = %s", (cohort,))

    migration.upgrade()

    fixt.cur.execute("SELECT identifier_type, identifier_value, added_at::date::text FROM cohort_members "
                     "WHERE cohort_id = %s", (cohort,))
    assert fixt.cur.fetchall() == [("email", _ALICE, "2026-01-15")]


def test_migration_changes_nothing_without_uuid_members(fixt, migration, caplog):
    cohort = _cohort(fixt.cur, "it-cohortes-migration", "manual", {}, members=[("email", _ALICE)])

    with caplog.at_level(logging.INFO, logger="alembic.runtime.migration"):
        migration.upgrade()

    assert _members(fixt.cur, cohort) == {("email", _ALICE)}
    assert _migration_log(caplog) == [
        "cohort_members: 0 UUID member(s) replaced by an address, 0 left without a known address"]


def test_migration_takes_the_address_seen_last_among_the_plugins_of_an_installation(fixt, migration):
    installation = str(uuid.uuid4())
    other_plugins = []
    for slug in ("it-cohortes-plugin-a", "it-cohortes-plugin-b"):
        fixt.cur.execute("INSERT INTO plugins (slug, name, device_type, status) VALUES (%s, %s, %s, 'active') "
                         "RETURNING id", (slug, slug, _DEVICE_TYPE))
        other_plugins.append(fixt.cur.fetchone()[0])
    plugin_a, plugin_b = other_plugins
    now = datetime.now(UTC)
    # Ni la première ni la dernière insérée : la plus récente est au milieu.
    _installation(fixt.cur, plugin_a, installation, "old@example.org", now - timedelta(days=10))
    _installation(fixt.cur, fixt.plugin_id, installation, "new@example.org", now - timedelta(days=1))
    _installation(fixt.cur, plugin_b, installation, "never@example.org", None)
    cohort = _cohort(fixt.cur, "it-cohortes-migration", "manual", {}, members=[("client_uuid", installation)])

    migration.upgrade()

    assert _members(fixt.cur, cohort) == {("email", "new@example.org")}


def test_schema_sql_carries_the_statement_of_migration_016(migration):
    with open(os.path.join(_REPO_ROOT, "db", "schema.sql"), encoding="utf-8") as f:
        schema = " ".join(f.read().split())
    assert " ".join(migration._REPLACE.split()) + ";" in schema


# ── Migration 017 : le pourcentage n'est plus une cohorte ────────────────────

@pytest.fixture
def retirement(fixt):
    """La migration 017, branchée sur la transaction du test, sur une base qui ne l'a pas reçue
    et ne tient aucune cohorte en pourcentage."""
    module = _load_migration("017_single_percentage.py", fixt.cur)
    retired = "(SELECT id FROM cohorts WHERE type = 'percentage')"
    fixt.cur.execute(f"UPDATE campaigns SET target_cohort_id = NULL WHERE target_cohort_id IN {retired}")
    fixt.cur.execute(f"DELETE FROM communications WHERE target_cohort_id IN {retired}")
    fixt.cur.execute("DELETE FROM cohorts WHERE type = 'percentage'")
    fixt.cur.execute("DELETE FROM admin_audit_log WHERE action = 'cohort.percentage_retired'")
    return module


def _campaign_targets(cur, campaign_ids) -> dict:
    cur.execute("SELECT id, target_cohort_id, rollout_config FROM campaigns WHERE id = ANY(%s)", (list(campaign_ids),))
    return {row[0]: (row[1], row[2]) for row in cur.fetchall()}


def _percentage_cohorts(cur) -> set:
    cur.execute("SELECT id FROM cohorts WHERE type = 'percentage'")
    return {row[0] for row in cur.fetchall()}


# (config de la cohorte, palier fixe de la campagne qui la visait)
_MIGRATED = [
    ({"percentage": 10}, 10),
    ({"percentage": 100}, 100),
    ({"percentage": 150}, 100),
    ({"percentage": "25"}, 25),
    ({"percentage": " 30 "}, 30),
    ({"percentage": 40.0}, 40),
    # Config enregistrée comme une chaîne JSON qui contient l'objet : l'application la décodait.
    (json.dumps({"percentage": 15}), 15),
    # Illisible : la cohorte n'admettait personne.
    ("pas du JSON", 0),
    ({"percentage": 12.5}, 0),
    ({"percentage": "abc"}, 0),
    ({"percentage": True}, 0),
    ({"percentage": -5}, 0),
    ({}, 0),
    ([10], 0),
]


def test_migration_moves_campaigns_of_percentage_cohorts_to_a_fixed_stage(fixt, retirement, caplog):
    from app.services import update_rules
    cur = fixt.cur
    _, artifact_id = fixt.version("1.0.0")
    stages = {"stages": [{"percent": 5, "duration_hours": 24}, {"percent": 100, "duration_hours": 0}]}
    statuses = ["active", "paused", "draft", "completed"]

    expected = {}
    for i, (config, percent) in enumerate(_MIGRATED):
        cohort = _cohort(cur, f"it-cohortes-pourcentage-{i}", "percentage", config)
        campaign = fixt.campaign(artifact_id, target_cohort_id=cohort, status=statuses[i % 4],
                                 rollout_config=stages if i % 2 == 0 else None)
        expected[campaign] = (None, update_rules.fixed_stage_config(percent))

    # Encore visée par un flag : la campagne part, la cohorte reste.
    flagged = _cohort(cur, "it-cohortes-pourcentage-flag", "percentage", {"percentage": 10})
    expected[fixt.campaign(artifact_id, target_cohort_id=flagged, status="draft")] = (
        None, update_rules.fixed_stage_config(10))
    cur.execute("INSERT INTO feature_flags (name, plugin_slug) VALUES ('it_cohortes_retiree', 'it-cohortes') RETURNING id")
    cur.execute("INSERT INTO feature_flag_overrides (feature_id, cohort_id, value) VALUES (%s, %s, true)",
                (cur.fetchone()[0], flagged))
    announced = _cohort(cur, "it-cohortes-pourcentage-annonce", "percentage", {"percentage": 20})
    cur.execute("""INSERT INTO communications (type, title, body, target_cohort_id, status)
                   VALUES ('announcement', 'it-cohortes-annonce', 'x', %s, 'active')""", (announced,))
    # Une expérimentation n'est pas touchée : sans cohorte, elle épinglerait sa version sur tout le parc.
    trial = _cohort(cur, "it-cohortes-pourcentage-essai", "percentage", {"percentage": 30})
    expected[fixt.campaign(artifact_id, target_cohort_id=trial, is_experiment=True, rollout_config=stages)] = (
        trial, stages)
    _cohort(cur, "it-cohortes-pourcentage-orpheline", "percentage", {"percentage": 50})
    manual = _cohort(cur, "it-cohortes-manuelle", "manual", {}, members=[("email", _ALICE)])
    expected[fixt.campaign(artifact_id, target_cohort_id=manual, status="draft", rollout_config=stages)] = (
        manual, stages)

    moved, deleted = len(_MIGRATED) + 1, len(_MIGRATED) + 1
    with caplog.at_level(logging.INFO, logger="alembic.runtime.migration"):
        retirement.upgrade()

        assert _campaign_targets(cur, expected) == expected
        assert _percentage_cohorts(cur) == {flagged, announced, trial}
        cur.execute("SELECT count(*) FROM feature_flag_overrides WHERE cohort_id = %s", (flagged,))
        assert cur.fetchone() == (1,)
        assert _migration_log(caplog) == [
            f"cohorts: {moved} campaign(s) moved from a percentage cohort to a fixed stage, "
            f"{deleted} percentage cohort(s) deleted, 3 kept as retired, "
            "1 experiment(s) left on a retired cohort"]
        cur.execute("SELECT actor_email, resource_type, payload FROM admin_audit_log "
                    "WHERE action = 'cohort.percentage_retired'")
        assert cur.fetchall() == [("migration", "cohort", {
            "moved": moved, "deleted": deleted, "kept": 3, "experiments": 1})]

        # Rejouée sur une base inchangée, elle ne touche à rien et n'écrit rien au journal d'audit.
        retirement.upgrade()

        assert _campaign_targets(cur, expected) == expected
        assert _percentage_cohorts(cur) == {flagged, announced, trial}
        assert _migration_log(caplog)[1:] == [
            "cohorts: percentage cohorts were already retired on this base, nothing changed"]

        # Une campagne qu'un pod de la version précédente a écrite depuis (montée de version,
        # retour arrière) passe en palier fixe au passage suivant.
        late = _cohort(cur, "it-cohortes-pourcentage-tardive", "percentage", {"percentage": 10})
        expected[fixt.campaign(artifact_id, target_cohort_id=late, status="active")] = (
            None, update_rules.fixed_stage_config(10))
        retirement.upgrade()

        assert _campaign_targets(cur, expected) == expected
        assert _percentage_cohorts(cur) == {flagged, announced, trial}
        assert _migration_log(caplog)[2:] == [
            "cohorts: 1 campaign(s) moved from a percentage cohort to a fixed stage, "
            "1 percentage cohort(s) deleted, 3 kept as retired, 1 experiment(s) left on a retired cohort"]
        cur.execute("SELECT payload FROM admin_audit_log "
                    "WHERE action = 'cohort.percentage_retired' ORDER BY id")
        assert [row[0] for row in cur.fetchall()] == [
            {"moved": moved, "deleted": deleted, "kept": 3, "experiments": 1},
            {"moved": 1, "deleted": 1, "kept": 3, "experiments": 1}]

    retirement.downgrade()
    assert _campaign_targets(cur, expected) == expected


def test_migration_017_logs_zeros_when_there_is_nothing_to_retire(fixt, retirement, caplog):
    with caplog.at_level(logging.INFO, logger="alembic.runtime.migration"):
        retirement.upgrade()
    assert _migration_log(caplog) == [
        "cohorts: 0 campaign(s) moved from a percentage cohort to a fixed stage, "
        "0 percentage cohort(s) deleted, 0 kept as retired, 0 experiment(s) left on a retired cohort"]


def test_schema_sql_carries_the_statement_of_migration_017(retirement):
    with open(os.path.join(_REPO_ROOT, "db", "schema.sql"), encoding="utf-8") as f:
        schema = " ".join(f.read().split())
    assert " ".join(retirement._RETIRE.split()) + ";" in schema
