"""Aiguillage (issue #272) : page « extension absente » sans script, accusé de l'extension,
journaux, métriques, et rien de ce qui suit le `#` côté serveur.
"""
from __future__ import annotations

import json
import logging

import pytest
from fastapi.testclient import TestClient

from tests.llm_utils import load_module


@pytest.fixture
def mod(monkeypatch):
    main = load_module()
    from app import aiguillage

    enregistres: list[tuple] = []
    monkeypatch.setattr(aiguillage, "_enregistrer", lambda *a, **k: enregistres.append((a, k)))
    monkeypatch.setattr(aiguillage, "_entretien", lambda: None)
    monkeypatch.setattr(aiguillage, "_limite", aiguillage._Limite())
    return main, aiguillage, enregistres


@pytest.fixture
def client(mod) -> TestClient:
    return TestClient(mod[0].app)


# ── Page ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("route", ["alias", "etranger"])
def test_la_page_est_servie_sans_script_avec_ses_en_tetes(client, route):
    res = client.get(f"/aiguillage/{route}", params={"n": "3fa94c1e"})
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/html")
    assert res.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'"
    assert res.headers["referrer-policy"] == "no-referrer"
    assert res.headers["cache-control"] == "no-store"
    assert res.headers["x-robots-tag"] == "noindex"
    page = res.text.lower()
    assert "<script" not in page and "onload" not in page and "javascript:" not in page
    assert "extension iassistant-direct" in page
    from app import runtime_config

    base = str(runtime_config.cfg("PUBLIC_BASE_URL", "")).rstrip("/").lower()
    assert base.startswith("https://")
    assert f'href="{base}/catalog/iassistant-direct-browser"' in page


@pytest.mark.parametrize("route", ["alias", "etranger"])
def test_la_page_dit_que_l_extension_n_est_pas_encore_installee(client, route):
    page = client.get(f"/aiguillage/{route}").text
    assert "n'a pas encore été installée dans ce navigateur" in page
    assert "faciliter l'utilisation de vos" in page
    assert "Installer l'extension" in page
    assert "autre navigateur" in page


def test_la_page_ne_charge_aucune_ressource(client):
    page = client.get("/aiguillage/alias").text.lower()
    for motif in ("<img", "<link", "<iframe", "src=", "@import", "url("):
        assert motif not in page, motif


def test_une_autre_route_sous_aiguillage_est_404(client):
    assert client.get("/aiguillage/autre").status_code == 404
    assert client.get("/aiguillage/").status_code == 404
    assert client.get("/aiguillage/alias/x").status_code == 404


def test_la_page_enregistre_route_repere_et_navigateur(mod, client, caplog):
    _, _, enregistres = mod
    ua = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
    with caplog.at_level(logging.INFO, logger="device-management.aiguillage"):
        client.get("/aiguillage/alias", params={"n": "3FA94C1E"}, headers={"User-Agent": ua})
    assert enregistres == [(("page", "alias", "3fa94c1e"), {"nav": "firefox 128"})]
    ligne = json.loads(next(r.getMessage() for r in caplog.records if "aiguillage.page" in r.getMessage()))
    assert ligne == {"evenement": "aiguillage.page", "route": "alias", "n": "3fa94c1e",
                     "navigateur": "firefox 128"}


@pytest.mark.parametrize("mauvais", ["", "3fa94c1", "3fa94c1e0", "zzzzzzzz", "3fa9-c1e"])
def test_un_repere_mal_forme_sert_la_page_sans_repere(mod, client, mauvais):
    _, _, enregistres = mod
    res = client.get("/aiguillage/etranger", params={"n": mauvais})
    assert res.status_code == 200
    assert enregistres[-1][0] == ("page", "etranger", None)


def test_rien_de_ce_qui_suit_le_diese_ne_part_au_serveur(mod, client, caplog):
    """Le client HTTP retire le fragment comme un navigateur : rien n'en arrive au DM."""
    _, _, enregistres = mod
    with caplog.at_level(logging.INFO):
        client.get("/aiguillage/alias?n=3fa94c1e#v1.SECRET-IDENTITE")
    tout = " ".join(r.getMessage() for r in caplog.records) + repr(enregistres)
    assert "SECRET-IDENTITE" not in tout


