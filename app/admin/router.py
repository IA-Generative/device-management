"""
Admin UI router — all routes under /admin/*.
Security: every route (except login/callback) uses @require_admin.
Architecture: routes delegate to services, never run SQL directly.
"""

import csv
import html
import io
import json
import logging
import os
import re
import time
import urllib.parse
import uuid
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates

from app.pathsafe import safe_path_join, safe_segment
from app.resilience import retry_transient

from .. import runtime_config as rcfg
from ..services import api_keys as api_keys_svc
from ..services import binaries as binaries_svc
from ..services import (
    browser_variants,
    cohort_rules,
    cohort_sync,
    host_bounds,
    keycloak_groups,
    package_bootstrap,
    package_config,
    package_import,
    update_rules,
)
from ..services import github_releases as github_svc
from ..services.crypto import encrypt_secret, secrets_encryption_available
from ..services.versions import (
    PRERELEASE_ORDINARY_CODE,
    nature_label,
    prerelease_campaign_message,
    unorderable_version_message,
    version_nature,
)
from ..settings import settings
from .auth import (
    CLIENT_ID,
    CLIENT_SECRET,
    CSRF_COOKIE,
    REDIRECT_URI,
    REQUIRED_GROUP,
    SESSION_COOKIE,
    SESSION_TTL,
    _generate_csrf_token,
    _get_oidc_config,
    _get_token_endpoint,
    _has_admin_group,
    _sign_session,
    _verify_csrf,
    _verify_session,
    require_admin,
    require_admin_or_service_token,
)
from .helpers import audit_log, get_db_connection, span_label, timeago
from .services import (
    artifacts as artifacts_svc,
)
from .services import (
    audit as audit_svc,
)
from .services import (
    campaigns as campaigns_svc,
)
from .services import (
    catalog as catalog_svc,
)
from .services import (
    cohorts as cohorts_svc,
)
from .services import (
    communications as comms_svc,
)
from .services import (
    devices as devices_svc,
)
from .services import (
    flags as flags_svc,
)
from .services import (
    keycloak as keycloak_svc,
)
from .services import (
    llm_traffic as llm_traffic_svc,
)
from .services import runtime_config as rcfg_svc

logger = logging.getLogger("dm-admin-router")

router = APIRouter()
templates = Jinja2Templates(directory="app/admin/templates")


