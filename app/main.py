from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import socket
import ssl
import sys
import threading
import time
import uuid
import zipfile
from datetime import UTC, datetime
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import quote, urlparse

import boto3
import httpx
import uvicorn
from botocore.client import Config
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

try:
    import psycopg2  # type: ignore
    import psycopg2.pool  # type: ignore
except ModuleNotFoundError:  # pragma: no cover
    psycopg2 = None  # type: ignore

try:
    import jwt  # type: ignore
    from jwt import PyJWKClient  # type: ignore
    from jwt.exceptions import PyJWTError  # type: ignore
except ModuleNotFoundError:  # pragma: no cover
    jwt = None  # type: ignore
    PyJWKClient = None  # type: ignore
    PyJWTError = Exception  # type: ignore

if os.getenv("RELOAD", "").lower() == "true" and "DATABASE_URL" not in os.environ:
    os.environ["DATABASE_URL"] = "postgresql://dev:dev@localhost:5432/bootstrap"

from . import observability as _observability
from . import resilience as _resilience
from . import runtime_config
from .admin.services import catalog as _catalog_svc
from .admin.services import cohorts as _cohorts_svc
from .admin.services import communications as _comms_svc
from .postgres_queue import PostgresQueue, QueueJob
from .s3 import s3_client
from .services import api_keys as _api_keys
from .services import browser_variants as _browser_variants
from .services import cohort_rules as _cohort_rules
from .services import health as _health
from .services import host_bounds as _host_bounds
from .services import links as _links
from .services import package_bootstrap as _package_bootstrap
from .services import package_config as _package_config
from .services import package_import as _package_import
from .services import package_signing as _package_signing
from .services import update_rules as _update_rules
from .services.crypto import (
    SECRET_CONFIG_KEYS as _SVC_SECRET_CONFIG_KEYS,
)
from .services.crypto import (
    b64url_decode as _svc_b64url_decode,
)
from .services.crypto import (
    b64url_encode as _svc_b64url_encode,
)
from .services.crypto import (
    hash_relay_secret as _svc_hash_relay_secret,
)
from .services.crypto import is_sensitive_key as _is_sensitive_key
from .services.db import (
    _with_db,
)
from .services.db import (
    admin_db_url as _svc_admin_db_url,
)
from .services.db import (
    apply_schema as _svc_apply_schema,
)
from .services.db import (
    db_url as _svc_db_url,
)
from .services.db import (
    db_url_bootstrap as _svc_db_url_bootstrap,
)
from .services.db import (
    ensure_database_exists as _svc_ensure_database_exists,
)
from .services.db import (
    ensure_dev_privileges as _svc_ensure_dev_privileges,
)
from .services.db import (
    ensure_dev_role as _svc_ensure_dev_role,
)
from .services.db import (
    pooled_conn as _svc_pooled_conn,
)
from .services.db import (
    wait_for_db as _svc_wait_for_db,
)
from .services.versions import libreoffice_numeric_version as _libreoffice_numeric_version
from .services.versions import parse_version_tuple as _parse_version_tuple
from .services.versions import version_nature as _version_nature
from .settings import settings
from .tools import registry as _tools_registry

# Apply persisted runtime-config overrides to os.environ + settings BEFORE the
# module-level constants (CORS, MAX_BODY_BYTES) and the admin auth globals capture
# them at import — so "restart-required" overrides actually take effect on boot.
# Best-effort (DB down / schema absent → ENV baseline; the sync loop retries).
runtime_config.bootstrap_env_overrides()

app = FastAPI(title="Device Management API", version="0.1.0")
logger = logging.getLogger("device-management")


# ---- Logging: configuration applicative + filtrage des sondes de santé -------
# Sous uvicorn (lancement CLI du conteneur), le logger racine n'a pas de handler :
# les logs applicatifs `logger.info(...)` (dont l'audit) sont avalés. On installe
# un handler stdout (niveau LOG_LEVEL, défaut INFO) pour qu'ils soient visibles
# dans `kubectl logs` / le SIEM. On attache aussi HealthProbeFilter à
# `uvicorn.access` pour ne pas saturer les logs avec /livez & /healthz, tout en
# émettant un récap horaire des lignes filtrées (preuve que le filtrage est actif).
def _configure_logging() -> None:
    from .logfilters import HealthProbeFilter
    from .observability import JsonLogFormatter, RequestIdLogFilter

    level_name = os.getenv("LOG_LEVEL", "info").upper()
    level = getattr(logging, level_name, logging.INFO)
    # DM_LOG_FORMAT=json → formateur JSON stdlib (agrégateurs de logs) ; sinon
    # format texte historique, désormais enrichi du request_id de corrélation.
    log_format = os.getenv("DM_LOG_FORMAT", "text").strip().lower()
    root = logging.getLogger()
    if not any(getattr(h, "_dm_stdout", False) for h in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        if log_format == "json":
            handler.setFormatter(JsonLogFormatter())
        else:
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s [%(name)s] request_id=%(request_id)s %(message)s")
            )
        handler.addFilter(RequestIdLogFilter())
        handler._dm_stdout = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    root.setLevel(level)
    for name in ("device-management", "dm-admin", "dm-admin-router", "dm-admin-auth"):
        logging.getLogger(name).setLevel(level)

    def _probe_env(name: str, default: str) -> float:
        try:
            return float(os.getenv(name, default))
        except ValueError:
            return float(default)

    access_logger = logging.getLogger("uvicorn.access")
    if not any(type(f).__name__ == "HealthProbeFilter" for f in access_logger.filters):
        access_logger.addFilter(HealthProbeFilter(
            summary_interval=_probe_env("DM_PROBE_LOG_SUMMARY_SECONDS", "900"),
            startup_grace=_probe_env("DM_PROBE_LOG_STARTUP_GRACE_SECONDS", "60"),
        ))


_configure_logging()

# --- Vérification TLS des appels sortants (satellites HTTPS auto-signés) -----
# DM_TLS_VERIFY=false → désactive la vérif TLS pour les appels SERVEUR :
#   - httpx (relais token Keycloak, upstreams) via verify=_TLS_VERIFY
#   - stdlib urllib/PyJWKClient via le contexte HTTPS par défaut non vérifié
# INSECURE : réservé test/intégration (en prod, fournir la CA via SSL_CERT_FILE).
_TLS_VERIFY = os.getenv("DM_TLS_VERIFY", "true").strip().lower() not in ("false", "0", "no", "off")
if not _TLS_VERIFY:
    ssl._create_default_https_context = ssl._create_unverified_context  # type: ignore[attr-defined]
    logger.warning("DM_TLS_VERIFY=false : vérification TLS DÉSACTIVÉE (satellites auto-signés, INSECURE)")

_RUNTIME_MODE = str(settings.runtime_mode or "api").strip().lower()

# ---- /__version__ (ADR-0004, format Dockerflow) : quel que soit le mode du pod, l'image
# dit quelle version elle est. Hors de tout bloc conditionnel, donc.
from .version import router as _version_router  # noqa: E402

app.include_router(_version_router)

# ---- Page de simulation de système d'information (recherches Éloignement) : inerte tant
# que DM_SIMULATION_SI_ENABLED n'est pas vrai.
from .simulation import router as _simulation_router  # noqa: E402

app.include_router(_simulation_router)

# ---- Complément Word (IAssistant-Word) : inerte tant que DM_ADDIN_WORD_DIR n'est pas posé.
from .addins import PREFIX as _ADDIN_WORD_PREFIX  # noqa: E402
from .addins import router as _addins_router  # noqa: E402

app.include_router(_addins_router)

# ---- Aiguillage (issue #272) : page « extension absente » sans script, accusé de l'extension.
from .aiguillage import PREFIX as _AIGUILLAGE_PREFIX  # noqa: E402
from .aiguillage import router as _aiguillage_router  # noqa: E402

app.include_router(_aiguillage_router)

# ---- Admin UI router (Jinja2 + HTMX, no external JS build)
if _RUNTIME_MODE in ("admin", "all"):
    from fastapi.staticfiles import StaticFiles

    from .admin.router import router as admin_router
    app.include_router(admin_router, prefix="/admin")
    _admin_static = os.path.join(os.path.dirname(__file__), "admin", "static")
    if os.path.isdir(_admin_static):
        app.mount("/admin/static", StaticFiles(directory=_admin_static), name="admin-static")


# ---- Racine du site → catalogue (app principale) ----------------------------
# Derrière le reverse-proxy, une Route `/` pointe vers l'app principale (réécrite
# vers `/`) : elle reçoit donc `GET /`. On redirige (307, préserve la méthode)
# vers le catalogue. Location en CHEMIN ABSOLU (sans scheme/host) → proxy-safe
# (aucun http:// reconstruit) et root_path-aware. Ne s'applique QU'À exactement
# `/` (pas aux sous-chemins) et seulement au rôle principal (api/all), jamais à
# l'admin (qui sert /admin/*).
if _RUNTIME_MODE in ("api", "all"):
    @app.get("/", include_in_schema=False)
    async def root_redirect(request: Request):
        prefix = request.scope.get("root_path", "")
        return RedirectResponse(f"{prefix}/catalog/", status_code=307)


# ---- Trace-id (corrélation de bout en bout) ---------------------------------
# Chaque requête porte un X-Request-Id (repris du client s'il en fournit un,
# généré sinon), exposé dans request.state.trace_id (audit LLM, logs) et rendu
# au client — prêt pour OpenTelemetry.
@app.middleware("http")
async def trace_id_middleware(request: Request, call_next):
    trace_id = (request.headers.get("x-request-id") or "").strip()[:64] or uuid.uuid4().hex
    request.state.trace_id = trace_id
    response = await call_next(request)
    response.headers.setdefault("X-Request-Id", trace_id)
    return response


# ---- Mode runtime "llm" : deployment dédié au proxy LLM ----------------------
# Les routes du monolithe sont déclarées au niveau module ; en mode llm on ne
# sert QUE le proxy + sondes + métriques (pod stateless scalable, sans PVC).
_LLM_MODE_ALLOWED_PREFIXES = (
    "/llm/", "/tools/", "/livez", "/readyz", "/healthz", "/metrics", "/internal", "/__version__",
)

if _RUNTIME_MODE == "llm":
    @app.middleware("http")
    async def _llm_mode_allowlist(request: Request, call_next):
        if not request.url.path.startswith(_LLM_MODE_ALLOWED_PREFIXES):
            return JSONResponse(
                status_code=404,
                content={"ok": False, "error": "Not available in llm runtime mode."},
            )
        return await call_next(request)


# ---- Security headers middleware (admin UI + API)
# Paths whose mutation (POST/PUT/PATCH/DELETE) invalidates the config cache.
_CACHE_INVALIDATION_PATH_PREFIXES = (
    "/admin/catalog",       # plugin CRUD, versions, env overrides, access, keycloak
    "/admin/campaigns",     # campaign create / activate / pause / resume / abort
    "/admin/deploy",        # deploy create / pause / resume / abort / complete
    "/api/catalog",         # REST API plugin & config-template updates
    "/api/campaigns",       # REST API campaign lifecycle
    "/api/artifacts",       # artifact uploads
    "/api/keycloak",        # keycloak client changes
    "/admin/api/config",    # runtime config overrides (feed bootstrapUrls etc.)
)


# Paths exempt from the runtime-config readiness gate (probes, internal, static).
_CONFIG_GATE_EXEMPT_PREFIXES = (
    "/healthz", "/livez", "/readyz", "/internal", "/admin/static", "/metrics", "/__version__",
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    # Health metric: count every served request.
    _health.incr_request()

    # Readiness gate (Stage 9): a pod that never loaded its config must not serve
    # business traffic — reply 503 + Retry-After so clients retry elsewhere.
    path = request.url.path
    if runtime_config.should_gate_requests() and not any(
        path.startswith(p) for p in _CONFIG_GATE_EXEMPT_PREFIXES
    ):
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": "3"},
            content={"status": "starting", "detail": "config not loaded", "retry": True},
        )

    response = await call_next(request)

    # Auto-invalidate config cache on successful mutations
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        path = request.url.path
        if response.status_code < 400 and any(path.startswith(p) for p in _CACHE_INVALIDATION_PATH_PREFIXES):
            _config_cache_clear()

    # Word sur le web charge le volet du complément dans une iframe : pas de DENY sous son chemin.
    if not request.url.path.startswith(_ADDIN_WORD_PREFIX):
        response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    # Page d'aiguillage : elle pose elle-même `no-referrer`, à ne pas affaiblir ici.
    if not request.url.path.startswith(_AIGUILLAGE_PREFIX):
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if request.url.path.startswith("/admin"):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://unpkg.com https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "img-src 'self' data:; "
            "font-src 'self' https://cdn.jsdelivr.net;"
        )
    return response

# ---- Security boot gate (IMM-1/IMM-6): refuse to start a prod-like deployment
# that still carries insecure defaults.
_DEFAULT_ADMIN_SESSION_SECRET = "changeme-dev-only"  # nosec B105: défaut volontaire, le code refuse/averti en prod
_DEFAULT_RELAY_SECRET_PEPPER = "change-me-relay-pepper"  # nosec B105: défaut volontaire, le code refuse/averti en prod
_PROD_LIKE_ENVS = {"prod", "production", "staging"}


def _dev_autologin_enabled() -> bool:
    return (os.getenv("DM_DEV_AUTOLOGIN") or "").strip().lower() in ("1", "true", "yes", "on")


def validate_security_config(app_env: str | None = None) -> list[str]:
    """Return blocking misconfigurations for a prod-like environment.

    In dev the same problems are only logged as warnings (returns []), so local
    work is not disrupted; the caller refuses to start when this list is
    non-empty in a prod-like environment.
    """
    env = (app_env if app_env is not None else (settings.app_env or "")).strip().lower()
    prod_like = env in _PROD_LIKE_ENVS
    problems: list[str] = []

    if os.getenv("ADMIN_SESSION_SECRET", _DEFAULT_ADMIN_SESSION_SECRET) == _DEFAULT_ADMIN_SESSION_SECRET:
        problems.append("ADMIN_SESSION_SECRET is the insecure default 'changeme-dev-only'")
    if str(settings.relay_secret_pepper or "") == _DEFAULT_RELAY_SECRET_PEPPER:
        problems.append("DM_RELAY_SECRET_PEPPER is the insecure default 'change-me-relay-pepper'")
    origins_raw = str(settings.allow_origins or "").strip()
    if origins_raw == "*" or not origins_raw:
        problems.append("CORS allow_origins is '*' — set DM_ALLOW_ORIGINS to an explicit allowlist")
    if _dev_autologin_enabled():
        problems.append("DM_DEV_AUTOLOGIN is enabled outside development")
    if not settings.auth_verify_access_token and _tools_registry.enabled():
        # Sans vérification, le jeton de la personne est seulement décodé : un poste enrôlé
        # pourrait en fabriquer un et appeler un amont du relais sous l'identité de son choix.
        problems.append("DM_AUTH_VERIFY_ACCESS_TOKEN is false while the tools relay is on (DM_TOOLS_ENABLED)")

    if problems:
        log = logger.critical if prod_like else logger.warning
        log("Insecure configuration in environment %r:", env)
        for p in problems:
            log("  - %s", p)
    return problems if prod_like else []


_security_problems = validate_security_config()
if _security_problems:
    raise RuntimeError(
        "Refusing to start due to insecure configuration: " + "; ".join(_security_problems)
    )


# ---- CORS — no wildcard fallback in prod-like environments (the boot gate above
# already blocks that case; here we just avoid silently widening origins).
_cors_origins = [o.strip() for o in (settings.allow_origins or "").split(",") if o.strip()]
if not _cors_origins:
    _cors_origins = ["*"] if (settings.app_env or "").strip().lower() not in _PROD_LIKE_ENVS else []
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "OPTIONS"],
    allow_headers=["*"],
)

# ---- Request-ID de corrélation (toujours actif — ne dépend d'aucun service
# externe) : honore X-Request-ID si fourni, sinon en génère un ; le renvoie en
# en-tête de réponse et l'injecte dans les logs + le span OTel courant.
# Enregistré APRÈS le CORS ci-dessus → il devient le middleware le plus externe
# (exécuté en premier), donc le request_id est disponible dès le début du
# traitement (y compris pour security_headers, plus interne).
app.middleware("http")(_observability.request_id_middleware)

# ---- OpenTelemetry (traces) : no-op tant que OTEL_EXPORTER_OTLP_ENDPOINT n'est
# pas défini — comportement air-gapped inchangé par défaut.
_observability.configure_otel(app)

MAX_BODY_BYTES = settings.max_body_size_mb * 1024 * 1024
TELEMETRY_MAX_BODY_BYTES = settings.telemetry_max_body_size_mb * 1024 * 1024
S3_BINARIES_PREFIX = settings.s3_prefix_binaries
_telemetry_signing_warning_emitted = False
_queue_manager: PostgresQueue | None = None
_queue_lock = threading.Lock()
_embedded_worker_thread: threading.Thread | None = None
_embedded_worker_stop: threading.Event | None = None


def _ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


# Supports env-var placeholders in config templates.
# Preferred syntax: ${{VARNAME}}
# Backward-compatible syntax: ${VARNAME}
_TEMPLATE_VAR_RE = re.compile(r"\$\{\{([A-Z0-9_]+)\}\}|\$\{([A-Z0-9_]+)\}")


def _repo_root() -> str:
    # app/ is a package folder; repo root is one level above
    return os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


SCHEMA_SQL_PATH = os.path.join(_repo_root(), "db", "schema.sql")


# ── DB helpers (delegated to app/services/db.py) ──
_db_url = _svc_db_url
_db_url_bootstrap = _svc_db_url_bootstrap
_pooled_conn = _svc_pooled_conn


# ---- Config response cache (P2 performance) ----
_CONFIG_CACHE: dict[str, tuple[float, dict]] = {}
_CONFIG_CACHE_LOCK = threading.Lock()
_CONFIG_CACHE_TTL = 60.0  # seconds


def _config_cache_get(key: str) -> dict | None:
    """Return cached config response or None if expired/missing."""
    with _CONFIG_CACHE_LOCK:
        entry = _CONFIG_CACHE.get(key)
        if entry and entry[0] > time.time():
            return entry[1]
    return None


def _config_cache_set(key: str, value: dict) -> None:
    with _CONFIG_CACHE_LOCK:
        _CONFIG_CACHE[key] = (time.time() + _CONFIG_CACHE_TTL, value)


def _pull_binary_from_admin(s3_path: str) -> bool:
    """Pull a binary from the admin pod's files API and cache it locally.

    Called on download-miss: the API pod doesn't have the file yet.
    No-op when binaries_mode isn't "local" — there is no PVC-backed admin pod
    to pull from, and binaries are served straight from S3 instead.
    """
    if settings.binaries_mode != "local":
        return False
    token = (settings.queue_admin_token or "").strip()
    admin_url = os.getenv("DM_ADMIN_INTERNAL_URL", "http://device-management-admin").rstrip("/")
    if not token:
        return False
    # Extract relative path from s3_path (strip any /data/content/binaries/ or /data/binaries/ prefix)
    rel = s3_path
    for prefix in ("/data/content/binaries/", "/data/binaries/"):
        if rel.startswith(prefix):
            rel = rel[len(prefix):]
            break
    else:
        rel = rel.lstrip("/")
    url = f"{admin_url}/admin/api/files/{rel}"
    try:
        logger.info("pull_binary_from_admin: fetching %s", url)
        resp = httpx.get(url, headers={"x-admin-token": token}, timeout=60, follow_redirects=True, verify=_TLS_VERIFY)
        logger.info("pull_binary_from_admin: got %d (%d bytes)", resp.status_code, len(resp.content))
        if resp.status_code == 200 and resp.content:
            os.makedirs(os.path.dirname(s3_path), exist_ok=True)
            with open(s3_path, "wb") as f:
                f.write(resp.content)
            logger.info("pull_binary_from_admin: cached %s (%d bytes)", rel, len(resp.content))
            return True
        logger.warning("pull_binary_from_admin: unexpected status %d for %s", resp.status_code, url)
    except Exception as exc:
        logger.warning("pull_binary_from_admin: %s failed: %s", url, exc)
    return False


def _persist_plugin_binary(data: bytes, rel_path: str, filename: str, device_type: str) -> str:
    """Persiste un binaire uploadé et renvoie la valeur à stocker en `artifacts.s3_path`.

    - binaries_mode == "local" : écrit dans le cache disque du pod API et
      transfère une copie vers le pod admin (PVC), comme avant — la référence
      renvoyée suit la convention "/data/content/binaries/..." consommée par
      `_pull_binary_from_admin`.
    - binaries_mode in ("presign", "proxy") : upload direct vers S3, aucun
      disque impliqué ; la référence renvoyée est la clé S3.
    """
    if settings.binaries_mode != "local":
        if not settings.s3_bucket:
            raise RuntimeError(
                f"S3 bucket not configured (DM_S3_BUCKET) for DM_BINARIES_MODE={settings.binaries_mode}"
            )
        key = f"{S3_BINARIES_PREFIX.rstrip('/')}/{rel_path}"
        s3_client().put_object(Bucket=settings.s3_bucket, Key=key, Body=data, ContentType="application/octet-stream")
        return key

    _binaries_base = settings.local_binaries_dir
    os.makedirs(_safe_path_join(_binaries_base, device_type), exist_ok=True)
    full_path = _safe_path_join(_binaries_base, rel_path)
    with open(full_path, "wb") as f:
        f.write(data)

    # Forward to admin pod (persistent storage) for pull-on-miss
    _admin_url = os.getenv("DM_ADMIN_INTERNAL_URL", "http://device-management-admin").rstrip("/")
    _admin_token = (settings.queue_admin_token or "").strip()
    _admin_base = "/data/content/binaries"
    _admin_full = f"{_admin_base}/{rel_path}"
    if _admin_token:
        try:
            import io as _io2
            _files = {"file": (filename, _io2.BytesIO(data), "application/octet-stream")}
            _resp = httpx.put(
                f"{_admin_url}/admin/api/files/upload/{rel_path}",
                files=_files, headers={"x-admin-token": _admin_token}, timeout=30,
                verify=_TLS_VERIFY,
            )
            if _resp.status_code == 200:
                logger.info("persist_plugin_binary: forwarded %s to admin pod", rel_path)
        except Exception as fwd_err:
            logger.warning("persist_plugin_binary: admin forward failed: %s", fwd_err)
    return _admin_full


def _config_cache_clear() -> None:
    """Flush the entire config cache (call after deploy)."""
    with _CONFIG_CACHE_LOCK:
        _CONFIG_CACHE.clear()


# Hot-reload : quand une nouvelle génération de config runtime est appliquée
# (toggle admin, ex: FORCE_LLM_ENDPOINT_OVERRIDE), les réponses /config en cache
# ont été bâties avec l'ancienne valeur → invalidation immédiate sur chaque pod
# (supprime la fenêtre de staleness du TTL 60s).
runtime_config.register_reload_hook(_config_cache_clear)


def _queue_db_url() -> str | None:
    return _db_url_bootstrap() or _db_url()


def _get_queue_manager() -> PostgresQueue | None:
    global _queue_manager
    if not settings.queue_enabled:
        return None
    if psycopg2 is None:
        return None
    dsn = _queue_db_url()
    if not dsn:
        return None
    with _queue_lock:
        if _queue_manager is not None:
            return _queue_manager
        try:
            _queue_manager = PostgresQueue(
                dsn,
                lock_ttl_seconds=settings.queue_lock_ttl_seconds,
                default_max_attempts=settings.queue_default_max_attempts,
                retry_base_seconds=settings.queue_retry_base_seconds,
                retry_max_seconds=settings.queue_retry_max_seconds,
                retry_jitter_seconds=settings.queue_retry_jitter_seconds,
            )
        except Exception as exc:
            logger.warning("Queue manager unavailable: %s", exc)
            return None
        return _queue_manager


# _with_db imported from services.db at top
_admin_db_url = _svc_admin_db_url
_ensure_database_exists = _svc_ensure_database_exists
_ensure_dev_role = _svc_ensure_dev_role
_ensure_dev_privileges = _svc_ensure_dev_privileges


def _apply_schema(db_url_str: str) -> None:
    _svc_apply_schema(db_url_str, SCHEMA_SQL_PATH)


def _wait_for_db(db_url_str: str, timeout_seconds: int = 30, interval_seconds: float = 1.0) -> None:
    _svc_wait_for_db(db_url_str, timeout_seconds, interval_seconds)


def _extract_identity(request: Request, body_obj: dict | None = None) -> tuple[str, str, str]:
    email = request.headers.get("X-User-Email") or (body_obj or {}).get("email") or "unknown@local"
    client_uuid = (
        request.headers.get("X-Client-UUID")
        or (body_obj or {}).get("client_uuid")
        or (body_obj or {}).get("plugin_uuid")
        or "00000000-0000-0000-0000-000000000000"
    )
    fingerprint = request.headers.get("X-Encryption-Key-Fingerprint") or (body_obj or {}).get("encryption_key_fingerprint") or "unknown"
    return email, client_uuid, fingerprint


def _validate_enroll_payload(body_obj: dict) -> list[str]:
    missing: list[str] = []
    for field in ("device_name", "plugin_uuid"):
        val = body_obj.get(field)
        if not isinstance(val, str) or not val.strip():
            missing.append(field)
    return missing


def _upsert_provisioning(*, email: str, client_uuid: str, device_name: str, encryption_key: str) -> None:
    if psycopg2 is None:
        return
    db_url = _db_url_bootstrap()
    if not db_url:
        return
    conn = psycopg2.connect(db_url)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO provisioning (email, device_name, client_uuid, status, encryption_key, comments)
                VALUES (%s, %s, %s, 'ENROLLED', %s, %s)
                ON CONFLICT (client_uuid) WHERE status IN ('PENDING', 'ENROLLED')
                DO UPDATE SET
                    email = EXCLUDED.email,
                    device_name = EXCLUDED.device_name,
                    status = 'ENROLLED',
                    encryption_key = EXCLUDED.encryption_key,
                    updated_at = now()
                """,
                (email, device_name, client_uuid, encryption_key, "enroll"),
            )
    finally:
        conn.close()


def _log_device_connection(
    *,
    action: str,
    email: str,
    client_uuid: str,
    encryption_key_fingerprint: str,
    source_ip: str | None,
    user_agent: str | None,
) -> None:
    if action == "HEALTHZ":
        return
    if psycopg2 is None:
        # DB logging is optional; if psycopg2 isn't installed, just skip.
        return
    db_url = _db_url_bootstrap()
    if not db_url:
        return
    conn = psycopg2.connect(db_url)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO device_connections (
                    email, client_uuid, action, encryption_key_fingerprint,
                    connected_at, source_ip, user_agent
                ) VALUES (%s, %s, %s, %s, now(), %s, %s)
                """,
                (email, client_uuid, action, encryption_key_fingerprint, source_ip, user_agent),
            )
    finally:
        conn.close()


# Legacy fallback — only used when DB is unreachable
_DEVICE_TYPE_FALLBACK = {"matisse", "pablo", "libreoffice", "mirai-libreoffice"}


def _resolve_device(device: str, cur) -> tuple[str | None, str | None, int | None, str]:
    """Resolve slug/alias → (device_name, device_type, plugin_id, resolved_via).

    resolved_via: 'slug' | 'alias' | 'fallback' | 'unknown'
    """
    # 1. Slug exact (= device_name)
    try:
        cur.execute(
            "SELECT slug, device_type, id FROM plugins WHERE slug = %s AND status = 'active'",
            (device,),
        )
        row = cur.fetchone()
        if row:
            return row[0], row[1], row[2], "slug"
    except Exception:
        pass

    # 2. Alias
    try:
        cur.execute("""
            SELECT p.slug, p.device_type, p.id
            FROM plugin_aliases a JOIN plugins p ON p.id = a.plugin_id
            WHERE a.alias = %s AND p.status = 'active'
        """, (device,))
        row = cur.fetchone()
        if row:
            return row[0], row[1], row[2], "alias"
    except Exception:
        pass

    # 3. Fallback legacy device_type (no catalog entry)
    if device in _DEVICE_TYPE_FALLBACK:
        return device, device, None, "fallback"

    return None, None, None, "unknown"


def _log_alias_access(cur, *, alias: str, slug: str, plugin_id: int,
                      client_uuid: str = "", source_ip: str | None = None):
    """Log alias-based config access for migration tracking."""
    try:
        cur.execute("""
            INSERT INTO alias_access_log (alias, slug, plugin_id, client_uuid, source_ip)
            VALUES (%s, %s, %s, %s, %s::inet)
        """, (alias, slug, plugin_id, client_uuid or None, source_ip))
    except Exception:
        pass  # best-effort logging


def _apply_catalog_overrides(cfg: dict, *, plugin_id: int, profile: str, cur) -> dict:
    """Apply plugin-specific env overrides + Keycloak client from catalog."""
    config_obj = cfg.get("config")
    if not isinstance(config_obj, dict):
        return cfg

    # Env overrides
    try:
        cur.execute("""
            SELECT key, value FROM plugin_env_overrides
            WHERE plugin_id = %s AND environment = %s
        """, (plugin_id, profile))
        for key, value in cur.fetchall():
            if key == _links.LINKS_KEY:
                # Surcharge catalogue des liens : JSON fusionné PAR id par-dessus la
                # liste déjà résolue (une entrée {id, url} ne change que l'url ;
                # {id, hidden: true} retire le lien pour ce plugin/profil).
                config_obj[key] = _links.finalize(_links.merge(
                    _links.parse_list(config_obj.get(key), source="resolved"),
                    _links.parse_list(value, source=f"catalog.{profile}"),
                ))
                continue
            config_obj[key] = value
    except Exception:
        pass

    # Keycloak client
    try:
        cur.execute("""
            SELECT kc.client_id, kc.realm
            FROM plugin_keycloak_clients pkc
            JOIN keycloak_clients kc ON kc.id = pkc.keycloak_client_id
            WHERE pkc.plugin_id = %s AND pkc.environment = %s LIMIT 1
        """, (plugin_id, profile))
        kc = cur.fetchone()
        if kc:
            config_obj["keycloakClientId"] = kc[0]
            config_obj["keycloakRealm"] = kc[1]
    except Exception:
        pass

    return cfg


def _require_verified_email() -> bool:
    """Le ciblage par adresse n'accepte-t-il que l'adresse vérifiée à l'enrôlement ?"""
    return os.getenv("DM_REQUIRE_VERIFIED_EMAIL", "").strip().lower() in ("1", "true", "yes", "on")


def _caller_email(request: Request, relay_ok: bool | None = None, relay_meta=None) -> tuple[str, bool]:
    """(adresse de l'appelant, vérifiée ?) — issue #54.

    L'adresse vérifiée est celle du jeton présenté à l'enrôlement, rattachée à
    la paire relais (`relay_clients.email`) : elle prime toujours. L'en-tête
    `X-User-Email`, que rien ne vérifie, n'est qu'un repli pour les postes sans
    paire relais ; `DM_REQUIRE_VERIFIED_EMAIL` le retire, et l'adresse est alors
    vide pour un appelant non authentifié.

    `relay_ok` / `relay_meta` : résultat d'un contrôle relais déjà fait par
    l'appelant, pour ne pas le refaire.
    """
    if relay_ok is None:
        relay_ok, relay_meta = _relay_auth_from_request(request, target="config")
    if relay_ok and isinstance(relay_meta, dict):
        verified = str(relay_meta.get("email") or "").strip()
        if verified:
            return verified, True
    if _require_verified_email():
        return "", False
    return request.headers.get("X-User-Email", "").strip(), False


def _check_plugin_access(plugin_row: dict | None, request: Request, cur) -> bool:
    """Check if the caller has access to a restricted plugin. Returns True if access OK."""
    if not plugin_row:
        return True
    access_mode = plugin_row.get("access_mode", "open")
    if access_mode == "open":
        return True

    if access_mode == "keycloak_group":
        required = plugin_row.get("required_group", "")
        if not required:
            return True
        # Try to extract groups from Bearer token (unverified, best-effort)
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            try:
                token_str = auth[7:]
                payload_b64 = token_str.split(".")[1] + "=="
                claims = json.loads(base64.urlsafe_b64decode(payload_b64))
                user_groups = claims.get("groups", [])
                return required in user_groups
            except Exception:
                pass
        return False

    if access_mode == "waitlist":
        # Adresse vérifiée d'abord (issue #54) ; comparaison sans casse, la
        # colonne est un VARCHAR alors que relay_clients.email est un CITEXT.
        email, _verified = _caller_email(request)
        if email:
            try:
                cur.execute("""
                    SELECT 1 FROM plugin_waitlist
                    WHERE plugin_id = %s AND lower(email) = lower(%s) AND status = 'approved'
                """, (plugin_row["id"], email))
                return cur.fetchone() is not None
            except Exception:
                pass
        return False

    return True


def _build_config_from_template(template: dict, profile: str) -> dict:
    """Merge default + profile section from a dm-config.json template.

    `featureToggles` is deep-merged (default ⊕ profile) instead of the shallow
    top-level merge: a profile section that overrides one flag must not wipe
    the other flags declared in `default`. `links` is merged by id the same way.
    """
    default = dict(template.get("default", {}))
    env_section = template.get(profile, {})
    if isinstance(env_section, dict):
        merged = {**default, **env_section}
        default_toggles = default.get("featureToggles")
        profile_toggles = env_section.get("featureToggles")
        if isinstance(default_toggles, dict) and isinstance(profile_toggles, dict):
            merged["featureToggles"] = {**default_toggles, **profile_toggles}
        # `links` (issue #83) : fusion PAR id (default ⊕ profil), champ par champ — un
        # profil qui ne change que l'url du portail ne perd pas les autres liens.
        if _links.LINKS_KEY in default or _links.LINKS_KEY in env_section:
            merged[_links.LINKS_KEY] = _links.merge(
                _links.parse_list(default.get(_links.LINKS_KEY), source="template.default"),
                _links.parse_list(env_section.get(_links.LINKS_KEY), source=f"template.{profile}"),
            )
    else:
        merged = default
    # Remove inline documentation fields
    merged.pop("_description", None)
    return {"configVersion": template.get("configVersion", 1), "config": merged}


