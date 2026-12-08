"""La fiche d'un poste, sur une vraie base : ses cohortes et les flags que /config lui sert.

L'onglet des flags listait toutes les surcharges de toutes les cohortes, que
le poste en soit membre ou non. Il montre maintenant, par installation, les
cohortes dont le poste est membre et, pour chaque flag, la valeur que /config
lui sert et d'où elle vient, par les mêmes règles que /config.
"""
# ruff: noqa: F811 — les fixtures importées sont redéclarées en paramètres de test
from __future__ import annotations

import json
import re
import uuid

import pytest

from tests.test_cohortes_pg import _ALICE, base  # noqa: F401 — fixtures pytest
from tests.test_deploy_guidance_pg import (  # noqa: F401 — fixtures pytest
    _SLUG,
    _db_url,
    _page,
    mod,
    site,
)

pytestmark = pytest.mark.integration

_OTHER_SLUG = _SLUG + "-fiche"


@pytest.fixture
def device(base):
    """Un identifiant de poste, dont la trace est effacée après le test."""
    client_uuid = str(uuid.uuid4())
    try:
        yield client_uuid
    finally:
        base.sql("DELETE FROM device_connections WHERE client_uuid = %s", (client_uuid,))
        base.sql("DELETE FROM plugins WHERE slug = %s", (_OTHER_SLUG,))


def _connect(site, client_uuid: str, email: str = _ALICE) -> None:
    site.sql("INSERT INTO device_connections (email, client_uuid, action, encryption_key_fingerprint) "
             "VALUES (%s, %s, 'CONFIG_GET', 'it-fiche')", (email, client_uuid))


def _features(site, client_uuid: str, email: str = "", plugin_version: str = "1.0.0") -> dict:
    headers = {"X-Plugin-Version": plugin_version, "X-Platform-Type": "thunderbird",
               "X-Platform-Version": "140.0", "X-Client-UUID": client_uuid}
    if email:
        headers["X-User-Email"] = email
    res = site.http.get(f"/config/{_SLUG}/config.json", headers=headers)
    assert res.status_code == 200, res.text
    return res.json()["features"]


def _template(site, toggles: dict) -> None:
    site.sql("UPDATE plugins SET config_template = %s WHERE id = %s",
             (json.dumps({"default": {"featureToggles": toggles}}), site.plugin_id))


def _flag(site, name: str, default_value=None) -> int:
    [(flag_id,)] = site.sql("INSERT INTO feature_flags (name, plugin_slug, default_value) VALUES (%s, %s, %s) "
                            "RETURNING id", (name, _SLUG, default_value))
    return flag_id


def _override(site, flag_id: int, cohort_id: int, value: bool, min_version=None) -> None:
    site.sql("INSERT INTO feature_flag_overrides (feature_id, cohort_id, value, min_plugin_version) "
             "VALUES (%s, %s, %s, %s)", (flag_id, cohort_id, value, min_version))


def _manual(site, name: str, addresses=()) -> int:
    [(cohort_id,)] = site.sql("INSERT INTO cohorts (name, type, config) VALUES (%s, 'manual', '{}') RETURNING id",
                              (name,))
    for address in addresses:
        site.sql("INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value) "
                 "VALUES (%s, 'email', %s)", (cohort_id, address))
    return cohort_id


def _pattern(site, name: str, pattern: str) -> int:
    [(cohort_id,)] = site.sql("INSERT INTO cohorts (name, type, config) VALUES (%s, 'email_pattern', %s) "
                              "RETURNING id", (name, json.dumps({"pattern": pattern})))
    return cohort_id


def _blocks(html: str) -> dict:
    """{slug: html du bloc} : un bloc par installation."""
    return dict(re.findall(r'<section[^>]*data-installation="([^"]+)"[^>]*>(.*?)</section>', html, re.S))


def _flag_rows(block: str) -> dict:
    """{flag: [nom, valeur servie, source, écarté]} tels que la fiche les affiche."""
    rows = {}
    for name, row in re.findall(r'<tr data-flag="([^"]+)">(.*?)</tr>', block, re.S):
        rows[name] = [" ".join(re.sub(r"<[^>]+>", "", cell).split())
                      for cell in re.findall(r"<td>(.*?)</td>", row, re.S)]
    return rows


def _served(rows: dict) -> dict:
    return {name: cells[1] == "ON" for name, cells in rows.items() if cells[1] in ("ON", "OFF")}


