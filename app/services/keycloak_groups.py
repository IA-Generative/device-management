"""Lecture des groupes Keycloak et de leurs membres, par un compte de service.

Sert les cohortes qui suivent des groupes Keycloak (issue #181) : la liste des
groupes du realm pour l'écran Cohortes, et les adresses des membres d'un groupe
pour la synchronisation. Seul le processus d'administration l'appelle : `/config`
lit la liste rangée en base et n'interroge jamais Keycloak.

Le compte de service est un client Keycloak dédié (`client_credentials`) qui
porte les rôles `query-groups` et `view-users` de `realm-management` et, sur un
Keycloak récent (constaté en 26.8), la portée de client `kc-admin-api` : elle
ajoute au jeton le destinataire que l'API d'administration exige.

La forme des sous-groupes a changé à la version 23 de Keycloak : avant, un
groupe porte tout son arbre dans `subGroups` ; depuis, `subGroups` est vide,
`subGroupCount` dit combien il en a et `/children` les liste par pages. Les deux
sont lues.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from . import relay_probe
from .cohort_rules import normalize_address

logger = logging.getLogger(__name__)

# Au-delà, la liste que l'écran propose est tronquée : un realm de milliers de
# groupes ne doit pas figer le formulaire.
MAX_GROUPS = 2000
PAGE = 100
ADDRESS_MAX_LENGTH = 255

_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
# Un jeton est rendu un peu avant son échéance, pour ne pas partir périmé.
_EXPIRY_MARGIN_SECONDS = 30

_transport = None
_token: tuple[float, str] | None = None
_token_lock = threading.Lock()


class Unavailable(Exception):
    """Keycloak ne répond pas, ou refuse. Le message s'affiche tel quel et ne cite aucun secret."""


class GroupNotFound(Exception):
    """Keycloak répond que ce groupe n'existe pas."""


@dataclass(frozen=True)
class Group:
    id: str
    path: str
    depth: int


def _settings() -> tuple[str, str, str]:
    from ..settings import settings
    return (str(settings.keycloak_groups_client_id or "").strip(),
            str(settings.keycloak_groups_client_secret or "").strip(),
            str(settings.keycloak_groups_realm_url or "").strip().rstrip("/"))


def configured() -> bool:
    """Le compte de service est-il renseigné sur ce déploiement ?"""
    return all(_settings())


def set_transport_for_tests(transport) -> None:
    global _transport, _token
    _transport = transport
    with _token_lock:
        _token = None


def _unavailable(message: str) -> Unavailable:
    # Le message seul : la réponse d'un serveur de jetons peut citer le client ou le secret.
    logger.warning("keycloak groups: %s", message)
    return Unavailable(message)


def _send(client: httpx.Client, method: str, url: str, **kwargs) -> httpx.Response:
    try:
        return client.request(method, url, **kwargs)
    except httpx.TimeoutException as exc:
        raise _unavailable("Keycloak ne répond pas (délai dépassé).") from exc
    except httpx.HTTPError as exc:
        raise _unavailable("Keycloak est injoignable.") from exc


def _json(resp: httpx.Response, expected: type):
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, expected):
        raise _unavailable(f"Réponse inattendue de Keycloak ({resp.status_code}).")
    return body


def _service_token(client: httpx.Client) -> str:
    global _token
    with _token_lock:
        if _token and _token[0] > time.monotonic():
            return _token[1]
        client_id, secret, realm_url = _settings()
        resp = _send(client, "POST", f"{realm_url}/protocol/openid-connect/token",
                     data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret},
                     headers={"Accept": "application/json"})
        if resp.status_code != 200:
            raise _unavailable(f"Keycloak a refusé le compte de service ({resp.status_code}).")
        body = _json(resp, dict)
        token = body.get("access_token")
        if not isinstance(token, str) or not token:
            raise _unavailable(f"Réponse inattendue de Keycloak ({resp.status_code}).")
        try:
            lifetime = int(body.get("expires_in") or 0)
        except (TypeError, ValueError):
            lifetime = 0
        _token = (time.monotonic() + max(0, lifetime - _EXPIRY_MARGIN_SECONDS), token)
        return token


