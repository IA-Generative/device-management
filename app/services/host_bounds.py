"""Bornes de version de l'hôte d'un artefact (Thunderbird, LibreOffice…).

Un même plugin peut servir plusieurs binaires d'un même numéro, chacun réservé à
une plage de versions du logiciel hôte : par exemple le paquet Thunderbird 31 et
le paquet Thunderbird 60 d'une même version. Un artefact porte ces bornes
(artifacts.min_host_version / max_host_version), au sens d'un intervalle
semi-ouvert [min, max[ : `min` inclus, `max` exclu, chacune facultative.

Module neutre : importable par app.main comme par app.admin.services.
"""

from __future__ import annotations

from .versions import parse_version_tuple, try_parse_version_tuple


class HostBoundsError(ValueError):
    """Bornes de version d'hôte illisibles ou incohérentes."""


def _key(value) -> tuple:
    """Clé de comparaison sans zéros finaux : « 60 », « 60.0 » et « 60.0.0 » s'égalent."""
    parts = list(parse_version_tuple(value))
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def sort_key(min_version) -> tuple:
    """Clé de tri de plages par borne basse, sans borne basse en tête."""
    return _key(min_version) if _clean(min_version) is not None else (-1,)


def _clean(value) -> str | None:
    text = str(value or "").strip()
    return text or None


def normalize(min_version, max_version) -> tuple[str | None, str | None]:
    """Bornes saisies → (min, max) nettoyées, None pour une borne absente.

    Refuse (HostBoundsError) une borne qui n'est pas faite de chiffres séparés par
    des points, et un intervalle vide (min ≥ max).
    """
    low, high = _clean(min_version), _clean(max_version)
    for label, value in (("minimale", low), ("maximale", high)):
        if value is not None and try_parse_version_tuple(value) is None:
            raise HostBoundsError(
                f"Version d'hôte {label} illisible (« {value} ») : attendu des chiffres séparés "
                "par des points, par exemple 60 ou 60.9.1.")
    if low is not None and high is not None and _key(low) >= _key(high):
        raise HostBoundsError(
            f"Version d'hôte minimale ({low}) supérieure ou égale à la maximale ({high}) : "
            "la plage [min, max[ ne contient aucune version.")
    return low, high


def admits(host_version, min_version, max_version) -> bool:
    """Le poste dont l'hôte est en `host_version` entre-t-il dans [min, max[ ?

    Version d'hôte inconnue (en-tête absent) : pas de filtrage, comme avant les
    bornes. Version illisible : comparée comme 0, donc écartée par une borne basse.
    """
    if not str(host_version or "").strip():
        return True
    host = _key(host_version)
    if _clean(min_version) is not None and host < _key(min_version):
        return False
    if _clean(max_version) is not None and host >= _key(max_version):
        return False
    return True


def overlap(min_a, max_a, min_b, max_b) -> bool:
    """Les plages [min_a, max_a[ et [min_b, max_b[ ont-elles une version en commun ?

    Une borne absente est infinie : un artefact sans bornes recouvre tout.
    """
    lows = [_key(v) for v in (min_a, min_b) if _clean(v) is not None]
    highs = [_key(v) for v in (max_a, max_b) if _clean(v) is not None]
    if not lows or not highs:
        return True
    return max(lows) < min(highs)


def variant(platform_variant, min_version, max_version) -> str:
    """Variante d'un artefact borné : celle donnée, sinon une dérivée des bornes.

    La variante entre dans la clé d'unicité de l'artefact : sans elle, le paquet
    Thunderbird 31 et le paquet Thunderbird 60 d'un même numéro seraient le même
    artefact, et le second remplacerait le premier. Dérivée : « hote-0-60 » pour
    [, 60[, « hote-60-x » pour [60, [. Sans bornes ni variante : "" (historique).
    """
    given = str(platform_variant or "").strip()
    if given:
        return given
    low, high = _clean(min_version), _clean(max_version)
    if low is None and high is None:
        return ""
    return f"hote-{low or '0'}-{high or 'x'}"


_HOST_NAMES = {
    "matisse": "Thunderbird", "pablo": "Thunderbird", "thunderbird": "Thunderbird",
    "libreoffice": "LibreOffice", "mirai-libreoffice": "LibreOffice",
    "firefox": "Firefox", "chrome": "Chrome", "edge": "Edge",
}


def host_name(device_type) -> str:
    """Nom du logiciel hôte d'un type de plugin, « hôte » à défaut."""
    return _HOST_NAMES.get(str(device_type or "").strip().lower(), "hôte")


def label(min_version, max_version, host: str = "hôte") -> str:
    """Libellé lisible de la plage, vide sans bornes : « Thunderbird < 60 »…"""
    low, high = _clean(min_version), _clean(max_version)
    if low and high:
        return f"{host} {low} à {high} (exclu)"
    if low:
        return f"{host} ≥ {low}"
    if high:
        return f"{host} < {high}"
    return ""
