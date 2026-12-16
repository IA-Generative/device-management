"""Une erreur interne ne renvoie au client qu'un message fixe et un code stable.

Le détail (chemin, hôte, texte de l'exception) va dans les journaux du serveur.
Chaque test provoque une erreur dont le texte porte ``_SECRET`` et vérifie qu'il
n'apparaît que dans les journaux.
"""

import io
import logging
import zipfile

import pytest
from fastapi.testclient import TestClient

import app.main as m

_SECRET = "db-secret-host.internal"


class _BrokenConnection:
    autocommit = False

    def cursor(self):
        raise RuntimeError(f"could not reach {_SECRET}")

    def close(self):
        pass


class _BrokenPsycopg2:
    def connect(self, *args, **kwargs):
        return _BrokenConnection()


class _RefusingPsycopg2:
    def connect(self, *args, **kwargs):
        raise RuntimeError(f"could not reach {_SECRET}")


@pytest.fixture
def client(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(m, "_db_url", lambda: "postgresql://dm@db/dm")
    monkeypatch.setattr(m, "_db_url_bootstrap", lambda: "postgresql://dm@db/dm")
    monkeypatch.setattr(m, "_pooled_conn", lambda: None)
    monkeypatch.setattr(m, "_verify_admin_token", lambda request: True)
    monkeypatch.setattr(m, "_files_admin_guard", lambda request: None)
    monkeypatch.setattr(m, "psycopg2", _BrokenPsycopg2())
    return TestClient(m.app, raise_server_exceptions=False)


def _xpi() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", '{"name": "it"}')
    return buf.getvalue()


@pytest.mark.parametrize("device", ["", "unknown-device"])
def test_config_without_template_answers_a_fixed_message(client, monkeypatch, caplog, device):
    def _missing(*args, **kwargs):
        raise FileNotFoundError(f"/data/content/config/{_SECRET}/config.prod.json")

    monkeypatch.setattr(m, "_load_config_template", _missing)
    monkeypatch.setattr(m, "psycopg2", None)
    res = client.get("/config/config.json", params={"device": device} if device else {},
                     headers={"X-Client-UUID": "it-302"})
    assert res.status_code == 500
    body = res.json()
    assert body["ok"] is False and body["code"] == "config_unavailable"
    assert body["error"] == "Configuration unavailable"
    assert _SECRET not in res.text and "/data/" not in res.text
    assert _SECRET in caplog.text


def test_healthz_reports_errors_without_their_text(client, monkeypatch, caplog):
    monkeypatch.setattr(m.settings, "store_enroll_locally", True)
    monkeypatch.setattr(m.settings, "store_enroll_s3", False)
    monkeypatch.setattr(m.settings, "binaries_mode", "local")
    monkeypatch.setattr(m, "_ensure_dir", lambda path: (_ for _ in ()).throw(
        PermissionError(f"/{_SECRET}/enroll")))
    monkeypatch.setattr(m, "psycopg2", _RefusingPsycopg2())
    res = client.get("/healthz")
    assert res.status_code == 200
    checks = res.json()["checks"]
    assert checks["local_storage"] == {"status": "error"}
    assert checks["db"] == {"status": "error"}
    assert len(res.json()["errors"]) == 2
    assert _SECRET not in res.text
    assert _SECRET in caplog.text


def test_healthz_reports_unreachable_s3_without_its_text(client, monkeypatch, caplog):
    class _UnreachableS3:
        def head_bucket(self, **kwargs):
            raise RuntimeError(f"could not reach {_SECRET}")

    monkeypatch.setattr(m.settings, "store_enroll_locally", False)
    monkeypatch.setattr(m.settings, "store_enroll_s3", True)
    monkeypatch.setattr(m.settings, "s3_bucket", "dm")
    monkeypatch.setattr(m, "s3_client", lambda: _UnreachableS3())
    monkeypatch.setattr(m, "psycopg2", _RefusingPsycopg2())
    res = client.get("/healthz")
    assert res.status_code == 200
    body = res.json()
    assert body["checks"]["s3"] == {"status": "error"}
    assert "S3 not reachable or unauthorized." in body["errors"]
    assert _SECRET not in res.text
    assert _SECRET in caplog.text


def test_full_health_reports_errors_without_their_text(client, monkeypatch, caplog):
    from app.services import relay_assistant, relay_probe
    for var in ("DM_AUTH_JWKS_URL", "ADMIN_OIDC_ISSUER_URL", "KEYCLOAK_ISSUER_URL", "LLM_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(relay_assistant, "healthz_url", lambda: "")
    monkeypatch.setattr(relay_probe, "sonder_toutes", lambda: {"cibles": {}})
    res = client.get("/ops/health/full")
    assert res.status_code == 200
    assert res.json()["status"] == "error"
    postgres = res.json()["services"]["postgres"]
    assert postgres["status"] == "error" and "detail" not in postgres
    assert _SECRET not in res.text
    assert _SECRET in caplog.text


def _deploy(client):
    return client.post("/api/plugins/it-plugin/deploy", data={"version": "1.0.0"},
                       files={"binary": ("plugin.xpi", _xpi(), "application/octet-stream")})


def _artifact(client, monkeypatch, tmp_path):
    monkeypatch.setenv("DM_LOCAL_BINARIES_DIR", str(tmp_path))
    return client.post("/api/artifacts", data={"device_type": "matisse", "version": "1.0.0"},
                       files={"binary": ("plugin.xpi", _xpi(), "application/octet-stream")})


def _evict(client, monkeypatch):
    monkeypatch.setattr(m.settings, "binaries_mode", "local")
    monkeypatch.setattr(m, "psycopg2", _RefusingPsycopg2())
    return client.post("/api/files/evict")


def _delete_file(client, monkeypatch, tmp_path):
    monkeypatch.setattr(m.settings, "binaries_mode", "local")
    monkeypatch.setattr(m.settings, "local_binaries_dir", str(tmp_path))
    (tmp_path / "plugin.xpi").write_bytes(b"x")
    monkeypatch.setattr(m.os, "remove", lambda path: (_ for _ in ()).throw(
        PermissionError(f"/{_SECRET}/plugin.xpi")))
    return client.delete("/api/files/plugin.xpi")


@pytest.mark.parametrize("call", [
    lambda c, mp, tmp: _deploy(c),
    lambda c, mp, tmp: c.post("/api/campaigns", json={"name": "it", "artifact_id": 1}),
    lambda c, mp, tmp: c.get("/api/campaigns"),
    lambda c, mp, tmp: c.patch("/api/campaigns/1/abort"),
    lambda c, mp, tmp: c.get("/api/campaigns/1/progress"),
    lambda c, mp, tmp: _artifact(c, mp, tmp),
    lambda c, mp, tmp: _delete_file(c, mp, tmp),
    lambda c, mp, tmp: _evict(c, mp),
], ids=["plugin-deploy", "campaign-create", "campaign-list", "campaign-abort",
        "campaign-progress", "artifact-upload", "file-delete", "file-evict"])
def test_api_server_error_answers_a_fixed_message(client, monkeypatch, caplog, tmp_path, call):
    res = call(client, monkeypatch, tmp_path)
    assert res.status_code == 500, res.text
    assert res.json() == {"ok": False, "error": "Internal server error", "code": "internal_error"}
    assert _SECRET in caplog.text
