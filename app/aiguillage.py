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


def _page() -> str:
    base = str(runtime_config.cfg("PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
    fiche = str(runtime_config.cfg("DM_AIGUILLAGE_FICHE", "") or "").strip() or "iassistant-direct-browser"
    lien = html.escape(f"{base}/catalog/{fiche}", quote=True)
    # Page statique : ni script, ni ressource chargée (icônes en SVG dans la page), CSS en ligne.
    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>IAssistant-Direct n'est pas installée dans ce navigateur</title>
<style>
:root {{ --bleu: #000091; --bleu-survol: #1212ff; --fond: #f5f5fe; --carte: #fff; --texte: #161616;
        --doux: #555; --filet: #e3e3fd; --encart: #f6f6f6; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bleu: #8585f6; --bleu-survol: #b1b1f9; --fond: #161616; --carte: #1e1e1e; --texte: #f0f0f0;
          --doux: #b5b5b5; --filet: #2a2a3a; --encart: #262626; }}
}}
* {{ box-sizing: border-box; }}
body {{ margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
       padding: 2rem 1rem; background: var(--fond); color: var(--texte);
       font: 1rem/1.55 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }}
main {{ width: 100%; max-width: 38rem; background: var(--carte); border-radius: 12px;
       border-top: 6px solid var(--bleu); box-shadow: 0 6px 24px rgba(0, 0, 145, .08); padding: 2.5rem 2.25rem 2rem; }}
.icone {{ width: 56px; height: 56px; border-radius: 14px; background: var(--fond); display: flex;
         align-items: center; justify-content: center; margin-bottom: 1.25rem; }}
.icone svg {{ width: 30px; height: 30px; stroke: var(--bleu); }}
.produit {{ margin: 0 0 .35rem; font-size: .8rem; font-weight: 700; letter-spacing: .06em;
           text-transform: uppercase; color: var(--bleu); }}
h1 {{ margin: 0 0 1rem; font-size: 1.6rem; line-height: 1.25; }}
.chapo {{ margin: 0 0 1.75rem; font-size: 1.075rem; }}
.bouton {{ display: inline-flex; align-items: center; gap: .5rem; padding: .8rem 1.4rem; border-radius: 6px;
          background: var(--bleu); color: #fff; font-weight: 600; text-decoration: none; }}
.bouton:hover, .bouton:focus-visible {{ background: var(--bleu-survol); }}
.bouton:focus-visible {{ outline: 3px solid var(--bleu-survol); outline-offset: 3px; }}
@media (prefers-color-scheme: dark) {{ .bouton {{ color: #161616; }} }}
.bouton svg {{ width: 18px; height: 18px; stroke: currentColor; }}
.encart {{ margin-top: 2rem; padding: 1rem 1.25rem; border-radius: 8px; background: var(--encart); }}
.encart h2 {{ margin: 0 0 .35rem; font-size: 1rem; }}
.encart p {{ margin: 0; color: var(--doux); font-size: .95rem; }}
.pied {{ margin: 1.75rem 0 0; padding-top: 1rem; border-top: 1px solid var(--filet); display: flex; gap: .5rem;
        align-items: flex-start; color: var(--doux); font-size: .85rem; }}
.pied svg {{ flex: none; width: 16px; height: 16px; margin-top: .15rem; stroke: var(--doux); }}
@media (max-width: 30rem) {{ main {{ padding: 2rem 1.25rem 1.5rem; }} h1 {{ font-size: 1.35rem; }} .bouton {{ width: 100%; justify-content: center; }} }}
</style>
</head>
<body>
<main>
  <div class="icone" aria-hidden="true">
    <svg viewBox="0 0 24 24" fill="none" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
      <path d="M10 3.5a2 2 0 1 1 4 0V5h3a2 2 0 0 1 2 2v3h-1.5a2 2 0 1 0 0 4H19v3a2 2 0 0 1-2 2h-3v-1.5a2 2 0 1 0-4 0V19H7a2 2 0 0 1-2-2v-3h1.5a2 2 0 1 0 0-4H5V7a2 2 0 0 1 2-2h3z"/>
    </svg>
  </div>
  <p class="produit">IAssistant-Direct</p>
  <h1>L'extension n'est pas encore installée dans ce navigateur</h1>
  <p class="chapo">L'extension IAssistant-Direct, qui vous permet de faciliter l'utilisation de vos
  applications, n'a pas encore été installée dans ce navigateur. Installez-la, puis rouvrez le lien
  depuis votre messagerie.</p>
  <a class="bouton" href="{lien}">
    <svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 4v11m0 0 4.5-4.5M12 15l-4.5-4.5M5 19h14"/></svg>
    Installer l'extension
  </a>
  <div class="encart">
    <h2>Elle est déjà installée dans un autre navigateur ?</h2>
    <p>Faites de ce navigateur votre navigateur par défaut, puis rouvrez le lien depuis votre
    messagerie. Vous pouvez aussi copier l'adresse complète de cette page dans ce navigateur.</p>
  </div>
  <p class="pied">
    <svg viewBox="0 0 24 24" fill="none" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/></svg>
    Aucune donnée de cette adresse n'a été transmise au serveur.
  </p>
</main>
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
    return HTMLResponse(_page(), headers=PAGE_HEADERS)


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
