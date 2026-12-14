"""Intégration (vrai Postgres) — administrer les cohortes depuis l'écran, sans SQL.

L'écran Cohortes ne savait que créer une cohorte manuelle et lui ajouter des
membres : modifier une cohorte, en retirer un membre, créer une cohorte par
motif d'adresse ou supprimer une cohorte qui a servi passaient par SQL.

Marqué `integration`. Même montage que tests/test_cohortes_pg.py.
"""
# ruff: noqa: F811 — les fixtures importées sont redéclarées en paramètres de test
from __future__ import annotations

import json
import re

import pytest

from tests.test_cohortes_pg import (  # noqa: F401 — fixtures pytest
    _ALICE,
    _UUID,
    _add_members,
    _cohort_id,
    _create_cohort,
    base,
)
from tests.test_deploy_guidance_pg import (  # noqa: F401 — fixtures pytest
    _DEVICE_TYPE,
    _SLUG,
    _db_url,
    _page,
    _wizard,
    mod,
    site,
)

pytestmark = pytest.mark.integration

_PATTERN = r".*@example\.org"


def _count(site, name: str) -> int:
    [(count,)] = site.sql("SELECT count(*) FROM cohorts WHERE name = %s", (name,))
    return count


def _audit(site, action: str, cohort_id: int) -> list:
    return [payload for (payload,) in site.sql(
        "SELECT payload FROM admin_audit_log WHERE action = %s AND resource_id = %s ORDER BY id",
        (action, str(cohort_id)))]


def _insert(site, name: str, type: str, config) -> int:
    [(cohort_id,)] = site.sql("INSERT INTO cohorts (name, description, type, config) "
                              "VALUES (%s, '', %s, %s) RETURNING id", (name, type, json.dumps(config)))
    return cohort_id


def _row(html: str, name: str) -> str:
    [row] = [r for r in re.findall(r"<tr>.*?</tr>", html, re.S) if f">{name}<" in r]
    return row


def _edit_form(html: str, cohort_id: int) -> tuple[list[str], str]:
    """Les attributs du <details> qui contient le formulaire d'édition, et ce formulaire jusqu'à </form>."""
    [(attrs, body)] = [(a, b) for a, b in re.findall(r"<details\b([^>]*)>(.*?)</details>", html, re.S)
                       if f'hx-post="/admin/cohorts/{cohort_id}"' in b]
    [form] = re.findall(rf'<form\b[^>]*hx-post="/admin/cohorts/{cohort_id}"[^>]*>(.*?)</form>', body, re.S)
    return attrs.split(), form


def _edit(site, cohort_id: int, **fields):
    _page(site, "/admin/cohorts")     # pose la session d'administration
    return site.http.post(f"/admin/cohorts/{cohort_id}", data=fields, follow_redirects=False)


def _missing_id(site) -> int:
    [(missing,)] = site.sql("SELECT COALESCE(max(id), 0) + 1000 FROM cohorts")
    return missing


def _htmx(site, path: str, data) -> object:
    _page(site, "/admin/cohorts")     # pose la session d'administration
    return site.http.post(path, data=data, headers={"HX-Request": "true"}, follow_redirects=False)


def _members_of(site, cohort_id: int) -> set:
    return set(site.sql("SELECT identifier_type, identifier_value FROM cohort_members WHERE cohort_id = %s",
                        (cohort_id,)))


def _with_members(site, name: str, members, type: str = "manual", config=None) -> int:
    cohort_id = _insert(site, name, type, config or {})
    for id_type, value in members:
        site.sql("INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value) VALUES (%s, %s, %s)",
                 (cohort_id, id_type, value))
    return cohort_id


def _post(site, path: str, data):
    _page(site, "/admin/cohorts")     # pose la session d'administration
    return site.http.post(path, data=data, follow_redirects=False)


def _detail(res, status: int) -> str:
    assert res.status_code == status, res.text
    detail = res.json()["detail"]
    assert not detail.startswith(str(status))
    return detail


def test_screen_creates_an_address_pattern_cohort(base):
    res = _create_cohort(base, "it-cohortes-motif", type="email_pattern", pattern=f"  {_PATTERN}  ")
    assert res.status_code == 303
    cohort_id = _cohort_id(base, "it-cohortes-motif")
    assert base.sql("SELECT type, config FROM cohorts WHERE id = %s", (cohort_id,)) == [
        ("email_pattern", {"pattern": _PATTERN})]
    assert [p["type"] for p in _audit(base, "cohort.create", cohort_id)] == ["email_pattern"]


@pytest.mark.parametrize("pattern, refusal", [
    ("", "saisissez"),
    ("(", "ne compile pas"),
    ("a" * 256, "255"),
])
def test_invalid_pattern_is_refused_and_nothing_is_created(base, pattern, refusal):
    res = _create_cohort(base, "it-cohortes-motif", type="email_pattern", pattern=pattern)
    assert refusal in _detail(res, 400)
    assert _count(base, "it-cohortes-motif") == 0


def test_pattern_cohort_takes_no_members(base):
    res = _create_cohort(base, "it-cohortes-motif", type="email_pattern", pattern=_PATTERN, members=_ALICE)
    assert "membre" in _detail(res, 400)
    assert _count(base, "it-cohortes-motif") == 0


