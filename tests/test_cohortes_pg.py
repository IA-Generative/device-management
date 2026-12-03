"""Intégration (vrai Postgres) — le ciblage par cohorte ne tombe plus en panne en silence.

Une cohorte mal configurée retirait la directive de mise à jour, les flags et
les communications à tous les postes, sans journal : `/config` évalue toutes
les cohortes pour chaque poste, et l'erreur de l'une emportait la réponse.

Marqué `integration`. Même montage que tests/test_deploy_guidance_pg.py.
"""
# ruff: noqa: F811 — les fixtures importées sont redéclarées en paramètres de test
from __future__ import annotations

import json
import logging
import uuid

import pytest

from tests.test_deploy_guidance_pg import (  # noqa: F401 — fixtures pytest
    _SLUG,
    _db_url,
    fixt,
    mod,
    site,
)

pytestmark = pytest.mark.integration

_ALICE = "alice@example.org"

# (type, config illisible pour ce type, mot attendu dans le motif journalisé)
_INVALID = [
    ("percentage", {"percentage": "abc"}, "percentage"),
    ("percentage", {"percentage": ""}, "percentage"),
    ("percentage", {}, "percentage"),
    ("percentage", [5], "JSON object"),
    ("email_pattern", {}, "pattern"),
    ("email_pattern", {"pattern": ""}, "pattern"),
    ("email_pattern", {"pattern": "("}, "pattern"),
    ("email_pattern", "pas un objet", "JSON object"),
    ("keycloak_group", {}, "group_name"),
    ("keycloak_group", {"group_name": ""}, "group_name"),
]


def _cohort(cur, name: str, type: str, config, members=()) -> int:
    cur.execute("INSERT INTO cohorts (name, description, type, config) VALUES (%s, '', %s, %s) RETURNING id",
                (name, type, json.dumps(config)))
    cohort_id = cur.fetchone()[0]
    for id_type, value in members:
        cur.execute("INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value) VALUES (%s, %s, %s)",
                    (cohort_id, id_type, value))
    return cohort_id


@pytest.mark.parametrize("ctype, config, _reason", _INVALID)
def test_invalid_cohort_is_left_out_and_the_valid_ones_still_match(fixt, mod, ctype, config, _reason):
    manual = _cohort(fixt.cur, "it-cohortes-manuelle", "manual", {}, members=[("email", _ALICE)])
    everyone = _cohort(fixt.cur, "it-cohortes-tous", "percentage", {"percentage": 100})
    pattern = _cohort(fixt.cur, "it-cohortes-motif", "email_pattern", {"pattern": r".*@example\.org"})
    broken = _cohort(fixt.cur, "it-cohortes-invalide", ctype, config)

    matched = mod._resolve_device_cohorts(fixt.cur, email=_ALICE, client_uuid=str(uuid.uuid4()))

    assert {manual, everyone, pattern} <= set(matched)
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
        assert str(broken) in message and ctype in message and reason in message
        assert _ALICE not in message and client_uuid not in message

        clock[0] += 599
        resolve()
        assert len(_warnings_about(caplog, "it-cohortes-invalide")) == 1
        clock[0] += 2
        resolve()
        assert len(_warnings_about(caplog, "it-cohortes-invalide")) == 2


# ═════════════════════════════════════════════════════════════════════════════
# De bout en bout — HTTP, données validées en base
# ═════════════════════════════════════════════════════════════════════════════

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
    assert base.upload("1.0.0", target_mode="emails", emails=_ALICE).status_code == 303
    [(pilots,)] = base.sql("SELECT target_cohort_id FROM campaigns WHERE plugin_id = %s", (base.plugin_id,))
    [(flag,)] = base.sql("INSERT INTO feature_flags (name, plugin_slug) VALUES ('it_cohortes_pilote', %s) RETURNING id",
                         (_SLUG,))
    base.sql("INSERT INTO feature_flag_overrides (feature_id, cohort_id, value) VALUES (%s, %s, true)", (flag, pilots))
    base.sql("""INSERT INTO communications (type, title, body, target_cohort_id, status)
                VALUES ('announcement', 'it-cohortes-annonce', 'Pour les pilotes', %s, 'active')""", (pilots,))
    base.sql("INSERT INTO cohorts (name, description, type, config) VALUES ('it-cohortes-invalide', '', 'percentage', %s)",
             (json.dumps({"percentage": "abc"}),))

    body = _config(base, email=_ALICE)

    assert body["update"]["target_version"] == "1.0.0"
    assert body["features"]["it_cohortes_pilote"] is True
    assert "it-cohortes-annonce" in [c["title"] for c in body["communications"]]