def _load_config_template(profile: str, device: str | None = None,
                          device_name: str | None = None,
                          cur=None) -> dict:
    """Load a config template — DB first, then filesystem fallback.

    Resolution order:
    1. DB: plugins.config_template (dm-config.json format, merged default+profile)
    2. File: config/<device_name>/config.<profile>.json (legacy)
    3. File: config/<device>/config.<profile>.json
    4. File: config/config.<profile>.json
    """
    # 1. Try DB (dm-config.json stored in plugins.config_template)
    if cur:
        try:
            slug = device_name or device
            if slug:
                # Doublons possibles sur device_type : ignorer les templates vides et
                # préférer le match exact par slug puis le plus récent, sinon une ligne
                # arbitraire sans template masque le vrai template (issue #3).
                cur.execute(
                    """
                    SELECT config_template FROM plugins
                    WHERE (slug = %s OR device_type = %s) AND status <> 'removed'
                      AND config_template IS NOT NULL
                      AND config_template NOT IN ('null'::jsonb, '{}'::jsonb)
                    ORDER BY (slug = %s) DESC, id DESC
                    LIMIT 1
                    """,
                    (slug, device or slug, slug),
                )
                row = cur.fetchone()
                if row and row[0]:
                    template = row[0] if isinstance(row[0], dict) else json.loads(row[0])
                    result = _build_config_from_template(template, profile)
                    logger.info("Config loaded from DB (plugins.config_template) for %s profile=%s", slug, profile)
                    return result
        except Exception as e:
            logger.warning("DB config_template load failed (non-fatal): %s", e)

    # 2. Filesystem fallback (legacy)
    bases: list[str] = []
    if settings.config_dir:
        bases.append(settings.config_dir)
    bases.append(os.path.join(_repo_root(), "config"))

    for base in bases:
        candidates = []
        if device_name and device_name != device:
            candidates.extend([
                os.path.join(base, device_name, f"config.{profile}.json"),
                os.path.join(base, device_name, "config.json"),
            ])
        if device:
            candidates.extend([
                os.path.join(base, device, f"config.{profile}.json"),
                os.path.join(base, device, "config.json"),
            ])
        candidates.extend([
            os.path.join(base, f"config.{profile}.json"),
            os.path.join(base, "config.json"),
        ])
        for p in candidates:
            if os.path.isfile(p):
                with open(p, encoding="utf-8") as f:
                    return json.load(f)

    # No DB template and no filesystem fallback — return a minimal empty config
    # This happens when no device is specified or the plugin has no config_template yet
    logger.warning("No config template found for device=%s device_name=%s profile=%s — returning minimal config",
                   device, device_name, profile)
    return {"configVersion": 1, "config": {}}


# Jointure de chemin sûre : helper unifié (cf. app/pathsafe.py). Alias conservés
# pour les appelants historiques.
from app.pathsafe import safe_path_join as _safe_path_join  # noqa: E402 (alias historique placé près des appelants)
from app.pathsafe import safe_segment as _safe_segment  # noqa: E402 (alias historique placé près des appelants)

# Secrets qu'un gabarit de configuration a le droit de désigner : ceux que le DM
# distribue à dessein (ils sont ensuite retirés pour un appelant sans paire relais),
# et les deux repères de télémétrie que le chart documente comme repères de gabarit.
_TEMPLATE_SECRET_ALLOWLIST = frozenset(
    m.group(1) or m.group(2)
    for placeholder in _package_config.GOVERNED.values()
    for m in [_TEMPLATE_VAR_RE.search(placeholder)] if m
) | {"TELEMETRY_KEY", "TELEMETRY_SALT"}
_TEMPLATE_VARS_REFUSED: set[str] = set()


def _substitute_env_in_str(value: str) -> str:
    """Replace ${{VARNAME}} (or legacy ${VARNAME}) with os.environ['VARNAME'] if set, else empty string.

    Le gabarit vient d'un paquet de plugin : un repère qui désignerait un secret
    du serveur (`${{DATABASE_URL}}`, clé de signature…) le ferait partir vers
    tous les postes. Un nom sensible n'est donc résolu que s'il fait partie des
    réglages que le DM distribue à dessein ; sinon il est remplacé par du vide.
    """

    def repl(m: re.Match[str]) -> str:
        # group(1) matches the preferred ${{VARNAME}} syntax,
        # group(2) matches the legacy ${VARNAME} syntax.
        var = m.group(1) or m.group(2) or ""
        if var not in _TEMPLATE_SECRET_ALLOWLIST and _is_sensitive_key(var):
            if var not in _TEMPLATE_VARS_REFUSED:
                _TEMPLATE_VARS_REFUSED.add(var)
                logger.error("gabarit de configuration : le repère ${{%s}} désigne un secret du serveur, "
                             "il n'est pas résolu", var)
            return ""
        return os.getenv(var, "")

    return _TEMPLATE_VAR_RE.sub(repl, value)


def _substitute_env(obj):
    """Recursively substitute env vars in any string values."""
    if isinstance(obj, dict):
        return {k: _substitute_env(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_substitute_env(v) for v in obj]
    if isinstance(obj, str):
        return _substitute_env_in_str(obj)
    return obj


# ── Crypto helpers (delegated to app/services/crypto.py) ──
_b64url_encode = _svc_b64url_encode
_b64url_decode = _svc_b64url_decode


def _resolve_public_telemetry_endpoint() -> str:
    endpoint = (settings.telemetry_public_endpoint or "").strip() or "/telemetry/v1/traces"
    if endpoint.startswith("http://") or endpoint.startswith("https://"):
        return endpoint
    if not endpoint.startswith("/"):
        endpoint = "/" + endpoint

    # Endpoint relatif : servir la RACINE de l'origine (scheme://netloc), SANS
    # le chemin de PUBLIC_BASE_URL. C'est le PLUGIN (telemetry.js
    # _resolveEndpoint) qui re-base le path reçu sur bootstrapUrl — préfixe
    # d'ingress compris : préfixer AUSSI le BASE_PATH ici doublait /bootstrap
    # (POST .../bootstrap/bootstrap/telemetry/v1/traces → 404, constaté DGX).
    # L'ancienne préservation du chemin (« 502 ») datait d'un plugin qui ne
    # re-basait pas. Un endpoint configuré en ABSOLU reste servi verbatim.
    public_base = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if public_base:
        parsed = urlparse(public_base)
        if parsed.scheme and parsed.netloc:
            # Telemetry uses its own Bearer token auth — no need for the relay proxy.
            return f"{parsed.scheme}://{parsed.netloc}{endpoint}"
    return endpoint


def _mint_telemetry_token(*, device: str | None, profile: str,
                          client_uuid: str = "") -> tuple[str, int | None]:
    secret = (settings.telemetry_token_signing_key or "").strip()
    if not secret:
        return "", None

    now = int(time.time())
    ttl = max(30, int(settings.telemetry_token_ttl_seconds))
    payload = {
        "jti": uuid.uuid4().hex,
        "iat": now,
        "exp": now + ttl,
        "profile": profile,
        "device": device or "unknown",
    }
    # `cuid` = identité STABLE du client (X-Client-UUID au mint). Le relais
    # loggue device_connections avec elle — jamais avec le jti, régénéré à
    # chaque token, qui fabriquait un « appareil » distinct par token et
    # gonflait tous les compteurs d'actifs.
    if client_uuid:
        payload["cuid"] = client_uuid
    payload_raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_raw)
    sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("utf-8"), hashlib.sha256).digest()
    token = f"{payload_b64}.{_b64url_encode(sig)}"
    return token, int(payload["exp"])


def _verify_telemetry_token(token: str) -> dict:
    secret = (settings.telemetry_token_signing_key or "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="Telemetry token verification key is not configured.")

    try:
        payload_b64, sig_b64 = token.split(".", 1)
    except ValueError:
        raise HTTPException(status_code=401, detail="Malformed telemetry token.") from None

    expected_sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("utf-8"), hashlib.sha256).digest()
    try:
        provided_sig = _b64url_decode(sig_b64)
    except Exception:
        raise HTTPException(status_code=401, detail="Malformed telemetry token signature.") from None
    if not hmac.compare_digest(expected_sig, provided_sig):
        raise HTTPException(status_code=401, detail="Invalid telemetry token signature.")

    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=401, detail="Malformed telemetry token payload.") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=401, detail="Malformed telemetry token payload.")

    now = int(time.time())
    exp = int(payload.get("exp") or 0)
    if exp <= now:
        raise HTTPException(status_code=401, detail="Telemetry token expired.")
    return payload


def _extract_bearer_token(request: Request) -> str:
    auth = (request.headers.get("authorization") or "").strip()
    if not auth.lower().startswith("bearer "):
        return ""
    return auth[7:].strip()


_extract_access_token_from_request = _extract_bearer_token


