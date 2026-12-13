"""Aiguillage : page « extension absente » servie par le DM (issue #272).

Quand le courrielleur remet des identités à l'extension de navigateur, il ouvre une adresse
d'aiguillage. L'extension reprend l'onglet. Si elle est absente du navigateur par défaut, l'agent
tombait sur une erreur « adresse introuvable », sans explication et sans que personne le sache. Le
DM sert désormais cette adresse :

    GET  /aiguillage/alias?n=<repère>#v1.<charge>
    GET  /aiguillage/etranger?n=<repère>#<dix chiffres>
    POST /aiguillage/recu   {"n", "route", "etat", "version"}   → 204

Les identités restent après le `#` : un navigateur n'envoie jamais cette partie au serveur. La
page ne contient AUCUN script (CSP `default-src 'none'`) : une page qui exécuterait du code
pourrait lire ces identités dans l'adresse. C'est le point de sécurité de cette route.

Repère `n` : 8 caractères hexadécimaux tirés au sort par le courrielleur à chaque lien. Il ne
désigne ni un poste ni un agent ; il sert à rapprocher « page servie » et « lien reçu par
l'extension », et, après coup, les traces du courrielleur qui portent le même repère. Pas
d'identifiant de poste (décision d'Éric, 13/12/2026).

Chaque page et chaque accusé laissent une ligne de journal (`aiguillage.page`,
`aiguillage.recu`), un compteur Prometheus, un attribut de trace `aiguillage.n`, et une ligne en
base (`aiguillage_evenements`, purgée à 30 jours). Les échecs (page sans accusé dans les 30
secondes) se calculent en base, seul endroit qui voit les deux événements quand l'API tourne en
plusieurs réplicas.
"""
from __future__ import annotations

import html
import json
import logging
import re
import threading
import time
from collections import deque

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from starlette.concurrency import run_in_threadpool

from . import runtime_config
from .services import db as _db

logger = logging.getLogger("device-management.aiguillage")

router = APIRouter()

PREFIX = "/aiguillage/"
ROUTES = ("alias", "etranger")
ETATS = ("recu", "eteinte")
_REPERE = re.compile(r"^[0-9a-fA-F]{8}$")
_CORPS_MAX = 1024
_VERSION_MAX = 60
# Fenêtre au-delà de laquelle une page sans accusé est un échec.
DELAI_ECHEC_SECONDES = 30
RETENTION_JOURS = 30

PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex",
}

# ── Métriques (registry dédié, concaténé dans /metrics comme celui du proxy LLM) ──
try:
    from prometheus_client import CollectorRegistry, Counter, Gauge, generate_latest

    REGISTRY = CollectorRegistry()
    PAGES = Counter("dm_aiguillage_pages_total", "Pages « extension absente » servies.",
                    ["route"], registry=REGISTRY)
    RECUS = Counter("dm_aiguillage_recus_total", "Accusés de l'extension reçus.",
                    ["route", "etat"], registry=REGISTRY)
    ECHECS = Gauge("dm_aiguillage_echecs_24h",
                   "Pages sans accusé dans les 30 secondes, sur les dernières 24 heures (calcul en base).",
                   ["route"], registry=REGISTRY)
    _HAS_PROMETHEUS = True
except ModuleNotFoundError:  # pragma: no cover - dépendance déclarée
    _HAS_PROMETHEUS = False


def _span(**attributes) -> None:
    """Attributs sur le span de la requête en cours (Tempo), sans dépendance dure à OTel."""
    try:
        from opentelemetry import trace
    except ModuleNotFoundError:  # pragma: no cover
        return
    span = trace.get_current_span()
    for key, value in attributes.items():
        if value:
            span.set_attribute(f"aiguillage.{key}", value)


def navigateur(user_agent: str | None) -> str:
    """Famille et version majeure du navigateur (« firefox 128 »), rien de plus fin."""
    ua = user_agent or ""
    for famille, motif in (("edge", r"Edg/(\d+)"), ("firefox", r"Firefox/(\d+)"),
                           ("chrome", r"Chrome/(\d+)"), ("safari", r"Version/(\d+).*Safari/")):
        m = re.search(motif, ua)
        if m:
            return f"{famille} {m.group(1)}"
    return "autre"


def repere(valeur: str | None) -> str | None:
    """Repère de lien normalisé, ou None s'il est absent ou mal formé."""
    valeur = (valeur or "").strip()
    return valeur.lower() if _REPERE.fullmatch(valeur) else None


