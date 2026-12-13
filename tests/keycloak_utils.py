"""Faux Keycloak pour les tests : jeton de service, groupes, sous-groupes, membres.

Sert l'API d'administration sous ses deux formes : avant la version 23 la liste
des groupes porte tout l'arbre dans `subGroups` ; depuis, `subGroups` est vide,
`subGroupCount` donne le nombre d'enfants et `/children` les liste par pages.
"""
from __future__ import annotations

import json
from urllib.parse import parse_qs, unquote

import httpx

REALM_URL = "http://keycloak.test/realms/banc"
CLIENT_ID = "dm-groupes"
CLIENT_SECRET = "secret-du-compte-de-service"  # noqa: S105 — valeur de test
_ADMIN = "/admin/realms/banc"


def group_id(path: str) -> str:
    return "g" + path.replace("/", "-")


def set_setting(monkeypatch, name: str, value: str) -> None:
    # D'autres tests rechargent app.settings : l'objet se prend au moment de s'en servir.
    from app.settings import settings
    monkeypatch.setattr(settings, name, value)


class FakeKeycloak:
    """`tree` : {nom: {"members": [adresse ou dict utilisateur], "children": {...}}}."""

    def __init__(self, tree: dict, *, legacy: bool = False):
        self.legacy = legacy
        self.requests: list[httpx.Request] = []
        self.token_requests = 0
        self.token_status = 200
        self.failures: dict[str, object] = {}
        self._tokens: set[str] = set()
        self.groups: dict[str, dict] = {}
        self.top: list[str] = []
        self.set_tree(tree)

    def set_tree(self, tree: dict) -> None:
        self.groups, self.top = {}, []
        self._index(tree, "", self.top)

    def _index(self, tree: dict, parent_path: str, siblings: list) -> None:
        for name, node in tree.items():
            path = f"{parent_path}/{name}"
            gid = group_id(path)
            children: list[str] = []
            self.groups[gid] = {"id": gid, "name": name, "path": path, "children": children,
                                "members": [self._user(m) for m in node.get("members", [])]}
            siblings.append(gid)
            self._index(node.get("children", {}), path, children)

    @staticmethod
    def _user(member) -> dict:
        if isinstance(member, dict):
            return member
        return {"id": f"u-{member}", "username": member, "email": member, "enabled": True}

    def fail(self, fragment: str, how) -> None:
        """`how` : un statut HTTP, une exception à lever, ou (statut, corps brut)."""
        self.failures[fragment] = how

    def revoke_tokens(self) -> None:
        self._tokens.clear()

    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]

    def install(self, monkeypatch) -> FakeKeycloak:
        from app.services import keycloak_groups
        set_setting(monkeypatch, "keycloak_groups_client_id", CLIENT_ID)
        set_setting(monkeypatch, "keycloak_groups_client_secret", CLIENT_SECRET)
        set_setting(monkeypatch, "keycloak_groups_realm_url", REALM_URL)
        keycloak_groups.set_transport_for_tests(httpx.MockTransport(self.handler))
        return self

    def _representation(self, gid: str) -> dict:
        group = self.groups[gid]
        rep = {"id": gid, "name": group["name"], "path": group["path"]}
        if self.legacy:
            rep["subGroups"] = [self._representation(child) for child in group["children"]]
        else:
            rep["subGroups"] = []
            rep["subGroupCount"] = len(group["children"])
        return rep

    @staticmethod
    def _page(items: list, request: httpx.Request, default_max: int) -> list:
        query = parse_qs(request.url.query.decode())
        first = int(query.get("first", ["0"])[0])
        size = int(query.get("max", [str(default_max)])[0])
        return items[first:first + size]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = unquote(request.url.path)
        for fragment, how in self.failures.items():
            if fragment in path:
                if isinstance(how, Exception):
                    raise how
                if isinstance(how, tuple):
                    return httpx.Response(how[0], text=how[1])
                return httpx.Response(how, json={"error": "panne simulée"})
        if path.endswith("/protocol/openid-connect/token"):
            self.token_requests += 1
            form = parse_qs(request.content.decode())
            good = (form.get("grant_type") == ["client_credentials"] and form.get("client_id") == [CLIENT_ID]
                    and form.get("client_secret") == [CLIENT_SECRET])
            if self.token_status != 200 or not good:
                return httpx.Response(self.token_status if self.token_status != 200 else 401,
                                      json={"error": "unauthorized_client"})
            token = f"jeton-de-service-{self.token_requests}"
            self._tokens.add(token)
            return httpx.Response(200, json={"access_token": token, "expires_in": 300, "token_type": "Bearer"})
        if request.headers.get("authorization", "").removeprefix("Bearer ") not in self._tokens:
            return httpx.Response(401, json={"error": "HTTP 401 Unauthorized"})
        if not path.startswith(_ADMIN):
            return httpx.Response(404, json={"error": "Realm not found."})
        return self._admin(request, path[len(_ADMIN):])

    def _admin(self, request: httpx.Request, path: str) -> httpx.Response:
        if path == "/groups":
            return httpx.Response(200, json=self._page([self._representation(g) for g in self.top], request, 100))
        if path.startswith("/group-by-path/"):
            wanted = "/" + path[len("/group-by-path/"):]
            for gid, group in self.groups.items():
                if group["path"] == wanted:
                    return httpx.Response(200, json=self._representation(gid))
            return httpx.Response(404, json={"error": "Group path does not exist"})
        if path.startswith("/groups/"):
            gid, _, rest = path[len("/groups/"):].partition("/")
            if gid not in self.groups:
                return httpx.Response(404, json={"error": "Could not find group by id"})
            if rest == "":
                return httpx.Response(200, json=self._representation(gid))
            if rest == "members":
                return httpx.Response(200, json=self._page(self.groups[gid]["members"], request, 100))
            if rest == "children" and not self.legacy:
                children = [self._representation(child) for child in self.groups[gid]["children"]]
                return httpx.Response(200, json=self._page(children, request, 10))
        return httpx.Response(404, text=json.dumps({"error": "Unknown path"}))