def test_name_is_stripped_and_checked(base):
    assert _create_cohort(base, "  it-cohortes-nom  ").status_code == 303
    assert _count(base, "it-cohortes-nom") == 1

    assert "nom" in _detail(_create_cohort(base, "   "), 400)
    too_long = "it-cohortes-" + "x" * 89
    assert "100" in _detail(_create_cohort(base, too_long), 400)
    assert _count(base, too_long) == 0

    taken = _create_cohort(base, "it-cohortes-nom", type="email_pattern", pattern=_PATTERN)
    assert _detail(taken, 400) == "Une cohorte porte déjà ce nom : it-cohortes-nom."
    assert _count(base, "it-cohortes-nom") == 1


def test_edit_changes_name_description_and_pattern(base):
    _create_cohort(base, "it-cohortes-motif", type="email_pattern", pattern=_PATTERN)
    cohort_id = _cohort_id(base, "it-cohortes-motif")
    res = _edit(base, cohort_id, name=" it-cohortes-motif-2 ", description="Agents de l'autre site",
                pattern=r".*@autre\.org")
    assert res.status_code == 303
    assert base.sql("SELECT name, description, type, config FROM cohorts WHERE id = %s", (cohort_id,)) == [
        ("it-cohortes-motif-2", "Agents de l'autre site", "email_pattern", {"pattern": r".*@autre\.org"})]
    [payload] = _audit(base, "cohort.update", cohort_id)
    assert payload["before"]["name"] == "it-cohortes-motif"
    assert payload["before"]["config"] == {"pattern": _PATTERN}
    assert payload["after"]["config"] == {"pattern": r".*@autre\.org"}


def test_edit_keeps_the_type(base):
    _create_cohort(base, "it-cohortes-motif", type="email_pattern", pattern=_PATTERN)
    cohort_id = _cohort_id(base, "it-cohortes-motif")
    assert _edit(base, cohort_id, name="it-cohortes-motif", type="manual", pattern=_PATTERN).status_code == 303
    assert base.sql("SELECT type FROM cohorts WHERE id = %s", (cohort_id,)) == [("email_pattern",)]


def test_edit_refuses_an_invalid_pattern(base):
    _create_cohort(base, "it-cohortes-motif", type="email_pattern", pattern=_PATTERN)
    cohort_id = _cohort_id(base, "it-cohortes-motif")
    assert "ne compile pas" in _detail(_edit(base, cohort_id, name="it-cohortes-motif", pattern="("), 400)
    assert base.sql("SELECT config FROM cohorts WHERE id = %s", (cohort_id,)) == [({"pattern": _PATTERN},)]


@pytest.mark.parametrize("fields, refusal", [
    ({"name": "it-cohortes-motif", "pattern": ""}, "saisissez"),
    ({"name": "it-cohortes-motif"}, "saisissez"),
    ({"name": "it-cohortes-motif", "pattern": "a" * 256}, "255"),
])
def test_edit_refuses_an_empty_or_too_long_pattern_and_writes_nothing(base, fields, refusal):
    cohort_id = _insert(base, "it-cohortes-motif", "email_pattern", {"pattern": _PATTERN})
    assert refusal in _detail(_edit(base, cohort_id, **fields), 400)
    assert base.sql("SELECT name, config FROM cohorts WHERE id = %s", (cohort_id,)) == [
        ("it-cohortes-motif", {"pattern": _PATTERN})]
    assert _audit(base, "cohort.update", cohort_id) == []


def test_retired_cohort_is_not_editable(base):
    cohort_id = _insert(base, "it-cohortes-retiree", "percentage", {"percentage": 10})
    assert "supprime" in _detail(_edit(base, cohort_id, name="it-cohortes-autre"), 400)
    assert base.sql("SELECT name FROM cohorts WHERE id = %s", (cohort_id,)) == [("it-cohortes-retiree",)]
    assert _audit(base, "cohort.update", cohort_id) == []


@pytest.mark.parametrize("type, config", [("keycloak_group", {"group_name": "pilotes"}), ("manual", {})])
def test_only_a_pattern_cohort_has_a_pattern(base, type, config):
    cohort_id = _insert(base, "it-cohortes-sans-motif", type, config)
    assert "motif" in _detail(_edit(base, cohort_id, name="it-cohortes-sans-motif", pattern=_PATTERN), 400)
    assert _edit(base, cohort_id, name="it-cohortes-renommee", description="d").status_code == 303
    assert base.sql("SELECT name, description, config FROM cohorts WHERE id = %s", (cohort_id,)) == [
        ("it-cohortes-renommee", "d", config)]


def test_edit_refuses_a_taken_name(base):
    _create_cohort(base, "it-cohortes-a")
    _create_cohort(base, "it-cohortes-b")
    cohort_id = _cohort_id(base, "it-cohortes-b")
    assert _detail(_edit(base, cohort_id, name="it-cohortes-a"), 400) == \
        "Une cohorte porte déjà ce nom : it-cohortes-a."
    assert _count(base, "it-cohortes-b") == 1


def test_htmx_edit_answers_the_refreshed_header(base):
    cohort_id = _insert(base, "it-cohortes-motif", "email_pattern", {"pattern": _PATTERN})
    res = _htmx(base, f"/admin/cohorts/{cohort_id}",
                {"name": "it-cohortes-motif-2", "description": "", "pattern": r".*@x\.fr"})
    assert res.status_code == 200, res.text
    assert 'id="cohort-header"' in res.text and "<html" not in res.text
    assert res.text.count('class="dm-page-title"') == 1 and ">it-cohortes-motif-2</h1>" in res.text
    assert "Cohorte modifiée." in res.text and r"<code>.*@x\.fr</code>" in res.text
    assert re.search(r'id="cohort-breadcrumb" hx-swap-oob="true">[^<]*<a[^>]*>Cohortes</a> &rsaquo; '
                     r"it-cohortes-motif-2", res.text)


