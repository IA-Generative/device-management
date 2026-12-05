"""Secrets des amonts du relais d'outils : visibles, signalés quand ils manquent, modifiables.

Vu en prod le 2026-12-01 : ELOIGNEMENT_CLIENT_SECRET et ASYNC_API_KEY_ELOIGNEMENT manquaient
dans le Vault. Le pod démarrait (secrets facultatifs), le relais répondait 503 à chaque
appel, et rien — ni journal au démarrage, ni page de debug — ne le disait.
"""
from __future__ import annotations

import json
import logging
import os
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://dev:dev@localhost:5432/bootstrap")
os.environ.setdefault("ADMIN_SESSION_SECRET", "changeme-dev-only")
os.environ.setdefault("DM_RUNTIME_MODE", "all")

REGISTRE = {"services": [
    {"id": "eloignement", "protocol": "passthrough", "base_url": "https://eloignement.exemple.test/api",
     "paths": ["/v1/"], "methods": ["GET"],
     "auth": {"kind": "client_credentials", "token_url": "https://sso.exemple.test/token",
              "client_id": "depot", "secret_env": "ELO_SECRET"}},
    {"id": "ocr", "protocol": "passthrough", "base_url": "https://ocr.exemple.test",
     "paths": ["/v1/"], "methods": ["GET"],
     "auth": {"kind": "header", "header_name": "apikey", "secret_env": "OCR_CLE"}},
    {"id": "hors-liste", "protocol": "passthrough", "base_url": "https://autre.exemple.test",
     "paths": ["/v1/"], "methods": ["GET"],
     "auth": {"kind": "header", "header_name": "apikey", "secret_env": "DATABASE_URL"}},
    {"id": "int-seulement", "protocol": "passthrough", "base_url": "https://int.exemple.test",
     "paths": ["/v1/"], "methods": ["GET"], "profiles": ["int"],
     "auth": {"kind": "header", "header_name": "apikey", "secret_env": "INT_CLE"}},
]}
VALEUR = "valeur-secrete-de-test-123"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("DM_TOOLS_ENABLED", "true")
    monkeypatch.setenv("DM_TOOLS_REGISTRY", json.dumps(REGISTRE))
    monkeypatch.setenv("DM_TOOLS_SECRET_ENVS", "ELO_SECRET,OCR_CLE,INT_CLE")
    monkeypatch.setenv("DM_CONFIG_PROFILE", "prod")
    monkeypatch.setenv("ELO_SECRET", VALEUR)
    monkeypatch.delenv("OCR_CLE", raising=False)
    return monkeypatch


# ── État des secrets (registre) ──────────────────────────────────────────────

def test_etat_des_secrets_present_absent_non_admis_hors_profil(env):
    from app.tools.registry import etat_secrets
    etats = {e["service"]: e for e in etat_secrets()}
    assert etats["eloignement"] == {"service": "eloignement", "nom": "ELO_SECRET", "admis": True, "present": True}
    assert etats["ocr"] == {"service": "ocr", "nom": "OCR_CLE", "admis": True, "present": False}
    assert etats["hors-liste"]["admis"] is False
    assert "int-seulement" not in etats, "un service hors profil n'est pas servi : rien à signaler"
    assert VALEUR not in json.dumps(etat_secrets()), "jamais la valeur"


def test_relais_desactive_rien_a_signaler(env):
    env.setenv("DM_TOOLS_ENABLED", "false")
    from app.tools.registry import etat_secrets
    assert etat_secrets() == []


def test_avertissement_au_demarrage_pour_un_secret_manquant(env, caplog):
    from app.tools.registry import journaliser_secrets_manquants
    with caplog.at_level(logging.WARNING, logger="device-management.tools"):
        journaliser_secrets_manquants()
    lignes = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("ocr" in m and "OCR_CLE" in m for m in lignes), lignes
    assert not any("ELO_SECRET" in m for m in lignes), "un secret présent ne fait pas de bruit"
    assert not any(VALEUR in m for m in lignes)


# ── /ops/tools/secrets (api) ─────────────────────────────────────────────────

def test_ops_tools_secrets_garde_par_le_jeton_interne(env):
    from fastapi.testclient import TestClient

    from tests.llm_utils import load_module
    env.setenv("DM_QUEUE_ADMIN_TOKEN", "jeton-interne")
    # DM_RUNTIME_MODE=all : les autres modules de test attendent le routeur admin monté.
    mod = load_module({"DM_TOOLS_ENABLED": "true", "DM_TOOLS_REGISTRY": json.dumps(REGISTRE), "DM_RUNTIME_MODE": "all"})
    client = TestClient(mod.app)
    assert client.get("/ops/tools/secrets").status_code == 401
    assert client.get("/ops/tools/secrets", headers={"X-Internal-Token": "faux"}).status_code == 401
    res = client.get("/ops/tools/secrets", headers={"X-Internal-Token": "jeton-interne"})
    assert res.status_code == 200
    assert {e["nom"]: e["present"] for e in res.json()["secrets"]}["OCR_CLE"] is False
    assert VALEUR not in res.text


# ── Ligne « Relais d'outils » de la page de debug ────────────────────────────

