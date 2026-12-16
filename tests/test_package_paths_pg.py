"""Intégration (vrai Postgres) — chemins des paquets écrits par l'administration.

Le déploiement (`/admin/deploy/create`) et la création d'une fiche du catalogue
(`/admin/catalog`) rangent le paquet sous `<binaires>/<type>/<nom>-<version><ext>`.
Le type, le slug et la version sont refusés s'ils ne forment pas un nom simple ;
le nom libre du déploiement est converti ; l'écriture passe par `safe_path_join`.

Exécution : `DATABASE_URL=postgresql://postgres:postgres@localhost:5432/bootstrap \\
             pytest tests/test_package_paths_pg.py -m integration`
"""
from __future__ import annotations

import io
import os
import sys
import time
import types
import zipfile

import pytest

pytestmark = pytest.mark.integration

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCHEMA_PATH = os.path.join(_REPO_ROOT, "db", "schema.sql")

_TYPE = "it-paths-type"
_CAT_TYPE = "it-paths-cat"
_LINK_TYPE = "it-paths-link"
_SLUG = "it-paths-plugin"
_TYPES = (_TYPE, _CAT_TYPE, _LINK_TYPE)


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


def _sql(db_url, query, params=()):
    import psycopg2
    conn = psycopg2.connect(db_url)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchall() if cur.description else None
    finally:
        conn.close()


def _purge(db_url) -> None:
    artifacts = "SELECT id FROM artifacts WHERE device_type IN %s"
    plugins = "SELECT id FROM plugins WHERE slug LIKE 'it-paths-%%' OR device_type IN %s"
    _sql(db_url, f"UPDATE plugins SET general_version_id = NULL WHERE id IN ({plugins})", (_TYPES,))
    _sql(db_url, f"DELETE FROM campaigns WHERE artifact_id IN ({artifacts}) OR plugin_id IN ({plugins})",
         (_TYPES, _TYPES))
    _sql(db_url, f"DELETE FROM plugin_versions WHERE plugin_id IN ({plugins})", (_TYPES,))
    _sql(db_url, "DELETE FROM artifacts WHERE device_type IN %s", (_TYPES,))
    _sql(db_url, "DELETE FROM cohorts WHERE name LIKE 'auto-it-paths-%%'")
    _sql(db_url, f"DELETE FROM plugin_aliases WHERE plugin_id IN ({plugins})", (_TYPES,))
    _sql(db_url, f"DELETE FROM plugins WHERE id IN ({plugins})", (_TYPES,))


@pytest.fixture(scope="module")
def mod(_db_url, tmp_path_factory):
    """app.main avec le VRAI psycopg2 ; binaires dans `<racine>/binaries`, la racine
    restant sous contrôle pour voir toute écriture hors du dossier."""
    root = tmp_path_factory.mktemp("paths")
    binaries = root / "binaries"
    binaries.mkdir()
    os.environ["DATABASE_URL"] = _db_url
    os.environ["DM_STORE_ENROLL_LOCALLY"] = "false"
    os.environ["DM_STORE_ENROLL_S3"] = "false"
    os.environ["DM_CONFIG_ENABLED"] = "true"
    os.environ["DM_AUTH_VERIFY_ACCESS_TOKEN"] = "false"
    os.environ["DM_RUNTIME_MODE"] = "all"
    os.environ["DM_BINARIES_MODE"] = "local"
    os.environ["DM_LOCAL_BINARIES_DIR"] = str(binaries)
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
    m._paths_root_for_tests = root
    return m


def _xpi() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(zipfile.ZipInfo("manifest.json", (2026, 1, 1, 0, 0, 0)), '{"name": "it"}')
    return buf.getvalue()


def _files(root) -> set[str]:
    return {os.path.relpath(os.path.join(d, f), root) for d, _, fs in os.walk(root) for f in fs}


def _counts(site) -> tuple:
    return (site.sql("SELECT count(*) FROM artifacts")[0][0],
            site.sql("SELECT count(*) FROM campaigns")[0][0],
            site.sql("SELECT count(*) FROM plugins")[0][0])