def _form_truthy(value, default: bool = False) -> bool:
    """Case à cocher / booléen JSON d'un formulaire. Absent ou vide → `default`."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    return str(value).strip().lower() in ("1", "true", "on", "yes")


def _get_deploy_environments() -> list[dict]:
    """Return the list of deploy environments from settings."""
    try:
        return json.loads(settings.deploy_environments_json)
    except (json.JSONDecodeError, TypeError):
        return [
            {"name": "dev", "label": "Dev", "strategy": "patch_all", "confirm_name": False},
            {"name": "int", "label": "Integration", "strategy": "patch_all", "confirm_name": False},
            {"name": "beta", "label": "Beta", "strategy": "choice", "confirm_name": False},
            {"name": "preview", "label": "Preview", "strategy": "choice", "confirm_name": False},
            {"name": "prod", "label": "Production", "strategy": "progressive", "confirm_name": True},
        ]

# Register custom Jinja2 filters
templates.env.globals["timeago"] = timeago
templates.env.globals["span_label"] = span_label


# ─── dm-config.json helpers ──────────────────────────────────────────────

_PLATFORM_DEFAULTS = package_config.GOVERNED
_LOCAL_PROFILES = package_config.LOCAL_PROFILES


def _apply_platform_defaults(template: dict) -> dict:
    """Add ${{VAR}} placeholders to server profiles where keys are missing.

    Édition du gabarit par l'administrateur : seules les clés absentes sont
    complétées, une valeur qu'il a saisie en dur est respectée. L'import d'un
    paquet, lui, passe par `_adapt_package_config`.
    """
    template, _report = package_config.adapt(template, replace=False)
    return template


def _adapt_package_config(template: dict, adapt_config="1") -> tuple[dict, list[dict]]:
    """Configuration embarquée d'un paquet adaptée à l'instance (issue #107).

    Les valeurs que le DM gouverne sont remplacées par les siennes, sauf si
    l'administrateur a décoché l'adaptation. Renvoie (gabarit, relevé).
    """
    return package_config.adapt(template, replace=_form_truthy(adapt_config, default=True))


def _read_dm_manifest(zf) -> dict | None:
    """Parse dm-manifest.json from an open ZIP (any depth); None if absent or invalid."""
    for name in zf.namelist():
        if name.rsplit("/", 1)[-1].lower() in ("dm-manifest.json", "dm_manifest.json"):
            try:
                parsed = json.loads(zf.read(name).decode("utf-8", errors="replace"))
            except Exception:
                return None
            return parsed if isinstance(parsed, dict) else None
    return None


def _plugin_aliases(cur, plugin_id) -> list[str]:
    """Autres noms sous lesquels les postes et la CI désignent ce plugin."""
    try:
        cur.execute("SELECT alias FROM plugin_aliases WHERE plugin_id = %s", (plugin_id,))
        return [row[0] for row in cur.fetchall()]
    except Exception:
        logger.warning("alias du plugin %s illisibles", plugin_id, exc_info=True)
        return []


def _prepare_package(data: bytes, keep_bootstrap="", *, slug: str = "", version: str = "",
                     filename: str = "", build_signature=None, confirm_ref="",
                     slug_aliases=(), skip_signature="", extension_id: str = "") -> tuple[bytes, dict]:
    """Paquet tel qu'il sera stocké et servi, et relevé de l'import (issue #133, ADR-0006).

    Vérifie la signature d'origine selon la politique de l'instance, retire
    dm-config.json / dm-manifest.json (OXT/XPI/CRX), inscrit la liste de DM de
    l'instance si celle du paquet diffère, dépose l'ancre de confiance et signe le
    résultat. L'empreinte se calcule sur ce résultat.

    409 : un refus qu'une confirmation lève (paquet à signature embarquée dont la
    liste diffère, référence d'origine hors liste). 422 : un refus sans appel
    (signature absente ou invalide, version discordante).
    """
    try:
        return package_import.import_package(
            data, slug=slug, version=version, filename=filename,
            build_signature=build_signature, keep_bootstrap=_form_truthy(keep_bootstrap),
            confirm_ref=_form_truthy(confirm_ref), slug_aliases=slug_aliases,
            skip_signature=_form_truthy(skip_signature), extension_id=extension_id)
    except package_bootstrap.SignedPackageMismatch as e:
        raise HTTPException(409, {"code": "bootstrap_signed", "message": str(e)}) from e
    except package_import.PackageRefused as e:
        # 409 : un refus que l'administrateur lève (confirmation, ou exigence décochée).
        liftable = e.code in (package_import.REF_NOT_ALLOWED, package_import.SIGNATURE_WAIVABLE)
        raise HTTPException(409 if liftable else 422, {"code": e.code, "message": str(e)}) from e
    except zipfile.BadZipFile as e:
        raise HTTPException(400, "Le fichier envoyé n'est pas une archive de plugin lisible.") from e


def _import_preview(data: bytes, *, version: str, filename: str, plugin_id: str = "",
                    build_signature=None) -> tuple[dict | None, dict | None]:
    """(aperçu de l'import, aperçu de l'adaptation de configuration) pour l'écran d'envoi.

    Lecture seule. Une panne ici ne doit pas empêcher l'envoi : l'import refera
    les mêmes contrôles, pour de bon.
    """
    package_preview = config_preview = None
    try:
        slug, aliases = "", []
        if str(plugin_id).strip().isdigit():
            conn = get_db_connection()
            try:
                with conn.cursor() as cur:
                    plugin = catalog_svc.get_plugin(cur, int(plugin_id))
                    slug = (plugin or {}).get("slug") or ""
                    aliases = _plugin_aliases(cur, int(plugin_id))
            finally:
                conn.close()
        package_preview = package_import.preview(data, slug=slug, version=version, filename=filename,
                                                 build_signature=build_signature, slug_aliases=aliases)
        if package_preview.get("nature"):
            package_preview["nature_label"] = nature_label(package_preview["nature"])
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for entry in zf.namelist():
                if entry.rsplit("/", 1)[-1].lower() in ("dm-config.json", "dm_config.json"):
                    template = json.loads(zf.read(entry).decode("utf-8", errors="replace"))
                    _tpl, report = package_config.adapt(template, replace=True)
                    digest = package_config.summary(report)
                    config_preview = {
                        "replaced": [e for e in report if e["state"] == package_config.REPLACED],
                        "kept_unknown": [e for e in report if e["state"] == package_config.KEPT_UNKNOWN],
                        "messages": digest["messages"],
                    }
                    break
    except Exception:
        logger.warning("aperçu de l'import indisponible", exc_info=True)
    return package_preview, config_preview


def _origin_view(provenance: dict | None, signed: bool) -> dict:
    """Ce que la fiche d'une version dit de l'origine et de la signature du paquet."""
    build = (provenance or {}).get("build") or {}
    status = build.get("status")
    ref = str(build.get("ref") or "")
    for prefix in ("refs/heads/", "refs/tags/"):
        if ref.startswith(prefix):
            ref = ref[len(prefix):]
    commit = str(build.get("commit") or "")[:7]
    labels = {
        package_import.BUILD_VERIFIED: "Origine vérifiée",
        package_import.BUILD_UNSIGNED: "Origine non signée",
        package_import.BUILD_UNVERIFIED: "Origine non vérifiable",
        package_import.BUILD_UNCHECKED: "Origine non contrôlée",
    }
    return {
        "known": provenance is not None,
        "status": status,
        "label": labels.get(status, "Origine non relevée"),
        "ref": ref, "commit": commit,
        "repository": build.get("repository") or "",
        "ref_confirmed": bool(build.get("ref_confirmed")),
        # Importé sans signature d'origine, exigence levée par l'administrateur.
        "waived": bool(build.get("waived")),
        "signed": bool(signed),
        # Release GitHub dont le paquet a été tiré (issue #108), s'il en vient.
        "github": (provenance or {}).get("github") or None,
    }


def _note_config_report(info: dict | None, report: list[dict]) -> None:
    """Joint au relevé de l'import ce que l'adaptation de la configuration a changé (issue #107)."""
    if info is None or not report:
        return
    digest = package_config.summary(report)
    info["config"] = {k: digest[k] for k in ("replaced", "kept_unknown", "kept")}
    info["notes"] = list(info.get("notes") or []) + digest["messages"]


async def _signature_input(value) -> bytes | str | dict | None:
    """Enveloppe de signature d'origine reçue d'un formulaire (fichier ou texte) ou d'un corps JSON."""
    if value is None or value == "":
        return None
    if hasattr(value, "read"):
        content = await value.read()
        return content or None
    return value


def _bootstrap_audit(info: dict | None) -> dict:
    """Ce que le journal d'audit retient du relevé (jamais l'enveloppe elle-même)."""
    info = info or {}
    build = info.get("build") or {}
    out = {"status": info.get("status"), "package_urls": info.get("package_urls"),
           "served_urls": info.get("served_urls")}
    if build:
        out["build"] = {k: build.get(k) for k in ("status", "keyid", "repository", "ref", "commit",
                                                    "ref_allowed", "ref_confirmed", "waived")
                        if build.get(k) is not None}
    if info.get("upstream"):
        out["upstream_sha256"] = info["upstream"].get("sha256")
    if info.get("github"):
        out["github"] = {k: info["github"].get(k) for k in ("repository", "tag", "asset")}
    out["signed"] = info.get("signature") is not None
    return out


# ─── OIDC callback / logout ──────────────────────────────────────────────

@router.get("/callback")
async def oidc_callback(request: Request, code: str = "", state: str = ""):
    """Exchange authorization code for tokens, verify group, set session cookie."""
    import urllib.parse
    import urllib.request

    stored_state = request.cookies.get("dm_oidc_state")
    if stored_state is None:
        # Pas de cookie du tout : parcours entamé ailleurs (autre onglet, session
        # nettoyée, redémarrage). Un 400 sec laissait l'admin devant
        # {"detail":"Invalid state"} sans issue — on relance le parcours.
        return RedirectResponse("/admin/")
    if state != stored_state:
        raise HTTPException(400, "Invalid state")

    cfg = _get_oidc_config()
    if not cfg:
        raise HTTPException(503, "OIDC provider not configured")

    # Use internal token endpoint for server-side exchange (Docker-safe)
    token_url = _get_token_endpoint()
    token_params = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": CLIENT_ID,
    }
    if CLIENT_SECRET:
        token_params["client_secret"] = CLIENT_SECRET
    # PKCE: include code_verifier if present
    code_verifier = request.cookies.get("dm_pkce_verifier")
    if code_verifier:
        token_params["code_verifier"] = code_verifier
    data = urllib.parse.urlencode(token_params).encode()
    req = urllib.request.Request(
        token_url, data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            tokens = json.loads(r.read())
    except Exception:
        raise HTTPException(502, "Token exchange failed") from None

    # Verify the ID Token as a JWS (VULN-017 / PA-080 R26/R28): JWKS signature
    # plus issuer/audience/expiry. HTTPS alone does NOT guarantee the integrity
    # of the token issued by Keycloak.
    import logging as _logging

    import jwt as _jwt
    from jwt import PyJWKClient as _PyJWKClient
    id_token = tokens.get("id_token") or ""
    # JWKS récupéré server-side → URL interne (wireguard-proxy) si dispo, sinon le
    # jwks_uri public est injoignable depuis le pod (Connection reset by peer).
    jwks_uri = cfg.get("_internal_jwks_uri") or cfg.get("jwks_uri")
    expected_iss = cfg.get("issuer")
    if not jwks_uri:
        raise HTTPException(502, "OIDC discovery missing jwks_uri")
    try:
        signing_key = _PyJWKClient(jwks_uri).get_signing_key_from_jwt(id_token)
        claims = _jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=CLIENT_ID,
            issuer=expected_iss,
            options={"verify_aud": True, "verify_iss": bool(expected_iss)},
        )
    except Exception as exc:
        _logging.getLogger("dm-admin-auth").warning("admin ID token verification failed: %s", exc)
        raise HTTPException(401, "ID token verification failed") from exc

    if not _has_admin_group(claims):
        # Ne pas révéler le nom du groupe requis au client (issue #1) — détail en log serveur.
        _logging.getLogger("dm-admin-auth").warning(
            "acces admin refuse pour %s : groupe %r manquant",
            claims.get("email") or claims.get("sub"), REQUIRED_GROUP,
        )
        raise HTTPException(403, "Acces refuse")

    session = {
        "sub": claims.get("sub"),
        "email": claims.get("email"),
        "name": claims.get("name", claims.get("preferred_username")),
        # PAS d'id_token ici : le cookie de session doit rester LOIN des 4096 octets.
        # Un JWT Keycloak du realm mirai dépasse aisément 2-3 Ko ; embarqué puis signé
        # puis base64, le cookie crevait le plafond et le navigateur le JETAIT en
        # silence — callback 302, /admin/ 307, boucle infinie (vu sur int le
        # 2026-09-04 ; même mécanique que l'incident mesreunions du 2026-08-28).
        # Le logout se replie déjà sur client_id + post_logout_redirect_uri quand
        # la session ne porte pas de hint (cf. la route logout ci-dessous).
        "exp": int(time.time()) + SESSION_TTL,
    }
    resp = RedirectResponse("/admin/", status_code=302)
    resp.set_cookie(
        SESSION_COOKIE, _sign_session(session),
        httponly=True, samesite="lax", max_age=SESSION_TTL,
    )
    # CSRF cookie for POST protection (double-submit pattern)
    resp.set_cookie(CSRF_COOKIE, _generate_csrf_token(), samesite="lax", max_age=SESSION_TTL)
    resp.delete_cookie("dm_oidc_state")
    resp.delete_cookie("dm_pkce_verifier")
    return resp


@router.get("/logout")
async def logout(request: Request):
    cfg = _get_oidc_config()
    end_session = cfg.get("end_session_endpoint", "")
    resp_url = "/admin/"
    if end_session:
        base = str(request.base_url).rstrip("/")
        # Behind TLS-terminating ingress, base_url is http; force https in prod
        if base.startswith("http://") and "localhost" not in base:
            base = "https://" + base[len("http://"):]
        post_logout = f"{base}/admin/"
        # client_id lets Keycloak identify the RP + validate post_logout_redirect_uri
        # even when no id_token_hint is available (e.g. a dev-autologin session, or a
        # session minted before SSO was enabled). Keycloak 18+ requires one or the
        # other — without either it returns "Missing parameters: id_token_hint".
        params = {"post_logout_redirect_uri": post_logout, "client_id": CLIENT_ID}
        # Prefer id_token_hint when the session carries it (RP-initiated logout).
        cookie = request.cookies.get(SESSION_COOKIE)
        session = _verify_session(cookie) if cookie else None
        if session and session.get("id_token"):
            params["id_token_hint"] = session["id_token"]
        resp_url = f"{end_session}?{urllib.parse.urlencode(params)}"
    resp = RedirectResponse(resp_url, status_code=302)
    resp.delete_cookie(SESSION_COOKIE)
    return resp


# ─── Base admin sans slash ────────────────────────────────────────────────

@router.get("", include_in_schema=False)
async def admin_base_redirect(request: Request):
    """`/admin` (sans slash final) → `/admin/`.

    Derrière le reverse-proxy (TLS terminé à l'edge, le pod ne voit que du HTTP),
    le ``redirect_slashes`` de Starlette reconstruirait une URL ABSOLUE
    ``http://<interne>/admin/`` (mauvais scheme/host) → le navigateur échoue.
    On renvoie donc explicitement un ``Location`` en CHEMIN ABSOLU (sans
    scheme/host) : proxy-safe, et ``root_path``-aware si l'app est montée sous
    un préfixe. Pas d'auth ici — l'auth s'applique sur `/admin/` (la cible).
    """
    prefix = request.scope.get("root_path", "")
    return RedirectResponse(f"{prefix}{request.url.path}/", status_code=307)


# ─── Dashboard ────────────────────────────────────────────────────────────

def _compute_dashboard_metrics(cur) -> dict:
    """Tuiles métriques du dashboard — calcul UNIQUE (route + fragment HTMX).

    « Appareils actifs (7j) » = clients réellement vus par le heartbeat
    /config (plugin_installations.last_seen_at, vrais client_uuid) — PAS
    device_connections, dont les client_uuid étaient pollués par les jti
    aléatoires des tokens télémétrie (145 « appareils » pour 23 enrôlés).
    Les interactions (volume brut de connexions : config + télémétrie +
    enroll) sont exposées séparément.
    """
    cur.execute("""
        SELECT COUNT(DISTINCT client_uuid) FROM plugin_installations
        WHERE last_seen_at > NOW() - INTERVAL '7 days'
    """)
    active_devices = cur.fetchone()[0]
    cur.execute("""
        SELECT COUNT(*) FROM device_connections
        WHERE created_at > NOW() - INTERVAL '7 days'
    """)
    interactions_7d = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM provisioning WHERE status = 'ENROLLED'")
    enrolled = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM provisioning")
    total_prov = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM campaigns WHERE status = 'active'")
    active_campaigns_count = cur.fetchone()[0]
    # Taux d'erreur RÉEL (proxy LLM, 24 h, table llm_traffic) — remplace le 0
    # codé en dur historique. SAVEPOINT : une table absente (base pas migrée)
    # ne doit pas empoisonner la transaction du reste du dashboard.
    cur.execute("SAVEPOINT dm_llm_traffic")
    try:
        error_rate = llm_traffic_svc.error_rate_24h(cur)
    except Exception:
        cur.execute("ROLLBACK TO SAVEPOINT dm_llm_traffic")
        error_rate = 0
    return {
        "active_devices": active_devices,
        "interactions_7d": interactions_7d,
        "enrollment_rate": round(enrolled / total_prov * 100, 1) if total_prov else 0,
        "error_rate": error_rate,
        "active_campaigns": active_campaigns_count,
    }


def _dashboard_versions(cur) -> list[dict]:
    """Versions du DM vues PAR POD — même mécanisme que la page debug/runtime :
    chaque pod upsert son `app_version` (env DM_APP_VERSION, posée par les
    déploiements) dans `config_pod_state` à l'enrôlement et au heartbeat.

    Seuls les pods « frais » (< 15 min) comptent : les lignes mortes en attente
    du reaper (TTL 1 h) ne doivent pas crier au faux mélange de versions.
    Plus d'une version distincte = rollout en cours ou pod en retard — le
    dashboard doit attirer l'attention.
    """
    cur.execute("""
        SELECT app_version, COUNT(*) AS pods
        FROM config_pod_state
        WHERE last_heartbeat_at > now() - interval '15 minutes'
        GROUP BY app_version
        ORDER BY pods DESC, app_version
    """)
    return [{"version": row[0] or "dev", "pods": row[1]} for row in cur.fetchall()]


@router.get("/", response_class=HTMLResponse)
@require_admin
async def dashboard(request: Request):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            metrics = _compute_dashboard_metrics(cur)

            # Version(s) du DM — non-fatal : table éventuellement absente sur
            # une base pas encore migrée, le dashboard doit s'afficher.
            # SAVEPOINT : ne pas empoisonner la transaction pour la suite.
            cur.execute("SAVEPOINT dm_versions")
            try:
                dm_versions = _dashboard_versions(cur)
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT dm_versions")
                dm_versions = []

            # Active campaigns with stats
            active_campaigns = campaigns_svc.list_campaigns(cur, status="active")
            for c in active_campaigns:
                stats = campaigns_svc.get_campaign_stats(cur, c["id"])
                c["progress_pct"] = stats["progress_pct"]
                c["error_pct"] = stats["error_pct"]

            # Recent audit
            recent_audit = audit_svc.list_audit_entries(cur, limit=10)

        return templates.TemplateResponse(request, "dashboard.html", {
            "request": request,
            "metrics": metrics,
            "dm_versions": dm_versions,
            "dm_version_local": os.getenv("DM_APP_VERSION") or os.getenv("APP_VERSION") or "dev",
            "active_campaigns": active_campaigns,
            "recent_audit": recent_audit,
        })
    finally:
        conn.close()


@router.get("/api/metrics", response_class=HTMLResponse)
@require_admin
async def api_metrics(request: Request):
    """HTMX fragment for dashboard metric tiles."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            metrics = _compute_dashboard_metrics(cur)

        html = f"""
        <div class="dm-grid-4">
            <div class="dm-metric-tile">
                <div style="font-size:1.5rem;font-weight:bold;">{metrics['active_devices']}</div>
                <div style="font-size:0.875rem;color:#666;">Appareils actifs (7j) &middot; {metrics['interactions_7d']} interactions</div>
            </div>
            <div class="dm-metric-tile dm-metric-tile--success">
                <div style="font-size:1.5rem;font-weight:bold;">{metrics['enrollment_rate']}%</div>
                <div style="font-size:0.875rem;color:#666;">Taux d'enrolement</div>
            </div>
            <div class="dm-metric-tile">
                <div style="font-size:1.5rem;font-weight:bold;">{metrics['error_rate']}%</div>
                <div style="font-size:0.875rem;color:#666;">Taux d'erreur</div>
            </div>
            <div class="dm-metric-tile">
                <div style="font-size:1.5rem;font-weight:bold;">{metrics['active_campaigns']}</div>
                <div style="font-size:0.875rem;color:#666;">Campagnes actives</div>
            </div>
        </div>
        """
        return HTMLResponse(html)
    finally:
        conn.close()


# ─── Devices ──────────────────────────────────────────────────────────────

@router.get("/devices", response_class=HTMLResponse)
@require_admin
async def devices_list(request: Request, owner: str = "", platform: str = "",
                       health: str = "", page: int = 0):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            summary = devices_svc.health_summary(cur)
            device_list = devices_svc.list_devices(
                cur, owner=owner or None, platform=platform or None,
                health=health or None, limit=50, offset=page * 50,
            )
        filters = {"owner": owner, "platform": platform, "health": health}
        return templates.TemplateResponse(request, "devices.html", {
            "request": request, "devices": device_list, "summary": summary,
            "filters": filters, "page": page, "timeago": timeago,
        })
    finally:
        conn.close()


@router.get("/api/devices/health-summary", response_class=HTMLResponse)
@require_admin
async def api_health_summary(request: Request):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            s = devices_svc.health_summary(cur)
        html = f"""
        <div class="dm-counter" onclick="window.location='/admin/devices?health=ok'">
            <span class="dm-counter__value" style="color:#18753C;">{s['ok_count']}</span>
            <span class="dm-counter__label">OK</span>
        </div>
        <div class="dm-counter" onclick="window.location='/admin/devices?health=stale'">
            <span class="dm-counter__value" style="color:#B34000;">{s['stale_count']}</span>
            <span class="dm-counter__label">Inactifs</span>
        </div>
        <div class="dm-counter" onclick="window.location='/admin/devices?health=error'">
            <span class="dm-counter__value" style="color:#CE0500;">{s['error_count']}</span>
            <span class="dm-counter__label">En erreur</span>
        </div>
        <div class="dm-counter" onclick="window.location='/admin/devices?health=never'">
            <span class="dm-counter__value" style="color:#929292;">{s['never_count']}</span>
            <span class="dm-counter__label">Jamais vus</span>
        </div>
        """
        return HTMLResponse(html)
    finally:
        conn.close()


@router.get("/devices/{client_uuid}", response_class=HTMLResponse)
@require_admin
async def device_detail(request: Request, client_uuid: str):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            device = devices_svc.get_device_detail(cur, client_uuid)
            if not device:
                raise HTTPException(404, "Appareil non trouve")
            connections = devices_svc.get_device_connections(cur, client_uuid)
            campaign_statuses = devices_svc.get_device_campaign_statuses(cur, client_uuid)
            installations = devices_svc.installations(cur, client_uuid)
            if installations:
                from app.main import _resolve_device_cohorts
                profile = os.getenv("DM_CONFIG_PROFILE", "prod").strip().lower()
                for installation in installations:
                    cohort_ids = _resolve_device_cohorts(cur, email=installation["email"] or "",
                                                         client_uuid=client_uuid)
                    installation.update(devices_svc.installation_view(
                        cur, installation, cohort_ids=cohort_ids, profile=profile,
                        template_toggles=_served_template_toggles(cur, installation, profile, client_uuid)))
        return templates.TemplateResponse(request, "device_detail.html", {
            "request": request, "device": device,
            "connections": connections, "campaign_statuses": campaign_statuses,
            "installations": installations, "timeago": timeago,
        })
    finally:
        conn.close()


def _served_template_toggles(cur, installation: dict, profile: str, client_uuid: str) -> dict:
    """Les featureToggles du gabarit que /config sert à cette installation pour ce profil."""
    from app.main import _apply_catalog_overrides, _apply_overrides, _load_config_template, _substitute_env
    cfg = _load_config_template(profile, device=installation["device_type"], device_name=installation["slug"],
                                cur=cur)
    cfg = _substitute_env(cfg)
    cfg = _apply_overrides(cfg, profile=profile, device=installation["device_type"], client_uuid=client_uuid)
    cfg = _apply_catalog_overrides(cfg, plugin_id=installation["plugin_id"], profile=profile, cur=cur)
    inner = cfg.get("config") if isinstance(cfg.get("config"), dict) else cfg
    toggles = inner.get("featureToggles") if isinstance(inner, dict) else None
    return toggles if isinstance(toggles, dict) else {}


@router.post("/devices/{client_uuid}/revoke-relay")
@require_admin
async def device_revoke_relay(request: Request, client_uuid: str):
    """CT-1 (VULN-003): revoke all active relay credentials of a device.

    Sets revoked_at=now() on every non-revoked relay_clients row for this device.
    _verify_relay_credentials already rejects revoked rows, so this takes effect
    immediately without waiting for the TTL. Idempotent."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE relay_clients
                SET revoked_at = now(), comments = 'revoked-by-admin'
                WHERE client_uuid = %s AND revoked_at IS NULL
                """,
                (client_uuid,),
            )
            revoked = cur.rowcount
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="relay.revoke",
                      resource_type="relay_client", resource_id=str(client_uuid),
                      payload={"revoked_rows": revoked},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/devices/{client_uuid}", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.get("/api/devices/{client_uuid}/activity", response_class=HTMLResponse)
@require_admin
async def api_device_activity(request: Request, client_uuid: str):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            activity = devices_svc.get_device_activity(cur, client_uuid)
        rows = ""
        for a in activity:
            ts = a["span_ts"].strftime("%d/%m %H:%M") if a.get("span_ts") else "-"
            label = span_label(a["span_name"])
            version = a.get("plugin_version") or ""
            rows += f"<tr><td>{ts}</td><td>{label}</td><td>{version}</td></tr>"
        if not rows:
            return HTMLResponse("<p style='color:#666;margin-top:1rem;'>Aucune activite recente.</p>")
        return HTMLResponse(f"""
        <table class="dm-table-compact" style="margin-top:1rem;">
            <thead><tr><th>Horodatage</th><th>Action</th><th>Version</th></tr></thead>
            <tbody>{rows}</tbody>
        </table>
        """)
    finally:
        conn.close()


# ─── Cohorts ──────────────────────────────────────────────────────────────

# ─── Clés d'API personnelles ─────────────────────────────────────────────

def _api_keys_page(request: Request, *, new_token: str = "", new_key: dict | None = None,
                   error: str = "", form: dict | None = None, status_code: int = 200):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            keys = api_keys_svc.list_keys(cur)
            cur.execute("SELECT slug FROM plugins WHERE status = 'active' ORDER BY slug")
            plugin_slugs = [row[0] for row in cur.fetchall()]
    finally:
        conn.close()
    session = getattr(request.state, "admin_session", {}) or {}
    response = templates.TemplateResponse(request, "api_keys.html", {
        "request": request, "keys": keys, "plugin_slugs": plugin_slugs,
        "new_token": new_token, "new_key": new_key, "error": error,
        "form": form or {"owner_email": session.get("email", ""), "ttl_days": api_keys_svc.DEFAULT_TTL_DAYS,
                         "scopes": ["read", "write"], "plugins": "", "label": ""},
        "max_ttl_days": api_keys_svc.MAX_TTL_DAYS,
        "public_base": (os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/"),
    }, status_code=status_code)
    # La page peut porter une clé en clair : elle ne doit rester dans aucun cache.
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/api-keys", response_class=HTMLResponse)
@require_admin
async def api_keys_list(request: Request):
    return _api_keys_page(request)


@router.post("/api-keys", response_class=HTMLResponse)
@require_admin
async def api_keys_create(request: Request, label: str = Form(""), owner_email: str = Form(""),
                          ttl_days: str = Form(""), plugins: str = Form(""),
                          scope_read: str = Form(""), scope_write: str = Form("")):
    """Crée une clé et l'affiche UNE fois. Session d'administration seulement :
    une clé d'API ne peut pas en créer une autre."""
    scopes = [s for s, on in (("read", scope_read), ("write", scope_write)) if _form_truthy(on)]
    # La page envoie le formulaire par fetch (les POST natifs peuvent être filtrés en
    # amont) et affiche elle-même la clé ; sans script, la page est rendue par le serveur.
    wants_json = "application/json" in (request.headers.get("accept") or "")
    form = {"label": label, "owner_email": owner_email, "ttl_days": ttl_days, "plugins": plugins, "scopes": scopes}
    actor = getattr(request.state, "admin_session", {}) or {}
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            try:
                token, row = api_keys_svc.create(
                    cur, label=label, owner_email=owner_email, scopes=scopes, plugins=plugins,
                    ttl_days=ttl_days or api_keys_svc.DEFAULT_TTL_DAYS, created_by=actor.get("email") or "")
            except api_keys_svc.ApiKeyInputError as e:
                conn.rollback()
                if wants_json:
                    return JSONResponse({"error": str(e)}, status_code=400)
                return _api_keys_page(request, error=str(e), form=form, status_code=400)
            audit_log(cur, actor=actor, action="api_key.create", resource_type="api_key",
                      resource_id=str(row["id"]),
                      payload={"key_id": row["key_id"], "label": row["label"], "owner_email": row["owner_email"],
                               "scopes": row["scopes"], "plugins": row["plugins"],
                               "expires_at": row["expires_at"].isoformat()},
                      ip=request.client.host if request.client else None)
            conn.commit()
    except Exception as e:
        conn.rollback()
        logger.error("api key create failed: %s", e)
        raise HTTPException(400, "Création de la clé impossible.") from e
    finally:
        conn.close()
    if wants_json:
        return JSONResponse({"token": token, "label": row["label"],
                             "expires_at": row["expires_at"].strftime("%d/%m/%Y")},
                            headers={"Cache-Control": "no-store"})
    return _api_keys_page(request, new_token=token, new_key=row)


@router.post("/api-keys/{key_pk}/renew")
@require_admin
async def api_keys_renew(request: Request, key_pk: int, ttl_days: str = Form(""), rotate: str = Form("")):
    """Renouvelle une clé : nouvelle échéance, et nouveau secret si demandé (affiché UNE fois).

    Répond en JSON : la page affiche elle-même la nouvelle clé.
    """
    actor = getattr(request.state, "admin_session", {}) or {}
    do_rotate = _form_truthy(rotate)
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            try:
                token, row = api_keys_svc.renew(
                    cur, key_pk, ttl_days=ttl_days or api_keys_svc.DEFAULT_TTL_DAYS, rotate=do_rotate,
                    renewed_by=actor.get("email") or "")
            except api_keys_svc.ApiKeyInputError as e:
                conn.rollback()
                return JSONResponse({"error": str(e)}, status_code=400)
            if row is None:
                conn.rollback()
                return JSONResponse({"error": "Clé introuvable."}, status_code=404)
            audit_log(cur, actor=actor, action="api_key.renew", resource_type="api_key",
                      resource_id=str(key_pk),
                      payload={"key_id": row["key_id"], "label": row["label"], "owner_email": row["owner_email"],
                               "rotated": do_rotate, "expires_at": row["expires_at"].isoformat()},
                      ip=request.client.host if request.client else None)
            conn.commit()
    except Exception as e:
        conn.rollback()
        logger.error("api key renew failed: %s", e)
        raise HTTPException(400, "Renouvellement de la clé impossible.") from e
    finally:
        conn.close()
    return JSONResponse({"token": token, "label": row["label"], "rotated": do_rotate,
                         "expires_at": row["expires_at"].strftime("%d/%m/%Y")},
                        headers={"Cache-Control": "no-store"})


@router.post("/api-keys/{key_pk}/revoke")
@require_admin
async def api_keys_revoke(request: Request, key_pk: int):
    actor = getattr(request.state, "admin_session", {}) or {}
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            row = api_keys_svc.revoke(cur, key_pk, revoked_by=actor.get("email") or "")
            if not row:
                raise HTTPException(404, "Clé introuvable")
            audit_log(cur, actor=actor, action="api_key.revoke", resource_type="api_key",
                      resource_id=str(key_pk),
                      payload={"key_id": row["key_id"], "label": row["label"], "owner_email": row["owner_email"]},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse("/admin/api-keys?revoked=1", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _is_htmx(request: Request) -> bool:
    """La requête vient de htmx : elle attend un fragment, pas une page entière."""
    return request.headers.get("HX-Request") == "true"


@router.get("/cohorts", response_class=HTMLResponse)
@require_admin
async def cohorts_list(request: Request):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cohort_list = cohorts_svc.list_cohorts(cur)
        return templates.TemplateResponse(request, "cohorts.html", {
            "request": request, "cohorts": cohort_list,
        })
    finally:
        conn.close()


@router.get("/cohorts/keycloak-groups", response_class=HTMLResponse)
@require_admin
async def cohorts_keycloak_groups(request: Request, cohort_id: int | None = None):
    """Le sélecteur des groupes du realm, pour un formulaire de cohorte. Toujours 200 : il dit ce qui manque.

    Avec `cohort_id`, les groupes que la cohorte suit sont cochés ; ceux que la
    liste ne porte pas (disparus de Keycloak, ou au-delà de la troncature)
    restent proposés, pour qu'un enregistrement ne les retire pas en silence.
    """
    from starlette.concurrency import run_in_threadpool
    context = {"request": request, "message": None, "groups": [], "truncated": False,
               "selected_ids": set(), "selected_paths": set(), "unlisted": [], "include_subgroups": False}
    if not keycloak_groups.configured():
        context["message"] = cohorts_svc.KEYCLOAK_NOT_CONFIGURED
        return templates.TemplateResponse(request, "_keycloak_groups.html", context)
    followed = []
    if cohort_id is not None:
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cohort = cohorts_svc.get_cohort(cur, cohort_id)
        finally:
            conn.close()
        if cohort is not None and cohort["type"] == "keycloak_group":
            followed, context["include_subgroups"] = cohort["groups"], cohort["include_subgroups"]
    try:
        context["groups"], context["truncated"] = await run_in_threadpool(keycloak_groups.list_groups)
    except keycloak_groups.Unavailable as e:
        context["message"] = f"Les groupes n'ont pas pu être lus : {e} Réessayez plus tard."
        return templates.TemplateResponse(request, "_keycloak_groups.html", context)
    listed_ids = {group.id for group in context["groups"]}
    listed_paths = {group.path for group in context["groups"]}
    # Une ancienne config nomme son groupe par son seul chemin.
    context["selected_ids"] = {group["id"] for group in followed if group["id"]}
    context["selected_paths"] = {group["path"] for group in followed if not group["id"]}
    context["unlisted"] = [group for group in followed
                           if (group["id"] not in listed_ids if group["id"] else group["path"] not in listed_paths)]
    return templates.TemplateResponse(request, "_keycloak_groups.html", context)


async def _read_ticked_groups(config: dict) -> tuple[cohort_sync.Reading | None, str | None]:
    """(lecture, panne) des groupes cochés dans un formulaire, avant d'écrire quoi que ce soit.

    Un groupe que Keycloak ne connaît pas refuse la saisie (400). Keycloak en
    panne ne la refuse pas : la cohorte est enregistrée, jamais lue, et la
    panne est notée sur sa page.
    """
    from starlette.concurrency import run_in_threadpool
    try:
        reading = await run_in_threadpool(cohort_sync.read_groups, config)
    except keycloak_groups.Unavailable as e:
        return None, str(e)
    if reading.missing:
        raise HTTPException(400, f"Groupe introuvable dans Keycloak : {', '.join(reading.missing)}.")
    return reading, None


@router.post("/cohorts")
@require_admin
async def cohorts_create(request: Request, name: str = Form(...),
                         type: str = Form("manual"), description: str = Form(""),
                         members: str = Form(""), pattern: str = Form(""),
                         groups: list[str] = Form([]), include_subgroups: str = Form("")):
    if type not in cohorts_svc.CREATABLE_TYPES:
        raise HTTPException(400, "Cet écran crée des cohortes manuelles, par motif d'adresse "
                                 "ou par groupes Keycloak.")
    try:
        name = cohorts_svc.clean_name(name)
        config = None
        if type == "email_pattern":
            config = cohorts_svc.pattern_config(pattern)
        elif type == "keycloak_group":
            if not keycloak_groups.configured():
                raise cohorts_svc.CohortError(cohorts_svc.KEYCLOAK_NOT_CONFIGURED)
            config = cohorts_svc.groups_config(groups, bool(include_subgroups))
        parsed_members = cohorts_svc.parse_member_lines(members)
    except (cohorts_svc.CohortError, cohorts_svc.MemberError) as e:
        raise HTTPException(400, str(e)) from e
    if parsed_members and type == "keycloak_group":
        raise HTTPException(400, "Une cohorte Keycloak se crée sans membres : ajoutez-les ensuite sur sa page.")
    if parsed_members and type != "manual":
        raise HTTPException(400, "Une cohorte par motif d'adresse n'a pas de membres : "
                                 "le motif décide qui en fait partie.")
    reading = failure = None
    if type == "keycloak_group":
        reading, failure = await _read_ticked_groups(config)
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cohort_id = cohorts_svc.create_cohort(
                cur, name=name, description=description, type=type, config=config,
            )
            cohorts_svc.add_members(cur, cohort_id, parsed_members)
            if reading is not None:
                cohort_sync.apply(cur, cohort_id, reading, expected_config=config)
            elif failure is not None:
                cohort_sync.record_failure(cur, cohort_id, failure)

            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="cohort.create",
                      resource_type="cohort", resource_id=str(cohort_id),
                      payload={"name": name, "type": type},
                      ip=request.client.host if request.client else None)
            conn.commit()
            # htmx suivrait une redirection vers la page entière et la placerait
            # dans la liste (#184) : il reçoit la liste seule.
            if _is_htmx(request):
                return templates.TemplateResponse(request, "_cohort_list.html", {
                    "request": request, "cohorts": cohorts_svc.list_cohorts(cur),
                })
        return RedirectResponse("/admin/cohorts", status_code=303)
    except cohorts_svc.CohortError as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    except Exception as e:
        conn.rollback()
        logger.error("cohort create failed: %s", e)
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.get("/cohorts/{cohort_id}", response_class=HTMLResponse)
@require_admin
async def cohort_detail(request: Request, cohort_id: int, page: str = ""):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cohort = cohorts_svc.get_cohort(cur, cohort_id)
            if not cohort:
                raise HTTPException(404, "Cohorte non trouvee")
            context = _members_context(cur, cohort, page=_page_number(page))
            # La même adresse rend la page ou la seule région : un cache ne doit pas servir l'une pour l'autre.
            vary = {"Vary": "HX-Request"}
            if _is_htmx(request):
                return templates.TemplateResponse(request, "_cohort_members.html",
                                                  {"request": request, **context}, headers=vary)
            usage = cohorts_svc.cohort_usage(cur, cohort_id)
        return templates.TemplateResponse(request, "cohort_edit.html", {
            "request": request, **context, "usage": usage, "status_labels": cohorts_svc.STATUS_LABELS,
        }, headers=vary)
    finally:
        conn.close()


def _page_number(asked: str) -> int:
    """Le numéro de page demandé ; une valeur illisible vaut la première page."""
    try:
        return int(asked)
    except ValueError:
        return 1


def _members_context(cur, cohort: dict, *, flash: str | None = None, open_form: str | None = None,
                     page: int = 1) -> dict:
    """Ce que la région des membres affiche : une page d'adresses, précédée sur la première des lignes ignorées."""
    pages = cohorts_svc.members_page(cur, cohort["id"], page)
    members = pages.pop("members")
    if pages["page"] == 1:
        members = cohorts_svc.get_ignored_members(cur, cohort["id"]) + members
    context = {"cohort": cohort, "members": members, "pages": pages, "exclusions": [], "flash": flash,
               "open_form": open_form}
    if cohort["type"] == "keycloak_group":
        context.update(exclusions=cohorts_svc.list_exclusions(cur, cohort["id"]),
                       sync=cohort_sync.state(cur, cohort["id"]),
                       keycloak_configured=keycloak_groups.configured())
    return context


def _members_region(request: Request, cur, cohort_id: int, *, flash: str | None, open_form: str):
    """Réponse à htmx après un ajout ou un retrait : la région des membres à jour (#208)."""
    context = _members_context(cur, cohorts_svc.get_cohort(cur, cohort_id), flash=flash, open_form=open_form)
    return templates.TemplateResponse(request, "_cohort_members.html", {"request": request, **context})


def _plural(count: int, singular: str, plural: str) -> str:
    # En français, zéro s'accorde au singulier.
    return f"{count} {singular if count < 2 else plural}"


@router.post("/cohorts/{cohort_id}")
@require_admin
async def cohort_update(request: Request, cohort_id: int, name: str = Form(""),
                        description: str = Form(""), pattern: str | None = Form(None),
                        groups: list[str] = Form([]), include_subgroups: str = Form(""),
                        groups_loaded: str = Form("")):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            new_groups = reading = None
            cohort = cohorts_svc.get_cohort(cur, cohort_id) if groups_loaded else None
            # Aucune transaction ne reste ouverte pendant que Keycloak répond.
            conn.rollback()
            # Sans le sélecteur dans le formulaire (groups_loaded), les groupes restent ceux de la cohorte.
            if cohort is not None and cohort["type"] == "keycloak_group":
                ticked = cohorts_svc.groups_config(
                    groups, bool(include_subgroups),
                    followed_by_path={g["path"] for g in cohort["groups"] if not g["id"]})
                ticked_groups, ticked_subgroups = cohort_rules.keycloak_config(ticked)
                # Sans l'ordre : le sélecteur range en tête les groupes que Keycloak ne liste plus.
                same_groups = ({(g["id"], g["path"]) for g in ticked_groups}
                               == {(g["id"], g["path"]) for g in cohort["groups"]})
                if not same_groups or ticked_subgroups != cohort["include_subgroups"]:
                    reading, failure = await _read_ticked_groups(ticked)
                    if failure is not None:
                        # Enregistrés sans lecture, les nouveaux groupes laisseraient
                        # servir les membres des anciens jusqu'au retour de Keycloak.
                        raise HTTPException(400, "Keycloak n'a pas pu être lu, la cohorte n'est pas "
                                                 f"modifiée : {failure} Réessayez plus tard.")
                    new_groups = ticked
            change = cohorts_svc.update_cohort(cur, cohort_id, name=name, description=description,
                                               pattern=pattern, groups_config=new_groups)
            if change is None:
                raise HTTPException(404, "Cohorte non trouvée")
            if reading is not None:
                cohort_sync.apply(cur, cohort_id, reading, expected_config=new_groups)
            before, after = change
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="cohort.update",
                      resource_type="cohort", resource_id=str(cohort_id),
                      payload={"before": before, "after": after},
                      ip=request.client.host if request.client else None)
            conn.commit()
            if _is_htmx(request):
                context = {"request": request, "cohort": cohorts_svc.get_cohort(cur, cohort_id),
                           "flash": "Cohorte modifiée.", "oob": True}
                if reading is not None:
                    # Changer les groupes change les membres : leur région suit, hors de l'en-tête.
                    context.update(_members_context(cur, context["cohort"], flash=context["flash"]),
                                   members_oob=True)
                return templates.TemplateResponse(request, "_cohort_header.html", context)
        return RedirectResponse(f"/admin/cohorts/{cohort_id}", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    except cohorts_svc.CohortError as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    except Exception as e:
        conn.rollback()
        logger.error("cohort update failed: %s", e)
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/cohorts/{cohort_id}/members")
@require_admin
async def cohort_add_members(request: Request, cohort_id: int,
                             members: str = Form("")):
    try:
        parsed_members = cohorts_svc.parse_member_lines(members)
    except cohorts_svc.MemberError as e:
        raise HTTPException(400, str(e)) from e
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cohort = cohorts_svc.get_cohort(cur, cohort_id)
            if cohort is None:
                raise HTTPException(404, "Cohorte non trouvée")
            # Seule une cohorte à liste de membres se décide par eux : ajoutés à
            # une autre, ils n'admettraient personne (#187).
            if cohort["type"] not in cohort_rules.MEMBER_LIST_TYPES:
                raise HTTPException(409, "Seule une cohorte manuelle reçoit des membres : celle-ci "
                                         "décide de ses membres par sa règle.")
            count = cohorts_svc.add_members(cur, cohort_id, parsed_members)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="cohort.add_members",
                      resource_type="cohort", resource_id=str(cohort_id),
                      payload={"added": count},
                      ip=request.client.host if request.client else None)
            conn.commit()
            if _is_htmx(request):
                return _members_region(request, cur, cohort_id, open_form="add",
                                       flash=_plural(count, "membre ajouté.", "membres ajoutés."))
        return RedirectResponse(f"/admin/cohorts/{cohort_id}", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


def _removed(count: int) -> str:
    return _plural(count, "membre retiré.", "membres retirés.")


def _remove_members(request: Request, cohort_id: int, mode: str, remove):
    """Retrait commun aux trois gestes : `remove(cur)` renvoie (lignes retirées, message)."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            if cohorts_svc.get_cohort(cur, cohort_id) is None:
                raise HTTPException(404, "Cohorte non trouvée")
            removed, flash = remove(cur)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="cohort.remove_members",
                      resource_type="cohort", resource_id=str(cohort_id),
                      payload={"removed": removed, "mode": mode},
                      ip=request.client.host if request.client else None)
            conn.commit()
            if _is_htmx(request):
                return _members_region(request, cur, cohort_id, flash=flash, open_form=mode)
        return RedirectResponse(f"/admin/cohorts/{cohort_id}", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    except cohorts_svc.CohortError as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    except Exception as e:
        conn.rollback()
        logger.error("cohort member removal failed: %s", e)
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/cohorts/{cohort_id}/members/remove")
@require_admin
async def cohort_remove_members(request: Request, cohort_id: int, mode: str = Form(""),
                                addresses: str = Form(""), pattern: str = Form("")):
    if mode == "addresses":
        def remove(cur):
            removed, missing = cohorts_svc.remove_addresses(cur, cohort_id, addresses)
            flash = _removed(removed)
            if missing:
                flash += f" {_plural(len(missing), 'adresse introuvable', 'adresses introuvables')} : " \
                         + ", ".join(missing) + "."
            return removed, flash
    elif mode == "pattern":
        def remove(cur):
            removed = cohorts_svc.remove_matching(cur, cohort_id, pattern)
            return removed, _removed(removed)
    else:
        raise HTTPException(400, "Retrait : choisissez « Adresses » ou « Motif ».")
    return _remove_members(request, cohort_id, mode, remove)


@router.post("/cohorts/{cohort_id}/members/preview", response_class=HTMLResponse)
@require_admin
async def cohort_removal_preview(request: Request, cohort_id: int, pattern: str = Form("")):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cohort = cohorts_svc.get_cohort(cur, cohort_id)
            if cohort is None:
                raise HTTPException(404, "Cohorte non trouvée")
            try:
                matches = cohorts_svc.members_matching(cur, cohort_id, pattern)
            except cohorts_svc.CohortError as e:
                raise HTTPException(400, str(e)) from e
        return templates.TemplateResponse(request, "_cohort_removal_preview.html", {
            "request": request, "cohort": cohort, "pattern": pattern, "matches": matches,
        })
    finally:
        conn.close()


@router.post("/cohorts/{cohort_id}/members/remove-selected")
@require_admin
async def cohort_remove_selected(request: Request, cohort_id: int,
                                 selected: list[str] | None = Form(None)):
    def remove(cur):
        removed = cohorts_svc.remove_selected(cur, cohort_id, selected)
        return removed, _removed(removed)
    return _remove_members(request, cohort_id, "selection", remove)


@router.post("/cohorts/{cohort_id}/exclusions/reinstate")
@require_admin
async def cohort_reinstate(request: Request, cohort_id: int,
                           selected: list[str] | None = Form(None)):
    from starlette.concurrency import run_in_threadpool
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            if cohorts_svc.get_cohort(cur, cohort_id) is None:
                raise HTTPException(404, "Cohorte non trouvée")
            count = cohorts_svc.reinstate(cur, cohort_id, selected)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="cohort.reinstate_members",
                      resource_type="cohort", resource_id=str(cohort_id),
                      payload={"reinstated": count},
                      ip=request.client.host if request.client else None)
            conn.commit()
            flash = _plural(count, "adresse réintégrée.", "adresses réintégrées.")
            # Une adresse que Keycloak apporte ne revient qu'à une lecture : la faire tout de suite.
            if keycloak_groups.configured():
                read = await run_in_threadpool(cohort_sync.sync_cohort, conn, cohort_id)
                if read["status"] == "failed":
                    flash += (" Les adresses que Keycloak apporte reviendront à la prochaine lecture : "
                              + read["error"])
            if _is_htmx(request):
                return _members_region(request, cur, cohort_id, flash=flash, open_form="exclusions")
        return RedirectResponse(f"/admin/cohorts/{cohort_id}", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    except cohorts_svc.CohortError as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    except Exception as e:
        conn.rollback()
        logger.error("cohort reinstatement failed: %s", e)
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/cohorts/{cohort_id}/sync")
@require_admin
async def cohort_sync_now(request: Request, cohort_id: int):
    """Relit tout de suite les groupes de la cohorte dans Keycloak, sans attendre la lecture périodique."""
    from starlette.concurrency import run_in_threadpool
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cohort = cohorts_svc.get_cohort(cur, cohort_id)
            if cohort is None:
                raise HTTPException(404, "Cohorte non trouvée")
            if cohort["type"] != "keycloak_group":
                raise HTTPException(409, "Seule une cohorte Keycloak se synchronise.")
            if not cohort["groups"]:
                raise HTTPException(409, "Cette cohorte ne suit aucun groupe : cochez d'abord ses groupes.")
            if not keycloak_groups.configured():
                raise HTTPException(409, "Le compte de service Keycloak n'est pas configuré sur ce déploiement.")
            read = await run_in_threadpool(cohort_sync.sync_cohort, conn, cohort_id)
            flash = None
            if read["status"] == "done":
                actor = getattr(request.state, "admin_session", {})
                audit_log(cur, actor=actor, action="cohort.sync",
                          resource_type="cohort", resource_id=str(cohort_id),
                          payload={"entered": read["entered"], "left": read["left"], "missing": read["missing"]},
                          ip=request.client.host if request.client else None)
                conn.commit()
                flash = (f"Synchronisée : {_plural(read['entered'], 'entrée', 'entrées')}, "
                         f"{_plural(read['left'], 'sortie', 'sorties')}.")
            # Un échec n'a pas de message à part : l'état de lecture, dans la région, le dit avec sa date.
            if _is_htmx(request):
                return _members_region(request, cur, cohort_id, flash=flash, open_form="sync")
        return RedirectResponse(f"/admin/cohorts/{cohort_id}", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        logger.error("cohort sync failed: %s", e)
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.delete("/cohorts/{cohort_id}")
@require_admin
async def cohort_delete(request: Request, cohort_id: int):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            deleted = cohorts_svc.delete_cohort(cur, cohort_id)
            if deleted is None:
                raise HTTPException(404, "Cohorte non trouvée")
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="cohort.delete",
                      resource_type="cohort", resource_id=str(cohort_id),
                      payload=deleted,
                      ip=request.client.host if request.client else None)
            conn.commit()
        # htmx suivrait la redirection et placerait la liste dans le formulaire :
        # il fait changer de page au navigateur.
        if _is_htmx(request):
            return HTMLResponse("", headers={"HX-Redirect": "/admin/cohorts"})
        return RedirectResponse("/admin/cohorts", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    except cohorts_svc.CohortInUse as e:
        conn.rollback()
        raise HTTPException(409, str(e)) from e
    except Exception as e:
        conn.rollback()
        logger.error("cohort delete failed: %s", e)
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


# ─── Feature Flags ────────────────────────────────────────────────────────

@router.get("/flags", response_class=HTMLResponse)
@require_admin
async def flags_list(request: Request):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            flag_list = flags_svc.list_flags(cur)
            # Slugs pour le sélecteur « plugin » du formulaire de création
            cur.execute("SELECT slug FROM plugins WHERE status <> 'removed' ORDER BY slug")
            plugin_slugs = [row[0] for row in cur.fetchall()]
        return templates.TemplateResponse(request, "feature_flags.html", {
            "request": request, "flags": flag_list, "plugin_slugs": plugin_slugs,
        })
    finally:
        conn.close()


@router.post("/flags")
@require_admin
async def flags_create(request: Request, name: str = Form(...),
                       description: str = Form(""),
                       default_value: str = Form("transparent"),
                       plugin_slug: str = Form(""),
                       min_plugin_version: str = Form("")):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            flag_id = flags_svc.create_flag(
                cur, name=name, description=description,
                # Tri-état : 'true'=forcé ON, 'false'=forcé OFF, autre='transparent' (None).
                default_value={"true": True, "false": False}.get(default_value),
                plugin_slug=plugin_slug.strip(),
                min_plugin_version=min_plugin_version.strip() or None,
            )
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="flag.create",
                      resource_type="flag", resource_id=str(flag_id),
                      payload={"name": name, "default_value": default_value,
                               "plugin_slug": plugin_slug.strip(),
                               "min_plugin_version": min_plugin_version.strip() or None},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse("/admin/flags", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.get("/flags/{flag_id}", response_class=HTMLResponse)
@require_admin
async def flag_detail(request: Request, flag_id: int):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            flag = flags_svc.get_flag(cur, flag_id)
            if not flag:
                raise HTTPException(404, "Feature flag non trouve")
            overrides = flags_svc.get_flag_overrides(cur, flag_id)
            cohort_list = cohorts_svc.list_targetable_cohorts(cur)
        return templates.TemplateResponse(request, "flag_detail.html", {
            "request": request, "flag": flag, "overrides": overrides,
            "cohorts": cohort_list,
        })
    finally:
        conn.close()


@router.post("/flags/{flag_id}/default")
@require_admin
async def flag_update_default(request: Request, flag_id: int,
                              value: str = Form(...)):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            old_flag = flags_svc.get_flag(cur, flag_id)
            # Tri-état : 'true'=forcé ON, 'false'=forcé OFF, autre='transparent' (None).
            forced = {"true": True, "false": False}.get(value)
            flags_svc.update_flag_default(cur, flag_id, forced)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="flag.update",
                      resource_type="flag", resource_id=str(flag_id),
                      payload={"before": old_flag.get("default_value"), "after": forced},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/flags/{flag_id}", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/flags/{flag_id}/overrides")
@require_admin
async def flag_add_override(request: Request, flag_id: int,
                            cohort_id: int = Form(...),
                            value: str = Form("true"),
                            min_plugin_version: str = Form("")):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            flags_svc.create_override(
                cur, feature_id=flag_id, cohort_id=cohort_id,
                value=value == "true",
                min_plugin_version=min_plugin_version or None,
            )
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="flag.override.create",
                      resource_type="flag", resource_id=str(flag_id),
                      payload={"cohort_id": cohort_id, "value": value == "true"},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/flags/{flag_id}", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.delete("/flags/{flag_id}/overrides/{cohort_id}")
@require_admin
async def flag_delete_override(request: Request, flag_id: int, cohort_id: int):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            flags_svc.delete_override(cur, flag_id, cohort_id)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="flag.override.delete",
                      resource_type="flag", resource_id=str(flag_id),
                      payload={"cohort_id": cohort_id},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/flags/{flag_id}", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.delete("/flags/{flag_id}")
@require_admin
async def flag_delete(request: Request, flag_id: int):
    """Supprime un flag et ses overrides (miroir de cohort_delete)."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="flag.delete",
                      resource_type="flag", resource_id=str(flag_id),
                      ip=request.client.host if request.client else None)
            flags_svc.delete_flag(cur, flag_id)
            conn.commit()
        return RedirectResponse("/admin/flags", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


# ─── Artifacts ────────────────────────────────────────────────────────────

@router.get("/artifacts", response_class=HTMLResponse)
@require_admin
async def artifacts_list(request: Request):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            artifact_list = artifacts_svc.list_artifacts(cur)
        return templates.TemplateResponse(request, "artifacts.html", {
            "request": request, "artifacts": artifact_list,
        })
    finally:
        conn.close()


@router.post("/artifacts/upload")
@require_admin
async def artifact_upload(request: Request,
                          device_type: str = Form(...),
                          platform_variant: str = Form(""),
                          version: str = Form(...),
                          changelog_url: str = Form(""),
                          keep_bootstrap: str = Form(""),
                          binary: UploadFile = File(...)):
    # Validate extension
    error = artifacts_svc.validate_upload(binary.filename or "", binary.size or 0)
    if error:
        return HTMLResponse(f'<div class="dm-flash dm-flash--error">{error}</div>')

    data = await binary.read()
    if len(data) > artifacts_svc.MAX_UPLOAD_SIZE:
        return HTMLResponse('<div class="dm-flash dm-flash--error">Fichier trop volumineux (>100 Mo)</div>')

    # Liste de DM du paquet alignée sur l'instance avant le calcul d'empreinte (issue #133).
    bootstrap_info = None
    try:
        data, bootstrap_info = package_import.import_package(
            data, version=version, filename=binary.filename or "",
            keep_bootstrap=_form_truthy(keep_bootstrap))
    except (package_bootstrap.SignedPackageMismatch, package_import.PackageRefused) as e:
        return HTMLResponse(f'<div class="dm-flash dm-flash--error">{html.escape(str(e))}</div>')
    except zipfile.BadZipFile:
        logger.warning("artifact upload: archive illisible, stockée telle quelle")
    checksum = artifacts_svc.compute_checksum(data)

    # Store locally + push to DM API pods. Assainir chaque composant
    # utilisateur (device_type, version, filename) avant de construire le
    # chemin disque — cf. app/pathsafe.py.
    binaries_dir = os.getenv("DM_LOCAL_BINARIES_DIR", "/data/content/binaries")
    device_type = safe_segment(device_type, "device_type")
    version = safe_segment(version, "version")
    filename = safe_segment(binary.filename or f"upload-{version}.oxt", "filename")
    rel_path = f"{device_type}/{version}_{filename}"
    os.makedirs(safe_path_join(binaries_dir, device_type), exist_ok=True)
    local_path = safe_path_join(binaries_dir, rel_path)
    with open(local_path, "wb") as f:
        f.write(data)


    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            artifact_id = artifacts_svc.create_artifact(
                cur, device_type=device_type, platform_variant=platform_variant,
                version=version, s3_path=local_path, checksum=checksum,
                changelog_url=changelog_url or None, bootstrap_info=bootstrap_info,
            )
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="artifact.upload",
                      resource_type="artifact", resource_id=str(artifact_id),
                      payload={"device_type": device_type, "version": version, "checksum": checksum},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return HTMLResponse(
            f'<div class="dm-flash dm-flash--success">Artifact {device_type}/{version} uploade (ID: {artifact_id})</div>'
        )
    except Exception as e:
        conn.rollback()
        return HTMLResponse(f'<div class="dm-flash dm-flash--error">Erreur: {e}</div>')
    finally:
        conn.close()


@router.post("/artifacts/{artifact_id}/toggle")
@require_admin
async def artifact_toggle(request: Request, artifact_id: int,
                          is_active: str = Form("true")):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            artifacts_svc.toggle_artifact(cur, artifact_id, is_active == "true")
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="artifact.toggle",
                      resource_type="artifact", resource_id=str(artifact_id),
                      payload={"is_active": is_active == "true"},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse("/admin/artifacts", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


# ─── Campaigns ────────────────────────────────────────────────────────────

@router.get("/campaigns", response_class=HTMLResponse)
@require_admin
async def campaigns_list(request: Request, status: str = ""):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            campaign_list = campaigns_svc.list_campaigns(cur, status=status or None)
        return templates.TemplateResponse(request, "campaigns.html", {
            "request": request, "campaigns": campaign_list,
            "filters": {"status": status},
        })
    finally:
        conn.close()


@router.get("/campaigns/new", response_class=HTMLResponse)
@require_admin
async def campaign_new_form(request: Request):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            artifact_list = artifacts_svc.list_artifacts(cur)
            cohort_list = cohorts_svc.list_targetable_cohorts(cur)
        return templates.TemplateResponse(request, "campaign_new.html", {
            "request": request, "artifacts": artifact_list, "cohorts": cohort_list,
        })
    finally:
        conn.close()


@router.post("/campaigns")
@require_admin
async def campaign_create(request: Request,
                          name: str = Form(...),
                          description: str = Form(""),
                          artifact_id: str = Form(""),
                          rollback_artifact_id: str = Form(""),
                          target_cohort_id: str = Form(""),
                          urgency: str = Form("normal"),
                          deadline_at: str = Form(""),
                          start_status: str = Form("draft"),
                          is_experiment: bool = Form(False),
                          priority: int = Form(0)):
    conn = get_db_connection()
    try:
        actor = getattr(request.state, "admin_session", {})
        with conn.cursor() as cur:
            # Rattacher la campagne à son plugin, comme l'écran d'envoi et l'API
            # (issue #132). Sans plugin_id, elle n'était appariée que par le type
            # de l'artefact et n'apparaissait pas dans les déploiements du plugin.
            plugin_id = campaigns_svc.plugin_id_for_artifact(
                cur, int(artifact_id) if artifact_id else None)
            cohorts_svc.validate_campaign_cohort(cur, target_cohort_id, experiment=is_experiment)
            campaign_id = campaigns_svc.create_campaign(
                cur,
                name=name, description=description, type="plugin_update",
                artifact_id=int(artifact_id) if artifact_id else None,
                rollback_artifact_id=int(rollback_artifact_id) if rollback_artifact_id else None,
                target_cohort_id=int(target_cohort_id) if target_cohort_id else None,
                urgency=urgency,
                deadline_at=deadline_at or None,
                status=start_status,
                created_by=actor.get("email"),
                is_experiment=is_experiment,
                priority=priority,
                plugin_id=plugin_id,
            )
            audit_log(cur, actor=actor, action="campaign.create",
                      resource_type="campaign", resource_id=str(campaign_id),
                      payload={"name": name, "status": start_status},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/campaigns/{campaign_id}", status_code=303)
    except Exception as e:
        conn.rollback()
        logger.error("campaign create failed: %s", e)
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.get("/campaigns/{campaign_id}", response_class=HTMLResponse)
@require_admin
async def campaign_detail(request: Request, campaign_id: int):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            campaign = campaigns_svc.get_campaign(cur, campaign_id)
            if not campaign:
                raise HTTPException(404, "Campagne non trouvee")
            stats = campaigns_svc.get_campaign_stats(cur, campaign_id)
            events = campaigns_svc.get_campaign_events(cur, campaign_id)
            try:
                reach = campaigns_svc.campaign_reach(cur, campaign_id)
            except Exception:
                conn.rollback()
                logger.warning("campaign_reach indisponible pour %s", campaign_id, exc_info=True)
                reach = None
        return templates.TemplateResponse(request, "campaign_detail.html", {
            "request": request, "campaign": campaign, "stats": stats, "events": events,
            "reach": reach, "stage_to_widen": campaigns_svc.stage_to_widen(campaign),
        })
    finally:
        conn.close()


@router.get("/api/campaigns/{campaign_id}/stats", response_class=HTMLResponse)
@require_admin
async def api_campaign_stats(request: Request, campaign_id: int):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            s = campaigns_svc.get_campaign_stats(cur, campaign_id)
        error_class = "dm-metric-tile--error" if s["error_pct"] >= 10 else (
            "dm-metric-tile--warning" if s["error_pct"] > 2 else "")
        return HTMLResponse(f"""
        <div class="dm-grid-4" style="margin-top:1rem;">
            <div class="dm-metric-tile dm-metric-tile--success">
                <div style="font-size:1.5rem;font-weight:bold;">{s['updated']}/{s['total']}</div>
                <div style="font-size:0.875rem;">Mis a jour</div>
                <div class="dm-progress-bar" style="margin-top:0.5rem;"><div class="dm-progress-bar__fill" style="width:{s['progress_pct']}%;"></div></div>
            </div>
            <div class="dm-metric-tile {error_class}">
                <div style="font-size:1.5rem;font-weight:bold;">{s['error_pct']}%</div>
                <div style="font-size:0.875rem;">Taux erreur</div>
            </div>
            <div class="dm-metric-tile">
                <div style="font-size:1.5rem;font-weight:bold;">{s['notified']}</div>
                <div style="font-size:0.875rem;">Notifies</div>
            </div>
            <div class="dm-metric-tile">
                <div style="font-size:1.5rem;font-weight:bold;">{s['pending']}</div>
                <div style="font-size:0.875rem;">En attente</div>
            </div>
        </div>
        """)
    finally:
        conn.close()


def _campaign_action(campaign_id: int, new_status: str, action_name: str,
                     request: Request, redirect_prefix: str = "campaigns"):
    """Helper for campaign lifecycle actions."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            campaigns_svc.update_campaign_status(cur, campaign_id, new_status)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action=f"campaign.{action_name}",
                      resource_type="campaign", resource_id=str(campaign_id),
                      payload={"new_status": new_status},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/{redirect_prefix}/{campaign_id}", status_code=303)
    except campaigns_svc.FinishedStatusError as e:
        conn.rollback()
        raise HTTPException(409, str(e)) from e
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/campaigns/{campaign_id}/activate")
@require_admin
async def campaign_activate(request: Request, campaign_id: int):
    return _campaign_action(campaign_id, "active", "activate", request)


@router.post("/campaigns/{campaign_id}/pause")
@require_admin
async def campaign_pause(request: Request, campaign_id: int):
    return _campaign_action(campaign_id, "paused", "pause", request)


@router.post("/campaigns/{campaign_id}/resume")
@require_admin
async def campaign_resume(request: Request, campaign_id: int):
    return _campaign_action(campaign_id, "active", "resume", request)


@router.post("/campaigns/{campaign_id}/complete")
@require_admin
async def campaign_complete(request: Request, campaign_id: int):
    return _campaign_action(campaign_id, "completed", "complete", request)


@router.post("/campaigns/{campaign_id}/rollback")
@require_admin
async def campaign_rollback(request: Request, campaign_id: int):
    return _campaign_action(campaign_id, "rolled_back", "rollback", request)


@router.post("/campaigns/{campaign_id}/widen-stage")
@require_admin
async def campaign_widen_stage(request: Request, campaign_id: int, percent: str = Form("")):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            widened = campaigns_svc.widen_fixed_stage(cur, campaign_id, percent)
            if widened is None:
                raise HTTPException(404, "Campagne non trouvée")
            old, new, plugin_id = widened
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="campaign.widen_stage",
                      resource_type="campaign", resource_id=str(campaign_id),
                      payload={"from": old, "to": new, "plugin_id": plugin_id},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/campaigns/{campaign_id}", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    except campaigns_svc.StageError as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    except Exception as e:
        conn.rollback()
        logger.error("campaign widen stage failed: %s", e)
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


# ─── Deploy Wizard (Deploiement 1-2-3) ────────────────────────────────

DEVICE_TYPES = [
    {"id": "libreoffice", "label": "LibreOffice", "ext": ".oxt"},
    {"id": "matisse", "label": "Thunderbird (Matisse)", "ext": ".xpi"},
    # Thunderbird 31 : plugin distinct de matisse, car le DM range tout Thunderbird
    # < 78 dans la variante tb60 (issue #62). Le paquet le déclare dans dm-manifest.json.
    {"id": "pablo", "label": "Thunderbird 31 (Pablo)", "ext": ".xpi"},
    {"id": "firefox", "label": "Firefox", "ext": ".xpi"},
    {"id": "chrome", "label": "Chrome / Chromium", "ext": ".crx"},
    {"id": "edge", "label": "Microsoft Edge", "ext": ".crx"},
]
_DEVICE_TYPE_ALIASES = {"thunderbird": "matisse"}


@router.get("/deploy", response_class=HTMLResponse)
@require_admin
async def deploy_wizard(request: Request):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cohort_list = cohorts_svc.list_targetable_cohorts(cur)
            artifact_list = artifacts_svc.list_artifacts(cur)
            cur.execute("SELECT id, slug, name, device_type FROM plugins "
                        "WHERE status = 'active' ORDER BY device_type, name")
            catalog_plugins = [dict(zip(("id", "slug", "name", "device_type"), r, strict=False))
                               for r in cur.fetchall()]
        return templates.TemplateResponse(request, "deploy_wizard.html", {
            "request": request,
            "device_types": DEVICE_TYPES,
            "cohorts": cohort_list,
            "artifacts": artifact_list,
            "catalog_plugins": catalog_plugins,
            "mode": "wizard",
        })
    finally:
        conn.close()


@router.post("/api/deploy/extract-version")
@require_admin
async def api_extract_version(request: Request, binary: UploadFile | None = File(None),
                              signature: UploadFile | None = File(None),
                              plugin_id: str = Form(""), upload_id: str = Form("")):
    """Extract version from plugin package (ZIP: .xpi, .oxt, .crx).

    Rend aussi l'aperçu de l'import (clé `package` : nature, contrôle d'origine,
    refus éventuel) et ce que l'adaptation de la configuration remplacerait
    (clé `config`), sans rien stocker.

    Le paquet est le fichier joint (`binary`) ou, à défaut, un dépôt déjà fait
    côté serveur (`upload_id` : paquet tiré d'une release GitHub, issue #108),
    lu sans être consommé.
    """
    import io
    import re
    import zipfile

    if binary is not None:
        data = await binary.read()
        filename = binary.filename or ""
    elif upload_id:
        deposited = _read_upload(upload_id, consume=False)
        if not deposited:
            raise HTTPException(404, "Paquet introuvable : relancez l'import depuis GitHub.")
        data, filename = deposited
    else:
        raise HTTPException(400, "Missing binary file")
    version = None
    dm_manifest = None

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = zf.namelist()
            dm_manifest = _read_dm_manifest(zf)

            # dm-manifest.json — changelog[0].version (primary source)
            if dm_manifest:
                cl = dm_manifest.get("changelog")
                if isinstance(cl, list) and cl and isinstance(cl[0], dict):
                    version = cl[0].get("version") or None

            # .xpi / .crx — manifest.json
            if not version and "manifest.json" in names:
                manifest = json.loads(zf.read("manifest.json"))
                version = manifest.get("version")

            # .oxt — description.xml
            if not version and "description.xml" in names:
                desc = zf.read("description.xml").decode("utf-8", errors="replace")
                m = re.search(r'value="(\d+\.\d+(?:\.\d+)*)"', desc)
                if m:
                    version = m.group(1)

            # .oxt — META-INF/manifest.xml fallback (rare)
            if not version and "META-INF/manifest.xml" in names:
                meta = zf.read("META-INF/manifest.xml").decode("utf-8", errors="replace")
                m = re.search(r'version="(\d+\.\d+(?:\.\d+)*)"', meta)
                if m:
                    version = m.group(1)
    except zipfile.BadZipFile:
        pass

    source = "package" if version else "filename"

    # Fallback: extract from filename
    if not version:
        m = re.search(r'(\d+\.\d+(?:\.\d+)*)', filename)
        if m:
            version = m.group(1)

    # Validate format
    errors = []
    warnings = []
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    allowed_ext = {"oxt", "xpi", "crx"}
    file_size = len(data)
    is_valid_zip = False

    if ext not in allowed_ext:
        errors.append(f"Extension .{ext} non supportee (attendu: .oxt, .xpi, .crx)")
    if file_size == 0:
        errors.append("Fichier vide")
    elif file_size > 100 * 1024 * 1024:
        errors.append(f"Fichier trop volumineux ({file_size // (1024*1024)} Mo > 100 Mo)")

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf_check:
            is_valid_zip = True
            names = zf_check.namelist()
            if ext == "xpi" and "manifest.json" not in names:
                warnings.append("manifest.json absent du XPI")
            if ext == "oxt" and "META-INF/manifest.xml" not in names and "description.xml" not in names:
                warnings.append("description.xml et META-INF/manifest.xml absents du OXT")
    except zipfile.BadZipFile:
        errors.append("Le fichier n'est pas une archive ZIP valide")

    if not version and not errors:
        warnings.append("Version non detectee dans le package — saisie manuelle requise")

    # Device type: dm-manifest.json declaration first, package heuristics as fallback
    device_type = None
    release_notes = ""

    if dm_manifest:
        declared = dm_manifest.get("device_type")
        declared = _DEVICE_TYPE_ALIASES.get(declared, declared)
        if declared in {d["id"] for d in DEVICE_TYPES}:
            device_type = declared

    if device_type is None and ext == "oxt":
        device_type = "libreoffice"
    elif device_type is None and ext in ("xpi", "crx"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf2:
                if "manifest.json" in zf2.namelist():
                    mf = json.loads(zf2.read("manifest.json"))
                    bss = mf.get("browser_specific_settings", mf.get("applications", {}))
                    if bss.get("thunderbird") or "messenger" in json.dumps(mf.get("permissions", [])).lower():
                        device_type = "matisse"
                    elif ext == "crx":
                        device_type = "chrome"
                    elif bss.get("gecko") or ext == "xpi":
                        device_type = "firefox"
                    elif mf.get("manifest_version") == 3:
                        device_type = "chrome"
                    else:
                        device_type = "chrome" if ext == "crx" else "firefox"
                else:
                    device_type = "firefox" if ext == "xpi" else "chrome"
        except zipfile.BadZipFile:
            device_type = "firefox" if ext == "xpi" else "chrome"

    # Extract release notes from dm-manifest.json for the detected version
    if dm_manifest:
        for entry in dm_manifest.get("changelog") or []:
            if isinstance(entry, dict) and entry.get("version") == version:
                release_notes = "\n".join(f"- {c}" for c in entry.get("changes", []))
                break

    package_preview, config_preview = _import_preview(
        data, version=version or "", filename=filename, plugin_id=plugin_id,
        build_signature=await _signature_input(signature))

    return JSONResponse({
        "version": version or "",
        "source": source,
        "package": package_preview,
        "config": config_preview,
        "device_type": device_type,
        # Slug déclaré par le paquet : l'assistant présélectionne ce plugin (issue #62).
        "slug": str((dm_manifest or {}).get("slug") or "") if isinstance(dm_manifest, dict) else "",
        "valid": len(errors) == 0,
        "is_valid_zip": is_valid_zip,
        "file_size": file_size,
        "extension": ext,
        "errors": errors,
        "warnings": warnings,
        "release_notes": release_notes,
    })


def _host_target(min_host_version, max_host_version, platform_variant="") -> dict:
    """Bornes d'hôte d'un binaire envoyé et sa variante, vérifiées (400 sinon).

    {variant, min, max} : `variant` est celle donnée ou celle dérivée des bornes
    (app.services.host_bounds), sûre dans un nom de fichier.
    """
    try:
        low, high = host_bounds.normalize(min_host_version, max_host_version)
    except host_bounds.HostBoundsError as e:
        raise HTTPException(400, str(e)) from e
    variant = host_bounds.variant(platform_variant, low, high)
    if variant:
        variant = safe_segment(variant, "platform_variant")
    return {"variant": variant, "min": low, "max": high}


def _resolve_deploy_plugin(cur, device_type: str, plugin_id: str) -> dict | None:
    """Plugin du catalogue que vise un envoi par l'assistant de déploiement (issue #62).

    Choisi dans le formulaire, ou déduit quand un seul plugin actif porte ce type.
    Plusieurs plugins actifs de ce type sans choix : refus, plutôt que de rattacher
    le paquet au plus récent. Aucun : None (artefact sans plugin, comme avant).
    """
    plugin_id = (plugin_id or "").strip()
    if plugin_id:
        if not plugin_id.isdigit():
            raise HTTPException(400, "Plugin du catalogue invalide")
        cur.execute("SELECT id, slug FROM plugins WHERE id = %s AND device_type = %s AND status <> 'removed'",
                    (int(plugin_id), device_type))
        row = cur.fetchone()
        if not row:
            raise HTTPException(400, f"Ce plugin du catalogue n'est pas de type {device_type}.")
        return {"id": row[0], "slug": row[1]}
    cur.execute("SELECT id, slug FROM plugins WHERE device_type = %s AND status = 'active' ORDER BY id",
                (device_type,))
    rows = cur.fetchall()
    if len(rows) > 1:
        raise HTTPException(400, f"Plusieurs plugins du catalogue sont de type {device_type} "
                                 f"({', '.join(r[1] for r in rows)}) : choisissez le plugin.")
    return {"id": rows[0][0], "slug": rows[0][1]} if rows else None


@router.post("/deploy/create")
@require_admin
async def deploy_create(request: Request,
                        device_type: str = Form(...),
                        version: str = Form(...),
                        target_mode: str = Form("all"),
                        cohort_id: str = Form(""),
                        percent: str = Form("10"),
                        emails: str = Form(""),
                        deploy_type: str = Form("progressive"),
                        stage_hours: str = Form("24"),
                        name: str = Form(""),
                        rollback_artifact_id: str = Form(""),
                        confirm_overwrite: str = Form(""),
                        keep_bootstrap: str = Form(""),
                        confirm_ref: str = Form(""),
                        confirm_prerelease: str = Form(""),
                        adapt_config: str = Form("1"),
                        plugin_id: str = Form(""),
                        min_host_version: str = Form(""),
                        max_host_version: str = Form(""),
                        signature: UploadFile | None = File(None),
                        binary: UploadFile = File(...)):
    # 1. Upload artifact
    error = artifacts_svc.validate_upload(binary.filename or "", binary.size or 0)
    if error:
        raise HTTPException(400, error)
    # Plage de versions de l'hôte que ce binaire sert (facultative) : le paquet
    # Thunderbird 31 et le paquet Thunderbird 60 d'un même numéro coexistent.
    host = _host_target(min_host_version, max_host_version)

    data = await binary.read()
    if len(data) > artifacts_svc.MAX_UPLOAD_SIZE:
        raise HTTPException(400, "Fichier trop volumineux (>100 Mo)")

    # Plugin du catalogue visé (issue #62) : l'artefact, la campagne, le modèle de
    # configuration et le changelog sont les siens, pas ceux de tout le type.
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            deploy_plugin = _resolve_deploy_plugin(cur, device_type, plugin_id)
    finally:
        conn.close()
    _plugin_slug = deploy_plugin["slug"] if deploy_plugin else ""

    # Extract dm-config.json and dm-manifest.json from the package before stripping
    deploy_config_template = None
    deploy_dm_manifest = None
    config_report: list[dict] = []
    try:
        import zipfile
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            # « entry », pas « name » : la boucle écrasait le champ « Nom du
            # déploiement », et le fichier stocké prenait le nom de la dernière
            # entrée de l'archive (chemin inexistant dès qu'elle est dans un dossier).
            for entry in zf.namelist():
                basename = entry.rsplit("/", 1)[-1].lower()
                if basename in ("dm-config.json", "dm_config.json"):
                    raw = zf.read(entry).decode("utf-8", errors="replace")
                    deploy_config_template = json.loads(raw)
                    deploy_config_template, config_report = _adapt_package_config(
                        deploy_config_template, adapt_config)
                elif basename in ("dm-manifest.json", "dm_manifest.json"):
                    raw = zf.read(entry).decode("utf-8", errors="replace")
                    deploy_dm_manifest = json.loads(raw)
    except Exception:
        pass

    # Strip dm-config.json from the binary before storage (users shouldn't see placeholders)
    # et inscrire la liste de DM de l'instance (issue #133).
    _ext = os.path.splitext(binary.filename or "")[1] or ".oxt"
    # Fichier au nom du plugin quand il est connu : deux plugins de même type ne
    # s'écrasent pas sur disque, et le nom suit celui de la fiche du catalogue.
    _safe_name = (_plugin_slug or name or device_type).strip().lower().replace(" ", "-")
    _variant_part = f"-{host['variant']}" if host["variant"] else ""
    data, bootstrap_info = _prepare_package(
        data, keep_bootstrap, version=version, filename=f"{_safe_name}-{version}{_variant_part}{_ext}",
        build_signature=await _signature_input(signature), confirm_ref=confirm_ref)
    _note_config_report(bootstrap_info, config_report)

    checksum = artifacts_svc.compute_checksum(data)
    binaries_dir = os.getenv("DM_LOCAL_BINARIES_DIR", "/data/content/binaries")
    rel_path = f"{device_type}/{_safe_name}-{version}{_variant_part}{_ext}"
    local_path = f"{binaries_dir}/{rel_path}"

    conn = get_db_connection()
    try:
        actor = getattr(request.state, "admin_session", {})
        with conn.cursor() as cur:
            # Contrôles AVANT d'écrire le binaire (issue #132) : un refus ne doit
            # pas laisser sur disque un fichier que la base ne connaît pas.
            unreadable = unorderable_version_message(version)
            if unreadable:
                raise HTTPException(400, unreadable)
            # Pré-version en campagne ordinaire sur une production (issue #106).
            prerelease_warning = prerelease_campaign_message(version, os.getenv("DM_APP_ENV", ""))
            if prerelease_warning and not _form_truthy(confirm_prerelease):
                raise HTTPException(409, {"code": PRERELEASE_ORDINARY_CODE, "message": prerelease_warning})
            try:
                overwritten = artifacts_svc.check_overwrite(
                    cur, device_type=device_type, platform_variant=host["variant"], version=version,
                    checksum=checksum, confirmed=_form_truthy(confirm_overwrite),
                    plugin_id=deploy_plugin["id"] if deploy_plugin else None)
            except artifacts_svc.ArtifactConflict as e:
                raise HTTPException(409, str(e)) from e
            # 2. Cohort — cible incomplète refusée (cohorts_svc.resolve_deploy_target).
            try:
                target_cohort_id, fixed_percent = cohorts_svc.resolve_deploy_target(
                    cur, target_mode=target_mode, cohort_id=cohort_id,
                    percent=percent, emails=emails,
                    auto_name=f"auto-{device_type}-{version}",
                    auto_description="Auto-created",
                    progressive=deploy_type == "progressive")
            except cohorts_svc.TargetError as e:
                raise HTTPException(400, str(e)) from e

            os.makedirs(f"{binaries_dir}/{device_type}", exist_ok=True)
            with open(local_path, "wb") as f:
                f.write(data)
            artifact_id = artifacts_svc.create_artifact(
                cur, device_type=device_type, platform_variant=host["variant"],
                version=version, s3_path=local_path, checksum=checksum,
                bootstrap_info=bootstrap_info,
                plugin_id=deploy_plugin["id"] if deploy_plugin else None,
                min_host_version=host["min"], max_host_version=host["max"],
            )

            # 3. Campaign
            rollout_config = None
            urgency = "normal"
            if fixed_percent is not None:
                rollout_config = update_rules.fixed_stage_config(fixed_percent)
            elif deploy_type == "progressive":
                hours = max(1, int(stage_hours))
                rollout_config = {
                    "stages": [
                        {"percent": 5, "duration_hours": hours, "label": "Canary (5%)"},
                        {"percent": 25, "duration_hours": hours, "label": "Early adopters (25%)"},
                        {"percent": 50, "duration_hours": hours, "label": "Moitie (50%)"},
                        {"percent": 100, "duration_hours": 0, "label": "Deploiement complet"},
                    ]
                }
            else:
                urgency = "normal"

            campaign_name = name.strip() or f"MaJ {device_type} {version}"
            _deploy_plugin_id = deploy_plugin["id"] if deploy_plugin else None
            campaign_id = campaigns_svc.create_campaign(
                cur, name=campaign_name, type="plugin_update",
                artifact_id=artifact_id,
                rollback_artifact_id=int(rollback_artifact_id) if rollback_artifact_id else None,
                target_cohort_id=target_cohort_id,
                urgency=urgency, status="active",
                rollout_config=rollout_config,
                created_by=actor.get("email"),
                plugin_id=_deploy_plugin_id,
            )

            # Store dm-config.json template in the plugin record if extracted
            if deploy_config_template:
                # Le plugin visé seulement ; sans plugin résolu (aucun plugin actif
                # de ce type), repli historique sur les fiches de ce type.
                try:
                    if deploy_plugin:
                        cur.execute("UPDATE plugins SET config_template = %s WHERE id = %s",
                                    (json.dumps(deploy_config_template), deploy_plugin["id"]))
                    else:
                        cur.execute(
                            "UPDATE plugins SET config_template = %s WHERE device_type = %s AND status <> 'removed'",
                            (json.dumps(deploy_config_template), device_type),
                        )
                except Exception as ct_err:
                    logger.warning("deploy: config_template store failed: %s", ct_err)
                # Sans cette réconciliation, un upload via ce formulaire admin
                # (le cas des sites air-gap : DGX/prod-sdid) mettait le template
                # à jour mais laissait l'onglet Flags vide.
                if _plugin_slug:
                    _slug = _plugin_slug
                else:
                    try:
                        cur.execute(
                            "SELECT slug FROM plugins WHERE device_type = %s AND status <> 'removed' ORDER BY id DESC LIMIT 1",
                            (device_type,),
                        )
                        _row = cur.fetchone()
                        _slug = _row[0] if _row and _row[0] else device_type
                    except Exception:
                        _slug = device_type
                flags_svc.safe_reconcile_catalog(
                    cur, plugin_slug=_slug, template=deploy_config_template,
                    actor=actor, source="admin:deploy/create")

            # Store changelog from dm-manifest.json if present
            if deploy_dm_manifest:
                manifest_changelog = deploy_dm_manifest.get("changelog", [])
                if isinstance(manifest_changelog, list) and manifest_changelog:
                    try:
                        if deploy_plugin:
                            cur.execute("UPDATE plugins SET changelog = %s WHERE id = %s",
                                        (json.dumps(manifest_changelog), deploy_plugin["id"]))
                        else:
                            cur.execute(
                                "UPDATE plugins SET changelog = %s WHERE device_type = %s",
                                (json.dumps(manifest_changelog), device_type),
                            )
                    except Exception as cl_err:
                        logger.warning("deploy: changelog update failed: %s", cl_err)

            audit_log(cur, actor=actor, action="deploy.create",
                      resource_type="campaign", resource_id=str(campaign_id),
                      payload={"name": campaign_name, "device_type": device_type,
                               "version": version, "deploy_type": deploy_type,
                               "has_config_template": bool(deploy_config_template),
                               "binary_overwritten": overwritten,
                               "bootstrap": _bootstrap_audit(bootstrap_info)},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/deploy/{campaign_id}", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        logger.error("deploy create failed: %s", e)
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.get("/deploy/{campaign_id}", response_class=HTMLResponse)
@require_admin
async def deploy_tracking(request: Request, campaign_id: int):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            campaign = campaigns_svc.get_campaign(cur, campaign_id)
            if not campaign:
                raise HTTPException(404, "Deploiement non trouve")
            stats = campaigns_svc.get_campaign_stats(cur, campaign_id)
            events = campaigns_svc.get_campaign_events(cur, campaign_id, limit=10)
            # Resolve plugin info for icon display
            plugin = None
            pid = campaign.get("plugin_id")
            if pid:
                plugin = catalog_svc.get_plugin(cur, pid)
            if not plugin:
                # Fallback: find plugin by device_type
                dt = campaign.get("device_type", "")
                if dt:
                    cur.execute("SELECT * FROM plugins WHERE device_type = %s AND status = 'active' LIMIT 1", (dt,))
                    row = cur.fetchone()
                    if row:
                        cols = [d[0] for d in cur.description]
                        plugin = dict(zip(cols, row, strict=False))
        return templates.TemplateResponse(request, "deploy_wizard.html", {
            "request": request,
            "mode": "tracking",
            "campaign": campaign,
            "stats": stats,
            "events": events,
            "plugin": plugin,
        })
    finally:
        conn.close()


@router.get("/api/deploy/{campaign_id}/progress")
@require_admin
async def api_deploy_progress(request: Request, campaign_id: int):
    """JSON endpoint for real-time progress chart."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            campaign = campaigns_svc.get_campaign(cur, campaign_id)
            if not campaign:
                return JSONResponse({"error": "not found"}, status_code=404)
            stats = campaigns_svc.get_campaign_stats(cur, campaign_id)
            events = campaigns_svc.get_campaign_events(cur, campaign_id, limit=10)

        rollout_config = campaign.get("rollout_config")
        if isinstance(rollout_config, str):
            rollout_config = json.loads(rollout_config)
        stages = (rollout_config or {}).get("stages", [])

        created_at = campaign.get("created_at")
        fixed_percent = update_rules.fixed_stage_percent(rollout_config)
        if fixed_percent is not None and hasattr(created_at, "timestamp"):
            # Le graphique trace chaque palier sur sa durée. Celle d'un palier fixe
            # (cent ans, pour la version précédente) est ramenée à aujourd'hui.
            age_hours = (time.time() - created_at.timestamp()) / 3600
            stages = [{"percent": fixed_percent, "duration_hours": age_hours + 1, "label": "Palier fixe"}]
        created_iso = created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at)

        event_list = []
        for e in events:
            ts = e.get("updated_at")
            event_list.append({
                "email": e.get("email", ""),
                "status": e.get("status", ""),
                "version_before": e.get("version_before", ""),
                "version_after": e.get("version_after", ""),
                "updated_at": ts.isoformat() if hasattr(ts, "isoformat") else str(ts),
            })

        return JSONResponse({
            "campaign_id": campaign_id,
            "status": campaign.get("status"),
            "created_at": created_iso,
            "stages": stages,
            "stats": stats,
            "events": event_list,
        })
    finally:
        conn.close()


@router.post("/deploy/{campaign_id}/pause")
@require_admin
async def deploy_pause(request: Request, campaign_id: int):
    return _campaign_action(campaign_id, "paused", "pause", request, redirect_prefix="deploy")


@router.post("/deploy/{campaign_id}/resume")
@require_admin
async def deploy_resume(request: Request, campaign_id: int):
    return _campaign_action(campaign_id, "active", "resume", request, redirect_prefix="deploy")


@router.post("/deploy/{campaign_id}/abort")
@require_admin
async def deploy_abort(request: Request, campaign_id: int):
    return _campaign_action(campaign_id, "rolled_back", "rollback", request, redirect_prefix="deploy")


@router.post("/deploy/{campaign_id}/complete")
@require_admin
async def deploy_complete(request: Request, campaign_id: int):
    return _campaign_action(campaign_id, "completed", "complete", request, redirect_prefix="deploy")


# ─── Catalog ─────────────────────────────────────────────────────────────

PLUGIN_CATEGORIES = ["productivity", "security", "communication", "tools", "other"]


@router.get("/api/catalog/check-slug")
@require_admin
async def api_check_slug(request: Request, slug: str = ""):
    """Check if a slug is available and suggest alternatives if not."""
    import re
    slug = re.sub(r'[^a-z0-9]+', '-', slug.lower()).strip('-')
    if not slug:
        return JSONResponse({"available": False, "slug": "", "alternatives": []})
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM plugins WHERE slug = %s", (slug,))
            taken = cur.fetchone()[0] > 0
            alternatives = []
            if taken:
                for suffix in ["-2", "-v2", "-new", "-ext", "-pro"]:
                    candidate = slug + suffix
                    cur.execute("SELECT COUNT(*) FROM plugins WHERE slug = %s", (candidate,))
                    if cur.fetchone()[0] == 0:
                        alternatives.append(candidate)
                        if len(alternatives) >= 3:
                            break
        return JSONResponse({"available": not taken, "slug": slug, "alternatives": alternatives})
    finally:
        conn.close()

LLM_SUGGEST_PROMPT = """Tu es un assistant qui analyse un README ou le contenu d'un plugin pour pre-remplir une fiche de catalogue.

A partir du texte fourni, extrais les informations suivantes au format JSON strict (pas de markdown, pas de commentaires) :
{
  "name": "Nom du plugin (court, lisible)",
  "slug": "nom-en-kebab-case",
  "intent": "Proposition de valeur en 1-2 phrases",
  "description": "Description detaillee (2-5 phrases)",
  "key_features": ["Tag court 1", "Tag court 2", ...],  // tags metier courts (2-3 mots max) ex: "Redaction IA", "Mode hors-ligne", "SSO Keycloak"
  "category": "productivity|security|communication|tools|other",
  "device_type": "libreoffice|firefox|chrome|edge|matisse|pablo",
  "changelog": "Changelog extrait si present (format markdown), sinon vide"
}

Si tu ne trouves pas une info, mets une chaine vide ou une liste vide. Reponds uniquement avec le JSON."""


@retry_transient()
async def _call_llm_chat_completions(llm_url: str, llm_token: str, payload: dict, *, verify: bool = True) -> dict:
    """POST /chat/completions — retry bornée : contrairement à l'échange de
    code OIDC (usage unique), rejouer une génération LLM n'a pas d'effet de
    bord persistant à double-soumission."""
    async with httpx.AsyncClient(verify=verify, timeout=30) as client:
        r = await client.post(f"{llm_url}/chat/completions", json=payload,
                              headers={"Authorization": f"Bearer {llm_token}"})
        r.raise_for_status()
        return r.json()


# ─── Chunked upload (bypass WAF body size limits) ──────────────────────
# WAF corporate blocks multipart POST > ~2 MB. This endpoint receives
# file chunks of ≤512 KB each, stores them in /tmp, and returns an
# upload_id that catalog_create/version_upload use instead of the file.

import tempfile as _tempfile  # noqa: E402 (import local à l'endpoint chunked-upload)

_CHUNK_DIR = os.path.join(_tempfile.gettempdir(), "dm-upload-chunks")
_CHUNK_MAX_SIZE = 768 * 1024  # 768 KB per chunk (leaves room for headers)
_UPLOAD_MAX_AGE = 3600  # cleanup uploads older than 1h


@router.post("/api/upload-chunk")
@require_admin
async def api_upload_chunk(request: Request,
                           upload_id: str = Form(""),
                           chunk_index: int = Form(0),
                           total_chunks: int = Form(1),
                           filename: str = Form(""),
                           chunk: UploadFile = File(...)):
    """Receive a single chunk of a file upload. Returns upload_id."""
    # Generate upload_id on first chunk
    if not upload_id:
        upload_id = uuid.uuid4().hex[:16]

    # Défense en profondeur : upload_id est réémis par le client aux chunks
    # suivants, donc contrôlé par l'utilisateur — valider avant de l'utiliser
    # comme nom de répertoire (cf. app/pathsafe.py).
    upload_id = safe_segment(upload_id, "upload_id")
    upload_dir = safe_path_join(_CHUNK_DIR, upload_id)
    os.makedirs(upload_dir, exist_ok=True)

    # Save chunk
    data = await chunk.read()
    if len(data) > _CHUNK_MAX_SIZE:
        raise HTTPException(413, f"Chunk too large ({len(data)} > {_CHUNK_MAX_SIZE})")

    chunk_path = os.path.join(upload_dir, f"{chunk_index:06d}")
    with open(chunk_path, "wb") as f:
        f.write(data)

    # Save metadata
    meta_path = os.path.join(upload_dir, "_meta.json")
    meta = {"filename": filename, "total_chunks": total_chunks, "upload_id": upload_id}
    with open(meta_path, "w") as f:
        json.dump(meta, f)

    # Check if all chunks received
    received = len([f for f in os.listdir(upload_dir) if f != "_meta.json"])
    complete = received >= total_chunks

    return JSONResponse({
        "upload_id": upload_id,
        "chunk_index": chunk_index,
        "received": received,
        "total_chunks": total_chunks,
        "complete": complete,
    })


def _upload_dir(upload_id) -> str:
    """Dossier d'un dépôt. `upload_id` vient du client : validé avant de servir de chemin."""
    return safe_path_join(_CHUNK_DIR, safe_segment(str(upload_id or ""), "upload_id"))


def _upload_meta(upload_id) -> dict | None:
    """Métadonnées d'un dépôt (écrites par le serveur), ou None s'il n'existe pas."""
    meta_path = os.path.join(_upload_dir(upload_id), "_meta.json")
    if not os.path.isfile(meta_path):
        return None
    try:
        with open(meta_path) as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def _read_upload(upload_id, *, consume: bool) -> tuple[bytes, str] | None:
    """(octets, nom du fichier) d'un dépôt complet, ou None.

    `consume` : le dépôt est supprimé après lecture — sauf un dépôt « persistant »
    (paquet tiré de GitHub), qui doit survivre à l'aperçu et à un envoi refusé puis
    confirmé ; celui-là est retiré par `_discard_upload` une fois l'import abouti.
    """
    upload_dir = _upload_dir(upload_id)
    meta = _upload_meta(upload_id)
    if meta is None:
        return None

    chunks = sorted([f for f in os.listdir(upload_dir) if f != "_meta.json"])
    if len(chunks) < meta.get("total_chunks", 1):
        return None

    data = b""
    for chunk_name in chunks:
        with open(os.path.join(upload_dir, chunk_name), "rb") as f:
            data += f.read()

    if consume and not meta.get("persistent"):
        _discard_upload(upload_id)

    return data, meta.get("filename", "upload.bin")


def _reassemble_upload(upload_id: str) -> tuple[bytes, str] | None:
    """Reassemble chunks into a single file. Returns (data, filename) or None."""
    return _read_upload(upload_id, consume=True)


def _discard_upload(upload_id) -> None:
    import shutil
    shutil.rmtree(_upload_dir(upload_id), ignore_errors=True)


def _deposit_upload(data: bytes, filename: str, **extra) -> str:
    """Dépose côté serveur un paquet complet, là où `_reassemble_upload` le retrouvera.

    Sert l'import depuis GitHub (issue #108) : le paquet téléchargé par le DM suit
    ensuite la chaîne de l'envoi manuel, avec le même `upload_id`. Les octets sont
    écrits tels quels. `extra` (origine du paquet) reste côté serveur : ce que le
    navigateur renverra n'y change rien.
    """
    _purge_stale_deposits()
    upload_id = uuid.uuid4().hex
    upload_dir = _upload_dir(upload_id)
    os.makedirs(upload_dir, exist_ok=True)
    with open(os.path.join(upload_dir, "000000"), "wb") as f:
        f.write(data)
    meta = {"filename": filename, "total_chunks": 1, "upload_id": upload_id,
            "persistent": True, **extra}
    with open(os.path.join(upload_dir, "_meta.json"), "w") as f:
        json.dump(meta, f)
    return upload_id


def _purge_stale_deposits() -> None:
    """Retire les dépôts persistants abandonnés (assistant fermé sans envoyer)."""
    import shutil
    try:
        names = os.listdir(_CHUNK_DIR)
    except OSError:
        return
    limit = time.time() - _UPLOAD_MAX_AGE
    for name in names:
        meta_path = os.path.join(_CHUNK_DIR, name, "_meta.json")
        try:
            if os.path.getmtime(meta_path) >= limit:
                continue
            with open(meta_path) as f:
                persistent = bool(json.load(f).get("persistent"))
        except (OSError, ValueError, AttributeError):
            continue
        if persistent:
            shutil.rmtree(os.path.join(_CHUNK_DIR, name), ignore_errors=True)


def _upload_github_origin(upload_id, plugin_id: int) -> dict | None:
    """Release GitHub d'où vient ce dépôt, si le DM l'a tiré lui-même pour ce plugin.

    L'origine est lue dans les métadonnées écrites par le serveur à l'import, pas
    dans le corps de la requête : la provenance enregistrée ne se déclare pas.
    """
    meta = _upload_meta(upload_id) or {}
    origin = meta.get("github")
    if not isinstance(origin, dict):
        return None
    if meta.get("plugin_id") != plugin_id:
        raise HTTPException(400, "Ce paquet a été tiré de GitHub pour un autre plugin.")
    return origin


def _note_github_refusal(plugin_id: int, tag: str, message: str) -> None:
    """Rend visible sur la fiche le refus d'un paquet tiré de GitHub. Jamais bloquant."""
    try:
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                github_svc.mark_release(cur, plugin_id, tag, github_svc.STATE_REFUSED, message)
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.warning("refus d'import GitHub non noté pour le plugin %s", plugin_id, exc_info=True)


@router.post("/api/catalog/suggest")
@require_admin
async def api_catalog_suggest(request: Request):
    """Use LLM to suggest catalog fields from README and/or plugin content.

    Durci (audit Advens) : I/O réseau non bloquantes (httpx async) et parsing
    zip déporté en threadpool — l'event-loop ne gèle plus, donc la liveness
    probe /livez reste répondante même sous charge (plus de kill 137). Anti-SSRF
    sur readme_url, bornes anti zip-bomb, parsing LLM défensif sans fuite, rate
    limit optionnel, et audit de l'endpoint.
    """
    import base64 as _b64

    from starlette.concurrency import run_in_threadpool

    from .suggest_utils import (
        extract_suggestion_json,
        parse_plugin_zip,
        rate_limit_ok,
        sanitize_suggestion,
        validate_public_url,
    )

    def _tls_verify() -> bool:
        return os.getenv("DM_TLS_VERIFY", "true").strip().lower() not in ("false", "0", "no", "off")

    # Anti-matraquage (OFF par défaut ; activable via DM_RATELIMIT_ENABLED)
    client_ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
                 or (request.client.host if request.client else "unknown"))
    if settings.ratelimit_enabled and not rate_limit_ok(
        f"suggest:{client_ip}", settings.ratelimit_suggest_per_min, 60
    ):
        return JSONResponse({"error": "Trop de requêtes, réessayez plus tard"}, status_code=429)

    actor = getattr(request.state, "admin_session", {}) or {}

    def _icon_data_url(icon_data, icon_filename):
        ext = icon_filename.rsplit(".", 1)[-1].lower()
        mime = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                "svg": "image/svg+xml", "webp": "image/webp"}.get(ext, "image/png")
        return f"data:{mime};base64,{_b64.b64encode(icon_data).decode()}"

    def _audit(source: str):
        try:
            conn = get_db_connection()
            try:
                with conn.cursor() as cur:
                    audit_log(cur, actor=actor, action="catalog.suggest",
                              resource_type="catalog", resource_id=source, ip=client_ip)
                conn.commit()
            finally:
                conn.close()
        except Exception as e:  # l'audit ne doit jamais casser la réponse
            logger.warning("audit catalog.suggest failed: %s", e)

    form = await request.form()
    texts = []

    # 1. README from file upload
    readme_file = form.get("readme_file")
    if readme_file and getattr(readme_file, "filename", None):
        data = await readme_file.read()
        texts.append(f"=== README ({readme_file.filename}) ===\n" + data.decode("utf-8", errors="replace")[:15000])

    # 2. README from URL — anti-SSRF (valide la cible) + fetch async borné
    readme_url = str(form.get("readme_url", "")).strip()
    if readme_url:
        safe_url = validate_public_url(readme_url)  # lève 400 si interne/scheme interdit
        try:
            async with httpx.AsyncClient(verify=_tls_verify(), timeout=10,
                                         follow_redirects=False) as client:
                resp = await client.get(safe_url)
            texts.append("=== README (URL) ===\n" + resp.text[:15000])
        except Exception:
            texts.append("=== README URL error ===")  # pas de détail interne reflété

    # 3. Plugin file — parsing zip borné, déporté hors event-loop
    plugin_file = form.get("plugin_file")
    parsed: dict = {}
    if plugin_file and getattr(plugin_file, "filename", None):
        pdata = await plugin_file.read()
        parsed = await run_in_threadpool(parse_plugin_zip, pdata)
        if parsed.get("extracted"):
            texts.append(f"=== Plugin ({plugin_file.filename}) ===\n" + "\n\n".join(parsed["extracted"]))

    has_readme = parsed.get("has_readme", False)
    has_manifest = parsed.get("has_manifest", False)
    has_config_template = parsed.get("has_config_template", False)
    dm_manifest = parsed.get("dm_manifest")
    config_template = parsed.get("config_template")
    oxt_version = parsed.get("oxt_version", "")
    oxt_identifier = parsed.get("oxt_identifier", "")
    icon_data = parsed.get("icon_data")
    icon_filename = parsed.get("icon_filename")

    # If dm-manifest.json found, use it directly as suggestion (skip LLM)
    if has_manifest and dm_manifest:
        suggestion = {
            "slug": dm_manifest.get("slug", ""),
            "name": dm_manifest.get("name", ""),
            "description": dm_manifest.get("description", ""),
            "intent": dm_manifest.get("intent", ""),
            "device_type": dm_manifest.get("device_type", "libreoffice"),
            "category": dm_manifest.get("category", "productivity"),
            "publisher": dm_manifest.get("publisher", ""),
            "visibility": dm_manifest.get("visibility", "public"),
            "homepage_url": dm_manifest.get("homepage_url", ""),
            "support_email": dm_manifest.get("support_email", ""),
            "icon_url": dm_manifest.get("icon_url", ""),
            "doc_url": dm_manifest.get("doc_url", ""),
            "license": dm_manifest.get("license", ""),
            "key_features": dm_manifest.get("key_features", []),
            "changelog": dm_manifest.get("changelog", []),
            "_has_readme": has_readme,
            "_has_manifest": True,
            "_has_config_template": has_config_template,
            "_source": "dm-manifest.json",
        }
        if oxt_version:
            suggestion["oxt_version"] = oxt_version
        if oxt_identifier:
            suggestion["oxt_identifier"] = oxt_identifier
        if config_template:
            suggestion["config_template"] = config_template
        if icon_data and icon_filename:
            suggestion["icon_url"] = suggestion["icon_data_url"] = _icon_data_url(icon_data, icon_filename)
        _audit("dm-manifest.json")
        return JSONResponse(sanitize_suggestion(suggestion))

    if not texts:
        return JSONResponse({"error": "Aucune source fournie"}, status_code=400)

    combined = "\n\n".join(texts)[:20000]

    # Call LLM (OpenAI-compatible) — async, non bloquant
    llm_url = os.getenv("LLM_BASE_URL", "").rstrip("/")
    llm_token = os.getenv("LLM_API_TOKEN", "")
    llm_model = os.getenv("DEFAULT_MODEL_NAME", "gpt-oss-120b")

    if not llm_url or not llm_token:
        return JSONResponse({"error": "LLM non configure (LLM_BASE_URL / LLM_API_TOKEN)"}, status_code=503)

    payload = {
        "model": llm_model,
        "messages": [
            {"role": "system", "content": LLM_SUGGEST_PROMPT},
            {"role": "user", "content": combined},
        ],
        "temperature": 0.2,
        "max_tokens": 2000,
    }
    try:
        result = await _call_llm_chat_completions(llm_url, llm_token, payload, verify=_tls_verify())
        content = result["choices"][0]["message"]["content"]
        suggestion = extract_suggestion_json(content)  # défensif, jamais d'IndexError
    except Exception as e:
        # Détail en log (côté serveur), message GÉNÉRIQUE au client (anti fuite).
        logger.warning("LLM suggest failed: %s", e)
        return JSONResponse({"error": "Réponse du modèle invalide ou indisponible"}, status_code=502)

    suggestion["_has_readme"] = has_readme
    suggestion["_has_config_template"] = has_config_template
    if oxt_version:
        suggestion["oxt_version"] = oxt_version
    if oxt_identifier:
        suggestion["oxt_identifier"] = oxt_identifier
    if config_template:
        suggestion["config_template"] = config_template
    if icon_data and icon_filename:
        suggestion["icon_url"] = suggestion["icon_data_url"] = _icon_data_url(icon_data, icon_filename)
    _audit("llm")
    return JSONResponse(sanitize_suggestion(suggestion))


@router.post("/catalog/purge-removed")
@require_admin
async def catalog_purge_removed(request: Request):
    """Permanently delete all plugins in 'removed' status."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            count = catalog_svc.purge_removed(cur)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="plugin.purge_removed",
                      resource_type="plugin", resource_id="*",
                      payload={"deleted_count": count},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog?purged={count}", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.get("/catalog", response_class=HTMLResponse)
@require_admin
async def catalog_list(request: Request, status: str = "", device_type: str = "",
                       category: str = ""):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            plugins = catalog_svc.list_plugins(
                cur, status=status or None, device_type=device_type or None,
                category=category or None,
            )
        return templates.TemplateResponse(request, "catalog.html", {
            "request": request, "plugins": plugins,
            "categories": PLUGIN_CATEGORIES,
            "filters": {"status": status, "device_type": device_type, "category": category},
        })
    finally:
        conn.close()


@router.get("/catalog/new", response_class=HTMLResponse)
@require_admin
async def catalog_new(request: Request):
    # Provide real env var values for config preview substitutions
    sub_vars = [
        "LLM_BASE_URL", "DEFAULT_MODEL_NAME", "LLM_API_TOKEN",
        "KEYCLOAK_ISSUER_URL", "KEYCLOAK_REALM", "KEYCLOAK_CLIENT_ID",
        "KEYCLOAK_REDIRECT_URI", "KEYCLOAK_ALLOWED_REDIRECT_URI",
        "PUBLIC_BASE_URL", "TELEMETRY_SALT",
        # Tokens consommés par le template de l'extension navigateur (DM-2)
        "API_BASE", "RELAY_ASSISTANT_BASE_URL", "COMPTE_RENDU_URL",
        "COMU_URL", "TELEMETRY_ENDPOINT", "TELEMETRY_KEY",
    ]
    from app.services.crypto import is_sensitive_key, mask_secret
    substitution_values = {}
    for var in sub_vars:
        val = os.getenv(var, "")
        if is_sensitive_key(var) and val:
            substitution_values[var] = mask_secret(val)
        else:
            substitution_values[var] = val
    return templates.TemplateResponse(request, "catalog_plugin_new.html", {
        "request": request,
        "device_types": DEVICE_TYPES,
        "categories": PLUGIN_CATEGORIES,
        "substitution_values": substitution_values,
    })


@router.post("/catalog")
@require_admin
async def catalog_create(request: Request):
    """Create a new catalog plugin. Accepts both JSON and multipart form data."""
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        body = await request.json()
        slug = body.get("slug", "")
        name = body.get("name", "")
        description = body.get("description", "")
        intent = body.get("intent", "")
        key_features = body.get("key_features", "")
        changelog = body.get("changelog", "")
        device_type = body.get("device_type", "libreoffice")
        category = body.get("category", "productivity")
        icon_url = body.get("icon_url", "")
        icon_upload_id = body.get("icon_upload_id", "")
        homepage_url = body.get("homepage_url", "")
        doc_url = body.get("doc_url", "")
        support_email = body.get("support_email", "")
        publisher = body.get("publisher", "DNUM")
        visibility = body.get("visibility", "public")
        license = body.get("license", "")
        config_template = body.get("config_template", "")
        alias = body.get("alias", "")
        initial_version = body.get("initial_version", "")
        initial_release_notes = body.get("initial_release_notes", "")
        upload_id = body.get("upload_id", "")
        binary = None
    else:
        form = await request.form()
        slug = form.get("slug", "")
        name = form.get("name", "")
        description = form.get("description", "")
        intent = form.get("intent", "")
        key_features = form.get("key_features", "")
        changelog = form.get("changelog", "")
        device_type = form.get("device_type", "libreoffice")
        category = form.get("category", "productivity")
        icon_url = form.get("icon_url", "")
        icon_upload_id = form.get("icon_upload_id", "")
        homepage_url = form.get("homepage_url", "")
        doc_url = form.get("doc_url", "")
        support_email = form.get("support_email", "")
        publisher = form.get("publisher", "DNUM")
        visibility = form.get("visibility", "public")
        license = form.get("license", "")
        config_template = form.get("config_template", "")
        alias = form.get("alias", "")
        initial_version = form.get("initial_version", "")
        initial_release_notes = form.get("initial_release_notes", "")
        upload_id = form.get("upload_id", "")
        binary = form.get("binary")
        if binary and not hasattr(binary, "read"):
            binary = None
    features = [f.strip() for f in key_features.split(",") if f.strip()] if key_features else []
    # Parse changelog: accept JSON array or markdown text
    parsed_changelog = None
    if changelog and changelog.strip():
        try:
            parsed_changelog = json.loads(changelog)
        except (json.JSONDecodeError, ValueError):
            # Store markdown as a single-entry changelog
            parsed_changelog = [{"version": "0.0.0", "changes": [changelog.strip()]}]
    # Parse config_template JSON if provided (from dm-config.json extraction)
    parsed_template = None
    if config_template and config_template.strip():
        try:
            parsed_template = json.loads(config_template)
            parsed_template = _apply_platform_defaults(parsed_template)
        except json.JSONDecodeError:
            logger.warning("Invalid config_template JSON in create form, ignoring")
    # Resolve icon from chunked upload if provided
    if icon_upload_id:
        icon_result = _reassemble_upload(icon_upload_id)
        if icon_result:
            icon_data, icon_filename = icon_result
            import base64 as _b64
            mime = "image/png"
            if icon_filename.endswith(".svg"):
                mime = "image/svg+xml"
            elif icon_filename.endswith(".jpg") or icon_filename.endswith(".jpeg"):
                mime = "image/jpeg"
            icon_url = f"data:{mime};base64,{_b64.b64encode(icon_data).decode()}"

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            plugin_id = catalog_svc.create_plugin(
                cur, slug=slug, name=name, description=description,
                intent=intent, key_features=features, changelog=json.dumps(parsed_changelog or []),
                device_type=device_type, category=category, icon_url=icon_url,
                homepage_url=homepage_url, doc_url=doc_url, support_email=support_email,
                license=license, publisher=publisher, visibility=visibility,
                config_template=parsed_template,
            )
            actor = getattr(request.state, "admin_session", {})
            # Le template arrive ici en champ de formulaire (extrait du
            # dm-config.json côté front à la création du plugin) : même contrat
            # que tous les autres chemins d'import — peupler l'onglet Flags.
            if parsed_template:
                flags_svc.safe_reconcile_catalog(
                    cur, plugin_slug=slug or device_type, template=parsed_template,
                    actor=actor, source="admin:catalog-create")
            # Create alias if provided
            if alias and alias.strip():
                try:
                    cur.execute(
                        "INSERT INTO plugin_aliases (alias, plugin_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (alias.strip().lower(), plugin_id),
                    )
                except Exception:
                    logger.warning("alias creation failed for %s", alias)
            # Auto-create initial version + artifact if binary provided
            # Support both direct upload (binary field) and chunked upload (upload_id)
            version_created = ""
            bin_data = None
            bin_filename = ""
            if upload_id:
                # Reassemble from chunks (WAF bypass)
                result = _reassemble_upload(upload_id)
                if result:
                    bin_data, bin_filename = result
            elif binary and hasattr(binary, 'read') and hasattr(binary, 'filename') and binary.filename:
                bin_data = await binary.read()
                bin_filename = binary.filename

            if initial_version and bin_data:
                try:
                    # Paquet signé à la liste divergente : refusé ici (pas de
                    # confirmation sur ce formulaire) ; l'envoyer par « Nouvelle version ».
                    # Normalize filename to {slug}-{version}.{ext} for consistent download URLs
                    _ext = os.path.splitext(bin_filename)[1] or ".oxt"
                    norm_filename = f"{slug}-{initial_version}{_ext}"
                    # Pas de champ de signature sur ce formulaire : en politique
                    # « require », le paquet est refusé ici ; l'envoyer par « Nouvelle version ».
                    bin_data, bootstrap_info = package_import.import_package(
                        bin_data, slug=slug, version=initial_version, filename=norm_filename)
                    checksum = artifacts_svc.compute_checksum(bin_data)
                    binaries_dir = os.getenv("DM_LOCAL_BINARIES_DIR", "/data/content/binaries")
                    rel_path = f"{device_type}/{norm_filename}"
                    os.makedirs(f"{binaries_dir}/{device_type}", exist_ok=True)
                    local_path = f"{binaries_dir}/{rel_path}"
                    with open(local_path, "wb") as f:
                        f.write(bin_data)
                    artifact_id = artifacts_svc.create_artifact(
                        cur, device_type=device_type, platform_variant="",
                        version=initial_version, s3_path=local_path, checksum=checksum,
                        bootstrap_info=bootstrap_info, plugin_id=plugin_id,
                    )
                    catalog_svc.create_version(
                        cur, plugin_id=plugin_id, version=initial_version,
                        artifact_id=artifact_id,
                        release_notes=initial_release_notes,
                        download_url="", distribution_mode="managed",
                        min_host_version="", max_host_version="",
                        status="published",
                    )
                    version_created = initial_version
                except (package_import.PackageRefused, package_bootstrap.SignedPackageMismatch) as refused:
                    # Un paquet refusé n'est pas une panne : rien n'est créé, et
                    # l'administrateur lit pourquoi (au lieu d'un plugin sans version).
                    raise HTTPException(422, str(refused)) from refused
                except Exception as ver_err:
                    logger.warning("auto-version creation failed: %s", ver_err)

            audit_log(cur, actor=actor, action="plugin.create",
                      resource_type="plugin", resource_id=str(plugin_id),
                      payload={"slug": slug, "name": name, "alias": alias,
                               "initial_version": version_created},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?created=1", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        logger.error("plugin create failed: %s", e)
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.get("/catalog/{plugin_id}", response_class=HTMLResponse)
@require_admin
async def catalog_plugin_detail(request: Request, plugin_id: int, tab: str = "versions",
                                bootstrap_notice: int = 0):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            plugin = catalog_svc.get_plugin(cur, plugin_id)
            if not plugin:
                raise HTTPException(404, "Plugin non trouve")
            versions = catalog_svc.list_versions(cur, plugin_id)
            _instance_dm = package_bootstrap.instance_urls()
            _bootstrap_notice = None
            _public_base = (os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/")
            # Un binaire par plage de versions de l'hôte : listés sous la version,
            # avec leurs bornes, dès qu'au moins un est borné.
            _binaries = catalog_svc.list_version_binaries(cur, [_v["id"] for _v in versions])
            _host = host_bounds.host_name(plugin.get("device_type"))
            _is_browser = browser_variants.is_browser(plugin.get("device_type"))
            for _v in versions:
                _bins = _binaries.get(_v["id"], [])
                if _is_browser:
                    # Extension de navigateur : un binaire par moteur (.crx, .xpi), toujours listés.
                    for b in _bins:
                        b["host_label"] = browser_variants.label(b["platform_variant"]) or "sans variante"
                    _v["host_binaries"] = _bins
                    _v["browser_missing"] = browser_variants.missing(b["platform_variant"] for b in _bins)
                elif any(b["min_host_version"] or b["max_host_version"] for b in _bins):
                    for b in _bins:
                        b["host_label"] = (host_bounds.label(b["min_host_version"], b["max_host_version"], _host)
                                           or f"{_host} : toutes versions")
                    _v["host_binaries"] = _bins
                else:
                    _v["host_binaries"] = []
                # Nature, origine et signature du paquet (issue #106, ADR-0006).
                _v["nature"] = version_nature(_v.get("version"))
                _v["nature_label"] = nature_label(_v["nature"])
                _v["origin"] = _origin_view(_v.get("provenance"), _v.get("signed"))
                _v["trial_link"] = (f"{_public_base}/catalog/{plugin['slug']}?exp={urllib.parse.quote(_v['tag'])}"
                                    if _v.get("tag") and _v.get("status") == "experimental" else "")
                _v["diffusion"] = []
                # Forme non reconnue : aucune campagne ordinaire ne la servira (issue #132).
                _v["unorderable"] = unorderable_version_message(_v.get("version")) is not None
                # Liste de DM que porte le paquet (issue #133) : relevée à l'envoi ;
                # pour un paquet antérieur, lue dans le fichier s'il est sur ce disque.
                try:
                    _v["bootstrap"] = package_bootstrap.describe(
                        _v.get("bootstrap_info") or package_bootstrap.inspect_file(_v.get("s3_path")),
                        _instance_dm)
                except Exception:
                    logger.warning("relevé de liste de DM indisponible pour la version %s",
                                   _v.get("version"), exc_info=True)
                    _v["bootstrap"] = None
                if bootstrap_notice and _v.get("id") == bootstrap_notice:
                    _bootstrap_notice = _v["bootstrap"]
            try:
                general_version = catalog_svc.get_general_version(cur, plugin_id)
            except Exception:
                # Schéma pas encore à jour (colonne absente) : la page reste lisible.
                conn.rollback()
                general_version = None
            stats = catalog_svc.get_plugin_stats(cur, plugin_id)
            installations = catalog_svc.list_installations(cur, plugin_id, limit=20)
            artifact_list = artifacts_svc.list_artifacts(cur)
            # Env overrides
            cur.execute("""
                SELECT * FROM plugin_env_overrides WHERE plugin_id = %s
                ORDER BY environment, key
            """, (plugin_id,))
            env_cols = [d[0] for d in cur.description]
            env_overrides = [dict(zip(env_cols, r, strict=False)) for r in cur.fetchall()]
            # Keycloak clients
            kc_clients = keycloak_svc.get_plugin_clients(cur, plugin_id)
            all_kc_clients = keycloak_svc.list_clients(cur)
            kc_defaults = keycloak_svc.get_defaults()
            # Waitlist
            cur.execute("""
                SELECT * FROM plugin_waitlist WHERE plugin_id = %s
                ORDER BY created_at DESC LIMIT 50
            """, (plugin_id,))
            wl_cols = [d[0] for d in cur.description]
            waitlist = [dict(zip(wl_cols, r, strict=False)) for r in cur.fetchall()]
            # Aliases
            cur.execute("SELECT alias FROM plugin_aliases WHERE plugin_id = %s ORDER BY alias", (plugin_id,))
            aliases = [r[0] for r in cur.fetchall()]
            # Releases disponibles sur GitHub (issue #108) : lecture du relevé tenu
            # par le worker, aucun appel réseau ici.
            try:
                github = github_svc.view(cur, plugin)
            except Exception:
                # Schéma pas encore à jour (tables absentes) : la page reste lisible.
                conn.rollback()
                logger.warning("relevé GitHub indisponible pour le plugin %s", plugin_id, exc_info=True)
                github = None
        features = plugin.get("key_features") or []
        if isinstance(features, str):
            features = json.loads(features)
        # Prepare config_template for the Configuration tab
        ct = plugin.get("config_template")
        if ct and isinstance(ct, str):
            try:
                ct = json.loads(ct)
            except (json.JSONDecodeError, TypeError):
                ct = None
        config_template_json = json.dumps(ct, indent=2, ensure_ascii=False) if ct else ""
        # Format changelog: if it's a JSON array, render as readable text
        raw_changelog = plugin.get("changelog")
        if raw_changelog:
            if isinstance(raw_changelog, str):
                try:
                    raw_changelog = json.loads(raw_changelog)
                except (json.JSONDecodeError, TypeError):
                    pass
            if isinstance(raw_changelog, list):
                lines = []
                for entry in raw_changelog:
                    if isinstance(entry, dict):
                        header = f"v{entry.get('version', '?')}"
                        if entry.get("date"):
                            header += f"  ({entry['date']})"
                        lines.append(header)
                        for c in entry.get("changes", []):
                            lines.append(f"  - {c}")
                        lines.append("")
                plugin["changelog"] = "\n".join(lines).strip()
        # Deploy environments
        deploy_environments = _get_deploy_environments()
        # Cohorts for targeting
        with conn.cursor() as cur2:
            cohort_list = cohorts_svc.list_targetable_cohorts(cur2)
            # Deployments for this plugin
            cur2.execute("""
                SELECT c.*, pv.version, co.name AS cohort_name, co.type AS cohort_type,
                       co.config AS cohort_config
                FROM campaigns c
                LEFT JOIN plugin_versions pv ON pv.id = c.version_id
                LEFT JOIN cohorts co ON co.id = c.target_cohort_id
                WHERE c.plugin_id = %s
                ORDER BY c.created_at DESC LIMIT 50
            """, (plugin_id,))
            dep_cols = [d[0] for d in cur2.description]
            deployments = [dict(zip(dep_cols, r, strict=False)) for r in cur2.fetchall()]
            # « Qui reçoit quoi » : les campagnes vivantes de chaque version.
            _by_version = {_v["id"]: _v for _v in versions}
            for d in deployments:
                _v = _by_version.get(d.get("version_id"))
                if _v is not None and d.get("status") in ("active", "paused"):
                    _v["diffusion"].append({
                        "campaign_id": d["id"], "status": d["status"],
                        "is_experiment": bool(d.get("is_experiment")),
                        "restart_required": bool(d.get("restart_required")),
                        "cohort_id": d.get("target_cohort_id"), "cohort_name": d.get("cohort_name"),
                        "cohort_type": d.get("cohort_type"),
                        "cohort_lists_members": d.get("cohort_type") in cohort_rules.MEMBER_LIST_TYPES,
                        "cohort_incomplete": cohort_rules.incomplete_reason(d.get("cohort_type"),
                                                                            d.get("cohort_config")),
                        "fixed_percent": update_rules.fixed_stage_percent(d.get("rollout_config")),
                    })
            # Add progress_pct
            for d in deployments:
                try:
                    s = campaigns_svc.get_campaign_stats(cur2, d["id"])
                    d["progress_pct"] = s.get("progress_pct", 0)
                except Exception:
                    d["progress_pct"] = 0
                # Postes éligibles (issue #132) : une campagne « Actif » qui ne
                # sert personne doit se voir. Seulement pour celles qui vivent.
                if d.get("status") in ("active", "paused"):
                    try:
                        d["reach"] = campaigns_svc.campaign_reach(cur2, d["id"])
                    except Exception:
                        conn.rollback()
                        logger.warning("campaign_reach indisponible pour %s", d["id"], exc_info=True)
            # La version générale est-elle portée par une campagne active ?
            try:
                general_coverage = campaigns_svc.general_version_coverage(cur2, plugin_id)
            except Exception:
                conn.rollback()
                general_coverage = None
        return templates.TemplateResponse(request, "catalog_plugin.html", {
            "request": request, "plugin": plugin, "versions": versions,
            "general_version": general_version,
            "general_coverage": general_coverage,
            "is_browser": _is_browser,
            "browser_targets": browser_variants.known_targets(
                b["platform_variant"] for bins in _binaries.values() for b in bins),
            "bootstrap_notice": _bootstrap_notice, "instance_dm": _instance_dm,
            "stats": stats, "installations": installations,
            "artifacts": artifact_list, "features": features,
            "env_overrides": env_overrides, "kc_clients": kc_clients,
            "all_kc_clients": all_kc_clients, "kc_defaults": kc_defaults,
            "waitlist": waitlist, "aliases": aliases,
            "config_template_json": config_template_json,
            "config_from_package": bool(ct),
            "deploy_environments": deploy_environments,
            "cohorts": cohort_list,
            "deployments": deployments,
            "github": github,
            "tab": tab, "timeago": timeago,
        })
    finally:
        conn.close()


# plugins.extension_id (VARCHAR(64)) : ID Chrome/Edge (32 lettres a-p), identifiant
# OXT LibreOffice (domaine inversé, ex. fr.gouv.interieur.mirai) ; @ et {} tolérés
# pour ne pas bloquer l'édition d'une fiche qui porterait un id de forme Gecko.
_EXTENSION_ID_RE = re.compile(r"[A-Za-z0-9._@{}-]{1,64}")


def _changelog_saisi(texte: str) -> str:
    """Changelog saisi dans un formulaire → valeur JSON de la colonne plugins.changelog.

    Un tableau JSON est gardé tel quel ; un autre texte devient une seule entrée,
    comme à la création ; un champ vide, une liste vide.
    """
    texte = (texte or "").strip()
    if not texte:
        return "[]"
    try:
        valeur = json.loads(texte)
    except ValueError:
        valeur = None
    if not isinstance(valeur, list):
        valeur = [{"version": "0.0.0", "changes": [texte]}]
    return json.dumps(valeur, ensure_ascii=False)


def _texte_normalise(texte: str) -> str:
    """Le navigateur renvoie les sauts de ligne d'un formulaire en CRLF : comparer sans eux."""
    return (texte or "").replace("\r\n", "\n").strip()


def _vers_onglet_edition(plugin_id: int, *, erreur: str = "") -> RedirectResponse:
    """Retour à l'onglet « Editer » de la fiche, avec le message d'erreur s'il y en a un."""
    suite = f"erreur={urllib.parse.quote(erreur)}" if erreur else "enregistre=1"
    return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=edit&{suite}", status_code=303)


@router.post("/catalog/{plugin_id}/edit")
@require_admin
async def catalog_plugin_edit(request: Request, plugin_id: int,
                              name: str = Form(...), description: str = Form(""),
                              intent: str = Form(""), key_features: str = Form(""),
                              changelog: str = Form(""),
                              changelog_affiche: str = Form(""),
                              category: str = Form("productivity"),
                              homepage_url: str = Form(""),
                              support_email: str = Form(""),
                              extension_id: str = Form(""),
                              gecko_id: str | None = Form(None),
                              publisher: str = Form("DNUM"),
                              visibility: str = Form("public")):
    name = name.strip()
    if not name:
        return _vers_onglet_edition(plugin_id, erreur="Le nom est obligatoire.")
    features = [f.strip() for f in key_features.split(",") if f.strip()] if key_features else []
    extension_id = extension_id.strip()
    if extension_id and not _EXTENSION_ID_RE.fullmatch(extension_id):
        return _vers_onglet_edition(plugin_id, erreur="Identifiant d'extension invalide : 64 caractères "
                                                      "au plus, lettres, chiffres et . _ - @ { }")
    # Champ affiché pour les extensions de navigateur seulement : absent, la valeur ne bouge pas.
    gecko_id = gecko_id.strip() if isinstance(gecko_id, str) else None
    if gecko_id and not _EXTENSION_ID_RE.fullmatch(gecko_id):
        return _vers_onglet_edition(plugin_id, erreur="Identifiant Firefox invalide : 64 caractères "
                                                      "au plus, lettres, chiffres et . _ - @ { }")
    champs = dict(name=name, description=description, intent=intent, key_features=features,
                  category=category, homepage_url=homepage_url, support_email=support_email,
                  extension_id=extension_id or None,
                  publisher=publisher, visibility=visibility)
    if gecko_id is not None:
        champs["gecko_id"] = gecko_id or None
    # La page affiche le changelog mis en forme en texte, pas le JSON de la colonne : le
    # renvoyer tel quel échouait (colonne JSONB) et faisait perdre TOUTE la modification,
    # nom compris. On ne le réécrit donc que si la personne l'a changé.
    if _texte_normalise(changelog) != _texte_normalise(changelog_affiche):
        champs["changelog"] = _changelog_saisi(changelog)
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            if not catalog_svc.update_plugin(cur, plugin_id, **champs):
                raise HTTPException(404, "Plugin non trouve")
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="plugin.update",
                      resource_type="plugin", resource_id=str(plugin_id),
                      payload={"name": name, "changelog_modifie": "changelog" in champs},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return _vers_onglet_edition(plugin_id)
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        logger.warning("édition du plugin %s refusée : %s", plugin_id, e)
        return _vers_onglet_edition(plugin_id, erreur=f"Modification non enregistrée : {str(e).splitlines()[0]}")
    finally:
        conn.close()


@router.post("/catalog/{plugin_id}/status")
@require_admin
async def catalog_plugin_status(request: Request, plugin_id: int,
                                status: str = Form(...)):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            catalog_svc.update_plugin(cur, plugin_id, status=status)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action=f"plugin.{status}",
                      resource_type="plugin", resource_id=str(plugin_id),
                      payload={"status": status},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/catalog/{plugin_id}/duplicate")
@require_admin
async def catalog_plugin_duplicate(request: Request, plugin_id: int):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            src = catalog_svc.get_plugin(cur, plugin_id)
            if not src:
                raise HTTPException(404, "Plugin introuvable")
            # Find unique slug
            base_slug = src["slug"] + "-copy"
            slug = base_slug
            n = 1
            while catalog_svc.get_plugin_by_slug(cur, slug):
                n += 1
                slug = f"{base_slug}-{n}"
            config_tpl = src.get("config_template")
            if isinstance(config_tpl, str):
                import json as _json
                config_tpl = _json.loads(config_tpl)
            features = src.get("key_features") or []
            if isinstance(features, str):
                import json as _json
                features = _json.loads(features)
            new_id = catalog_svc.create_plugin(
                cur, slug=slug, name=f"{src['name']} (copie)",
                description=src.get("description", ""),
                intent=src.get("intent", ""),
                key_features=features,
                changelog=src.get("changelog", ""),
                device_type=src.get("device_type", "libreoffice"),
                category=src.get("category", "productivity"),
                homepage_url=src.get("homepage_url", ""),
                support_email=src.get("support_email", ""),
                publisher=src.get("publisher", "DNUM"),
                visibility=src.get("visibility", "public"),
                config_template=config_tpl,
            )
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="plugin.duplicate",
                      resource_type="plugin", resource_id=str(new_id),
                      payload={"source_plugin_id": plugin_id, "slug": slug},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{new_id}?tab=edit", status_code=303)
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/catalog/{plugin_id}/versions")
@require_admin
async def catalog_version_create(request: Request, plugin_id: int,
                                 version: str = Form(...),
                                 release_notes: str = Form(""),
                                 artifact_id: str = Form(""),
                                 download_url: str = Form(""),
                                 distribution_mode: str = Form("managed"),
                                 min_host_version: str = Form(""),
                                 max_host_version: str = Form(""),
                                 status: str = Form("draft"),
                                 tag: str = Form(""),
                                 hypotheses: str = Form("")):
    if not artifact_id and not download_url.strip():
        raise HTTPException(400, "Un artifact ou une URL de téléchargement est requis.")
    # "Une question par ligne" → liste JSONB (questions clés testées par la branche).
    hyp_list = [ln.strip() for ln in hypotheses.splitlines() if ln.strip()] or None
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            vid = catalog_svc.create_version(
                cur, plugin_id=plugin_id, version=version,
                artifact_id=int(artifact_id) if artifact_id else None,
                release_notes=release_notes, download_url=download_url,
                distribution_mode=distribution_mode,
                min_host_version=min_host_version,
                max_host_version=max_host_version, status=status,
                tag=tag, hypotheses=hyp_list,
            )
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="version.create",
                      resource_type="plugin_version", resource_id=str(vid),
                      payload={"plugin_id": plugin_id, "version": version, "status": status},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=versions", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/catalog/{plugin_id}/versions/{version_id}/status")
@require_admin
async def catalog_version_status(request: Request, plugin_id: int,
                                 version_id: int, status: str = Form(...)):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            if not catalog_svc.update_version_status(cur, version_id, status, plugin_id=plugin_id):
                raise HTTPException(404, "Version introuvable pour ce plugin")
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action=f"version.{status}",
                      resource_type="plugin_version", resource_id=str(version_id),
                      payload={"plugin_id": plugin_id, "status": status},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=versions", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/catalog/{plugin_id}/candidate-visibility")
@require_admin_or_service_token
async def catalog_plugin_candidate_visibility(request: Request, plugin_id: int,
                                              show: str = Form("")):
    """Annonce (ou non) la version candidate du plugin au catalogue public."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE plugins SET show_candidate = %s, updated_at = NOW() WHERE id = %s RETURNING id",
                        (_form_truthy(show), plugin_id))
            if not cur.fetchone():
                raise HTTPException(404, "Plugin introuvable")
            audit_log(cur, actor=getattr(request.state, "admin_session", {}),
                      action="plugin.candidate_visibility", resource_type="plugin",
                      resource_id=str(plugin_id), payload={"show": _form_truthy(show)},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=versions", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.post("/catalog/{plugin_id}/versions/{version_id}/invite")
@require_admin_or_service_token
async def catalog_version_invite(request: Request, plugin_id: int, version_id: int,
                                 emails: str = Form("")):
    """Ajoute des personnes à la cohorte de l'essai en cours de cette version.

    Leur plugin passera sur cette version à son prochain démarrage. La cohorte
    est celle de la campagne d'expérimentation active de la version ; une
    cohorte qui n'est pas une liste de personnes (pourcentage, motif d'adresse)
    n'est pas acceptée : ses membres ne sont pas lus. Sur une cohorte Keycloak,
    l'adresse est ajoutée à la main.
    """
    addresses = [e.strip().lower() for e in re.split(r"[\s,;]+", emails or "") if e.strip()]
    invalid = [e for e in addresses if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e)]
    if not addresses or invalid:
        raise HTTPException(400, "Adresses attendues, séparées par des virgules ou des retours à la ligne"
                                 + (f" (refusées : {', '.join(invalid[:5])})" if invalid else "") + ".")
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT c.id, c.target_cohort_id, co.type, co.config
                FROM campaigns c JOIN cohorts co ON co.id = c.target_cohort_id
                WHERE c.plugin_id = %s AND c.version_id = %s AND c.status = 'active'
                  AND COALESCE(c.is_experiment, false)
                ORDER BY c.created_at DESC LIMIT 1
            """, (plugin_id, version_id))
            row = cur.fetchone()
            if not row:
                raise HTTPException(409, "Cette version n'a pas de campagne d'essai active sur une cohorte : "
                                         "créez-la d'abord, ou envoyez le lien d'essai.")
            campaign_id, cohort_id, cohort_type, cohort_config = row
            # Seules les cohortes manuelles et Keycloak se lisent dans la liste de
            # leurs membres. Y ajouter quelqu'un pour un autre type (pourcentage,
            # motif d'adresse) n'aurait aucun effet, et l'écran dirait le contraire.
            if cohort_type not in cohort_rules.MEMBER_LIST_TYPES:
                raise HTTPException(409, "La cohorte de cet essai n'est pas une liste de personnes "
                                         f"(type « {cohort_type} ») : on n'y ajoute personne nommément. "
                                         "Envoyez le lien d'essai, ou changez la règle de la cohorte.")
            incomplete = cohort_rules.incomplete_reason(cohort_type, cohort_config)
            if incomplete:
                raise HTTPException(409, f"La cohorte de cet essai est incomplète ({incomplete}) : elle n'admet "
                                         "personne. Complétez-la sur l'écran Cohortes, ou envoyez le lien d'essai.")
            added = cohorts_svc.add_members(cur, cohort_id, [("email", e) for e in addresses])
            audit_log(cur, actor=getattr(request.state, "admin_session", {}),
                      action="version.invite", resource_type="plugin_version",
                      resource_id=str(version_id),
                      payload={"plugin_id": plugin_id, "campaign_id": campaign_id,
                               "cohort_id": cohort_id, "added": added},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=versions&invited={version_id}", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/catalog/{plugin_id}/general-version")