def _queue_admin_guard(request: Request) -> None:
    expected = str(settings.queue_admin_token or "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="Queue admin token is not configured.")
    provided = str(request.headers.get("x-queue-admin-token") or "").strip()
    if not provided or not hmac.compare_digest(expected, provided):
        raise HTTPException(status_code=401, detail="Missing or invalid queue admin token.")


def _queue_worker_id(role: str) -> str:
    host = socket.gethostname() or "unknown-host"
    return f"{role}:{host}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


_SECRET_CONFIG_KEYS = _SVC_SECRET_CONFIG_KEYS

_RELAY_MEMORY_STORE: dict[str, dict] = {}
_AUTH_JWKS_CLIENT_CACHE: dict[str, tuple[float, Any]] = {}
_AUTH_JWKS_URI_CACHE: dict[str, tuple[float, str]] = {}
_AUTH_CACHE_LOCK = threading.Lock()

# /config evaluates every cohort for every request of every device: a cohort
# whose config cannot be read is reported once per interval, not once per request.
_INVALID_COHORT_LOG_INTERVAL = 600.0
_INVALID_COHORT_LOGGED_AT: dict[tuple[int, str], float] = {}
_INVALID_COHORT_LOG_LOCK = threading.Lock()

# The fallbacks of /config also run on every request: while the database is down,
# their traceback is written once per interval, not once per device request.
_CONFIG_FALLBACK_LOG_INTERVAL = 60.0
_CONFIG_FALLBACK_LOGGED_AT: dict[str, float] = {}
_CONFIG_FALLBACK_LOG_LOCK = threading.Lock()


# ---- Enriched config helpers

def _infer_platform_variant(platform_type: str, platform_version: str, manifest_version: int | None) -> str | None:
    """Infer a platform variant string from platform type/version/manifest."""
    if platform_type == "thunderbird":
        v = _parse_version_tuple(platform_version)
        if v < (78, 0, 0):
            return "tb60"
        if v < (128, 0, 0):
            return "tb78"
        return "tb128"
    if platform_type in ("chrome", "edge"):
        return f"mv{manifest_version}" if manifest_version else "mv3"
    return None


def _log_config_fallback(message: str) -> None:
    """Call from an except block: logs the current exception, at most once per interval."""
    now = time.monotonic()
    with _CONFIG_FALLBACK_LOG_LOCK:
        last = _CONFIG_FALLBACK_LOGGED_AT.get(message)
        if last is not None and now - last < _CONFIG_FALLBACK_LOG_INTERVAL:
            return
        _CONFIG_FALLBACK_LOGGED_AT[message] = now
    logger.exception(message)


def _warn_invalid_cohort(cohort_id: int, name: str, ctype: str, reason: str) -> None:
    now = time.monotonic()
    with _INVALID_COHORT_LOG_LOCK:
        last = _INVALID_COHORT_LOGGED_AT.get((cohort_id, reason))
        if last is not None and now - last < _INVALID_COHORT_LOG_INTERVAL:
            return
        _INVALID_COHORT_LOGGED_AT[(cohort_id, reason)] = now
    logger.warning("cohort %s (%s, type %s) ignored: %s", cohort_id, name, ctype, reason)


def _resolve_device_cohorts(cur, *, email: str, client_uuid: str) -> list[int]:
    """Return a list of cohort IDs the device belongs to.

    Gracefully returns [] if the migration tables don't exist yet.
    Membership is decided by app.services.cohort_rules, as in the admin.
    A cohort whose config cannot be read for its type admits nobody and is
    logged; the other cohorts are still evaluated.
    """
    try:
        cur.execute("SELECT id, type, config, name FROM cohorts")
        cohorts = cur.fetchall()
    except Exception:
        _log_config_fallback("cohorts could not be read: the device is treated as outside every cohort")
        return []

    if not cohorts:
        return []

    manual_ids = [row[0] for row in cohorts if row[1] == "manual"]
    manual_matched: set[int] = set()
    try:
        manual_matched = _cohort_rules.manual_cohorts_admitting(cur, manual_ids, email)
    except Exception:
        _log_config_fallback("cohort members could not be read: manual cohorts admit nobody for this request")

    matched: list[int] = []
    for row in cohorts:
        cohort_id, ctype = row[0], row[1]
        admits, reason = _cohort_rules.membership(ctype, row[2])
        if reason:
            _warn_invalid_cohort(cohort_id, row[3] if len(row) > 3 else "", ctype, reason)
        elif admits(address=email, client_uuid=client_uuid, manual_member=cohort_id in manual_matched):
            matched.append(cohort_id)

    return matched


def _upsert_plugin_installation(cur, *, plugin_id, client_uuid: str,
                                email: str = "", version: str = "") -> None:
    """Heartbeat d'installation : chaque /config enrichi marque l'installation
    active du plugin pour ce client.

    C'est la SEULE écriture de `plugin_installations` — la table était lue par
    le catalogue admin (onglet Installations, stats actifs/en retard) mais
    jamais alimentée : l'onglet restait vide même après enrôlement. Non-fatal.

    La VERSION est requise : un vrai plugin envoie toujours X-Plugin-Version
    (repli '0.0.0' côté client). Sans ce gate, toute sonde curl/monitoring avec
    un simple X-Client-UUID créait une « installation » sans version — comptée
    dans la tuile « actives » mais rattachée à aucune ligne du tableau des
    versions (incohérence 2 actives / 1 install constatée sur int).
    """
    if not plugin_id or not client_uuid or not version:
        return
    try:
        cur.execute("""
            INSERT INTO plugin_installations (plugin_id, client_uuid, email, installed_version, status)
            VALUES (%s, %s, %s, %s, 'active')
            ON CONFLICT (plugin_id, client_uuid) DO UPDATE SET
                installed_version = COALESCE(NULLIF(EXCLUDED.installed_version, ''),
                                             plugin_installations.installed_version),
                email = COALESCE(NULLIF(EXCLUDED.email, ''), plugin_installations.email),
                last_seen_at = NOW(),
                status = 'active'
        """, (plugin_id, client_uuid, email or "", version or ""))
    except Exception:
        logger.debug("plugin_installations upsert skipped (non-fatal)")


def _resolve_feature_flags(cur, *, device_cohort_ids: list[int], plugin_version: str,
                           plugin_slug: str = "") -> dict:
    """Return ONLY the cohort-driven feature-flag overrides for this device.

    The catalog `default_value` is INDICATIVE (mirrors the template default at
    import time) and is deliberately NOT returned: the authoritative defaults
    come from the config template, resolved per profile in /config. Hierarchy:
    template default → template profile → cohort override (this function).

    - Catalogue SCOPÉ par plugin : seuls les flags du slug demandé (ou les
      flags globaux/legacy, plugin_slug='') sont considérés.
    - Les flags `deprecated` (orphelins d'un import) sont exclus : un flag
      retiré du template ne peut pas ressusciter via un vieil override.
    - `min_plugin_version` gating is fail-safe: an override gated by a minimum
      version — au niveau du FLAG (création admin, NULL = toutes les versions)
      ou de l'override — is skipped when the plugin version is unknown (no
      header) or older than the gate.
    - When several cohorts override the same flag, false wins.
    """
    if not device_cohort_ids:
        return {}
    try:
        placeholders = ",".join(["%s"] * len(device_cohort_ids))
        cur.execute(
            f"""
            SELECT ff.name, ffo.value, ffo.min_plugin_version, ff.min_plugin_version
            FROM feature_flag_overrides ffo
            JOIN feature_flags ff ON ff.id = ffo.feature_id
            WHERE ffo.cohort_id IN ({placeholders})
              AND ff.deprecated = false
              AND ff.plugin_slug IN ('', %s)
            """,
            [*device_cohort_ids, plugin_slug or ""],
        )
        overrides = cur.fetchall()
    except Exception:
        return {}

    def _gated(min_pv) -> bool:
        """True si le gate bloque : version inconnue (fail-safe) ou trop vieille."""
        if not min_pv:
            return False
        if not plugin_version:
            return True
        return _parse_version_tuple(plugin_version) < _parse_version_tuple(min_pv)

    flags: dict[str, bool] = {}
    for row in overrides:
        flag_name, override_val = row[0], bool(row[1])
        override_min_pv = row[2]
        flag_min_pv = row[3] if len(row) > 3 else None
        if _gated(flag_min_pv) or _gated(override_min_pv):
            continue
        # false wins entre cohortes: once false, stays false
        flags[flag_name] = flags.get(flag_name, True) and override_val

    return flags


def _resolve_communications(cur, *, plugin_slug: str, client_uuid: str,
                            device_cohort_ids: list[int], plugin_version: str) -> list[dict]:
    """Communications actives à servir au poste (cf. admin.services.communications).

    Rien sans `X-Client-UUID` : les acks du poste ne peuvent pas être exclus,
    et la réponse anonyme peut être mise en cache — aucune donnée par poste
    n'y entre. Dégradation en `[]` si les tables n'existent pas encore (même
    contrat que les flags).
    """
    if not client_uuid:
        return []
    try:
        return _comms_svc.get_active_communications(
            cur,
            plugin_slug=plugin_slug,
            client_uuid=client_uuid,
            device_cohort_ids=device_cohort_ids,
            plugin_version=plugin_version,
        )
    except Exception as e:
        logger.debug(f"communications non résolues pour {plugin_slug}: {e}")
        return []


def _resolve_forced_flags(cur, *, plugin_version: str, plugin_slug: str = "") -> dict:
    """Flags FORCÉS par le catalogue (tri-état `default_value`) → surchargent le template.

    `feature_flags.default_value` est TRI-ÉTAT :
      - NULL  → transparent : aucune surcharge (template/profil, puis cohortes, décident) ;
      - true  → forcé ON  : la feature est servie ON même si le template la livre OFF ;
      - false → forcé OFF : la feature est servie OFF même si le template la livre ON.
    Seuls les flags NON NULL sont renvoyés (les transparents n'apparaissent pas).
    Scopé plugin (`plugin_slug` demandé ou global ''), non `deprecated`, gate
    `min_plugin_version` fail-safe (version inconnue ou trop vieille → ignoré).

    Précédence globale (croissante) : template → CE forçage → override cohorte
    (plus spécifique, cf. `_resolve_feature_flags`).
    """
    try:
        cur.execute(
            """
            SELECT name, default_value, min_plugin_version
            FROM feature_flags
            WHERE default_value IS NOT NULL
              AND deprecated = false
              AND plugin_slug IN ('', %s)
            """,
            [plugin_slug or ""],
        )
        rows = cur.fetchall()
    except Exception:
        return {}

    out: dict[str, bool] = {}
    for row in rows:
        name = row[0]
        forced_val = bool(row[1])
        flag_min_pv = row[2] if len(row) > 2 else None
        if flag_min_pv:
            if not plugin_version:
                continue
            if _parse_version_tuple(plugin_version) < _parse_version_tuple(flag_min_pv):
                continue
        out[str(name)] = forced_val
    return out


def _resolve_active_campaign(cur, *, device_cohort_ids: list[int], device_type: str, platform_version: str, plugin_id: int | None = None) -> dict | None:
    """Find the best active plugin_update campaign for the device, or None.

    Une campagne ne matche que le plugin du device demandeur : par ``plugin_id``
    quand les deux sont connus, sinon par ``artifacts.device_type`` (campagnes
    legacy à plugin_id NULL, ou device résolu en fallback sans id). Sans ce
    scoping, la campagne la plus récente — tous plugins confondus — fuyait vers
    tous les devices (issue #14 : un plugin LibreOffice recevait la version
    Matisse).
    """
    try:
        cohort_filter = list(device_cohort_ids) if device_cohort_ids else []
        cur.execute(
            """
            SELECT
              c.id, c.urgency, c.deadline_at, c.target_cohort_id,
              a.version  AS artifact_version,
              a.s3_path  AS artifact_s3_path,
              a.checksum AS artifact_checksum,
              a.changelog_url,
              a.min_host_version,
              a.max_host_version,
              ra.s3_path  AS rollback_s3_path,
              ra.version  AS rollback_version,
              ra.checksum AS rollback_checksum,
              c.rollout_config,
              c.created_at AS campaign_created_at,
              c.is_experiment,
              a.signature AS artifact_signature,
              c.restart_required,
              a.platform_variant  AS artifact_variant,
              ra.platform_variant AS rollback_variant
            FROM campaigns c
            LEFT JOIN artifacts a  ON a.id  = c.artifact_id
            LEFT JOIN artifacts ra ON ra.id = c.rollback_artifact_id
            WHERE c.status = 'active'
              AND c.type   = 'plugin_update'
              AND (c.target_cohort_id IS NULL OR c.target_cohort_id = ANY(%(cohort_ids)s))
              AND (
                    (%(plugin_id)s::int IS NOT NULL AND c.plugin_id = %(plugin_id)s)
                 OR ((%(plugin_id)s::int IS NULL OR c.plugin_id IS NULL)
                     AND a.device_type = %(device_type)s
                     -- Campagne sans plugin : son artefact, s'il a un propriétaire,
                     -- ne part qu'aux postes de ce plugin (issue #62).
                     AND (a.plugin_id IS NULL OR %(plugin_id)s::int IS NULL
                          OR a.plugin_id = %(plugin_id)s))
              )
            -- Précédence : un bras ciblé (cohorte) bat le rollout général non
            -- ciblé ; priority départage ; created_at en dernier ressort. Permet
            -- au rollout stable et aux campagnes d'expé cohorte de coexister.
            ORDER BY (c.target_cohort_id IS NOT NULL) DESC, c.priority DESC, c.created_at DESC
            """,
            {
                "cohort_ids": cohort_filter if cohort_filter else [None],
                "plugin_id": plugin_id,
                "device_type": device_type,
            },
        )
        rows = cur.fetchall()
    except Exception:
        # Typiquement une base en retard d'une migration : sans ce journal, plus
        # aucun poste ne reçoit de mise à jour et rien ne le dit.
        logger.exception("résolution de la campagne active impossible : aucune directive servie")
        return None

    # Bornes de version d'hôte de l'artefact (colonnes 8 et 9) : la première
    # campagne, dans l'ordre de précédence, dont l'artefact sert l'hôte du poste.
    # Le paquet Thunderbird 31 et le paquet Thunderbird 60 d'un même plugin ont
    # chacun leur campagne : un poste écarté par la première passe à la suivante.
    row = next((r for r in rows if _host_bounds.admits(platform_version, r[8], r[9])), None)
    if not row:
        return None

    (
        camp_id, urgency, deadline_at, target_cohort_id,
        artifact_version, artifact_s3_path, artifact_checksum, changelog_url,
        min_host_version, max_host_version,
        rollback_s3_path, rollback_version, rollback_checksum,
        rollout_config, campaign_created_at, is_experiment, artifact_signature,
        restart_required,
    ) = row[:18]
    # Variante des artefacts (colonnes ajoutées en fin de ligne) : un binaire de
    # variante ne se désigne pas par « slug-version » (voir _pinned_artifact_url).
    artifact_variant, rollback_variant = (tuple(row[18:20]) + (None, None))[:2]

    deadline_iso: str | None = None
    if deadline_at is not None:
        try:
            if hasattr(deadline_at, "isoformat"):
                deadline_iso = deadline_at.isoformat()
            else:
                deadline_iso = str(deadline_at)
        except Exception:
            deadline_iso = None

    return {
        "campaign_id": camp_id,
        "urgency": str(urgency or "normal"),
        "deadline_iso": deadline_iso,
        "artifact_version": str(artifact_version or ""),
        "artifact_s3_path": str(artifact_s3_path or ""),
        "artifact_checksum": str(artifact_checksum or ""),
        "changelog_url": changelog_url,
        "rollback_s3_path": rollback_s3_path,
        "rollback_version": str(rollback_version or ""),
        "rollback_checksum": str(rollback_checksum or ""),
        "rollout_config": rollout_config if isinstance(rollout_config, dict) else None,
        "campaign_created_at": campaign_created_at,
        "is_experiment": bool(is_experiment),
        # Enveloppe signée du paquet servi (ADR-0006), None si le DM ne signe pas.
        "artifact_signature": artifact_signature if isinstance(artifact_signature, dict) else None,
        "restart_required": bool(restart_required),
        "artifact_variant": str(artifact_variant or ""),
        "rollback_variant": str(rollback_variant or ""),
    }


def _get_current_rollout_percent(campaign: dict, stages: list) -> int:
    """Return the active rollout percent based on elapsed time since campaign start."""
    return _update_rules.current_rollout_percent(campaign.get("campaign_created_at"), stages)


def _binaries_route_url(s3_path: str) -> str:
    """URL publique servant l'artefact brut, quel que soit le mode de stockage.

    Implémentation unique du repli : ``artifacts.s3_path`` n'est pas directement
    utilisable derrière ``/binaries/`` (chemin absolu en local, clé préfixée en
    S3) — cf. ``binaries_svc.route_rel_path``.
    """
    from app.services import binaries as _binaries_svc
    return "/binaries/" + _binaries_svc.route_rel_path(s3_path)


def _build_update_directive(
    *,
    plugin_version: str,
    campaign: dict | None,
    client_uuid: str = "",
    device_name: str = "",
) -> dict | None:
    """Build the update directive dict, or return None if no action needed."""
    if not campaign:
        return None

    artifact_version = campaign["artifact_version"]
    # Règle partagée avec l'admin (postes éligibles) : app.services.update_rules.
    action, _reason = _update_rules.decide_update(
        plugin_version=plugin_version,
        target_version=artifact_version,
        is_experiment=bool(campaign.get("is_experiment")),
        has_rollback=bool(campaign["rollback_s3_path"] and campaign["rollback_version"]),
    )
    if action is None:
        return None

    # Check rollout percentage gating
    current_percent = _update_rules.campaign_rollout_percent(
        campaign.get("rollout_config"), campaign.get("campaign_created_at"))
    if not _update_rules.rollout_admits(client_uuid, current_percent):
        return None  # Not yet eligible for this rollout stage

    def _pinned_artifact_url(s3_path, version, variant=""):
        """URL épinglée sur la version visée par la directive, pour TOUTE
        directive : update ordinaire, expérimentation et rollback (issue #40).

        ``/catalog/<slug>/download`` sans version sert la version générale, pas
        la cible de la campagne : le poste recevait un autre binaire que celui
        annoncé (checksum mismatch côté LibreOffice, installation silencieuse de
        la mauvaise version côté Matisse, rollback qui retéléchargeait la version
        défectueuse). On passe par la route versionnée, dont catalog_download_file
        ré-extrait la version en retirant l'extension connue puis le préfixe slug ;
        si l'extension du binaire n'est pas reconnue par cette route, ou si le
        slug est inconnu, on retombe sur le chemin brut, qui désigne l'artefact
        exact dans tous les modes.
        """
        ext = os.path.splitext(str(s3_path or ""))[1]
        # Binaire de variante (ex. le paquet Thunderbird 31 et le paquet
        # Thunderbird 60 d'un même numéro) : « slug-version » désigne le binaire
        # principal de la version, pas forcément celui-ci. On le nomme par son
        # fichier, que catalog_download_file sert exactement
        # (_serve_variant_by_filename, avec repli sur l'admin comme le reste).
        if device_name and ext in _CATALOG_KNOWN_EXT and variant:
            return f"/catalog/{device_name}/download/{os.path.basename(str(s3_path))}"
        if device_name and ext in _CATALOG_KNOWN_EXT:
            return f"/catalog/{device_name}/download/{device_name}-{version}{ext}"
        return _binaries_route_url(s3_path)

    # Campagnes d'expérimentation : PIN de la version cible (servie dès que le
    # device n'y est pas, sans exiger cible > courante). Campagne ordinaire :
    # installée < cible, pré-versions comprises (« 1.6.0-rc1 » < « 1.6.0 »).
    # Le client DOIT renvoyer la version cible exacte ensuite, sinon re-update.
    if action == _update_rules.ROLLBACK:
        return {
            "action": "rollback",
            "current_version": plugin_version,
            "target_version": campaign["rollback_version"],
            "artifact_url": _pinned_artifact_url(campaign["rollback_s3_path"],
                                                 campaign["rollback_version"],
                                                 campaign.get("rollback_variant", "")),
            "checksum": campaign["rollback_checksum"],
            "urgency": campaign["urgency"],
            "changelog_url": campaign["changelog_url"],
            "deadline_at": campaign["deadline_iso"],
            "campaign_id": campaign["campaign_id"],
            "plugin_slug": device_name or None,
        }

    directive = {
        "action": "update",
        "current_version": plugin_version,
        "target_version": artifact_version,
        "artifact_url": _pinned_artifact_url(campaign["artifact_s3_path"], artifact_version,
                                             campaign.get("artifact_variant", "")),
        "checksum": campaign["artifact_checksum"],
        "urgency": campaign["urgency"],
        "changelog_url": campaign["changelog_url"],
        "deadline_at": campaign["deadline_iso"],
        "campaign_id": campaign["campaign_id"],
        "plugin_slug": device_name or None,
    }
    # Signature du paquet servi (ADR-0006) : le plugin la vérifie avant d'installer.
    # Absente si le DM ne signe pas ; la clé n'existe alors pas dans la directive.
    if campaign.get("artifact_signature"):
        directive["signature"] = _package_signing.with_current_delegation(campaign["artifact_signature"])
    # Redémarrage du logiciel hôte demandé au déploiement : le plugin le propose
    # à l'utilisateur après l'installation. Seul `true` est émis ; sans demande,
    # la clé n'existe pas dans la directive.
    if campaign.get("restart_required"):
        directive["restart_required"] = True
    return directive


def _upsert_campaign_device_status(cur, *, campaign_id: int, client_uuid: str, email: str, version_before: str) -> None:
    """UPSERT the campaign_device_status row (fire-and-forget, errors swallowed by caller)."""
    cur.execute(
        """
        INSERT INTO campaign_device_status
          (campaign_id, client_uuid, email, status, version_before, last_contact_at)
        VALUES (%s, %s, %s, 'notified', %s, NOW())
        ON CONFLICT (campaign_id, client_uuid) DO UPDATE
          SET status = 'notified',
              version_before = EXCLUDED.version_before,
              last_contact_at = NOW()
        """,
        (campaign_id, client_uuid, email or None, version_before or None),
    )


def _normalize_client_uuid(raw_value: str | None) -> str:
    raw = str(raw_value or "").strip()
    if not raw:
        return str(uuid.uuid4())
    try:
        return str(uuid.UUID(raw))
    except Exception:
        # Keep deterministic fallback for non-UUID plugin ids.
        return str(uuid.uuid5(uuid.NAMESPACE_URL, raw))


def _parse_unverified_jwt_payload(token: str) -> dict:
    if not token:
        return {}
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        payload_raw = _b64url_decode(parts[1]).decode("utf-8")
        data = json.loads(payload_raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _normalized_url(url: str | None) -> str:
    return str(url or "").strip().rstrip("/")


def _resolve_auth_issuer_url() -> str:
    # settings.auth_issuer_url already resolves AUTH_ISSUER_URL → KEYCLOAK_ISSUER_URL via _env_default.
    return _normalized_url(settings.auth_issuer_url)


def _resolve_auth_audience() -> str:
    # settings.auth_audience already resolves AUTH_AUDIENCE → KEYCLOAK_CLIENT_ID via _env_default.
    return settings.auth_audience.strip()


def _resolve_allowed_auth_algorithms() -> list[str]:
    raw = settings.auth_allowed_algorithms_csv.strip()
    values = [a.strip() for a in raw.split(",") if a.strip()]
    return values or ["RS256"]


@_resilience.retry_transient()
def _fetch_oidc_discovery(url: str) -> bytes:
    """GET (idempotent) → retry bornée sur erreur réseau transitoire."""
    req = urllib_request.Request(url, headers={"Accept": "application/json"}, method="GET")
    with urllib_request.urlopen(req, timeout=5) as resp:
        return resp.read()


@_resilience.retry_transient()
def _fetch_jwks_signing_key(jwks_client, token: str):
    """GET du JWKS (idempotent) → retry bornée sur erreur réseau transitoire."""
    return jwks_client.get_signing_key_from_jwt(token)


def _resolve_jwks_uri(issuer: str) -> str:
    explicit_jwks_url = str(settings.auth_jwks_url or "").strip()
    if explicit_jwks_url:
        return explicit_jwks_url

    now = time.time()
    ttl = max(60, int(settings.auth_jwks_cache_ttl_seconds or 0))
    with _AUTH_CACHE_LOCK:
        cached = _AUTH_JWKS_URI_CACHE.get(issuer)
        if cached and cached[0] > now:
            return cached[1]

    # Try OIDC discovery first.
    discovery_url = f"{issuer}/.well-known/openid-configuration"
    jwks_uri = ""
    try:
        payload = json.loads(_fetch_oidc_discovery(discovery_url).decode("utf-8"))
        if isinstance(payload, dict):
            jwks_uri = str(payload.get("jwks_uri") or "").strip()
    except Exception:
        jwks_uri = ""

    # Keycloak fallback when discovery is unavailable.
    if not jwks_uri:
        jwks_uri = f"{issuer}/protocol/openid-connect/certs"

    with _AUTH_CACHE_LOCK:
        _AUTH_JWKS_URI_CACHE[issuer] = (now + ttl, jwks_uri)
    return jwks_uri


def _get_jwks_client(issuer: str):
    if PyJWKClient is None:
        raise HTTPException(status_code=503, detail="JWT verification backend is unavailable.")

    now = time.time()
    ttl = max(60, int(settings.auth_jwks_cache_ttl_seconds or 0))
    with _AUTH_CACHE_LOCK:
        cached = _AUTH_JWKS_CLIENT_CACHE.get(issuer)
        if cached and cached[0] > now:
            return cached[1]

    jwks_uri = _resolve_jwks_uri(issuer)
    # timeout=60 : le fetch JWKS passe par le proxy WireGuard ; un connect à froid
    # dans le tunnel peut prendre ~20-30s. Le défaut (30s) était limite et pouvait
    # faire échouer la vérif (401 sur /enroll). 60s couvre le cold-connect.
    client = PyJWKClient(jwks_uri, cache_keys=True, timeout=60)
    with _AUTH_CACHE_LOCK:
        _AUTH_JWKS_CLIENT_CACHE[issuer] = (now + ttl, client)
    return client


def _verify_access_token(token: str) -> dict:
    if not token:
        return {}

    if not settings.auth_verify_access_token:
        payload = _parse_unverified_jwt_payload(token)
        return payload if isinstance(payload, dict) else {}

    if jwt is None:
        raise HTTPException(status_code=503, detail="JWT verification backend is unavailable.")

    issuer = _resolve_auth_issuer_url()
    if not issuer:
        raise HTTPException(status_code=503, detail="Auth issuer URL is not configured.")
    audience = _resolve_auth_audience()
    algorithms = _resolve_allowed_auth_algorithms()

    try:
        jwks_client = _get_jwks_client(issuer)
        signing_key = _fetch_jwks_signing_key(jwks_client, token)
        payload = jwt.decode(
            token,
            signing_key.key,
            algorithms=algorithms,
            audience=audience if audience else None,
            options={
                "verify_aud": bool(audience),
                "verify_exp": True,
                "verify_iat": False,
                "verify_nbf": True,
                "verify_iss": False,
            },
            leeway=max(0, int(settings.auth_leeway_seconds)),
        )
    except PyJWTError as exc:
        logger.warning("JWT verification failed (PyJWTError): %s: %s", exc.__class__.__name__, exc)
        raise HTTPException(status_code=401, detail="Invalid PKCE access token.") from exc
    except Exception as exc:
        logger.warning("JWT verification failed with backend error: %s: %s", exc.__class__.__name__, exc)
        raise HTTPException(status_code=503, detail="Access token verification service unavailable.") from exc

    if not isinstance(payload, dict):
        raise HTTPException(status_code=401, detail="Invalid PKCE access token.")
    token_issuer = _normalized_url(payload.get("iss"))
    if not token_issuer or token_issuer != issuer:
        raise HTTPException(status_code=401, detail="Invalid PKCE access token issuer.")
    return payload


def _email_from_access_token(token: str) -> str:
    payload = _verify_access_token(token)
    email = payload.get("email") or payload.get("preferred_username") or payload.get("sub")
    if isinstance(email, str):
        return email.strip()
    return ""


def _relay_allowed_targets() -> list[str]:
    raw = str(settings.relay_allowed_targets_csv or "").strip()
    targets = [t.strip().lower() for t in raw.split(",") if t.strip()]
    if not targets:
        targets = ["keycloak", "config", "telemetry"]
    if "config" not in targets:
        targets.append("config")
    if "telemetry" not in targets:
        targets.append("telemetry")
    if "llm" not in targets:
        targets.append("llm")
    if "tools" not in targets:
        targets.append("tools")
    return sorted(set(targets))


def _hash_relay_secret(relay_client_id: str, relay_key: str) -> str:
    pepper = str(settings.relay_secret_pepper or "")
    return _svc_hash_relay_secret(relay_client_id, relay_key, pepper)


def _mint_or_rotate_relay_credentials(*, client_uuid: str, email: str) -> dict:
    relay_client_id = f"rc_{uuid.uuid4().hex[:24]}"
    relay_client_key = _b64url_encode(os.urandom(32))
    relay_key_hash = _hash_relay_secret(relay_client_id, relay_client_key)
    allowed_targets = _relay_allowed_targets()
    ttl_seconds = max(60, int(settings.relay_key_ttl_seconds or 0))
    expires_at = int(time.time()) + ttl_seconds

    db_url = _db_url_bootstrap()
    if psycopg2 is not None and db_url:
        conn = psycopg2.connect(db_url)
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE relay_clients
                    SET revoked_at = now(), comments = 'rotated'
                    WHERE client_uuid = %s AND revoked_at IS NULL
                    """,
                    (client_uuid,),
                )
                cur.execute(
                    """
                    INSERT INTO relay_clients (
                        client_uuid, email, relay_client_id, relay_key_hash,
                        allowed_targets, expires_at, comments
                    ) VALUES (%s, %s, %s, %s, %s, to_timestamp(%s), %s)
                    """,
                    (
                        client_uuid,
                        email,
                        relay_client_id,
                        relay_key_hash,
                        allowed_targets,
                        expires_at,
                        "enroll",
                    ),
                )
        finally:
            conn.close()
    else:
        _RELAY_MEMORY_STORE[relay_client_id] = {
            "client_uuid": client_uuid,
            "email": email,
            "relay_key_hash": relay_key_hash,
            "allowed_targets": allowed_targets,
            "expires_at": expires_at,
            "revoked": False,
        }

    return {
        "client_id": relay_client_id,
        "client_key": relay_client_key,
        "allowed_targets": allowed_targets,
        "expires_at": expires_at,
        "ttl_seconds": ttl_seconds,
    }


def _verify_relay_credentials(relay_client_id: str, relay_key: str, target: str | None = None) -> tuple[bool, dict | str]:
    relay_client_id = str(relay_client_id or "").strip()
    relay_key = str(relay_key or "").strip()
    target_norm = str(target or "").strip().lower()
    if not relay_client_id or not relay_key:
        return False, "missing relay headers"

    now = int(time.time())
    row: dict | None = None

    db_url = _db_url_bootstrap()
    if psycopg2 is not None and db_url:
        conn = psycopg2.connect(db_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT client_uuid::text, email::text, relay_key_hash, allowed_targets,
                           EXTRACT(EPOCH FROM expires_at)::bigint, revoked_at
                    FROM relay_clients
                    WHERE relay_client_id = %s
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (relay_client_id,),
                )
                item = cur.fetchone()
            if item:
                row = {
                    "client_uuid": item[0],
                    "email": item[1],
                    "relay_key_hash": item[2],
                    "allowed_targets": list(item[3] or []),
                    "expires_at": int(item[4] or 0),
                    "revoked": item[5] is not None,
                }
        finally:
            conn.close()
    else:
        row = _RELAY_MEMORY_STORE.get(relay_client_id)

    if not row:
        return False, "unknown relay client"
    if bool(row.get("revoked")):
        return False, "relay key revoked"

    expected_hash = str(row.get("relay_key_hash") or "")
    provided_hash = _hash_relay_secret(relay_client_id, relay_key)
    if not expected_hash or not hmac.compare_digest(expected_hash, provided_hash):
        return False, "invalid relay key"

    expires_at = int(row.get("expires_at") or 0)
    if expires_at and expires_at <= now:
        return False, "relay key expired"

    allowed_targets = [str(t).strip().lower() for t in (row.get("allowed_targets") or []) if str(t).strip()]
    effective_targets = sorted(set(allowed_targets))
    # Backward compatibility: existing credentials with 'config' are also allowed for telemetry relay.
    if "config" in effective_targets and "telemetry" not in effective_targets:
        effective_targets.append("telemetry")
        effective_targets.sort()
    # Rétrocompat proxy LLM : un plugin déjà enrôlé (target 'config') bascule sur
    # /llm/v1 sans ré-enrôlement, juste via le llmEndpoint reçu au prochain /config.
    if "config" in effective_targets and "llm" not in effective_targets:
        effective_targets.append("llm")
        effective_targets.sort()
    # Rétrocompat relais d'outils (/tools/v1) : même raisonnement, le toolsEndpoint
    # arrive au prochain /config sans ré-enrôlement.
    if "config" in effective_targets and "tools" not in effective_targets:
        effective_targets.append("tools")
        effective_targets.sort()

    if target_norm and effective_targets and target_norm not in effective_targets:
        return False, f"target '{target_norm}' not allowed"

    return True, {
        "client_uuid": row.get("client_uuid", ""),
        "email": row.get("email", ""),
        "allowed_targets": effective_targets,
        "expires_at": expires_at,
    }


def _relay_auth_from_request(
    request: Request,
    *,
    target: str | None = None,
    require_proxy_token: bool = False,
) -> tuple[bool, dict | str]:
    if not settings.relay_enabled:
        return False, "relay auth disabled"

    if require_proxy_token:
        expected = str(settings.relay_proxy_shared_token or "").strip()
        provided = str(request.headers.get("x-relay-proxy-token") or "").strip()
        if expected and not hmac.compare_digest(expected, provided):
            return False, "invalid relay proxy token"

    relay_client_id = request.headers.get("x-relay-client") or request.headers.get("x-client-id") or ""
    relay_key = request.headers.get("x-relay-key") or request.headers.get("x-client-key") or ""
    return _verify_relay_credentials(relay_client_id, relay_key, target=target)


_AUTH_REQUIRED_MSG = "Authentification requise. Effectuez un enrollment (POST /enroll) pour obtenir vos credentials relay."


def _scrub_secret_values(cfg: dict) -> dict:
    cfg_obj = dict(cfg)
    config_obj = cfg_obj.get("config")
    if not isinstance(config_obj, dict):
        return cfg_obj

    has_secrets = False
    for secret_key in _SECRET_CONFIG_KEYS:
        if secret_key in config_obj and config_obj[secret_key]:
            has_secrets = True
            config_obj[secret_key] = ""

    # legacy aliases
    if "authHeaderKey" in config_obj:
        config_obj["authHeaderKey"] = ""

    if has_secrets:
        config_obj["_auth_notice"] = _AUTH_REQUIRED_MSG

    cfg_obj["config"] = config_obj
    return cfg_obj

_CONFIG_OVERRIDES_RESERVED = frozenset({
    "links", "bootstrapUrls", "localApiAllowedOrigins", "telemetryEnabled", "telemetryEndpoint",
    "telemetryAuthorizationType", "llmEndpoint", "toolsEndpoint", "relayAssistantBaseUrl",
})


def _deployment_config_overrides() -> dict:
    """DM_CONFIG_OVERRIDES (JSON objet) → {clé: valeur} à poser dans config.json.

    Hot-reloadable (relu à chaque requête). Les clés que le DM calcule lui-même ou qui ont
    leur propre variable (liens, bootstrapUrls…) sont ignorées avec un avertissement, pour
    qu'une valeur ne soit jamais posée par deux chemins. Valeurs : scalaires, listes ou
    objets JSON, servis tels quels (le plugin est seul juge de ce qu'il lit)."""
    raw = str(runtime_config.cfg("DM_CONFIG_OVERRIDES", "") or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        logger.warning("DM_CONFIG_OVERRIDES n'est pas du JSON valide : ignoré")
        return {}
    if not isinstance(data, dict):
        logger.warning("DM_CONFIG_OVERRIDES doit être un objet JSON : ignoré")
        return {}
    out: dict = {}
    for key, value in data.items():
        if not isinstance(key, str) or not key.strip():
            continue
        if key in _CONFIG_OVERRIDES_RESERVED:
            logger.warning("DM_CONFIG_OVERRIDES: clé %s ignorée (elle a sa propre variable)", key)
            continue
        out[key] = value
    return out


def _apply_overrides(cfg: dict, *, profile: str, device: str | None = None,
                     client_uuid: str = "") -> dict:
    """Apply targeted overrides from env."""
    global _telemetry_signing_warning_emitted

    config_obj = cfg.get("config")
    if not isinstance(config_obj, dict):
        return cfg

    # Clés imposées par le déploiement (values du chart / admin) : DM_CONFIG_OVERRIDES,
    # objet JSON {clé: valeur} fusionné SUR le gabarit du plugin, AVANT les clés que le DM
    # calcule lui-même (télémétrie, liens, relais…) et avant la surcharge catalogue par
    # plugin : un déploiement fixe une valeur, le catalogue peut encore la raffiner.
    for key, value in _deployment_config_overrides().items():
        config_obj[key] = value

    config_obj["telemetryEnabled"] = bool(settings.telemetry_enabled)
    config_obj["telemetryEndpoint"] = _resolve_public_telemetry_endpoint()
    config_obj["telemetryAuthorizationType"] = settings.telemetry_authorization_type

    # Ordered bootstrap URLs (priority order) — override-aware, hot-reloadable.
    bootstrap_urls = runtime_config.cfg("DM_BOOTSTRAP_URLS", as_list=True)
    if bootstrap_urls:
        config_obj["bootstrapUrls"] = bootstrap_urls

    # API locale des extensions (Matisse) : origines web autorisées à l'appeler, CSV
    # d'origines exactes (schéma, hôte, port). Vide = clé NON servie : l'extension garde
    # sa valeur locale, alors qu'un "" la viderait. Une surcharge par plugin
    # (plugin_env_overrides, appliquée après) l'emporte.
    local_api_origins = runtime_config.cfg("DM_LOCAL_API_ALLOWED_ORIGINS", as_list=True)
    if local_api_origins:
        config_obj["localApiAllowedOrigins"] = ",".join(local_api_origins)

    # Liens distribués (issue #83) : liste RÉSOLUE, toujours servie (éventuellement
    # vide) — le client la remplace en bloc. Couches : DM_LINKS (commun, values du
    # chart / admin) ⊕ DM_LINKS_BY_APP[device_type] ⊕ gabarit du plugin (default ⊕
    # profil, déjà fusionnés par _build_config_from_template). La surcharge
    # catalogue (plugin_env_overrides, clé `links`) s'applique ensuite.
    config_obj[_links.LINKS_KEY] = _links.resolve(
        runtime_config.cfg(_links.ENV_COMMON, ""),
        config_obj.get(_links.LINKS_KEY),
        device_type=device,
        by_app=runtime_config.cfg(_links.ENV_BY_APP, ""),
    )

    public_base = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if public_base:
        config_obj["relayAssistantBaseUrl"] = f"{public_base}/relay-assistant"

        # Keep keycloakIssuerUrl as the real SSO URL (needed for JWT iss validation).
        # Token exchange goes through /auth/token (WAF-safe JSON envelope).
        # Userinfo goes through relay-assistant proxy.
        if settings.relay_force_keycloak_endpoints:
            relay_keycloak_base = f"{public_base}/relay-assistant/keycloak"
            config_obj["keycloakTokenEndpoint"] = f"{public_base}/auth/token"
            config_obj["keycloakUserinfoEndpoint"] = f"{relay_keycloak_base}/protocol/openid-connect/userinfo"

    token = ""  # nosec B105: valeur vide par défaut, pas un secret
    expires_at: int | None = None
    if settings.telemetry_enabled and settings.telemetry_authorization_type.lower() == "bearer":
        token, expires_at = _mint_telemetry_token(device=device, profile=profile,
                                                  client_uuid=client_uuid)
        if settings.telemetry_require_token and not token and not _telemetry_signing_warning_emitted:
            logger.warning(
                "Telemetry token rotation requested but DM_TELEMETRY_TOKEN_SIGNING_KEY is empty."
            )
            _telemetry_signing_warning_emitted = True

    config_obj["telemetryKey"] = token
    if expires_at is not None:
        config_obj["telemetryKeyExpiresAt"] = expires_at
        config_obj["telemetryKeyTtlSeconds"] = int(settings.telemetry_token_ttl_seconds)
    return cfg


def _force_llm_endpoint_override() -> bool:
    """FORCE_LLM_ENDPOINT_OVERRIDE — bool, défaut TRUE, hot-reloadable (onglet Config).

    Chaîne vide (clé jamais définie, y compris après un reset apply_state sans
    baseline) = défaut ON.
    """
    raw = str(runtime_config.cfg("FORCE_LLM_ENDPOINT_OVERRIDE", "") or "").strip().lower()
    if not raw:
        return True
    return raw in ("1", "true", "yes", "on")


_llm_override_warning_emitted = False


def _apply_llm_proxy_overrides(cfg: dict, *, relay_ok: bool, relay_meta: dict | None) -> dict:
    """Override du llmEndpoint annoncé au plugin — cœur de la Tâche 2.

    Appelé APRÈS _apply_catalog_overrides (priorité garantie sur les overrides
    catalogue) et APRÈS le scrub (les tokens posés ici ne sont pas re-scrubés).

    - FORCE_LLM_ENDPOINT_OVERRIDE=true (défaut) : llmEndpoint / llm_base_urls /
      relayAssistantBaseUrl = URL publique du proxy DM ; la clé backend
      (LLM_API_TOKEN) ne sort JAMAIS — remplacée par un llmToken signé par
      client, minté ici (par requête, jamais mis en cache) si la paire
      X-Relay-Client/Key vient d'être validée.
    - false : mode direct (comportement historique), llmEndpoint = LLM_BASE_URL.
    """
    global _llm_override_warning_emitted
    config_obj = cfg.get("config")
    if not isinstance(config_obj, dict):
        return cfg

    from .llm.backends import public_llm_proxy_url  # import différé (pas de cycle)
    from .llm.tokens import mint_llm_token

    force = _force_llm_endpoint_override()
    proxy_url = public_llm_proxy_url() if force else ""
    if force and not proxy_url:
        if not _llm_override_warning_emitted:
            logger.warning(
                "FORCE_LLM_ENDPOINT_OVERRIDE=true mais ni PUBLIC_LLM_PROXY_URL ni "
                "PUBLIC_BASE_URL ne sont définis — fallback mode direct."
            )
            _llm_override_warning_emitted = True
        force = False

    if force:
        config_obj["llmEndpoint"] = proxy_url
        config_obj["llm_base_urls"] = proxy_url
        config_obj["relayAssistantBaseUrl"] = proxy_url
        # La clé backend réelle ne transite jamais par le client en mode proxy.
        config_obj["llm_api_tokens"] = ""
        config_obj["llmToken"] = ""
        if relay_ok and relay_meta:
            token, expires_at = mint_llm_token(
                client_uuid=str(relay_meta.get("client_uuid") or ""),
                email=str(relay_meta.get("email") or ""),
            )
            if token:
                config_obj["llmToken"] = token
                config_obj["llm_api_tokens"] = token
                if expires_at is not None:
                    config_obj["llmTokenExpiresAt"] = expires_at
    else:
        direct_url = str(runtime_config.cfg("LLM_BASE_URL", "") or "").strip()
        config_obj["llmEndpoint"] = direct_url or str(config_obj.get("llm_base_urls") or "")

    # Embedder (RAG) : réutilise le MÊME endpoint LLM (le provider sert chat ET
    # embeddings sur /v1) et le MÊME auth. On dérive embdUrl/embdToken des valeurs
    # LLM déjà résolues ci-dessus → marche pour les deux modes (proxy et direct),
    # hérite du préfixe de base-path, et n'expose aucune nouvelle frontière.
    # Seule EMBD_MODEL_NAME est une variable propre (vide = embedder désactivé).
    config_obj["embdModel"] = str(runtime_config.cfg("EMBD_MODEL_NAME", "") or "")
    config_obj["embdUrl"] = str(config_obj.get("llmEndpoint") or "")
    config_obj["embdToken"] = str(config_obj.get("llmToken") or "")

    # Reranker (recherche de l'extension) : même logique que l'embedder — URL et
    # token dérivés du LLM résolu ci-dessus, seule RERANK_MODEL_NAME est propre.
    # Mode proxy : {llmEndpoint}/rerank, relayé par le DM ; mode direct : /rerank à
    # la racine du backend (rerank_url). Modèle vide = reranker désactivé, et alors
    # AUCUNE URL : l'extension annonce le reclassement dès que rerankEndpoint est posé.
    rerank_model = str(runtime_config.cfg("RERANK_MODEL_NAME", "") or "")
    rerank_endpoint = ""
    if rerank_model and config_obj.get("llmEndpoint"):
        from .llm.proxy import rerank_url  # import différé (pas de cycle)
        llm_endpoint = str(config_obj["llmEndpoint"]).rstrip("/")
        rerank_endpoint = f"{llm_endpoint}/rerank" if force else rerank_url(llm_endpoint)
    config_obj["rerankModel"] = rerank_model
    config_obj["rerankEndpoint"] = rerank_endpoint
    config_obj["rerankToken"] = str(config_obj.get("llmToken") or "") if rerank_endpoint else ""

    # Éloignement : le modèle de vision qui lit une page ou une zone d'une pièce.
    # Les requêtes passent par /llm/v1 comme les autres (routage par LLM_BACKENDS) ;
    # ici on ne fait qu'annoncer le nom du modèle. Vide = on laisse la valeur du
    # gabarit du plugin, s'il en déclare une.
    vision_model = str(runtime_config.cfg("ELOIGNEMENT_VISION_MODEL_NAME", "") or "").strip()
    if vision_model:
        config_obj["eloignementOcrModele"] = vision_model
    # Et le moteur de l'async-api qui lit une pièce entière, par le service `ocr` du relais d'outils.
    ocr_service = str(runtime_config.cfg("ELOIGNEMENT_OCR_SERVICE_NAME", "") or "").strip()
    if ocr_service:
        config_obj["eloignementOcrService"] = ocr_service
    return cfg


def _apply_tools_relay_overrides(cfg: dict) -> dict:
    """Clé toolsEndpoint annoncée au plugin (relais d'outils, issue #116) : l'URL publique
    de /tools/v1 si le relais est actif et qu'au moins un service est servi à ce profil,
    sinon une chaîne vide (le plugin n'affiche alors aucun outil externe)."""
    config_obj = cfg.get("config")
    if not isinstance(config_obj, dict):
        return cfg
    from .tools.registry import services_actifs  # import différé (pas de cycle)
    from .tools.router import public_tools_url
    endpoint = ""
    try:
        if services_actifs():
            endpoint = public_tools_url()
    except Exception:
        logger.exception("relais d'outils : registre illisible, toolsEndpoint vide")
    config_obj["toolsEndpoint"] = endpoint
    return cfg


def _forward_telemetry_to_upstream(body: bytes, *, content_type: str, user_agent: str | None) -> Response:
    endpoint = (settings.telemetry_upstream_endpoint or "").strip()
    if not endpoint:
        raise HTTPException(status_code=503, detail="Telemetry upstream endpoint is not configured.")

    headers: dict[str, str] = {"Content-Type": content_type or "application/json"}
    if user_agent:
        headers["User-Agent"] = user_agent

    upstream_auth_type = (settings.telemetry_upstream_auth_type or "").strip()
    upstream_key = (settings.telemetry_upstream_key or "").strip()
    if upstream_auth_type and upstream_key:
        headers["Authorization"] = f"{upstream_auth_type} {upstream_key}".strip()

    req = urllib_request.Request(endpoint, data=body, headers=headers, method="POST")
    try:
        with urllib_request.urlopen(req, timeout=10) as resp:
            payload = resp.read()
            response_ct = resp.headers.get("Content-Type", "application/json")
            return Response(content=payload, status_code=resp.status, headers={"Content-Type": response_ct})
    except urllib_error.HTTPError as e:
        payload = e.read()
        response_ct = e.headers.get("Content-Type", "application/json")
        return Response(content=payload, status_code=e.code, headers={"Content-Type": response_ct})
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Telemetry upstream unreachable: {e!r}") from e


def _enqueue_telemetry_payload(
    *,
    body: bytes,
    content_type: str,
    user_agent: str | None,
    client_uuid: str,
    dedupe_key: str | None = None,
) -> tuple[bool, str | None]:
    queue = _get_queue_manager()
    if not queue:
        return False, None
    payload = {
        "body_b64": _b64url_encode(body),
        "content_type": content_type or "application/json",
        "user_agent": user_agent or "",
        "client_uuid": client_uuid,
        "received_at": int(time.time()),
    }
    job_id, _status = queue.enqueue(
        topic="telemetry.forward",
        payload=payload,
        dedupe_key=dedupe_key,
    )
    return True, job_id


def _persist_enroll_side_effects(
    *,
    body: bytes,
    email: str,
    client_uuid: str,
    fingerprint: str,
    device_name: str,
    source_ip: str | None,
    user_agent: str | None,
) -> dict[str, str | bool]:
    epoch_ms = int(time.time() * 1000)
    rid = uuid.uuid4().hex
    fname = f"{epoch_ms}-{rid}.json"
    stored: dict[str, str | bool] = {}

    if settings.store_enroll_locally:
        _ensure_dir(settings.enroll_dir)
        path = os.path.join(settings.enroll_dir, fname)
        with open(path, "wb") as f:
            f.write(body)
        stored["local"] = path

    if settings.store_enroll_s3:
        if not settings.s3_bucket:
            raise RuntimeError("S3 bucket not configured (DM_S3_BUCKET).")
        key = f"{settings.s3_prefix_enroll.rstrip('/')}/{fname}"
        s3 = s3_client()
        s3.put_object(
            Bucket=settings.s3_bucket,
            Key=key,
            Body=body,
            ContentType="application/json",
        )
        stored["s3"] = f"s3://{settings.s3_bucket}/{key}"

    encryption_key = fingerprint if fingerprint and fingerprint != "unknown" else "unknown"
    try:
        _upsert_provisioning(
            email=email,
            client_uuid=client_uuid,
            device_name=device_name,
            encryption_key=encryption_key,
        )
    except Exception:
        logger.exception("Failed to upsert provisioning")

    try:
        _log_device_connection(
            action="ENROLL",
            email=email,
            client_uuid=client_uuid,
            encryption_key_fingerprint=fingerprint,
            source_ip=source_ip,
            user_agent=user_agent,
        )
    except Exception:
        logger.exception("Failed to log enroll call")

    return stored


def _enqueue_enroll_payload(
    *,
    body: bytes,
    email: str,
    client_uuid: str,
    fingerprint: str,
    device_name: str,
    source_ip: str | None,
    user_agent: str | None,
    dedupe_key: str | None = None,
) -> tuple[bool, str | None]:
    queue = _get_queue_manager()
    if not queue:
        return False, None
    payload = {
        "body_b64": _b64url_encode(body),
        "email": email,
        "client_uuid": client_uuid,
        "fingerprint": fingerprint,
        "device_name": device_name,
        "source_ip": source_ip or "",
        "user_agent": user_agent or "",
        "received_at": int(time.time()),
    }
    try:
        job_id, _status = queue.enqueue(
            topic="enroll.process",
            payload=payload,
            dedupe_key=dedupe_key,
        )
        return True, job_id
    except Exception:
        logger.exception("Failed to enqueue enroll payload; falling back to sync processing")
        return False, None


def _decode_job_body(encoded: str) -> bytes:
    value = str(encoded or "").strip()
    if not value:
        return b""
    return _b64url_decode(value)


def _jsonb_list(value) -> list:
    """Ramène une colonne JSONB « liste » à une vraie liste Python.

    psycopg2 renvoie normalement du JSONB déjà décodé, mais la valeur peut
    arriver en chaîne selon le chemin (curseur brut, donnée écrite à la main).
    Une chaîne non décodable est enveloppée plutôt que perdue, et n'interrompt
    surtout pas la requête : ces champs sont de l'affichage, pas du contrat.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return [value] if value else []
    return list(value) if isinstance(value, list) else ([] if value is None else [value])


def _otlp_attr_value(value: dict | None):
    """Read an OTLP/JSON AnyValue, keeping its type.

    The plugin now encodes attributes with OTLP types (intValue serialized as a
    string per the OTLP/JSON spec, boolValue, doubleValue). Reading only
    stringValue silently dropped every counter/flag from the admin device
    activity view, while Tempo received them intact.

    Les SIX variantes d'AnyValue sont traitées : n'en couvrir qu'une partie
    reproduirait le défaut corrigé — une valeur qui disparaît sans bruit. Un
    type hors spécification est journalisé plutôt qu'avalé.
    """
    if not isinstance(value, dict):
        return ""
    if "stringValue" in value:
        return value.get("stringValue", "")
    if "intValue" in value:
        try:
            return int(value["intValue"])
        except (TypeError, ValueError):
            return str(value.get("intValue", ""))
    if "boolValue" in value:
        return bool(value["boolValue"])
    if "doubleValue" in value:
        try:
            return float(value["doubleValue"])
        except (TypeError, ValueError):
            return str(value.get("doubleValue", ""))
    if "arrayValue" in value:
        values = (value.get("arrayValue") or {}).get("values") or []
        return [_otlp_attr_value(v) for v in values]
    if "kvlistValue" in value:
        values = (value.get("kvlistValue") or {}).get("values") or []
        return {kv.get("key", ""): _otlp_attr_value(kv.get("value"))
                for kv in values if isinstance(kv, dict)}
    if "bytesValue" in value:
        # Déjà en base64 dans OTLP/JSON : on le garde tel quel, la colonne est
        # du JSONB et n'accepte pas d'octets bruts.
        return str(value.get("bytesValue") or "")
    if value:
        logger.warning("telemetry: type d'AnyValue OTLP inconnu, attribut ignoré: %s",
                       ",".join(sorted(value.keys()))[:120])
    return ""


# Rétention de device_telemetry_events : purge opportuniste à l'écriture,
# au plus toutes les 6 h par pod (patron PURGE_AFTER_DAYS de app/llm/traffic.py).
_TELEMETRY_PURGE_EVERY_SECONDS = 6 * 3600
_telemetry_last_purge = 0.0


def _maybe_purge_telemetry_events(cur) -> None:
    global _telemetry_last_purge
    now = time.time()
    if now - _telemetry_last_purge < _TELEMETRY_PURGE_EVERY_SECONDS:
        return
    _telemetry_last_purge = now
    try:
        days = max(1, int(settings.telemetry_retention_days or 30))
        cur.execute(
            "DELETE FROM device_telemetry_events WHERE created_at < now() - (%s || ' days')::interval",
            (str(days),),
        )
    except Exception:
        logger.debug("telemetry retention purge failed", exc_info=True)


def _persist_telemetry_spans(body: bytes, client_uuid: str) -> None:
    """Parse OTLP JSON payload and insert spans into device_telemetry_events."""
    dsn = _db_url_bootstrap() or _db_url()
    if not dsn or psycopg2 is None:
        return
    try:
        otlp = json.loads(body)
    except Exception:
        return
    rows: list[tuple] = []
    for rs in otlp.get("resourceSpans", []):
        res_attrs = {a["key"]: _otlp_attr_value(a.get("value")) for a in rs.get("resource", {}).get("attributes", [])}
        for ss in rs.get("scopeSpans", []):
            for span in ss.get("spans", []):
                name = span.get("name", "")
                if not name:
                    continue
                span_attrs = {a["key"]: _otlp_attr_value(a.get("value")) for a in span.get("attributes", [])}
                email = span_attrs.get("user.email") or res_attrs.get("user.email") or ""
                plugin_version = span_attrs.get("extension.version") or res_attrs.get("service.version") or ""
                start_ns = int(span.get("startTimeUnixNano", 0))
                span_ts = datetime.fromtimestamp(start_ns / 1e9, tz=UTC) if start_ns else None
                rows.append((client_uuid, email, name, span_ts, json.dumps(span_attrs), plugin_version))
    if not rows:
        return
    try:
        conn = psycopg2.connect(dsn)
        try:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO device_telemetry_events (client_uuid, email, span_name, span_ts, attributes, plugin_version) VALUES (%s, %s, %s, %s, %s::jsonb, %s)",
                    rows,
                )
                _maybe_purge_telemetry_events(cur)
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.exception("Failed to persist telemetry spans to DB")


def _process_queue_job(job: QueueJob) -> None:
    if job.topic == "telemetry.forward":
        payload = job.payload if isinstance(job.payload, dict) else {}
        body = _decode_job_body(str(payload.get("body_b64") or ""))
        content_type = str(payload.get("content_type") or "application/json")
        user_agent = str(payload.get("user_agent") or "").strip() or None
        client_uuid = str(payload.get("client_uuid") or "").strip()
        # Persistance locale D'ABORD, découplée de l'amont : un collecteur OTLP
        # en panne ne doit plus priver le DM de ses propres événements (export
        # parc, activité device). Idempotence : au premier passage seulement
        # (attempts=1 au claim) — un retry après échec du forward ne réinsère
        # pas les mêmes spans.
        if int(job.attempts or 1) <= 1:
            _persist_telemetry_spans(body, client_uuid)
        response = _forward_telemetry_to_upstream(
            body,
            content_type=content_type,
            user_agent=user_agent,
        )
        status = int(getattr(response, "status_code", 500) or 500)
        if status < 200 or status >= 300:
            # L'échec du forward reste une erreur de job (retry/backoff), mais
            # APRÈS la persistance locale.
            raise RuntimeError(f"telemetry upstream returned status={status}")
        return
    if job.topic == "enroll.process":
        payload = job.payload if isinstance(job.payload, dict) else {}
        body = _decode_job_body(str(payload.get("body_b64") or ""))
        email = str(payload.get("email") or "").strip()
        client_uuid = str(payload.get("client_uuid") or "").strip()
        fingerprint = str(payload.get("fingerprint") or "unknown").strip() or "unknown"
        device_name = str(payload.get("device_name") or "").strip()
        source_ip = str(payload.get("source_ip") or "").strip() or None
        user_agent = str(payload.get("user_agent") or "").strip() or None
        if not email or not client_uuid or not device_name:
            raise RuntimeError("invalid enroll.process payload")
        _persist_enroll_side_effects(
            body=body,
            email=email,
            client_uuid=client_uuid,
            fingerprint=fingerprint,
            device_name=device_name,
            source_ip=source_ip,
            user_agent=user_agent,
        )
        return
    raise RuntimeError(f"unknown queue topic '{job.topic}'")


def _touch_worker_heartbeat() -> None:
    """Write the current timestamp to the worker heartbeat file (liveness probe)."""
    # nosec B108 — chemin /tmp en dur : le défaut est surchargeable par
    # DM_WORKER_HEARTBEAT_FILE, et /tmp est propre au conteneur du worker (pas
    # de répertoire partagé, donc pas de course ni de lien symbolique posé par
    # un tiers). Le fichier ne contient qu'un horodatage lu par la sonde de
    # liveness. Convention du dépôt (cf. [tool.bandit] de pyproject.toml) :
    # « vrai correctif ou # nosec inline justifié ».
    path = os.getenv("DM_WORKER_HEARTBEAT_FILE", "/tmp/dm-worker-heartbeat")  # nosec B108
    try:
        with open(path, "w") as f:
            f.write(str(time.time()))
    except OSError as exc:
        logger.warning("Queue worker heartbeat write failed (path=%s): %s", path, exc)


def _run_queue_worker_loop(stop_event: threading.Event | None = None, once: bool = False) -> None:
    queue = _get_queue_manager()
    if not queue:
        logger.warning("Queue worker started but queue is disabled/unavailable.")
        return
    worker_id = _queue_worker_id("worker")
    stop = stop_event or threading.Event()
    poll_interval = max(0.1, float(settings.queue_poll_interval_seconds))
    batch_size = max(1, int(settings.queue_batch_size))
    logger.info("Queue worker loop started: worker_id=%s batch_size=%s", worker_id, batch_size)

    while not stop.is_set():
        _touch_worker_heartbeat()
        jobs = queue.claim_jobs(worker_id=worker_id, limit=batch_size)
        if not jobs:
            if once:
                return
            stop.wait(poll_interval)
            continue

        for job in jobs:
            if stop.is_set():
                break
            try:
                _process_queue_job(job)
                queue.ack(job_id=job.id, worker_id=worker_id)
            except Exception as exc:
                error_text = str(exc or "job processing failed")
                if int(job.attempts) >= int(job.max_attempts):
                    queue.move_to_dead_letter(job=job, worker_id=worker_id, error_text=error_text)
                else:
                    queue.retry(
                        job_id=job.id,
                        worker_id=worker_id,
                        attempts=job.attempts,
                        error_text=error_text,
                    )
                logger.warning(
                    "Queue job failed: worker_id=%s topic=%s job_id=%s attempts=%s/%s error=%s",
                    worker_id,
                    job.topic,
                    job.id,
                    job.attempts,
                    job.max_attempts,
                    error_text,
                )
            _touch_worker_heartbeat()


def _s3_connectivity_check_worker() -> None:
    s3_required = settings.store_enroll_s3 or settings.binaries_mode in ("presign", "proxy")
    if not s3_required:
        logger.info("S3 startup check skipped: S3 is not required by current settings.")
        return
    if not settings.s3_bucket:
        logger.warning("S3 startup check skipped: DM_S3_BUCKET is not set.")
        return

    logger.info("S3 startup check: testing connectivity to bucket '%s'...", settings.s3_bucket)
    try:
        endpoint_url = settings.s3_endpoint_url or None
        region = settings.aws_region or os.getenv("AWS_REGION") or None
        s3 = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            region_name=region,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "virtual"},
                connect_timeout=2,
                read_timeout=3,
                retries={"max_attempts": 1},
            ),
        )
        s3.head_bucket(Bucket=settings.s3_bucket)
        logger.info("S3 startup check: connectivity OK for bucket '%s'.", settings.s3_bucket)
    except Exception as exc:
        logger.warning("S3 startup check failed (non-blocking): %r", exc)


def _start_s3_connectivity_check_non_blocking() -> None:
    threading.Thread(target=_s3_connectivity_check_worker, daemon=True).start()


@app.get("/healthz")
def healthz():
    errors: list[str] = []
    checks: dict[str, dict[str, str]] = {}

    if settings.store_enroll_locally:
        try:
            _ensure_dir(settings.enroll_dir)
            test_path = os.path.join(settings.enroll_dir, ".write_test")
            with open(test_path, "wb") as f:
                f.write(b"ok")
            os.remove(test_path)
            checks["local_storage"] = {"status": "ok"}
        except Exception as e:
            errors.append(f"Local enroll_dir not writable: {e!r}")
            checks["local_storage"] = {"status": "error", "detail": str(e)}
    else:
        checks["local_storage"] = {"status": "skipped"}

    s3_required = settings.store_enroll_s3 or settings.binaries_mode in ("presign", "proxy")
    if s3_required and not settings.s3_bucket:
        errors.append("S3 bucket is not configured (DM_S3_BUCKET missing).")
        checks["s3"] = {"status": "error", "detail": "bucket missing"}
    elif s3_required and settings.s3_bucket:
        try:
            s3 = s3_client()
            s3.head_bucket(Bucket=settings.s3_bucket)
            checks["s3"] = {"status": "ok"}
        except Exception as e:
            errors.append(f"S3 not reachable or unauthorized: {e!r}")
            checks["s3"] = {"status": "error", "detail": str(e)}
    else:
        checks["s3"] = {"status": "skipped"}

    db_url = _db_url_bootstrap() or _db_url()
    if not db_url:
        errors.append("Database URL is not configured.")
        checks["db"] = {"status": "error", "detail": "DATABASE_URL missing"}
    elif psycopg2 is None:
        errors.append("psycopg2 is not installed; cannot verify DB connection.")
        checks["db"] = {"status": "error", "detail": "psycopg2 missing"}
    else:
        try:
            conn = psycopg2.connect(db_url, connect_timeout=3)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1;")
                checks["db"] = {"status": "ok"}
            finally:
                conn.close()
        except Exception as e:
            errors.append(f"DB not reachable or unauthorized: {e!r}")
            checks["db"] = {"status": "error", "detail": str(e)}

    if errors:
        return JSONResponse(
            status_code=200,
            media_type="application/problem+json",
            content={
                "type": "https://example.com/problems/dependency-check",
                "title": "Dependency check failed",
                "status": 200,
                "detail": "One or more dependencies are not healthy.",
                "checks": checks,
                "errors": errors,
            },
        )

    return JSONResponse(
        status_code=200,
        media_type="application/problem+json",
        content={
            "type": "https://example.com/problems/dependency-check",
            "title": "OK",
            "status": 200,
            "detail": "All dependencies are healthy.",
            "checks": checks,
        },
    )


@app.get("/livez")
def livez():
    """Lightweight liveness endpoint (no external dependency checks)."""
    return JSONResponse(
        status_code=200,
        media_type="application/problem+json",
        content={
            "type": "https://example.com/problems/liveness",
            "title": "OK",
            "status": 200,
            "detail": "Process is alive.",
        },
    )


@app.get("/readyz")
def readyz():
    """Readiness: 503 until the runtime config has been loaded at least once, so
    a cold-started pod that cannot read its config is kept out of the Service."""
    if runtime_config.should_gate_requests():
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": "3"},
            content={"status": "starting", "ready": False, "detail": "config not loaded"},
        )
    return JSONResponse(
        status_code=200,
        content={"status": "ok", "ready": True, "generation": runtime_config.applied_generation()},
    )


@app.get("/internal/config/state")
def internal_config_state(request: Request):
    """Cluster-internal: report this pod's config generation + live health.

    Guarded by a service token (constant-time compare with DM_QUEUE_ADMIN_TOKEN).
    Returns no config values — only propagation/health state. Used by the admin
    'verify' button to actively probe each pod.
    """
    expected = os.getenv("DM_QUEUE_ADMIN_TOKEN", "")
    provided = request.headers.get("X-Internal-Token", "")
    if not expected or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="unauthorized")
    ident = runtime_config._pod_identity(str(settings.runtime_mode or "api"))
    return JSONResponse({
        "pod_name": ident["pod_name"],
        "node_name": ident["node_name"],
        "runtime_mode": ident["runtime_mode"],
        "applied_generation": runtime_config.applied_generation(),
        "app_version": ident["app_version"],
        "ready": runtime_config.is_config_ready(),
        "health": _health.read_health(),
    })


@app.get("/ops/queue/health")
def queue_health(request: Request):
    _queue_admin_guard(request)
    queue = _get_queue_manager()
    if not settings.queue_enabled:
        return JSONResponse(status_code=200, content={"ok": True, "queue": {"enabled": False, "status": "disabled"}})
    if not queue:
        return JSONResponse(status_code=503, content={"ok": False, "queue": {"enabled": True, "status": "unavailable"}})
    stats = queue.stats()
    healthy = int(stats.get("stale_processing", 0)) == 0
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={
            "ok": healthy,
            "queue": {
                "enabled": True,
                "status": "ok" if healthy else "degraded",
                "stats": stats,
            },
        },
    )


@app.get("/ops/queue/stats")
def queue_stats(request: Request):
    _queue_admin_guard(request)
    queue = _get_queue_manager()
    if not settings.queue_enabled:
        return JSONResponse(status_code=200, content={"ok": True, "queue": {"enabled": False, "stats": {}}})
    if not queue:
        return JSONResponse(status_code=503, content={"ok": False, "error": "queue is unavailable"})
    return JSONResponse(status_code=200, content={"ok": True, "queue": {"enabled": True, "stats": queue.stats()}})


@app.get("/metrics")
def metrics():
    if not bool(settings.metrics_enabled):
        raise HTTPException(status_code=404, detail="Metrics endpoint is disabled.")

    queue_enabled = bool(settings.queue_enabled)
    queue_available = 0
    scrape_ok = 1
    stats: dict[str, int] = {
        "pending": 0,
        "processing": 0,
        "done": 0,
        "dead": 0,
        "total": 0,
        "oldest_pending_age_seconds": 0,
        "stale_processing": 0,
    }

    if queue_enabled:
        queue = _get_queue_manager()
        if queue:
            queue_available = 1
            try:
                raw_stats = queue.stats()
                stats = {
                    "pending": int(raw_stats.get("pending", 0) or 0),
                    "processing": int(raw_stats.get("processing", 0) or 0),
                    "done": int(raw_stats.get("done", 0) or 0),
                    "dead": int(raw_stats.get("dead", 0) or 0),
                    "total": int(raw_stats.get("total", 0) or 0),
                    "oldest_pending_age_seconds": int(raw_stats.get("oldest_pending_age_seconds", 0) or 0),
                    "stale_processing": int(raw_stats.get("stale_processing", 0) or 0),
                }
            except Exception:
                queue_available = 0
                scrape_ok = 0
                logger.exception("Failed to read queue stats for /metrics")
        else:
            scrape_ok = 0

    mode = str(settings.runtime_mode or "api").strip().lower()
    worker_active = 1 if mode in ("worker", "all") else 0
    lines = [
        "# HELP dm_metrics_scrape_success 1 if the metrics collection succeeded.",
        "# TYPE dm_metrics_scrape_success gauge",
        f"dm_metrics_scrape_success {scrape_ok}",
        "# HELP dm_queue_enabled 1 if Postgres queue is enabled.",
        "# TYPE dm_queue_enabled gauge",
        f"dm_queue_enabled {1 if queue_enabled else 0}",
        "# HELP dm_queue_available 1 if queue backend is reachable.",
        "# TYPE dm_queue_available gauge",
        f"dm_queue_available {queue_available}",
        "# HELP dm_queue_pending_jobs Number of pending jobs.",
        "# TYPE dm_queue_pending_jobs gauge",
        f"dm_queue_pending_jobs {stats['pending']}",
        "# HELP dm_queue_processing_jobs Number of processing jobs.",
        "# TYPE dm_queue_processing_jobs gauge",
        f"dm_queue_processing_jobs {stats['processing']}",
        "# HELP dm_queue_done_jobs Number of completed jobs.",
        "# TYPE dm_queue_done_jobs counter",
        f"dm_queue_done_jobs {stats['done']}",
        "# HELP dm_queue_dead_jobs Number of dead jobs.",
        "# TYPE dm_queue_dead_jobs gauge",
        f"dm_queue_dead_jobs {stats['dead']}",
        "# HELP dm_queue_total_jobs Total jobs tracked in queue table.",
        "# TYPE dm_queue_total_jobs gauge",
        f"dm_queue_total_jobs {stats['total']}",
        "# HELP dm_queue_oldest_pending_age_seconds Age in seconds of the oldest pending job.",
        "# TYPE dm_queue_oldest_pending_age_seconds gauge",
        f"dm_queue_oldest_pending_age_seconds {stats['oldest_pending_age_seconds']}",
        "# HELP dm_queue_stale_processing_jobs Number of stale processing jobs beyond lock TTL.",
        "# TYPE dm_queue_stale_processing_jobs gauge",
        f"dm_queue_stale_processing_jobs {stats['stale_processing']}",
        "# HELP dm_runtime_worker_active 1 if current process can execute queue jobs.",
        "# TYPE dm_runtime_worker_active gauge",
        f'dm_runtime_worker_active{{mode="{mode}"}} {worker_active}',
    ]

    # Métriques du proxy LLM (registry prometheus_client dédié) : latence
    # p50/p95/p99 via histogramme, RPS, erreurs, requêtes actives, quota.
    try:
        from .llm import metrics as _llm_metrics

        llm_text = _llm_metrics.render().strip()
        if llm_text:
            lines.append(llm_text)
    except Exception:
        logger.debug("llm metrics render failed", exc_info=True)

    # Aiguillage (issue #272) : pages, accusés, échecs sur 24 h (calculés en base).
    try:
        from . import aiguillage as _aiguillage

        aiguillage_text = _aiguillage.render().strip()
        if aiguillage_text:
            lines.append(aiguillage_text)
    except Exception:
        logger.debug("aiguillage metrics render failed", exc_info=True)

    return Response(
        content="\n".join(lines) + "\n",
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )



@app.get("/config/config.json")
def get_config(request: Request, profile: str | None = None, device: str | None = None):
    """Return remote-config JSON (EnrichedConfigResponse v2).

    The response is loaded from a static template file under `config/` and supports
    placeholder substitution with environment variables using the syntax: ${{VARNAME}}.

    Profile selection:
    - Request: /config/config.json?profile=dev|prod
    - Default: DM_CONFIG_PROFILE (defaults to "prod")
    """
    prof = (profile or os.getenv("DM_CONFIG_PROFILE", "prod")).strip().lower()
    if not prof or len(prof) > 50:
        return JSONResponse(status_code=400, content={"ok": False, "error": "profile must be 'dev' or 'prod' or 'int' "})
    dev = (device or "").strip().lower()

    # ── P2: Check config cache ──
    # Skip cache when enrichment headers are present (update directive is device-specific)
    _has_enrichment = bool(
        request.headers.get("X-Plugin-Version", "").strip()
        or request.headers.get("X-Client-UUID", "").strip()
        or request.headers.get("X-User-Email", "").strip()
    )
    # Bypass aussi sur présence de credentials relay : la réponse contient alors
    # des valeurs PAR CLIENT (llmToken signé, secrets révélés) qui ne doivent
    # jamais alimenter ni sortir du cache partagé.
    _has_relay_creds = bool(
        (request.headers.get("X-Relay-Client") or request.headers.get("X-Client-Id") or "").strip()
    )
    _cacheable = not (_has_enrichment or _has_relay_creds)
    cache_key = f"{dev or '_'}:{prof}"
    if _cacheable:
        cached = _config_cache_get(cache_key)
        if cached is not None:
            return JSONResponse(cached, headers={"Cache-Control": "public, max-age=60", "X-Cache": "HIT"})

    device_name = dev
    device_type = dev
    plugin_id = None
    resolved_via = "unknown"

    # ── STEPS 1+2: Resolve device + load template (single pooled connection) ──
    pool_ctx = _pooled_conn()
    if dev and pool_ctx is not None:
        try:
            with pool_ctx as pconn:
                with pconn.cursor() as rcur:
                    device_name, device_type, plugin_id, resolved_via = _resolve_device(dev, rcur)
                    if not device_name:
                        return JSONResponse(status_code=400, content={"ok": False, "error": "device inconnu"})
                    if resolved_via == "alias" and plugin_id:
                        client_uuid_hdr = request.headers.get("X-Client-UUID", "")
                        _log_alias_access(rcur, alias=dev, slug=device_name,
                                          plugin_id=plugin_id, client_uuid=client_uuid_hdr,
                                          source_ip=request.client.host if request.client else None)
                    # Step 2: load template in same connection
                    try:
                        cfg = _load_config_template(prof, device=device_type or None, device_name=device_name or None, cur=rcur)
                    except FileNotFoundError as e:
                        return JSONResponse(status_code=500, content={"ok": False, "error": str(e)})
        except Exception:
            if dev in _DEVICE_TYPE_FALLBACK:
                device_name, device_type, plugin_id, resolved_via = dev, dev, None, "fallback"
                try:
                    cfg = _load_config_template(prof, device=device_type, device_name=device_name)
                except FileNotFoundError as e:
                    return JSONResponse(status_code=500, content={"ok": False, "error": str(e)})
            else:
                return JSONResponse(status_code=400, content={"ok": False, "error": "device inconnu"})
    elif dev:
        # No pool — raw connect fallback
        db_url = _db_url_bootstrap() or _db_url()
        if psycopg2 is not None and db_url:
            try:
                resolve_conn = psycopg2.connect(db_url)
                resolve_conn.autocommit = True
                with resolve_conn.cursor() as rcur:
                    device_name, device_type, plugin_id, resolved_via = _resolve_device(dev, rcur)
                    if not device_name:
                        resolve_conn.close()
                        return JSONResponse(status_code=400, content={"ok": False, "error": "device inconnu"})
                    if resolved_via == "alias" and plugin_id:
                        client_uuid_hdr = request.headers.get("X-Client-UUID", "")
                        _log_alias_access(rcur, alias=dev, slug=device_name,
                                          plugin_id=plugin_id, client_uuid=client_uuid_hdr,
                                          source_ip=request.client.host if request.client else None)
                    try:
                        cfg = _load_config_template(prof, device=device_type or None, device_name=device_name or None, cur=rcur)
                    except FileNotFoundError as e:
                        resolve_conn.close()
                        return JSONResponse(status_code=500, content={"ok": False, "error": str(e)})
                resolve_conn.close()
            except Exception:
                if dev in _DEVICE_TYPE_FALLBACK:
                    device_name, device_type, plugin_id, resolved_via = dev, dev, None, "fallback"
                else:
                    return JSONResponse(status_code=400, content={"ok": False, "error": "device inconnu"})
                try:
                    cfg = _load_config_template(prof, device=device_type or None, device_name=device_name or None)
                except FileNotFoundError as e:
                    return JSONResponse(status_code=500, content={"ok": False, "error": str(e)})
        else:
            try:
                cfg = _load_config_template(prof, device=device_type or None, device_name=device_name or None)
            except FileNotFoundError as e:
                return JSONResponse(status_code=500, content={"ok": False, "error": str(e)})
    else:
        try:
            cfg = _load_config_template(prof, device=device_type or None, device_name=device_name or None)
        except FileNotFoundError as e:
            return JSONResponse(status_code=500, content={"ok": False, "error": str(e)})

    # ── STEP 3: Substitution + DM overrides ──
    cfg = _substitute_env(cfg)
    cfg = _apply_overrides(cfg, profile=prof, device=device_type or None,
                           client_uuid=request.headers.get("X-Client-UUID", "").strip())

    # ── STEPS 4+5: Catalog overrides + access control (pooled connection) ──
    if plugin_id and psycopg2 is not None:
        cat_ctx = _pooled_conn()
        if cat_ctx is not None:
            try:
                with cat_ctx as cconn:
                    with cconn.cursor() as ccur:
                        cfg = _apply_catalog_overrides(cfg, plugin_id=plugin_id, profile=prof, cur=ccur)
                        try:
                            ccur.execute("SELECT id, access_mode, required_group FROM plugins WHERE id = %s", (plugin_id,))
                            plugin_row = None
                            row = ccur.fetchone()
                            if row:
                                plugin_row = {"id": row[0], "access_mode": row[1], "required_group": row[2]}
                            if not _check_plugin_access(plugin_row, request, ccur):
                                return JSONResponse({
                                    "meta": {"schema_version": 2, "access_denied": True},
                                    "config": {
                                        "device_name": device_name,
                                        "access_mode": plugin_row.get("access_mode") if plugin_row else "open",
                                        "message": "Acces restreint. Contactez votre administrateur.",
                                    }
                                })
                        except Exception:
                            pass
            except Exception:
                pass
        else:
            db_url = _db_url_bootstrap() or _db_url()
            if db_url:
                try:
                    cat_conn = psycopg2.connect(db_url)
                    cat_conn.autocommit = True
                    with cat_conn.cursor() as ccur:
                        cfg = _apply_catalog_overrides(cfg, plugin_id=plugin_id, profile=prof, cur=ccur)
                        try:
                            ccur.execute("SELECT id, access_mode, required_group FROM plugins WHERE id = %s", (plugin_id,))
                            plugin_row = None
                            row = ccur.fetchone()
                            if row:
                                plugin_row = {"id": row[0], "access_mode": row[1], "required_group": row[2]}
                            if not _check_plugin_access(plugin_row, request, ccur):
                                cat_conn.close()
                                return JSONResponse({
                                    "meta": {"schema_version": 2, "access_denied": True},
                                    "config": {
                                        "device_name": device_name,
                                        "access_mode": plugin_row.get("access_mode") if plugin_row else "open",
                                        "message": "Acces restreint. Contactez votre administrateur.",
                                    }
                                })
                        except Exception:
                            pass
                    cat_conn.close()
                except Exception:
                    pass

    # ── STEP 6: Inject real device_name + config_path ──
    config_obj = cfg.get("config")
    if isinstance(config_obj, dict) and device_name:
        config_obj["device_name"] = device_name
        config_obj["config_path"] = f"/config/{device_name}/config.json"

    # ── Relay auth + scrub secrets ──
    relay_ok, relay_meta = _relay_auth_from_request(request, target="config")
    if settings.relay_require_key_for_secrets and not relay_ok:
        cfg = _scrub_secret_values(cfg)

    # ── Proxy LLM : override llmEndpoint (APRÈS catalog overrides + scrub :
    # priorité garantie, et le llmToken par client posé ici n'est pas re-scrubé
    # ni mis en cache — cf. bypass _has_relay_creds plus haut). ──
    cfg = _apply_llm_proxy_overrides(
        cfg,
        relay_ok=bool(relay_ok),
        relay_meta=relay_meta if relay_ok and isinstance(relay_meta, dict) else None,
    )
    cfg = _apply_tools_relay_overrides(cfg)

    # 3) keep top-level enable switch from service settings if you still want a global kill-switch
    cfg["enabled"] = bool(settings.config_enabled)

    try:
        _log_device_connection(
            action="CONFIG_GET",
            email="system@local",
            client_uuid="00000000-0000-0000-0000-000000000000",
            encryption_key_fingerprint="none",
            source_ip=None,
            user_agent=None,
        )
    except Exception:
        logger.exception("Failed to log config call")

    # ---- Step 1: Parse new enrichment headers (all optional)
    plugin_version = request.headers.get("X-Plugin-Version", "").strip()
    platform_type = request.headers.get("X-Platform-Type", dev).strip().lower()
    platform_version = request.headers.get("X-Platform-Version", "").strip()
    manifest_version_str = request.headers.get("X-Manifest-Version", "").strip()
    manifest_version: int | None = int(manifest_version_str) if manifest_version_str.isdigit() else None
    client_uuid = request.headers.get("X-Client-UUID", "").strip()
    # Adresse vérifiée à l'enrôlement d'abord, en-tête en repli (issue #54) : elle
    # décide des cohortes, donc des campagnes, des flags et des communications.
    email, _email_verified = _caller_email(request, bool(relay_ok), relay_meta)

    # ---- Step 2: Infer platform_variant
    platform_variant = _infer_platform_variant(platform_type, platform_version, manifest_version)

    # ---- Steps 3-9: DB-backed enrichment (pooled connection, degrade gracefully)
    update_directive: dict | None = None
    flags: dict = {}
    forced_flags: dict = {}
    communications: list = []

    enrich_ctx = _pooled_conn()
    if enrich_ctx is not None:
        try:
            with enrich_ctx as econn:
                with econn.cursor() as cur:
                    _upsert_plugin_installation(
                        cur, plugin_id=plugin_id, client_uuid=client_uuid,
                        email=email, version=plugin_version,
                    )
                    device_cohort_ids = _resolve_device_cohorts(
                        cur, email=email, client_uuid=client_uuid
                    )
                    flags = _resolve_feature_flags(
                        cur,
                        device_cohort_ids=device_cohort_ids,
                        plugin_version=plugin_version,
                        plugin_slug=device_name or "",
                    )
                    forced_flags = _resolve_forced_flags(
                        cur,
                        plugin_version=plugin_version,
                        plugin_slug=device_name or "",
                    )
                    communications = _resolve_communications(
                        cur,
                        plugin_slug=device_name or "",
                        client_uuid=client_uuid,
                        device_cohort_ids=device_cohort_ids,
                        plugin_version=plugin_version,
                    )
                    campaign = _resolve_active_campaign(
                        cur,
                        device_cohort_ids=device_cohort_ids,
                        device_type=device_type or "misc",
                        platform_version=platform_version,
                        plugin_id=plugin_id,
                    )
                    update_directive = _build_update_directive(
                        plugin_version=plugin_version,
                        campaign=campaign,
                        client_uuid=client_uuid,
                        device_name=device_name or "",
                    )
                    if update_directive is not None and campaign and client_uuid:
                        try:
                            _upsert_campaign_device_status(
                                cur,
                                campaign_id=campaign["campaign_id"],
                                client_uuid=client_uuid,
                                email=email,
                                version_before=plugin_version,
                            )
                        except Exception:
                            logger.debug("campaign_device_status upsert skipped (table may not exist)")
        except Exception:
            _log_config_fallback("config enrichment failed: update directive, cohort flags and "
                                 "communications are left out of this response")
            update_directive = None
            flags = {}
            communications = []
    elif psycopg2 is not None:
        # Fallback: raw connection if pool unavailable
        db_url = _db_url_bootstrap() or _db_url()
        if db_url:
            try:
                conn = psycopg2.connect(db_url)
                conn.autocommit = True
                try:
                    with conn.cursor() as cur:
                        _upsert_plugin_installation(
                            cur, plugin_id=plugin_id, client_uuid=client_uuid,
                            email=email, version=plugin_version,
                        )
                        device_cohort_ids = _resolve_device_cohorts(
                            cur, email=email, client_uuid=client_uuid
                        )
                        flags = _resolve_feature_flags(
                            cur,
                            device_cohort_ids=device_cohort_ids,
                            plugin_version=plugin_version,
                            plugin_slug=device_name or "",
                        )
                        forced_flags = _resolve_forced_flags(
                            cur,
                            plugin_version=plugin_version,
                            plugin_slug=device_name or "",
                        )
                        communications = _resolve_communications(
                            cur,
                            plugin_slug=device_name or "",
                            client_uuid=client_uuid,
                            device_cohort_ids=device_cohort_ids,
                            plugin_version=plugin_version,
                        )
                        campaign = _resolve_active_campaign(
                            cur,
                            device_cohort_ids=device_cohort_ids,
                            device_type=device_type or "misc",
                            platform_version=platform_version,
                            plugin_id=plugin_id,
                        )
                        update_directive = _build_update_directive(
                            plugin_version=plugin_version,
                            campaign=campaign,
                            client_uuid=client_uuid,
                            device_name=device_name or "",
                        )
                        if update_directive is not None and campaign and client_uuid:
                            try:
                                _upsert_campaign_device_status(
                                    cur,
                                    campaign_id=campaign["campaign_id"],
                                    client_uuid=client_uuid,
                                    email=email,
                                    version_before=plugin_version,
                                )
                            except Exception:
                                logger.debug("campaign_device_status upsert skipped (table may not exist)")
                finally:
                    conn.close()
            except Exception:
                _log_config_fallback("config enrichment failed: update directive, flags and "
                                     "communications are left out of this response")
                update_directive = None
                flags = {}
                forced_flags = {}
                communications = []

    # ---- Step 10: Build final EnrichedConfigResponse
    inner_config = cfg.get("config") if isinstance(cfg.get("config"), dict) else cfg

    # `features` = objet RÉSOLU côté serveur, par précédence croissante :
    #   1. défauts du template (deep-mergés par profil)
    #   2. ⊕ flags FORCÉS par le catalogue (feature_flags.default_value tri-état :
    #      true=forcé ON, false=forcé OFF ; NULL=transparent → absent). L'admin
    #      active/désactive une feature sans éditer le template.
    #   3. ⊕ overrides cohorte (gated min_plugin_version, false gagne) — le plus
    #      spécifique l'emporte.
    # Le plugin REMPLACE EN BLOC (pref featureTogglesOverride) — un flag retiré
    # ici disparaît chez le client à la réponse suivante.
    template_toggles = inner_config.get("featureToggles") if isinstance(inner_config, dict) else None
    features_resolved: dict = dict(template_toggles) if isinstance(template_toggles, dict) else {}
    features_resolved.update(forced_flags)
    features_resolved.update(flags)

    response_body = {
        "meta": {
            "schema_version": 2,
            "generated_at": datetime.now(UTC).isoformat(),
            "device_type": device_type or "misc",
            "device_name": device_name or dev or "misc",
            "platform_variant": platform_variant,
            "client_uuid": client_uuid,
            "profile": prof,
        },
        "config": inner_config,
        "update": update_directive,
        "features": features_resolved,
        "communications": communications,
    }

    # P2: Cache the response only for generic requests (no enrichment headers,
    # no relay credentials — the latter carry per-client tokens/secrets).
    if _cacheable:
        _config_cache_set(cache_key, response_body)

    return JSONResponse(response_body, headers={
        "Cache-Control": "public, max-age=60" if _cacheable else "no-store",
        "X-Cache": "MISS",
    })


@app.get("/config/{device}/config.json")
def get_device_config(request: Request, device: str, profile: str | None = None):
    return get_config(request=request, profile=profile, device=device)


@app.post("/config/cache/clear")
def clear_config_cache(request: Request):
    """Flush the config response cache. Call after a deploy or config change.

    Accepts an optional JSON body: {"device": "slug", "profile": "int"}
    to clear only a specific entry, or no body to flush everything.
    """
    _config_cache_clear()
    return JSONResponse({"ok": True, "message": "Config cache cleared"})


@app.get("/telemetry/token")
def get_telemetry_token(request: Request, profile: str | None = None, device: str | None = None):
    prof = (profile or os.getenv("DM_CONFIG_PROFILE", "prod")).strip().lower()
    dev = (device or "").strip().lower()
    req_client_uuid = request.headers.get("X-Client-UUID", "").strip()

    if not settings.telemetry_enabled:
        return JSONResponse(
            status_code=200,
            content={
                "telemetryEnabled": False,
                "telemetryAuthorizationType": settings.telemetry_authorization_type,
                "telemetryKey": "",
            },
        )
    token, exp = _mint_telemetry_token(device=dev or None, profile=prof,
                                       client_uuid=req_client_uuid)
    if settings.telemetry_require_token and not token:
        raise HTTPException(status_code=503, detail="Telemetry signing key is not configured.")
    return JSONResponse(
        status_code=200,
        content={
            "telemetryEnabled": True,
            "telemetryEndpoint": _resolve_public_telemetry_endpoint(),
            "telemetryAuthorizationType": settings.telemetry_authorization_type,
            "telemetryKey": token,
            "telemetryKeyExpiresAt": exp,
            "telemetryKeyTtlSeconds": int(settings.telemetry_token_ttl_seconds),
        },
        headers={"Cache-Control": "no-store"},
    )



@app.get("/relay/authorize")
def relay_authorize(request: Request, target: str | None = None):
    target_name = (target or request.headers.get("x-relay-target") or "").strip().lower()
    ok, info = _relay_auth_from_request(
        request,
        target=target_name,
        require_proxy_token=True,
    )
    if not ok:
        return JSONResponse(status_code=403, content={"ok": False, "error": str(info)})
    meta = info if isinstance(info, dict) else {}
    return JSONResponse(
        status_code=200,
        content={
            "ok": True,
            "target": target_name,
            "client_uuid": meta.get("client_uuid", ""),
            "email": meta.get("email", ""),
            "expires_at": meta.get("expires_at", 0),
        },
    )


@app.get("/relay/introspect")
def relay_introspect(request: Request, target: str | None = None):
    target_name = (target or request.headers.get("x-relay-target") or "").strip().lower()
    ok, info = _relay_auth_from_request(
        request,
        target=target_name,
        require_proxy_token=False,
    )
    if not ok:
        return JSONResponse(status_code=401, content={"ok": False, "error": str(info)})
    return JSONResponse(status_code=200, content={"ok": True, "relay": info})

@app.api_route("/v1/traces", methods=["POST", "OPTIONS"])
@app.api_route("/telemetry/v1/traces", methods=["POST", "OPTIONS"])
async def telemetry_traces(request: Request):
    if request.method == "OPTIONS":
        return Response(status_code=204)
    if not settings.telemetry_enabled:
        raise HTTPException(status_code=503, detail="Telemetry relay is disabled.")

    body = await request.body()
    if len(body) == 0:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Empty telemetry payload"})
    if len(body) > TELEMETRY_MAX_BODY_BYTES:
        return JSONResponse(status_code=413, content={"ok": False, "error": "Telemetry payload too large"})

    if settings.telemetry_require_token:
        token = _extract_bearer_token(request)
        client_uuid = None
        token_valid = False
        if token:
            try:
                payload = _verify_telemetry_token(token)
                token_valid = True
                # `cuid` = identité STABLE embarquée au mint (0.9.4+). Le jti
                # ne sert JAMAIS d'identité : uuid4 régénéré à chaque token, il
                # créait un client_uuid distinct par token dans device_connections
                # et gonflait tous les compteurs d'« appareils actifs ».
                cuid = str(payload.get("cuid") or "").strip()
                if cuid:
                    client_uuid = _normalize_client_uuid(cuid)
            except HTTPException:
                # Token invalid/expired – fall through to X-Client-UUID fallback
                pass
        if not client_uuid:
            # Fallback: accept X-Client-UUID header for pre-enrollment devices,
            # expired tokens, or tokens mintés sans identité (cache partagé).
            header_uuid = (
                request.headers.get("x-client-uuid")
                or request.headers.get("x-plugin-uuid")
                or ""
            ).strip()
            if header_uuid:
                client_uuid = _normalize_client_uuid(header_uuid)
        if not client_uuid:
            if not token_valid:
                raise HTTPException(
                    status_code=401,
                    detail="Missing telemetry Bearer token or X-Client-UUID header.",
                )
            # Token valide mais aucune identité → uuid zéro (agrégé en UN seul
            # distinct, comme CONFIG_GET) plutôt qu'un pseudo-appareil par token.
            client_uuid = "00000000-0000-0000-0000-000000000000"
    else:
        client_uuid = "telemetry-open"

    try:
        _log_device_connection(
            action="TELEMETRY_RELAY",
            email="telemetry@local",
            client_uuid=client_uuid,
            encryption_key_fingerprint="none",
            source_ip=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
        )
    except Exception:
        logger.exception("Failed to log telemetry relay call")

    content_type = request.headers.get("content-type", "application/json")
    user_agent = request.headers.get("user-agent")
    idempotency_key = (
        request.headers.get("x-idempotency-key")
        or request.headers.get("x-request-id")
        or ""
    ).strip()
    dedupe_key = f"telemetry:{client_uuid}:{idempotency_key}" if idempotency_key else None

    queued, job_id = _enqueue_telemetry_payload(
        body=body,
        content_type=content_type,
        user_agent=user_agent,
        client_uuid=client_uuid,
        dedupe_key=dedupe_key,
    )
    if queued:
        return JSONResponse(
            status_code=202,
            content={"ok": True, "queued": True, "jobId": job_id},
        )

    response = _forward_telemetry_to_upstream(
        body,
        content_type=content_type,
        user_agent=user_agent,
    )
    # When queue is unavailable, persist spans directly after forwarding
    try:
        _persist_telemetry_spans(body, client_uuid)
    except Exception:
        logger.exception("Failed to persist telemetry spans (direct path)")
    return response


def _enroll_persist_sync(
    *,
    body: bytes,
    email: str,
    client_uuid: str,
    fingerprint: str,
    device_name: str,
    source_ip: str | None,
    user_agent: str | None,
    dedupe_key: str | None,
) -> tuple[dict, dict[str, str | bool], bool, str | None]:
    """Partie bloquante de /enroll (DB relay + enqueue + éventuel persist
    disque/S3) — exécutée en threadpool par l'endpoint async."""
    relay_data = _mint_or_rotate_relay_credentials(client_uuid=client_uuid, email=email)

    queued, job_id = _enqueue_enroll_payload(
        body=body,
        email=email,
        client_uuid=client_uuid,
        fingerprint=fingerprint,
        device_name=device_name,
        source_ip=source_ip,
        user_agent=user_agent,
        dedupe_key=dedupe_key,
    )

    stored: dict[str, str | bool] = {}
    if queued:
        stored = {"queued": True, "jobId": str(job_id or "")}
    else:
        try:
            stored = _persist_enroll_side_effects(
                body=body,
                email=email,
                client_uuid=client_uuid,
                fingerprint=fingerprint,
                device_name=device_name,
                source_ip=source_ip,
                user_agent=user_agent,
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Cannot persist enroll payload: {e!r}") from e

    return relay_data, stored, queued, job_id


@app.api_route("/enroll", methods=["POST", "PUT", "OPTIONS"])
async def enroll(request: Request):
    if request.method == "OPTIONS":
        return Response(status_code=204)

    body = await request.body()
    if len(body) == 0:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Empty body"})
    if len(body) > MAX_BODY_BYTES:
        return JSONResponse(status_code=413, content={"ok": False, "error": "Body too large"})

    try:
        body_obj = json.loads(body.decode("utf-8"))
    except Exception:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Body is not valid JSON"})
    if not isinstance(body_obj, dict):
        return JSONResponse(status_code=400, content={"ok": False, "error": "Body must be a JSON object"})

    missing = _validate_enroll_payload(body_obj)
    if missing:
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "error": "Missing required fields: " + ", ".join(missing),
            },
        )

    access_token = _extract_access_token_from_request(request)
    logger.info("Enroll: bearer token present=%s length=%d", bool(access_token), len(access_token) if access_token else 0)
    try:
        # Blocking : fetch JWKS / vérif JWT (réseau) — hors event-loop.
        auth_email = await run_in_threadpool(_email_from_access_token, access_token)
    except HTTPException as exc:
        logger.warning("Enroll: _email_from_access_token raised HTTP %d: %s", exc.status_code, exc.detail)
        if exc.status_code >= 500:
            raise
        auth_email = ""
    logger.info("Enroll: auth_email=%r", auth_email)
    if not auth_email:
        return JSONResponse(
            status_code=401,
            content={"ok": False, "error": "Missing or invalid PKCE access token."},
        )

    device_name = str(body_obj.get("device_name", "")).strip()
    plugin_uuid = str(body_obj.get("plugin_uuid", "")).strip()
    email = auth_email
    _email, client_uuid, fingerprint = _extract_identity(request, body_obj=body_obj)
    if plugin_uuid:
        client_uuid = plugin_uuid
    client_uuid = _normalize_client_uuid(client_uuid)
    source_ip = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")

    idempotency_key = (
        request.headers.get("x-idempotency-key")
        or request.headers.get("x-request-id")
        or ""
    ).strip()
    dedupe_key = f"enroll:{client_uuid}:{idempotency_key}" if idempotency_key else None

    # Blocking : DB (relay mint, enqueue) + éventuellement disque/S3 (persist) —
    # hors event-loop, en un seul aller-retour dans le threadpool. Le detail
    # HTTPException(500) de _enroll_persist_sync (échec du persist uniquement)
    # traverse run_in_threadpool tel quel — même contrat d'erreur qu'avant.
    relay_data, stored, queued, job_id = await run_in_threadpool(
        _enroll_persist_sync,
        body=body,
        email=email,
        client_uuid=client_uuid,
        fingerprint=fingerprint,
        device_name=device_name,
        source_ip=source_ip,
        user_agent=user_agent,
        dedupe_key=dedupe_key,
    )

    return JSONResponse(
        status_code=201,
        content={
            "ok": True,
            "stored": stored,
            "queued": queued,
            "jobId": job_id,
            "relay": relay_data,
            "relayClientId": relay_data.get("client_id", ""),
            "relayClientKey": relay_data.get("client_key", ""),
            "relayKeyExpiresAt": relay_data.get("expires_at", 0),
        },
    )


# ── Update status reporting ─────────────────────────────────────────────


def _update_campaign_device_status_sync(
    *,
    campaign_id,
    client_uuid: str,
    status: str,
    version_before: str,
    version_after: str,
    error_detail: str,
) -> None:
    """Partie bloquante (DB) de /update/status — exécutée en threadpool."""
    db_url = _db_url()
    if not db_url:
        return
    try:
        conn = psycopg2.connect(db_url)
        conn.autocommit = True
        with conn.cursor() as cur:
            # Map plugin status to DB enum. « deferred » = artefact stagé ou
            # dialogue natif montré, installation à suivre après redémarrage :
            # ce n'est pas un échec (le plugin rapporte « installed » à la
            # réconciliation) — le compter en failed faussait failure_rate.
            db_status = {"installed": "updated", "deferred": "notified"}.get(status, "failed")
            cur.execute(
                """
                INSERT INTO campaign_device_status
                    (campaign_id, client_uuid, status, version_before, version_after, error_message, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (campaign_id, client_uuid)
                DO UPDATE SET status = EXCLUDED.status,
                              version_after = EXCLUDED.version_after,
                              error_message = EXCLUDED.error_message,
                              updated_at = NOW()
                """,
                (campaign_id, client_uuid, db_status,
                 version_before, version_after or None, error_detail or None),
            )
        conn.close()
    except Exception as e:
        logger.warning(f"update/status DB error: {e}")


@app.post("/update/status")
async def report_update_status(request: Request):
    """Receive update status report from a plugin after install/failure."""
    # VULN-007: require valid relay credentials so statuses cannot be forged.
    relay_info: dict | str | None = None
    if settings.relay_enabled:
        # Blocking : lookup DB du client relay — hors event-loop.
        ok, relay_info = await run_in_threadpool(_relay_auth_from_request, request)
        if not ok:
            return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid JSON"}, status_code=400)

    campaign_id = body.get("campaign_id")
    client_uuid = body.get("client_uuid", "")
    status = body.get("status", "")
    version_before = body.get("version_before", "")
    version_after = body.get("version_after", "")
    error_detail = body.get("error_detail", "")

    allowed = ("installed", "failed", "checksum_error", "download_error", "deferred")
    if status not in allowed:
        return JSONResponse({"ok": False, "error": f"status must be one of {allowed}"}, status_code=400)
    if not client_uuid:
        return JSONResponse({"ok": False, "error": "client_uuid required"}, status_code=400)
    # Bind the reported client_uuid to the authenticated relay client.
    if isinstance(relay_info, dict):
        authed_uuid = relay_info.get("client_uuid")
        if authed_uuid and str(client_uuid) != str(authed_uuid):
            return JSONResponse({"ok": False, "error": "client_uuid mismatch"}, status_code=403)

    await run_in_threadpool(
        _update_campaign_device_status_sync,
        campaign_id=campaign_id,
        client_uuid=client_uuid,
        status=status,
        version_before=version_before,
        version_after=version_after,
        error_detail=error_detail,
    )

    return JSONResponse({"ok": True, "status": status})


def _ack_communication_sync(*, comm_id: int, client_uuid: str) -> str:
    """Partie bloquante (DB) de /communications/{id}/ack — exécutée en threadpool.

    Retourne "ok", "unknown" (id inconnu, ou communication jamais diffusée :
    brouillon, ou pas encore commencée) ou "db_error". L'erreur base n'est
    PAS avalée en succès : le plugin garde une boîte d'envoi d'acks et doit
    distinguer « le DM a statué » (2xx/4xx) de « réessayer » (5xx).
    """
    db_url = _db_url()
    if not db_url:
        return "db_error"
    try:
        conn = psycopg2.connect(db_url)
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                if not _comms_svc.communication_ackable(cur, comm_id):
                    return "unknown"
                _comms_svc.ack_communication(cur, comm_id, client_uuid)
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"communications/ack DB error: {e}")
        return "db_error"
    return "ok"


@app.post("/communications/{comm_id}/ack")
async def ack_communication_endpoint(comm_id: int, request: Request):
    """Le poste acquitte une communication : GET /config ne la lui sert plus.

    Même modèle d'authentification que /update/status : credentials relay
    exigés quand le relay est activé, et le client_uuid revendiqué doit être
    celui du client relay authentifié. Corps JSON optionnel.
    """
    relay_meta: dict | str | None = None
    if settings.relay_enabled:
        ok, relay_meta = await run_in_threadpool(_relay_auth_from_request, request)
        if not ok:
            return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}

    claimed = str(body.get("client_uuid") or request.headers.get("X-Client-UUID") or "").strip()
    authed = str(relay_meta.get("client_uuid") or "") if isinstance(relay_meta, dict) else ""
    if authed and claimed and claimed != authed:
        return JSONResponse({"ok": False, "error": "client_uuid mismatch"}, status_code=403)
    client_uuid = authed or claimed
    if not client_uuid:
        return JSONResponse({"ok": False, "error": "client_uuid required"}, status_code=400)

    outcome = await run_in_threadpool(_ack_communication_sync, comm_id=comm_id, client_uuid=client_uuid)
    if outcome == "unknown":
        return JSONResponse({"ok": False, "error": "unknown communication"}, status_code=404)
    if outcome == "db_error":
        return JSONResponse({"ok": False, "error": "database unavailable"}, status_code=503)
    return JSONResponse({"ok": True})


# ── Campaign REST API ───────────────────────────────────────────────────


def _unauthorized(request: Request) -> JSONResponse:
    """Refus d'un appel à l'API. Pour une clé d'API, la raison est dite (expirée,
    révoquée, portée ou plugin) : c'est ce qu'il faut à qui tient la clé pour agir."""
    reason = getattr(request.state, "api_key_refusal", "")
    if reason:
        status = 403 if reason in (_api_keys.SCOPE, _api_keys.PLUGIN) else 401
        return JSONResponse({"ok": False, "error": _api_keys.REASON_MESSAGES.get(reason, "Unauthorized"),
                             "code": reason}, status_code=status)
    return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)


