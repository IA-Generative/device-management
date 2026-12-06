"""Variantes d'une extension de navigateur : un .crx et un .xpi sous un même numéro.

Une extension de navigateur se livre en deux binaires d'une même version : le .crx
pour Chrome et Edge, le .xpi pour Firefox. Chacun est un artefact de variante
« <moteur>-<cible> » (chromium-int, gecko-int) : /updates/{slug}/{cible}.xml sert la
variante chromium de la version générale, /updates/{slug}/{cible}.json la variante
gecko.

Module neutre : importable par app.main comme par app.admin.
"""

from __future__ import annotations

BROWSER_DEVICE_TYPES = ("chrome", "edge", "firefox")
ENGINES = {"chromium": "Chrome et Edge", "gecko": "Firefox"}


def is_browser(device_type) -> bool:
    return str(device_type or "").strip().lower() in BROWSER_DEVICE_TYPES


def split(variant) -> tuple[str, str] | None:
    """(moteur, cible) d'une variante de navigateur, None pour toute autre variante."""
    engine, _, target = str(variant or "").strip().partition("-")
    if engine in ENGINES and target:
        return engine, target
    return None


def label(variant, with_target: bool = True) -> str:
    """« Chrome et Edge, cible int » pour chromium-int ; "" pour une autre variante."""
    parts = split(variant)
    if not parts:
        return ""
    return f"{ENGINES[parts[0]]}, cible {parts[1]}" if with_target else ENGINES[parts[0]]


def missing(variants) -> list[str]:
    """Ce qui manque à une version pour servir les deux moteurs, cible par cible.

    Une phrase par manque : « Firefox, cible int ». Sans aucune variante de
    navigateur : une seule phrase, aucune adresse de mise à jour n'est servie.
    """
    targets: dict[str, set[str]] = {}
    for variant in variants:
        parts = split(variant)
        if parts:
            targets.setdefault(parts[1], set()).add(parts[0])
    if not targets:
        return ["aucun binaire rangé sous Chrome et Edge ou sous Firefox"]
    return [f"{ENGINES[engine]}, cible {target}"
            for target, engines in sorted(targets.items())
            for engine in ENGINES if engine not in engines]


def known_targets(variants) -> list[str]:
    """Cibles déjà employées par les variantes d'un objet, triées, sans doublon."""
    return sorted({parts[1] for parts in map(split, variants) if parts})