@require_admin_or_service_token
async def catalog_plugin_general_version(request: Request, plugin_id: int,
                                         version_id: str = Form("")):
    """Pose (ou retire, valeur vide) la version générale du plugin (issue #40) :
    la seule que les canaux natifs annoncent à tout le parc."""
    try:
        target = int(version_id) if version_id.strip() else None
    except ValueError as e:
        raise HTTPException(400, "Identifiant de version invalide") from e
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            try:
                previous, current = catalog_svc.set_general_version(cur, plugin_id, target)
            except catalog_svc.GeneralVersionError as e:
                raise HTTPException(400, str(e)) from e
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="plugin.general_version",
                      resource_type="plugin", resource_id=str(plugin_id),
                      payload={"from": previous, "to": current},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=versions", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/catalog/{plugin_id}/deploy-preview")
@require_admin_or_service_token
async def catalog_deploy_preview(request: Request, plugin_id: int):
    """Ce que « Publier et déployer » ferait avec ces choix — lecture seule.

    Corps JSON : les champs de l'étape « Déployer » (version, campaign_kind,
    target_mode, cohort_id, percent, emails, deploy_strategy). Répond
    {ok, summary, eligible, installed, reasons, notes, supersedes}, ou
    {ok: false, error} quand le serveur refuserait le déploiement. Rien n'est
    créé : ni cohorte, ni version, ni campagne (issue #132)."""
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(400, "JSON attendu") from e
    version = str(body.get("version", "")).strip()
    experiment = str(body.get("campaign_kind", "ordinary")).strip().lower() == "experiment"
    progressive = str(body.get("deploy_strategy", "patch_all")).strip() == "progressive"
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            if not catalog_svc.get_plugin(cur, plugin_id):
                raise HTTPException(404, "Plugin introuvable")
            if not version:
                return JSONResponse({"ok": False, "error": "La version est requise."})
            unreadable = None if experiment else unorderable_version_message(version)
            if unreadable:
                return JSONResponse({"ok": False, "error": unreadable})
            try:
                target = cohorts_svc.validate_deploy_target(
                    cur, target_mode=body.get("target_mode", "all"),
                    cohort_id=body.get("cohort_id", ""), percent=body.get("percent", ""),
                    emails=body.get("emails", ""), experiment=experiment, progressive=progressive)
            except cohorts_svc.TargetError as e:
                return JSONResponse({"ok": False, "error": str(e)})
            preview = campaigns_svc.preview_deployment(
                cur, plugin_id=plugin_id, version=version, target=target,
                is_experiment=experiment,
                # Premier palier du déploiement progressif créé par ce formulaire.
                first_stage_percent=5 if progressive else 100)
        return JSONResponse({"ok": True, **preview})
    finally:
        conn.rollback()
        conn.close()


