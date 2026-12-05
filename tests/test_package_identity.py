"""Un paquet LibreOffice prend à l'import le nom et l'identifiant de l'objet qui le sert.

Cas d'usage : la même extension servie sous l'objet général et sous une variante
(par exemple pour l'Éloignement). Hôtes et noms fictifs.
"""
from __future__ import annotations

import io
import json
import zipfile

import pytest

from app.services import package_identity, package_import
from tests.package_trust_helpers import build_envelope, new_key, private_pem, public_pem, statement_of

GENERAL = "fr.gouv.interieur.mirai"
VARIANT = "fr.gouv.interieur.mirai.eloignement"
CODE = f'_EXTENSION_IDENTIFIER = "{GENERAL}"  # ancien paquet : en dur\n'


def oxt(*, identifier=GENERAL, slug="mirai-libreoffice", rewritable=True, signed=False) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("description.xml",
                    f'<description><identifier value="{identifier}"/><version value="1.0.0"/></description>')
        zf.writestr("config.default.json", json.dumps({
            "enabled": True, "bootstrap_urls": ["https://dm.exemple.test"],
            "config_path": f"/config/{slug}/config.json?profile=int"}, indent=4))
        zf.writestr("Jobs.xcu", f'<node oor:name="{identifier}.startup"><value>{identifier}.do</value></node>')
        zf.writestr("Addons.xcu", f"<value>service:{identifier}.do?OpenAssistant&amp;src=menu</value>")
        zf.writestr("CalcAddIn.xcu", f'<node oor:name="{identifier}.PromptFunction"/>')
        zf.writestr("src/mirai/entrypoint.py", CODE)
        zf.writestr("dm-manifest.json", json.dumps({"slug": slug, "identity_rewritable": rewritable}))
        if signed:
            zf.writestr("META-INF/documentsignatures.xml", "<signatures/>")
    return buf.getvalue()


def files(data: bytes) -> dict[str, str]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return {n: zf.read(n).decode() for n in zf.namelist()}


def test_le_paquet_prend_le_nom_et_l_identifiant_de_la_variante():
    served, info = package_identity.adapt(oxt(), slug="eloignement-libreoffice", extension_id=VARIANT)
    f = files(served)
    assert json.loads(f["config.default.json"])["config_path"] == \
        "/config/eloignement-libreoffice/config.json?profile=int"
    assert f'<identifier value="{VARIANT}"/>' in f["description.xml"]
    assert f'"{VARIANT}.startup"' in f["Jobs.xcu"] and f"<value>{VARIANT}.do</value>" in f["Jobs.xcu"]
    assert f"service:{VARIANT}.do?OpenAssistant" in f["Addons.xcu"]
    assert f'"{VARIANT}.PromptFunction"' in f["CalcAddIn.xcu"]
    assert f["src/mirai/entrypoint.py"] == CODE, "le code n'est jamais réécrit"
    assert info["identity"] == {"slug": ["mirai-libreoffice", "eloignement-libreoffice"],
                                "extension_id": [GENERAL, VARIANT]}
    assert "src/mirai/entrypoint.py" not in info["changed_files"]
    assert "identifiant fr.gouv.interieur.mirai.eloignement" in info["notes"][0]


def test_un_paquet_de_variante_revient_a_l_extension_generale():
    variant = oxt(identifier=VARIANT, slug="eloignement-libreoffice")
    served, _ = package_identity.adapt(variant, slug="mirai-libreoffice", extension_id=GENERAL)
    f = files(served)
    assert f'<identifier value="{GENERAL}"/>' in f["description.xml"]
    assert f"service:{GENERAL}.do?" in f["Addons.xcu"] and VARIANT not in f["Jobs.xcu"]


def test_meme_identite_paquet_inchange():
    data = oxt()
    assert package_identity.adapt(data, slug="mirai-libreoffice", extension_id=GENERAL) == \
        (data, {"identity": None, "changed_files": [], "notes": []})


def test_fiche_sans_identifiant_seul_le_nom_change():
    served, info = package_identity.adapt(oxt(), slug="eloignement-libreoffice")
    assert f'<identifier value="{GENERAL}"/>' in files(served)["description.xml"]
    assert info["identity"]["extension_id"] == [GENERAL, GENERAL]


