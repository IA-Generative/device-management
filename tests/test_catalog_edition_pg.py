"""Intégration (vrai Postgres) — le nom et le logo d'un objet du catalogue se modifient
après sa création, depuis l'onglet « Editer » de la fiche.

L'onglet renvoyait le changelog tel que la page l'affiche, c'est-à-dire mis en forme en
texte, dans une colonne JSONB : la mise à jour échouait en entier et le nom ne changeait
jamais. Une erreur (nom, logo) donnait en outre une page brute au lieu de la fiche.

Marqué `integration`. Même montage que tests/test_deploy_guidance_pg.py.
"""
# ruff: noqa: F811 — les fixtures importées sont redéclarées en paramètres de test
from __future__ import annotations

import io
import json
import time
import urllib.parse
import zipfile

import pytest

from tests.test_deploy_guidance_pg import (  # noqa: F401 — fixtures pytest
    _SLUG,
    _TOKEN,
    _db_url,
    mod,
    site,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("admin")]

_HDR = {"x-admin-token": _TOKEN}  # envoi d'une version (le jeton de service y est admis)
_CHANGELOG = [{"version": "1.0.0", "date": "2026-11-30", "changes": ["Première version"]}]
# Ce que la fiche affiche pour _CHANGELOG (router.catalog_plugin_detail).
_CHANGELOG_AFFICHE = "v1.0.0  (2026-11-30)\n  - Première version"
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@pytest.fixture
def admin(site):
    """La fiche et ses formulaires exigent une session d'administration."""
    from app.admin.auth import _sign_session
    site.http.cookies.set("dm_admin_session", _sign_session({
        "sub": "it-admin", "email": "admin@exemple.test", "name": "IT", "exp": int(time.time()) + 3600}))
    return site


def _formulaire(**champs) -> dict:
    data = {"name": "IT nouveau nom", "description": "", "intent": "", "key_features": "",
            "category": "productivity", "visibility": "public", "publisher": "DNUM",
            "changelog": "", "changelog_affiche": ""}
    data.update(champs)
    return data


def _editer(site, **champs):
    return site.http.post(f"/admin/catalog/{site.plugin_id}/edit", data=_formulaire(**champs),
                          follow_redirects=False)


def _plugin(site) -> dict:
    name, changelog, icon_url = site.sql(
        "SELECT name, changelog, icon_url FROM plugins WHERE id = %s", (site.plugin_id,))[0]
    return {"name": name, "changelog": changelog, "icon_url": icon_url}


def _erreur(res) -> str:
    assert res.status_code == 303, res.text
    query = urllib.parse.parse_qs(urllib.parse.urlparse(res.headers["location"]).query)
    assert query.get("tab") == ["edit"]
    return query.get("erreur", [""])[0]


def test_renommer_un_plugin_dont_le_changelog_vient_du_paquet(site):
    site.sql("UPDATE plugins SET changelog = %s WHERE id = %s", (json.dumps(_CHANGELOG), site.plugin_id))
    # Le navigateur renvoie le changelog affiché, en CRLF.
    affiche = _CHANGELOG_AFFICHE.replace("\n", "\r\n")
    res = _editer(site, changelog=affiche, changelog_affiche=_CHANGELOG_AFFICHE)
    assert _erreur(res) == ""
    assert "enregistre=1" in res.headers["location"]
    plugin = _plugin(site)
    assert plugin["name"] == "IT nouveau nom"
    assert plugin["changelog"] == _CHANGELOG, "un changelog non modifié ne doit pas être réécrit"


def test_renommer_un_plugin_sans_changelog(site):
    res = _editer(site)
    assert _erreur(res) == ""
    assert _plugin(site)["name"] == "IT nouveau nom"


def test_changelog_modifie_en_texte_devient_une_entree(site):
    res = _editer(site, changelog="Correction du titre", changelog_affiche="")
    assert _erreur(res) == ""
    assert _plugin(site)["changelog"] == [{"version": "0.0.0", "changes": ["Correction du titre"]}]