@router.post("/catalog/{plugin_id}/general-campaign")
@require_admin_or_service_token
async def catalog_plugin_general_campaign(request: Request, plugin_id: int):
    """Crée la campagne par défaut (active, tout le parc) de la version générale.

    La version générale n'alimente que les canaux natifs : sans campagne, les
    plugins qui ne lisent que /config ne la reçoivent jamais (issue #132)."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            coverage = campaigns_svc.general_version_coverage(cur, plugin_id)
            if coverage is None:
                raise HTTPException(400, "Ce plugin n'a pas de version générale.")
            if coverage["coverage"] == "full":
                raise HTTPException(400, f"La version {coverage['version']} est déjà portée "
                                         "par une campagne active sur tout le parc.")
            actor = getattr(request.state, "admin_session", {})
            try:
                campaign_id = campaigns_svc.create_default_campaign(
                    cur, plugin_id=plugin_id, version_id=coverage["version_id"],
                    created_by=actor.get("email"))
            except campaigns_svc.DefaultCampaignError as e:
                raise HTTPException(400, str(e)) from e
            audit_log(cur, actor=actor, action="deploy.create",
                      resource_type="campaign", resource_id=str(campaign_id),
                      payload={"plugin_id": plugin_id, "version": coverage["version"],
                               "via": "general-campaign", "target": "all"},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=deployments", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/catalog/{plugin_id}/versions/purge")
@require_admin
async def catalog_versions_purge(request: Request, plugin_id: int):
    """Delete all deprecated and yanked versions for a plugin — sauf la version
    générale (issue #40), souvent `deprecated` puisque publier déprécie les autres."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            # Detach campaigns referencing old versions
            cur.execute("""
                UPDATE campaigns SET version_id = NULL
                WHERE version_id IN (
                    SELECT id FROM plugin_versions
                    WHERE plugin_id = %s AND status IN ('deprecated', 'yanked')
                      AND id IS DISTINCT FROM (SELECT general_version_id FROM plugins WHERE id = %s)
                )
            """, (plugin_id, plugin_id))
            # Delete old versions
            cur.execute("""
                DELETE FROM plugin_versions
                WHERE plugin_id = %s AND status IN ('deprecated', 'yanked')
                  AND id IS DISTINCT FROM (SELECT general_version_id FROM plugins WHERE id = %s)
            """, (plugin_id, plugin_id))
            deleted = cur.rowcount
            # Capture les binaires des artefacts devenus orphelins AVANT de
            # supprimer les lignes (sinon on perd les s3_path) → purge à la source.
            cur.execute("""
                SELECT s3_path FROM artifacts
                WHERE id NOT IN (SELECT artifact_id FROM plugin_versions WHERE artifact_id IS NOT NULL)
                  AND id NOT IN (SELECT artifact_id FROM campaigns WHERE artifact_id IS NOT NULL)
                  AND id NOT IN (SELECT rollback_artifact_id FROM campaigns WHERE rollback_artifact_id IS NOT NULL)
            """)
            orphan_paths = [r[0] for r in cur.fetchall() if r[0]]
            # Clean orphan artifacts
            cur.execute("""
                DELETE FROM artifacts
                WHERE id NOT IN (SELECT artifact_id FROM plugin_versions WHERE artifact_id IS NOT NULL)
                  AND id NOT IN (SELECT artifact_id FROM campaigns WHERE artifact_id IS NOT NULL)
                  AND id NOT IN (SELECT rollback_artifact_id FROM campaigns WHERE rollback_artifact_id IS NOT NULL)
            """)
            for _p in orphan_paths:
                binaries_svc.delete_binary(_p)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="versions.purge",
                      resource_type="plugin", resource_id=str(plugin_id),
                      payload={"deleted_versions": deleted},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=versions", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/catalog/{plugin_id}/deployments/purge")
