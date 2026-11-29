"""Intégration (vrai Postgres) — un plugin, deux binaires bornés par version d'hôte.

Le même code source donne le paquet Thunderbird 31 et le paquet Thunderbird 60.
Publiés sous le même plugin et le même numéro, chacun borné ([, 60[ et [60, [),
ils doivent coexister : deux artefacts, deux campagnes actives, et /config sert à
chaque poste celui de son Thunderbird (X-Platform-Version).

Avant : la seconde campagne clôturait la première, et la résolution prenait la
meilleure campagne PUIS filtrait les bornes — un poste écarté ne recevait rien.

Exécution : `DATABASE_URL=postgresql://postgres:postgres@localhost:5432/bootstrap \\
             pytest tests/test_host_bounds_pg.py -m integration`
"""
from __future__ import annotations

import io
import os
import sys
import types
import uuid
import zipfile

import pytest

pytestmark = pytest.mark.integration

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCHEMA_PATH = os.path.join(_REPO_ROOT, "db", "schema.sql")

_DEVICE_TYPE = "it-host-type"
_SLUG = "it-host-plugin"
_TOKEN = "it-host-bounds-token"
_TB31 = "31.8.0"
_TB60 = "60.9.1"


@pytest.fixture(scope="module")
def _db_url() -> str:
    pytest.importorskip("psycopg2")
    url = os.getenv("DATABASE_ADMIN_URL") or os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL non défini")
    import psycopg2
    try:
        psycopg2.connect(url, connect_timeout=3).close()
    except Exception as exc:  # pragma: no cover — dépend de l'infra locale
        pytest.skip(f"Postgres injoignable: {exc}")
    from app.services.db import apply_schema
    apply_schema(url, _SCHEMA_PATH)
    return url


def _connect(db_url):
    import psycopg2
    conn = psycopg2.connect(db_url)
    conn.autocommit = True
    return conn


def _sql(db_url, query, params=()):
    conn = _connect(db_url)
    try:
        with conn.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchall() if cur.description else None
    finally:
        conn.close()


def _purge(db_url) -> None:
    conn = _connect(db_url)
    with conn.cursor() as cur:
        cur.execute("UPDATE plugins SET general_version_id = NULL WHERE slug = %s", (_SLUG,))
        cur.execute("""DELETE FROM campaigns WHERE plugin_id IN (SELECT id FROM plugins WHERE slug = %s)
                       OR artifact_id IN (SELECT id FROM artifacts WHERE device_type = %s)""",
                    (_SLUG, _DEVICE_TYPE))
        cur.execute("DELETE FROM plugin_installations WHERE plugin_id IN "
                    "(SELECT id FROM plugins WHERE slug = %s)", (_SLUG,))
        cur.execute("DELETE FROM plugin_versions WHERE plugin_id IN "
                    "(SELECT id FROM plugins WHERE slug = %s)", (_SLUG,))
        cur.execute("DELETE FROM artifacts WHERE device_type = %s", (_DEVICE_TYPE,))
        cur.execute("DELETE FROM cohorts WHERE name LIKE %s", (f"auto-{_DEVICE_TYPE}-%",))
        cur.execute("DELETE FROM plugins WHERE slug = %s", (_SLUG,))
    conn.close()


@pytest.fixture(scope="module")
def mod(_db_url, tmp_path_factory):
    """app.main avec le VRAI psycopg2, binaires dans un dossier temporaire."""
    binaries = str(tmp_path_factory.mktemp("binaries"))
    os.environ["DATABASE_URL"] = _db_url
    os.environ["DM_STORE_ENROLL_LOCALLY"] = "false"
    os.environ["DM_STORE_ENROLL_S3"] = "false"
    os.environ["DM_CONFIG_ENABLED"] = "true"
    os.environ["DM_AUTH_VERIFY_ACCESS_TOKEN"] = "false"
    os.environ["DM_QUEUE_ADMIN_TOKEN"] = _TOKEN
    os.environ["DM_RUNTIME_MODE"] = "all"
    os.environ["DM_BINARIES_MODE"] = "local"
    os.environ["DM_LOCAL_BINARIES_DIR"] = binaries
    os.environ["DM_ADMIN_INTERNAL_URL"] = "http://127.0.0.1:9"
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)
    current = sys.modules.get("psycopg2")
    if not (isinstance(current, types.ModuleType) and getattr(current, "__file__", None)):
        sys.modules.pop("psycopg2", None)
    import psycopg2
    for name in [n for n in sys.modules if n == "app.main" or n == "app.settings"
                 or n.startswith("app.admin")]:
        sys.modules.pop(name, None)
    import app.main as m
    m.psycopg2 = psycopg2
    m._binaries_dir_for_tests = binaries
    return m