def test_changelog_modifie_en_json_est_garde(site):
    res = _editer(site, changelog=json.dumps(_CHANGELOG), changelog_affiche="")
    assert _erreur(res) == ""
    assert _plugin(site)["changelog"] == _CHANGELOG


def test_changelog_vide_devient_une_liste_vide(site):
    site.sql("UPDATE plugins SET changelog = %s WHERE id = %s", (json.dumps(_CHANGELOG), site.plugin_id))
    res = _editer(site, changelog="", changelog_affiche=_CHANGELOG_AFFICHE)
    assert _erreur(res) == ""
    assert _plugin(site)["changelog"] == []


def test_une_erreur_revient_sur_la_fiche_sans_rien_enregistrer(site):
    res = _editer(site, extension_id="pas valide !")
    assert "Identifiant d'extension invalide" in _erreur(res)
    assert _plugin(site)["name"] != "IT nouveau nom"
    res = _editer(site, name="   ")
    assert "nom est obligatoire" in _erreur(res)


def test_changer_le_logo(site):
    res = site.http.post(f"/admin/catalog/{site.plugin_id}/logo",
                         files={"logo": ("mascotte.png", _PNG, "image/png")},
                         follow_redirects=False)
    assert _erreur(res) == ""
    assert _plugin(site)["icon_url"].startswith("data:image/png;base64,")


@pytest.mark.parametrize("fichier, attendu", [
    (("mascotte.gif", b"GIF89a", "image/gif"), "Format non supporté"),
    (("mascotte.png", b"", "image/png"), "vide"),
    (("mascotte.png", b"0" * (2 * 1024 * 1024 + 1), "image/png"), "trop volumineux"),
])
def test_un_logo_refuse_revient_sur_la_fiche(site, fichier, attendu):
    res = site.http.post(f"/admin/catalog/{site.plugin_id}/logo", files={"logo": fichier},
                         follow_redirects=False)
    assert attendu in _erreur(res)
    assert not _plugin(site)["icon_url"]


def test_une_nouvelle_version_garde_le_nom_et_le_logo(site):
    assert _erreur(_editer(site)) == ""
    site.http.post(f"/admin/catalog/{site.plugin_id}/logo",
                   files={"logo": ("mascotte.png", _PNG, "image/png")})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", '{"name": "it"}')
        zf.writestr("dm-manifest.json", json.dumps({"name": "Nom du paquet", "changelog": _CHANGELOG}))
    res = site.http.post(f"/admin/catalog/{site.plugin_id}/versions/upload",
                         data={"version": "1.0.0", "action": "publish_only", "environment": "it"},
                         files={"binary": (f"{_SLUG}-1.0.0.xpi", buf.getvalue(), "application/octet-stream")},
                         headers=_HDR, follow_redirects=False)
    assert res.status_code == 303, res.text
    plugin = _plugin(site)
    assert plugin["name"] == "IT nouveau nom"
    assert plugin["icon_url"].startswith("data:image/png;base64,")
    assert plugin["changelog"] == _CHANGELOG, "le changelog, lui, suit le paquet"


def test_la_fiche_montre_le_bouton_modifier_et_le_message(site):
    page = site.http.get(f"/admin/catalog/{site.plugin_id}")
    assert page.status_code == 200
    assert f'href="/admin/catalog/{site.plugin_id}?tab=edit"' in page.text
    assert 'name="changelog_affiche"' in page.text
    page = site.http.get(f"/admin/catalog/{site.plugin_id}",
                         params={"tab": "edit", "erreur": "<b>refus</b>"})
    assert "&lt;b&gt;refus&lt;/b&gt;" in page.text, "le message est échappé"
    page = site.http.get(f"/admin/catalog/{site.plugin_id}", params={"tab": "edit", "enregistre": "1"})
    assert "Modifications enregistrées." in page.text