def test_htmx_edit_retitles_the_browser_tab_like_the_full_page(base):
    cohort_id = _insert(base, "it-cohortes-motif", "email_pattern", {"pattern": _PATTERN})
    res = _htmx(base, f"/admin/cohorts/{cohort_id}",
                {"name": "it-cohortes-motif-2", "description": "", "pattern": _PATTERN})
    [title] = re.findall(r"<title>(.*?)</title>", res.text)
    [full_page_title] = re.findall(r"<title>(.*?)</title>", _page(base, f"/admin/cohorts/{cohort_id}"))
    assert title == full_page_title
    assert "it-cohortes-motif-2" in title


def test_editing_a_missing_cohort_is_404(base):
    assert _edit(base, _missing_id(base), name="it-cohortes-x").status_code == 404


@pytest.mark.parametrize("type, reason", [("email_pattern", "motif manquant"),
                                          ("keycloak_group", "groupe manquant")])
def test_incomplete_cohort_is_marked_with_its_reason(base, type, reason):
    cohort_id = _insert(base, "it-cohortes-vide", type, {})
    for html in (_row(_page(base, "/admin/cohorts"), "it-cohortes-vide"),
                 _page(base, f"/admin/cohorts/{cohort_id}")):
        assert "incomplète" in html and reason in html


def test_completing_the_pattern_removes_the_mark(base):
    cohort_id = _insert(base, "it-cohortes-vide", "email_pattern", {})
    assert _edit(base, cohort_id, name="it-cohortes-vide", pattern=_PATTERN).status_code == 303
    assert "incomplète" not in _page(base, f"/admin/cohorts/{cohort_id}")
    assert "incomplète" not in _row(_page(base, "/admin/cohorts"), "it-cohortes-vide")


def test_incomplete_pattern_cohort_opens_its_edit_form_and_completing_it_clears_the_mark(base):
    cohort_id = _insert(base, "it-cohortes-vide", "email_pattern", {})
    attrs, form = _edit_form(_page(base, f"/admin/cohorts/{cohort_id}"), cohort_id)
    assert "open" in attrs
    assert set(re.findall(r'\sname="([^"]+)"', form)) == {"name", "description", "pattern"}

    res = _htmx(base, f"/admin/cohorts/{cohort_id}",
                {"name": "it-cohortes-vide", "description": "", "pattern": _PATTERN})
    assert res.status_code == 200, res.text
    assert "incomplète" not in _page(base, f"/admin/cohorts/{cohort_id}")


def test_manual_cohort_edit_form_has_no_pattern_field(base):
    cohort_id = _insert(base, "it-cohortes-manuelle", "manual", {})
    _, form = _edit_form(_page(base, f"/admin/cohorts/{cohort_id}"), cohort_id)
    assert set(re.findall(r'\sname="([^"]+)"', form)) == {"name", "description"}


def test_percentage_cohort_has_no_edit_form(base):
    cohort_id = _insert(base, "it-cohortes-retiree", "percentage", {"percentage": 10})
    html = _page(base, f"/admin/cohorts/{cohort_id}")
    assert f'hx-delete="/admin/cohorts/{cohort_id}"' in html
    assert re.search(rf'<form\b[^>]*hx-post="/admin/cohorts/{cohort_id}"', html) is None


def test_htmx_creation_answers_the_list_only(base):
    _page(base, "/admin/cohorts")
    res = base.http.post("/admin/cohorts", data={"name": "it-cohortes-htmx"},
                         headers={"HX-Request": "true"}, follow_redirects=False)
    assert res.status_code == 200
    assert 'id="cohort-list"' in res.text and ">it-cohortes-htmx<" in res.text
    assert "dm-page-title" not in res.text and "<html" not in res.text
    assert _create_cohort(base, "it-cohortes-sans-htmx").status_code == 303


@pytest.mark.parametrize("type, config", [("email_pattern", {"pattern": _PATTERN}),
                                          ("percentage", {"percentage": 10})])
def test_adding_members_to_a_non_manual_cohort_is_refused(base, type, config):
    cohort_id = _insert(base, "it-cohortes-non-manuelle", type, config)
    _page(base, "/admin/cohorts")
    assert "manuelle" in _detail(_add_members(base, cohort_id, _ALICE), 409)
    assert _members_of(base, cohort_id) == set()
    assert _audit(base, "cohort.add_members", cohort_id) == []


def test_adding_to_a_missing_cohort_is_404(base):
    _page(base, "/admin/cohorts")
    assert _add_members(base, _missing_id(base), _ALICE).status_code == 404


def test_htmx_add_answers_the_refreshed_members_region(base):
    _create_cohort(base, "it-cohortes-manuelle")
    cohort_id = _cohort_id(base, "it-cohortes-manuelle")
    res = _htmx(base, f"/admin/cohorts/{cohort_id}/members", {"members": _ALICE})
    assert res.status_code == 200
    assert 'id="cohort-members"' in res.text and "<html" not in res.text
    assert f"<code>{_ALICE}</code>" in res.text and "1 membre ajouté." in res.text
    textarea = re.search(r'<textarea[^>]*name="members"[^>]*>(.*?)</textarea>', res.text, re.S)
    assert textarea is not None and textarea.group(1).strip() == ""
    assert _add_members(base, cohort_id, "bob@example.org").status_code == 303