# ═════════════════════════════════════════════════════════════════════════════
# Service — dans une transaction annulée
# ═════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def svc(mod, _db_url):
    import psycopg2

    from app.admin.services import artifacts, campaigns
    conn = psycopg2.connect(_db_url)
    cur = conn.cursor()
    cur.execute("INSERT INTO plugins (slug, name, device_type, status) "
                "VALUES (%s, %s, %s, 'active') RETURNING id", (_SLUG, _SLUG, _DEVICE_TYPE))
    plugin_id = cur.fetchone()[0]

    def artifact(version, low=None, high=None, checksum=None):
        from app.services import host_bounds
        return artifacts.create_artifact(
            cur, device_type=_DEVICE_TYPE, platform_variant=host_bounds.variant("", low, high),
            version=version, s3_path=f"{_DEVICE_TYPE}/{version}-{low}-{high}.xpi",
            checksum=checksum or f"sha256:{version}-{low}-{high}", plugin_id=plugin_id,
            min_host_version=low, max_host_version=high)

    def campaign(artifact_id, **fields):
        return campaigns.create_campaign(
            cur, name=f"it {artifact_id}", artifact_id=artifact_id, status="active",
            plugin_id=plugin_id, **fields)

    def served(host_version):
        found = mod._resolve_active_campaign(
            cur, device_cohort_ids=[], device_type=_DEVICE_TYPE,
            platform_version=host_version, plugin_id=plugin_id)
        return found["campaign_id"] if found else None

    def status(campaign_id):
        cur.execute("SELECT status FROM campaigns WHERE id = %s", (campaign_id,))
        return cur.fetchone()[0]

    try:
        yield types.SimpleNamespace(cur=cur, plugin_id=plugin_id, artifact=artifact,
                                    campaign=campaign, served=served, status=status,
                                    campaigns=campaigns)
    finally:
        conn.rollback()
        conn.close()


def test_two_bounded_binaries_of_one_number_are_two_artifacts(svc):
    tb31 = svc.artifact("2.0.0", high="60")
    tb60 = svc.artifact("2.0.0", low="60")
    assert tb31 != tb60
    svc.cur.execute("SELECT id, platform_variant, min_host_version, max_host_version "
                    "FROM artifacts WHERE id IN (%s, %s) ORDER BY id", (tb31, tb60))
    assert svc.cur.fetchall() == [(tb31, "hote-0-60", None, "60"), (tb60, "hote-60-x", "60", None)]
    # Renvoyer le paquet Thunderbird 60 remplace le sien, pas celui de Thunderbird 31.
    assert svc.artifact("2.0.0", low="60", checksum="sha256:autre") == tb60


def test_each_host_gets_the_campaign_of_its_binary(svc):
    tb31 = svc.campaign(svc.artifact("2.0.0", high="32"))
    tb60 = svc.campaign(svc.artifact("2.0.0", low="60"))
    # Plages disjointes : la seconde campagne ne clôture pas la première.
    assert (svc.status(tb31), svc.status(tb60)) == ("active", "active")
    assert svc.served(_TB31) == tb31
    assert svc.served(_TB60) == tb60
    # Thunderbird 45 n'entre dans aucune plage : rien, plutôt qu'un paquet incompatible.
    assert svc.served("45.0") is None
    # Hôte inconnu : pas de filtrage, comme avant les bornes.
    assert svc.served("") in (tb31, tb60)