@require_admin
async def catalog_deployments_purge(request: Request, plugin_id: int):
    """Delete all completed/rolled_back/draft campaigns for a plugin, keep active+paused."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            # Delete campaign_device_status for old campaigns first (FK)
            cur.execute("""
                DELETE FROM campaign_device_status
                WHERE campaign_id IN (
                    SELECT id FROM campaigns
                    WHERE plugin_id = %s AND status IN ('completed', 'rolled_back', 'draft')
                )
            """, (plugin_id,))
            # Delete old campaigns
            cur.execute("""
                DELETE FROM campaigns
                WHERE plugin_id = %s AND status IN ('completed', 'rolled_back', 'draft')
            """, (plugin_id,))
            deleted = cur.rowcount
            # Also clean campaigns without plugin_id that are completed
            cur.execute("""
                DELETE FROM campaign_device_status
                WHERE campaign_id IN (
                    SELECT id FROM campaigns
                    WHERE plugin_id IS NULL AND status IN ('completed', 'rolled_back')
                )
            """)
            cur.execute("""
                DELETE FROM campaigns
                WHERE plugin_id IS NULL AND status IN ('completed', 'rolled_back')
            """)
            deleted += cur.rowcount
            # Purge des binaires orphelins à la source (capture avant DELETE).
            cur.execute("""
                SELECT s3_path FROM artifacts
                WHERE id NOT IN (SELECT artifact_id FROM plugin_versions WHERE artifact_id IS NOT NULL)
                  AND id NOT IN (SELECT artifact_id FROM campaigns WHERE artifact_id IS NOT NULL)
                  AND id NOT IN (SELECT rollback_artifact_id FROM campaigns WHERE rollback_artifact_id IS NOT NULL)
            """)
            orphan_paths = [r[0] for r in cur.fetchall() if r[0]]
            # Clean orphan artifacts
            cur.execute("""
                DELETE FROM artifacts
                WHERE id NOT IN (SELECT artifact_id FROM plugin_versions WHERE artifact_id IS NOT NULL)
                  AND id NOT IN (SELECT artifact_id FROM campaigns WHERE artifact_id IS NOT NULL)
                  AND id NOT IN (SELECT rollback_artifact_id FROM campaigns WHERE rollback_artifact_id IS NOT NULL)
            """)
            for _p in orphan_paths:
                binaries_svc.delete_binary(_p)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="deployments.purge",
                      resource_type="plugin", resource_id=str(plugin_id),
                      payload={"deleted_campaigns": deleted},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=deployments", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


UPLOAD_ACTIONS = ("publish_only", "experimental", "deploy")


@router.post("/catalog/{plugin_id}/versions/upload")
@require_admin_or_service_token
async def catalog_version_upload(request: Request, plugin_id: int):
    """Upload binary → create artifact + version → optionally deploy.

    Accepts both multipart/form-data (legacy) and JSON with chunked
    upload_id (WAF-safe).
    """
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        body = await request.json()
        version = body.get("version", "")
        release_notes = body.get("release_notes", "")
        distribution_mode = body.get("distribution_mode", "managed")
        platform_variant = (body.get("platform_variant", "") or "").strip()
        min_host_version = body.get("min_host_version", "")
        max_host_version = body.get("max_host_version", "")
        environment = body.get("environment", "dev")
        deploy_strategy = body.get("deploy_strategy", "patch_all")
        stage_hours = body.get("stage_hours", "24")
        target_mode = body.get("target_mode", "all")
        cohort_id = body.get("cohort_id", "")
        percent = body.get("percent", "10")
        emails = body.get("emails", "")
        action = body.get("action", "")
        tag = body.get("tag", "")
        hypotheses = body.get("hypotheses", "")
        make_general = body.get("make_general", False)
        confirm_overwrite = body.get("confirm_overwrite", False)
        keep_bootstrap = body.get("keep_bootstrap", False)
        confirm_ref = body.get("confirm_ref", False)
        adapt_config = body.get("adapt_config", True)
        confirm_prerelease = body.get("confirm_prerelease", False)
        skip_signature = body.get("skip_signature", False)
        restart_required = body.get("restart_required", False)
        build_signature = await _signature_input(body.get("signature"))
        campaign_kind = body.get("campaign_kind", "ordinary")
        upload_id = body.get("upload_id", "")
        if not upload_id:
            raise HTTPException(400, "Missing upload_id in JSON body")
        # Paquet tiré d'une release GitHub par ce DM (issue #108) : son origine.
        github_origin = _upload_github_origin(upload_id, plugin_id)
        result = _reassemble_upload(upload_id)
        if not result:
            raise HTTPException(400, "Upload not found or incomplete")
        data, bin_filename = result
    else:
        form = await request.form()
        version = form.get("version", "")
        release_notes = form.get("release_notes", "")
        distribution_mode = form.get("distribution_mode", "managed")
        platform_variant = (form.get("platform_variant", "") or "").strip()
        min_host_version = form.get("min_host_version", "")
        max_host_version = form.get("max_host_version", "")
        environment = form.get("environment", "dev")
        deploy_strategy = form.get("deploy_strategy", "patch_all")
        stage_hours = form.get("stage_hours", "24")
        target_mode = form.get("target_mode", "all")
        cohort_id = form.get("cohort_id", "")
        percent = form.get("percent", "10")
        emails = form.get("emails", "")
        action = form.get("action", "")
        tag = form.get("tag", "")
        hypotheses = form.get("hypotheses", "")
        make_general = form.get("make_general", "")
        confirm_overwrite = form.get("confirm_overwrite", "")
        keep_bootstrap = form.get("keep_bootstrap", "")
        confirm_ref = form.get("confirm_ref", "")
        adapt_config = form.get("adapt_config", "1")
        confirm_prerelease = form.get("confirm_prerelease", "")
        skip_signature = form.get("skip_signature", "")
        restart_required = form.get("restart_required", "")
        build_signature = await _signature_input(form.get("signature"))
        campaign_kind = form.get("campaign_kind", "ordinary")
        upload_id, github_origin = "", None
        binary = form.get("binary")
        if not binary or not hasattr(binary, "read"):
            raise HTTPException(400, "Missing binary file")
        error = artifacts_svc.validate_upload(binary.filename or "", binary.size or 0)
        if error:
            raise HTTPException(400, error)
        data = await binary.read()
        bin_filename = binary.filename or "upload.oxt"

    if not version:
        raise HTTPException(400, "Missing version")
    # Pas d'action par défaut : un appel qui l'oubliait créait une campagne vers tous les postes.
    if action not in UPLOAD_ACTIONS:
        raise HTTPException(400, "Champ « action » manquant ou inconnu : attendu "
                                 + ", ".join(UPLOAD_ACTIONS) + ".")
    if len(data) > artifacts_svc.MAX_UPLOAD_SIZE:
        raise HTTPException(400, "Fichier trop volumineux (>100 Mo)")
    # Bornes d'hôte : portées par l'artefact, qui sert alors seulement les postes de
    # cette plage. Un binaire borné sans variante en reçoit une dérivée des bornes,
    # pour coexister avec l'autre binaire du même numéro.
    host = _host_target(min_host_version, max_host_version, platform_variant)
    platform_variant = host["variant"]
    # Variante de navigateur en minuscules : /updates/{slug}/{cible} la cherche ainsi.
    if browser_variants.split(platform_variant):
        platform_variant = platform_variant.lower()
    min_host_version, max_host_version = host["min"] or "", host["max"] or ""

    # Branche expérimentale (pull opt-in) : version publiée en 'experimental'
    # (jamais servie comme latest main), portant un tag + ses questions clés ; on
    # ne déploie PAS de campagne (action != 'deploy' → pas de push automatique).
    # « deploy » en campagne d'expérimentation (issue #132, tout se fait à
    # l'envoi) : la version est une version d'essai — statut 'experimental',
    # qui ne déprécie rien et ne devient jamais « dernière publiée » — et la
    # campagne créée épingle cette version sur une cible délimitée.
    campaign_kind = str(campaign_kind or "ordinary").strip().lower()
    if campaign_kind not in ("ordinary", "experiment"):
        raise HTTPException(400, "Type de campagne inconnu.")
    experiment_campaign = (action == "deploy" and campaign_kind == "experiment")
    is_experimental = (action == "experimental") or experiment_campaign
    if isinstance(hypotheses, list):
        hyp_list = [str(x).strip() for x in hypotheses if str(x).strip()] or None
    else:
        hyp_list = [ln.strip() for ln in str(hypotheses).splitlines() if ln.strip()] or None

    # 2. Extract dm-config.json and dm-manifest.json before stripping
    deploy_config_template = None
    dm_manifest = None
    package_ids: dict = {}
    config_report: list[dict] = []
    try:
        import zipfile as _zf
        with _zf.ZipFile(io.BytesIO(data)) as zf:
            for name in zf.namelist():
                basename = name.rsplit("/", 1)[-1].lower()
                if basename in ("dm-config.json", "dm_config.json"):
                    raw = zf.read(name).decode("utf-8", errors="replace")
                    deploy_config_template = json.loads(raw)
                    deploy_config_template, config_report = _adapt_package_config(
                        deploy_config_template, adapt_config)
                elif basename in ("dm-manifest.json", "dm_manifest.json"):
                    raw = zf.read(name).decode("utf-8", errors="replace")
                    dm_manifest = json.loads(raw)
                elif name == "manifest.json":
                    package_ids = browser_variants.manifest_ids(
                        json.loads(zf.read(name).decode("utf-8-sig", errors="replace")))
    except Exception:
        pass

    conn = get_db_connection()
    try:
        plugin = None
        with conn.cursor() as cur:
            plugin = catalog_svc.get_plugin(cur, plugin_id)
            if not plugin:
                raise HTTPException(404, "Plugin introuvable")
            # Assainir tous les composants du chemin (device_type/slug issus de
            # la DB, version/platform_variant fournis par l'utilisateur,
            # extension dérivée du filename d'upload) — cf. app/pathsafe.py.
            import re as _re
            device_type = safe_segment(plugin.get("device_type", "libreoffice"), "device_type")
            _slug = safe_segment(plugin.get("slug", "plugin"), "slug")
            version = safe_segment(version, "version")
            _ext = os.path.splitext(bin_filename or "")[1] or ".oxt"
            if not _re.fullmatch(r"\.[A-Za-z0-9._+-]+", _ext):
                _ext = ".oxt"
            # Variant-aware filename so multiple binaries of the same version
            # (e.g. chromium + gecko × cibles) ne s'écrasent pas sur disque.
            _suffix = f"-{safe_segment(platform_variant, 'platform_variant')}" if platform_variant else ""

            # 3. Import du paquet (issue #133, ADR-0006) : signature d'origine
            # vérifiée, dm-config.json retiré, liste de DM de l'instance inscrite,
            # paquet signé. L'empreinte porte sur le paquet tel qu'il sera servi.
            try:
                data, bootstrap_info = _prepare_package(
                    data, keep_bootstrap, slug=_slug, version=version,
                    filename=f"{_slug}-{version}{_suffix}{_ext}",
                    build_signature=build_signature, confirm_ref=confirm_ref,
                    slug_aliases=_plugin_aliases(cur, plugin_id), skip_signature=skip_signature,
                    extension_id=plugin.get("extension_id") or "")
            except HTTPException as refused:
                # Un paquet tiré de GitHub et refusé sans appel : le refus se voit
                # sur la fiche, à la ligne de la release (issue #108).
                if github_origin and refused.status_code == 422:
                    detail = refused.detail
                    _note_github_refusal(plugin_id, str(github_origin.get("tag") or ""),
                                         detail.get("message") if isinstance(detail, dict) else str(detail))
                raise
            if github_origin:
                bootstrap_info["github"] = github_origin
            _note_config_report(bootstrap_info, config_report)
            checksum = artifacts_svc.compute_checksum(data)

            # Contrôles AVANT d'écrire le binaire (issue #132) : un refus ne doit
            # pas laisser sur disque un fichier que la base ne connaît pas.
            try:
                overwritten = artifacts_svc.check_overwrite(
                    cur, device_type=device_type, platform_variant=platform_variant,
                    version=version, checksum=checksum,
                    confirmed=_form_truthy(confirm_overwrite), plugin_id=plugin_id)
            except artifacts_svc.ArtifactTaken as e:
                # Sans appel : la page ne propose pas de remplacer le binaire d'un autre plugin.
                raise HTTPException(409, {"code": e.code, "message": str(e)}) from e
            except artifacts_svc.ArtifactConflict as e:
                raise HTTPException(409, str(e)) from e
            target_cohort_id = fixed_percent = None
            if action == "deploy":
                # Une campagne ordinaire ne sert à personne une version qu'on
                # ne sait pas ordonner ; l'expérimentation, elle, l'épingle.
                unreadable = None if experiment_campaign else unorderable_version_message(version)
                if unreadable:
                    raise HTTPException(400, unreadable)
                # Pré-version en campagne ordinaire sur une production (issue #106) :
                # l'exception se confirme, et l'audit de la campagne la retient.
                prerelease_warning = (None if experiment_campaign else
                                      prerelease_campaign_message(version, os.getenv("DM_APP_ENV", "")))
                if prerelease_warning and not _form_truthy(confirm_prerelease):
                    raise HTTPException(409, {"code": PRERELEASE_ORDINARY_CODE,
                                              "message": prerelease_warning})
                # Cible incomplète refusée (cohorts_svc.resolve_deploy_target).
                try:
                    target_cohort_id, fixed_percent = cohorts_svc.resolve_deploy_target(
                        cur, target_mode=target_mode, cohort_id=cohort_id,
                        percent=percent, emails=emails,
                        auto_name=f"auto-{device_type}-{version}-{environment}",
                        auto_description=f"Auto: {environment}",
                        experiment=experiment_campaign,
                        progressive=deploy_strategy == "progressive")
                except cohorts_svc.TargetError as e:
                    raise HTTPException(400, str(e)) from e

            binaries_dir = os.getenv("DM_LOCAL_BINARIES_DIR", "/data/content/binaries")
            rel_path = f"{device_type}/{_slug}-{version}{_suffix}{_ext}"
            os.makedirs(safe_path_join(binaries_dir, device_type), exist_ok=True)
            local_path = safe_path_join(binaries_dir, rel_path)
            with open(local_path, "wb") as f:
                f.write(data)


            # 4. Create artifact (platform_variant désambiguïse les variantes)
            artifact_id = artifacts_svc.create_artifact(
                cur, device_type=device_type, platform_variant=platform_variant,
                version=version, s3_path=local_path, checksum=checksum,
                bootstrap_info=bootstrap_info, plugin_id=plugin_id,
                min_host_version=host["min"], max_host_version=host["max"],
            )

            # 5. Create version. 'published' (main, immédiat) OU 'experimental'
            # (branche martyre/prototype : tag + questions, servie par pull opt-in).
            vid = catalog_svc.create_version(
                cur, plugin_id=plugin_id, version=version,
                artifact_id=artifact_id,
                release_notes=release_notes, download_url="",
                distribution_mode=distribution_mode,
                min_host_version=min_host_version,
                max_host_version=max_host_version,
                status="experimental" if is_experimental else "published",
                tag=tag, hypotheses=hyp_list,
            )

            # 5a. Version générale (issue #40) : seulement si demandé
            # explicitement — publier ne diffuse plus aux canaux natifs.
            if not is_experimental and str(make_general).lower() in ("1", "true", "on", "yes"):
                prev_general, _ = catalog_svc.set_general_version(cur, plugin_id, vid)
                audit_log(cur, actor=getattr(request.state, "admin_session", {}),
                          action="plugin.general_version",
                          resource_type="plugin", resource_id=str(plugin_id),
                          payload={"from": prev_general, "to": version, "via": "upload"},
                          ip=request.client.host if request.client else None)

            # 5b. Lien 1:N version→artefacts : enregistre la variante pour les
            # manifests multi-format/multi-cible (no-op si variant vide = legacy).
            if platform_variant:
                catalog_svc.link_version_artifact(
                    cur, plugin_version_id=vid, artifact_id=artifact_id,
                    platform_variant=platform_variant,
                )

            # 5c. Extension de navigateur : /updates/{slug}/{cible}.* doit nommer l'extension par
            # l'identifiant que le navigateur connaît. Pris dans le paquet s'il manque sur la fiche.
            if browser_variants.is_browser(plugin.get("device_type")):
                missing_ids = {k: v for k, v in package_ids.items() if not plugin.get(k)}
                if missing_ids:
                    catalog_svc.update_plugin(cur, plugin_id, **missing_ids)

            # 6. Store config_template if extracted
            if deploy_config_template:
                try:
                    # json.dumps : psycopg2 ne sait pas adapter un dict. Passé tel quel,
                    # l'écriture échouait et le gabarit du paquet n'était jamais enregistré.
                    catalog_svc.update_plugin(cur, plugin_id,
                                              config_template=json.dumps(deploy_config_template))
                except Exception as ct_err:
                    logger.warning("version upload: config_template store failed: %s", ct_err)
                # Chemin d'import du template comme les autres → même contrat :
                # peupler l'onglet Flags (c'est LE chemin « ajouter une version
                # depuis le Catalogue », utilisé sur les sites air-gap).
                try:
                    _plugin = catalog_svc.get_plugin(cur, plugin_id)
                    _slug = (_plugin or {}).get("slug") or (_plugin or {}).get("device_type")
                except Exception:
                    _slug = None
                if _slug:
                    flags_svc.safe_reconcile_catalog(
                        cur, plugin_slug=_slug, template=deploy_config_template,
                        actor=getattr(request.state, "admin_session", {}),
                        source="admin:catalog-version-upload")

            # 6b. Extract release_notes + update plugin changelog from dm-manifest.json
            if dm_manifest:
                manifest_changelog = dm_manifest.get("changelog", [])
                if isinstance(manifest_changelog, list) and manifest_changelog:
                    # Find release notes for this specific version
                    if not release_notes:
                        for entry in manifest_changelog:
                            if entry.get("version") == version:
                                changes = entry.get("changes", [])
                                release_notes = "\n".join(f"- {c}" for c in changes)
                                # Update the version record with extracted notes
                                try:
                                    cur.execute(
                                        "UPDATE plugin_versions SET release_notes = %s WHERE id = %s",
                                        (release_notes, vid),
                                    )
                                except Exception:
                                    pass
                                break
                    # Update plugin changelog with the full manifest changelog
                    try:
                        catalog_svc.update_plugin(cur, plugin_id,
                                                  changelog=json.dumps(manifest_changelog))
                    except Exception as cl_err:
                        logger.warning("version upload: changelog update failed: %s", cl_err)

            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="version.upload",
                      resource_type="plugin_version", resource_id=str(vid),
                      payload={"plugin_id": plugin_id, "version": version,
                               "has_config_template": bool(deploy_config_template),
                               "binary_overwritten": overwritten,
                               "bootstrap": _bootstrap_audit(bootstrap_info)},
                      ip=request.client.host if request.client else None)

            # 7. Deploy if requested
            campaign_id = None
            if action == "deploy":
                # Cible résolue plus haut, avant l'écriture du binaire.
                # Rollout config
                rollout_config = None
                urgency = "normal"
                if fixed_percent is not None:
                    rollout_config = update_rules.fixed_stage_config(fixed_percent)
                elif deploy_strategy == "progressive":
                    hours = max(1, int(stage_hours))
                    rollout_config = {
                        "stages": [
                            {"percent": 5, "duration_hours": hours, "label": "Canary (5%)"},
                            {"percent": 25, "duration_hours": hours, "label": "Early adopters (25%)"},
                            {"percent": 50, "duration_hours": hours, "label": "Moitie (50%)"},
                            {"percent": 100, "duration_hours": 0, "label": "Deploiement complet"},
                        ]
                    }
                else:
                    urgency = "normal"

                campaign_name = (f"Essai {plugin['name']} {version} [{environment}]" if experiment_campaign
                                 else f"MaJ {plugin['name']} {version} [{environment}]")
                campaign_id = campaigns_svc.create_campaign(
                    cur, name=campaign_name, type="plugin_update",
                    artifact_id=artifact_id,
                    target_cohort_id=target_cohort_id,
                    urgency=urgency, status="active",
                    rollout_config=rollout_config,
                    created_by=actor.get("email"),
                    plugin_id=plugin_id,
                    is_experiment=experiment_campaign,
                )
                # Set environment and plugin_id on campaign
                cur.execute(
                    "UPDATE campaigns SET environment = %s, plugin_id = %s, version_id = %s, "
                    "restart_required = %s WHERE id = %s",
                    (environment, plugin_id, vid, _form_truthy(restart_required), campaign_id),
                )
                audit_log(cur, actor=actor, action="deploy.create",
                          resource_type="campaign", resource_id=str(campaign_id),
                          payload={"plugin_id": plugin_id, "version": version,
                                   "environment": environment, "strategy": deploy_strategy,
                                   "is_experiment": experiment_campaign,
                                   "restart_required": _form_truthy(restart_required),
                                   "prerelease_confirmed": bool(prerelease_warning)},
                          ip=request.client.host if request.client else None)

            # Le relevé GitHub retient que cette release est au catalogue (issue #108).
            if github_origin:
                github_svc.mark_release(cur, plugin_id, str(github_origin.get("tag") or ""),
                                        github_svc.STATE_IMPORTED)

            conn.commit()

        # Le paquet tiré de GitHub a servi : son dépôt n'a plus lieu d'être.
        if github_origin:
            _discard_upload(upload_id)

        # Un écart de liste de DM se dit dès le retour sur la fiche (issue #133).
        _notice = f"&bootstrap_notice={vid}" if bootstrap_info.get("message") else ""
        if campaign_id:
            return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=deployments{_notice}", status_code=303)
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=versions{_notice}", status_code=303)
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        logger.error("catalog version upload failed: %s", e)
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


# ─── Releases GitHub d'un plugin (issue #108) ───────────────────────

@router.post("/catalog/{plugin_id}/github-source")
@require_admin
async def catalog_github_source(request: Request, plugin_id: int,
                                repository: str = Form(""), component: str = Form(""),
                                asset_pattern: str = Form(""), channel: str = Form("general")):
    """Déclare (ou retire, dépôt vide) la source GitHub des paquets du plugin.

    Le jeton d'accès ne se saisit pas ici : il vient de l'environnement du DM.
    """
    try:
        source = github_svc.normalize_source({"repository": repository, "component": component,
                                              "asset_pattern": asset_pattern, "channel": channel})
    except github_svc.SourceError as e:
        raise HTTPException(400, str(e)) from e
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            plugin = catalog_svc.get_plugin(cur, plugin_id)
            if not plugin:
                raise HTTPException(404, "Plugin introuvable")
            previous = plugin.get("github_source")
            cur.execute("UPDATE plugins SET github_source = %s, updated_at = NOW() WHERE id = %s",
                        (json.dumps(source) if source else None, plugin_id))
            if source != previous:
                # Autre source : l'ancien relevé ne vaut plus, et le worker est
                # prié de relever la nouvelle sans attendre son tour.
                github_svc.reset(cur, plugin_id, request=source is not None)
            audit_log(cur, actor=getattr(request.state, "admin_session", {}),
                      action="plugin.github_source", resource_type="plugin",
                      resource_id=str(plugin_id), payload={"from": previous, "to": source},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=versions&github=saved", status_code=303)
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.post("/catalog/{plugin_id}/github/check")
@require_admin
async def catalog_github_check(request: Request, plugin_id: int):
    """« Vérifier maintenant » : la demande est déposée en base, le worker la relève
    à son prochain réveil. Aucun appel à GitHub depuis ce processus."""
    from starlette.concurrency import run_in_threadpool

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            plugin = catalog_svc.get_plugin(cur, plugin_id)
            if not plugin:
                raise HTTPException(404, "Plugin introuvable")
            if not plugin.get("github_source"):
                raise HTTPException(400, "Ce plugin n'a pas de source GitHub.")
        result = await run_in_threadpool(github_svc.request_check, plugin_id)
        with conn.cursor() as cur:
            audit_log(cur, actor=getattr(request.state, "admin_session", {}),
                      action="plugin.github_check", resource_type="plugin",
                      resource_id=str(plugin_id), payload=result,
                      ip=request.client.host if request.client else None)
        conn.commit()
    finally:
        conn.close()
    if result.get("statut") != "demande_transmise":
        raise HTTPException(503, "La demande de vérification n'a pas pu être déposée.")
    return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=versions&github=asked", status_code=303)


@router.post("/catalog/{plugin_id}/github/import")
@require_admin
async def catalog_github_import(request: Request, plugin_id: int):
    """Tire d'une release GitHub le paquet et son enveloppe .sig.json, et les dépose
    pour l'assistant « Nouvelle version ».

    Rien n'est publié ni déployé ici : la réponse ({upload_id, filename, version,
    signature, release_notes}) pré-remplit l'assistant, et l'envoi passe par
    `catalog_version_upload`, comme un fichier choisi à la main.
    """
    from starlette.concurrency import run_in_threadpool

    try:
        body = await request.json()
    except ValueError as e:
        raise HTTPException(400, "Corps JSON attendu.") from e
    tag = str((body if isinstance(body, dict) else {}).get("tag") or "").strip()
    if not tag:
        raise HTTPException(400, "Missing tag")

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            plugin = catalog_svc.get_plugin(cur, plugin_id)
            if not plugin:
                raise HTTPException(404, "Plugin introuvable")
            try:
                source = github_svc.normalize_source(plugin.get("github_source"))
            except github_svc.SourceError as e:
                raise HTTPException(400, str(e)) from e
            if not source:
                raise HTTPException(400, "Ce plugin n'a pas de source GitHub.")
            release = github_svc.get_release(cur, plugin_id, tag)
        if not release:
            raise HTTPException(404, "Release inconnue du relevé : vérifiez d'abord les versions disponibles.")
        if release["state"] not in (github_svc.STATE_AVAILABLE, github_svc.STATE_REFUSED) \
                or not release.get("asset_api_url"):
            raise HTTPException(409, release.get("reason") or "Cette release n'est pas importable.")
        filename = os.path.basename(release["asset_name"] or "")
        error = artifacts_svc.validate_upload(filename, 0)
        if error:
            raise HTTPException(400, error)

        try:
            data, signature = await run_in_threadpool(
                github_svc.download_release, release, max_size=artifacts_svc.MAX_UPLOAD_SIZE)
        except github_svc.GithubError as e:
            raise HTTPException(502, {"code": e.code, "message": str(e)}) from e

        published_at = release.get("published_at")
        origin = {"repository": source["repository"], "tag": tag, "asset": filename,
                  "release_url": release.get("release_url"),
                  "published_at": published_at.isoformat() if published_at else None}
        upload_id = _deposit_upload(data, filename, github=origin, plugin_id=plugin_id)

        # Ce que l'import dira de ce paquet : un refus sans appel se note tout de
        # suite sur le relevé (visible sur la fiche), sans attendre l'envoi.
        package_preview, _config = _import_preview(
            data, version=release["version"], filename=filename, plugin_id=str(plugin_id),
            build_signature=signature)
        refusal = (package_preview or {}).get("refusal")
        final_refusal = refusal if refusal and not refusal.get("confirmable") else None
        with conn.cursor() as cur:
            if final_refusal:
                github_svc.mark_release(cur, plugin_id, tag, github_svc.STATE_REFUSED,
                                        final_refusal.get("message"))
            elif release["state"] == github_svc.STATE_REFUSED:
                github_svc.mark_release(cur, plugin_id, tag, github_svc.STATE_AVAILABLE)
            audit_log(cur, actor=getattr(request.state, "admin_session", {}),
                      action="plugin.github_import", resource_type="plugin",
                      resource_id=str(plugin_id),
                      payload={"repository": source["repository"], "tag": tag, "asset": filename,
                               "version": release["version"], "size": len(data),
                               "sha256": artifacts_svc.compute_checksum(data),
                               "signature": signature is not None,
                               "refusal": (final_refusal or {}).get("code")},
                      ip=request.client.host if request.client else None)
        conn.commit()
        return JSONResponse({
            "upload_id": upload_id, "filename": filename, "version": release["version"],
            "tag": tag, "signature": signature, "release_notes": release.get("release_notes") or "",
            "release_url": release.get("release_url"), "refusal": final_refusal,
        })
    finally:
        conn.close()


# ─── Deployment actions (from catalog) ──────────────────────────────

def _catalog_deploy_action(plugin_id: int, campaign_id: int, new_status: str,
                           action_name: str, request: Request):
    """Campaign lifecycle action with redirect back to catalog deployments tab."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            campaigns_svc.update_campaign_status(cur, campaign_id, new_status)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action=f"campaign.{action_name}",
                      resource_type="campaign", resource_id=str(campaign_id),
                      payload={"new_status": new_status, "plugin_id": plugin_id},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=deployments", status_code=303)
    except campaigns_svc.FinishedStatusError as e:
        conn.rollback()
        raise HTTPException(409, str(e)) from e
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/catalog/{plugin_id}/deployments/{campaign_id}/pause")
@require_admin
async def catalog_deploy_pause(request: Request, plugin_id: int, campaign_id: int):
    return _catalog_deploy_action(plugin_id, campaign_id, "paused", "pause", request)