def test_device_page_shows_its_cohorts_and_the_flags_config_serves(base, device):
    _template(base, {"a": True, "b": False})
    _flag(base, "b", default_value=True)
    flag_c = _flag(base, "c")
    member = _manual(base, "it-cohortes-pilotes", [_ALICE])
    other = _manual(base, "it-cohortes-autres", ["bob@example.org"])
    _override(base, flag_c, member, True)
    _override(base, flag_c, other, False)
    _connect(base, device)
    features = _features(base, device, email=_ALICE)

    block = _blocks(_page(base, f"/admin/devices/{device}"))[_SLUG]
    rows = _flag_rows(block)

    assert _served(rows) == features
    assert features["a"] is True and features["b"] is True and features["c"] is True
    assert re.fullmatch(r"gabarit, profil \w+", rows["a"][2])
    assert rows["b"][2] == "forcé par l'admin"
    assert rows["c"][2] == "surcharge de la cohorte it-cohortes-pilotes"
    assert f'href="/admin/cohorts/{member}"' in block
    assert f'/admin/cohorts/{other}"' not in block and "it-cohortes-autres" not in block
    assert _ALICE in block


def test_gated_override_is_shown_set_aside(base, device):
    flag_d = _flag(base, "d")
    member = _manual(base, "it-cohortes-pilotes", [_ALICE])
    _override(base, flag_d, member, True, min_version="9.0")
    _connect(base, device)
    features = _features(base, device, email=_ALICE, plugin_version="1.0.0")

    rows = _flag_rows(_blocks(_page(base, f"/admin/devices/{device}"))[_SLUG])

    assert "d" not in features
    assert rows["d"][1] == "non servi"
    assert rows["d"][3] == "surcharge de « it-cohortes-pilotes » écartée : version minimale 9.0"


def test_device_with_two_plugins_gets_two_blocks(base, device):
    [(other_plugin,)] = base.sql("INSERT INTO plugins (slug, name, device_type, status) "
                                 "VALUES (%s, 'IT fiche', %s, 'active') RETURNING id", (_OTHER_SLUG, _OTHER_SLUG))
    base.sql("INSERT INTO plugin_installations (plugin_id, client_uuid, email, installed_version) "
             "VALUES (%s, %s, %s, '2.0.0')", (other_plugin, device, _ALICE))
    _connect(base, device)
    _features(base, device, email=_ALICE)

    blocks = _blocks(_page(base, f"/admin/devices/{device}"))

    assert sorted(blocks) == sorted([_SLUG, _OTHER_SLUG])
    assert "2.0.0" in blocks[_OTHER_SLUG] and "1.0.0" in blocks[_SLUG]


def test_device_without_address_belongs_to_no_cohort(base, device):
    member = _manual(base, "it-cohortes-pilotes", [_ALICE])
    _connect(base, device, email="")
    _features(base, device)

    block = _blocks(_page(base, f"/admin/devices/{device}"))[_SLUG]

    assert "aucune adresse" in block
    assert f'href="/admin/cohorts/{member}"' not in block
    assert "Aucune cohorte" in block


def test_pattern_cohort_and_mixed_case_member_cohort_are_linked_and_served(base, device):
    flag_c = _flag(base, "c")
    flag_d = _flag(base, "d")
    by_pattern = _pattern(base, "it-cohortes-motif", r".*@example\.org")
    by_member = _manual(base, "it-cohortes-pilotes", ["Alice@Example.org"])
    _override(base, flag_c, by_pattern, True)
    _override(base, flag_d, by_member, True)
    _connect(base, device)
    features = _features(base, device, email=_ALICE)

    block = _blocks(_page(base, f"/admin/devices/{device}"))[_SLUG]

    assert f'href="/admin/cohorts/{by_pattern}"' in block
    assert f'href="/admin/cohorts/{by_member}"' in block
    assert _served(_flag_rows(block)) == features
    assert features["c"] is True and features["d"] is True


def test_each_installation_block_is_decided_by_its_own_address(base, device):
    [(other_plugin,)] = base.sql("INSERT INTO plugins (slug, name, device_type, status) "
                                 "VALUES (%s, 'IT fiche', %s, 'active') RETURNING id", (_OTHER_SLUG, _OTHER_SLUG))
    base.sql("INSERT INTO plugin_installations (plugin_id, client_uuid, email, installed_version) "
             "VALUES (%s, %s, %s, '2.0.0')", (other_plugin, device, "bob@example.org"))
    member = _manual(base, "it-cohortes-pilotes", [_ALICE])
    _connect(base, device)
    _features(base, device, email=_ALICE)

    blocks = _blocks(_page(base, f"/admin/devices/{device}"))

    assert _ALICE in blocks[_SLUG] and f'href="/admin/cohorts/{member}"' in blocks[_SLUG]
    assert "bob@example.org" in blocks[_OTHER_SLUG]
    assert f'href="/admin/cohorts/{member}"' not in blocks[_OTHER_SLUG]