def test_a_host_skipped_by_the_best_campaign_falls_back_to_the_next(svc):
    """Le défaut d'origine : LIMIT 1 puis filtre — un poste écarté ne recevait rien."""
    general = svc.campaign(svc.artifact("2.0.0", high="60"))
    cohort_arm = svc.campaign(svc.artifact("2.1.0", low="60"), priority=10)
    assert svc.served(_TB60) == cohort_arm
    assert svc.served(_TB31) == general


def test_a_new_release_replaces_only_the_campaign_of_its_range(svc):
    tb31 = svc.campaign(svc.artifact("2.0.0", high="60"))
    tb60 = svc.campaign(svc.artifact("2.0.0", low="60"))
    tb60_next = svc.campaign(svc.artifact("2.0.1", low="60"))
    assert (svc.status(tb31), svc.status(tb60), svc.status(tb60_next)) \
        == ("active", "completed", "active")
    # Un binaire sans bornes sert tout le monde : il remplace les deux.
    unbounded = svc.campaign(svc.artifact("3.0.0"))
    assert (svc.status(tb31), svc.status(tb60_next), svc.status(unbounded)) \
        == ("completed", "completed", "active")


def test_reactivating_a_campaign_respects_the_ranges_too(svc):
    tb31 = svc.campaign(svc.artifact("2.0.0", high="60"))
    tb60 = svc.campaigns.create_campaign(
        svc.cur, name="brouillon", artifact_id=svc.artifact("2.0.0", low="60"),
        status="draft", plugin_id=svc.plugin_id)
    svc.campaigns.update_campaign_status(svc.cur, tb60, "active")
    assert (svc.status(tb31), svc.status(tb60)) == ("active", "active")


def _version_with(svc, version, *artifact_ids):
    from app.admin.services import catalog
    vid = catalog.create_version(svc.cur, plugin_id=svc.plugin_id, version=version,
                                 artifact_id=artifact_ids[-1], status="published")
    for artifact_id in artifact_ids:
        svc.cur.execute("SELECT platform_variant FROM artifacts WHERE id = %s", (artifact_id,))
        catalog.link_version_artifact(svc.cur, plugin_version_id=vid, artifact_id=artifact_id,
                                      platform_variant=svc.cur.fetchone()[0])
    svc.cur.execute("UPDATE plugins SET general_version_id = %s WHERE id = %s", (vid, svc.plugin_id))
    return vid


def test_default_campaign_serves_every_bounded_binary(svc):
    tb31, tb60 = svc.artifact("2.0.0", high="60"), svc.artifact("2.0.0", low="60")
    vid = _version_with(svc, "2.0.0", tb31, tb60)
    assert svc.campaigns.general_version_coverage(svc.cur, svc.plugin_id)["coverage"] == "none"
    svc.campaign(tb60)
    # Une seule des deux plages a sa campagne : pas « tout le parc ».
    assert svc.campaigns.general_version_coverage(svc.cur, svc.plugin_id)["coverage"] == "partial"
    svc.campaigns.create_default_campaign(svc.cur, plugin_id=svc.plugin_id, version_id=vid)
    svc.cur.execute("SELECT artifact_id FROM campaigns WHERE plugin_id = %s AND status = 'active' "
                    "ORDER BY artifact_id", (svc.plugin_id,))
    assert [r[0] for r in svc.cur.fetchall()] == [tb31, tb60]
    assert svc.campaigns.general_version_coverage(svc.cur, svc.plugin_id)["coverage"] == "full"


def test_default_campaign_keeps_one_binary_when_ranges_overlap(svc):
    """Plages qui se recouvrent : /config ne saurait pas lequel servir, le principal seul."""
    first, main = svc.artifact("2.0.0", high="70"), svc.artifact("2.0.0", low="60")
    vid = _version_with(svc, "2.0.0", first, main)
    svc.campaigns.create_default_campaign(svc.cur, plugin_id=svc.plugin_id, version_id=vid)
    svc.cur.execute("SELECT artifact_id FROM campaigns WHERE plugin_id = %s AND status = 'active'",
                    (svc.plugin_id,))
    assert [r[0] for r in svc.cur.fetchall()] == [main]