def test_identifiant_de_fiche_impropre_a_libreoffice_ignore():
    served, info = package_identity.adapt(oxt(), extension_id="{abc}@exemple")
    assert info["identity"] is None and served == oxt()


def test_paquet_qui_ne_sait_pas_changer_d_identite_servi_tel_quel_avec_une_remarque():
    data = oxt(rewritable=False)
    served, info = package_identity.adapt(data, slug="eloignement-libreoffice", extension_id=VARIANT)
    assert served == data and info["identity"] is None
    assert "construit pour l'objet « mirai-libreoffice »" in info["notes"][0]


def test_paquet_signe_a_reecrire_refuse():
    with pytest.raises(package_identity.IdentityRefused):
        package_identity.adapt(oxt(signed=True), slug="eloignement-libreoffice")


def test_paquet_qui_n_est_pas_libreoffice_ignore():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", "{}")
    assert package_identity.adapt(buf.getvalue(), slug="autre", extension_id=VARIANT)[1]["identity"] is None


# ─── À travers l'import ─────────────────────────────────────────────────────

@pytest.fixture
def instance(monkeypatch):
    for name in ("DM_PACKAGE_SIGNATURE_POLICY", "DM_PACKAGE_PUBLISHER_KEYS", "DM_PACKAGE_TRUST_ROOTS",
                 "DM_PACKAGE_SIGNING_DELEGATION", "DM_PACKAGE_SIGNING_REQUIRED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DM_BOOTSTRAP_URLS", "https://dm.exemple.test")
    monkeypatch.setenv("DM_PACKAGE_SIGNING_KEY", private_pem(new_key()))


def test_import_sert_la_variante_et_signe_son_identifiant(instance):
    served, info = package_import.import_package(
        oxt(), slug="eloignement-libreoffice", version="1.0.0", filename="x-1.0.0.oxt",
        extension_id=VARIANT)
    f = files(served)
    assert "dm-manifest.json" not in f
    assert f'<identifier value="{VARIANT}"/>' in f["description.xml"]
    assert info["identity"]["slug"][1] == "eloignement-libreoffice"
    assert {"description.xml", "config.default.json", "Jobs.xcu"} <= set(info["changed_files"])
    assert statement_of(info["signature"])["extension_id"] == VARIANT
    again, _ = package_import.import_package(
        oxt(), slug="eloignement-libreoffice", version="1.0.0", filename="x-1.0.0.oxt",
        extension_id=VARIANT)
    assert again == served, "réimporter le même paquet redonne la même empreinte"


def test_import_d_un_paquet_signe_a_reecrire_refuse(instance):
    with pytest.raises(package_import.PackageRefused) as refused:
        package_import.import_package(oxt(signed=True), slug="eloignement-libreoffice", version="1.0.0",
                                      filename="x-1.0.0.oxt")
    assert refused.value.code == package_import.IDENTITY_SIGNED


def test_build_signe_pour_l_objet_general_accepte_par_la_variante_qui_en_porte_l_alias(instance, monkeypatch):
    """La CI signe pour mirai-libreoffice : la variante l'accepte si elle déclare cet alias."""
    publisher = new_key()
    monkeypatch.setenv("DM_PACKAGE_SIGNATURE_POLICY", "require")
    monkeypatch.setenv("DM_PACKAGE_PUBLISHER_KEYS", public_pem(publisher))
    monkeypatch.setenv("DM_PACKAGE_ALLOWED_REPOSITORIES", "org/*")
    monkeypatch.setenv("DM_PACKAGE_ALLOWED_REFS", "refs/heads/main")
    data = oxt()
    envelope = build_envelope(publisher, data, slug="mirai-libreoffice", version="1.0.0")
    with pytest.raises(package_import.PackageRefused):
        package_import.import_package(data, slug="eloignement-libreoffice", version="1.0.0",
                                      filename="x-1.0.0.oxt", build_signature=envelope, extension_id=VARIANT)
    served, info = package_import.import_package(
        data, slug="eloignement-libreoffice", version="1.0.0", filename="x-1.0.0.oxt",
        build_signature=envelope, slug_aliases=["mirai-libreoffice"], extension_id=VARIANT)
    assert info["build"]["status"] == package_import.BUILD_VERIFIED
    assert f'<identifier value="{VARIANT}"/>' in files(served)["description.xml"]