@router.post("/catalog/{plugin_id}/deployments/{campaign_id}/resume")
@require_admin
async def catalog_deploy_resume(request: Request, plugin_id: int, campaign_id: int):
    return _catalog_deploy_action(plugin_id, campaign_id, "active", "resume", request)


@router.post("/catalog/{plugin_id}/deployments/{campaign_id}/abort")
@require_admin
async def catalog_deploy_abort(request: Request, plugin_id: int, campaign_id: int):
    return _catalog_deploy_action(plugin_id, campaign_id, "rolled_back", "rollback", request)


# ─── Communications ──────────────────────────────────────────────────

@router.get("/communications", response_class=HTMLResponse)
@require_admin
async def communications_list(request: Request, type: str = "", status: str = ""):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            comm_list = comms_svc.list_communications(
                cur, type=type or None, status=status or None,
            )
            plugin_list = catalog_svc.list_plugins(cur)
        return templates.TemplateResponse(request, "communications.html", {
            "request": request, "communications": comm_list,
            "plugins": plugin_list,
            "filters": {"type": type, "status": status},
        })
    finally:
        conn.close()


@router.get("/communications/new", response_class=HTMLResponse)
@require_admin
async def communication_new(request: Request, type: str = "announcement"):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            plugin_list = catalog_svc.list_plugins(cur)
            cohort_list = cohorts_svc.list_targetable_cohorts(cur)
        return templates.TemplateResponse(request, "communication_new.html", {
            "request": request, "comm_type": type,
            "plugins": plugin_list, "cohorts": cohort_list,
        })
    finally:
        conn.close()


