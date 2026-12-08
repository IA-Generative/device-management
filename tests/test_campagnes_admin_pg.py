"""Cycle de vie d'une campagne et d'une communication, sur une vraie base.

Une campagne terminée ou annulée, une communication terminée ou expirée ne
reviennent plus en vie : réactivée, une campagne terminée auto-complétait au
passage les campagnes qui l'avaient remplacée. Elles passent seulement d'un
statut terminé à l'autre. Toutes les routes appliquent la même règle, celle
du service.
"""
# ruff: noqa: F811 — les fixtures importées sont redéclarées en paramètres de test
from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from app.services import update_rules
from tests.test_deploy_guidance_pg import (  # noqa: F401 — fixtures pytest
    _TOKEN,
    _db_url,
    _page,
    mod,
    site,
)
from tests.test_update_rules import _previous_version_percent

pytestmark = pytest.mark.integration

_ADMIN = {"x-admin-token": _TOKEN}


@pytest.fixture
def live(site):
    """`site`, débarrassé avant et après des communications que ces tests écrivent."""
    def clean():
        site.sql("DELETE FROM communications WHERE title LIKE %s", ("it-campagnes-%",))
    clean()
    try:
        yield site
    finally:
        clean()


def _campaign(site, status: str, artifact_id=None) -> int:
    [(campaign_id,)] = site.sql(
        "INSERT INTO campaigns (name, status, plugin_id, artifact_id) VALUES ('it-campagnes', %s, %s, %s) "
        "RETURNING id", (status, site.plugin_id, artifact_id))
    return campaign_id


def _status(site, table: str, row_id: int) -> str:
    [(status,)] = site.sql(f"SELECT status FROM {table} WHERE id = %s", (row_id,))  # noqa: S608 — table fixée
    return status


def _general(site) -> int:
    """Une campagne générale active, celle qu'une réactivation auto-compléterait."""
    assert site.upload("1.0.0").status_code == 303
    [(artifact_id,)] = site.sql("SELECT artifact_id FROM campaigns WHERE plugin_id = %s AND status = 'active'",
                                (site.plugin_id,))
    return artifact_id


def _act(site, how: str, campaign_id: int):
    if how.startswith("api/"):
        return site.http.patch(f"/api/campaigns/{campaign_id}/{how[4:]}", headers=_ADMIN)
    if how.startswith("catalog/"):
        path = f"/admin/catalog/{site.plugin_id}/deployments/{campaign_id}/{how[8:]}"
    else:
        screen, action = how.split("/")
        path = f"/admin/{screen}/{campaign_id}/{action}"
    _page(site, "/admin/cohorts")     # pose la session d'administration
    return site.http.post(path, follow_redirects=False)


_REVIVING = ["campaigns/activate", "campaigns/pause", "campaigns/resume",
             "deploy/pause", "deploy/resume",
             "catalog/pause", "catalog/resume",
             "api/start", "api/pause", "api/resume"]


@pytest.mark.parametrize("how", _REVIVING)
@pytest.mark.parametrize("finished", ["completed", "rolled_back"])
def test_finished_campaign_cannot_leave_the_finished_statuses(site, finished, how):
    artifact_id = _general(site)
    campaign_id = _campaign(site, finished, artifact_id)

    res = _act(site, how, campaign_id)

    assert res.status_code == 409, res.text
    message = res.json()["error"] if how.startswith("api/") else res.json()["detail"]
    assert "Cette campagne est terminée" in message
    if how.startswith("api/"):
        assert res.json()["code"] == "campaign_finished"
    assert _status(site, "campaigns", campaign_id) == finished
    assert site.active_campaigns() == [("1.0.0", None, False)], "rien n'est auto-complété"


@pytest.mark.parametrize("finished, how, target", [
    ("completed", "campaigns/rollback", "rolled_back"),
    ("rolled_back", "campaigns/complete", "completed"),
    ("completed", "deploy/abort", "rolled_back"),
    ("completed", "catalog/abort", "rolled_back"),
    ("completed", "api/abort", "rolled_back"),
])
def test_finished_campaign_moves_between_finished_statuses(site, finished, how, target):
    campaign_id = _campaign(site, finished)
    assert _act(site, how, campaign_id).status_code in (200, 303)
    assert _status(site, "campaigns", campaign_id) == target


def test_live_transitions_still_work(site):
    campaign_id = _campaign(site, "draft")
    for how, status in [("campaigns/activate", "active"), ("campaigns/pause", "paused"),
                        ("campaigns/resume", "active"), ("campaigns/complete", "completed")]:
        assert _act(site, how, campaign_id).status_code == 303
        assert _status(site, "campaigns", campaign_id) == status


