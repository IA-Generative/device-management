"""Bornes de version de l'hôte d'un artefact : règles pures (app.services.host_bounds).

Un plugin sert le paquet Thunderbird 31 et le paquet Thunderbird 60 d'un même
numéro : chacun borné, [, 60[ et [60, [. Ces règles décident qui reçoit quoi.
"""
from __future__ import annotations

import pytest

from app.services import host_bounds


@pytest.mark.parametrize(("host", "low", "high", "expected"), [
    ("31.8.0", None, "60", True),
    ("60.9.1", None, "60", False),
    ("60.9.1", "60", None, True),
    ("31.8.0", "60", None, False),
    ("45.0", None, "32", False),
    ("45.0", "60", None, False),
    # Borne exacte : min incluse, max exclue, quel que soit le nombre de zéros.
    ("60", "60.0.0", None, True),
    ("60.0", None, "60", False),
    ("60", None, "60.0", False),
    # Hôte inconnu (en-tête absent) : pas de filtrage, comme avant.
    ("", None, "60", True),
    (None, "60", None, True),
    # Sans bornes : tout passe.
    ("31.8.0", None, None, True),
])
def test_admits(host, low, high, expected):
    assert host_bounds.admits(host, low, high) is expected


@pytest.mark.parametrize(("a", "b", "expected"), [
    ((None, "60"), ("60", None), False),
    ((None, "60"), ("59", None), True),
    ((None, "32"), ("60", None), False),
    (("60", "78"), ("78", None), False),
    (("60", "78"), ("70", "90"), True),
    ((None, None), ("60", None), True),
    ((None, None), (None, None), True),
    (("60.0", None), (None, "60"), False),
])
def test_overlap_is_symmetric(a, b, expected):
    assert host_bounds.overlap(*a, *b) is expected
    assert host_bounds.overlap(*b, *a) is expected


def test_normalize_cleans_and_keeps_absent_bounds_absent():
    assert host_bounds.normalize("", "  ") == (None, None)
    assert host_bounds.normalize(" 60 ", None) == ("60", None)
    assert host_bounds.normalize(None, "60.9.1") == (None, "60.9.1")


@pytest.mark.parametrize(("low", "high", "fragment"), [
    ("60.*", None, "minimale illisible"),
    (None, "soixante", "maximale illisible"),
    ("60", "60.0", "ne contient aucune version"),
    ("78", "60", "ne contient aucune version"),
])
def test_normalize_refuses_unreadable_or_empty_ranges(low, high, fragment):
    with pytest.raises(host_bounds.HostBoundsError, match=fragment):
        host_bounds.normalize(low, high)


def test_variant_given_wins_otherwise_derived_from_bounds():
    assert host_bounds.variant("tb31", None, "60") == "tb31"
    assert host_bounds.variant("", None, "60") == "hote-0-60"
    assert host_bounds.variant("", "60", None) == "hote-60-x"
    assert host_bounds.variant("", "60", "78") == "hote-60-78"
    # Sans bornes ni variante : la variante historique, vide.
    assert host_bounds.variant("", None, None) == ""


def test_labels_name_the_host():
    assert host_bounds.host_name("matisse") == "Thunderbird"
    assert host_bounds.host_name("pablo") == "Thunderbird"
    assert host_bounds.host_name("inconnu") == "hôte"
    assert host_bounds.label(None, "60", "Thunderbird") == "Thunderbird < 60"
    assert host_bounds.label("60", None, "Thunderbird") == "Thunderbird ≥ 60"
    assert host_bounds.label("60", "78", "Thunderbird") == "Thunderbird 60 à 78 (exclu)"
    assert host_bounds.label(None, None) == ""


def test_sort_key_puts_the_open_low_range_first():
    keys = sorted([("60", 2), (None, 1), ("78", 3)], key=lambda r: host_bounds.sort_key(r[0]))
    assert [k[1] for k in keys] == [1, 2, 3]