@router.post("/communications")
@require_admin
async def communication_create(request: Request,
                                type: str = Form(...),
                                title: str = Form(...),
                                body: str = Form(...),
                                priority: str = Form("normal"),
                                target_plugin_id: str = Form(""),
                                target_cohort_id: str = Form(""),
                                starts_at: str = Form(""),
                                expires_at: str = Form(""),
                                survey_question: str = Form(""),
                                survey_choices: str = Form(""),
                                survey_allow_multiple: str = Form(""),
                                survey_allow_comment: str = Form(""),
                                start_status: str = Form("draft")):
    choices = [c.strip() for c in survey_choices.strip().splitlines() if c.strip()] if survey_choices else None
    conn = get_db_connection()
    try:
        actor = getattr(request.state, "admin_session", {})
        with conn.cursor() as cur:
            comm_id = comms_svc.create_communication(
                cur, type=type, title=title, body=body, priority=priority,
                target_plugin_id=int(target_plugin_id) if target_plugin_id else None,
                target_cohort_id=int(target_cohort_id) if target_cohort_id else None,
                starts_at=starts_at or None, expires_at=expires_at or None,
                survey_question=survey_question or None,
                survey_choices=choices,
                survey_allow_multiple=survey_allow_multiple == "on",
                survey_allow_comment=survey_allow_comment == "on",
                status=start_status,
                created_by=actor.get("email"),
            )
            audit_log(cur, actor=actor, action="communication.create",
                      resource_type="communication", resource_id=str(comm_id),
                      payload={"type": type, "title": title},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/communications/{comm_id}", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.get("/communications/{comm_id}", response_class=HTMLResponse)
@require_admin
async def communication_detail(request: Request, comm_id: int):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            comm = comms_svc.get_communication(cur, comm_id)
            if not comm:
                raise HTTPException(404, "Communication non trouvee")
            stats = comms_svc.get_communication_stats(cur, comm_id)
            survey_results = None
            if comm.get("type") == "survey":
                survey_results = comms_svc.get_survey_results(cur, comm_id)
        return templates.TemplateResponse(request, "communication_detail.html", {
            "request": request, "comm": comm, "stats": stats,
            "survey_results": survey_results,
        })
    finally:
        conn.close()


@router.post("/communications/{comm_id}/status")
@require_admin
async def communication_status(request: Request, comm_id: int,
                                status: str = Form(...)):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            comms_svc.update_communication_status(cur, comm_id, status)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action=f"communication.{status}",
                      resource_type="communication", resource_id=str(comm_id),
                      payload={"status": status},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/communications/{comm_id}", status_code=303)
    except comms_svc.FinishedStatusError as e:
        conn.rollback()
        raise HTTPException(409, str(e)) from e
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


# ─── Catalog Preview (static HTML) ────────────────────────────────────────

@router.get("/catalog-preview", response_class=HTMLResponse)
@require_admin
async def catalog_preview(request: Request):
    return templates.TemplateResponse(request, "catalog_preview.html", {"request": request})


# ─── Env Overrides ───────────────────────────────────────────────────────

@router.post("/catalog/{plugin_id}/env")
@require_admin
async def catalog_env_upsert(request: Request, plugin_id: int,
                              environment: str = Form(...),
                              key: str = Form(...),
                              value: str = Form(...),
                              is_secret: str = Form("")):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO plugin_env_overrides (plugin_id, environment, key, value, is_secret)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (plugin_id, environment, key)
                DO UPDATE SET value = %s, is_secret = %s, updated_at = NOW()
            """, (plugin_id, environment, key, value, is_secret == "on",  # nosec B105: "on" = valeur de checkbox, pas un secret
                  value, is_secret == "on"))  # nosec B105: idem (valeur répétée pour l'UPSERT)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="env.override.upsert",
                      resource_type="plugin", resource_id=str(plugin_id),
                      payload={"env": environment, "key": key},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=env", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.delete("/catalog/{plugin_id}/env/{override_id}")
@require_admin
async def catalog_env_delete(request: Request, plugin_id: int, override_id: int):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM plugin_env_overrides WHERE id = %s AND plugin_id = %s",
                        (override_id, plugin_id))
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="env.override.delete",
                      resource_type="plugin", resource_id=str(plugin_id),
                      payload={"override_id": override_id},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=env", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/api/catalog/migrate-config-templates")
@require_admin
async def catalog_migrate_config_templates(request: Request):
    """One-shot migration: read config templates from filesystem, store in DB."""
    from app.main import _load_config_template
    conn = get_db_connection()
    migrated = []
    errors = []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, slug, device_type, config_template FROM plugins")
            cols = [d[0] for d in cur.description]
            plugins = [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]
            for p in plugins:
                if p["config_template"]:
                    migrated.append({"slug": p["slug"], "status": "skipped (already has template)"})
                    continue
                try:
                    # Try loading from filesystem for each standard profile to build a dm-config.json
                    template = {"configVersion": 1, "default": {}}
                    for profile in ("dev", "int", "prod"):
                        try:
                            cfg = _load_config_template(profile, device=p["device_type"],
                                                        device_name=p["slug"])
                            config_obj = cfg.get("config", cfg)
                            if profile == "dev":
                                template["default"] = config_obj
                            else:
                                # Only keep keys that differ from default
                                diff = {}
                                for k, v in config_obj.items():
                                    if template["default"].get(k) != v:
                                        diff[k] = v
                                if diff:
                                    template[profile] = diff
                        except FileNotFoundError:
                            pass
                    template = _apply_platform_defaults(template)
                    cur.execute("UPDATE plugins SET config_template = %s WHERE id = %s",
                                (json.dumps(template), p["id"]))
                    flags_svc.safe_reconcile_catalog(
                        cur, plugin_slug=p["slug"] or p["device_type"], template=template,
                        source="admin:migrate-config-templates")
                    migrated.append({"slug": p["slug"], "status": "migrated"})
                except Exception as e:
                    errors.append({"slug": p["slug"], "error": str(e)})
            conn.commit()
        return JSONResponse({"migrated": migrated, "errors": errors})
    except Exception as e:
        conn.rollback()
        return JSONResponse({"error": str(e)}, status_code=500)
    finally:
        conn.close()


@router.post("/api/catalog/{plugin_id}/config-template")
@require_admin_or_service_token
async def catalog_save_config_template(request: Request, plugin_id: int):
    """Save or update the dm-config.json template for a plugin.

    Accepte la session admin OIDC OU le token de service (x-admin-token), pour
    permettre au deploy-release.sh client de rafraîchir le template en CI.
    """
    body = await request.json()
    template = body.get("config_template")
    if not template or not isinstance(template, dict):
        return JSONResponse({"error": "config_template manquant ou invalide"}, status_code=400)
    # Apply platform defaults to server profiles
    template = _apply_platform_defaults(template)
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            ok = catalog_svc.update_plugin(cur, plugin_id, config_template=json.dumps(template))
            if not ok:
                return JSONResponse({"error": "Plugin non trouve"}, status_code=404)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="plugin.config_template.update",
                      resource_type="plugin", resource_id=str(plugin_id),
                      ip=request.client.host if request.client else None)
            # L'édition du template (admin UI ou CI via deploy-release.sh) doit
            # refléter ses featureToggles dans l'onglet Flags.
            try:
                _plugin = catalog_svc.get_plugin(cur, plugin_id)
                _slug = (_plugin or {}).get("slug") or (_plugin or {}).get("device_type")
            except Exception:
                _slug = None
            if _slug:
                flags_svc.safe_reconcile_catalog(
                    cur, plugin_slug=_slug, template=template,
                    actor=actor, source="admin:config-template")
            conn.commit()
        return JSONResponse({"ok": True})
    except Exception as e:
        conn.rollback()
        return JSONResponse({"error": str(e)}, status_code=500)
    finally:
        conn.close()


@router.get("/api/catalog/{plugin_id}/preview")
@require_admin
async def catalog_preview_config(request: Request, plugin_id: int, profile: str = "dev"):
    """Preview the final config JSON as the plugin would receive it."""
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            plugin = catalog_svc.get_plugin(cur, plugin_id)
            if not plugin:
                return JSONResponse({"error": "Plugin non trouve"}, status_code=404)
            # Simulate config loading
            from app.main import _apply_catalog_overrides, _apply_overrides, _load_config_template, _substitute_env
            cfg = _load_config_template(profile, device=plugin["device_type"],
                                        device_name=plugin["slug"], cur=cur)
            cfg = _substitute_env(cfg)
            cfg = _apply_overrides(cfg, profile=profile, device=plugin["device_type"])
            cfg = _apply_catalog_overrides(cfg, plugin_id=plugin_id, profile=profile, cur=cur)
            config_obj = cfg.get("config")
            if isinstance(config_obj, dict):
                config_obj["device_name"] = plugin["slug"]
                config_obj["config_path"] = f"/config/{plugin['slug']}/config.json"
        return JSONResponse(cfg)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    finally:
        conn.close()


# ─── Keycloak Clients ────────────────────────────────────────────────────

@router.get("/api/keycloak/defaults")
@require_admin
async def api_keycloak_defaults(request: Request):
    return JSONResponse(keycloak_svc.get_defaults())


@router.get("/api/keycloak/clients")
@require_admin
async def api_keycloak_clients(request: Request):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            clients = keycloak_svc.list_clients(cur)
        return JSONResponse(clients)
    finally:
        conn.close()


@router.post("/api/keycloak/clients")
@require_admin
async def api_keycloak_create_client(request: Request,
                                      client_id: str = Form(...),
                                      realm: str = Form(...),
                                      description: str = Form(""),
                                      client_type: str = Form("public"),
                                      redirect_uris: str = Form(""),
                                      pkce_enabled: str = Form("on")):
    uris = [u.strip() for u in redirect_uris.strip().splitlines() if u.strip()]
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            kc_id = keycloak_svc.create_client(
                cur, client_id=client_id, realm=realm, description=description,
                client_type=client_type, redirect_uris=uris,
                pkce_enabled=pkce_enabled == "on",
            )
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="keycloak.client.create",
                      resource_type="keycloak_client", resource_id=str(kc_id),
                      payload={"client_id": client_id, "realm": realm},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return JSONResponse({"ok": True, "id": kc_id, "client_id": client_id})
    except Exception as e:
        conn.rollback()
        return JSONResponse({"error": str(e)}, status_code=400)
    finally:
        conn.close()


@router.get("/api/keycloak/clients/{client_db_id}/export")
@require_admin
async def api_keycloak_export(request: Request, client_db_id: int):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            client = keycloak_svc.get_client(cur, client_db_id)
            if not client:
                raise HTTPException(404, "Client non trouve")
        export = keycloak_svc.export_keycloak_json(client)
        return JSONResponse(
            export,
            headers={"Content-Disposition": f'attachment; filename="keycloak-client-{client["client_id"]}.json"'}
        )
    finally:
        conn.close()


@router.post("/catalog/{plugin_id}/keycloak/link")
@require_admin
async def catalog_keycloak_link(request: Request, plugin_id: int,
                                 keycloak_client_id: int = Form(...),
                                 environment: str = Form("prod")):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            keycloak_svc.link_plugin_client(cur, plugin_id, keycloak_client_id, environment)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="keycloak.link",
                      resource_type="plugin", resource_id=str(plugin_id),
                      payload={"kc_client_id": keycloak_client_id, "env": environment},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=keycloak", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


# ─── Access (maturity + waitlist) ────────────────────────────────────────

@router.post("/catalog/{plugin_id}/access")
@require_admin
async def catalog_access_update(request: Request, plugin_id: int,
                                 maturity: str = Form("release"),
                                 access_mode: str = Form("open"),
                                 required_group: str = Form("")):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            catalog_svc.update_plugin(cur, plugin_id,
                                      maturity=maturity, access_mode=access_mode,
                                      required_group=required_group or None)
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="plugin.access.update",
                      resource_type="plugin", resource_id=str(plugin_id),
                      payload={"maturity": maturity, "access_mode": access_mode},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=access", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/catalog/{plugin_id}/waitlist/{wl_id}/approve")
@require_admin
async def catalog_waitlist_approve(request: Request, plugin_id: int, wl_id: int):
    conn = get_db_connection()
    try:
        actor = getattr(request.state, "admin_session", {})
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE plugin_waitlist SET status = 'approved', reviewed_by = %s, reviewed_at = NOW()
                WHERE id = %s AND plugin_id = %s
            """, (actor.get("email"), wl_id, plugin_id))
            audit_log(cur, actor=actor, action="waitlist.approve",
                      resource_type="plugin", resource_id=str(plugin_id),
                      payload={"waitlist_id": wl_id},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=access", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.post("/catalog/{plugin_id}/waitlist/{wl_id}/reject")
@require_admin
async def catalog_waitlist_reject(request: Request, plugin_id: int, wl_id: int):
    conn = get_db_connection()
    try:
        actor = getattr(request.state, "admin_session", {})
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE plugin_waitlist SET status = 'rejected', reviewed_by = %s, reviewed_at = NOW()
                WHERE id = %s AND plugin_id = %s
            """, (actor.get("email"), wl_id, plugin_id))
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=access", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


# ─── Alias ───────────────────────────────────────────────────────────────

@router.post("/catalog/{plugin_id}/alias")
@require_admin
async def catalog_alias_add(request: Request, plugin_id: int,
                             alias: str = Form(...)):
    alias = alias.strip().lower()
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO plugin_aliases (alias, plugin_id) VALUES (%s, %s)",
                        (alias, plugin_id))
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="alias.add",
                      resource_type="plugin", resource_id=str(plugin_id),
                      payload={"alias": alias},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=alias", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.delete("/catalog/{plugin_id}/alias/{alias}")
@require_admin
async def catalog_alias_delete(request: Request, plugin_id: int, alias: str):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM plugin_aliases WHERE alias = %s AND plugin_id = %s",
                        (alias, plugin_id))
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="alias.delete",
                      resource_type="plugin", resource_id=str(plugin_id),
                      payload={"alias": alias},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return RedirectResponse(f"/admin/catalog/{plugin_id}?tab=alias", status_code=303)
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()


@router.get("/api/catalog/{plugin_id}/alias-stats")
@require_admin
async def catalog_alias_stats(request: Request, plugin_id: int):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT alias, COUNT(*) AS total_calls,
                       COUNT(DISTINCT client_uuid) FILTER (WHERE client_uuid IS NOT NULL) AS unique_devices
                FROM alias_access_log
                WHERE plugin_id = %s AND accessed_at > NOW() - INTERVAL '7 days'
                GROUP BY alias ORDER BY total_calls DESC
            """, (plugin_id,))
            cols = [d[0] for d in cur.description]
            stats = [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]
        return JSONResponse(stats)
    finally:
        conn.close()


# ─── Plugin Logo ─────────────────────────────────────────────────────────

@router.post("/catalog/{plugin_id}/logo")
@require_admin
async def catalog_upload_logo(request: Request, plugin_id: int,
                              logo: UploadFile | None = File(None)):
    """Upload plugin logo/mascot."""
    allowed_ext = {".png", ".jpg", ".jpeg", ".svg", ".webp"}
    filename = (logo.filename if logo else "") or ""
    if not filename:
        return _vers_onglet_edition(plugin_id, erreur="Choisissez d'abord un fichier d'image.")
    ext = os.path.splitext(filename)[1].lower()
    if ext not in allowed_ext:
        return _vers_onglet_edition(plugin_id, erreur=f"Format non supporté ({ext or 'sans extension'}) : "
                                                      "utiliser PNG, JPG, SVG ou WebP.")

    data = await logo.read()
    if len(data) > 2 * 1024 * 1024:
        return _vers_onglet_edition(plugin_id, erreur="Fichier trop volumineux (2 Mo au plus).")
    if not data:
        return _vers_onglet_edition(plugin_id, erreur="Le fichier est vide.")

    import base64 as _b64
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".svg": "image/svg+xml", ".webp": "image/webp"}.get(ext, "image/png")
    data_url = f"data:{mime};base64,{_b64.b64encode(data).decode()}"

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            if not catalog_svc.update_plugin(cur, plugin_id, icon_url=data_url):
                raise HTTPException(404, "Plugin non trouve")
            actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=actor, action="plugin.logo.upload",
                      resource_type="plugin", resource_id=str(plugin_id),
                      payload={"filename": filename, "size": len(data)},
                      ip=request.client.host if request.client else None)
            conn.commit()
        return _vers_onglet_edition(plugin_id)
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        logger.warning("logo du plugin %s refusé : %s", plugin_id, e)
        return _vers_onglet_edition(plugin_id, erreur=f"Logo non enregistré : {str(e).splitlines()[0]}")
    finally:
        conn.close()


# ─── Files API (internal, token-secured — allows DM API pods to pull binaries) ───

def _files_token_check(request: Request) -> bool:
    expected = os.getenv("DM_QUEUE_ADMIN_TOKEN", "").strip()
    if not expected:
        return False
    import hmac
    return hmac.compare_digest(
        (request.headers.get("x-admin-token") or "").strip(), expected
    )


@router.put("/api/files/upload/{path:path}")
async def admin_files_upload(request: Request, path: str, file: UploadFile = File(...)):
    """Store a binary file on the admin persistent volume (token-secured)."""
    if not _files_token_check(request):
        raise HTTPException(403, "Invalid token")
    base = os.getenv("DM_LOCAL_BINARIES_DIR", "/data/content/binaries")
    full = safe_path_join(base, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    data = await file.read()
    with open(full, "wb") as f:
        f.write(data)
    return JSONResponse({"ok": True, "path": path, "size": len(data)})


@router.get("/api/files/{path:path}")
async def admin_files_get(request: Request, path: str):
    """Serve a local binary file (token-secured, used by API pods for pull-on-miss)."""
    if not _files_token_check(request):
        raise HTTPException(403, "Invalid token")
    base = os.getenv("DM_LOCAL_BINARIES_DIR", "/data/content/binaries")
    full = safe_path_join(base, path)
    if not os.path.isfile(full):
        raise HTTPException(404, "File not found")
    return FileResponse(full)


@router.get("/api/files")
async def admin_files_list(request: Request, prefix: str = ""):
    """List binary files (token-secured)."""
    if not _files_token_check(request):
        raise HTTPException(403, "Invalid token")
    base = os.getenv("DM_LOCAL_BINARIES_DIR", "/data/content/binaries")
    target = safe_path_join(base, prefix) if prefix else base
    if not os.path.isdir(target):
        return JSONResponse({"files": []})
    result = []
    for root, _dirs, files in os.walk(target):
        for fn in files:
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, base)
            result.append({"path": rel, "size": os.path.getsize(full)})
    return JSONResponse({"files": sorted(result, key=lambda x: x["path"]), "total": len(result)})


# ─── Dashboard APIs ──────────────────────────────────────────────────────

@router.get("/api/debug/status", response_class=HTMLResponse)
@require_admin
async def api_debug_status(request: Request):
    """HTMX fragment: service availability banner for dashboard."""
    import time as _time
    import urllib.request as urlreq

    checks = {}
    # DB
    t0 = _time.monotonic()
    try:
        conn = get_db_connection()
        conn.cursor().execute("SELECT 1")
        conn.close()
        checks["db"] = {"ok": True, "ms": round((_time.monotonic()-t0)*1000)}
    except Exception:
        checks["db"] = {"ok": False, "ms": round((_time.monotonic()-t0)*1000)}

    # Keycloak — use JWKS endpoint (cluster-internal, no auth required)
    import urllib.error as _urllib_error
    jwks_url = os.getenv("DM_AUTH_JWKS_URL", "")
    if jwks_url:
        t0 = _time.monotonic()
        try:
            urlreq.urlopen(jwks_url, timeout=5)
            checks["keycloak"] = {"ok": True, "ms": round((_time.monotonic()-t0)*1000)}
        except Exception:
            checks["keycloak"] = {"ok": False, "ms": round((_time.monotonic()-t0)*1000)}

    # LLM — tolerate 401/403 (relay auth required, but service is reachable)
    llm_url = os.getenv("LLM_BASE_URL", "")
    if llm_url:
        t0 = _time.monotonic()
        try:
            token = os.getenv("LLM_API_TOKEN", "")
            req = urlreq.Request(f"{llm_url.rstrip('/')}/models",
                                 headers={"Authorization": f"Bearer {token}"})
            urlreq.urlopen(req, timeout=5)
            checks["llm"] = {"ok": True, "ms": round((_time.monotonic()-t0)*1000)}
        except _urllib_error.HTTPError as e:
            checks["llm"] = {"ok": e.code in (401, 403), "ms": round((_time.monotonic()-t0)*1000)}
        except Exception:
            checks["llm"] = {"ok": False, "ms": round((_time.monotonic()-t0)*1000)}

    # Relay — omis quand il n'est pas déployé (variable vide), comme keycloak et llm
    # quand ils ne sont pas configurés : règle unique dans app.services.relay_assistant.
    from app.services import relay_assistant
    relay_healthz = relay_assistant.healthz_url()
    if relay_healthz:
        t0 = _time.monotonic()
        try:
            urlreq.urlopen(relay_healthz, timeout=3)
            checks["relay"] = {"ok": True, "ms": round((_time.monotonic()-t0)*1000)}
        except Exception:
            checks["relay"] = {"ok": False, "ms": round((_time.monotonic()-t0)*1000)}

    all_ok = all(c["ok"] for c in checks.values())
    down = [k for k, v in checks.items() if not v["ok"]]

    if all_ok:
        banner = '<div class="dm-flash dm-flash--success" style="margin-bottom:0;display:flex;justify-content:space-between;align-items:center;">'
        banner += '<span>&#9679; Tous les services sont operationnels</span>'
        detail = " | ".join(f'{k} {v["ms"]}ms' for k, v in checks.items())
        banner += f'<span style="font-size:0.8rem;color:#666;">{detail} &mdash; <a href="/admin/debug">Details</a></span>'
        banner += '</div>'
    else:
        banner = '<div class="dm-flash dm-flash--warning" style="margin-bottom:0;display:flex;justify-content:space-between;align-items:center;">'
        banner += f'<span>&#9684; Service degrade &mdash; {", ".join(down)} indisponible(s)</span>'
        banner += '<a href="/admin/debug" style="font-size:0.8rem;">Details</a>'
        banner += '</div>'

    return HTMLResponse(banner)


@router.get("/api/llm-traffic")
@require_admin
async def api_llm_traffic(request: Request, period: str = "1J"):
    """Trafic LLM pour l'histogramme du dashboard (chat vs embeddings).

    Source : table llm_traffic (buckets 5 min agrégés par le proxy —
    app/llm/traffic.py). Non-fatal : table absente → séries vides.
    """
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            try:
                data = {
                    "series": llm_traffic_svc.series(cur, period),
                    "tiles": llm_traffic_svc.tiles(cur),
                }
            except Exception:
                data = {"series": [], "tiles": {}}
        return JSONResponse(data)
    finally:
        conn.close()


@router.get("/api/adoption")
@require_admin
async def api_adoption(request: Request, period: str = "1M", mode: str = "device"):
    """Adoption metrics for dashboard chart.

    `mode` : axe de comptage de TOUT le widget (tuiles + courbe) —
    `device` = par poste (COUNT DISTINCT client_uuid, comportement historique),
    `user` = par utilisateur (COUNT DISTINCT email — CITEXT NOT NULL + index
    sur provisioning ET device_connections). Un 3e mode « total » serait
    redondant : uq_prov_active garantit 1 enrôlement actif max par device.
    """
    intervals = {"1J": "1 day", "1S": "7 days", "1M": "30 days", "3M": "90 days", "6M": "180 days"}
    interval = intervals.get(period, "30 days")
    # Allow-list stricte (comme `intervals`) : la valeur interpolée dans les
    # f-strings SQL vient de CE dict, jamais de l'entrée utilisateur.
    mode_cols = {"device": "client_uuid", "user": "email"}
    if mode not in mode_cols:
        mode = "device"
    col = mode_cols[mode]
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(DISTINCT {col}) FROM provisioning WHERE status = 'ENROLLED'")
            total = cur.fetchone()[0]
            cur.execute(f"""
                SELECT COUNT(DISTINCT {col}) FROM provisioning
                WHERE status = 'ENROLLED' AND created_at > NOW() - INTERVAL '{interval}'
            """)
            new_period = cur.fetchone()[0]
            # « actifs 7j » : clients vus par le heartbeat /config
            # (plugin_installations, vrais client_uuid) — même population que
            # le dénominateur (enrôlés). device_connections était pollué par
            # les jti aléatoires des tokens télémétrie → ratios > 100 % (630 %
            # constaté sur int).
            if mode == "user":
                cur.execute("""
                    SELECT COUNT(DISTINCT email) FROM plugin_installations
                    WHERE last_seen_at > NOW() - INTERVAL '7 days' AND email <> ''
                """)
            else:
                cur.execute("""
                    SELECT COUNT(DISTINCT client_uuid) FROM plugin_installations
                    WHERE last_seen_at > NOW() - INTERVAL '7 days'
                """)
            active_7d = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM plugins WHERE status = 'active'")
            plugins_count = cur.fetchone()[0]
            # Timeseries — total (rétro-compat)
            cur.execute(f"""
                SELECT d::date AS date, COUNT(DISTINCT p.{col}) AS enrolled
                FROM generate_series(NOW() - INTERVAL '{interval}', NOW(), '1 day') d
                LEFT JOIN provisioning p ON p.status = 'ENROLLED' AND p.created_at <= d
                GROUP BY d::date ORDER BY d::date
            """)
            timeseries = [{"date": str(r[0]), "enrolled": r[1]} for r in cur.fetchall()]
            # Timeseries PAR PLUGIN — provisioning.device_name = slug du plugin
            # (le client enrôle avec l'identifiant du plugin ; client_uuid =
            # plugin_uuid → 1 ligne par poste×plugin). Slug canonique résolu
            # via plugins.slug puis plugin_aliases, sinon device_name brut.
            cur.execute(f"""
                SELECT d::date AS date,
                       COALESCE(pl.slug, pl2.slug, p.device_name) AS slug,
                       COUNT(DISTINCT p.{col}) AS enrolled
                FROM generate_series(NOW() - INTERVAL '{interval}', NOW(), '1 day') d
                LEFT JOIN provisioning p ON p.status = 'ENROLLED' AND p.created_at <= d
                LEFT JOIN plugins pl        ON pl.slug  = p.device_name
                LEFT JOIN plugin_aliases pa ON pa.alias = p.device_name
                LEFT JOIN plugins pl2       ON pl2.id   = pa.plugin_id
                GROUP BY 1, 2 ORDER BY 1
            """)
            per_plugin: dict[str, list] = {}
            for r in cur.fetchall():
                if r[1] is None:
                    continue  # jours sans aucun enrôlement (LEFT JOIN à vide)
                per_plugin.setdefault(r[1], []).append({"date": str(r[0]), "enrolled": r[2]})
        return JSONResponse({
            "period": period,
            "mode": mode,
            "summary": {
                "total": total, "new_period": new_period,
                "active_pct": round(active_7d / total * 100) if total else 0,
                "plugins": plugins_count,
            },
            "timeseries": timeseries,
            # Une série par plugin, ordre alphabétique STABLE (les couleurs
            # suivent l'entité, pas le rang d'arrivée)
            "series": [{"slug": slug, "points": pts} for slug, pts in sorted(per_plugin.items())],
        })
    finally:
        conn.close()


# ─── Debug Page ──────────────────────────────────────────────────────────

def _llm_models_detail() -> str:
    """Détail de la ligne LLM du debug : modèle de chat + modèle d'embedding.

    L'embedding vient du registre runtime_config (valeur EFFECTIVE, surcharges
    comprises — la même que celle diffusée aux plugins dans `embdModel`), avec
    repli sur l'env si le registre est indisponible. Vide = embedder désactivé.
    """
    model = os.getenv("DEFAULT_MODEL_NAME", "?")
    try:
        from app import runtime_config as _rc
        embd = str(_rc.cfg("EMBD_MODEL_NAME", "") or "")
    except Exception:
        embd = str(os.getenv("EMBD_MODEL_NAME", "") or "")
    return f"{model} · embed: {embd or '(désactivé)'}"


def _relay_check_detail(urlopen) -> str:
    """Détail du contrôle « Relay-assistant » de la page de debug.

    Variable absente : défaut docker-compose (le relais est un conteneur voisin).
    Variable présente mais VIDE : le chart n'a pas déployé le relais nginx — en
    production, l'api sert /relay-assistant/* elle-même (_RELAY_UPSTREAM_MAP) et
    c'est voulu. Ce n'est pas une erreur, et surtout pas « unknown url type:
    '/healthz' » : un chemin sans hôte n'est pas un état de service.
    """
    from app.services import relay_assistant
    healthz = relay_assistant.healthz_url()
    if not healthz:
        return "non déployé"
    with urlopen(healthz, timeout=3):
        pass
    return "nginx OK"


def _relay_chain_checks(client_factory=None) -> tuple[None, dict]:
    """Lignes « Relais api → <cible> » de la page de debug : la chaîne réelle du relais
    servi par l'api (api → proxy de sortie → upstream), une par cible configurée.

    C'est l'api qui porte le proxy de sortie et le vrai trafic : quand l'admin tourne à
    part (DM_RUNTIME_MODE=admin), on interroge l'api sur son Service interne
    (DM_API_INTERNAL_URL, posé par le chart) ; en mode all, on sonde directement.
    Jamais d'erreur levée : la page de debug ne doit pas tomber avec le proxy.
    """
    import time as _time

    from app.services import relay_probe
    prefixe = "Relais api → "
    mode = str(settings.runtime_mode or "api").strip().lower()
    if mode in ("api", "all"):
        res = relay_probe.sonder_toutes()
    else:
        base, source = _api_internal_url()
        if not base:
            return None, {prefixe + "?": {"status": "error", "latency_ms": 0,
                          "detail": "adresse de l'api inconnue : ni DM_API_INTERNAL_URL, ni DM_INTERNAL_URL, "
                                    "ni HOSTNAME de la forme <release>-admin-…"}}
        jeton = os.getenv("DM_QUEUE_ADMIN_TOKEN", "")
        t0 = _time.monotonic()
        try:
            factory = client_factory or (lambda: httpx.Client(trust_env=False, timeout=8))
            with factory() as client:
                r = client.get(f"{base}/ops/relay/probe", headers={"X-Internal-Token": jeton})
            if r.status_code == 401:
                return None, {prefixe + "?": {"status": "error", "latency_ms": round((_time.monotonic()-t0)*1000),
                              "detail": "l'api refuse la sonde : jeton DM_QUEUE_ADMIN_TOKEN absent ou différent "
                                        f"({base}, {source})"}}
            r.raise_for_status()
            res = r.json()
        except Exception as e:
            return None, {prefixe + "?": {"status": "error", "latency_ms": round((_time.monotonic()-t0)*1000),
                          "detail": f"l'api ne répond pas sur /ops/relay/probe ({base}, {source}) : {str(e)[:80]}"}}
    cibles = res.get("cibles") or {}
    if not cibles:
        return None, {prefixe + "?": {"status": "ok", "latency_ms": 0,
                      "detail": "aucune cible configurée (RELAY_*_UPSTREAM)"}}
    return None, {prefixe + c: {"status": v.get("status", "error"), "latency_ms": v.get("latency_ms", 0),
                                "detail": relay_probe.detail_complet(v)} for c, v in cibles.items()}