class _Session:
    """Les appels d'une lecture : un client, un jeton, la base de l'API d'administration."""

    def __init__(self) -> None:
        if not configured():
            raise _unavailable("Le compte de service Keycloak n'est pas configuré.")
        realm_url = _settings()[2]
        self._base = realm_url.replace("/realms/", "/admin/realms/", 1)
        self._client = httpx.Client(timeout=_TIMEOUT, follow_redirects=False,
                                    verify=relay_probe.tls_verify(), transport=_transport)

    def __enter__(self) -> _Session:
        return self

    def __exit__(self, *_exc) -> None:
        self._client.close()

    def get(self, path: str, expected: type, **params):
        global _token
        token = _service_token(self._client)
        resp = _send(self._client, "GET", self._base + path, params=params,
                     headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        if resp.status_code == 401:
            with _token_lock:
                _token = None
            # Jeton délivré puis refusé : pas le secret, mais ce que le jeton porte
            # (sur un Keycloak récent, la portée de client kc-admin-api).
            raise _unavailable("Keycloak a refusé le jeton du compte de service (401).")
        if resp.status_code == 403:
            raise _unavailable("Le compte de service n'a pas les droits de lecture (403).")
        if resp.status_code == 404:
            raise GroupNotFound(path)
        if resp.status_code != 200:
            raise _unavailable(f"Réponse inattendue de Keycloak ({resp.status_code}).")
        return _json(resp, expected)

    def check_realm_answers(self) -> None:
        """Après un 404 sur un groupe : lève Unavailable si le realm lui-même ne répond plus.

        Une route coupée ou un proxy rendent aussi 404 ; pris pour une
        disparition, il viderait la cohorte au lieu de garder sa liste.
        """
        try:
            self.get("/groups", list, first=0, max=1)
        except GroupNotFound as exc:
            raise _unavailable("Réponse inattendue de Keycloak (404).") from exc

    def pages(self, path: str, **params):
        first = 0
        while True:
            page = self.get(path, list, first=first, max=PAGE, **params)
            yield from (item for item in page if isinstance(item, dict))
            if len(page) < PAGE:
                return
            first += PAGE

    def children(self, node: dict) -> list[dict]:
        embedded = node.get("subGroups")
        if isinstance(embedded, list) and embedded:
            return [_checked(child) for child in embedded]
        try:
            count = int(node.get("subGroupCount") or 0)
        except (TypeError, ValueError):
            count = 0
        if count <= 0:
            return []
        return [_checked(child) for child in self.pages(f"/groups/{quote(node['id'], safe='')}/children")]


def _checked(node) -> dict:
    """Un groupe tel que Keycloak le rend porte un identifiant ; sinon ce n'est pas la réponse attendue."""
    if not isinstance(node, dict) or not isinstance(node.get("id"), str) or not node["id"]:
        raise _unavailable("Réponse inattendue de Keycloak (200).")
    return node


def _as_group(node: dict, depth: int | None = None) -> Group:
    path = str(node.get("path") or "")
    return Group(id=node["id"], path=path,
                 depth=max(0, path.count("/") - 1) if depth is None else depth)


def list_groups() -> tuple[list[Group], bool]:
    """Les groupes du realm dans l'ordre de l'arbre, et si la liste a été tronquée."""
    groups: list[Group] = []

    def walk(session: _Session, nodes, depth: int) -> bool:
        for node in nodes:
            if len(groups) >= MAX_GROUPS:
                return True
            groups.append(_as_group(_checked(node), depth))
            if walk(session, session.children(node), depth + 1):
                return True
        return False

    with _Session() as session:
        try:
            truncated = walk(session, session.pages("/groups"), 0)
        except GroupNotFound as exc:
            # Pas un groupe disparu : le realm ou l'API elle-même est introuvable.
            raise _unavailable("Réponse inattendue de Keycloak (404).") from exc
    return groups, truncated


def find_group(*, group_id: str | None, path: str) -> Group:
    """Le groupe tel que Keycloak le connaît : par son identifiant s'il est donné, sinon par son chemin."""
    with _Session() as session:
        try:
            if group_id:
                node = session.get(f"/groups/{quote(str(group_id), safe='')}", dict)
            else:
                node = session.get(f"/group-by-path/{quote(str(path).strip('/'), safe='/')}", dict)
        except GroupNotFound:
            session.check_realm_answers()
            raise
    return _as_group(_checked(node))


def _address(user: dict) -> str | None:
    if user.get("enabled") is not True:
        return None
    address = normalize_address(user.get("email"))
    if "@" not in address or len(address) > ADDRESS_MAX_LENGTH or any(c.isspace() for c in address):
        return None
    return address


def member_addresses(group_id: str, *, include_subgroups: bool) -> set[str]:
    """Adresses des comptes actifs membres du groupe ; avec l'option, de ses sous-groupes à toute profondeur."""
    addresses: set[str] = set()

    def collect(session: _Session, node: dict) -> None:
        members = session.pages(f"/groups/{quote(node['id'], safe='')}/members", briefRepresentation="true")
        addresses.update(filter(None, map(_address, members)))
        if include_subgroups:
            for child in session.children(node):
                collect(session, child)

    with _Session() as session:
        collect(session, _checked(session.get(f"/groups/{quote(str(group_id), safe='')}", dict)))
    return addresses