_BOB = ("email", "bob@example.org")
_IGNORED = ("client_uuid", _UUID)


def test_remove_by_address_ignores_case_and_spaces(base):
    cohort_id = _with_members(base, "it-cohortes-manuelle",
                              [("email", "Alice@Example.org"), ("email", _ALICE), _BOB, _IGNORED])
    res = _post(base, f"/admin/cohorts/{cohort_id}/members/remove",
                {"mode": "addresses", "addresses": "  ALICE@example.org \nnobody@example.org\n"})
    assert res.status_code == 303
    assert _members_of(base, cohort_id) == {_BOB, _IGNORED}
    assert _audit(base, "cohort.remove_members", cohort_id) == [{"removed": 2, "mode": "addresses"}]


def test_htmx_removal_answers_the_refreshed_region(base):
    cohort_id = _with_members(base, "it-cohortes-manuelle", [("email", _ALICE), _BOB])
    res = _htmx(base, f"/admin/cohorts/{cohort_id}/members/remove",
                {"mode": "addresses", "addresses": f"{_ALICE}\nnobody@example.org"})
    assert res.status_code == 200
    assert 'id="cohort-members"' in res.text and "<html" not in res.text
    assert "1 membre retiré." in res.text and "nobody@example.org" in res.text
    assert f"<code>{_ALICE}</code>" not in res.text and "<code>bob@example.org</code>" in res.text


def test_removal_names_every_address_not_found(base):
    cohort_id = _with_members(base, "it-cohortes-manuelle", [_BOB])
    missing = [f"absent{i}@example.org" for i in range(12)]
    res = _htmx(base, f"/admin/cohorts/{cohort_id}/members/remove",
                {"mode": "addresses", "addresses": "\n".join(missing)})
    assert res.status_code == 200
    assert "0 membre retiré." in res.text
    assert "12 adresses introuvables : " + ", ".join(missing) + "." in res.text


def test_empty_address_list_is_refused(base):
    cohort_id = _with_members(base, "it-cohortes-manuelle", [_BOB])
    assert "adresse" in _detail(_post(base, f"/admin/cohorts/{cohort_id}/members/remove",
                                      {"mode": "addresses", "addresses": " \n "}), 400)
    assert _members_of(base, cohort_id) == {_BOB}


def test_pattern_preview_lists_without_removing(base):
    cohort_id = _with_members(base, "it-cohortes-manuelle",
                              [("email", _ALICE), ("email", "anne@example.org"), _BOB, _IGNORED])
    res = _htmx(base, f"/admin/cohorts/{cohort_id}/members/preview", {"pattern": "a.*"})
    assert res.status_code == 200
    assert "2 membres" in res.text and "Retirer ces 2 membres" in res.text
    assert _ALICE in res.text and "anne@example.org" in res.text and "bob@example.org" not in res.text
    assert len(_members_of(base, cohort_id)) == 4


def test_pattern_removal_removes_what_matches_at_confirmation(base):
    cohort_id = _with_members(base, "it-cohortes-manuelle", [("email", _ALICE), _BOB, _IGNORED])
    assert _htmx(base, f"/admin/cohorts/{cohort_id}/members/preview", {"pattern": "a.*"}).status_code == 200
    base.sql("INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value) "
             "VALUES (%s, 'email', 'adele@example.org')", (cohort_id,))
    res = _post(base, f"/admin/cohorts/{cohort_id}/members/remove", {"mode": "pattern", "pattern": "A.*"})
    assert res.status_code == 303
    assert _members_of(base, cohort_id) == {_BOB, _IGNORED}
    assert _audit(base, "cohort.remove_members", cohort_id) == [{"removed": 2, "mode": "pattern"}]

    assert _post(base, f"/admin/cohorts/{cohort_id}/members/remove",
                 {"mode": "pattern", "pattern": ".*"}).status_code == 303
    assert _members_of(base, cohort_id) == {_IGNORED}


def test_preview_escapes_what_it_echoes(base):
    cohort_id = _with_members(base, "it-cohortes-manuelle", [("email", "<b>x</b>@y.fr")])
    res = _htmx(base, f"/admin/cohorts/{cohort_id}/members/preview", {"pattern": ".*<b>.*"})
    assert res.status_code == 200
    assert "&lt;b&gt;x&lt;/b&gt;@y.fr" in res.text and "<b>x</b>" not in res.text
    assert "<b>.*" not in res.text


@pytest.mark.parametrize("path", ["preview", "remove"])
@pytest.mark.parametrize("pattern, refusal", [("(", "ne compile pas"), ("", "saisissez")])
def test_invalid_pattern_is_refused_in_preview_and_removal(base, path, pattern, refusal):
    cohort_id = _with_members(base, "it-cohortes-manuelle", [_BOB])
    res = _post(base, f"/admin/cohorts/{cohort_id}/members/{path}", {"mode": "pattern", "pattern": pattern})
    assert refusal in _detail(res, 400)
    assert _members_of(base, cohort_id) == {_BOB}