def _verify_admin_token(request: Request) -> bool:
    """Jeton de service (X-Admin-Token == DM_QUEUE_ADMIN_TOKEN) ou clé d'API personnelle.

    Clé d'API (`Authorization: Bearer dmk_…` ou `X-Admin-Token: dmk_…`) : portée,
    plugins et échéance sont contrôlés pour CET appel ; l'identité du titulaire
    est posée dans `request.state.api_actor`, pour l'audit.
    """
    key = _api_keys.token_from_headers(request.headers)
    if key:
        from app.admin.auth import authenticate_api_key as _authenticate_api_key
        actor, reason = _authenticate_api_key(request, key, plugin=request.path_params.get("slug"))
        request.state.api_actor = actor
        request.state.api_key_refusal = reason
        return actor is not None
    expected = os.getenv("DM_QUEUE_ADMIN_TOKEN", "")
    if not expected:
        return False
    token = request.headers.get("X-Admin-Token", "")
    # Constant-time comparison to avoid a timing side channel (VULN-005).
    return hmac.compare_digest(token, expected)


@app.post("/api/plugins/{slug}/deploy")
async def api_plugin_deploy(slug: str, request: Request):
    """Unified deploy endpoint: upload binary + create version + create campaign.

    Multipart form fields:
      - binary (file): the plugin package (.oxt, .xpi, .crx)
      - version (str, optional): version string (auto-detected from package if omitted)
      - strategy (str): "immediate" or "canary" (default: "canary")
      - urgency (str): "low", "normal", "critical" (default: "normal")
      - cohort_id (int, optional): target cohort
      - general (bool, optional): déclare aussi cette version « générale »
        (issue #40), la seule annoncée par les canaux natifs. Défaut : non —
        publier ne diffuse plus à tout le parc.
      - overwrite (bool, optional): confirme le remplacement du binaire quand
        ce numéro de version existe déjà avec un binaire différent. Sans lui,
        409 (issue #132) : les postes déjà sur ce numéro ne recevraient rien.
      - signature (file, optional): enveloppe .sig.json publiée avec le paquet
        (signature d'origine, ADR-0006). Exigée si l'instance est en politique
        « require ».
      - confirm_ref (bool, optional): accepte un paquet signé construit depuis
        une référence hors de DM_PACKAGE_ALLOWED_REFS. Tracé.
      - skip_signature (bool, optional): importe sans signature d'origine un
        paquet d'un plugin listé dans DM_PACKAGE_SIGNATURE_OPTIONAL_PLUGINS
        (chaîne de build qui ne signe pas encore). Sans lui, 409. Tracé.
      - restart_required (bool, optional): la directive demandera au plugin de
        proposer le redémarrage du logiciel hôte après l'installation.
      - confirm_prerelease (bool, optional): sur une instance de production,
        confirme le déploiement d'une pré-version (-rc.N, -dev.N) par cette
        campagne ordinaire (issue #106). Sans lui, 409.
      - adapt_config (bool, optional, défaut : oui): remplace les valeurs de
        configuration que le DM gouverne (LLM, Keycloak) par celles de cette
        instance (issue #107). « false » garde celles du paquet.
      - min_host_version / max_host_version (str, optional): plage [min, max[ des
        versions du logiciel hôte que ce binaire sert (ex. max_host_version=60 pour
        le paquet Thunderbird 31, min_host_version=60 pour le paquet Thunderbird 60).
        Deux binaires d'un même numéro, chacun borné, coexistent : /config sert à
        chaque poste celui de son hôte (X-Platform-Version).
      - platform_variant (str, optional): nom de la variante de ce binaire (ex.
        tb31). Par défaut, dérivé des bornes (« hote-0-60 ») ; vide sans bornes.
    """
    if not _verify_admin_token(request):
        return _unauthorized(request)

    form = await request.form()
    binary = form.get("binary")
    if not binary or not hasattr(binary, "read"):
        return JSONResponse({"ok": False, "error": "binary file required"}, status_code=400)

    data = await binary.read()
    if not data:
        return JSONResponse({"ok": False, "error": "empty file"}, status_code=400)
    orig_filename = binary.filename or ""

    version = str(form.get("version", "")).strip()
    strategy = str(form.get("strategy", "canary")).strip()
    urgency = str(form.get("urgency", "normal")).strip()
    cohort_id = form.get("cohort_id")
    make_general = str(form.get("general", "")).strip().lower() in ("1", "true", "on", "yes")
    overwrite = str(form.get("overwrite", "")).strip().lower() in ("1", "true", "on", "yes")
    keep_bootstrap = str(form.get("keep_bootstrap", "")).strip().lower() in ("1", "true", "on", "yes")
    confirm_ref = str(form.get("confirm_ref", "")).strip().lower() in ("1", "true", "on", "yes")
    skip_signature = str(form.get("skip_signature", "")).strip().lower() in ("1", "true", "on", "yes")
    build_signature = await _form_file_bytes(form, "signature")
    adapt_config = str(form.get("adapt_config", "true")).strip().lower() not in ("0", "false", "off", "no")
    confirm_prerelease = str(form.get("confirm_prerelease", "")).strip().lower() in ("1", "true", "on", "yes")
    restart_required = str(form.get("restart_required", "")).strip().lower() in ("1", "true", "on", "yes")
    if cohort_id not in (None, "") and not str(cohort_id).strip().isdigit():
        return JSONResponse({"ok": False, "error": "cohort_id must be an integer"}, status_code=400)
    try:
        host = _host_target(form.get("platform_variant"), form.get("min_host_version"),
                            form.get("max_host_version"))
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e), "code": "host_bounds"}, status_code=400)

    db_url = _db_url_bootstrap() or _db_url()
    if not psycopg2 or not db_url:
        return JSONResponse({"ok": False, "error": "Database not configured"}, status_code=500)

    # Blocking : DB + parsing zip + persist binaire (disque/S3) — un seul
    # aller-retour dans le threadpool, hors event-loop.
    return await run_in_threadpool(
        _deploy_plugin_db_work, slug, data, orig_filename, version, strategy, urgency, cohort_id, db_url,
        make_general, overwrite, keep_bootstrap, build_signature, confirm_ref, adapt_config,
        confirm_prerelease, restart_required, skip_signature,
        getattr(request.state, "api_actor", None), host,
    )