@pytest.fixture
def site(mod, _db_url):
    from fastapi.testclient import TestClient

    from app.admin.auth import SESSION_COOKIE, _sign_session
    _purge(_db_url)
    root = mod._paths_root_for_tests
    http = TestClient(mod.app, client=("127.0.0.1", 50297))
    http.cookies.set(SESSION_COOKIE, _sign_session({
        "sub": "it-297", "email": "admin@test.invalid", "name": "IT 297",
        "exp": int(time.time()) + 600}))

    def deploy(**fields):
        data = {"device_type": _TYPE, "version": "1.0.0", "deploy_type": "immediate",
                "target_mode": "all", **fields}
        return http.post("/admin/deploy/create", data=data, follow_redirects=False,
                         files={"binary": ("paquet.xpi", _xpi(), "application/octet-stream")})

    def create(**fields):
        data = {"slug": _SLUG, "name": "IT paths", "device_type": _CAT_TYPE,
                "initial_version": "2.0.0", **fields}
        return http.post("/admin/catalog", data=data, follow_redirects=False,
                         files={"binary": ("paquet.xpi", _xpi(), "application/octet-stream")})

    try:
        yield types.SimpleNamespace(http=http, deploy=deploy, create=create, root=root,
                                    binaries=root / "binaries",
                                    sql=lambda q, p=(): _sql(_db_url, q, p))
    finally:
        _purge(_db_url)
        if (root / "binaries" / _LINK_TYPE).is_symlink():
            (root / "binaries" / _LINK_TYPE).unlink()
        for d, _, fs in os.walk(root):
            for f in fs:
                os.remove(os.path.join(d, f))


@pytest.mark.parametrize("fields,label", [
    ({"device_type": "../escape"}, "le type d'appareil"),
    ({"device_type": "a/b"}, "le type d'appareil"),
    ({"device_type": ".hidden"}, "le type d'appareil"),
    ({"version": "1.0.0-a/b"}, "la version"),
    ({"version": "1.0.0/../../escape"}, "la version"),
    ({"version": "1.0.0+build.7"}, "la version"),
])
def test_deploy_refuses_a_type_or_version_that_is_not_a_name(site, fields, label):
    before_files, before_rows = _files(site.root), _counts(site)
    res = site.deploy(**fields)
    assert res.status_code == 400, res.text
    assert label in res.json()["detail"]
    assert _files(site.root) == before_files
    assert _counts(site) == before_rows


def test_deploy_converts_the_free_deployment_name(site):
    assert site.deploy(name="Déploiement pilote").status_code == 303
    assert _files(site.binaries) == {f"{_TYPE}/deploiement-pilote-1.0.0.xpi"}


@pytest.mark.parametrize("name,stored", [
    ("", f"{_TYPE}-1.0.0.xpi"),
    ("mon_plugin v2", "mon_plugin-v2-1.0.0.xpi"),
    ("pilote_", "pilote_-1.0.0.xpi"),
    ("v2.", "v2.-1.0.0.xpi"),
])
def test_deploy_keeps_the_path_of_valid_values(site, name, stored):
    assert site.deploy(name=name).status_code == 303
    assert _files(site.binaries) == {f"{_TYPE}/{stored}"}
    assert site.sql("SELECT s3_path FROM artifacts WHERE device_type = %s", (_TYPE,)) \
        == [(f"{site.binaries}/{_TYPE}/{stored}",)]


def test_deploy_refuses_a_type_folder_linked_outside(site):
    outside = site.root / "outside"
    outside.mkdir(exist_ok=True)
    os.symlink(outside, site.binaries / _LINK_TYPE)
    before_rows = _counts(site)
    res = site.deploy(device_type=_LINK_TYPE)
    assert res.status_code == 400, res.text
    assert os.listdir(outside) == []
    assert _counts(site) == before_rows
    os.unlink(site.binaries / _LINK_TYPE)


@pytest.mark.parametrize("fields,label", [
    ({"slug": "../escape"}, "le slug"),
    ({"slug": "it paths"}, "le slug"),
    ({"device_type": "../escape"}, "le type d'appareil"),
    ({"initial_version": "2.0.0/../../escape"}, "la version initiale"),
    ({"initial_version": "2.0.0+build.7"}, "la version initiale"),
])
def test_catalog_refuses_a_slug_type_or_version_that_is_not_a_name(site, fields, label):
    before_files, before_rows = _files(site.root), _counts(site)
    res = site.create(**fields)
    assert res.status_code == 400, res.text
    assert label in res.json()["detail"]
    assert _files(site.root) == before_files
    assert _counts(site) == before_rows


def test_catalog_keeps_the_path_of_valid_values(site):
    res = site.create()
    assert res.status_code == 303, res.text
    assert _files(site.binaries) == {f"{_CAT_TYPE}/{_SLUG}-2.0.0.xpi"}
    assert site.sql("SELECT a.s3_path FROM artifacts a JOIN plugins p ON p.id = a.plugin_id "
                    "WHERE p.slug = %s", (_SLUG,)) \
        == [(f"{site.binaries}/{_CAT_TYPE}/{_SLUG}-2.0.0.xpi",)]