def _api_internal_url() -> tuple[str | None, str]:
    """Où l'admin joint l'api dans le cluster, et d'où vient cette adresse.

    1. DM_API_INTERNAL_URL (chart, Service .svc) ; 2. DM_INTERNAL_URL (déjà posé par le
    chart ET par le kustomize du DGX, nom court du Service de l'api) ; 3. à défaut, le nom
    du Deployment de l'admin déduit de HOSTNAME (<nom>-<rs>-<pod>) en remplaçant le
    suffixe -admin par -api, comme le chart nomme ses Services. Une nouvelle image ne
    doit pas créer de rouge avant que le chart ou le kustomize suive.
    """
    for var in ("DM_API_INTERNAL_URL", "DM_INTERNAL_URL"):
        v = (os.getenv(var) or "").strip().rstrip("/")
        if v:
            return v, f"variable {var}"
    morceaux = (os.getenv("HOSTNAME") or "").strip().split("-")
    if len(morceaux) >= 4:
        deploiement = "-".join(morceaux[:-2])
        if deploiement.endswith("-admin"):
            return f"http://{deploiement[: -len('-admin')]}-api", "défaut déduit de HOSTNAME"
    return None, "aucune source"


# Variables fixées par le déploiement, affichées en lecture seule sur la page de debug.
# Les clés modifiables (runtime_config.EDITABLE_KEYS) sont dans la table éditable, pas ici.
_VARIABLES_DE_DEPLOIEMENT = (
    "PUBLIC_BASE_URL", "DM_APP_ENV", "DM_CONFIG_PROFILE", "DM_PORT", "DM_RUNTIME_MODE",
    "DM_RELAY_ENABLED", "DM_TELEMETRY_ENABLED",
    "KEYCLOAK_ISSUER_URL", "KEYCLOAK_REALM", "KEYCLOAK_CLIENT_ID",
    "KEYCLOAK_REDIRECT_URI", "KEYCLOAK_ALLOWED_REDIRECT_URI",
    "LLM_BASE_URL", "LLM_API_TOKEN", "DEFAULT_MODEL_NAME",
    "API_BASE", "RELAY_ASSISTANT_BASE_URL", "COMPTE_RENDU_URL",
    "COMU_URL", "TELEMETRY_ENDPOINT", "TELEMETRY_KEY",
    "DM_S3_BUCKET", "DATABASE_URL",
    "DM_TOOLS_SECRET_ENVS", "DM_ADDIN_WORD_DIR",
)
# Des noms de variables, pas des valeurs : à montrer en clair malgré « SECRET » dans le nom.
_VARIABLES_EN_CLAIR = frozenset({"DM_TOOLS_SECRET_ENVS"})


def _variables_de_deploiement() -> list[dict]:
    """Variables du pod d'administration fixées par le déploiement, secrets masqués."""
    from app.services.crypto import is_sensitive_key, mask_secret
    lignes = []
    for key in _VARIABLES_DE_DEPLOIEMENT:
        if key in rcfg.EDITABLE_KEYS:
            continue
        val = os.getenv(key, "")
        if val and key not in _VARIABLES_EN_CLAIR and is_sensitive_key(key):
            val = mask_secret(val)
        lignes.append({"key": key, "value": val or "(vide)"})
    return lignes


def _tools_secrets_de_l_api(client_factory=None) -> tuple[list | None, str]:
    """Secrets du relais d'outils vus par l'api : (liste, "") ou (None, raison).

    L'api porte les secrets des amonts : en mode all ou api, on lit localement ; quand
    l'admin tourne à part, on interroge l'api comme pour la chaîne du relais.
    """
    from app.tools import registry as tools_registry
    mode = str(settings.runtime_mode or "api").strip().lower()
    if mode in ("api", "all"):
        return tools_registry.etat_secrets(), ""
    base, source = _api_internal_url()
    if not base:
        return None, "adresse de l'api inconnue"
    try:
        factory = client_factory or (lambda: httpx.Client(trust_env=False, timeout=8))
        with factory() as client:
            r = client.get(f"{base}/ops/tools/secrets",
                           headers={"X-Internal-Token": os.getenv("DM_QUEUE_ADMIN_TOKEN", "")})
        if r.status_code == 404:
            return None, "non rapportés par l'api (version antérieure)"
        if r.status_code == 401:
            return None, f"l'api refuse la question : jeton DM_QUEUE_ADMIN_TOKEN absent ou différent ({source})"
        r.raise_for_status()
        return list(r.json().get("secrets") or []), ""
    except Exception as e:
        return None, f"l'api ne répond pas sur /ops/tools/secrets ({base}, {source}) : {str(e)[:80]}"


def _tools_relay_check(urlopen=None, client_factory=None) -> tuple[str, dict]:
    """Ligne « Relais d'outils » de la page de debug : état du registre, sonde de santé des
    amonts qui en déclarent une (health_path, sans jeton), et secrets des amonts tels que
    l'api les voit. Un secret absent ou non admis met la ligne en rouge en nommant le
    service et la variable : c'est ce qui a coûté un diagnostic en prod (503 sans cause).
    Lecture seule, jamais d'appel d'outil, jamais de valeur de secret.
    """
    import time as _time
    import urllib.error as urllib_error
    import urllib.request as urlreq

    from app import runtime_config as _rc
    from app.tools.registry import enabled as _tools_enabled
    from app.tools.registry import parse_registry, services_actifs
    nom = "Relais d'outils"
    urlopen = urlopen or urlreq.urlopen
    t0 = _time.monotonic()

    def _ligne(status, detail):
        return nom, {"status": status, "latency_ms": round((_time.monotonic() - t0) * 1000), "detail": detail}

    try:
        if not _tools_enabled():
            return _ligne("ok", "désactivé (DM_TOOLS_ENABLED)")
        declares = parse_registry(str(_rc.cfg("DM_TOOLS_REGISTRY", "") or ""))
        if not declares:
            return _ligne("ok", "activé, registre vide")
        actifs = services_actifs()
        parts = []
        for s in actifs:
            etat = f"{s.id} ({s.protocol}, {len(s.tools)} outil(s))"
            if s.health_path:
                base = s.upstream.rsplit("/", 1)[0] if s.protocol == "mcp" else s.upstream
                try:
                    with urlopen(f"{base}{s.health_path}", timeout=4) as r:
                        etat += f" santé HTTP {r.status}"
                except urllib_error.HTTPError as e:
                    etat += f" santé HTTP {e.code}"
                except OSError:
                    etat += " santé injoignable"
            parts.append(etat)
        ecartes = len(declares) - len(actifs)
        if ecartes:
            parts.append(f"{ecartes} hors profil")
        secrets, raison = _tools_secrets_de_l_api(client_factory)
        if secrets is None:
            parts.append(f"secrets : {raison}")
            return _ligne("ok", " ; ".join(parts))
        problemes = [f"{e['service']} : {e['nom']} absente ou vide dans l'api" for e in secrets
                     if e.get("admis") and not e.get("present")]
        problemes += [f"{e['service']} refusé : {e['nom']} n'est pas dans DM_TOOLS_SECRET_ENVS" for e in secrets
                      if not e.get("admis")]
        if problemes:
            return _ligne("error", " ; ".join(problemes + parts))
        if secrets:
            parts.append(f"secrets renseignés ({', '.join(e['nom'] for e in secrets)})")
        return _ligne("ok", " ; ".join(parts))
    except Exception as e:
        return _ligne("error", str(e)[:200])


@router.get("/debug", response_class=HTMLResponse)
@require_admin
async def debug_page(request: Request):
    """Full debug page with all service health checks."""
    import concurrent.futures
    import platform
    import socket
    import time as _time
    import urllib.error as urllib_error
    import urllib.request as urlreq

    def _check(name, fn):
        t0 = _time.monotonic()
        try:
            detail = fn()
            return name, {"status": "ok", "latency_ms": round((_time.monotonic()-t0)*1000), "detail": detail}
        except Exception as e:
            return name, {"status": "error", "latency_ms": round((_time.monotonic()-t0)*1000), "detail": str(e)[:120]}

    def check_db():
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM pg_tables WHERE schemaname='public'")
        n = cur.fetchone()[0]
        conn.close()
        return f"{n} tables"

    def check_keycloak():
        # Use JWKS URL (cluster-internal, no auth required) as primary check
        jwks_url = os.getenv("DM_AUTH_JWKS_URL", "")
        if jwks_url:
            with urlreq.urlopen(jwks_url, timeout=5) as r:
                data = json.loads(r.read())
            n_keys = len(data.get("keys", []))
            return f"{os.getenv('KEYCLOAK_REALM','?')}, {n_keys} keys"
        # Fallback: openid-configuration via issuer
        from app.admin.auth import _oidc_issuer_url
        issuer = _oidc_issuer_url()
        if not issuer:
            return "non configure"
        with urlreq.urlopen(f"{issuer.rstrip('/')}/.well-known/openid-configuration", timeout=5) as r:
            data = json.loads(r.read())
        return f"{os.getenv('KEYCLOAK_REALM','?')}, {len([k for k in data if 'endpoint' in k])} endpoints"

    def check_llm():
        llm_url = os.getenv("LLM_BASE_URL", "")
        if not llm_url:
            return "non configure"
        token = os.getenv("LLM_API_TOKEN", "")
        models = _llm_models_detail()
        req = urlreq.Request(f"{llm_url.rstrip('/')}/models",
                             headers={"Authorization": f"Bearer {token}"})
        try:
            with urlreq.urlopen(req, timeout=5):
                pass
            return models
        except urllib_error.HTTPError as e:
            if e.code in (401, 403):
                return f"{models} (accessible, auth relay requise)"
            raise
        except OSError:
            return f"{models} (upstream injoignable)"

    def check_relay():
        return _relay_check_detail(urlreq.urlopen)

    def check_telemetry():
        url = os.getenv("DM_TELEMETRY_UPSTREAM_ENDPOINT", "")
        if not url:
            return "non configure"
        payload = b'{"resourceSpans":[]}'
        req = urlreq.Request(url, data=payload, method="POST",
                             headers={"Content-Type": "application/json"})
        with urlreq.urlopen(req, timeout=5):
            pass
        return "accessible"

    # Run checks in parallel
    checks = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
        futures = [
            pool.submit(_check, "PostgreSQL", check_db),
            pool.submit(_check, "Keycloak OIDC", check_keycloak),
            pool.submit(_check, "LLM", check_llm),
            pool.submit(_check, "Relay-assistant nginx", check_relay),
            pool.submit(_tools_relay_check),
            pool.submit(_check, "Telemetrie upstream", check_telemetry),
            pool.submit(_relay_chain_checks),
        ]
        for f in concurrent.futures.as_completed(futures, timeout=15):
            name, result = f.result()
            if name is None:  # la chaîne du relais : une ligne par cible
                checks.update(result)
            else:
                checks[name] = result

    config_vars = _variables_de_deploiement()

    # DB stats
    db_stats = []
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename")
        for (tbl,) in cur.fetchall():
            try:
                cur.execute(f"SELECT COUNT(*) FROM {tbl}")
                db_stats.append({"table": tbl, "rows": cur.fetchone()[0]})
            except Exception:
                db_stats.append({"table": tbl, "rows": "?"})
        conn.close()
    except Exception:
        pass

    # System
    system_info = {
        "hostname": socket.gethostname(),
        "python": platform.python_version(),
        "uptime": "N/A",
    }

    # Telemetry info
    from app.main import _resolve_public_telemetry_endpoint
    telemetry_info = {
        "enabled": os.getenv("DM_TELEMETRY_ENABLED", "true"),
        "public_endpoint": _resolve_public_telemetry_endpoint(),
        "upstream_endpoint": os.getenv("DM_TELEMETRY_UPSTREAM_ENDPOINT", "(vide)"),
        "upstream_auth_type": os.getenv("DM_TELEMETRY_UPSTREAM_AUTH_TYPE", ""),
        "token_ttl": os.getenv("DM_TELEMETRY_TOKEN_TTL_SECONDS", "300"),
        "require_token": os.getenv("DM_TELEMETRY_REQUIRE_TOKEN", "true"),
        "max_body_size_mb": os.getenv("DM_TELEMETRY_MAX_BODY_SIZE_MB", "2"),
        "grafana_url": os.getenv("DM_TELEMETRY_GRAFANA_URL", ""),
    }

    # Export parc → suivi-beta (état + journal des cycles, best-effort)
    from app.services import parc_export as parc_export_svc
    parc_export_info = parc_export_svc.etat_pour_debug()

    return templates.TemplateResponse(request, "debug.html", {
        "request": request, "checks": checks, "config_vars": config_vars,
        "db_stats": db_stats, "system_info": system_info,
        "telemetry_info": telemetry_info,
        "parc_export": parc_export_info,
        "editable_config": rcfg.effective_view(),
        "config_editing_enabled": rcfg.editing_enabled(),
        "config_secrets_encryption": secrets_encryption_available(),
    })


@router.post("/parc-export/run")
@require_admin
async def parc_export_run(request: Request):
    """« Exporter maintenant » : force un cycle d'export parc (tracé en audit).

    Si ce pod n'exporte pas (mode admin : pas de proxy de sortie, pas de secret),
    la demande est déposée en base et le worker la prend à son prochain réveil ;
    en mode all, le cycle part d'ici."""
    if not _verify_csrf(request):
        raise HTTPException(403, "CSRF token invalid")
    from starlette.concurrency import run_in_threadpool

    resultat = await run_in_threadpool(_parc_export_declencher)
    actor = getattr(request.state, "admin_session", {})
    try:
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                audit_log(cur, actor=actor, action="parc_export.run",
                          resource_type="parc_export", resource_id="manual",
                          payload=resultat,
                          ip=request.client.host if request.client else None)
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.exception("audit parc_export.run failed")
    return JSONResponse({"ok": resultat.get("statut") in ("envoye", "resynchronise", "demande_transmise"),
                         **resultat})


def _parc_export_declencher() -> dict:
    """Cycle immédiat si ce processus exporte (mode all), sinon délégation au worker."""
    from app.services import parc_export as parc_export_svc
    if parc_export_svc.exporte_ici():
        return parc_export_svc.executer_cycle(force=True)
    return parc_export_svc.demander_cycle()


# ─── Runtime config overrides (editable from the debug page) ────────────────

def _audit_config_denied(request: Request, key: str, reason: str) -> None:
    try:
        conn = get_db_connection()
        with conn.cursor() as cur:
            audit_log(cur, actor=getattr(request.state, "admin_session", {}),
                      action="config.override.denied", resource_type="runtime_config",
                      resource_id=key, payload={"reason": reason},
                      ip=request.client.host if request.client else None)
            conn.commit()
        conn.close()
    except Exception:
        pass


@router.get("/api/config")
@require_admin
async def config_list(request: Request):
    # Refresh from DB so the admin view reflects other admins' changes (best-effort).
    try:
        rcfg.force_local_reload()
    except Exception:
        pass
    return JSONResponse({
        "editable": rcfg.effective_view(),
        "editing_enabled": rcfg.editing_enabled(),
        "secrets_encryption": secrets_encryption_available(),
    })


@router.put("/api/config/{key}")
@require_admin
async def config_set(request: Request, key: str):
    if not rcfg.editing_enabled():
        _audit_config_denied(request, key, "editing disabled")
        raise HTTPException(403, "runtime config editing is disabled")
    if not _verify_csrf(request):
        raise HTTPException(403, "CSRF token invalid")
    spec = rcfg.EDITABLE_KEYS.get(key)
    if spec is None:
        _audit_config_denied(request, key, "unknown key")
        raise HTTPException(404, "unknown or non-editable key")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "invalid JSON body") from None
    try:
        py = rcfg.coerce_input(spec, body.get("value"))
    except (ValueError, TypeError) as e:
        raise HTTPException(400, f"invalid value: {e}") from e

    is_secret = spec.sensitive
    if is_secret:
        if not secrets_encryption_available():
            raise HTTPException(503, "secret editing unavailable: DM_CONFIG_SECRET_KEY missing")
        stored = encrypt_secret(str(py))
    else:
        stored = rcfg.to_stored_value(spec, py)

    actor = getattr(request.state, "admin_session", {})
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            old = rcfg_svc.get_override(cur, key)
            rcfg_svc.set_override(cur, key=key, value=stored, value_type=spec.type,
                                  is_secret=is_secret, actor_email=actor.get("email"))
            gen = rcfg.bump_generation(conn, actor.get("email"))
            payload = {"hot_reloadable": spec.hot_reloadable, "generation": gen}
            if is_secret:
                payload["secret"] = True
            else:
                payload["after"] = py
                if old is not None:
                    payload["before"] = old.get("value")
            audit_log(cur, actor=actor, action="config.override.set",
                      resource_type="runtime_config", resource_id=key, payload=payload,
                      ip=request.client.host if request.client else None)
            conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()
    try:
        rcfg.force_local_reload()
    except Exception:
        pass
    return JSONResponse({"ok": True, "key": key,
                         "restart_required": not spec.hot_reloadable, "generation": gen})


@router.delete("/api/config/{key}")
@require_admin
async def config_reset(request: Request, key: str):
    if not rcfg.editing_enabled():
        raise HTTPException(403, "runtime config editing is disabled")
    if not _verify_csrf(request):
        raise HTTPException(403, "CSRF token invalid")
    if key not in rcfg.EDITABLE_KEYS:
        raise HTTPException(404, "unknown or non-editable key")
    actor = getattr(request.state, "admin_session", {})
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            existed = rcfg_svc.delete_override(cur, key)
            gen = rcfg.bump_generation(conn, actor.get("email"))
            audit_log(cur, actor=actor, action="config.override.reset",
                      resource_type="runtime_config", resource_id=key,
                      payload={"existed": existed, "generation": gen},
                      ip=request.client.host if request.client else None)
            conn.commit()
    except Exception as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    finally:
        conn.close()
    try:
        rcfg.force_local_reload()
    except Exception:
        pass
    return JSONResponse({"ok": True, "key": key, "reset": existed, "generation": gen})


@router.get("/api/config/propagation")
@require_admin
async def config_propagation(request: Request):
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            state = rcfg_svc.get_state(cur)
            pods = rcfg_svc.list_pods(cur)
    finally:
        conn.close()
    gen = int(state.get("generation") or 0)
    stale_after = 30
    for p in pods:
        age = p.get("heartbeat_age_s") or 0
        p["alive"] = age <= stale_after
        p["up_to_date"] = bool(p["alive"] and int(p.get("applied_generation") or 0) >= gen)
    return JSONResponse({
        "generation": gen, "pods": pods,
        "summary": {"total": len(pods),
                    "alive": sum(1 for p in pods if p["alive"]),
                    "up_to_date": sum(1 for p in pods if p["up_to_date"])},
    })


@router.post("/api/config/verify")
@require_admin
async def config_verify(request: Request):
    """Actively probe each enrolled pod's /internal/config/state to confirm reload."""
    if not _verify_csrf(request):
        raise HTTPException(403, "CSRF token invalid")
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            state = rcfg_svc.get_state(cur)
            pods = rcfg_svc.list_pods(cur)
    finally:
        conn.close()
    gen = int(state.get("generation") or 0)
    token = os.getenv("DM_QUEUE_ADMIN_TOKEN", "")
    results = []
    for p in pods:
        ip = p.get("pod_ip")
        port = p.get("port") or 3001
        entry = {"pod_name": p["pod_name"], "runtime_mode": p.get("runtime_mode")}
        if not ip:
            entry.update({"reachable": False, "detail": "no pod_ip"})
            results.append(entry)
            continue
        try:
            r = httpx.get(f"http://{ip}:{port}/internal/config/state",
                          headers={"X-Internal-Token": token}, timeout=3)
            if r.status_code == 200:
                data = r.json()
                entry.update({
                    "reachable": True,
                    "applied_generation": data.get("applied_generation"),
                    "up_to_date": int(data.get("applied_generation") or 0) >= gen,
                    "health": data.get("health"),
                })
            else:
                entry.update({"reachable": False, "detail": f"HTTP {r.status_code}"})
        except Exception as e:
            entry.update({"reachable": False, "detail": str(e)[:80]})
        results.append(entry)
    return JSONResponse({"generation": gen, "results": results})


# ─── Audit Log ────────────────────────────────────────────────────────────

_AUDIT_PAGE_SIZE = 50


def _audit_date_bounds(period: str, date_from: str, date_to: str) -> tuple[str | None, str | None]:
    """Bornes temporelles : presets (24h/7j/30j) ou dates custom (inclusives)."""
    presets = {"24h": 1, "7d": 7, "30d": 30}
    if period in presets:
        start = datetime.now(UTC) - timedelta(days=presets[period])
        return start.isoformat(), None
    if period == "custom":
        d_from = (date_from or "").strip() or None
        d_to = (date_to or "").strip() or None
        if d_to and len(d_to) == 10:
            d_to = f"{d_to}T23:59:59"  # borne haute inclusive (fin de journée)
        return d_from, d_to
    return None, None


@router.get("/audit", response_class=HTMLResponse)
@require_admin
async def audit_list(request: Request, actor: str = "", action: str = "",
                     resource_type: str = "", q: str = "", period: str = "",
                     date_from: str = "", date_to: str = "", plugin: str = "",
                     page: int = 0, partial: str = ""):
    d_from, d_to = _audit_date_bounds(period, date_from, date_to)
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            entries = audit_svc.list_audit_entries(
                cur, actor=actor or None, action=action or None,
                resource_type=resource_type or None, q=q or None,
                plugin=plugin or None,
                date_from=d_from, date_to=d_to,
                limit=_AUDIT_PAGE_SIZE, offset=page * _AUDIT_PAGE_SIZE,
            )
            # Facettes (datalists d'autocomplétion) : uniquement au rendu
            # complet — les swaps HTMX (filtres live, scroll) n'en ont pas besoin.
            facets = None
            if not partial and not request.headers.get("HX-Request"):
                facets = audit_svc.get_audit_facets(cur)

        filters = {"actor": actor, "action": action, "resource_type": resource_type,
                   "q": q, "period": period, "date_from": date_from, "date_to": date_to,
                   "plugin": plugin}
        # Query string des filtres courants — réutilisée par le sentinel du
        # scroll infini et le lien d'export (sans `page`).
        filters_qs = urlencode({k: v for k, v in filters.items() if v})
        ctx = {
            "request": request, "entries": entries, "page": page,
            "has_more": len(entries) >= _AUDIT_PAGE_SIZE,
            "filters": filters, "filters_qs": filters_qs,
        }
        if partial == "rows":
            # Scroll infini : le sentinel se remplace par la page suivante
            return templates.TemplateResponse(request, "_audit_rows.html", ctx)
        if request.headers.get("HX-Request"):
            # Filtres live : re-rendu du tableau complet
            return templates.TemplateResponse(request, "_audit_table.html", ctx)
        ctx["facets"] = facets
        return templates.TemplateResponse(request, "audit_log.html", ctx)
    finally:
        conn.close()


@router.get("/audit/export")
@require_admin
async def audit_export(request: Request, actor: str = "", action: str = "",
                       resource_type: str = "", q: str = "", period: str = "",
                       date_from: str = "", date_to: str = "", plugin: str = ""):
    d_from, d_to = _audit_date_bounds(period, date_from, date_to)
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            entries = audit_svc.list_audit_entries(
                cur, actor=actor or None, action=action or None,
                resource_type=resource_type or None, q=q or None,
                plugin=plugin or None,
                date_from=d_from, date_to=d_to, limit=10000,
            )
            # Audit the export itself
            admin_actor = getattr(request.state, "admin_session", {})
            audit_log(cur, actor=admin_actor, action="audit.export",
                      resource_type="audit", payload={"count": len(entries)},
                      ip=request.client.host if request.client else None)
            conn.commit()

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["horodatage", "acteur", "action", "plugin", "type_ressource", "id_ressource", "details"])
        for e in entries:
            writer.writerow([
                e["created_at"], e["actor_email"], e["action"],
                e.get("plugin_slug") or "",
                e["resource_type"], e.get("resource_id", ""),
                json.dumps(e.get("payload")) if e.get("payload") else "",
            ])
        output.seek(0)
        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=audit_export.csv"},
        )
    finally:
        conn.close()


# ─── File browser ───────────────────────────────────────────────────────

_DATA_ROOT = Path(os.getenv("DM_DATA_ROOT", "/data"))

_FILE_ROOTS = {
    "enroll": lambda: Path(os.getenv("DM_ENROLL_DIR", "/data/enroll")),
    "binaries": lambda: Path(os.getenv("DM_LOCAL_BINARIES_DIR", "/data/content/binaries")),
    "config": lambda: Path(os.getenv("DM_CONFIG_DIR", "/data/content/config")),
}


def _human_size(size_bytes: int) -> str:
    for unit in ("o", "Ko", "Mo", "Go"):
        if abs(size_bytes) < 1024:
            return f"{size_bytes:.0f} {unit}" if unit == "o" else f"{size_bytes:.1f} {unit}"
        size_bytes /= 1024
    return f"{size_bytes:.1f} To"


def _safe_resolve(root: Path, subpath: str) -> Path:
    """Resolve subpath under root, preventing directory traversal.

    Délègue à la jointure de chemin unifiée (cf. app/pathsafe.py) qui résout les
    symlinks et teste la frontière sur le séparateur.
    """
    return Path(safe_path_join(str(root), subpath))


def _list_dir(directory: Path) -> list[dict]:
    if not directory.is_dir():
        return []
    entries = []
    for item in sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        stat = item.stat()
        entries.append({
            "name": item.name,
            "is_dir": item.is_dir(),
            "size": stat.st_size if item.is_file() else 0,
            "size_human": _human_size(stat.st_size) if item.is_file() else "-",
            "mtime": stat.st_mtime,
        })
    return entries


@router.get("/files", response_class=HTMLResponse)
@require_admin
async def files_index(request: Request):
    """File browser — shows root directories."""
    roots = []
    for name, path_fn in _FILE_ROOTS.items():
        p = path_fn()
        count = len(list(p.iterdir())) if p.is_dir() else 0
        roots.append({"name": name, "path": name, "exists": p.is_dir(), "count": count})
    return templates.TemplateResponse(request, "files.html", {
        "request": request,
        "mode": "roots",
        "roots": roots,
        "entries": [],
        "current_path": "",
        "breadcrumbs": [],
    })


@router.get("/files/{path:path}", response_class=HTMLResponse)
@require_admin
async def files_browse(request: Request, path: str):
    """File browser — browse a subdirectory or show file info."""
    parts = PurePosixPath(path).parts
    if not parts:
        return RedirectResponse("/admin/files", status_code=303)

    root_name = parts[0]
    if root_name not in _FILE_ROOTS:
        raise HTTPException(404, f"Repertoire inconnu: {root_name}")

    root = _FILE_ROOTS[root_name]()
    subpath = str(PurePosixPath(*parts[1:])) if len(parts) > 1 else ""
    resolved = _safe_resolve(root, subpath)

    if not resolved.exists():
        raise HTTPException(404, "Fichier ou repertoire introuvable")

    # Build breadcrumbs
    breadcrumbs = [{"name": root_name, "path": root_name}]
    accumulated = root_name
    for part in parts[1:]:
        accumulated = f"{accumulated}/{part}"
        breadcrumbs.append({"name": part, "path": accumulated})

    if resolved.is_dir():
        entries = _list_dir(resolved)
        return templates.TemplateResponse(request, "files.html", {
            "request": request,
            "mode": "list",
            "roots": [],
            "entries": entries,
            "current_path": path,
            "breadcrumbs": breadcrumbs,
        })

    # File detail
    stat = resolved.stat()
    file_info = {
        "name": resolved.name,
        "size": stat.st_size,
        "size_human": _human_size(stat.st_size),
        "mtime": stat.st_mtime,
        "suffix": resolved.suffix,
        "preview": None,
    }
    if resolved.suffix in (".json", ".txt", ".log", ".yaml", ".yml", ".conf", ".md", ".csv"):
        try:
            file_info["preview"] = resolved.read_text(errors="replace")[:10_000]
        except Exception:
            pass

    return templates.TemplateResponse(request, "files.html", {
        "request": request,
        "mode": "detail",
        "roots": [],
        "entries": [],
        "file": file_info,
        "current_path": path,
        "breadcrumbs": breadcrumbs,
        "download_url": f"/admin/files-dl/{path}",
    })


@router.get("/files-dl/{path:path}")
@require_admin
async def files_download(request: Request, path: str):
    """Download a file."""
    parts = PurePosixPath(path).parts
    if not parts or parts[0] not in _FILE_ROOTS:
        raise HTTPException(404)
    root = _FILE_ROOTS[parts[0]]()
    subpath = str(PurePosixPath(*parts[1:])) if len(parts) > 1 else ""
    resolved = _safe_resolve(root, subpath)
    if not resolved.is_file():
        raise HTTPException(404, "Fichier introuvable")
    # Force download for plugin binaries to prevent browser auto-install
    return FileResponse(resolved, filename=resolved.name, media_type="application/octet-stream")