def test_remove_selected_removes_exactly_the_checked_rows(base):
    other = ("client_uuid", "9a8b7c6d-5e4f-4a3b-9c2d-1e0f9a8b7c6d")
    cohort_id = _with_members(base, "it-cohortes-manuelle", [("email", _ALICE), _BOB, _IGNORED, other])
    res = _post(base, f"/admin/cohorts/{cohort_id}/members/remove-selected",
                {"selected": [f"email:{_ALICE}", f"client_uuid:{_UUID}"]})
    assert res.status_code == 303
    assert _members_of(base, cohort_id) == {_BOB, other}
    assert _audit(base, "cohort.remove_members", cohort_id) == [{"removed": 2, "mode": "selection"}]


def test_empty_selection_is_refused(base):
    cohort_id = _with_members(base, "it-cohortes-manuelle", [_BOB])
    assert "Cochez" in _detail(_post(base, f"/admin/cohorts/{cohort_id}/members/remove-selected", {}), 400)


def test_removal_works_on_a_non_manual_cohort(base):
    cohort_id = _with_members(base, "it-cohortes-motif", [("email", _ALICE)], type="email_pattern",
                              config={"pattern": _PATTERN})
    assert _post(base, f"/admin/cohorts/{cohort_id}/members/remove",
                 {"mode": "addresses", "addresses": _ALICE}).status_code == 303
    assert _members_of(base, cohort_id) == set()


def test_non_manual_cohort_offers_the_selection_and_removes_the_checked_rows(base):
    cohort_id = _with_members(base, "it-cohortes-motif", [("email", _ALICE), _IGNORED], type="email_pattern",
                              config={"pattern": _PATTERN})
    html = _page(base, f"/admin/cohorts/{cohort_id}")
    assert f'value="email:{_ALICE}"' in html and f'value="client_uuid:{_UUID}"' in html
    assert 'name="addresses"' in html and 'name="pattern"' in html

    res = _post(base, f"/admin/cohorts/{cohort_id}/members/remove-selected",
                {"selected": [f"email:{_ALICE}", f"client_uuid:{_UUID}"]})
    assert res.status_code == 303
    assert _members_of(base, cohort_id) == set()


def test_non_manual_cohort_previews_and_removes_by_pattern(base):
    cohort_id = _with_members(base, "it-cohortes-motif",
                              [("email", _ALICE), ("email", "bob@autre.example.org"), _IGNORED],
                              type="email_pattern", config={"pattern": _PATTERN})
    html = _page(base, f"/admin/cohorts/{cohort_id}")
    [preview_form] = re.findall(rf'<form\b[^>]*hx-post="/admin/cohorts/{cohort_id}/members/preview"[^>]*>(.*?)</form>',
                                html, re.S)
    assert 'name="pattern"' in preview_form

    res = _htmx(base, f"/admin/cohorts/{cohort_id}/members/preview", {"pattern": _PATTERN})
    assert res.status_code == 200, res.text
    assert _ALICE in res.text and "bob@autre.example.org" not in res.text
    assert _members_of(base, cohort_id) == {("email", _ALICE), ("email", "bob@autre.example.org"), _IGNORED}

    res = _post(base, f"/admin/cohorts/{cohort_id}/members/remove", {"mode": "pattern", "pattern": _PATTERN})
    assert res.status_code == 303
    assert _members_of(base, cohort_id) == {("email", "bob@autre.example.org"), _IGNORED}


@pytest.mark.parametrize("path, data", [("remove", {"mode": "addresses", "addresses": _ALICE}),
                                        ("preview", {"pattern": ".*"}),
                                        ("remove-selected", {"selected": [f"email:{_ALICE}"]})])
def test_removal_from_a_missing_cohort_is_404(base, path, data):
    assert _post(base, f"/admin/cohorts/{_missing_id(base)}/members/{path}", data).status_code == 404


def test_members_page_offers_the_selection_and_the_removal_zone(base):
    cohort_id = _with_members(base, "it-cohortes-manuelle", [("email", _ALICE), _IGNORED])
    html = _page(base, f"/admin/cohorts/{cohort_id}")
    assert f'value="email:{_ALICE}"' in html and f'value="client_uuid:{_UUID}"' in html
    assert 'name="addresses"' in html and 'name="pattern"' in html


@pytest.fixture
def owned(base):
    """`base`, qui efface aussi les campagnes qu'une suppression a détachées de leur cohorte."""
    def clean():
        base.sql("DELETE FROM campaigns WHERE name LIKE %s", ("it-cohortes-%",))
    clean()
    try:
        yield base
    finally:
        clean()


def _campaign(site, name: str, status: str, cohort_id: int) -> int:
    [(campaign_id,)] = site.sql("INSERT INTO campaigns (name, status, target_cohort_id) "
                                "VALUES (%s, %s, %s) RETURNING id", (name, status, cohort_id))
    return campaign_id


def _communication(site, title: str, status: str, cohort_id: int) -> int:
    [(comm_id,)] = site.sql("INSERT INTO communications (type, title, body, target_cohort_id, status) "
                            "VALUES ('announcement', %s, 'corps', %s, %s) RETURNING id", (title, cohort_id, status))
    return comm_id


def _override(site, cohort_id: int, value: bool = True, name: str = "it_cohortes_pilote") -> int:
    [(flag,)] = site.sql("INSERT INTO feature_flags (name, plugin_slug) VALUES (%s, %s) RETURNING id",
                         (name, _SLUG))
    site.sql("INSERT INTO feature_flag_overrides (feature_id, cohort_id, value) VALUES (%s, %s, %s)",
             (flag, cohort_id, value))
    return flag


def _delete(site, cohort_id: int, *, htmx: bool = False):
    _page(site, "/admin/cohorts")     # pose la session d'administration
    return site.http.delete(f"/admin/cohorts/{cohort_id}", follow_redirects=False,
                            headers={"HX-Request": "true"} if htmx else {})