def _wait_for_a_lock_wait(site, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if site.sql("SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock' AND datname = current_database()")[0][0]:
            return
        time.sleep(0.05)
    raise AssertionError("la reprise n'attend aucun verrou")


def test_api_resume_racing_a_closure_never_revives_the_campaign(site):
    """Une reprise par l'API attend le verrou de la campagne qu'elle remplace, et l'on clôt entre-temps la campagne reprise.

    En autocommit, la reprise relâchait la campagne sitôt lue « en pause » : la clôture passait, puis la reprise
    la ranimait. Dans une transaction, la clôture attend la reprise ; PostgreSQL rompt l'interblocage en annulant
    l'une des deux, et une campagne close n'est jamais ranimée.
    """
    import psycopg2

    artifact_id = _general(site)
    [(general_id,)] = site.sql("SELECT id FROM campaigns WHERE plugin_id = %s AND status = 'active'",
                               (site.plugin_id,))
    campaign_id = _campaign(site, "paused", artifact_id)
    closer = psycopg2.connect(site.db_url)
    try:
        with ThreadPoolExecutor(1) as pool, closer.cursor() as cur:
            cur.execute("SELECT id FROM campaigns WHERE id = %s FOR UPDATE", (general_id,))
            resume = pool.submit(site.http.patch, f"/api/campaigns/{campaign_id}/resume", headers=_ADMIN)
            _wait_for_a_lock_wait(site)
            try:
                cur.execute("UPDATE campaigns SET status = 'completed' WHERE id = %s", (campaign_id,))
                closer.commit()
                closed = True
            except psycopg2.Error as e:
                assert getattr(e, "pgcode", None) == "40P01", e
                closer.rollback()
                closed = False
            resume.result(timeout=30)
    finally:
        closer.close()

    assert _status(site, "campaigns", campaign_id) == ("completed" if closed else "active")


def test_refusal_detail_is_readable(site):
    campaign_id = _campaign(site, "completed")
    detail = _act(site, "campaigns/activate", campaign_id).json()["detail"]
    assert detail == ("Cette campagne est terminée : elle ne peut plus être réactivée ni mise en pause. "
                      "Créez une nouvelle campagne.")


def _action_form(html: str, campaign_id: int, action: str) -> str:
    """La balise ouvrante du formulaire qui lance `action` sur la campagne, quel que soit l'ordre des attributs."""
    [tag] = re.findall(rf'<form\b[^>]*hx-post="/admin/campaigns/{campaign_id}/{action}"[^>]*>', html)
    return tag


def test_campaign_page_actions_show_their_refusal(site):
    _general(site)
    [(campaign_id,)] = site.sql("SELECT id FROM campaigns WHERE plugin_id = %s AND status = 'active'",
                                (site.plugin_id,))
    html = _page(site, f"/admin/campaigns/{campaign_id}")
    for action in ("pause", "complete", "rollback"):
        assert "data-refusal-alert" in _action_form(html, campaign_id, action), action


@pytest.mark.parametrize("status, actions", [("draft", ["activate"]), ("paused", ["resume", "rollback"])])
def test_campaign_page_actions_of_other_statuses_show_their_refusal(site, status, actions):
    campaign_id = _campaign(site, status)
    html = _page(site, f"/admin/campaigns/{campaign_id}")
    for action in actions:
        assert "data-refusal-alert" in _action_form(html, campaign_id, action), action


def _communication(site, status: str) -> int:
    [(comm_id,)] = site.sql("INSERT INTO communications (type, title, body, status) "
                            "VALUES ('announcement', 'it-campagnes-annonce', 'corps', %s) RETURNING id", (status,))
    return comm_id


def _set_communication(site, comm_id: int, status: str):
    _page(site, "/admin/cohorts")     # pose la session d'administration
    return site.http.post(f"/admin/communications/{comm_id}/status", data={"status": status},
                          follow_redirects=False)


@pytest.mark.parametrize("target", ["active", "paused", "draft"])
@pytest.mark.parametrize("finished", ["completed", "expired"])
def test_finished_communication_cannot_be_reactivated(live, finished, target):
    comm_id = _communication(live, finished)
    res = _set_communication(live, comm_id, target)
    assert res.status_code == 409
    assert "Cette communication est terminée" in res.json()["detail"]
    assert _status(live, "communications", comm_id) == finished


@pytest.mark.parametrize("finished, target", [("completed", "expired"), ("expired", "completed")])
def test_finished_communication_moves_between_finished_statuses(live, finished, target):
    comm_id = _communication(live, finished)
    assert _set_communication(live, comm_id, target).status_code == 303
    assert _status(live, "communications", comm_id) == target


def test_live_communication_transitions_still_work(live):
    comm_id = _communication(live, "draft")
    for status in ("active", "paused", "active", "completed"):
        assert _set_communication(live, comm_id, status).status_code == 303
        assert _status(live, "communications", comm_id) == status


def _fixed_stage(site, percent: int = 10) -> int:
    assert site.upload("1.0.0", target_mode="percent", percent=str(percent)).status_code == 303
    [(campaign_id,)] = site.sql("SELECT id FROM campaigns WHERE plugin_id = %s AND status = 'active'",
                                (site.plugin_id,))
    return campaign_id


def _rollout_config(site, campaign_id: int):
    [(config,)] = site.sql("SELECT rollout_config FROM campaigns WHERE id = %s", (campaign_id,))
    return config


def _widen(site, campaign_id: int, percent):
    _page(site, "/admin/cohorts")     # pose la session d'administration
    return site.http.post(f"/admin/campaigns/{campaign_id}/widen-stage", data={"percent": str(percent)},
                          follow_redirects=False)


def _widen_audit(site, campaign_id: int) -> list:
    return [payload for (payload,) in site.sql(
        "SELECT payload FROM admin_audit_log WHERE action = 'campaign.widen_stage' AND resource_id = %s "
        "ORDER BY id", (str(campaign_id),))]


def _served(site) -> set:
    addresses = [f"poste{i}@example.org" for i in range(40)]
    return {a for a in addresses if site.config_update("0.9.0", email=a) is not None}


def test_widening_keeps_the_devices_already_served(site):
    campaign_id = _fixed_stage(site, 10)
    before = _served(site)

    assert _widen(site, campaign_id, 25).status_code == 303

    after = _served(site)
    assert before < after
    assert _rollout_config(site, campaign_id) == update_rules.fixed_stage_config(25)


def test_widening_to_100_removes_the_stage(site):
    campaign_id = _fixed_stage(site, 10)
    assert site.config_update("0.9.0") is None, "sans adresse, pas servi sous un palier"

    assert _widen(site, campaign_id, 100).status_code == 303

    assert _rollout_config(site, campaign_id) is None
    assert site.config_update("0.9.0")["target_version"] == "1.0.0"


_TIME_STAGES = {"stages": [{"percent": 10, "duration_hours": 24}, {"percent": 100, "duration_hours": 0}]}


@pytest.mark.parametrize("percent, change, refusal", [
    (5, None, "entre 11 et 100"),
    (10, None, "entre 11 et 100"),
    (101, None, "entre 11 et 100"),
    ("abc", None, "entre 11 et 100"),
    (50, ("rollout_config", json.dumps(_TIME_STAGES)), "pas de palier fixe"),
    (50, ("is_experiment", True), "expérimentation"),
    (50, ("status", "completed"), "terminée"),
    (50, ("status", "rolled_back"), "terminée"),
])
def test_widening_is_refused_without_change(site, percent, change, refusal):
    campaign_id = _fixed_stage(site, 10)
    if change:
        column, value = change
        site.sql(f"UPDATE campaigns SET {column} = %s WHERE id = %s", (value, campaign_id))  # noqa: S608 — colonne fixée
    before = _rollout_config(site, campaign_id)

    res = _widen(site, campaign_id, percent)

    assert res.status_code == 400, res.text
    assert refusal in res.json()["detail"]
    assert _rollout_config(site, campaign_id) == before
    assert _widen_audit(site, campaign_id) == []


def test_widening_a_missing_campaign_is_404(site):
    [(missing,)] = site.sql("SELECT COALESCE(max(id), 0) + 1000 FROM campaigns")
    assert _widen(site, missing, 50).status_code == 404


def test_widening_writes_an_audit_line(site):
    campaign_id = _fixed_stage(site, 10)
    assert _widen(site, campaign_id, 25).status_code == 303
    assert _widen_audit(site, campaign_id) == [{"from": 10, "to": 25, "plugin_id": site.plugin_id}]


def test_widened_stage_is_read_by_the_previous_version(site):
    campaign_id = _fixed_stage(site, 10)
    assert _widen(site, campaign_id, 25).status_code == 303
    config = _rollout_config(site, campaign_id)
    assert _previous_version_percent(config, datetime.now(UTC) - timedelta(days=365)) == 25


def test_campaign_page_offers_widening_only_while_possible(site):
    campaign_id = _fixed_stage(site, 10)
    html = _page(site, f"/admin/campaigns/{campaign_id}")
    assert "Élargir le palier fixe (actuellement 10 %)" in html
    assert 'name="percent"' in html and 'min="11"' in html

    site.sql("UPDATE campaigns SET rollout_config = %s WHERE id = %s",
             (json.dumps({"fixed_percent": 100, "stages": [{"percent": 100, "duration_hours": 1}]}), campaign_id))
    assert "Élargir le palier fixe" not in _page(site, f"/admin/campaigns/{campaign_id}"), "rien à élargir à 100 %"

    site.sql("UPDATE campaigns SET rollout_config = %s, status = 'completed' WHERE id = %s",
             (json.dumps(update_rules.fixed_stage_config(10)), campaign_id))
    assert "Élargir le palier fixe" not in _page(site, f"/admin/campaigns/{campaign_id}")


@pytest.mark.parametrize("status", ["draft", "paused"])
def test_draft_or_paused_campaign_widens_its_fixed_stage(site, status):
    campaign_id = _fixed_stage(site, 10)
    site.sql("UPDATE campaigns SET status = %s WHERE id = %s", (status, campaign_id))

    assert "Élargir le palier fixe (actuellement 10 %)" in _page(site, f"/admin/campaigns/{campaign_id}")

    assert _widen(site, campaign_id, 25).status_code == 303
    assert _rollout_config(site, campaign_id) == update_rules.fixed_stage_config(25)
    assert _status(site, "campaigns", campaign_id) == status
    assert _widen_audit(site, campaign_id) == [{"from": 10, "to": 25, "plugin_id": site.plugin_id}]