def _host_target(platform_variant, min_host_version, max_host_version) -> dict:
    """Variante et bornes d'hôte d'un binaire envoyé, vérifiées (ValueError sinon).

    {variant, min, max} : `variant` est celle donnée ou celle dérivée des bornes
    (app.services.host_bounds.variant), sûre dans un nom de fichier.
    """
    low, high = _host_bounds.normalize(min_host_version, max_host_version)
    variant = _host_bounds.variant(platform_variant, low, high)
    if variant:
        try:
            safe = _safe_segment(variant, "platform_variant")
        except HTTPException:
            safe = None
        if safe != variant:
            raise ValueError(f"Variante illisible (« {variant} ») : lettres, chiffres, point, "
                             "tiret, « + » ou « _ », sans « / ».")
    return {"variant": variant, "min": low, "max": high}


async def _form_file_bytes(form, field: str) -> bytes | None:
    """Contenu d'un fichier de formulaire facultatif (None s'il est absent ou vide)."""
    item = form.get(field)
    if item is None or not hasattr(item, "read"):
        return None
    content = await item.read()
    return content or None


def _audit_package_import(cur, *, route: str, artifact_id, slug: str, version: str, checksum: str,
                          provenance: dict | None, signed: bool, actor: dict | None = None) -> None:
    """Trace d'audit d'un import par l'API (jeton de service) : origine contrôlée ou non,
    référence confirmée hors liste, paquet signé ou non. Jamais l'enveloppe elle-même."""
    try:
        from app.admin.helpers import audit_log as _audit_log
        build = (provenance or {}).get("build") or {}
        # Clé d'API : l'appel est attribué à son titulaire ; jeton de service : anonyme.
        _audit_log(cur, actor=actor or {"email": "api-token", "sub": "service-token"}, action="package.import",
                   resource_type="artifact", resource_id=str(artifact_id), plugin=slug or None,
                   payload={"route": route, "version": version, "checksum": checksum, "signed": signed,
                            "upstream_sha256": ((provenance or {}).get("upstream") or {}).get("sha256"),
                            "build": {k: build.get(k) for k in ("status", "keyid", "repository", "ref", "commit",
                                                                  "ref_allowed", "ref_confirmed", "waived")
                                      if build.get(k) is not None}})
    except Exception:
        logger.exception("audit de l'import impossible")


def _package_refused_response(e: _package_import.PackageRefused) -> JSONResponse:
    """Refus d'import (ADR-0006) : 409 si une confirmation le lève, 422 sinon."""
    status = 409 if e.code in (_package_import.REF_NOT_ALLOWED, _package_import.SIGNATURE_WAIVABLE) else 422
    return JSONResponse({"ok": False, "error": str(e), "code": e.code,
                         "build": e.info.get("build")}, status_code=status)


def _deploy_plugin_db_work(
    slug: str, data: bytes, orig_filename: str, version: str, strategy: str, urgency: str, cohort_id, db_url: str,
    make_general: bool = False, overwrite: bool = False, keep_bootstrap: bool = False,
    build_signature: bytes | None = None, confirm_ref: bool = False, adapt_config: bool = True,
    confirm_prerelease: bool = False, restart_required: bool = False, skip_signature: bool = False,
    actor: dict | None = None, host: dict | None = None,
):
    """Partie bloquante de POST /api/plugins/{slug}/deploy (DB + zip + persist
    binaire) — exécutée en threadpool par l'endpoint async."""
    host = host or {"variant": "", "min": None, "max": None}
    _variant_part = f"-{host['variant']}" if host["variant"] else ""
    import io as _io
    import zipfile as _zf

    # 1. Resolve plugin
    conn = psycopg2.connect(db_url)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, device_type, name, extension_id FROM plugins "
                        "WHERE slug = %s AND status = 'active'", (slug,))
            prow = cur.fetchone()
            if not prow:
                return JSONResponse({"ok": False, "error": f"Plugin '{slug}' not found"}, status_code=404)
            plugin_id, device_type, plugin_name, extension_id = prow

            # 2. Auto-detect version from package if not provided
            if not version:
                try:
                    with _zf.ZipFile(_io.BytesIO(data)) as zf:
                        if "manifest.json" in zf.namelist():
                            mf = json.loads(zf.read("manifest.json"))
                            version = mf.get("version", "")
                        if not version and "description.xml" in zf.namelist():
                            desc = zf.read("description.xml").decode("utf-8", errors="replace")
                            m = re.search(r'value="(\d+\.\d+(?:\.\d+)*)"', desc)
                            if m:
                                version = m.group(1)
                        if not version:
                            for name in zf.namelist():
                                if name.rsplit("/", 1)[-1].lower() in ("dm-manifest.json", "dm_manifest.json"):
                                    dm = json.loads(zf.read(name).decode("utf-8", errors="replace"))
                                    cl = dm.get("changelog", [])
                                    if cl and isinstance(cl, list):
                                        version = cl[0].get("version", "")
                                    break
                except Exception:
                    pass
            if not version:
                return JSONResponse({"ok": False, "error": "version required (not detected in package)"}, status_code=400)

            # 3. Extract dm-config.json and dm-manifest.json
            deploy_config_template = None
            config_report: list[dict] = []
            dm_manifest = None
            try:
                with _zf.ZipFile(_io.BytesIO(data)) as zf:
                    for zname in zf.namelist():
                        basename = zname.rsplit("/", 1)[-1].lower()
                        if basename in ("dm-config.json", "dm_config.json") and not deploy_config_template:
                            raw = zf.read(zname).decode("utf-8", errors="replace")
                            deploy_config_template, config_report = _package_config.adapt(
                                json.loads(raw), replace=adapt_config)
                        elif basename in ("dm-manifest.json", "dm_manifest.json") and not dm_manifest:
                            raw = zf.read(zname).decode("utf-8", errors="replace")
                            dm_manifest = json.loads(raw)
            except Exception:
                pass

            # 4. Strip dm metadata from binary, inscrire la liste de DM de
            # l'instance si celle du paquet diffère (issue #133), compute checksum
            # — sur le paquet tel qu'il sera servi —, store.
            bootstrap_info = None
            _ext = os.path.splitext(orig_filename or "")[1] or ".oxt"
            try:
                cur.execute("SELECT alias FROM plugin_aliases WHERE plugin_id = %s", (plugin_id,))
                data, bootstrap_info = _package_import.import_package(
                    data, slug=slug, version=version, filename=f"{slug}-{version}{_variant_part}{_ext}",
                    build_signature=build_signature, keep_bootstrap=keep_bootstrap,
                    confirm_ref=confirm_ref, slug_aliases=[row[0] for row in cur.fetchall()],
                    skip_signature=skip_signature, extension_id=extension_id or "")
            except _package_bootstrap.SignedPackageMismatch as e:
                return JSONResponse({"ok": False, "error": str(e), "code": "bootstrap_signed",
                                     "bootstrap": e.info}, status_code=409)
            except _package_import.PackageRefused as e:
                return _package_refused_response(e)
            except zipfile.BadZipFile:
                logger.warning("api_plugin_deploy: archive illisible, stockée telle quelle")
            if bootstrap_info is not None and config_report:
                _digest = _package_config.summary(config_report)
                bootstrap_info["config"] = {k: _digest[k] for k in ("replaced", "kept_unknown", "kept")}
                bootstrap_info["notes"] = list(bootstrap_info.get("notes") or []) + _digest["messages"]

            checksum = "sha256:" + hashlib.sha256(data).hexdigest()
            # Assainir chaque composant fourni par l'utilisateur avant de
            # construire un chemin disque (filename d'upload, version détectée
            # dans le package, device_type) — cf. app/pathsafe.py.
            device_type = _safe_segment(device_type, "device_type")
            version = _safe_segment(version, "version")
            filename = _safe_segment(orig_filename or f"{slug}-{version}.oxt", "filename")
            # Le slug dans le nom stocké : deux plugins de même type qui envoient un
            # fichier de même nom pour le même numéro ne s'écrasent pas (issue #62).
            _slug_part = _safe_segment(slug, "slug")
            _stored = filename if filename.startswith(f"{_slug_part}-") else f"{_slug_part}-{filename}"
            # La variante aussi : le paquet Thunderbird 31 et le paquet Thunderbird 60
            # d'un même numéro, envoyés sous le même nom, ne s'écrasent pas.
            if host["variant"]:
                _stem, _dot, _suffix = _stored.rpartition(".")
                _stored = (f"{_stem}-{host['variant']}.{_suffix}" if _dot
                           else f"{_stored}-{host['variant']}")
            rel_path = f"{device_type}/{version}_{_stored}"

            # Contrôles AVANT de persister le binaire (issue #132). Cette route
            # crée une campagne ordinaire : version qu'on ne sait pas ordonner = refus.
            from app.services.versions import PRERELEASE_ORDINARY_CODE as _PRERELEASE_CODE
            from app.services.versions import prerelease_campaign_message as _prerelease_message
            from app.services.versions import unorderable_version_message as _unorderable
            unreadable = _unorderable(version)
            if unreadable:
                return JSONResponse({"ok": False, "error": unreadable, "code": "version_format"},
                                    status_code=400)
            # Pré-version en campagne ordinaire sur une production (issue #106).
            _prerelease_warning = _prerelease_message(version, os.getenv("DM_APP_ENV", ""))
            if _prerelease_warning and not confirm_prerelease:
                return JSONResponse({"ok": False, "error": _prerelease_warning, "code": _PRERELEASE_CODE},
                                    status_code=409)
            from app.admin.services import artifacts as _artifacts_svc
            try:
                _artifacts_svc.check_overwrite(
                    cur, device_type=device_type, platform_variant=host["variant"], version=version,
                    checksum=checksum, confirmed=overwrite, plugin_id=plugin_id)
            except _artifacts_svc.ArtifactTaken as e:
                return JSONResponse({"ok": False, "error": str(e), "code": e.code},
                                    status_code=409)
            except _artifacts_svc.ArtifactConflict as e:
                return JSONResponse({"ok": False, "error": str(e), "code": "version_exists"},
                                    status_code=409)
            if cohort_id not in (None, ""):
                cur.execute("SELECT 1 FROM cohorts WHERE id = %s", (int(cohort_id),))
                if not cur.fetchone():
                    return JSONResponse({"ok": False, "error": f"cohort {cohort_id} not found"},
                                        status_code=400)

            # Persist (local PVC cache + admin forward, or straight to S3 — see
            # settings.binaries_mode) and use the returned reference as canonical.
            # Déjà hors event-loop (threadpool) — pas besoin d'un second aller-retour.
            binary_ref = _persist_plugin_binary(data, rel_path, filename, device_type)

            # 5. Upsert artifact — use the persisted reference as canonical
            artifact_id = _artifacts_svc.create_artifact(
                cur, device_type=device_type, platform_variant=host["variant"], version=version,
                s3_path=binary_ref, checksum=checksum, bootstrap_info=bootstrap_info,
                plugin_id=plugin_id, min_host_version=host["min"], max_host_version=host["max"])
            bootstrap_info, package_signature, package_provenance = _package_import.split_info(bootstrap_info)
            _audit_package_import(cur, route="api.plugin_deploy", artifact_id=artifact_id, slug=slug,
                                  version=version, checksum=checksum, provenance=package_provenance,
                                  signed=package_signature is not None, actor=actor)

            # 6. Deprecate old versions + upsert new version
            cur.execute("UPDATE plugin_versions SET status = 'deprecated' WHERE plugin_id = %s AND status = 'published' AND version <> %s", (plugin_id, version))
            release_notes = ""
            if dm_manifest:
                for entry in dm_manifest.get("changelog", []):
                    if entry.get("version") == version:
                        release_notes = "\n".join(f"- {c}" for c in entry.get("changes", []))
                        break
            cur.execute("""
                INSERT INTO plugin_versions (plugin_id, version, artifact_id, release_notes, status, published_at, distribution_mode)
                VALUES (%s, %s, %s, %s, 'published', NOW(), 'managed')
                ON CONFLICT (plugin_id, version) DO UPDATE SET
                    artifact_id = EXCLUDED.artifact_id,
                    release_notes = CASE WHEN EXCLUDED.release_notes <> '' THEN EXCLUDED.release_notes ELSE plugin_versions.release_notes END,
                    status = 'published',
                    published_at = COALESCE(plugin_versions.published_at, NOW())
                RETURNING id
            """, (plugin_id, version, artifact_id, release_notes))
            version_id = cur.fetchone()[0]
            if host["variant"]:
                # Binaire borné par version d'hôte : rattaché à la version comme
                # variante, à côté de l'autre binaire du même numéro (campagne par
                # défaut, fiche du catalogue).
                _catalog_svc.link_version_artifact(
                    cur, plugin_version_id=version_id, artifact_id=artifact_id,
                    platform_variant=host["variant"])
            if make_general:
                previous_general, _ = _catalog_svc.set_general_version(cur, plugin_id, version_id)
                try:
                    from .admin.helpers import audit_log as _audit_log
                    _audit_log(cur, actor={"sub": "api-token"}, action="plugin.general_version",
                               resource_type="plugin", resource_id=str(plugin_id),
                               payload={"from": previous_general, "to": version, "via": "api"},
                               ip=None)
                except Exception:
                    logger.warning("deploy: audit de la version générale impossible", exc_info=True)

            # 7. Update config_template + changelog from manifest
            flags_diff = None
            if deploy_config_template:
                try:
                    cur.execute("UPDATE plugins SET config_template = %s WHERE id = %s",
                                (json.dumps(deploy_config_template), plugin_id))
                except Exception:
                    pass
                # Réconciliation du catalogue de flags (scopé plugin) : union
                # des clés featureToggles sur tous les profils → UPSERT ;
                # orphelins MARQUÉS deprecated (pas de delete). Wrapper partagé
                # avec les chemins admin (deploy/create, config-template,
                # migration) — une seule implémentation, non-fatale.
                try:
                    from app.admin.services import flags as _flags_svc
                    flags_diff = _flags_svc.safe_reconcile_catalog(
                        cur, plugin_slug=slug, template=deploy_config_template,
                        actor={"email": "api", "sub": "plugin-deploy"},
                        source="api:plugin-deploy")
                except Exception:
                    logger.exception("api_plugin_deploy: flags reconciliation failed (non-fatal)")
            if dm_manifest and dm_manifest.get("changelog"):
                try:
                    cur.execute("UPDATE plugins SET changelog = %s WHERE id = %s",
                                (json.dumps(dm_manifest["changelog"]), plugin_id))
                except Exception:
                    pass

            # 8. Auto-complete old campaigns + create new one.
            # Release générale : supersede toutes les campagnes NON-expé du plugin,
            # mais laisse coexister les campagnes d'expérimentation (is_experiment).
            from app.admin.services import campaigns as _campaigns_svc
            _campaigns_svc.autocomplete_superseded(
                cur, plugin_id=plugin_id, is_experiment=False, target_cohort_id=None,
                artifact_id=artifact_id)

            rollout_config = None
            if strategy == "canary":
                rollout_config = {
                    "stages": [
                        {"percent": 5, "duration_hours": 24, "label": "Canary (5%)"},
                        {"percent": 25, "duration_hours": 48, "label": "Early adopters (25%)"},
                        {"percent": 100, "duration_hours": 0, "label": "General availability"},
                    ]
                }

            cur.execute("""
                INSERT INTO campaigns (name, type, artifact_id, plugin_id, version_id,
                    target_cohort_id, urgency, status, rollout_config, created_by, restart_required)
                VALUES (%s, 'plugin_update', %s, %s, %s, %s, %s, 'active', %s, %s, %s)
                RETURNING id
            """, (
                f"Release {plugin_name} v{version}",
                artifact_id, plugin_id, version_id,
                int(cohort_id) if cohort_id else None,
                urgency,
                json.dumps(rollout_config) if rollout_config else None,
                (actor or {}).get("email") or "api",
                restart_required,
            ))
            campaign_id = cur.fetchone()[0]

        return JSONResponse({
            "ok": True,
            "plugin_id": plugin_id,
            "version": version,
            "version_id": version_id,
            "artifact_id": artifact_id,
            "campaign_id": campaign_id,
            "checksum": checksum,
            "strategy": strategy,
            "general": make_general,
            "feature_flags": flags_diff,
            # Liste de DM que porte le paquet servi (issue #133) ; un écart ou une
            # réécriture est aussi dit dans « warnings ».
            "bootstrap": bootstrap_info,
            # Contrôle d'origine et signature du paquet servi (ADR-0006).
            "provenance": package_provenance,
            "signed": package_signature is not None,
            "warnings": ([bootstrap_info["message"]] if (bootstrap_info or {}).get("message") else [])
                        + list((bootstrap_info or {}).get("notes") or []),
        }, status_code=201)
    except Exception as e:
        logger.exception("api_plugin_deploy failed")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    finally:
        conn.close()