def test_usage_block_lists_what_targets_the_cohort(owned):
    cohort_id = _insert(owned, "it-cohortes-manuelle", "manual", {})
    _campaign(owned, "it-cohortes-campagne", "active", cohort_id)
    _communication(owned, "it-cohortes-annonce", "draft", cohort_id)
    _override(owned, cohort_id)

    html = _page(owned, f"/admin/cohorts/{cohort_id}")
    assert "<td>active</td>" in _row(html, "it-cohortes-campagne")
    assert "<td>brouillon</td>" in _row(html, "it-cohortes-annonce")
    assert "<td>activé</td>" in _row(html, f"{_SLUG} / it_cohortes_pilote")
    assert re.search(r'hx-delete="/admin/cohorts/\d+"[^>]*data-refusal-alert', html)
    assert 'hx-confirm="Supprimer cette cohorte ? 1 surcharge de flag sera supprimée avec elle."' in html


def test_delete_confirmation_counts_every_override_and_says_each_value(owned):
    cohort_id = _insert(owned, "it-cohortes-manuelle", "manual", {})
    _override(owned, cohort_id, value=True)
    _override(owned, cohort_id, value=False, name="it_cohortes_autre")

    html = _page(owned, f"/admin/cohorts/{cohort_id}")
    assert 'hx-confirm="Supprimer cette cohorte ? 2 surcharges de flag seront supprimées avec elle."' in html
    assert "<td>activé</td>" in _row(html, f"{_SLUG} / it_cohortes_pilote")
    assert "<td>désactivé</td>" in _row(html, f"{_SLUG} / it_cohortes_autre")


def test_unused_cohort_says_nothing_targets_it(owned):
    cohort_id = _insert(owned, "it-cohortes-manuelle", "manual", {})
    html = _page(owned, f"/admin/cohorts/{cohort_id}")
    assert "Aucune campagne, communication ni surcharge de flag ne vise cette cohorte." in html
    assert 'hx-confirm="Supprimer cette cohorte ?"' in html


@pytest.mark.parametrize("status", ["draft", "active", "paused"])
@pytest.mark.parametrize("kind", ["campaign", "communication"])
def test_delete_is_refused_while_a_live_object_targets_it(owned, kind, status):
    cohort_id = _insert(owned, "it-cohortes-manuelle", "manual", {})
    (_campaign if kind == "campaign" else _communication)(owned, "it-cohortes-cible", status, cohort_id)

    detail = _detail(_delete(owned, cohort_id), 409)

    assert "« it-cohortes-cible »" in detail
    assert _count(owned, "it-cohortes-manuelle") == 1
    assert _audit(owned, "cohort.delete", cohort_id) == []


def test_delete_detaches_finished_objects_and_drops_overrides(owned):
    cohort_id = _insert(owned, "it-cohortes-manuelle", "manual", {})
    done = _campaign(owned, "it-cohortes-terminee", "completed", cohort_id)
    undone = _campaign(owned, "it-cohortes-annulee", "rolled_back", cohort_id)
    sent = _communication(owned, "it-cohortes-envoyee", "completed", cohort_id)
    old = _communication(owned, "it-cohortes-expiree", "expired", cohort_id)
    flag = _override(owned, cohort_id, value=False)

    assert _delete(owned, cohort_id).status_code == 303

    assert _count(owned, "it-cohortes-manuelle") == 0
    assert owned.sql("SELECT target_cohort_id FROM campaigns WHERE id IN (%s, %s)", (done, undone)) \
        == [(None,), (None,)]
    assert owned.sql("SELECT target_cohort_id FROM communications WHERE id IN (%s, %s)", (sent, old)) \
        == [(None,), (None,)]
    assert owned.sql("SELECT count(*) FROM feature_flag_overrides WHERE feature_id = %s", (flag,)) == [(0,)]
    assert _audit(owned, "cohort.delete", cohort_id) == [{
        "name": "it-cohortes-manuelle",
        "detached_campaigns": sorted([done, undone]),
        "detached_communications": sorted([sent, old]),
        "deleted_overrides": [{"flag_id": flag, "flag": "it_cohortes_pilote", "plugin_slug": _SLUG,
                               "value": False}],
    }]


def test_delete_of_a_missing_cohort_is_404_without_audit(owned):
    missing = _missing_id(owned)
    before = _audit(owned, "cohort.delete", missing)
    assert _delete(owned, missing).status_code == 404
    assert _audit(owned, "cohort.delete", missing) == before


def test_htmx_delete_redirects_the_browser(owned):
    cohort_id = _insert(owned, "it-cohortes-manuelle", "manual", {})
    res = _delete(owned, cohort_id, htmx=True)
    assert res.status_code == 200
    assert res.headers["HX-Redirect"] == "/admin/cohorts"
    assert _count(owned, "it-cohortes-manuelle") == 0


def _auto_names(site) -> list[str]:
    return [name for (name,) in site.sql("SELECT name FROM cohorts WHERE name LIKE %s ORDER BY id",
                                         (f"auto-{_DEVICE_TYPE}-%",))]


def test_two_wizard_deploys_to_addresses_both_succeed(site):
    _page(site, "/admin/campaigns")     # pose la session d'administration
    for _ in range(2):
        res = _wizard(site, target_mode="emails", emails=_ALICE)
        assert res.status_code == 303, res.text
    assert _auto_names(site) == [f"auto-{_DEVICE_TYPE}-3.0.0-manual", f"auto-{_DEVICE_TYPE}-3.0.0-manual-2"]


