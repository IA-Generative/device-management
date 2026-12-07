"""Une erreur de l'enrichissement de /config dégrade la réponse, et le dit au journal.

Les blocs qui avalaient l'erreur gardent leur repli (la réponse part quand
même) mais ne se taisent plus. Toutes les interactions DB sont mockées (même
harnais que test_enriched_config.py).
"""
from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from test_enriched_config import _load_module

_HEADERS = {"X-Client-UUID": "uuid-42", "X-Plugin-Version": "0.18.0"}


def _logged_errors(caplog, about: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records
            if r.name == "device-management" and r.levelno >= logging.ERROR and r.exc_info
            and about in r.getMessage()]


def _connection_that_breaks() -> MagicMock:
    conn = MagicMock()
    conn.cursor.side_effect = RuntimeError("connexion perdue")
    return conn


def _degraded_config(mod, caplog) -> dict:
    with caplog.at_level(logging.WARNING, logger="device-management"):
        res = TestClient(mod.app).get("/config/config.json?profile=prod", headers=_HEADERS)
    assert res.status_code == 200
    body = res.json()
    assert body["update"] is None and body["communications"] == []
    return body


def test_config_logs_an_enrichment_failure_on_a_direct_connection(caplog):
    mod = _load_module()
    with patch.object(mod, "_pooled_conn", return_value=None), \
         patch.object(mod.psycopg2, "connect", return_value=_connection_that_breaks()):
        _degraded_config(mod, caplog)
    [record] = _logged_errors(caplog, "config enrichment failed")
    assert "connexion perdue" in str(record.exc_info[1])


def test_config_logs_an_enrichment_failure_on_a_pooled_connection(caplog):
    mod = _load_module()
    pooled = MagicMock()
    pooled.__enter__.return_value = _connection_that_breaks()
    pooled.__exit__.return_value = False
    with patch.object(mod, "_pooled_conn", return_value=pooled):
        _degraded_config(mod, caplog)
    [record] = _logged_errors(caplog, "config enrichment failed")
    assert "connexion perdue" in str(record.exc_info[1])


def test_resolver_logs_when_the_cohorts_cannot_be_read(caplog):
    mod = _load_module()
    cur = MagicMock()
    cur.execute.side_effect = RuntimeError("relation cohorts does not exist")
    with caplog.at_level(logging.WARNING, logger="device-management"):
        assert mod._resolve_device_cohorts(cur, email="alice@example.org", client_uuid="u") == []
    [record] = _logged_errors(caplog, "cohorts could not be read")
    assert "relation cohorts does not exist" in str(record.exc_info[1])


def test_resolver_logs_when_the_members_cannot_be_read_and_evaluates_the_other_cohorts(caplog):
    mod = _load_module()
    cur = MagicMock()
    cur.execute.side_effect = [None, RuntimeError("relation cohort_members does not exist")]
    cur.fetchall.return_value = [(7, "manual", {}, "pilotes"), (8, "email_pattern", {"pattern": ".*"}, "tous")]
    with caplog.at_level(logging.WARNING, logger="device-management"):
        assert mod._resolve_device_cohorts(cur, email="alice@example.org", client_uuid="u") == [8]
    [record] = _logged_errors(caplog, "cohort members could not be read")
    assert "relation cohort_members does not exist" in str(record.exc_info[1])


def test_a_lasting_failure_is_logged_once_per_interval_not_once_per_request(caplog):
    """Base en panne : chaque requête de chaque poste passe par le repli."""
    mod = _load_module()
    cur = MagicMock()
    cur.execute.side_effect = RuntimeError("base injoignable")
    with caplog.at_level(logging.WARNING, logger="device-management"):
        for _ in range(3):
            assert mod._resolve_device_cohorts(cur, email="alice@example.org", client_uuid="u") == []
    assert len(_logged_errors(caplog, "cohorts could not be read")) == 1