@app.post("/api/campaigns")
async def api_create_campaign(request: Request):
    """Create a new campaign via REST API."""
    if not _verify_admin_token(request):
        return _unauthorized(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid JSON"}, status_code=400)

    db_url = _db_url_bootstrap() or _db_url()
    if not db_url:
        return JSONResponse({"ok": False, "error": "Database not configured"}, status_code=500)

    # Blocking (DB) — hors event-loop.
    return await run_in_threadpool(_create_campaign_db_work, body, db_url)


def _create_campaign_db_work(body: dict, db_url: str):
    """Partie bloquante de POST /api/campaigns — exécutée en threadpool."""
    try:
        conn = psycopg2.connect(db_url)
        conn.autocommit = True
        with conn.cursor() as cur:
            # Plugin de l'artefact : son propriétaire, pas le premier plugin de son
            # type venu (issue #62).
            plugin_id = body.get("plugin_id")
            artifact_id = body.get("artifact_id")
            if not plugin_id and artifact_id:
                from app.admin.services.campaigns import plugin_id_for_artifact
                plugin_id = plugin_id_for_artifact(cur, artifact_id)

            status = body.get("status", "draft")
            is_experiment = bool(body.get("is_experiment", False))
            priority = int(body.get("priority", 0) or 0)
            target_cohort_id = body.get("target_cohort_id")
            if is_experiment:
                _cohorts_svc.validate_experiment_cohort(cur, target_cohort_id)

            # Auto-complétion scopée (voir campaigns_svc.autocomplete_superseded) :
            # une release générale supersede les non-expé du plugin ; une expé ne
            # remplace que son propre bras (même cohorte). Jamais l'un l'autre.
            if status == "active":
                from app.admin.services import campaigns as _campaigns_svc
                _campaigns_svc.autocomplete_superseded(
                    cur, plugin_id=plugin_id, is_experiment=is_experiment,
                    target_cohort_id=target_cohort_id,
                    campaign_type=body.get("type", "plugin_update"),
                    artifact_id=artifact_id)

            cur.execute(
                """
                INSERT INTO campaigns (name, description, type, artifact_id, rollback_artifact_id,
                    target_cohort_id, urgency, status, rollout_config, created_by, plugin_id,
                    is_experiment, priority)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    body.get("name", "API Campaign"),
                    body.get("description", ""),
                    body.get("type", "plugin_update"),
                    artifact_id,
                    body.get("rollback_artifact_id"),
                    target_cohort_id,
                    body.get("urgency", "normal"),
                    status,
                    json.dumps(body["rollout_config"]) if body.get("rollout_config") else None,
                    "api",
                    plugin_id,
                    is_experiment,
                    priority,
                ),
            )
            campaign_id = cur.fetchone()[0]
        conn.close()
        return JSONResponse({"ok": True, "campaign_id": campaign_id}, status_code=201)
    except _cohorts_svc.TargetError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.get("/api/campaigns")
async def api_list_campaigns(request: Request, plugin: str | None = None,
                             status: str | None = None, limit: int = 100):
    """Liste des campagnes (issue #132) : plugin, version, statut, expérimentation,
    cible, dates — pour diagnostiquer sans passer par la base.

    Filtres : ``?plugin=<slug>``, ``?status=draft|active|paused|completed|rolled_back``,
    ``?limit=`` (défaut 100, max 500). Les plus récentes d'abord.
    """
    if not _verify_admin_token(request):
        return _unauthorized(request)
    db_url = _db_url_bootstrap() or _db_url()
    if not psycopg2 or not db_url:
        return JSONResponse({"ok": False, "error": "Database not configured"}, status_code=500)
    return await run_in_threadpool(_list_campaigns_db_work, plugin, status, limit, db_url)


def _list_campaigns_db_work(plugin, status, limit, db_url: str):
    """Partie bloquante de GET /api/campaigns — exécutée en threadpool."""
    from app.admin.services import campaigns as _campaigns_svc
    conn = None
    try:
        conn = psycopg2.connect(db_url)
        conn.autocommit = True
        with conn.cursor() as cur:
            items = _campaigns_svc.list_campaigns_api(
                cur, plugin_slug=(plugin or "").strip() or None,
                status=(status or "").strip() or None, limit=limit)
        return JSONResponse({"ok": True, "count": len(items), "campaigns": items})
    except Exception as e:
        logger.exception("api_list_campaigns failed")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    finally:
        if conn is not None:
            conn.close()


@app.patch("/api/campaigns/{campaign_id}/start")
async def api_start_campaign(campaign_id: int, request: Request):
    if not _verify_admin_token(request):
        return _unauthorized(request)
    return _api_campaign_action(campaign_id, "active")


@app.patch("/api/campaigns/{campaign_id}/pause")
async def api_pause_campaign(campaign_id: int, request: Request):
    if not _verify_admin_token(request):
        return _unauthorized(request)
    return _api_campaign_action(campaign_id, "paused")


@app.patch("/api/campaigns/{campaign_id}/resume")
async def api_resume_campaign(campaign_id: int, request: Request):
    if not _verify_admin_token(request):
        return _unauthorized(request)
    return _api_campaign_action(campaign_id, "active")


@app.patch("/api/campaigns/{campaign_id}/abort")
async def api_abort_campaign(campaign_id: int, request: Request):
    if not _verify_admin_token(request):
        return _unauthorized(request)
    return _api_campaign_action(campaign_id, "rolled_back")


def _api_campaign_action(campaign_id: int, new_status: str):
    db_url = _db_url()
    if not db_url:
        return JSONResponse({"ok": False, "error": "Database not configured"}, status_code=500)
    try:
        conn = psycopg2.connect(db_url)
        conn.autocommit = True
        with conn.cursor() as cur:
            # Transition de statut : même implémentation que l'admin, y compris
            # l'auto-complétion scopée à l'activation (start/resume ne passent pas
            # par create_campaign — sans elle, activer un rollout général laisserait
            # deux gagnants généraux non déterministes).
            from app.admin.services import campaigns as _campaigns_svc
            updated = _campaigns_svc.update_campaign_status(cur, campaign_id, new_status)
        conn.close()
        if not updated:
            return JSONResponse({"ok": False, "error": "Campaign not found"}, status_code=404)
        return JSONResponse({"ok": True, "campaign_id": campaign_id, "status": new_status})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.get("/api/campaigns/{campaign_id}/progress")
async def api_campaign_progress(campaign_id: int, request: Request):
    if not _verify_admin_token(request):
        return _unauthorized(request)

    db_url = _db_url()
    if not db_url:
        return JSONResponse({"ok": False, "error": "Database not configured"}, status_code=500)

    try:
        conn = psycopg2.connect(db_url)
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT status, rollout_config FROM campaigns WHERE id = %s", (campaign_id,))
            camp_row = cur.fetchone()
            if not camp_row:
                conn.close()
                return JSONResponse({"ok": False, "error": "Campaign not found"}, status_code=404)

            camp_status, rollout_config = camp_row

            cur.execute(
                """
                SELECT status, COUNT(*) FROM campaign_device_status
                WHERE campaign_id = %s GROUP BY status
                """,
                (campaign_id,),
            )
            stats = dict(cur.fetchall())
            # Postes éligibles aujourd'hui et raisons des autres (issue #132).
            try:
                from app.admin.services import campaigns as _campaigns_svc
                reach = _campaigns_svc.campaign_reach(cur, campaign_id)
            except Exception:
                logger.warning("campaign_reach indisponible pour %s", campaign_id, exc_info=True)
                reach = None
        conn.close()

        total = sum(stats.values())
        installed = stats.get("updated", 0)
        failed = stats.get("failed", 0)
        notified = stats.get("notified", 0)
        pending = stats.get("pending", 0)

        failure_rate = round(failed / max(installed + failed, 1), 4)

        # Determine current stage label
        current_stage = "unknown"
        if isinstance(rollout_config, dict):
            stages = rollout_config.get("stages", [])
            current_percent = _get_current_rollout_percent({"campaign_created_at": None, "rollout_config": rollout_config}, stages)
            for s in stages:
                if s.get("percent", 100) >= current_percent:
                    current_stage = s.get("label", "unknown")
                    break

        return JSONResponse({
            "ok": True,
            "campaign_id": campaign_id,
            "status": camp_status,
            "current_stage": current_stage,
            "total_devices": total,
            "installed": installed,
            "failed": failed,
            "notified": notified,
            "pending": pending,
            "failure_rate": failure_rate,
            "reach": reach,
        })
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/api/artifacts")
async def api_upload_artifact(request: Request):
    """Upload an artifact binary via REST API."""
    if not _verify_admin_token(request):
        return _unauthorized(request)

    form = await request.form()
    device_type = form.get("device_type", "libreoffice")
    version = form.get("version", "")
    changelog_url = form.get("changelog_url", "")
    binary = form.get("binary")

    if not version or not binary:
        return JSONResponse({"ok": False, "error": "version and binary required"}, status_code=400)

    # VULN-002: validate path components to prevent traversal; reduce filename to
    # its basename and resolve the storage path through _safe_path_join.
    if not re.fullmatch(r"[A-Za-z0-9_-]+", device_type):
        return JSONResponse({"ok": False, "error": "invalid device_type"}, status_code=400)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", version):
        return JSONResponse({"ok": False, "error": "invalid version"}, status_code=400)
    data = await binary.read()
    # Liste de DM du paquet alignée sur l'instance avant le calcul d'empreinte (issue #133).
    keep_bootstrap = str(form.get("keep_bootstrap", "")).strip().lower() in ("1", "true", "on", "yes")
    bootstrap_info = None
    filename = os.path.basename(binary.filename or f"mirai-{version}.oxt")
    try:
        data, bootstrap_info = _package_import.import_package(
            data, version=version, filename=filename,
            build_signature=await _form_file_bytes(form, "signature"),
            keep_bootstrap=keep_bootstrap,
            confirm_ref=str(form.get("confirm_ref", "")).strip().lower() in ("1", "true", "on", "yes"))
    except _package_bootstrap.SignedPackageMismatch as e:
        return JSONResponse({"ok": False, "error": str(e), "code": "bootstrap_signed",
                             "bootstrap": e.info}, status_code=409)
    except _package_import.PackageRefused as e:
        return _package_refused_response(e)
    except zipfile.BadZipFile:
        logger.warning("api_upload_artifact: archive illisible, stockée telle quelle")
    checksum = "sha256:" + hashlib.sha256(data).hexdigest()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", filename):
        return JSONResponse({"ok": False, "error": "invalid filename"}, status_code=400)

    # Save locally
    _binaries_base = os.getenv("DM_LOCAL_BINARIES_DIR", "/data/content/binaries")
    binaries_dir = _safe_path_join(_binaries_base, device_type)
    os.makedirs(binaries_dir, exist_ok=True)
    local_path = os.path.join(device_type, f"{version}_{filename}")
    full_path = _safe_path_join(_binaries_base, local_path)
    with open(full_path, "wb") as f:
        f.write(data)

    db_url = _db_url()
    if not db_url:
        return JSONResponse({"ok": False, "error": "Database not configured"}, status_code=500)

    try:
        conn = psycopg2.connect(db_url)
        conn.autocommit = True
        with conn.cursor() as cur:
            _bootstrap, _signature, _provenance = _package_import.split_info(bootstrap_info)
            cur.execute(
                """
                INSERT INTO artifacts (device_type, version, s3_path, checksum, changelog_url,
                                       bootstrap_info, signature, provenance)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (device_type, version, local_path, checksum, changelog_url,
                 json.dumps(_bootstrap) if _bootstrap else None,
                 json.dumps(_signature) if _signature else None,
                 json.dumps(_provenance) if _provenance else None),
            )
            artifact_id = cur.fetchone()[0]
            bootstrap_info = _bootstrap
            _audit_package_import(cur, route="api.artifacts", artifact_id=artifact_id, slug=device_type,
                                  version=version, checksum=checksum, provenance=_provenance,
                                  signed=_signature is not None,
                                  actor=getattr(request.state, "api_actor", None))
        conn.close()
        return JSONResponse({
            "ok": True, "artifact_id": artifact_id, "checksum": checksum,
            "bootstrap": bootstrap_info,
            "warnings": [bootstrap_info["message"]] if (bootstrap_info or {}).get("message") else [],
        }, status_code=201)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.get("/catalog/icons/{filename}")
def catalog_icon(filename: str):
    """Serve plugin icon/logo (public, no auth)."""
    icons_dir = os.getenv("DM_ICONS_DIR", "/data/content/icons")
    safe_name = os.path.basename(filename)
    filepath = os.path.join(icons_dir, safe_name)
    if not os.path.isfile(filepath):
        raise HTTPException(404, "Icon not found")
    return FileResponse(filepath, headers={"Cache-Control": "public, max-age=3600"})


# ─── Public Catalog API ──────────────────────────────────────────────────

@app.get("/catalog/api/plugins")
def api_public_plugins():
    """JSON public — list active plugins for external integration."""
    public_base = (os.getenv("PUBLIC_BASE_URL") or "").rstrip("/")
    db_url = _db_url_bootstrap() or _db_url()
    if not psycopg2 or not db_url:
        return JSONResponse({"plugins": [], "total": 0}, headers={"Access-Control-Allow-Origin": "*"})
    conn = psycopg2.connect(db_url)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.id, p.slug, p.name, p.intent, p.device_type, p.category, p.publisher,
                       p.maturity, p.access_mode, p.icon_url, p.icon_path, p.key_features, p.source_url,
                       COUNT(DISTINCT pi.client_uuid) FILTER (WHERE pi.status='active') AS install_count,
                       -- « Dernière » au sens de la plus récemment publiée, PAS du plus
                       -- grand libellé : MAX() sur une chaîne classe '0.13.9' au-dessus
                       -- de '0.13.22'. Tant qu'un seul rang est 'published' le défaut ne
                       -- se voit pas, mais promouvoir une expé en main sans déprécier
                       -- l'ancienne (cf. mode opératoire §9.1) crée ce cas — et la fiche
                       -- plugin, elle, ordonne déjà par published_at.
                       (array_agg(pv.version ORDER BY pv.published_at DESC NULLS LAST)
                          FILTER (WHERE pv.status='published'))[1] AS latest_version
                FROM plugins p
                LEFT JOIN plugin_installations pi ON pi.plugin_id = p.id
                LEFT JOIN plugin_versions pv ON pv.plugin_id = p.id
                WHERE p.status = 'active' AND p.visibility IN ('public','internal')
                GROUP BY p.id ORDER BY p.name
            """)
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]
            # Ce que les canaux natifs annoncent (issue #40) : permet aux sondes
            # de non-régression de comparer feeds et catalogue ligne à ligne.
            for r in rows:
                r["general_version"] = _general_version(cur, r["id"])

        maturity_labels = {"dev":"Dev","alpha":"Alpha","beta":"Beta","pre-release":"Pre-release","release":"Stable"}
        plugins = []
        for p in rows:
            kf = p.get("key_features") or []
            if isinstance(kf, str):
                kf = json.loads(kf)
            # Icon: serve via dedicated endpoint with extension
            _raw_icon = p.get("icon_url") or ""
            if _raw_icon.startswith("data:"):
                _icon_mime = _raw_icon.split(":")[1].split(";")[0] if ":" in _raw_icon else ""
                _icon_ext = _MIME_TO_EXT.get(_icon_mime, "png")
                icon = f"{public_base}/catalog/api/plugins/{p['slug']}/icon.{_icon_ext}"
            elif _raw_icon or p.get("icon_path"):
                icon = f"{public_base}/catalog/api/plugins/{p['slug']}/icon"
            else:
                icon = None
            plugins.append({
                "id": p["id"],
                "slug": p["slug"], "name": p["name"], "intent": p.get("intent") or "",
                "device_type": p["device_type"], "category": p.get("category") or "",
                "publisher": p.get("publisher") or "DNUM",
                "maturity": p.get("maturity") or "release",
                "maturity_label": maturity_labels.get(p.get("maturity"), "Stable"),
                "access_mode": p.get("access_mode") or "open",
                "icon_url": icon or None,
                "latest_version": p.get("latest_version"),
                "general_version": p.get("general_version"),
                "install_count": p.get("install_count") or 0,
                "key_features": kf,
                "source_url": p.get("source_url"),
                "detail_url": f"{public_base}/catalog/{p['slug']}",
                "download_url": f"{public_base}/catalog/{p['slug']}/download",
            })
        return JSONResponse(
            {"plugins": plugins, "total": len(plugins),
             "generated_at": datetime.now(UTC).isoformat()},
            headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=300"},
        )
    finally:
        conn.close()


@app.get("/catalog/api/plugins/{slug}")
def api_public_plugin_detail(slug: str, exp: str | None = None):
    """JSON public — plugin detail for external integration.

    ``?exp=<tag>`` ajoute la clé ``experiments`` : les versions de la branche
    portant ce tag, avec leurs questions testées. Symétrique de la page HTML
    ``/catalog/<slug>?exp=<tag>`` et gaté par la même barrière — rien n'est exposé
    sans le tag, et la réponse SANS ``exp`` est inchangée. Sert à outiller les
    testeurs (script d'installation, tableau de bord de branche) sans leur imposer
    de gratter le HTML.
    """
    public_base = (os.getenv("PUBLIC_BASE_URL") or "").rstrip("/")
    db_url = _db_url_bootstrap() or _db_url()
    if not psycopg2 or not db_url:
        raise HTTPException(404)
    conn = psycopg2.connect(db_url)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM plugins WHERE slug = %s AND status = 'active'", (slug,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(404)
            cols = [d[0] for d in cur.description]
            p = dict(zip(cols, row, strict=False))
            # Latest version
            cur.execute("""
                SELECT version, release_notes FROM plugin_versions
                WHERE plugin_id = %s AND status = 'published'
                ORDER BY published_at DESC LIMIT 1
            """, (p["id"],))
            vrow = cur.fetchone()
            general_version = _general_version(cur, p["id"])
            cur.execute("SELECT COUNT(DISTINCT client_uuid) FROM plugin_installations WHERE plugin_id=%s AND status='active'", (p["id"],))
            installs = cur.fetchone()[0]
            exp_rows = []
            if exp:
                cur.execute("""
                    SELECT version, tag, hypotheses, release_notes
                    FROM plugin_versions
                    WHERE plugin_id = %s AND status = 'experimental' AND tag = %s
                    ORDER BY published_at DESC NULLS LAST
                """, (p["id"], exp))
                exp_rows = cur.fetchall()
        kf = p.get("key_features") or []
        if isinstance(kf, str):
            kf = json.loads(kf)
        maturity_labels = {"dev":"Dev","alpha":"Alpha","beta":"Beta","pre-release":"Pre-release","release":"Stable"}
        # Icon: serve via dedicated endpoint with extension
        _raw_icon = p.get("icon_url") or ""
        if _raw_icon.startswith("data:"):
            _icon_mime = _raw_icon.split(":")[1].split(";")[0] if ":" in _raw_icon else ""
            _icon_ext = _MIME_TO_EXT.get(_icon_mime, "png")
            icon = f"{public_base}/catalog/api/plugins/{p['slug']}/icon.{_icon_ext}"
        elif _raw_icon or p.get("icon_path"):
            icon = f"{public_base}/catalog/api/plugins/{p['slug']}/icon"
        else:
            icon = None
        return JSONResponse({
            "id": p["id"],
            "slug": p["slug"], "name": p["name"], "description": p.get("description") or "",
            "intent": p.get("intent") or "", "device_type": p["device_type"],
            "category": p.get("category") or "", "publisher": p.get("publisher") or "DNUM",
            "maturity": p.get("maturity") or "release",
            "maturity_label": maturity_labels.get(p.get("maturity"), "Stable"),
            "access_mode": p.get("access_mode") or "open",
            "icon_url": icon or None,
            "latest_version": vrow[0] if vrow else None,
            "general_version": general_version,
            "changelog_summary": (vrow[1] or "")[:200] if vrow else "",
            "install_count": installs,
            "key_features": kf, "source_url": p.get("source_url"),
            "homepage_url": p.get("homepage_url"), "support_email": p.get("support_email"),
            "doc_url": p.get("doc_url"),
            "license": p.get("license"),
            "detail_url": f"{public_base}/catalog/{p['slug']}",
            "download_url": f"{public_base}/catalog/{p['slug']}/download",
            # Clé ABSENTE sans ?exp= : la réponse par défaut reste identique à
            # celle d'avant, et rien ne trahit l'existence d'une branche.
            **({"experiments": [
                {"version": _v, "tag": _t,
                 "hypotheses": _jsonb_list(_h),
                 "release_notes": _n or "",
                 "download_url": f"{public_base}/catalog/{p['slug']}/download/"
                                 f"{p['slug']}-{_v}.{_DEVICE_TYPE_EXT.get(p['device_type'], 'bin')}"}
                for _v, _t, _h, _n in exp_rows
            ]} if exp else {}),
        }, headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=300"})
    finally:
        conn.close()


_MIME_TO_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/svg+xml": "svg", "image/webp": "webp"}
_EXT_TO_MIME = {v: k for k, v in _MIME_TO_EXT.items()}


def _resolve_plugin_icon(slug: str) -> tuple[bytes, str] | None:
    """Return (raw_bytes, mime) for a plugin icon, or None."""
    db_url = _db_url_bootstrap() or _db_url()
    if not psycopg2 or not db_url:
        return None
    icon_url = None
    pool_ctx = _pooled_conn()
    if pool_ctx is not None:
        try:
            with pool_ctx as pconn:
                with pconn.cursor() as cur:
                    cur.execute("SELECT icon_url FROM plugins WHERE slug = %s AND status = 'active'", (slug,))
                    row = cur.fetchone()
                    if row:
                        icon_url = row[0]
        except Exception:
            pass
    else:
        try:
            conn = psycopg2.connect(db_url)
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("SELECT icon_url FROM plugins WHERE slug = %s AND status = 'active'", (slug,))
                row = cur.fetchone()
                if row:
                    icon_url = row[0]
            conn.close()
        except Exception:
            pass
    if not icon_url or not icon_url.startswith("data:"):
        return None
    try:
        header, b64data = icon_url.split(",", 1)
        mime = header.split(":")[1].split(";")[0]
        raw = base64.b64decode(b64data)
        return raw, mime
    except Exception:
        return None


@app.get("/catalog/api/plugins/{slug}/icon.{ext}")
def api_public_plugin_icon_ext(slug: str, ext: str):
    """Serve plugin icon with explicit extension (icon.png, icon.jpg, etc.)."""
    result = _resolve_plugin_icon(slug)
    if not result:
        raise HTTPException(404, "Icon not found")
    raw, mime = result
    return Response(content=raw, media_type=_EXT_TO_MIME.get(ext, mime),
                    headers={"Cache-Control": "public, max-age=86400",
                             "Access-Control-Allow-Origin": "*"})


@app.get("/catalog/api/plugins/{slug}/icon")
def api_public_plugin_icon(slug: str):
    """Serve plugin icon (redirects to versioned URL with extension)."""
    result = _resolve_plugin_icon(slug)
    if not result:
        raise HTTPException(404, "Icon not found")
    _, mime = result
    ext = _MIME_TO_EXT.get(mime, "png")
    return RedirectResponse(f"/catalog/api/plugins/{slug}/icon.{ext}",
                            status_code=301,
                            headers={"Cache-Control": "public, max-age=86400"})


@app.get("/catalog/api/status")
def api_catalog_status():
    """Public status endpoint for catalog availability banner."""
    services = {}
    for name, check_fn in [
        ("api", lambda: "ok"),
        ("database", lambda: (psycopg2.connect(_db_url_bootstrap() or _db_url()).close() or "ok") if psycopg2 else "skip"),
    ]:
        try:
            check_fn()
            services[name] = "ok"
        except Exception:
            services[name] = "error"
    all_ok = all(v == "ok" for v in services.values())
    return JSONResponse({
        "status": "ok" if all_ok else "degraded",
        "status_label": "Tous les services sont operationnels" if all_ok else "Service degrade",
        "services": services,
    }, headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=30"})


# ─── Monitoring Endpoints ────────────────────────────────────────────────

@app.get("/ops/health/full")
def ops_health_full():
    """Detailed health for Grafana/alerting."""
    import time as _time
    import urllib.request as urlreq

    checks = {}
    critical_svcs = {"postgres"}

    def _do(name, fn):
        t0 = _time.monotonic()
        try:
            detail = fn()
            checks[name] = {"status": "ok", "latency_ms": round((_time.monotonic()-t0)*1000), "detail": detail}
        except Exception as e:
            checks[name] = {"status": "error", "latency_ms": round((_time.monotonic()-t0)*1000), "detail": str(e)[:100]}

    db_url = _db_url_bootstrap() or _db_url()
    if psycopg2 and db_url:
        def _db():
            c = psycopg2.connect(db_url)
            c.cursor().execute("SELECT 1")
            c.close()
            return "ok"
        _do("postgres", _db)

    # Keycloak: probe the endpoint the app ACTUALLY uses for token validation —
    # the JWKS URL (DM_AUTH_JWKS_URL) reached via the WireGuard relay proxy, with
    # fallbacks. The public KEYCLOAK_ISSUER_URL is unreachable from inside the
    # cluster (egress blocked) and lacks the /realms/{realm} segment, so probing
    # it gave a permanent false "error". See ADR DGX §2/§3.
    admin_issuer = os.getenv("ADMIN_OIDC_ISSUER_URL", "").rstrip("/")
    public_issuer = os.getenv("KEYCLOAK_ISSUER_URL", "").rstrip("/")
    kc_probe = (
        os.getenv("DM_AUTH_JWKS_URL", "")
        or (f"{admin_issuer}/.well-known/openid-configuration" if admin_issuer else "")
        or (f"{public_issuer}/.well-known/openid-configuration" if public_issuer else "")
    )
    if kc_probe:
        _do("keycloak", lambda: (urlreq.urlopen(kc_probe, timeout=5).close() or "ok"))

    llm_url = os.getenv("LLM_BASE_URL", "")
    if llm_url:
        _do("llm", lambda: (urlreq.urlopen(urlreq.Request(f"{llm_url.rstrip('/')}/models",
             headers={"Authorization": f"Bearer {os.getenv('LLM_API_TOKEN','')}"}), timeout=10).close() or "ok"))

    # Relay: the relay-assistant K8s Service listens on port 80 (targetPort 8080).
    # Probing :8080 directly bypassed the Service and timed out (false "error").
    # Variable vide = relais non déployé (prod) : omis, comme keycloak et llm non
    # configurés — sinon urlopen("/healthz") rendait le statut global « degraded ».
    from app.services import relay_assistant
    relay_healthz = relay_assistant.healthz_url()
    if relay_healthz:
        _do("relay", lambda: (urlreq.urlopen(relay_healthz, timeout=3).close() or "ok"))

    # La chaîne du relais servi par l'api (api → proxy de sortie → upstream), une entrée
    # par cible configurée. C'est elle qui dit si ORION / le proxy de prod laisse passer.
    # Résultat gardé 15 s par app.services.relay_probe : pas de martèlement du proxy.
    # Route publique : le détail dit « par le proxy » sans en donner l'adresse.
    from app.services import relay_probe
    for _cible, _res in relay_probe.sonder_toutes()["cibles"].items():
        checks[f"relay-chain:{_cible}"] = {"status": _res["status"], "latency_ms": _res["latency_ms"],
                                           "detail": relay_probe.detail_public(_res)}

    has_critical = any(checks.get(s, {}).get("status") == "error" for s in critical_svcs)
    has_any_err = any(v.get("status") == "error" for v in checks.values())
    global_status = "error" if has_critical else ("degraded" if has_any_err else "ok")

    return JSONResponse({
        "status": global_status,
        "checked_at": datetime.now(UTC).isoformat(),
        "services": checks,
    })


@app.get("/ops/relay/probe")
def ops_relay_probe(request: Request):
    """La chaîne du relais vue depuis l'api : api → proxy de sortie → chaque upstream.

    Cluster-internal, gardée par le jeton de service comme /internal/config/state :
    X-Internal-Token comparé en temps constant à DM_QUEUE_ADMIN_TOKEN, refus si le jeton
    n'est pas configuré. Le résultat (gardé 15 s) nomme l'hôte:port du proxy mais ni URL
    d'upstream ni identifiant. La page /admin/debug l'appelle sur le Service interne de
    l'api : c'est l'api qui a le proxy de sortie, pas l'admin.
    """
    expected = os.getenv("DM_QUEUE_ADMIN_TOKEN", "")
    provided = request.headers.get("X-Internal-Token", "")
    if not expected or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="unauthorized")
    from app.services import relay_probe
    res = relay_probe.sonder_toutes()
    return JSONResponse({**res, "cibles": {c: {**v, "detail_complet": relay_probe.detail_complet(v)}
                                           for c, v in res["cibles"].items()}})


@app.get("/ops/tools/secrets")
def ops_tools_secrets(request: Request):
    """Secrets du relais d'outils vus depuis l'api : pour chaque service, la variable
    désignée, si elle est admise et si elle est renseignée. Jamais de valeur.

    Même garde que /ops/relay/probe. La page /admin/debug l'appelle : c'est l'api qui
    porte les secrets des amonts, pas forcément le pod d'administration.
    """
    expected = os.getenv("DM_QUEUE_ADMIN_TOKEN", "")
    provided = request.headers.get("X-Internal-Token", "")
    if not expected or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="unauthorized")
    from app.tools import registry as tools_registry
    return JSONResponse({"secrets": tools_registry.etat_secrets()})


@app.get("/ops/metrics")
def ops_metrics():
    """Prometheus text exposition format."""
    lines = []
    # Service checks (reuse health/full logic inline)
    db_url = _db_url_bootstrap() or _db_url()
    db_ok = 0
    if psycopg2 and db_url:
        try:
            c = psycopg2.connect(db_url)
            c.cursor().execute("SELECT 1")
            c.close()
            db_ok = 1
        except Exception:
            pass
    lines += ["# HELP dm_service_up Service health (1=ok, 0=error)", "# TYPE dm_service_up gauge",
              f"dm_service_up{{service=\"postgres\"}} {db_ok}"]

    # Business metrics
    if psycopg2 and db_url:
        try:
            conn = psycopg2.connect(db_url)
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute("SELECT COUNT(DISTINCT client_uuid) FROM provisioning WHERE status='ENROLLED'")
            enrolled = cur.fetchone()[0]
            cur.execute("SELECT COUNT(DISTINCT client_uuid) FROM device_connections WHERE created_at > NOW() - INTERVAL '7 days'")
            active = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM queue_jobs WHERE status='pending'")
            pending = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM queue_job_dead_letters")
            dead = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM campaigns WHERE status='active'")
            campaigns = cur.fetchone()[0]
            conn.close()
            lines += [
                "# HELP dm_devices_enrolled_total Total enrolled devices", "# TYPE dm_devices_enrolled_total gauge",
                f"dm_devices_enrolled_total {enrolled}",
                "# HELP dm_devices_active_7d Active devices last 7d", "# TYPE dm_devices_active_7d gauge",
                f"dm_devices_active_7d {active}",
                "# HELP dm_queue_pending Pending jobs", "# TYPE dm_queue_pending gauge",
                f"dm_queue_pending {pending}",
                "# HELP dm_queue_dead Dead letters", "# TYPE dm_queue_dead gauge",
                f"dm_queue_dead {dead}",
                "# HELP dm_campaigns_active Active campaigns", "# TYPE dm_campaigns_active gauge",
                f"dm_campaigns_active {campaigns}",
            ]
        except Exception:
            pass

    return Response(content="\n".join(lines) + "\n", media_type="text/plain; version=0.0.4; charset=utf-8")


@app.options("/catalog/api/{path:path}")
def catalog_api_cors():
    return Response(status_code=204, headers={
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "86400",
    })


# ─── Public Catalog HTML Pages ──────────────────────────────────────────

from fastapi.templating import Jinja2Templates as _Jinja2Templates  # noqa: E402 (import local à la section HTML)

_catalog_templates = _Jinja2Templates(
    directory=os.path.join(os.path.dirname(__file__), "catalog", "templates")
)

# Download extensions: .crx triggers Chrome auto-install block, use .zip instead
_DEVICE_TYPE_EXT = {"libreoffice": "oxt", "firefox": "xpi", "chrome": "zip", "edge": "zip", "matisse": "xpi",
                    "pablo": "xpi"}
# Extensions que /catalog/<slug>/download/<filename> sait retirer pour retrouver
# la version. Source unique : catalog_download_file la consomme pour parser,
# _build_update_directive pour construire une URL épinglée qu'elle saura parser.
_CATALOG_KNOWN_EXT = (".oxt", ".xpi", ".crx", ".zip", ".bin")
_SIGNATURE_SUFFIX = ".sig.json"


@app.get("/catalog", response_class=Response)
def catalog_index(request: Request, category: str | None = None):
    """Public HTML — plugin catalog grid."""
    db_url = _db_url_bootstrap() or _db_url()
    if not psycopg2 or not db_url:
        return _catalog_templates.TemplateResponse(request, "catalog_index.html", {
            "request": request, "plugins": [], "categories": [], "current_category": None,
            "total_installs": 0,
        })
    maturity_labels = {"dev": "Dev", "alpha": "Alpha", "beta": "Beta",
                       "pre-release": "Pre-release", "release": "Stable"}
    conn = None
    pool_ctx = _pooled_conn()
    try:
        if pool_ctx is not None:
            conn = pool_ctx.__enter__()
        else:
            conn = psycopg2.connect(db_url)
            conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.id, p.slug, p.name, p.intent, p.device_type, p.category, p.publisher,
                       p.maturity, p.icon_url, p.icon_path, p.key_features,
                       COUNT(DISTINCT pi.client_uuid) FILTER (WHERE pi.status='active') AS install_count,
                       -- « Dernière » au sens de la plus récemment publiée, PAS du plus
                       -- grand libellé : MAX() sur une chaîne classe '0.13.9' au-dessus
                       -- de '0.13.22'. Tant qu'un seul rang est 'published' le défaut ne
                       -- se voit pas, mais promouvoir une expé en main sans déprécier
                       -- l'ancienne (cf. mode opératoire §9.1) crée ce cas — et la fiche
                       -- plugin, elle, ordonne déjà par published_at.
                       (array_agg(pv.version ORDER BY pv.published_at DESC NULLS LAST)
                          FILTER (WHERE pv.status='published'))[1] AS latest_version
                FROM plugins p
                LEFT JOIN plugin_installations pi ON pi.plugin_id = p.id
                LEFT JOIN plugin_versions pv ON pv.plugin_id = p.id
                WHERE p.status = 'active' AND p.visibility IN ('public','internal')
                GROUP BY p.id ORDER BY p.name
            """)
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]
            # La page affiche la version que « Télécharger » sert : la générale
            # (issue #40), pas la dernière publiée (canary éventuel).
            for r in rows:
                r["latest_version"] = _general_version(cur, r["id"])

        # Build category list and filter
        all_categories = sorted({r.get("category") or "" for r in rows} - {""})
        if category:
            rows = [r for r in rows if (r.get("category") or "").lower() == category.lower()]

        plugins = []
        for p in rows:
            kf = p.get("key_features") or []
            if isinstance(kf, str):
                kf = json.loads(kf)
            _raw_icon = p.get("icon_url") or ""
            if _raw_icon.startswith("data:"):
                _icon_mime = _raw_icon.split(":")[1].split(";")[0] if ":" in _raw_icon else ""
                _icon_ext = _MIME_TO_EXT.get(_icon_mime, "png")
                icon = f"/catalog/api/plugins/{p['slug']}/icon.{_icon_ext}"
            elif _raw_icon or p.get("icon_path"):
                icon = f"/catalog/api/plugins/{p['slug']}/icon"
            else:
                icon = None
            plugins.append({
                "slug": p["slug"], "name": p["name"], "intent": p.get("intent") or "",
                "device_type": p.get("device_type") or "",
                "category": p.get("category") or "",
                "publisher": p.get("publisher") or "DNUM",
                "maturity": p.get("maturity") or "release",
                "maturity_label": maturity_labels.get(p.get("maturity"), "Stable"),
                "icon_url": icon,
                "latest_version": p.get("latest_version"),
                "install_count": p.get("install_count") or 0,
                "key_features": kf,
            })
        total_installs = sum(p.get("install_count", 0) for p in plugins)
        return _catalog_templates.TemplateResponse(request, "catalog_index.html", {
            "request": request, "plugins": plugins,
            "categories": all_categories, "current_category": category,
            "total_installs": total_installs,
        })
    finally:
        if pool_ctx is not None:
            pool_ctx.__exit__(None, None, None)
        elif conn is not None:
            conn.close()


_BROWSER_PACKAGE_EXTS = (".crx", ".xpi")


def _artifact_for_requested_ext(cur, plugin_id: int, version: str, artifact_id, requested_ext: str | None):
    """Artefact à servir quand le nom demandé fixe l'extension (issue #268).

    L'artefact primaire d'une version d'extension de navigateur est le dernier
    binaire envoyé (.crx ou .xpi). Un nom en .crx ne doit jamais rendre le .xpi :
    si le primaire n'a pas l'extension demandée, la seule variante de la version
    qui l'a est servie ; plusieurs (une par cible) ou aucune → 404.
    Renvoie l'id d'artefact à servir (inchangé hors de ce cas).
    """
    if requested_ext not in _BROWSER_PACKAGE_EXTS or not artifact_id:
        return artifact_id
    cur.execute("SELECT s3_path FROM artifacts WHERE id = %s", (artifact_id,))
    row = cur.fetchone()
    if row and str(row[0] or "").lower().endswith(requested_ext):
        return artifact_id
    cur.execute("""
        SELECT a.id, a.s3_path FROM plugin_version_artifacts pva
        JOIN plugin_versions pv ON pv.id = pva.plugin_version_id
        JOIN artifacts a ON a.id = pva.artifact_id
        WHERE pv.plugin_id = %s AND pv.version = %s
    """, (plugin_id, version))
    matches = sorted({aid for aid, path in cur.fetchall() if str(path or "").lower().endswith(requested_ext)})
    if len(matches) == 1:
        return matches[0]
    raise HTTPException(
        404, f"Aucun binaire {requested_ext} unique pour la version {version} : "
             "utilisez /updates/<slug>/<cible>.xml (Chrome, Edge) ou .json (Firefox).")


def _serve_plugin_download(slug: str, version_filter: str | None = None, signature_only: bool = False,
                           requested_ext: str | None = None):
    """Resolve and serve a plugin binary. version_filter=None → version générale.

    ``signature_only`` : sert l'enveloppe signée du paquet (ADR-0006) au lieu du
    binaire ; 404 si le paquet n'a pas été signé par ce DM.
    ``requested_ext`` : extension du nom demandé (.crx, .xpi) ; le binaire servi
    l'a toujours (issue #268).
    """
    db_url = _db_url_bootstrap() or _db_url()
    if not psycopg2 or not db_url:
        raise HTTPException(404, "Aucune version disponible")
    conn = None
    pool_ctx = _pooled_conn()
    try:
        if pool_ctx is not None:
            conn = pool_ctx.__enter__()
        else:
            conn = psycopg2.connect(db_url)
            conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT id, device_type FROM plugins WHERE slug = %s AND status = 'active'", (slug,))
            prow = cur.fetchone()
            if not prow:
                raise HTTPException(404, "Plugin introuvable")
            plugin_id, device_type = prow[0], prow[1]

            # Une version précise est servable si publiée, expérimentale (pull
            # opt-in d'un prototype par version/tag) ou dépréciée : publier une
            # version déprécie les autres, or les liens épinglés des directives
            # (update, rollback) et la version générale peuvent la viser. Jamais
            # `draft` ni `yanked`. Sans version : la générale (issue #40).
            wanted = version_filter or _general_version(cur, plugin_id)
            if not wanted:
                raise HTTPException(404, "Aucune version disponible")
            cur.execute("""
                SELECT pv.version, pv.distribution_mode, pv.download_url, pv.artifact_id
                FROM plugin_versions pv
                WHERE pv.plugin_id = %s AND pv.version = %s AND pv.status = ANY(%s)
                LIMIT 1
            """, (plugin_id, wanted, list(_REQUESTABLE_STATUSES)))
            vrow = cur.fetchone()
            if not vrow:
                raise HTTPException(404, "Aucune version disponible")
            version, dist_mode, download_url, artifact_id = vrow
            if dist_mode == "managed":
                artifact_id = _artifact_for_requested_ext(cur, plugin_id, version, artifact_id, requested_ext)

            # Le nom suit le binaire servi : un .xpi d'un plugin « chrome » ne s'appelle pas « .zip ».
            ext = (requested_ext or "").lstrip(".") or _DEVICE_TYPE_EXT.get(device_type, "bin")
            filename = f"{slug}-{version}.{ext}"

            if signature_only:
                envelope = None
                if dist_mode == "managed" and artifact_id:
                    cur.execute("SELECT signature FROM artifacts WHERE id = %s", (artifact_id,))
                    srow = cur.fetchone()
                    envelope = srow[0] if srow else None
                if not isinstance(envelope, dict):
                    raise HTTPException(404, "Ce paquet n'est pas signé par cette instance")
                return JSONResponse(_package_signing.with_current_delegation(envelope),
                                    headers={"Cache-Control": "no-cache"})

            if dist_mode == "managed" and artifact_id:
                cur.execute("SELECT s3_path, checksum FROM artifacts WHERE id = %s", (artifact_id,))
                arow = cur.fetchone()
                if arow and arow[0]:
                    served = _serve_binary_path(arow[0], filename, arow[1], device_type)
                    if served is not None:
                        return served
                raise HTTPException(404, "Fichier binaire introuvable")

            if dist_mode in ("download_link", "store") and download_url:
                return RedirectResponse(download_url, status_code=302)

            raise HTTPException(404, "Aucune version disponible")
    finally:
        if pool_ctx is not None:
            pool_ctx.__exit__(None, None, None)
        elif conn is not None:
            conn.close()


@app.get("/catalog/{slug}/download/{filename}")
def catalog_download_file(slug: str, filename: str):
    """Public — download by filename (e.g. mirai-libreoffice-0.2.1.oxt).

    Variant-aware : si `filename` correspond à un artefact de variante
    (plugin_version_artifacts, ex. iassistant-direct-browser-1.0.0-chromium-scaleway.crx),
    sert CE binaire ; sinon retombe sur l'artefact primaire de la version.
    """
    # « <fichier>.sig.json » : enveloppe signée du paquet (ADR-0006), servie à
    # côté du binaire pour qui installe à la main et veut vérifier.
    signature_only = filename.endswith(_SIGNATURE_SUFFIX)
    if signature_only:
        filename = filename[:-len(_SIGNATURE_SUFFIX)]
        variant_signature = _variant_signature_by_filename(slug, filename)
        if variant_signature is not None:
            return JSONResponse(_package_signing.with_current_delegation(variant_signature),
                                headers={"Cache-Control": "no-cache"})
    else:
        served = _serve_variant_by_filename(slug, filename)
        if served is not None:
            return served
    # Strip known extensions, then remove slug prefix to get version
    base = filename
    requested_ext = None
    for ext in _CATALOG_KNOWN_EXT:
        if base.endswith(ext):
            base = base[:-len(ext)]
            requested_ext = ext
            break
    version = base.removeprefix(f"{slug}-") if base.startswith(f"{slug}-") else base
    version_filter = version if version != filename else None
    # Un nom en .crx / .xpi fixe le binaire attendu (issue #268) ; les autres
    # extensions gardent l'appel historique.
    extra = {"requested_ext": requested_ext} if requested_ext in _BROWSER_PACKAGE_EXTS else {}
    if signature_only:
        return _serve_plugin_download(slug, version_filter=version_filter, signature_only=True, **extra)
    return _serve_plugin_download(slug, version_filter=version_filter, **extra)


@app.get("/catalog/{slug}/download")
def catalog_download(slug: str, tag: str | None = None):
    """Public — redirect to latest version with proper filename.

    Sans ``tag`` : la version générale (issue #40), ce que tout le monde reçoit.
    Avec ``tag`` : dernière version expérimentale portant ce tag (branche RC /
    prototype) — pull opt-in. La version exacte reste dans le nom de fichier.
    """
    db_url = _db_url_bootstrap() or _db_url()
    if not psycopg2 or not db_url:
        raise HTTPException(404, "Aucune version disponible")
    conn = None
    pool_ctx = _pooled_conn()
    try:
        if pool_ctx is not None:
            conn = pool_ctx.__enter__()
        else:
            conn = psycopg2.connect(db_url)
            conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT id, device_type FROM plugins WHERE slug = %s AND status = 'active'", (slug,))
            prow = cur.fetchone()
            if not prow:
                raise HTTPException(404, "Plugin introuvable")
            plugin_id, device_type = prow[0], prow[1]
            if tag:
                cur.execute("""
                    SELECT pv.version FROM plugin_versions pv
                    WHERE pv.plugin_id = %s AND pv.tag = %s
                      AND pv.status IN ('published','experimental')
                    ORDER BY pv.published_at DESC NULLS LAST LIMIT 1
                """, (plugin_id, tag))
                vrow = cur.fetchone()
                version = vrow[0] if vrow else None
            else:
                version = _general_version(cur, plugin_id)
            if not version:
                raise HTTPException(404, "Aucune version disponible")
            ext = _DEVICE_TYPE_EXT.get(device_type, "bin")
            # Compteur de téléchargements (export parc) — best-effort AVANT le
            # 302 : un échec d'insert ne doit jamais casser le téléchargement.
            try:
                cur.execute(
                    "INSERT INTO download_events (plugin_slug, version_tag, via) "
                    "VALUES (%s, %s, 'catalog')",
                    (slug, version),
                )
            except Exception:
                logger.debug("download_events insert failed (best-effort)", exc_info=True)
            return RedirectResponse(
                f"/catalog/{slug}/download/{slug}-{version}.{ext}",
                status_code=302,
            )
    finally:
        if pool_ctx is not None:
            pool_ctx.__exit__(None, None, None)
        elif conn is not None:
            conn.close()


@app.get("/catalog/{slug}/updates.xml")
def catalog_updates_xml(request: Request, slug: str):
    """Chrome/Edge Omaha-style update manifest for self-hosted extensions.

    Extensions with "update_url" in manifest.json point here.
    Chrome periodically polls this endpoint and auto-updates if a newer
    version is available.  The codebase URL points to the .crx download
    (Chrome's own updater accepts .crx from whitelisted update_url sources).
    """
    db_url = _db_url_bootstrap() or _db_url()
    if not psycopg2 or not db_url:
        raise HTTPException(404, "Plugin not found")
    conn = None
    pool_ctx = _pooled_conn()
    try:
        if pool_ctx is not None:
            conn = pool_ctx.__enter__()
        else:
            conn = psycopg2.connect(db_url)
            conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.id, p.slug, p.extension_id
                FROM plugins p WHERE p.slug = %s AND p.status = 'active'
            """, (slug,))
            prow = cur.fetchone()
            if not prow:
                raise HTTPException(404, "Plugin introuvable")
            plugin_id = prow[0]
            extension_id = prow[2] if len(prow) > 2 else None

            # Version générale (issue #40) : Chrome installe sans demander, la
            # dernière publiée partirait sur tout le parc.
            version = _general_version(cur, plugin_id)
            if not version:
                raise HTTPException(404, "Aucune version publiee")

            # Codebase absolu sur PUBLIC_BASE_URL (jamais l'en-tête Host).
            base = _native_public_base("updates.xml", slug)
            codebase = f"{base}/catalog/{slug}/download/{slug}-{version}.crx"

            # Chrome ignore une réponse dont l'appid n'est pas l'identifiant de
            # l'extension : celui de la fiche (lu dans le paquet à l'import, ou
            # saisi), sinon le slug, comme /updates/{slug}/{cible}.xml.
            appid = extension_id or slug

            xml = f"""<?xml version='1.0' encoding='UTF-8'?>
<gupdate xmlns='http://www.google.com/update2/response' protocol='2.0'>
  <app appid='{appid}'>
    <updatecheck codebase='{codebase}' version='{version}' />
  </app>
</gupdate>"""
            return Response(content=xml, media_type="application/xml")
    finally:
        if pool_ctx is not None:
            pool_ctx.__exit__(None, None, None)
        elif conn is not None:
            conn.close()


_LO_UPDATE_NS = "http://openoffice.org/extensions/update/2006"


def _xml_attr(value) -> str:
    """Valeur d'attribut XML entre guillemets : html.escape couvre & < > " '
    (références de caractères valides en XML), sans passer par xml.sax."""
    return '"' + html.escape(str(value), quote=True) + '"'


# ─── Version générale (issue #40) ─────────────────────────────────────────
# « Publiée » = disponible pour des campagnes ; « générale » = destinée à tout le
# parc. Tout canal que le logiciel lit SEUL, sans identité du poste (feed
# LibreOffice, manifestes Chromium et Gecko, téléchargement sans version),
# n'annonce que la générale : publier une version ne la diffuse plus. Le ciblage
# (cohortes, canary, expérimentations) passe par la directive de /config, dont
# les liens sont épinglés sur la version exacte.

# Conditions de _serve_plugin_download, en SQL (alias pv / a) : `managed` exige
# un artefact enregistré avec un `s3_path` ; `download_link`/`store` une URL. La
# présence physique du fichier n'est pas vérifiée ici.
_SERVABLE_PV_SQL = """((pv.distribution_mode = 'managed'
          AND a.s3_path IS NOT NULL AND a.s3_path <> '')
         OR (pv.distribution_mode IN ('download_link','store')
             AND pv.download_url IS NOT NULL AND pv.download_url <> ''))"""

# Statuts sous lesquels une version désignée explicitement reste servie :
# publier une version déprécie les autres, donc la générale ou la cible d'une
# campagne peut être `deprecated`. Jamais `draft` ni `yanked` (retirée).
_PINNABLE_STATUSES = ("published", "deprecated")
_REQUESTABLE_STATUSES = ("published", "experimental", "deprecated")

# Paramètre ?version= du feed : un libellé de version, rien d'autre.
_VERSION_PARAM_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,49}")

_general_version_column_warned = False


def _latest_servable_version(cur, plugin_id: int) -> str | None:
    """Dernière version `published` dont le binaire est servable, ou None.

    Annoncer une version sans binaire (publiée avant la fin de l'upload de son
    artefact) ferait échouer l'installation sur tout le parc, en boucle et sans
    que le DM le voie : les canaux natifs sont anonymes.
    """
    cur.execute(f"""
        SELECT pv.version FROM plugin_versions pv
        LEFT JOIN artifacts a ON a.id = pv.artifact_id
        WHERE pv.plugin_id = %s AND pv.status = 'published'
          AND {_SERVABLE_PV_SQL}
        ORDER BY pv.published_at DESC NULLS LAST LIMIT 1
    """, (plugin_id,))
    row = cur.fetchone()
    return str(row[0]) if row else None


def _general_version_id(cur, plugin_id: int) -> int | None:
    """plugins.general_version_id, ou None s'il n'est pas posé.

    Tolère la colonne absente (pods 0.9.20 démarrés avant l'application du
    schéma) : repli sur la dernière publiée, comportement d'avant l'issue #40.
    Les connexions sont en autocommit, l'erreur n'empoisonne pas la suite.
    """
    global _general_version_column_warned
    try:
        cur.execute("SELECT general_version_id FROM plugins WHERE id = %s", (plugin_id,))
    except Exception as exc:
        # Seule la colonne absente (SQLSTATE 42703) justifie le repli : une
        # autre erreur (timeout, annulation) ne doit pas faire servir la
        # dernière publiée à la place de la générale.
        if getattr(exc, "pgcode", None) != "42703":
            raise
        if not _general_version_column_warned:
            _general_version_column_warned = True
            logger.warning("version générale illisible (schéma pas à jour ?) : %s", exc)
        return None
    row = cur.fetchone()
    return row[0] if row else None


def _servable_version(cur, plugin_id: int, version: str, statuses: tuple) -> str | None:
    """`version` si elle existe pour ce plugin, a l'un des `statuses` et un
    binaire servable ; sinon None."""
    cur.execute(f"""
        SELECT pv.version FROM plugin_versions pv
        LEFT JOIN artifacts a ON a.id = pv.artifact_id
        WHERE pv.plugin_id = %s AND pv.version = %s AND pv.status = ANY(%s)
          AND {_SERVABLE_PV_SQL}
        LIMIT 1
    """, (plugin_id, version, list(statuses)))
    row = cur.fetchone()
    return str(row[0]) if row else None


def _general_version(cur, plugin_id: int) -> str | None:
    """Version que les canaux natifs annoncent à tout le parc.

    Générale posée : elle seule, si elle reste servable (`published` ou
    `deprecated`) ; sinon None — jamais de repli qui diffuserait une autre
    version que celle choisie par l'admin. Non posée : dernière publiée
    servable.
    """
    gid = _general_version_id(cur, plugin_id)
    if gid is None:
        return _latest_servable_version(cur, plugin_id)
    cur.execute(f"""
        SELECT pv.version FROM plugin_versions pv
        LEFT JOIN artifacts a ON a.id = pv.artifact_id
        WHERE pv.id = %s AND pv.plugin_id = %s AND pv.status = ANY(%s)
          AND {_SERVABLE_PV_SQL}
    """, (gid, plugin_id, list(_PINNABLE_STATUSES)))
    row = cur.fetchone()
    if row:
        return str(row[0])
    logger.warning("version générale %s du plugin %s non servable : canaux natifs muets",
                   gid, plugin_id)
    return None


def _native_public_base(channel: str, slug: str) -> str:
    """PUBLIC_BASE_URL pour un canal natif, ou 503.

    Jamais d'URL dérivée de l'en-tête Host, que rien ne valide, sur une route
    anonyme qui dit au logiciel où prendre le binaire à installer. Le logiciel
    lit le 503 comme « pas de mise à jour ».
    """
    base = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if not base:
        logger.warning("%s: PUBLIC_BASE_URL vide — canal refusé (503) pour %s", channel, slug)
        raise HTTPException(503, "PUBLIC_BASE_URL non configurée")
    return base


@app.get("/catalog/{slug}/update.xml")
def catalog_libreoffice_update_xml(slug: str, version: str | None = None):
    """Feed de mise à jour natif LibreOffice pour un plugin `.oxt`.

    C'est le document que désigne le bloc <update-information> du
    description.xml de l'OXT : racine <description> dans le namespace
    update/2006, avec <identifier>, <version> et <update-download>.

    Public et anonyme : LibreOffice l'interroge avec sa propre pile HTTP, sans
    relay-headers ni UUID client — pas de cohorte ni de canary ici, le ciblage
    reste porté par la directive `update` de /config. Sans paramètre, annonce
    la version générale (_general_version, issue #40) avec l'URL versionnée de
    l'OXT. L'identifiant OXT est `plugins.extension_id`. Ne pas confondre avec
    /catalog/{slug}/updates.xml, le manifeste Chromium.

    ``?version=X`` : le plugin réécrit l'adresse du feed dans son
    description.xml avec sa cible (directive de /config) ou sa version
    installée ; le feed confirme alors exactement X si elle est servable
    (`published`, `experimental` ou `deprecated`). Chaque poste ne voit ainsi
    que sa propre cible, ni le clic « Vérifier les mises à jour » ni la
    vérification hebdomadaire de LibreOffice ne diffusent autre chose.

    X lisible mais pas servable ici (poste en avance, paquet installé hors du
    DM, version retirée) : 200, le feed annonce X lui-même SANS
    <update-download> (issue #273). Un 404 s'affichait chez l'agent en boîte
    « Erreur … n'existe pas » ; à version égale, LibreOffice conclut « aucune
    mise à jour », et sans lien de téléchargement il ne peut rien installer
    d'autre que ce qu'il a. Restent en 404 les vraies erreurs de configuration
    (plugin inconnu ou non LibreOffice, identifiant OXT vide), en 400 un
    paramètre illisible.

    URL bâtie sur PUBLIC_BASE_URL uniquement (_native_public_base).
    """
    if version is not None and not _VERSION_PARAM_RE.fullmatch(version):
        raise HTTPException(400, "Paramètre version invalide")
    base = _native_public_base("update.xml", slug)

    def _q(cur):
        cur.execute(
            "SELECT id, device_type, extension_id FROM plugins WHERE slug = %s AND status = 'active'",
            (slug,),
        )
        prow = cur.fetchone()
        if not prow or prow[1] != "libreoffice":
            raise HTTPException(404, "Plugin LibreOffice introuvable")
        plugin_id, _device_type, extension_id = prow
        if not extension_id:
            logger.warning(
                "update.xml: plugins.extension_id vide pour %s — renseigner l'identifiant OXT "
                "sur la fiche plugin (ex. fr.gouv.interieur.mirai)", slug)
            raise HTTPException(404, "Identifiant d'extension non renseigné")
        if version is not None:
            announced = _servable_version(cur, plugin_id, version, _REQUESTABLE_STATUSES)
            if announced is None:
                # Rien à annoncer pour ce poste : sa propre version, sans binaire.
                return str(extension_id), version, False
        else:
            announced = _general_version(cur, plugin_id)
        if announced is None:
            raise HTTPException(404, "Aucune version à annoncer")
        return str(extension_id), announced, True

    extension_id, announced, servable = _with_bootstrap_cursor(_q)
    download_block = ""
    if servable:
        download = f"{base}/catalog/{slug}/download/{slug}-{quote(announced, safe='')}.oxt"
        download_block = (
            "  <update-download>\n"
            f"    <src xlink:href={_xml_attr(download)}/>\n"
            "  </update-download>\n"
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<description xmlns="{_LO_UPDATE_NS}"\n'
        '             xmlns:xlink="http://www.w3.org/1999/xlink">\n'
        f"  <identifier value={_xml_attr(extension_id)}/>\n"
        # Écriture numérique d'une pré-version : LibreOffice rangerait « X.Y.Z-rc.N »
        # après « X.Y.Z » et la reproposerait sans fin. Le fichier garde le numéro du DM.
        f"  <version value={_xml_attr(_libreoffice_numeric_version(announced) or announced)}/>\n"
        f"{download_block}"
        "</description>\n"
    )
    return Response(
        content=xml,
        media_type="text/xml; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


# ─── Auto-update multi-format / multi-cible (DM-4) ────────────────────────
# Le DM GÉNÈRE les manifests (le producteur fournit version/changelog/binaire via
# le pipeline catalogue). .xml = gupdate (Chromium: Chrome/Edge/Brave/Opera),
# .json = manifest Mozilla (Gecko: Firefox/Thunderbird). platform_variant encode
# "<engine>-<target>" (ex. chromium-scaleway, gecko-dgx).
_UPDATE_ENGINE_BY_EXT = {"xml": "chromium", "json": "gecko"}


def _with_bootstrap_cursor(fn):
    """Ouvre une connexion (pool ou directe) et exécute fn(cur). Renvoie son résultat."""
    db_url = _db_url_bootstrap() or _db_url()
    if not psycopg2 or not db_url:
        raise HTTPException(404, "Indisponible")
    conn = None
    pool_ctx = _pooled_conn()
    try:
        if pool_ctx is not None:
            conn = pool_ctx.__enter__()
        else:
            conn = psycopg2.connect(db_url)
            conn.autocommit = True
        with conn.cursor() as cur:
            return fn(cur)
    finally:
        if pool_ctx is not None:
            pool_ctx.__exit__(None, None, None)
        elif conn is not None:
            conn.close()


# ─── Vérification du cache disque au service (issue #5) ──────────────────
# `s3_path` est indexé par NUMÉRO DE VERSION : republier le même numéro met à
# jour `artifacts.checksum` — que /config annonce — sans toucher au blob caché
# sur chaque pod API. Le pod sert alors l'ancien binaire, le client rejette en
# « checksum mismatch » et boucle. On vérifie donc au moment de servir : chaque
# pod se répare seul, au premier téléchargement qui suit le ré-upload, sans
# aucune invalidation distribuée à coordonner.
#
# Mémoïsation du hash par (chemin, mtime_ns, taille) : tant que le fichier n'a
# pas bougé sur disque, son hash n'a pas bougé non plus — hacher 5 Mo à chaque
# téléchargement serait inutilement cher. Un dictionnaire de processus suffit :
# il se vide au redémarrage, ce qui est le comportement voulu (le cache disque
# du pod est reconstruit au même moment). Pas de cache partagé, pas d'index sur
# disque : ce serait un état de plus à maintenir pour gagner des millisecondes.
# La table `artifacts` ne stocke pas la taille du binaire : le garde-fou « la
# taille d'abord » n'est pas disponible sans migration, la mémoïsation porte
# donc seule le coût.
_BINARY_HASH_CACHE: dict[tuple[str, int, int], str] = {}
_BINARY_HASH_LOCK = threading.Lock()
_BINARY_HASH_CACHE_MAX = 512


def _normalize_checksum(value: str | None) -> str | None:
    """« sha256:<hex> » ou « <hex> » → « sha256:<hex> » minuscule.

    Renvoie None pour tout ce qui n'est pas un sha256 reconnaissable (colonne
    NULL, ancien format exotique) : on ne peut pas comparer, donc on ne
    prétendra pas qu'il y a divergence.
    """
    if not value:
        return None
    candidate = str(value).strip().lower()
    if candidate.startswith("sha256:"):
        candidate = candidate[len("sha256:"):]
    if len(candidate) != 64 or any(c not in "0123456789abcdef" for c in candidate):
        return None
    return f"sha256:{candidate}"


def _file_checksum(path: str) -> str | None:
    """« sha256:<hex> » du fichier local, mémoïsé par (chemin, mtime, taille).

    None si le fichier est illisible ou absent."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_mtime_ns, st.st_size)
    with _BINARY_HASH_LOCK:
        cached = _BINARY_HASH_CACHE.get(key)
    if cached:
        return cached
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    value = "sha256:" + digest.hexdigest()
    with _BINARY_HASH_LOCK:
        if len(_BINARY_HASH_CACHE) >= _BINARY_HASH_CACHE_MAX:
            _BINARY_HASH_CACHE.clear()
        _BINARY_HASH_CACHE[key] = value
    return value


def _local_cache_is_serveable(s3_path: str, checksum_attendu: str | None) -> bool:
    """Le binaire caché correspond-il au checksum en base ? Répare sinon.

    True s'il peut être servi (concordant, ou checksum inconnu — on ne casse
    pas un téléchargement qui marche au prétexte qu'on ne peut pas le
    vérifier). False si la divergence persiste après éviction et re-pull : le
    point d'appel rendra un 404, échec franc préférable à une boucle de
    « checksum mismatch » côté client.
    """
    attendu = _normalize_checksum(checksum_attendu)
    if not attendu:
        logger.debug("serve_binary: aucun checksum exploitable pour %s — servi sans vérification", s3_path)
        return True

    sur_disque = _file_checksum(s3_path)
    if sur_disque == attendu:
        return True

    logger.warning("serve_binary: cache périmé pour %s (attendu %s, sur disque %s) — éviction et re-pull",
                   s3_path, attendu, sur_disque)
    try:
        os.remove(s3_path)
    except OSError as exc:
        logger.warning("serve_binary: éviction impossible de %s : %s", s3_path, exc)
    try:
        _pull_binary_from_admin(s3_path)
    except Exception as exc:
        logger.warning("serve_binary: re-pull de %s échoué : %s", s3_path, exc)

    obtenu = _file_checksum(s3_path)
    if obtenu == attendu:
        logger.info("serve_binary: cache réparé pour %s", s3_path)
        return True
    logger.error("serve_binary: divergence persistante pour %s (attendu %s, obtenu %s) — rien n'est servi",
                 s3_path, attendu, obtenu)
    return False


# Les plugins de navigateur. Le .xpi de Matisse et de Pablo (Thunderbird) n'en est pas : Firefox ne
# saurait qu'en faire, il se télécharge.
_BROWSER_DEVICE_TYPES = ("firefox", "chrome", "edge")
_XPI_MEDIA_TYPE = "application/x-xpinstall"


def _serve_binary_path(s3_path: str, filename: str, checksum_attendu: str | None = None,
                       device_type: str | None = None):
    """Sert un binaire — depuis le disque (pull-on-miss) en mode local, sinon
    directement depuis S3 (présignée ou proxy), sans jamais toucher le disque.

    `checksum_attendu` (colonne `artifacts.checksum`, nullable) est optionnel :
    fourni, le cache disque est vérifié avant d'être servi (cf. issue #5) ;
    absent, le comportement est celui d'avant. Sans effet hors mode local, où
    aucun cache disque n'existe.

    Le .xpi d'un plugin de navigateur (`device_type`) part avec le type que
    Firefox attend, sans « attachment » : sinon il le télécharge au lieu de
    proposer de l'installer.
    """
    if not s3_path:
        return None
    installable = (device_type in _BROWSER_DEVICE_TYPES
                   and os.path.basename(s3_path).lower().endswith(".xpi"))
    disposition = f'{"inline" if installable else "attachment"}; filename="{filename}"'

    if settings.binaries_mode == "local":
        if not os.path.isfile(s3_path):
            try:
                _pull_binary_from_admin(s3_path)
            except Exception:
                pass
        if os.path.isfile(s3_path):
            if not _local_cache_is_serveable(s3_path, checksum_attendu):
                return None
            return FileResponse(s3_path, filename=filename,
                                media_type=_XPI_MEDIA_TYPE if installable else "application/octet-stream",
                                headers={"Content-Disposition": disposition})
        return None

    if not settings.s3_bucket:
        return None
    try:
        client = s3_client()
        if settings.binaries_mode == "presign":
            params = {"Bucket": settings.s3_bucket, "Key": s3_path}
            if installable:
                params |= {"ResponseContentType": _XPI_MEDIA_TYPE, "ResponseContentDisposition": disposition}
            presigned = client.generate_presigned_url(
                "get_object", Params=params,
                ExpiresIn=settings.presign_ttl_seconds,
            )
            return RedirectResponse(presigned, status_code=302)
        if settings.binaries_mode == "proxy":
            obj = client.get_object(Bucket=settings.s3_bucket, Key=s3_path)
            body_stream = obj["Body"]
            content_type = (_XPI_MEDIA_TYPE if installable
                            else obj.get("ContentType") or "application/octet-stream")

            def iterfile():
                yield from iter(lambda: body_stream.read(1024 * 1024), b"")

            return StreamingResponse(iterfile(), media_type=content_type,
                                     headers={"Content-Disposition": disposition})
    except Exception:
        pass
    return None


def _serve_variant_by_filename(slug: str, filename: str):
    """Si `filename` correspond au basename d'un artefact de variante du plugin
    (résolu par slug ou alias), sert CE binaire. Sinon None (→ fallback legacy)."""
    def _q(cur):
        _slug, dtype, pid, _via = _resolve_device(slug, cur)
        if not pid:
            return None
        cur.execute("""
            SELECT a.s3_path, a.checksum FROM artifacts a
            WHERE a.id IN (SELECT pva.artifact_id
                           FROM plugin_version_artifacts pva
                           JOIN plugin_versions pv ON pv.id = pva.plugin_version_id
                           WHERE pv.plugin_id = %(pid)s)
               -- Artefact de variante du plugin, même sans version de catalogue (envoi
               -- par l'assistant) : la directive de mise à jour le désigne par son nom.
               OR (a.plugin_id = %(pid)s AND COALESCE(a.platform_variant, '') <> '')
        """, {"pid": pid})
        for s3_path, checksum in cur.fetchall():
            if s3_path and os.path.basename(s3_path) == filename:
                return _serve_binary_path(s3_path, filename, checksum, dtype)
        return None
    try:
        return _with_bootstrap_cursor(_q)
    except HTTPException:
        return None


def _variant_signature_by_filename(slug: str, filename: str):
    """Enveloppe signée de l'artefact de variante nommé `filename`, ou None s'il n'y en a pas."""
    def _q(cur):
        _slug, _dtype, pid, _via = _resolve_device(slug, cur)
        if not pid:
            return None
        cur.execute("""
            SELECT a.s3_path, a.signature FROM artifacts a
            WHERE a.id IN (SELECT pva.artifact_id
                           FROM plugin_version_artifacts pva
                           JOIN plugin_versions pv ON pv.id = pva.plugin_version_id
                           WHERE pv.plugin_id = %(pid)s)
               OR (a.plugin_id = %(pid)s AND COALESCE(a.platform_variant, '') <> '')
        """, {"pid": pid})
        for s3_path, signature in cur.fetchall():
            if s3_path and os.path.basename(s3_path) == filename and isinstance(signature, dict):
                return signature
        return None
    try:
        return _with_bootstrap_cursor(_q)
    except HTTPException:
        return None


def _latest_variant_release(cur, plugin_id: int, variant: str):
    """(version, filename, checksum, extension_id, gecko_id) de la version à
    annoncer pour cette variante ; None si aucune.

    Version générale posée (issue #40) : son artefact pour cette variante, ou
    rien — jamais une autre version. Non posée : dernière publiée ayant un
    artefact enregistré pour la variante."""
    cur.execute("SELECT extension_id, gecko_id FROM plugins WHERE id = %s", (plugin_id,))
    meta = cur.fetchone() or (None, None)
    gid = _general_version_id(cur, plugin_id)
    if gid is not None:
        cur.execute("""
            SELECT pv.version, a.s3_path, a.checksum
            FROM plugin_versions pv
            JOIN plugin_version_artifacts pva ON pva.plugin_version_id = pv.id
            JOIN artifacts a ON a.id = pva.artifact_id
            WHERE pv.id = %s AND pv.plugin_id = %s AND pv.status = ANY(%s)
              AND lower(pva.platform_variant) = lower(%s)
              AND a.s3_path IS NOT NULL AND a.s3_path <> ''
            LIMIT 1
        """, (gid, plugin_id, list(_PINNABLE_STATUSES), variant))
    else:
        cur.execute("""
            SELECT pv.version, a.s3_path, a.checksum
            FROM plugin_versions pv
            JOIN plugin_version_artifacts pva ON pva.plugin_version_id = pv.id
            JOIN artifacts a ON a.id = pva.artifact_id
            WHERE pv.plugin_id = %s AND pv.status = 'published' AND lower(pva.platform_variant) = lower(%s)
              AND a.s3_path IS NOT NULL AND a.s3_path <> ''
            ORDER BY pv.published_at DESC NULLS LAST
            LIMIT 1
        """, (plugin_id, variant))
    row = cur.fetchone()
    if not row:
        return None
    version, s3_path, checksum = row
    return {"version": version, "filename": os.path.basename(s3_path),
            "checksum": checksum, "extension_id": meta[0], "gecko_id": meta[1]}


def _resolve_update_context(slug: str, target: str, ext: str):
    """Résout (canonical_slug, release) pour /updates/{slug}/{target}.{ext}."""
    engine = _UPDATE_ENGINE_BY_EXT.get(ext)
    if not engine:
        raise HTTPException(404, "Format inconnu")
    variant = f"{engine}-{target}"

    def _q(cur):
        canonical, _dtype, pid, _via = _resolve_device(slug, cur)
        if not pid:
            raise HTTPException(404, "Plugin introuvable")
        rel = _latest_variant_release(cur, pid, variant)
        if not rel:
            raise HTTPException(404, "Aucune release pour cette variante/cible")
        return canonical, rel
    return _with_bootstrap_cursor(_q)


@app.get("/updates/{slug}/{target}.xml")
def updates_manifest_xml(request: Request, slug: str, target: str):
    """Manifest gupdate (Chromium: Chrome/Edge/Brave/Opera). appid = Extension ID."""
    base = _native_public_base("updates/*.xml", slug)
    canonical, rel = _resolve_update_context(slug, target, "xml")
    appid = rel["extension_id"] or canonical
    codebase = f"{base}/catalog/{canonical}/download/{rel['filename']}"
    xml = (
        "<?xml version='1.0' encoding='UTF-8'?>\n"
        "<gupdate xmlns='http://www.google.com/update2/response' protocol='2.0'>\n"
        f"  <app appid='{appid}'>\n"
        f"    <updatecheck codebase='{codebase}' version='{rel['version']}' />\n"
        "  </app>\n"
        "</gupdate>"
    )
    return Response(content=xml, media_type="application/xml")


@app.get("/updates/{slug}/{target}.json")
def updates_manifest_json(request: Request, slug: str, target: str):
    """Manifest Mozilla addons (Gecko: Firefox/Thunderbird). Clé = gecko id."""
    base = _native_public_base("updates/*.json", slug)
    canonical, rel = _resolve_update_context(slug, target, "json")
    gecko_id = rel["gecko_id"] or canonical
    update_link = f"{base}/catalog/{canonical}/download/{rel['filename']}"
    update = {"version": rel["version"], "update_link": update_link}
    # Firefox vérifie update_hash avant d'installer (issue #25) : seule garantie
    # d'intégrité sur un canal qui installe sans rien demander.
    update_hash = _normalize_checksum(rel.get("checksum"))
    if update_hash:
        update["update_hash"] = update_hash
    payload = {"addons": {gecko_id: {"updates": [update]}}}
    return JSONResponse(payload)


@app.get("/catalog/{slug}", response_class=Response)
def catalog_detail(request: Request, slug: str, exp: str | None = None, v: str | None = None):
    """Public HTML — plugin detail page.

    ``?exp=<tag>`` révèle la section « Versions expérimentales » (branches
    martyres / prototypes) portant ce tag — lien réservé aux testeurs. Sans le
    tag, ces versions restent invisibles au grand public.
    """
    db_url = _db_url_bootstrap() or _db_url()
    if not psycopg2 or not db_url:
        raise HTTPException(404)
    maturity_labels = {"dev": "Dev", "alpha": "Alpha", "beta": "Beta",
                       "pre-release": "Pre-release", "release": "Stable"}
    conn = None
    pool_ctx = _pooled_conn()
    try:
        if pool_ctx is not None:
            conn = pool_ctx.__enter__()
        else:
            conn = psycopg2.connect(db_url)
            conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM plugins WHERE slug = %s AND status = 'active'", (slug,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(404, "Plugin introuvable")
            cols = [d[0] for d in cur.description]
            p = dict(zip(cols, row, strict=False))

            # Version affichée = celle que « Télécharger » sert : la générale
            # (issue #40). La dernière publiée peut être un canary.
            general = _general_version(cur, p["id"])
            vrow = None
            if general:
                cur.execute("""
                    SELECT version, release_notes FROM plugin_versions
                    WHERE plugin_id = %s AND version = %s
                """, (p["id"], general))
                vrow = cur.fetchone()

            # Binaires de la version générale bornés par version d'hôte (le paquet
            # Thunderbird 31 et le paquet Thunderbird 60) : la page ne sait pas quel
            # logiciel a le visiteur, elle propose chacun avec sa plage.
            host_rows = []
            if general:
                cur.execute("""
                    SELECT a.s3_path, a.min_host_version, a.max_host_version, pva.platform_variant
                    FROM plugin_versions pv
                    JOIN plugin_version_artifacts pva ON pva.plugin_version_id = pv.id
                    JOIN artifacts a ON a.id = pva.artifact_id
                    WHERE pv.plugin_id = %s AND pv.version = %s
                      AND (a.min_host_version IS NOT NULL OR a.max_host_version IS NOT NULL
                           OR pva.platform_variant LIKE 'chromium-%%' OR pva.platform_variant LIKE 'gecko-%%')
                      AND a.s3_path IS NOT NULL AND a.s3_path <> ''
                    ORDER BY a.id
                """, (p["id"], general))
                host_rows = cur.fetchall()

            cur.execute(
                "SELECT COUNT(DISTINCT client_uuid) FROM plugin_installations WHERE plugin_id=%s AND status='active'",
                (p["id"],),
            )
            installs = cur.fetchone()[0]

            # Versions expérimentales (pull opt-in) — révélées seulement par ?exp=<tag>.
            exp_rows = []
            if exp:
                cur.execute("""
                    SELECT version, tag, hypotheses, release_notes
                    FROM plugin_versions
                    WHERE plugin_id = %s AND status = 'experimental' AND tag = %s
                    ORDER BY published_at DESC NULLS LAST
                """, (p["id"], exp))
                exp_rows = cur.fetchall()
                # ?v=<version> : une seule version de l'étiquette. C'est le lien du bloc
                # « Préversion », public : il ne doit montrer que la candidate, pas un
                # essai rangé sous la même étiquette.
                if v:
                    exp_rows = [row for row in exp_rows if row[0] == v]

            # Version candidate annoncée à tous (bloc « Préversion »), si
            # l'administrateur l'a choisi. Les essais, eux, ne sont jamais listés.
            candidate = None
            if p.get("show_candidate"):
                cur.execute("""
                    SELECT version, tag FROM plugin_versions
                    WHERE plugin_id = %s AND status = 'experimental' AND tag IS NOT NULL
                    ORDER BY published_at DESC NULLS LAST, created_at DESC
                """, (p["id"],))
                for _cv, _ctag in cur.fetchall():
                    if _version_nature(_cv) == "rc":
                        candidate = {"version": _cv, "tag": _ctag}
                        break

        kf = p.get("key_features") or []
        if isinstance(kf, str):
            kf = json.loads(kf)

        experiments = [
            {"version": _v, "tag": _tag,
             "hypotheses": _jsonb_list(_hyp),
             "release_notes": _notes or ""}
            for _v, _tag, _hyp, _notes in exp_rows
        ]

        _raw_icon = p.get("icon_url") or ""
        if _raw_icon.startswith("data:"):
            _icon_mime = _raw_icon.split(":")[1].split(";")[0] if ":" in _raw_icon else ""
            _icon_ext = _MIME_TO_EXT.get(_icon_mime, "png")
            icon = f"/catalog/api/plugins/{p['slug']}/icon.{_icon_ext}"
        elif _raw_icon or p.get("icon_path"):
            icon = f"/catalog/api/plugins/{p['slug']}/icon"
        else:
            icon = None

        device_type = p.get("device_type") or ""
        file_ext = _DEVICE_TYPE_EXT.get(device_type)
        _host = _host_bounds.host_name(device_type)
        # Extension de navigateur : un bouton par moteur (.crx, .xpi), sinon un par plage d'hôte.
        # La cible ne se nomme que si la version en sert plusieurs (int et prod sur le même DM).
        _several_targets = len(_browser_variants.known_targets(r[3] for r in host_rows)) > 1
        host_binaries = sorted(
            ({"label": (_browser_variants.label(_variant, _several_targets)
                        or _host_bounds.label(_min, _max, _host)),
              "url": f"/catalog/{p['slug']}/download/{os.path.basename(_path)}",
              "ext": os.path.splitext(_path)[1].lstrip("."),
              "min": _min, "variant": _variant or ""}
             for _path, _min, _max, _variant in host_rows),
            key=lambda item: (_host_bounds.sort_key(item["min"]), item["variant"]))

        updated_at = p.get("updated_at")
        if updated_at:
            try:
                updated_at = updated_at.strftime("%d %B %Y")
            except Exception:
                updated_at = str(updated_at)[:10]

        plugin = {
            "slug": p["slug"], "name": p["name"],
            "description": p.get("description") or "",
            "intent": p.get("intent") or "",
            "device_type": device_type,
            "category": p.get("category") or "",
            "publisher": p.get("publisher") or "DNUM",
            "maturity": p.get("maturity") or "release",
            "maturity_label": maturity_labels.get(p.get("maturity"), "Stable"),
            "icon_url": icon,
            "latest_version": vrow[0] if vrow else None,
            "changelog_summary": (vrow[1] or "") if vrow else "",
            "install_count": installs,
            "key_features": kf,
            "source_url": p.get("source_url"),
            "homepage_url": p.get("homepage_url"),
            "support_email": p.get("support_email"),
            "doc_url": p.get("doc_url"),
            "license": p.get("license"),
            "updated_at": updated_at,
        }
        # Un complément Word n'a pas de paquet : le catalogue donne son manifeste et la marche à suivre.
        from .addins import manifest_download_url
        return _catalog_templates.TemplateResponse(request, "catalog_detail.html", {
            "request": request, "plugin": plugin, "file_ext": file_ext,
            "word_manifest_url": manifest_download_url() if device_type == "word" else None,
            "host_binaries": host_binaries,
            "experiments": experiments,
            # Lien d'essai suivi (?exp=<tag>) : la page le dit d'emblée.
            "trial_tag": exp if experiments else None,
            "candidate": candidate,
        })
    finally:
        if pool_ctx is not None:
            pool_ctx.__exit__(None, None, None)
        elif conn is not None:
            conn.close()


# ─── Files API (internal, token-secured, read-only) ──────────────────────
# Used by admin pods to list/inspect cached binaries on API pods (debug).
# Binaries are pulled on-demand from admin via _pull_binary_from_admin().

def _files_admin_guard(request: Request) -> None:
    """Verify X-Admin-Token header for the files API."""
    expected = (settings.queue_admin_token or "").strip()
    if not expected:
        raise HTTPException(403, "Files API token not configured")
    provided = (request.headers.get("x-admin-token") or "").strip()
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(403, "Invalid token")


@app.get("/api/files")
def files_list(request: Request, prefix: str = ""):
    """List cached binaries. Optional ?prefix=libreoffice/"""
    _files_admin_guard(request)
    base = settings.local_binaries_dir
    if not os.path.isdir(base):
        return JSONResponse({"files": []})
    target = _safe_path_join(base, prefix) if prefix else base
    if not os.path.isdir(target):
        return JSONResponse({"files": []})
    result = []
    for root, _dirs, files in os.walk(target):
        for fn in files:
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, base)
            result.append({"path": rel, "size": os.path.getsize(full)})
    result.sort(key=lambda x: x["path"])
    return JSONResponse({"files": result, "total": len(result)})


@app.delete("/api/files/{path:path}")
def files_delete(request: Request, path: str):
    """Évince un binaire du cache local du pod (invalidation immédiate, C3).

    Déclenché par l'admin après purge/dépréciation. Best-effort : 404 si absent.
    """
    _files_admin_guard(request)
    if settings.binaries_mode != "local":
        return JSONResponse({"ok": True, "removed": False, "reason": "non-local mode"})
    full = _safe_path_join(settings.local_binaries_dir, path)
    if not os.path.isfile(full):
        return JSONResponse({"ok": True, "removed": False}, status_code=404)
    try:
        os.remove(full)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse({"ok": True, "removed": True, "path": path})


@app.post("/api/files/evict")
def files_evict(request: Request):
    """Éviction (C2) des binaires cachés localement sans artifact vivant en base.

    Self-healing : borne le cache et rattrape les invalidations ratées. À appeler
    périodiquement (cron/ops) ou après une purge de masse. No-op hors mode local.
    """
    _files_admin_guard(request)
    if settings.binaries_mode != "local":
        return JSONResponse({"ok": True, "removed": 0, "reason": "non-local mode"})
    live: set[str] = set()
    db_url = _db_url_bootstrap() or _db_url()
    if psycopg2 and db_url:
        try:
            conn = psycopg2.connect(db_url)
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("SELECT s3_path FROM artifacts WHERE s3_path IS NOT NULL")
                live = {r[0] for r in cur.fetchall() if r[0]}
            conn.close()
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    from app.services import binaries as _binaries_svc
    removed = _binaries_svc.evict_orphan_cache(live)
    return JSONResponse({"ok": True, "removed": removed})


def _artifact_checksum_for_rel_path(rel_path: str) -> str | None:
    """Checksum de l'artefact désigné par le chemin RELATIF de la route /binaries/.

    `artifacts.s3_path` stocke un chemin absolu en mode local et une clé préfixée
    en mode S3, alors que l'URL porte le chemin relatif — d'où la liste de formes
    candidates (l'inverse de `binaries_svc.route_rel_path`).

    None si aucun artefact ne correspond, si la colonne est nulle, ou si la base
    est injoignable : on sert alors comme avant plutôt que de casser un
    téléchargement qui marche faute de pouvoir le vérifier.
    """
    rel = (rel_path or "").strip().lstrip("/")
    if not rel:
        return None
    candidats = [
        _safe_path_join(settings.local_binaries_dir, rel),
        f"/data/content/binaries/{rel}",
        f"/data/binaries/{rel}",
        f"{S3_BINARIES_PREFIX.rstrip('/')}/{rel}",
        rel,
    ]

    def _q(cur):
        cur.execute(
            "SELECT checksum FROM artifacts "
            "WHERE s3_path = ANY(%s) AND checksum IS NOT NULL LIMIT 1",
            (candidats,),
        )
        row = cur.fetchone()
        return row[0] if row else None

    try:
        return _with_bootstrap_cursor(_q)
    except Exception:
        logger.debug("get_binary: checksum introuvable pour %s — servi sans vérification", rel)
        return None


@app.get("/binaries/{path:path}")
def get_binary(path: str):
    try:
        _log_device_connection(
            action="BINARY_GET",
            email="system@local",
            client_uuid="00000000-0000-0000-0000-000000000000",
            encryption_key_fingerprint="none",
            source_ip=None,
            user_agent=None,
        )
    except Exception:
        logger.exception("Failed to log binary call")

    if settings.binaries_mode == "local":
        local_path = _safe_path_join(settings.local_binaries_dir, path)
        if not os.path.isfile(local_path):
            raise HTTPException(status_code=404, detail="Local binary not found.")
        # Seconde porte du même défaut (issue #5) : cette route sert le cache
        # disque SANS passer par _serve_binary_path. Elle n'est pas décorative —
        # _build_update_directive y envoie le plugin dès que le slug n'est pas
        # résolu ou que l'extension de l'artefact est inconnue de /catalog.
        if not _local_cache_is_serveable(local_path, _artifact_checksum_for_rel_path(path)):
            raise HTTPException(status_code=404, detail="Local binary failed checksum verification.")
        return FileResponse(local_path, media_type="application/octet-stream")

    if not settings.s3_bucket:
        raise HTTPException(status_code=500, detail="S3 bucket not configured (DM_S3_BUCKET).")

    key = f"{S3_BINARIES_PREFIX.rstrip('/')}/{path.lstrip('/')}"
    s3 = s3_client()

    if settings.binaries_mode == "presign":
        try:
            url = s3.generate_presigned_url(
                "get_object",
                Params={"Bucket": settings.s3_bucket, "Key": key},
                ExpiresIn=settings.presign_ttl_seconds,
            )
            return RedirectResponse(url=url, status_code=302)
        except Exception as e:
            raise HTTPException(status_code=404, detail=f"Binary not found or cannot presign: {e!r}") from e

    if settings.binaries_mode == "proxy":
        try:
            obj = s3.get_object(Bucket=settings.s3_bucket, Key=key)
            body_stream = obj["Body"]
            content_type = obj.get("ContentType") or "application/octet-stream"

            def iterfile():
                yield from iter(lambda: body_stream.read(1024 * 1024), b"")

            return StreamingResponse(iterfile(), media_type=content_type)
        except Exception as e:
            raise HTTPException(status_code=404, detail=f"Binary not found: {e!r}") from e

    raise HTTPException(status_code=500, detail="Invalid DM_BINARIES_MODE (must be presign or proxy or local).")

# ---- Relay-assistant reverse proxy (dev / single-origin setups) ----
# In production a front reverse-proxy routes /relay-assistant/* to the nginx
# relay service.  In docker-compose dev the relay is a separate container
# (relay-assistant:8080) so we proxy here to keep the plugin's single-origin
# assumption working.
#
# Direct upstream mapping: instead of forwarding to the nginx relay-assistant
# (which cannot resolve corporate hostnames behind a forward HTTP proxy),
# device-management routes directly to external upstreams via httpx with
# trust_env=True so that HTTPS_PROXY is honoured for outbound corporate calls.
_RELAY_UPSTREAM_MAP: dict[str, str] = {}
for _target, _env_keys in (
    ("keycloak", ("RELAY_KEYCLOAK_UPSTREAM",)),
    # relais "llm" retiré : les clients appellent l'API LLM en direct (llm_base_urls)
    ("compte-rendu", ("RELAY_COMPTE_RENDU_UPSTREAM",)),
    ("mcr-api", ("RELAY_MCR_API_UPSTREAM",)),
):
    for _k in _env_keys:
        _v = (os.getenv(_k) or "").strip().rstrip("/")
        if _v:
            _RELAY_UPSTREAM_MAP[_target] = _v
            break

_RELAY_HOP_HEADERS = frozenset({
    "host", "transfer-encoding", "connection", "keep-alive",
    "proxy-authenticate", "proxy-authorization", "te", "trailers", "upgrade",
})


# ── WAF-safe Keycloak token proxy ─────────────────────────────────────
# Corporate WAFs block POST requests whose URL contains
# /openid-connect/token (OIDC pattern detection).  This endpoint
# accepts a JSON envelope with a base64-encoded form payload from the
# plugin, decodes it, and forwards it to the real Keycloak token
# endpoint server-side via the corporate proxy.
#
# Plugin sends:
#   POST /auth/token  { "p": "<base64(grant_type=authorization_code&code=…)>" }
# DM forwards:
#   POST https://sso.…/realms/mirai/protocol/openid-connect/token
#   Content-Type: application/x-www-form-urlencoded
#   body = decoded form payload
_KEYCLOAK_TOKEN_UPSTREAM = (
    (os.getenv("RELAY_KEYCLOAK_UPSTREAM") or "").rstrip("/")
)


@app.api_route("/auth/token", methods=["POST", "OPTIONS"])
async def keycloak_token_proxy(request: Request):
    if request.method == "OPTIONS":
        return Response(status_code=204)

    if not _KEYCLOAK_TOKEN_UPSTREAM:
        raise HTTPException(status_code=503, detail="RELAY_KEYCLOAK_UPSTREAM not configured")

    body = await request.json()
    encoded_payload = body.get("p")
    if not encoded_payload:
        raise HTTPException(status_code=400, detail="Missing 'p' field (base64 form payload)")

    try:
        form_data = base64.b64decode(encoded_payload)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid base64 in 'p' field") from None

    token_url = f"{_KEYCLOAK_TOKEN_UPSTREAM}/protocol/openid-connect/token"

    async with httpx.AsyncClient(trust_env=True, timeout=30, verify=_TLS_VERIFY) as client:
        upstream_resp = await client.post(
            token_url,
            content=form_data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    return Response(
        content=upstream_resp.content,
        status_code=upstream_resp.status_code,
        headers={"content-type": upstream_resp.headers.get("content-type", "application/json")},
    )


@app.api_route("/relay-assistant/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def relay_assistant_proxy(path: str, request: Request):
    # Split path into target prefix and remainder, e.g. "keycloak/protocol/..." → ("keycloak", "protocol/...")
    parts = path.split("/", 1)
    target = parts[0]
    remainder = parts[1] if len(parts) > 1 else ""

    upstream_base = _RELAY_UPSTREAM_MAP.get(target)
    if not upstream_base:
        raise HTTPException(status_code=404, detail=f"Unknown relay target: {target}")

    upstream_url = f"{upstream_base}/{remainder}" if remainder else upstream_base
    qs = str(request.url.query)
    if qs:
        upstream_url = f"{upstream_url}?{qs}"

    headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in _RELAY_HOP_HEADERS
    }
    body = await request.body()

    # External corporate upstreams: use trust_env=True so httpx picks up
    # HTTPS_PROXY and routes through the corporate forward proxy.
    # DNS resolution of corporate hostnames (<SSO_HOSTNAME> etc.)
    # only works through the proxy's HTTP CONNECT tunnel.
    async with httpx.AsyncClient(trust_env=True, timeout=30, verify=_TLS_VERIFY) as client:
        upstream_resp = await client.request(
            method=request.method,
            url=upstream_url,
            headers=headers,
            content=body,
        )

    resp_headers = {
        k: v for k, v in upstream_resp.headers.items()
        if k.lower() not in _RELAY_HOP_HEADERS
    }
    return Response(
        content=upstream_resp.content,
        status_code=upstream_resp.status_code,
        headers=resp_headers,
    )


# ---- Proxy LLM OpenAI-compatible (/llm/v1) -----------------------------------
# Monté en fin de module : build_router reçoit les helpers relay par injection
# (_relay_auth_from_request, _RELAY_HOP_HEADERS définis plus haut) — pas d'import
# circulaire. Modes api/all (pods API existants) et llm (deployment dédié
# stateless, scalable horizontalement — cf. _llm_mode_allowlist).
if _RUNTIME_MODE in ("api", "all", "llm"):
    from .llm.router import build_router as _build_llm_router

    app.include_router(_build_llm_router(
        relay_auth=_relay_auth_from_request,
        hop_headers=_RELAY_HOP_HEADERS,
    ))

    # Relais d'outils (/tools/v1, issue #116) : mêmes modes que le proxy LLM, mêmes
    # helpers injectés ; le jeton de la personne est vérifié par _verify_access_token.
    from .tools.router import build_router as _build_tools_router

    def _verify_access_token_for_tools(token: str) -> dict:
        # Le garde-fou de démarrage (validate_security_config) ne voit pas un relais allumé à
        # chaud par l'admin : en production, sans vérification du jeton, le relais ne sert pas.
        if not settings.auth_verify_access_token and (settings.app_env or "").strip().lower() in _PROD_LIKE_ENVS:
            logger.error("tools: appel refusé, DM_AUTH_VERIFY_ACCESS_TOKEN est à false en production")
            raise HTTPException(status_code=503, detail="Access token verification is disabled.")
        return _verify_access_token(token)

    app.include_router(_build_tools_router(
        relay_auth=_relay_auth_from_request,
        verify_access_token=_verify_access_token_for_tools,
    ))


@app.on_event("shutdown")
async def _shutdown_llm_http_client() -> None:
    from .llm.http_client import aclose_async_client
    from .tools.http_client import aclose_async_client as _aclose_tools_client

    await aclose_async_client()
    await _aclose_tools_client()


# ---- Local entrypoint (VS Code friendly)
# Allows debugging by running this file directly (e.g. VS Code: "Python: Current File").
# In production, prefer: uvicorn app.main:app --host 0.0.0.0 --port 3001

def _get_port() -> int:
    try:
        return int(os.getenv("DM_PORT", os.getenv("PORT", "8000")))
    except ValueError:
        return 8000


if __name__ == "__main__":
    if str(settings.runtime_mode or "api").strip().lower() == "worker":
        _run_queue_worker_loop(stop_event=None, once=False)
    else:
        reload_enabled = os.getenv("RELOAD", "false").lower() in ("1", "true", "yes")
        workers = max(1, int(settings.uvicorn_workers or 1))
        if reload_enabled and workers > 1:
            logger.warning("RELOAD=true is incompatible with DM_UVICORN_WORKERS>1; forcing workers=1")
            workers = 1
        uvicorn.run(
            "app.main:app",
            host=os.getenv("HOST", "0.0.0.0"),  # nosec B104: bind 0.0.0.0 volontaire (service conteneurisé)
            port=_get_port(),
            reload=reload_enabled,
            workers=workers,
            log_level=os.getenv("LOG_LEVEL", "info"),
            access_log=bool(settings.uvicorn_access_log),
            timeout_keep_alive=max(1, int(settings.uvicorn_timeout_keep_alive)),
            # Parité avec le CMD conteneur : derrière un reverse-proxy, faire
            # confiance à X-Forwarded-Proto/Host (sinon scheme/host = http interne).
            proxy_headers=True,
            forwarded_allow_ips=os.getenv("FORWARDED_ALLOW_IPS", "*"),
            # Parité avec le CMD conteneur : laisse le temps aux requêtes/jobs en
            # cours de se terminer avant l'arrêt (SIGTERM K8s).
            timeout_graceful_shutdown=20,
        )


@app.on_event("startup")
def _startup_db_init() -> None:
    # Fire-and-forget startup check: useful diagnostics without blocking pod startup.
    _start_s3_connectivity_check_non_blocking()

    if not settings.db_auto_bootstrap:
        # Production default: the database (and its extensions) is expected
        # to already exist, provisioned by ops/DBA out-of-band (or by the
        # CNPG operator's own bootstrap, if used) — this app only populates
        # it via the Alembic migration Job, not by creating a role/database/
        # schema for itself using admin-privileged credentials on every pod
        # boot. Set DM_DB_AUTO_BOOTSTRAP=true to restore the old zero-config
        # local/dev behavior below.
        logger.info(
            "DM_DB_AUTO_BOOTSTRAP is false (default): skipping automatic "
            "role/database/schema creation at startup."
        )
        return

    if psycopg2 is None:
        logger.warning("psycopg2 not installed; skipping DB bootstrap/schema init")
        return
    base_url = _db_url()
    if not base_url:
        return
    admin_url: str | None = None
    try:
        admin_url = _admin_db_url(base_url)
        if admin_url:
            admin_url = _with_db(admin_url, "postgres")
            _wait_for_db(admin_url, timeout_seconds=30, interval_seconds=1.0)
            try:
                _ensure_dev_role(admin_url)
            except psycopg2.Error:
                logger.warning("Skipping dev role creation/alter (insufficient privilege)")
            _ensure_database_exists(admin_url, "bootstrap")
        else:
            logger.warning("No admin database URL available; schema will use app DB credentials only.")
    except Exception:
        logger.exception("Failed to ensure database bootstrap exists")
    try:
        bootstrap_url = _db_url_bootstrap()
        admin_bootstrap_url = _with_db(admin_url, "bootstrap") if admin_url else None
        if admin_bootstrap_url:
            _wait_for_db(admin_bootstrap_url, timeout_seconds=30, interval_seconds=1.0)
            _apply_schema(admin_bootstrap_url)
            _ensure_dev_privileges(admin_bootstrap_url)
        elif bootstrap_url:
            _wait_for_db(bootstrap_url, timeout_seconds=30, interval_seconds=1.0)
            _apply_schema(bootstrap_url)
        else:
            logger.warning("No bootstrap database URL available; skipping schema apply.")
    except Exception:
        logger.exception("Failed to apply DB schema")


@app.on_event("startup")
def _startup_embedded_queue_worker() -> None:
    global _embedded_worker_thread, _embedded_worker_stop
    mode = str(settings.runtime_mode or "api").strip().lower()
    if mode != "all":
        return
    if not settings.queue_enabled:
        return
    if _embedded_worker_thread and _embedded_worker_thread.is_alive():
        return
    _embedded_worker_stop = threading.Event()
    _embedded_worker_thread = threading.Thread(
        target=_run_queue_worker_loop,
        kwargs={"stop_event": _embedded_worker_stop, "once": False},
        daemon=True,
        name="dm-embedded-queue-worker",
    )
    _embedded_worker_thread.start()
    logger.info("Embedded queue worker started (mode=all).")


@app.on_event("shutdown")
def _shutdown_embedded_queue_worker() -> None:
    global _embedded_worker_thread, _embedded_worker_stop
    if _embedded_worker_stop:
        _embedded_worker_stop.set()
    if _embedded_worker_thread and _embedded_worker_thread.is_alive():
        _embedded_worker_thread.join(timeout=5)
    _embedded_worker_thread = None
    _embedded_worker_stop = None


# ---- Export parc (agrégats d'usage → bus de la bêta) ------------------------
_parc_export_stop: threading.Event | None = None
_parc_export_thread: threading.Thread | None = None


@app.on_event("startup")
def _startup_parc_export() -> None:
    """Boucle de fond de l'export parc — seulement dans un rôle exportateur
    (mode all ici ; le worker dédié la porte dans worker_main). Les rôles api,
    admin, llm et telemetry-relay n'exportent jamais : en production ils n'ont ni
    le proxy de sortie ni PARC_EXPORT_SECRET, et une surcharge runtime ne doit
    pas les faire sortir sur le réseau."""
    global _parc_export_stop, _parc_export_thread
    if psycopg2 is None or not _db_url_bootstrap():
        return
    if _parc_export_thread and _parc_export_thread.is_alive():
        return
    from .services import parc_export as _parc_export
    if not _parc_export.exporte_ici(_RUNTIME_MODE):
        logger.info("Parc export loop not started: role %s does not export (worker only).", _RUNTIME_MODE)
        return
    _parc_export_stop = threading.Event()
    _parc_export_thread = _parc_export.demarrer_fond(_parc_export_stop, _RUNTIME_MODE)
    logger.info("Parc export background loop started.")


@app.on_event("shutdown")
def _shutdown_parc_export() -> None:
    global _parc_export_stop, _parc_export_thread
    if _parc_export_stop:
        _parc_export_stop.set()
    if _parc_export_thread and _parc_export_thread.is_alive():
        _parc_export_thread.join(timeout=3)
    _parc_export_stop = None
    _parc_export_thread = None


# ---- Relevé des releases GitHub des plugins (issue #108) ---------------------
_github_releases_stop: threading.Event | None = None
_github_releases_thread: threading.Thread | None = None


@app.on_event("startup")
def _startup_github_releases() -> None:
    """Boucle de relevé — seulement en mode all ; le worker dédié la porte dans
    worker_main. Les rôles web (api, admin…) ne relèvent jamais périodiquement."""
    global _github_releases_stop, _github_releases_thread
    if psycopg2 is None or not _db_url_bootstrap():
        return
    if _github_releases_thread and _github_releases_thread.is_alive():
        return
    from .services import github_releases as _github_releases
    if not _github_releases.runs_here(_RUNTIME_MODE):
        return
    _github_releases_stop = threading.Event()
    _github_releases_thread = _github_releases.start_background(_github_releases_stop, _RUNTIME_MODE)


@app.on_event("shutdown")
def _shutdown_github_releases() -> None:
    global _github_releases_stop, _github_releases_thread
    if _github_releases_stop:
        _github_releases_stop.set()
    if _github_releases_thread and _github_releases_thread.is_alive():
        _github_releases_thread.join(timeout=3)
    _github_releases_stop = None
    _github_releases_thread = None


# ---- Runtime config sync (all FastAPI roles: api / admin / all) -------------
_config_sync_stop: threading.Event | None = None
_config_sync_threads: list[threading.Thread] = []


@app.on_event("startup")
def _startup_tools_secrets() -> None:
    """Relais d'outils : signaler dès le démarrage un service servi sans son secret."""
    if str(settings.runtime_mode or "api").strip().lower() in ("api", "all"):
        from app.tools import registry as tools_registry
        tools_registry.journaliser_secrets_manquants()


@app.on_event("startup")
def _startup_config_sync() -> None:
    """Start the per-pod config sync loop + NOTIFY listener, and arm the readiness
    gate. Runs in every FastAPI role; skipped (gate stays inactive) without a DB."""
    global _config_sync_stop, _config_sync_threads
    runtime_config.snapshot_baseline()
    if psycopg2 is None or not _db_url_bootstrap():
        logger.info("Runtime config sync disabled (no DB); serving with ENV baseline only.")
        return
    if _config_sync_threads:
        return
    runtime_config.enable_request_gate()
    _config_sync_stop = threading.Event()
    _config_sync_threads = runtime_config.start_background(
        _config_sync_stop, role=str(settings.runtime_mode or "api"))
    logger.info("Runtime config sync started (readiness gate armed).")


@app.on_event("shutdown")
def _shutdown_config_sync() -> None:
    global _config_sync_stop, _config_sync_threads
    if _config_sync_stop:
        _config_sync_stop.set()
        runtime_config.request_wake()
    for t in _config_sync_threads:
        if t.is_alive():
            t.join(timeout=3)
    _config_sync_threads = []
    _config_sync_stop = None