def test_two_uploads_to_addresses_both_succeed(site):
    for _ in range(2):
        res = site.upload("1.0.0", target_mode="emails", emails=_ALICE)
        assert res.status_code == 303, res.text
    assert _auto_names(site) == [f"auto-{_DEVICE_TYPE}-1.0.0-it-manual", f"auto-{_DEVICE_TYPE}-1.0.0-it-manual-2"]


def test_auto_name_fits_100_characters(site):
    import psycopg2

    from app.admin.services import cohorts as cohorts_svc
    long_base = "it-cohortes-" + "x" * 120
    conn = psycopg2.connect(site.db_url)
    try:
        with conn.cursor() as cur:
            ids = [cohorts_svc.create_auto_cohort(cur, base=long_base, description="") for _ in range(2)]
            cur.execute("SELECT name FROM cohorts WHERE id = ANY(%s) ORDER BY id", (ids,))
            names = [name for (name,) in cur.fetchall()]
    finally:
        conn.rollback()
        conn.close()
    assert names == [long_base[:100], long_base[:98] + "-2"]


def test_every_form_of_the_cohort_screens_shows_its_refusal(base):
    cohort_id = _with_members(base, "it-cohortes-manuelle", [("email", _ALICE)])
    pages = [_page(base, "/admin/cohorts"), _page(base, f"/admin/cohorts/{cohort_id}"),
             _htmx(base, f"/admin/cohorts/{cohort_id}/members/preview", {"pattern": ".*"}).text]
    forms = [form for html in pages
             for form in re.findall(r'<form\b[^>]*hx-(?:post|delete)="/admin/cohorts[^"]*"[^>]*>', html, re.S)]
    assert len(forms) == 8
    assert all("data-refusal-alert" in form for form in forms), forms


def test_no_route_estimates_a_cohort(base):
    _page(base, "/admin/cohorts")     # pose la session d'administration
    res = base.http.get("/admin/api/cohorts/estimate", params={"type": "email_pattern", "value": ".*"})
    assert res.status_code == 404


_PERCENT_HELP = ("Palier fixe : la version reste proposée à ce pourcentage des utilisateurs, sans s'élargir avec "
                 "le temps. Il ne se combine pas avec le déploiement progressif. Le tirage porte sur l'adresse : "
                 "tous les postes d'une même personne reçoivent la même réponse. Un poste sans adresse n'est servi "
                 "qu'à 100 %.")


@pytest.mark.parametrize("screen", ["/admin/deploy", "/admin/catalog/{plugin_id}"], ids=["assistant", "catalogue"])
def test_both_deploy_screens_name_the_percentage_target_alike(site, screen):
    html = _page(site, screen.format(plugin_id=site.plugin_id))

    assert "Un pourcentage d'utilisateurs" in html
    assert "<span>% des utilisateurs</span>" in html
    assert _PERCENT_HELP in html
    assert not re.search(r"(?i)(pourcentage|%) des? comptes", html)


def test_retired_percentage_cohort_points_to_a_percentage_of_users(base):
    cohort_id = _insert(base, "it-cohortes-pourcentage", "percentage", {"percentage": 10})

    assert "Pour viser un pourcentage des utilisateurs, déployez" in _page(base, f"/admin/cohorts/{cohort_id}")


def _crowd(site, count: int, name: str = "it-cohortes-manuelle") -> tuple[int, list[str]]:
    """Une cohorte manuelle de `count` adresses et d'un identifiant ignoré ; ses adresses, de la plus récente
    à la plus ancienne."""
    cohort_id = _with_members(site, name, [_IGNORED])
    site.sql("INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value, added_at) "
             "SELECT %s, 'email', 'agent' || lpad(n::text, 3, '0') || '@example.org', now() - n * interval '1 minute' "
             "FROM generate_series(1, %s) AS n", (cohort_id, count))
    return cohort_id, [f"agent{n:03d}@example.org" for n in range(1, count + 1)]


def _addresses_shown(html: str) -> list[str]:
    return re.findall(r"<td>email</td>\s*<td><code>([^<]+)</code></td>", html)


def _pages_line(html: str) -> str:
    """La ligne de pagination des membres, sans ses balises ; vide quand la page n'en a pas."""
    found = re.findall(r"<p\b[^>]*data-members-pages[^>]*>(.*?)</p>", html, re.S)
    return " ".join(re.sub(r"<[^>]+>", " ", found[0]).split()) if found else ""


def test_first_page_lists_the_100_newest_addresses_and_leads_to_the_next(base):
    cohort_id, newest_first = _crowd(base, 120)

    html = _page(base, f"/admin/cohorts/{cohort_id}")

    assert _addresses_shown(html) == newest_first[:100]
    assert _pages_line(html) == "1 à 100 sur 120 adresses Suivant"
    assert f'href="/admin/cohorts/{cohort_id}?page=2"' in html
    assert "Membres (121)" in html
    assert f"<code>{_UUID}</code>" in html


def test_ignored_identifier_leads_the_first_page_before_the_first_address(base):
    cohort_id, newest_first = _crowd(base, 120)

    html = _page(base, f"/admin/cohorts/{cohort_id}")

    assert html.index(f"<code>{_UUID}</code>") < html.index(f"<code>{newest_first[0]}</code>")


