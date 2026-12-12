"""Intégration (vrai Postgres) — une extension de navigateur livrée en deux fichiers.

IAssistant-Direct se livre sous un même numéro en un .crx (Chrome, Edge) et un .xpi
(Firefox). Chacun est rangé sous sa variante « <moteur>-<cible> » : le second envoi
ne remplace pas le premier, /updates/{slug}/{cible}.xml et .json servent chacun le
sien pour la version générale, la page du catalogue propose les deux, et la fiche
dit ce qui manque.

Un envoi sans champ « action » est refusé : il créait une campagne vers tous les postes.

Marqué `integration`. Même montage que tests/test_deploy_guidance_pg.py.
"""
# ruff: noqa: F811 — les fixtures importées sont redéclarées en paramètres de test
from __future__ import annotations

import io
import json
import os
import time
import urllib.parse
import zipfile

import pytest

from tests.test_deploy_guidance_pg import _TOKEN, _db_url, mod  # noqa: F401 — fixtures pytest

pytestmark = pytest.mark.integration

_SLUG = "it-navigateur"
_DEVICE_TYPE = "chrome"
_HDR = {"x-admin-token": _TOKEN}


def _paquet(marker: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", '{"name": "it", "manifest_version": 3}')
        zf.writestr("marker.txt", marker)
    return buf.getvalue()


class _Site:
    def __init__(self, mod, db_url):
        from fastapi.testclient import TestClient
        self.db_url = db_url
        self.http = TestClient(mod.app, client=("127.0.0.1", 50133))
        self.plugin_id = self.sql("""
            INSERT INTO plugins (slug, name, device_type, status)
            VALUES (%s, 'IT navigateur', %s, 'active') RETURNING id
        """, (_SLUG, _DEVICE_TYPE))[0][0]

    def sql(self, query, params=()):
        import psycopg2
        conn = psycopg2.connect(self.db_url)
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
                return cur.fetchall() if cur.description else None
        finally:
            conn.close()

    def envoyer(self, version, fichier, **champs):
        data = {"version": version, "action": "publish_only", "environment": "it"}
        data.update(champs)
        return self.http.post(f"/admin/catalog/{self.plugin_id}/versions/upload", data=data,
                              files={"binary": (fichier, _paquet(fichier), "application/octet-stream")},
                              headers=_HDR, follow_redirects=False)

    def rendre_generale(self, version):
        self.sql("""UPDATE plugins SET general_version_id =
                      (SELECT id FROM plugin_versions WHERE plugin_id = %s AND version = %s)
                    WHERE id = %s""", (self.plugin_id, version, self.plugin_id))

    def purger(self):
        self.sql("UPDATE plugins SET general_version_id = NULL WHERE slug = %s", (_SLUG,))
        self.sql("DELETE FROM campaigns WHERE plugin_id IN (SELECT id FROM plugins WHERE slug = %s)", (_SLUG,))
        self.sql("DELETE FROM plugin_versions WHERE plugin_id IN (SELECT id FROM plugins WHERE slug = %s)",
                 (_SLUG,))
        self.sql("DELETE FROM artifacts WHERE plugin_id IN (SELECT id FROM plugins WHERE slug = %s)", (_SLUG,))
        self.sql("DELETE FROM plugins WHERE slug = %s", (_SLUG,))


@pytest.fixture
def site(mod, _db_url):
    s = _Site(mod, _db_url)
    try:
        yield s
    finally:
        s.purger()


@pytest.fixture
def admin(site):
    from app.admin.auth import _sign_session
    site.http.cookies.set("dm_admin_session", _sign_session({
        "sub": "it-admin", "email": "admin@exemple.test", "name": "IT", "exp": int(time.time()) + 3600}))
    return site


def test_le_crx_et_le_xpi_coexistent_sous_le_meme_numero(site, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://dm.exemple.test")
    assert site.envoyer("1.2.6", "it-1.2.6.crx", platform_variant="chromium-it").status_code == 303
    assert site.envoyer("1.2.6", "it-1.2.6.xpi", platform_variant="gecko-it").status_code == 303
    rows = site.sql("""
        SELECT pva.platform_variant, a.s3_path FROM plugin_version_artifacts pva
        JOIN plugin_versions pv ON pv.id = pva.plugin_version_id
        JOIN artifacts a ON a.id = pva.artifact_id
        WHERE pv.plugin_id = %s ORDER BY 1""", (site.plugin_id,))
    assert [(v, os.path.basename(p)) for v, p in rows] == [
        ("chromium-it", f"{_SLUG}-1.2.6-chromium-it.crx"),
        ("gecko-it", f"{_SLUG}-1.2.6-gecko-it.xpi")]

    site.rendre_generale("1.2.6")
    xml = site.http.get(f"/updates/{_SLUG}/it.xml")
    assert xml.status_code == 200
    assert f"/catalog/{_SLUG}/download/{_SLUG}-1.2.6-chromium-it.crx" in xml.text
    manifeste = site.http.get(f"/updates/{_SLUG}/it.json")
    assert manifeste.status_code == 200
    update = manifeste.json()["addons"][_SLUG]["updates"][0]
    assert update["update_link"].endswith(f"/catalog/{_SLUG}/download/{_SLUG}-1.2.6-gecko-it.xpi")
    assert update["update_link"].startswith("https://dm.exemple.test/")
    assert site.http.get(urllib.parse.urlparse(update["update_link"]).path).status_code == 200


def test_la_page_du_catalogue_propose_les_deux_fichiers(site):
    site.envoyer("1.2.6", "it-1.2.6.crx", platform_variant="chromium-it")
    site.envoyer("1.2.6", "it-1.2.6.xpi", platform_variant="gecko-it")
    site.rendre_generale("1.2.6")
    page = site.http.get(f"/catalog/{_SLUG}")
    assert page.status_code == 200
    assert f'href="/catalog/{_SLUG}/download/{_SLUG}-1.2.6-chromium-it.crx"' in page.text
    assert "pour Chrome et Edge (.crx)" in page.text
    assert f'href="/catalog/{_SLUG}/download/{_SLUG}-1.2.6-gecko-it.xpi"' in page.text
    assert "pour Firefox (.xpi)" in page.text
    crx = site.http.get(f"/catalog/{_SLUG}/download/{_SLUG}-1.2.6-chromium-it.crx")
    assert crx.status_code == 200


def _marqueur(reponse) -> str:
    with zipfile.ZipFile(io.BytesIO(reponse.content)) as zf:
        return zf.read("marker.txt").decode()


def test_l_ancien_nom_sans_cible_sert_le_binaire_de_son_extension(site, monkeypatch):
    """Issue #268 : /catalog/{slug}/updates.xml annonce {slug}-{version}.crx ; ce nom
    rendait l'artefact primaire, c'est-à-dire le dernier envoyé (ici le .xpi)."""
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://dm.exemple.test")
    site.envoyer("1.2.6", "it-1.2.6.crx", platform_variant="chromium-it")
    site.envoyer("1.2.6", "it-1.2.6.xpi", platform_variant="gecko-it")
    site.rendre_generale("1.2.6")
    xml = site.http.get(f"/catalog/{_SLUG}/updates.xml")
    assert f"/catalog/{_SLUG}/download/{_SLUG}-1.2.6.crx" in xml.text
    crx = site.http.get(f"/catalog/{_SLUG}/download/{_SLUG}-1.2.6.crx")
    assert crx.status_code == 200 and _marqueur(crx) == "it-1.2.6.crx"
    xpi = site.http.get(f"/catalog/{_SLUG}/download/{_SLUG}-1.2.6.xpi")
    assert xpi.status_code == 200 and _marqueur(xpi) == "it-1.2.6.xpi"


def test_l_ancien_nom_refuse_de_choisir_entre_deux_cibles(site):
    for cible in ("int", "prod"):
        site.envoyer("1.2.6", "it-1.2.6.crx", platform_variant=f"chromium-{cible}")
    site.envoyer("1.2.6", "it-1.2.6.xpi", platform_variant="gecko-int")
    site.rendre_generale("1.2.6")
    res = site.http.get(f"/catalog/{_SLUG}/download/{_SLUG}-1.2.6.crx")
    assert res.status_code == 404 and "/updates/" in res.text


def test_la_page_nomme_la_cible_quand_il_y_en_a_plusieurs(site):
    for cible in ("int", "prod"):
        site.envoyer("1.2.6", "it-1.2.6.crx", platform_variant=f"chromium-{cible}")
    site.rendre_generale("1.2.6")
    page = site.http.get(f"/catalog/{_SLUG}")
    assert "pour Chrome et Edge, cible int (.crx)" in page.text
    assert "pour Chrome et Edge, cible prod (.crx)" in page.text


def test_la_fiche_liste_les_variantes_et_ce_qui_manque(admin):
    admin.envoyer("1.2.6", "it-1.2.6.crx", platform_variant="chromium-it")
    admin.rendre_generale("1.2.6")
    page = admin.http.get(f"/admin/catalog/{admin.plugin_id}")
    assert page.status_code == 200
    assert "Chrome et Edge, cible it" in page.text
    assert "manque : Firefox, cible it" in page.text
    # Le formulaire d'envoi propose la variante, cible déjà employée préremplie.
    assert 'id="nv-engine"' in page.text
    assert 'name="platform_variant" id="nv-variant"' in page.text
    assert 'value="it" placeholder="int"' in page.text

    admin.envoyer("1.2.6", "it-1.2.6.xpi", platform_variant="gecko-it")
    page = admin.http.get(f"/admin/catalog/{admin.plugin_id}")
    assert "manque :" not in page.text


def test_la_variante_ne_s_affiche_pas_pour_un_autre_type(admin):
    admin.sql("UPDATE plugins SET device_type = 'it-autre' WHERE id = %s", (admin.plugin_id,))
    page = admin.http.get(f"/admin/catalog/{admin.plugin_id}")
    assert page.status_code == 200
    assert 'id="nv-engine"' not in page.text


@pytest.mark.parametrize("action", [None, "", "deploiement"])
def test_un_envoi_sans_action_connue_est_refuse(site, action):
    champs = {} if action is None else {"action": action}
    data = {"version": "1.2.7", "environment": "it", **champs}
    res = site.http.post(f"/admin/catalog/{site.plugin_id}/versions/upload", data=data,
                         files={"binary": ("it.crx", _paquet("x"), "application/octet-stream")},
                         headers=_HDR, follow_redirects=False)
    assert res.status_code == 400
    assert "action" in res.json()["detail"]
    assert site.sql("SELECT count(*) FROM plugin_versions WHERE plugin_id = %s", (site.plugin_id,)) == [(0,)]
    assert site.sql("SELECT count(*) FROM campaigns WHERE plugin_id = %s", (site.plugin_id,)) == [(0,)]


_CLE = ("MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAwavhrodOcZjHJMjXs+0AB9SQfQjScQE8U5co4tZMBRWuYU3+a4dDtK2LY"
        "RgYIOQjfCy3rJNazhgRS4ur0Se+LvtwlEZO69vrY+68BnFrb3Y6erac8HafIRcafA9Frlg3U2wz0wp4D2HKMxSzLuY6R6crc2HnH1Unm"
        "A/kej7DbVlcNheRPI0VxsxsUlu0GcZT166Db5ia2vouyRj0SlF2JeFPSk/Zq9wNhCVLbvHVvOv0i++2Z+kx93WSq41BStStbJp0NP91HY"
        "Gkpv+NFSMbsAZUjIR+v03CMo1VzjtMqyhUrEklZ1Qu7bQJOyufG9ruUqfZ77s1M11gvCgnKH6AQwIDAQAB")


def _paquet_avec_ids() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps({
            "name": "it", "manifest_version": 3, "key": _CLE,
            "browser_specific_settings": {"gecko": {"id": "assistant@exemple.test"}}}))
    return buf.getvalue()


def test_les_identifiants_viennent_du_paquet(site, monkeypatch):
    """Sans eux, /updates nommait l'extension par le slug : aucun navigateur ne s'y reconnaissait."""
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://dm.exemple.test")
    for fichier, variante in (("it.crx", "chromium-it"), ("it.xpi", "gecko-it")):
        res = site.http.post(f"/admin/catalog/{site.plugin_id}/versions/upload",
                             data={"version": "1.2.6", "action": "publish_only", "platform_variant": variante},
                             files={"binary": (fichier, _paquet_avec_ids(), "application/octet-stream")},
                             headers=_HDR, follow_redirects=False)
        assert res.status_code == 303, res.text
    assert site.sql("SELECT extension_id, gecko_id FROM plugins WHERE id = %s", (site.plugin_id,)) == [
        ("cjaokgcdmdeakhkplbifninjcdklhokf", "assistant@exemple.test")]
    site.rendre_generale("1.2.6")
    assert "appid='cjaokgcdmdeakhkplbifninjcdklhokf'" in site.http.get(f"/updates/{_SLUG}/it.xml").text
    assert "assistant@exemple.test" in site.http.get(f"/updates/{_SLUG}/it.json").json()["addons"]


def test_un_identifiant_saisi_n_est_pas_remplace(site):
    site.sql("UPDATE plugins SET extension_id = 'saisi', gecko_id = 'saisi@exemple.test' WHERE id = %s",
             (site.plugin_id,))
    site.http.post(f"/admin/catalog/{site.plugin_id}/versions/upload",
                   data={"version": "1.2.6", "action": "publish_only", "platform_variant": "gecko-it"},
                   files={"binary": ("it.xpi", _paquet_avec_ids(), "application/octet-stream")},
                   headers=_HDR, follow_redirects=False)
    assert site.sql("SELECT extension_id, gecko_id FROM plugins WHERE id = %s", (site.plugin_id,)) == [
        ("saisi", "saisi@exemple.test")]


def test_la_cible_ne_depend_pas_de_la_casse(site, monkeypatch):
    """Une cible saisie « INT » était rangée telle quelle : /updates/<slug>/int.* répondait 404."""
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://dm.exemple.test")
    assert site.envoyer("1.2.6", "it-1.2.6.crx", platform_variant="chromium-INT").status_code == 303
    assert site.sql("""SELECT pva.platform_variant FROM plugin_version_artifacts pva
                       JOIN plugin_versions pv ON pv.id = pva.plugin_version_id
                       WHERE pv.plugin_id = %s""", (site.plugin_id,)) == [("chromium-int",)]
    # Variante déjà rangée en majuscules avant ce correctif : servie quand même.
    site.sql("UPDATE plugin_version_artifacts SET platform_variant = 'chromium-INT' "
             "WHERE platform_variant = 'chromium-int'")
    site.rendre_generale("1.2.6")
    for cible in ("int", "INT"):
        assert site.http.get(f"/updates/{_SLUG}/{cible}.xml").status_code == 200