def test_catalog_without_initial_version_creates_the_entry_and_no_file(site):
    res = site.create(initial_version="")
    assert res.status_code == 303, res.text
    assert site.sql("SELECT count(*) FROM plugins WHERE slug = %s", (_SLUG,)) == [(1,)]
    assert _files(site.binaries) == set()


def test_catalog_json_without_package_creates_the_entry_and_no_file(site):
    res = site.http.post("/admin/catalog", json={
        "slug": _SLUG, "name": "IT paths", "device_type": _CAT_TYPE, "initial_version": ""},
        follow_redirects=False)
    assert res.status_code == 303, res.text
    assert site.sql("SELECT count(*) FROM plugins WHERE slug = %s", (_SLUG,)) == [(1,)]
    assert _files(site.binaries) == set()


def test_catalog_refuses_a_type_folder_linked_outside(site):
    outside = site.root / "outside"
    outside.mkdir(exist_ok=True)
    os.symlink(outside, site.binaries / _LINK_TYPE)
    before_rows = _counts(site)
    res = site.create(device_type=_LINK_TYPE)
    assert res.status_code == 400, res.text
    assert os.listdir(outside) == []
    assert _counts(site) == before_rows
    os.unlink(site.binaries / _LINK_TYPE)


def test_deploy_stores_the_literal_path_when_the_binaries_folder_is_a_symlink(site, monkeypatch):
    # La base garde le chemin tel qu'on l'a configuré : l'API retire le préfixe.
    link = site.root / "binaries-link"
    os.symlink(site.binaries, link)
    monkeypatch.setenv("DM_LOCAL_BINARIES_DIR", str(link))
    try:
        res = site.deploy()
        assert res.status_code == 303, res.text
        assert _files(site.binaries) == {f"{_TYPE}/it-paths-type-1.0.0.xpi"}
        assert site.sql("SELECT s3_path FROM artifacts WHERE device_type = %s", (_TYPE,)) \
            == [(f"{link}/{_TYPE}/it-paths-type-1.0.0.xpi",)]
    finally:
        link.unlink()


def test_catalog_stores_the_literal_path_when_the_binaries_folder_is_a_symlink(site, monkeypatch):
    link = site.root / "binaries-link"
    os.symlink(site.binaries, link)
    monkeypatch.setenv("DM_LOCAL_BINARIES_DIR", str(link))
    try:
        res = site.create()
        assert res.status_code == 303, res.text
        assert _files(site.binaries) == {f"{_CAT_TYPE}/{_SLUG}-2.0.0.xpi"}
        assert site.sql("SELECT a.s3_path FROM artifacts a JOIN plugins p ON p.id = a.plugin_id "
                        "WHERE p.slug = %s", (_SLUG,)) \
            == [(f"{link}/{_CAT_TYPE}/{_SLUG}-2.0.0.xpi",)]
    finally:
        link.unlink()


def _package_linked_outside(site, folder: str, filename: str):
    outside = site.root / "outside"
    outside.mkdir(exist_ok=True)
    target = outside / "target"
    target.write_bytes(b"KEEP")
    (site.binaries / folder).mkdir(exist_ok=True)
    os.symlink(target, site.binaries / folder / filename)
    return target


def test_deploy_refuses_a_package_file_that_links_outside_the_binaries(site):
    target = _package_linked_outside(site, _TYPE, "it-paths-type-1.0.0.xpi")
    before_rows = _counts(site)
    res = site.deploy()
    assert res.status_code == 400, res.text
    assert target.read_bytes() == b"KEEP"
    assert _counts(site) == before_rows
    os.unlink(site.binaries / _TYPE / "it-paths-type-1.0.0.xpi")
    os.unlink(target)


def test_catalog_refuses_a_package_file_that_links_outside_the_binaries(site):
    target = _package_linked_outside(site, _CAT_TYPE, f"{_SLUG}-2.0.0.xpi")
    before_rows = _counts(site)
    res = site.create()
    assert res.status_code == 400, res.text
    assert target.read_bytes() == b"KEEP"
    assert _counts(site) == before_rows
    os.unlink(site.binaries / _CAT_TYPE / f"{_SLUG}-2.0.0.xpi")
    os.unlink(target)