def test_next_page_continues_where_the_first_stopped(base):
    cohort_id, newest_first = _crowd(base, 120)

    html = _page(base, f"/admin/cohorts/{cohort_id}?page=2")

    assert _addresses_shown(html) == newest_first[100:]
    assert _pages_line(html) == "101 à 120 sur 120 adresses Précédent"
    assert f'href="/admin/cohorts/{cohort_id}?page=1"' in html
    assert "Membres (121)" in html
    assert _UUID not in html, "les identifiants ignorés ne figurent que sur la première page"


def test_middle_page_leads_both_ways(base):
    cohort_id, newest_first = _crowd(base, 250)

    html = _page(base, f"/admin/cohorts/{cohort_id}?page=2")

    assert _addresses_shown(html) == newest_first[100:200]
    assert _pages_line(html) == "101 à 200 sur 250 adresses Précédent Suivant"


@pytest.mark.parametrize("asked, line", [
    ("0", "1 à 100 sur 120 adresses Suivant"),
    ("-3", "1 à 100 sur 120 adresses Suivant"),
    ("abc", "1 à 100 sur 120 adresses Suivant"),
    ("", "1 à 100 sur 120 adresses Suivant"),
    ("3", "101 à 120 sur 120 adresses Précédent"),
    ("99999999999999999999", "101 à 120 sur 120 adresses Précédent"),
], ids=["zero", "negative", "letters", "empty", "past-the-last", "huge"])
def test_page_out_of_range_shows_the_nearest_one(base, asked, line):
    cohort_id, _ = _crowd(base, 120)

    assert _pages_line(_page(base, f"/admin/cohorts/{cohort_id}?page={asked}")) == line


def test_htmx_asks_a_page_and_gets_the_members_region_alone(base):
    cohort_id, newest_first = _crowd(base, 120)
    _page(base, "/admin/cohorts")     # pose la session d'administration

    res = base.http.get(f"/admin/cohorts/{cohort_id}?page=2", headers={"HX-Request": "true"})

    assert res.status_code == 200
    assert res.text.lstrip().startswith('<div id="cohort-members">')
    assert "<html" not in res.text and "Utilisée par" not in res.text
    assert _addresses_shown(res.text) == newest_first[100:]


def test_page_and_region_at_one_address_are_told_apart_for_caches(base):
    cohort_id, _ = _crowd(base, 120)
    _page(base, "/admin/cohorts")     # pose la session d'administration

    whole = base.http.get(f"/admin/cohorts/{cohort_id}?page=2")
    region = base.http.get(f"/admin/cohorts/{cohort_id}?page=2", headers={"HX-Request": "true"})

    assert "<html" in whole.text and "<html" not in region.text
    for res in (whole, region):
        assert "HX-Request" in [name.strip() for name in res.headers["vary"].split(",")]


def test_cohort_of_100_addresses_has_no_pagination(base):
    cohort_id, newest_first = _crowd(base, 100)

    html = _page(base, f"/admin/cohorts/{cohort_id}")

    assert _addresses_shown(html) == newest_first
    assert _pages_line(html) == "" and "?page=" not in html


@pytest.mark.parametrize("path, data, line", [
    ("members", {"members": "nouvelle@example.org"}, "1 à 100 sur 121 adresses Suivant"),
    ("members/remove", {"mode": "addresses", "addresses": "agent001@example.org"},
     "1 à 100 sur 119 adresses Suivant"),
    ("members/remove", {"mode": "pattern", "pattern": r"agent00\d@example\.org"},
     "1 à 100 sur 111 adresses Suivant"),
    ("members/remove-selected", {"selected": ["email:agent120@example.org"]}, "1 à 100 sur 119 adresses Suivant"),
], ids=["add", "addresses", "pattern", "selection"])
def test_every_gesture_answers_the_first_page_with_its_count_up_to_date(base, path, data, line):
    cohort_id, _ = _crowd(base, 120)

    res = _htmx(base, f"/admin/cohorts/{cohort_id}/{path}", data)

    assert res.status_code == 200, res.text
    assert _pages_line(res.text) == line


def test_refusing_a_percentage_for_an_experiment_names_it_like_the_screens(site):
    res = site.upload("1.1.0-rc.1", campaign_kind="experiment", target_mode="percent", percent="10")

    assert res.status_code == 400
    assert "ne peut pas viser un pourcentage d'utilisateurs" in res.json()["detail"]


def test_pagination_links_show_their_refusal(base):
    cohort_id, _ = _crowd(base, 120)

    assert re.search(r"<p\b[^>]*data-members-pages[^>]*data-refusal-alert", _page(base, f"/admin/cohorts/{cohort_id}"))


def _numbered(prefix: str, count: int) -> str:
    return "\n".join(f"{prefix}{n:03d}@example.org" for n in range(1, count + 1))


def test_pages_of_two_bulk_adds_show_each_address_once_newest_batch_first(base):
    _create_cohort(base, "it-cohortes-manuelle", type="manual", members=_numbered("ancien", 60))
    cohort_id = _cohort_id(base, "it-cohortes-manuelle")
    assert _add_members(base, cohort_id, _numbered("nouveau", 250)).status_code == 303

    shown = [address for html in [_page(base, f"/admin/cohorts/{cohort_id}?page={n}") for n in (1, 2, 3, 4)]
             for address in _addresses_shown(html)]

    assert shown == _numbered("nouveau", 250).split("\n") + _numbered("ancien", 60).split("\n")