# ── Accusé ──────────────────────────────────────────────────────────────

def _accuse(**champs):
    corps = {"n": "3fa94c1e", "route": "alias", "etat": "recu", "version": "1.2.9"}
    corps.update(champs)
    return corps


def test_l_accuse_valide_repond_204_et_s_enregistre(mod, client):
    _, _, enregistres = mod
    res = client.post("/aiguillage/recu", json=_accuse(etat="eteinte"))
    assert res.status_code == 204
    assert enregistres[-1] == (("recu", "alias", "3fa94c1e"),
                               {"etat": "eteinte", "version": "1.2.9", "nav": "autre"})


@pytest.mark.parametrize("champs", [
    {"n": "pasbon"}, {"n": 12}, {"route": "autre"}, {"etat": "ok"},
    {"version": "x" * 61}, {"version": 12},
])
def test_un_accuse_invalide_est_refuse(client, champs):
    assert client.post("/aiguillage/recu", json=_accuse(**champs)).status_code == 400


@pytest.mark.parametrize("vide", ["", "  ", None])
def test_un_accuse_sans_repere_est_accepte_et_compte_sans_repere(mod, client, vide):
    """L'extension envoie n: "" quand le lien n'en portait pas : comme la page, compté sans n."""
    _, _, enregistres = mod
    assert client.post("/aiguillage/recu", json=_accuse(n=vide)).status_code == 204
    assert enregistres[-1][0] == ("recu", "alias", None)


def test_un_accuse_qui_n_est_pas_un_objet_est_refuse(client):
    assert client.post("/aiguillage/recu", content=b"[1]",
                       headers={"Content-Type": "application/json"}).status_code == 400
    assert client.post("/aiguillage/recu", content=b"{",
                       headers={"Content-Type": "application/json"}).status_code == 400


def test_un_accuse_trop_long_est_refuse(client):
    res = client.post("/aiguillage/recu", json=_accuse(version="x" * 2000))
    assert res.status_code == 413


def test_la_limite_de_debit_coupe_au_dela_du_maximum(mod, client, monkeypatch):
    _, aiguillage, _ = mod
    monkeypatch.setattr(aiguillage, "_limite", aiguillage._Limite(maximum=2))
    codes = [client.post("/aiguillage/recu", json=_accuse()).status_code for _ in range(3)]
    assert codes == [204, 204, 429]


def test_limite_oublie_les_appels_hors_fenetre():
    from app import aiguillage

    t = [0.0]
    lim = aiguillage._Limite(maximum=1, fenetre=60, horloge=lambda: t[0])
    assert lim.admet("a") and not lim.admet("a") and lim.admet("b")
    t[0] = 61
    assert lim.admet("a")


# ── Métriques et utilitaires ────────────────────────────────────────────

def test_les_compteurs_paraissent_dans_metrics(mod, client, monkeypatch):
    _, aiguillage, _ = mod
    monkeypatch.setattr(aiguillage, "_rafraichir_echecs", lambda: None)
    client.get("/aiguillage/alias", params={"n": "3fa94c1e"})
    client.post("/aiguillage/recu", json=_accuse())
    texte = aiguillage.render()
    assert 'dm_aiguillage_pages_total{route="alias"}' in texte
    assert 'dm_aiguillage_recus_total{etat="recu",route="alias"}' in texte


@pytest.mark.parametrize("ua,attendu", [
    ("Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/131.0 Safari/537.36 Edg/131.0", "edge 131"),
    ("Mozilla/5.0 (X11; Linux) AppleWebKit/537.36 Chrome/156.0.0.0 Safari/537.36", "chrome 156"),
    ("Mozilla/5.0 (Windows NT 10.0; rv:153.0) Gecko/20100101 Firefox/153.0", "firefox 153"),
    ("", "autre"), (None, "autre"),
])
def test_navigateur(ua, attendu):
    from app import aiguillage

    assert aiguillage.navigateur(ua) == attendu


def test_la_requete_des_echecs_porte_la_fenetre_de_30_secondes():
    from app import aiguillage

    assert "interval '30 seconds'" in aiguillage.ECHECS_SQL
    assert "interval '30 days'" in aiguillage.PURGE_SQL