# ═════════════════════════════════════════════════════════════════════════════
# Bout en bout — envoi par l'API, /config, assistant, fiche du catalogue
# ═════════════════════════════════════════════════════════════════════════════

def _xpi(marker: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(zipfile.ZipInfo("manifest.json", (2026, 1, 1, 0, 0, 0)), '{"name": "it"}')
        zf.writestr(zipfile.ZipInfo("marker.txt", (2026, 1, 1, 0, 0, 0)), marker)
    return buf.getvalue()


@pytest.fixture
def site(mod, _db_url):
    from fastapi.testclient import TestClient
    _purge(_db_url)
    _sql(_db_url, "INSERT INTO plugins (slug, name, device_type, status) VALUES (%s, %s, %s, 'active')",
         (_SLUG, _SLUG, _DEVICE_TYPE))
    http = TestClient(mod.app, client=("127.0.0.1", 50163))

    def deploy(version, marker, **fields):
        return http.post(
            f"/api/plugins/{_SLUG}/deploy",
            data={"version": version, "strategy": "immediate", **fields},
            files={"binary": ("plugin.xpi", _xpi(marker), "application/octet-stream")},
            headers={"X-Admin-Token": _TOKEN})

    def update_for(host_version, plugin_version="1.0.0"):
        res = http.get(f"/config/{_SLUG}/config.json", headers={
            "X-Plugin-Version": plugin_version, "X-Platform-Type": "thunderbird",
            "X-Platform-Version": host_version, "X-Client-UUID": str(uuid.uuid4())})
        assert res.status_code == 200, res.text
        return res.json()["update"]

    def stored():
        root = os.path.join(mod._binaries_dir_for_tests, _DEVICE_TYPE)
        return sorted(os.listdir(root)) if os.path.isdir(root) else []

    try:
        yield types.SimpleNamespace(http=http, deploy=deploy, update_for=update_for, stored=stored,
                                    sql=lambda q, p=(): _sql(_db_url, q, p), mod=mod)
    finally:
        _purge(_db_url)
        root = os.path.join(mod._binaries_dir_for_tests, _DEVICE_TYPE)
        if os.path.isdir(root):
            for name in os.listdir(root):
                os.remove(os.path.join(root, name))


def _marker(site, artifact_checksum) -> str:
    rows = site.sql("SELECT s3_path FROM artifacts WHERE checksum = %s", (artifact_checksum,))
    assert len(rows) == 1, rows
    path = os.path.join(site.mod._binaries_dir_for_tests, _DEVICE_TYPE, os.path.basename(rows[0][0]))
    with zipfile.ZipFile(path) as zf:
        return zf.read("marker.txt").decode()


def test_e2e_one_plugin_serves_each_thunderbird_its_package(site, monkeypatch):
    from fastapi.responses import PlainTextResponse

    # Le fichier vit côté admin, injoignable ici : on relève quel artefact la route sert.
    monkeypatch.setattr(site.mod, "_serve_binary_path",
                        lambda _path, _filename, checksum, *a, **k: PlainTextResponse(checksum))
    tb31 = site.deploy("2.0.0", "paquet-tb31", max_host_version="60")
    assert tb31.status_code == 201, tb31.text
    tb60 = site.deploy("2.0.0", "paquet-tb60", min_host_version="60")
    assert tb60.status_code == 201, tb60.text
    # Même nom d'envoi, même numéro : deux fichiers, deux artefacts, deux campagnes actives.
    assert site.stored() == ["2.0.0_it-host-plugin-plugin-hote-0-60.xpi",
                             "2.0.0_it-host-plugin-plugin-hote-60-x.xpi"]
    assert site.sql("SELECT COUNT(*) FROM campaigns WHERE status = 'active' AND plugin_id = "
                    "(SELECT id FROM plugins WHERE slug = %s)", (_SLUG,)) == [(2,)]
    # Thunderbird 45 est dans [, 60[ : le paquet Thunderbird 31 aussi.
    for host, marker, stored in ((_TB31, "paquet-tb31", "hote-0-60"), ("45.0", "paquet-tb31", "hote-0-60"),
                                 (_TB60, "paquet-tb60", "hote-60-x")):
        update = site.update_for(host)
        assert update["target_version"] == "2.0.0"
        assert _marker(site, update["checksum"]) == marker
        # Le lien désigne CE binaire, pas « slug-2.0.0 » (le binaire principal de la version).
        assert update["artifact_url"] == f"/catalog/{_SLUG}/download/2.0.0_it-host-plugin-plugin-{stored}.xpi"
        # Et la route du catalogue sert bien ce binaire-là (empreinte de l'artefact choisi).
        served = site.http.get(update["artifact_url"])
        assert served.status_code == 200, served.text
        assert served.text == update["checksum"]


def test_e2e_explicit_variant_names_the_file(site):
    assert site.deploy("2.0.0", "paquet-tb31", max_host_version="60",
                       platform_variant="tb31").status_code == 201
    assert site.stored() == ["2.0.0_it-host-plugin-plugin-tb31.xpi"]
    assert site.sql("SELECT platform_variant, max_host_version FROM artifacts WHERE device_type = %s",
                    (_DEVICE_TYPE,)) == [("tb31", "60")]


@pytest.mark.parametrize("fields", [
    {"min_host_version": "60.*"},
    {"min_host_version": "60", "max_host_version": "31"},
    {"max_host_version": "60", "platform_variant": "../tb31"},
])
def test_e2e_unreadable_bounds_are_refused_before_anything_is_stored(site, fields):
    refused = site.deploy("2.0.0", "paquet", **fields)
    assert refused.status_code == 400, refused.text
    assert refused.json()["code"] == "host_bounds"
    assert site.stored() == []
    assert site.sql("SELECT COUNT(*) FROM artifacts WHERE device_type = %s", (_DEVICE_TYPE,)) == [(0,)]


def test_e2e_without_bounds_nothing_changes(site):
    assert site.deploy("2.0.0", "paquet").status_code == 201
    assert site.sql("SELECT platform_variant, min_host_version, max_host_version FROM artifacts "
                    "WHERE device_type = %s", (_DEVICE_TYPE,)) == [("", None, None)]
    assert site.update_for(_TB31)["target_version"] == "2.0.0"
    assert site.update_for(_TB60)["target_version"] == "2.0.0"


def test_e2e_catalog_page_offers_one_download_per_range(site):
    assert site.deploy("2.0.0", "paquet-tb31", max_host_version="60", general="true").status_code == 201
    assert site.deploy("2.0.0", "paquet-tb60", min_host_version="60", general="true").status_code == 201
    page = site.http.get(f"/catalog/{_SLUG}")
    assert page.status_code == 200
    first = page.text.index("hote-0-60.xpi")
    second = page.text.index("hote-60-x.xpi")
    assert first < second
    assert "hôte &lt; 60" in page.text and "hôte ≥ 60" in page.text


def _admin_session(site):
    import time

    from app.admin.auth import SESSION_COOKIE, _sign_session
    site.http.cookies.set(SESSION_COOKIE, _sign_session({
        "sub": "it-bornes", "email": "admin@test.invalid", "name": "IT bornes",
        "exp": int(time.time()) + 600}))


def test_e2e_wizard_publishes_a_bounded_binary(site):
    _admin_session(site)
    page = site.http.get("/admin/deploy")
    assert page.status_code == 200 and 'name="max_host_version"' in page.text

    def create(**fields):
        data = {"device_type": _DEVICE_TYPE, "version": "3.0.0", "deploy_type": "immediate",
                "target_mode": "all", **fields}
        return site.http.post("/admin/deploy/create", data=data, follow_redirects=False, files={
            "binary": ("paquet.xpi", _xpi(fields.get("max_host_version", "tb60")),
                       "application/octet-stream")})

    assert create(max_host_version="60").status_code == 303
    assert create(min_host_version="60").status_code == 303
    assert create(min_host_version="soixante").status_code == 400
    rows = site.sql("SELECT a.platform_variant, a.min_host_version, a.max_host_version, c.status "
                    "FROM artifacts a JOIN campaigns c ON c.artifact_id = a.id "
                    "WHERE a.device_type = %s ORDER BY a.id", (_DEVICE_TYPE,))
    assert rows == [("hote-0-60", None, "60", "active"), ("hote-60-x", "60", None, "active")]
    assert site.stored() == [f"{_SLUG}-3.0.0-hote-0-60.xpi", f"{_SLUG}-3.0.0-hote-60-x.xpi"]
    # Les listes d'artefacts de l'admin disent la plage de chacun.
    assert "hôte &lt; 60" in site.http.get("/admin/campaigns/new").text


def test_e2e_catalog_upload_publishes_each_range_and_deploys_both(site):
    """Onglet Versions de la fiche : deux envois du même numéro, un par plage."""
    _admin_session(site)
    plugin_id = site.sql("SELECT id FROM plugins WHERE slug = %s", (_SLUG,))[0][0]

    def upload(marker, **bounds):
        return site.http.post(
            f"/admin/catalog/{plugin_id}/versions/upload", follow_redirects=False,
            data={"version": "4.0.0", "action": "deploy", "target_mode": "all",
                  "deploy_strategy": "patch_all", "make_general": "1", **bounds},
            files={"binary": ("paquet.xpi", _xpi(marker), "application/octet-stream")})

    for marker, bounds in (("tb31", {"max_host_version": "60"}), ("tb60", {"min_host_version": "60"})):
        res = upload(marker, **bounds)
        assert res.status_code in (200, 303), res.text
    assert upload("x", min_host_version="60.*").status_code == 400
    rows = site.sql("""
        SELECT pva.platform_variant, a.min_host_version, a.max_host_version, c.status
        FROM plugin_version_artifacts pva
        JOIN artifacts a ON a.id = pva.artifact_id
        JOIN campaigns c ON c.artifact_id = a.id
        WHERE a.device_type = %s ORDER BY a.id""", (_DEVICE_TYPE,))
    assert rows == [("hote-0-60", None, "60", "active"), ("hote-60-x", "60", None, "active")]
    assert site.update_for(_TB31)["artifact_url"].endswith("-hote-0-60.xpi")
    assert site.update_for(_TB60)["artifact_url"].endswith("-hote-60-x.xpi")


def test_e2e_plugin_page_lists_each_binary_with_its_range(site):
    """Fiche admin, onglet Versions : chaque binaire d'un numéro avec sa plage d'hôte.

    Sans cette liste, rien sur la fiche ne dit qu'un numéro sert Thunderbird 31 et
    Thunderbird 60 par deux paquets distincts.
    """
    _admin_session(site)
    plugin_id = site.sql("SELECT id FROM plugins WHERE slug = %s", (_SLUG,))[0][0]
    for marker, bounds in (("tb31", {"max_host_version": "32"}),
                           ("tb60", {"min_host_version": "60", "max_host_version": "61"})):
        res = site.http.post(
            f"/admin/catalog/{plugin_id}/versions/upload", follow_redirects=False,
            data={"version": "5.0.0", "action": "deploy", "target_mode": "all",
                  "deploy_strategy": "patch_all", **bounds},
            files={"binary": ("paquet.xpi", _xpi(marker), "application/octet-stream")})
        assert res.status_code in (200, 303), res.text
    page = site.http.get(f"/admin/catalog/{plugin_id}?tab=versions")
    assert page.status_code == 200
    first = page.text.index("hôte &lt; 32")
    second = page.text.index("hôte 60 à 61 (exclu)")
    assert first < second
    assert "-5.0.0-hote-0-32.xpi" in page.text and "-5.0.0-hote-60-61.xpi" in page.text


def test_e2e_plugin_page_shows_no_range_list_without_bounds(site):
    _admin_session(site)
    plugin_id = site.sql("SELECT id FROM plugins WHERE slug = %s", (_SLUG,))[0][0]
    assert site.deploy("6.0.0", "paquet-sans-bornes").status_code == 201
    page = site.http.get(f"/admin/catalog/{plugin_id}?tab=versions")
    assert page.status_code == 200
    assert "dm-version-host-binaries" not in page.text