def _api(payload, status=200):
    client = MagicMock()
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    rep = MagicMock(status_code=status)
    rep.json.return_value = payload
    client.get.return_value = rep
    return MagicMock(return_value=client)


def _check(mode, client_factory=None):
    from app.admin.router import _tools_relay_check
    with patch("app.admin.router.settings") as st, \
         patch.dict(os.environ, {"DM_API_INTERNAL_URL": "http://api.exemple.test", "DM_QUEUE_ADMIN_TOKEN": "j"}):
        st.runtime_mode = mode
        return _tools_relay_check(urlopen=MagicMock(), client_factory=client_factory)


def test_debug_mode_all_secret_absent_en_rouge_nommant_service_et_variable(env):
    nom, ligne = _check("all")
    assert nom == "Relais d'outils"
    assert ligne["status"] == "error"
    assert "ocr : OCR_CLE absente ou vide dans l'api" in ligne["detail"]
    assert "hors-liste refusé : DATABASE_URL n'est pas dans DM_TOOLS_SECRET_ENVS" in ligne["detail"]
    assert VALEUR not in ligne["detail"]


def test_debug_mode_admin_demande_a_l_api(env):
    factory = _api({"secrets": [{"service": "eloignement", "nom": "ELO_SECRET", "admis": True, "present": False}]})
    _, ligne = _check("admin", factory)
    assert ligne["status"] == "error" and "eloignement : ELO_SECRET absente ou vide dans l'api" in ligne["detail"]
    factory.return_value.get.assert_called_once_with(
        "http://api.exemple.test/ops/tools/secrets", headers={"X-Internal-Token": "j"})


def test_debug_tous_les_secrets_renseignes_reste_vert(env):
    factory = _api({"secrets": [{"service": "eloignement", "nom": "ELO_SECRET", "admis": True, "present": True}]})
    _, ligne = _check("admin", factory)
    assert ligne["status"] == "ok"
    assert "secrets renseignés (ELO_SECRET)" in ligne["detail"]


def test_debug_api_ancienne_ne_met_pas_en_rouge(env):
    _, ligne = _check("admin", _api({}, status=404))
    assert ligne["status"] == "ok"
    assert "non rapportés par l'api" in ligne["detail"]


# ── Valeurs modifiables depuis la page de debug ──────────────────────────────

def test_secrets_admis_deviennent_des_cles_modifiables_sensibles():
    from app import runtime_config as rc
    cles = rc._cles_secrets_outils("ELO_SECRET, OCR_CLE,,minuscule,LLM_API_TOKEN")
    assert set(cles) == {"ELO_SECRET", "OCR_CLE"}, "noms invalides et clés déjà connues écartés"
    spec = cles["ELO_SECRET"]
    assert spec.sensitive and spec.hot_reloadable and spec.group == "Relais d'outils"
    assert rc._cles_secrets_outils("") == {}


def test_surcharge_d_un_secret_masquee_et_appliquee_a_chaud(env):
    from app import runtime_config as rc
    from app.tools import passthrough
    from app.tools.registry import services_actifs
    with patch.dict(rc.EDITABLE_KEYS, rc._cles_secrets_outils("OCR_CLE")):
        rc.snapshot_baseline(force=True)
        try:
            rc._OVERRIDES_META["OCR_CLE"] = {"value": VALEUR, "is_secret": True,
                                             "updated_by": None, "updated_at": None}
            rc.apply_state({"OCR_CLE": VALEUR})
            vue = {v["key"]: v for v in rc.effective_view()}["OCR_CLE"]
            assert vue["sensitive"] and vue["modified"]
            assert VALEUR not in str(vue["effective"])
            service = next(s for s in services_actifs() if s.id == "ocr")
            assert passthrough._secret(service) == VALEUR, "le relais lit la surcharge sans redémarrage"
        finally:
            rc._OVERRIDES_META.pop("OCR_CLE", None)
            rc.apply_state({})
            rc.snapshot_baseline(force=True)


def test_complement_word_modifiable():
    from app import runtime_config as rc
    for cle in ("DM_ADDIN_WORD_VERSION", "DM_ADDIN_WORD_PROFILE"):
        assert rc.EDITABLE_KEYS[cle].hot_reloadable and not rc.EDITABLE_KEYS[cle].sensitive


def test_variables_de_deploiement_sans_cle_modifiable(env):
    from app.admin.router import _variables_de_deploiement
    env.setenv("DATABASE_URL", "postgresql://u:motdepasse@db/x")
    env.setenv("DM_ADDIN_WORD_DIR", "/data/addins/word")
    lignes = {v["key"]: v["value"] for v in _variables_de_deploiement()}
    assert "LLM_BASE_URL" not in lignes and "API_BASE" not in lignes, "déjà dans la table éditable"
    assert lignes["DM_TOOLS_SECRET_ENVS"] == "ELO_SECRET,OCR_CLE,INT_CLE", "des noms : en clair"
    assert "motdepasse" not in lignes["DATABASE_URL"]
    assert lignes["DM_ADDIN_WORD_DIR"] == "/data/addins/word"
