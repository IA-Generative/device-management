"""Cycle de vie d'une campagne et d'une communication, sur une vraie base.

Une campagne terminée ou annulée, une communication terminée ou expirée ne
reviennent plus en vie : réactivée, une campagne terminée auto-complétait au
passage les campagnes qui l'avaient remplacée. Elles passent seulement d'un
statut terminé à l'autre. Toutes les routes appliquent la même règle, celle
du service.
"""
# ruff: noqa: F811 — les fixtures importées sont redéclarées en paramètres de test
from __future__ import annotations

import re

import pytest

from tests.test_deploy_guidance_pg import (  # noqa: F401 — fixtures pytest
    _TOKEN,
    _db_url,
    _page,
    mod,
    site,
)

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


def test_refusal_detail_is_readable(site):
    campaign_id = _campaign(site, "completed")
    detail = _act(site, "campaigns/activate", campaign_id).json()["detail"]
    assert detail == ("Cette campagne est terminée : elle ne peut plus être réactivée ni mise en pause. "
                      "Créez une nouvelle campagne.")


def test_campaign_page_actions_show_their_refusal(site):
    _general(site)
    [(campaign_id,)] = site.sql("SELECT id FROM campaigns WHERE plugin_id = %s AND status = 'active'",
                                (site.plugin_id,))
    html = _page(site, f"/admin/campaigns/{campaign_id}")
    for action in ("pause", "complete", "rollback"):
        assert re.search(rf'hx-post="/admin/campaigns/{campaign_id}/{action}"\s+data-refusal-alert', html), action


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