def _enregistrer(evenement: str, route: str, n: str | None, *, etat: str | None = None,
                 version: str | None = None, nav: str | None = None) -> None:
    """Ligne en base, sans jamais faire échouer la page ou l'accusé."""
    try:
        ctx = _db.pooled_conn()
        if ctx is None:
            return
        with ctx as conn, conn.cursor() as cur:  # connexion du pool en autocommit
            cur.execute(
                "INSERT INTO aiguillage_evenements (evenement, route, n, etat, version, navigateur) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (evenement, route, n, etat, version, nav),
            )
    except Exception:
        logger.warning("aiguillage : %s non enregistré en base", evenement, exc_info=True)


def _page(route: str) -> str:
    base = str(runtime_config.cfg("PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
    fiche = str(runtime_config.cfg("DM_AIGUILLAGE_FICHE", "") or "").strip() or "iassistant-direct-browser"
    lien = html.escape(f"{base}/catalog/{fiche}", quote=True)
    quoi = "les identités" if route == "alias" else "le numéro"
    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Extension IAssistant-Direct absente</title>
<style>
body {{ font-family: system-ui, sans-serif; max-width: 40rem; margin: 3rem auto; padding: 0 1rem;
       line-height: 1.5; color: #161616; }}
h1 {{ font-size: 1.4rem; }}
li {{ margin: .4rem 0; }}
</style>
</head>
<body>
<h1>L'extension IAssistant-Direct n'a pas pris ce lien en charge</h1>
<p>Votre messagerie a voulu transmettre {quoi} à l'extension IAssistant-Direct, mais ce
navigateur ne l'a pas reçu : l'extension n'y est pas installée, ou elle n'est pas à jour.</p>
<ul>
<li>Si l'extension est installée dans un <strong>autre navigateur</strong>, rouvrez le lien depuis
votre messagerie après avoir fait de ce navigateur votre navigateur par défaut, ou copiez
l'adresse complète de cette page dans ce navigateur.</li>
<li>Sinon, installez ou mettez à jour l'extension depuis
<a href="{lien}">sa fiche du catalogue</a>.</li>
</ul>
<p>Aucune donnée de cette adresse n'a été transmise au serveur.</p>
</body>
</html>
"""


@router.get(PREFIX + "{route}", include_in_schema=False)
def aiguillage_page(route: str, request: Request, n: str | None = None) -> HTMLResponse:
    if route not in ROUTES:
        raise HTTPException(status_code=404)
    rep = repere(n)
    nav = navigateur(request.headers.get("user-agent"))
    if _HAS_PROMETHEUS:
        PAGES.labels(route=route).inc()
    _span(n=rep, route=route)
    logger.info(json.dumps({"evenement": "aiguillage.page", "route": route, "n": rep,
                            "navigateur": nav}, ensure_ascii=False))
    _enregistrer("page", route, rep, nav=nav)
    _entretien()
    return HTMLResponse(_page(route), headers=PAGE_HEADERS)


# ── Accusé de l'extension ──────────────────────────────────────────────────

class _Limite:
    """Limite de débit par adresse, propre au réplica : grossière et assumée (route anonyme)."""

    def __init__(self, maximum: int = 30, fenetre: float = 60.0, horloge=time.monotonic):
        self.maximum, self.fenetre, self.horloge = maximum, fenetre, horloge
        self._appels: dict[str, deque] = {}
        self._verrou = threading.Lock()

    def admet(self, cle: str) -> bool:
        now = self.horloge()
        with self._verrou:
            file = self._appels.setdefault(cle, deque())
            while file and now - file[0] > self.fenetre:
                file.popleft()
            if len(file) >= self.maximum:
                return False
            file.append(now)
            if len(self._appels) > 10_000:  # borne mémoire : on oublie les adresses inactives
                for k in [k for k, f in self._appels.items() if not f]:
                    del self._appels[k]
            return True


_limite = _Limite()


def lire_accuse(corps: bytes) -> dict:
    """Corps de l'accusé validé, ou HTTPException 400/413."""
    if len(corps) > _CORPS_MAX:
        raise HTTPException(status_code=413, detail="Corps trop long.")
    try:
        data = json.loads(corps or b"null")
    except ValueError as e:
        raise HTTPException(status_code=400, detail="JSON attendu.") from e
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Objet JSON attendu.")
    brut = data.get("n")
    route, etat, version = data.get("route"), data.get("etat"), data.get("version", "")
    # Lien sans repère valide : la page est servie sans repère, l'accusé est accepté sans
    # repère (chaîne vide ou champ absent). Un repère présent mais mal formé est refusé.
    if brut is None or (isinstance(brut, str) and not brut.strip()):
        n = None
    else:
        n = repere(brut) if isinstance(brut, str) else None
        if n is None:
            raise HTTPException(status_code=400, detail="Repère n : 8 caractères hexadécimaux, ou vide.")
    if route not in ROUTES:
        raise HTTPException(status_code=400, detail="route : alias ou etranger.")
    if etat not in ETATS:
        raise HTTPException(status_code=400, detail="etat : recu ou eteinte.")
    if not isinstance(version, str) or len(version) > _VERSION_MAX:
        raise HTTPException(status_code=400, detail="version : texte de 60 caractères au plus.")
    return {"n": n, "route": route, "etat": etat, "version": version.strip() or None}


@router.post(PREFIX + "recu", include_in_schema=False)
async def aiguillage_recu(request: Request) -> Response:
    longueur = request.headers.get("content-length", "")
    if longueur.isdigit() and int(longueur) > _CORPS_MAX:
        raise HTTPException(status_code=413, detail="Corps trop long.")
    cle = request.client.host if request.client else "?"
    if not _limite.admet(cle):
        raise HTTPException(status_code=429, detail="Trop d'accusés.", headers={"Retry-After": "60"})
    accuse = lire_accuse(await request.body())
    nav = navigateur(request.headers.get("user-agent"))
    if _HAS_PROMETHEUS:
        RECUS.labels(route=accuse["route"], etat=accuse["etat"]).inc()
    _span(n=accuse["n"], route=accuse["route"], etat=accuse["etat"])
    logger.info(json.dumps({"evenement": "aiguillage.recu", **accuse, "navigateur": nav},
                           ensure_ascii=False))
    await run_in_threadpool(_enregistrer, "recu", accuse["route"], accuse["n"],
                            etat=accuse["etat"], version=accuse["version"], nav=nav)
    return Response(status_code=204)


# ── Échecs, purge et rendu des métriques ───────────────────────────────────

ECHECS_SQL = f"""
    SELECT p.route, count(*)
      FROM aiguillage_evenements p
     WHERE p.evenement = 'page' AND p.n IS NOT NULL
       AND p.cree_le > now() - interval '24 hours'
       AND p.cree_le < now() - interval '{DELAI_ECHEC_SECONDES} seconds'
       AND NOT EXISTS (
             SELECT 1 FROM aiguillage_evenements r
              WHERE r.evenement = 'recu' AND r.n = p.n
                AND r.cree_le BETWEEN p.cree_le - interval '{DELAI_ECHEC_SECONDES} seconds'
                                  AND p.cree_le + interval '{DELAI_ECHEC_SECONDES} seconds')
     GROUP BY p.route
"""
PURGE_SQL = f"DELETE FROM aiguillage_evenements WHERE cree_le < now() - interval '{RETENTION_JOURS} days'"

_etat = {"echecs_le": 0.0, "purge_le": 0.0}
_etat_verrou = threading.Lock()


def _a_faire(cle: str, intervalle: float) -> bool:
    now = time.monotonic()
    with _etat_verrou:
        if _etat[cle] and now - _etat[cle] < intervalle:
            return False
        _etat[cle] = now
        return True


def _entretien() -> None:
    """Purge à 30 jours, au plus une fois par heure et par réplica."""
    if not _a_faire("purge_le", 3600):
        return
    try:
        ctx = _db.pooled_conn()
        if ctx is None:
            return
        with ctx as conn, conn.cursor() as cur:  # connexion du pool en autocommit
            cur.execute(PURGE_SQL)
    except Exception:
        logger.warning("aiguillage : purge impossible", exc_info=True)


def _rafraichir_echecs() -> None:
    if not _HAS_PROMETHEUS or not _a_faire("echecs_le", 60):
        return
    try:
        ctx = _db.pooled_conn()
        if ctx is None:
            return
        with ctx as conn, conn.cursor() as cur:  # connexion du pool en autocommit
            cur.execute(ECHECS_SQL)
            comptes = dict(cur.fetchall())
    except Exception:
        logger.debug("aiguillage : calcul des échecs impossible", exc_info=True)
        return
    for route in ROUTES:
        ECHECS.labels(route=route).set(int(comptes.get(route, 0)))


def render() -> str:
    """Texte Prometheus de l'aiguillage, à concaténer au /metrics existant."""
    if not _HAS_PROMETHEUS:
        return ""
    _rafraichir_echecs()
    return generate_latest(REGISTRY).decode("utf-8")
