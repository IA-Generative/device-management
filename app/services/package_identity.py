"""Identité d'un paquet LibreOffice : le nom et l'identifiant de l'objet qui le sert.

Un même paquet peut être servi par deux objets du catalogue, par exemple
l'extension générale et une variante pour l'Éloignement. Servi tel quel, il
demanderait la configuration de l'objet pour lequel il a été construit, et
porterait son identifiant : LibreOffice le prendrait pour la même extension.

Règle : **un paquet qui le permet prend à l'import le nom et l'identifiant de
l'objet qui le sert.** Il le permet en déclarant ``"identity_rewritable": true``
dans son dm-manifest.json : il lit alors son identifiant dans description.xml au
lieu de l'avoir en dur dans son code. Sont réécrits :

- ``config_path`` de config.default.json : ``/config/<nom de l'objet>/…`` ;
- ``<identifier>`` de description.xml, si la fiche de l'objet en renseigne un ;
- dans les .xcu, les noms qui en dérivent (identifiant suivi d'un point :
  services, tâche de démarrage, commandes de menu, fonction Calc).

Le code n'est jamais réécrit. Un paquet qui ne le déclare pas est servi tel
quel, comme avant ; un paquet à signature embarquée qui devrait l'être est
refusé (la réécriture casserait sa signature).
"""
from __future__ import annotations

import io
import json
import re
import zipfile

from .package_bootstrap import is_signed

_LO_CONFIG = "config.default.json"
_LO_DESCRIPTION = "description.xml"
_MANIFEST_NAMES = ("dm-manifest.json", "dm_manifest.json")
_IDENTIFIER_RE = re.compile(r"(<identifier\s+value=\")([^\"]+)(\")")
_CONFIG_PATH_RE = re.compile(r"^(/config/)([^/?#]+)(/.*)$")
# Identifiant d'extension LibreOffice (domaine inversé) et nom d'objet du catalogue.
_OXT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


class IdentityRefused(ValueError):
    """Paquet qui devrait prendre l'identité de l'objet, mais ne peut pas être réécrit."""


def _read(zf: zipfile.ZipFile, name: str) -> str:
    return zf.read(name).decode("utf-8-sig", errors="replace")


def _rewritable(zf: zipfile.ZipFile) -> bool:
    for name in zf.namelist():
        if name.rsplit("/", 1)[-1].lower() in _MANIFEST_NAMES:
            try:
                return json.loads(_read(zf, name)).get("identity_rewritable") is True
            except (ValueError, AttributeError):
                return False
    return False


def _config_slug(config: dict) -> str:
    match = _CONFIG_PATH_RE.match(str(config.get("config_path") or ""))
    return match.group(2) if match else ""


def adapt(data: bytes, *, slug: str = "", extension_id: str = "") -> tuple[bytes, dict]:
    """Paquet portant le nom `slug` et l'identifiant `extension_id`, et relevé de ce qui a changé.

    Relevé : ``{"identity": {...} | None, "changed_files": [...], "notes": [...]}``.
    Lève ``IdentityRefused`` pour un paquet signé qui devrait être réécrit.
    """
    info: dict = {"identity": None, "changed_files": [], "notes": []}
    src = zipfile.ZipFile(io.BytesIO(data))
    names = set(src.namelist())
    if _LO_DESCRIPTION not in names or _LO_CONFIG not in names:
        return data, info
    try:
        config = json.loads(_read(src, _LO_CONFIG))
    except ValueError:
        return data, info
    if not isinstance(config, dict):
        return data, info
    description = _read(src, _LO_DESCRIPTION)
    id_match = _IDENTIFIER_RE.search(description)
    old_id = id_match.group(2) if id_match else ""
    old_slug = _config_slug(config)

    new_slug = slug if slug and old_slug and slug != old_slug and _SLUG_RE.match(slug) else ""
    new_id = (extension_id if extension_id and old_id and extension_id != old_id
              and _OXT_ID_RE.match(extension_id) else "")
    if not new_slug and not new_id:
        return data, info
    if not _rewritable(src):
        if new_slug:
            info["notes"].append(
                f"Ce paquet a été construit pour l'objet « {old_slug} » et ne sait pas en changer : "
                f"servi tel quel, il demandera la configuration de « {old_slug} », pas celle de "
                f"« {slug} ».")
        return data, info
    if is_signed(data, src.namelist()):
        raise IdentityRefused(
            "Ce paquet est signé et doit prendre le nom et l'identifiant de cet objet : le réécrire "
            "casserait sa signature. Reconstruisez-le pour cet objet.")

    replacements: dict[str, bytes] = {}
    if new_slug:
        config["config_path"] = _CONFIG_PATH_RE.sub(
            lambda m: m.group(1) + new_slug + m.group(3), config["config_path"])
        indent = 2 if '\n  "' in _read(src, _LO_CONFIG) else 4
        replacements[_LO_CONFIG] = (json.dumps(config, indent=indent, ensure_ascii=False) + "\n").encode()
    if new_id:
        replacements[_LO_DESCRIPTION] = _IDENTIFIER_RE.sub(
            lambda m: m.group(1) + new_id + m.group(3), description, count=1).encode()
        derived = re.compile(r"(?<![A-Za-z0-9_.-])" + re.escape(old_id) + r"(?=\.)")
        for name in sorted(names):
            if name.lower().endswith(".xcu"):
                text = _read(src, name)
                rewritten = derived.sub(new_id, text)
                if rewritten != text:
                    replacements[name] = rewritten.encode()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            # Lecture par l'entrée : la date et les attributs d'origine sont gardés,
            # réimporter le même paquet redonne les mêmes octets.
            dst.writestr(item, replacements.get(item.filename) or src.read(item))
    info["identity"] = {"slug": [old_slug, new_slug or old_slug],
                        "extension_id": [old_id, new_id or old_id]}
    info["changed_files"] = sorted(replacements)
    changes = []
    if new_slug:
        changes.append(f"configuration demandée à « {new_slug} » (et non « {old_slug} »)")
    if new_id:
        changes.append(f"identifiant {new_id} (et non {old_id})")
    info["notes"].append("Paquet servi sous l'identité de cet objet : " + ", ".join(changes) + ".")
    return buf.getvalue(), info
