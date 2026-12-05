"""Runtime configuration overrides — admin-editable, persisted in PostgreSQL,
propagated across all pods.

Design (see plan): the ENV injected at deploy time is the *baseline*, snapshotted
once at startup. Admin overrides live in the `config_overrides` table and take
precedence. On reload, each pod re-applies the effective state by mutating
``os.environ`` (covers the many ``os.getenv()`` call sites) and, for Pydantic
``Settings`` fields read per-request, ``setattr(settings, field, value)`` — so no
existing call site needs rewriting for hot-reloadable keys.

Propagation: a single-row generation counter (``config_state``) is polled every
few seconds; a Postgres ``LISTEN/NOTIFY`` wakes the loop instantly. The poll is
the source of truth (a missed NOTIFY is caught next tick). Each pod enrolls into
``config_pod_state`` and heartbeats its applied generation + health metrics.

Readiness: ``_config_ready`` stays False until the first successful DB reload, so
a cold-started pod that cannot read its config does not serve (Stage 9).
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any

from .services import health
from .services.crypto import mask_secret

logger = logging.getLogger("device-management.runtime_config")

try:
    import psycopg2
except ModuleNotFoundError:  # pragma: no cover
    psycopg2 = None  # type: ignore

NOTIFY_CHANNEL = "dm_config_reload"


# ── Editable-key registry (single source of truth for what may be overridden) ──
@dataclass(frozen=True)
class ConfigKeySpec:
    env_name: str                 # canonical ENV var name (and override table key)
    label: str                    # human label (FR) for the UI
    group: str                    # UI grouping
    type: str                     # bool | int | float | str | list | json (str, JSON validé)
    hot_reloadable: bool          # True = effective without restart
    sensitive: bool = False       # secret: encrypted at rest, masked in UI
    settings_field: str | None = None  # Pydantic Settings field to setattr, if any
    min: float | None = None
    max: float | None = None


def _spec(*args, **kwargs) -> ConfigKeySpec:
    return ConfigKeySpec(*args, **kwargs)


# NOTE: keep this list aligned with the plan's registre table. Only keys here are
# editable; anything else is rejected by the admin API.
EDITABLE_KEYS: dict[str, ConfigKeySpec] = {
    # ── Plugins-common ──
    "API_BASE": _spec("API_BASE", "API base (plugins)", "Plugins", "str", True),
    "RELAY_ASSISTANT_BASE_URL": _spec(
        "RELAY_ASSISTANT_BASE_URL", "Relay assistant base URL", "Plugins", "str", False),
    "COMPTE_RENDU_URL": _spec("COMPTE_RENDU_URL", "URL compte-rendu", "Plugins", "str", True),
    "COMU_URL": _spec("COMU_URL", "URL communications", "Plugins", "str", True),
    "PUBLIC_BASE_URL": _spec(
        "PUBLIC_BASE_URL", "URL publique (plugins ; login admin = redémarrage)", "Plugins", "str", True),
    "DM_BOOTSTRAP_URLS": _spec(
        "DM_BOOTSTRAP_URLS", "URLs de bootstrap (ordre = priorité)", "Plugins", "list", True),
    "DM_LOCAL_API_ALLOWED_ORIGINS": _spec(
        "DM_LOCAL_API_ALLOWED_ORIGINS",
        "Origines web autorisées sur l'API locale des extensions (vide = non servi)",
        "Plugins", "list", True),
    "DM_CONFIG_OVERRIDES": _spec(
        "DM_CONFIG_OVERRIDES",
        "Clés de config.json imposées par le déploiement (JSON objet, ex. {\"mesReunionsBaseUrl\": \"https://…\"}) ; "
        "les clés calculées par le DM et les surcharges catalogue l'emportent",
        "Plugins", "json", True),
    "DM_LINKS": _spec(
        "DM_LINKS",
        "Liens distribués à toutes les applications (JSON : [{id, label, url, hint?, hintUrl?}])",
        "Plugins", "json", True),
    "DM_LINKS_BY_APP": _spec(
        "DM_LINKS_BY_APP",
        "Liens propres à une application (JSON : {device_type: [{id, …} | {id, hidden: true}]})",
        "Plugins", "json", True),
    # ── Keycloak ──
    "KEYCLOAK_ISSUER_URL": _spec("KEYCLOAK_ISSUER_URL", "Keycloak issuer URL", "Keycloak", "str", False),
    "KEYCLOAK_REALM": _spec("KEYCLOAK_REALM", "Keycloak realm", "Keycloak", "str", False),
    "KEYCLOAK_CLIENT_ID": _spec("KEYCLOAK_CLIENT_ID", "Keycloak client ID", "Keycloak", "str", False),
    "KEYCLOAK_REDIRECT_URI": _spec("KEYCLOAK_REDIRECT_URI", "Keycloak redirect URI", "Keycloak", "str", False),
    "KEYCLOAK_ALLOWED_REDIRECT_URI": _spec(
        "KEYCLOAK_ALLOWED_REDIRECT_URI", "Keycloak allowed redirect URI", "Keycloak", "str", True),
    "ADMIN_OIDC_CLIENT_SECRET": _spec(
        "ADMIN_OIDC_CLIENT_SECRET", "Secret client admin OIDC (admin-dm-ui)", "Keycloak", "str", False,
        sensitive=True),
    # ── LLM ──
    "LLM_BASE_URL": _spec("LLM_BASE_URL", "LLM base URL", "LLM", "str", True),
    "LLM_API_TOKEN": _spec("LLM_API_TOKEN", "LLM API token", "LLM", "str", True, sensitive=True),
    "DEFAULT_MODEL_NAME": _spec("DEFAULT_MODEL_NAME", "Modèle par défaut", "LLM", "str", True),
    "EMBD_MODEL_NAME": _spec(
        "EMBD_MODEL_NAME", "Modèle d'embeddings (RAG ; vide = désactivé)", "LLM", "str", True),
    "RERANK_MODEL_NAME": _spec(
        "RERANK_MODEL_NAME", "Modèle de reranking (recherche ; vide = désactivé)", "LLM", "str", True),
    "ELOIGNEMENT_VISION_MODEL_NAME": _spec(
        "ELOIGNEMENT_VISION_MODEL_NAME",
        "Modèle de vision d'Éloignement (lecture des pièces ; vide = valeur du gabarit)", "LLM", "str", True),
    "ELOIGNEMENT_OCR_SERVICE_NAME": _spec(
        "ELOIGNEMENT_OCR_SERVICE_NAME",
        "Moteur de lecture d'une pièce entière d'Éloignement (service de l'async-api ; vide = valeur du gabarit)", "LLM", "str", True),
    # ── Proxy LLM (/llm/v1) — toutes relues PAR REQUÊTE → hot-reload réel ──
    "FORCE_LLM_ENDPOINT_OVERRIDE": _spec(
        "FORCE_LLM_ENDPOINT_OVERRIDE",
        "Forcer llmEndpoint vers le proxy DM /llm/v1 (défaut ON ; OFF = mode direct)",
        "Proxy LLM", "bool", True),
    "PUBLIC_LLM_PROXY_URL": _spec(
        "PUBLIC_LLM_PROXY_URL",
        "URL publique du proxy LLM (défaut : PUBLIC_BASE_URL + /llm/v1)",
        "Proxy LLM", "str", True),
    "DM_LLM_TOKEN_SIGNING_KEY": _spec(
        "DM_LLM_TOKEN_SIGNING_KEY", "Clé de signature des llmToken par client",
        "Proxy LLM", "str", True, sensitive=True),
    "DM_LLM_TOKEN_TTL_SECONDS": _spec(
        "DM_LLM_TOKEN_TTL_SECONDS", "TTL des llmToken (s)",
        "Proxy LLM", "int", True, min=60, max=86400),
    "LLM_QUOTA_REQUESTS_PER_MINUTE": _spec(
        "LLM_QUOTA_REQUESTS_PER_MINUTE",
        "Quota par utilisateur et par fenêtre (0 = désactivé)",
        "Proxy LLM", "int", True, min=0),
    "LLM_QUOTA_WINDOW_SECONDS": _spec(
        "LLM_QUOTA_WINDOW_SECONDS", "Fenêtre de quota (s)",
        "Proxy LLM", "int", True, min=10, max=3600),
    "LLM_BACKENDS": _spec(
        "LLM_BACKENDS",
        "Registry backends LLM (JSON ; clés via token_env, jamais en clair)",
        "Proxy LLM", "str", True),
    "LLM_GUARDRAILS": _spec(
        "LLM_GUARDRAILS", "Guardrails actifs, ordonnés (CSV — ex: noop, deny_all)",
        "Proxy LLM", "str", True),
    "DM_LLM_READ_TIMEOUT_SECONDS": _spec(
        "DM_LLM_READ_TIMEOUT_SECONDS",
        "Timeout lecture backend (s ; inter-chunk en streaming)",
        "Proxy LLM", "int", True, min=10, max=600),
    # ── Relais d'outils (/tools/v1) — relues PAR REQUÊTE → hot-reload réel ──
    "DM_TOOLS_ENABLED": _spec(
        "DM_TOOLS_ENABLED", "Relais d'outils actif (défaut OFF)", "Relais d'outils", "bool", True),
    "DM_TOOLS_REGISTRY": _spec(
        "DM_TOOLS_REGISTRY",
        "Registre des services d'outils (JSON : {services: [{id, protocol, upstream, tools, …}]})",
        "Relais d'outils", "json", True),
    "PUBLIC_TOOLS_URL": _spec(
        "PUBLIC_TOOLS_URL", "URL publique du relais d'outils (défaut : PUBLIC_BASE_URL + /tools/v1)",
        "Relais d'outils", "str", True),
    "DM_TOOLS_RATE_PER_MINUTE": _spec(
        "DM_TOOLS_RATE_PER_MINUTE", "Appels par personne, par service et par minute (0 = sans limite)",
        "Relais d'outils", "int", True, min=0, max=10000),
    "DM_TOOLS_DEFAULT_TIMEOUT_SECONDS": _spec(
        "DM_TOOLS_DEFAULT_TIMEOUT_SECONDS", "Délai amont par défaut (s)",
        "Relais d'outils", "int", True, min=1, max=180),
    "DM_TOOLS_MAX_RESPONSE_KB": _spec(
        "DM_TOOLS_MAX_RESPONSE_KB", "Taille maximale d'une réponse amont (Ko)",
        "Relais d'outils", "int", True, min=1, max=4096),
    # ── Complément Word (lus par requête, app/addins.py) ──
    "DM_ADDIN_WORD_VERSION": _spec(
        "DM_ADDIN_WORD_VERSION", "Version du complément Word servie (manifeste)",
        "Complément Word", "str", True),
    "DM_ADDIN_WORD_PROFILE": _spec(
        "DM_ADDIN_WORD_PROFILE", "Profil de configuration du complément Word",
        "Complément Word", "str", True),
    # ── Télémétrie ──
    "DM_TELEMETRY_ENABLED": _spec(
        "DM_TELEMETRY_ENABLED", "Télémétrie active", "Télémétrie", "bool", True,
        settings_field="telemetry_enabled"),
    "DM_TELEMETRY_PUBLIC_ENDPOINT": _spec(
        "DM_TELEMETRY_PUBLIC_ENDPOINT", "Endpoint public télémétrie", "Télémétrie", "str", True,
        settings_field="telemetry_public_endpoint"),
    "DM_TELEMETRY_UPSTREAM_ENDPOINT": _spec(
        "DM_TELEMETRY_UPSTREAM_ENDPOINT", "Endpoint upstream télémétrie", "Télémétrie", "str", True,
        settings_field="telemetry_upstream_endpoint"),
    "DM_TELEMETRY_UPSTREAM_KEY": _spec(
        "DM_TELEMETRY_UPSTREAM_KEY", "Clé upstream télémétrie", "Télémétrie", "str", True,
        sensitive=True, settings_field="telemetry_upstream_key"),
    "DM_TELEMETRY_TOKEN_SIGNING_KEY": _spec(
        "DM_TELEMETRY_TOKEN_SIGNING_KEY", "Clé de signature des tokens télémétrie", "Télémétrie", "str", True,
        sensitive=True, settings_field="telemetry_token_signing_key"),
    "DM_TELEMETRY_REQUIRE_TOKEN": _spec(
        "DM_TELEMETRY_REQUIRE_TOKEN", "Token télémétrie requis", "Télémétrie", "bool", True,
        settings_field="telemetry_require_token"),
    # ── Export parc (bus de la bêta) ──
    "DM_PARC_EXPORT_ENABLED": _spec(
        "DM_PARC_EXPORT_ENABLED",
        "Export parc actif (⚠ désactiver = suivi-beta lèvera son alerte de silence)",
        "Export parc", "bool", True, settings_field="parc_export_enabled"),
    "DM_PARC_EXPORT_INTERVALLE_S": _spec(
        "DM_PARC_EXPORT_INTERVALLE_S", "Cadence de l'export parc (s)",
        "Export parc", "int", True, settings_field="parc_export_intervalle_s",
        min=60, max=3600),
    # ── Relais ──
    "DM_RELAY_PROXY_SHARED_TOKEN": _spec(
        "DM_RELAY_PROXY_SHARED_TOKEN", "Token partagé relais (⚠ synchroniser avec relay-assistant)",
        "Relais", "str", True, sensitive=True, settings_field="relay_proxy_shared_token"),
    "DM_RELAY_SECRET_PEPPER": _spec(
        "DM_RELAY_SECRET_PEPPER", "Pepper des clés relais (⚠ changer invalide les clés distribuées)",
        "Relais", "str", True, sensitive=True, settings_field="relay_secret_pepper"),
}


# Secrets des amonts du relais d'outils (auth.secret_env du registre) : modifiables depuis
# l'admin pour dépanner sans attendre le Vault, mais SEULEMENT les noms que le déploiement
# admet (DM_TOOLS_SECRET_ENVS, lu au démarrage) : l'admin ne peut pas en ajouter.
# passthrough._secret relit os.environ à chaque appel : effet à chaud sur tous les pods.
_NOM_SECRET_OUTIL = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")  # même règle que tools.registry


def _cles_secrets_outils(noms_csv: str) -> dict[str, ConfigKeySpec]:
    """Clés modifiables des secrets nommés par DM_TOOLS_SECRET_ENVS (CSV)."""
    cles = {}
    for nom in (n.strip() for n in (noms_csv or "").split(",")):
        if _NOM_SECRET_OUTIL.match(nom) and nom not in EDITABLE_KEYS:
            cles[nom] = _spec(
                nom, "Secret d'un amont du relais d'outils (dépannage : le Vault reste la référence, "
                     "« Réinitialiser » une fois le Vault à jour)",
                "Relais d'outils", "str", True, sensitive=True)
    return cles


EDITABLE_KEYS.update(_cles_secrets_outils(os.getenv("DM_TOOLS_SECRET_ENVS", "")))


# ── Module state ──────────────────────────────────────────────────────────
_LOCK = threading.RLock()
_BASELINE_PY: dict[str, Any] = {}        # env baseline, captured once at startup
_OVERRIDES_META: dict[str, dict] = {}    # key -> {value, is_secret, updated_by, updated_at}
_applied_generation: int = -1
_config_ready: bool = False
_baseline_ready: bool = False
_bootstrapped: bool = False       # one-shot guard for bootstrap_env_overrides()


# ── Type coercion ─────────────────────────────────────────────────────────
def _parse_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    s = str(raw or "").strip()
    if not s:
        return []
    if s.startswith("["):
        try:
            return [str(x) for x in json.loads(s)]
        except Exception:
            pass
    return [item.strip() for item in s.split(",") if item.strip()]


def _coerce(value: Any, vtype: str) -> Any:
    if value is None:
        return None
    if vtype == "bool":
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if vtype == "int":
        return int(value)
    if vtype == "float":
        return float(value)
    if vtype == "list":
        return _parse_list(value)
    if vtype == "json":
        text = str(value).strip()
        if text:
            json.loads(text)  # ValueError si invalide ; stocké tel quel (texte)
        return text
    return str(value)


def _to_env_str(value: Any, vtype: str) -> str:
    if value is None:
        return ""
    if vtype == "bool":
        return "true" if _coerce(value, "bool") else "false"
    if vtype == "list":
        return json.dumps(_parse_list(value))
    return str(value)


def coerce_input(spec: ConfigKeySpec, value: Any) -> Any:
    """Coerce + range-check an admin-supplied value. Raises ValueError on bad input."""
    py = _coerce(value, spec.type)
    if spec.type in ("int", "float") and py is not None:
        if spec.min is not None and py < spec.min:
            raise ValueError(f"{spec.env_name} < {spec.min}")
        if spec.max is not None and py > spec.max:
            raise ValueError(f"{spec.env_name} > {spec.max}")
    if spec.type == "list":
        cleaned, seen = [], set()
        for item in py:
            item = item.strip()
            if item and item not in seen:
                seen.add(item)
                cleaned.append(item)
        return cleaned
    return py


# ── Baseline snapshot (once at startup) ───────────────────────────────────
def snapshot_baseline(force: bool = False) -> None:
    """Capture the ENV baseline for every editable key. Idempotent."""
    global _baseline_ready
    with _LOCK:
        if _baseline_ready and not force:
            return
        from .settings import settings
        for env, spec in EDITABLE_KEYS.items():
            if spec.settings_field:
                _BASELINE_PY[env] = getattr(settings, spec.settings_field, None)
            else:
                raw = os.getenv(env, "")
                try:
                    _BASELINE_PY[env] = _coerce(raw, spec.type) if raw != "" else (
                        [] if spec.type == "list" else "" if spec.type in ("str", "json") else None)
                except (ValueError, TypeError) as e:
                    # Valeur d'environnement hors type (ex. JSON invalide dans les
                    # values du chart) : le pod démarre, la clé vaut « vide », et le
                    # défaut est journalisé plutôt que de bloquer le service.
                    logger.warning("runtime_config: baseline %s ignorée (%s)", env, e)
                    _BASELINE_PY[env] = "" if spec.type in ("str", "json") else None
        _baseline_ready = True


# ── Apply effective state to the live process ─────────────────────────────
def _apply_one(spec: ConfigKeySpec, py: Any) -> None:
    os.environ[spec.env_name] = _to_env_str(py, spec.type)
    if spec.settings_field is not None:
        try:
            from .settings import settings
            setattr(settings, spec.settings_field, py)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("setattr settings.%s failed: %s", spec.settings_field, exc)


# Callbacks appelés après chaque application d'un nouvel état de config
# (ex: invalidation du cache de réponses /config dans app.main — les réponses
# mises en cache ont été bâties avec l'ancienne génération). Enregistrés par
# les consommateurs pour éviter tout import circulaire.
_RELOAD_HOOKS: list = []


def register_reload_hook(fn) -> None:
    if fn not in _RELOAD_HOOKS:
        _RELOAD_HOOKS.append(fn)


def apply_state(overrides_py: dict[str, Any]) -> None:
    """Apply effective = {**baseline, **overrides} to os.environ + settings.

    Idempotent: keys without an override are restored to baseline.
    """
    with _LOCK:
        for env, spec in EDITABLE_KEYS.items():
            py = overrides_py[env] if env in overrides_py else _BASELINE_PY.get(env)
            _apply_one(spec, py)
    for hook in list(_RELOAD_HOOKS):
        try:
            hook()
        except Exception:  # pragma: no cover - un hook ne doit pas casser le reload
            logger.exception("config reload hook failed")


# ── Override-aware accessor (for new code / future dynamic values) ────────
def cfg(env_name: str, default: Any = None, as_list: bool = False) -> Any:
    """Return the effective value (override applied via os.environ) for a key."""
    val = os.environ.get(env_name)
    if val is None:
        val = default
    if as_list:
        return _parse_list(val if val is not None else "")
    return val


def env_baseline(env_name: str) -> Any:
    with _LOCK:
        return _BASELINE_PY.get(env_name)


# ── Effective view (drives the admin API + UI) ────────────────────────────
def _display(py: Any, spec: ConfigKeySpec) -> Any:
    if py is None:
        return "" if spec.type != "list" else []
    if spec.sensitive:
        return mask_secret(str(py))
    if spec.type == "list":
        return _parse_list(py)
    return py


def effective_view() -> list[dict]:
    """Per-key baseline vs effective + diff metadata for the UI/API."""
    out = []
    with _LOCK:
        for env, spec in EDITABLE_KEYS.items():
            baseline_py = _BASELINE_PY.get(env)
            meta = _OVERRIDES_META.get(env)
            override_present = meta is not None
            effective_py = meta["value"] if override_present else baseline_py
            modified = override_present and (effective_py != baseline_py)
            out.append({
                "key": env,
                "label": spec.label,
                "group": spec.group,
                "type": spec.type,
                "hot_reloadable": spec.hot_reloadable,
                "sensitive": spec.sensitive,
                "baseline": _display(baseline_py, spec),
                "effective": _display(effective_py, spec),
                "override_present": override_present,
                "modified": modified,
                "updated_by": meta.get("updated_by") if meta else None,
                "updated_at": meta["updated_at"].isoformat()
                if meta and meta.get("updated_at") else None,
            })
    return out


# ── Readiness & request gate (Stage 9) ───────────────────────────────────
# The gate is only *active* once the background sync has been started on a real
# pod (DB present). In tests / DB-less runs it stays inactive so requests are
# never blocked.
_gate_enabled: bool = False


def enable_request_gate() -> None:
    global _gate_enabled
    _gate_enabled = True


def disable_request_gate() -> None:
    global _gate_enabled
    _gate_enabled = False


def is_config_ready() -> bool:
    return _config_ready


def should_gate_requests() -> bool:
    """True if this pod must refuse business traffic (config never loaded)."""
    return _gate_enabled and not _config_ready


def applied_generation() -> int:
    return _applied_generation


def editing_enabled() -> bool:
    """Kill-switch (default on): set DM_RUNTIME_CONFIG_EDITABLE=false to freeze edits."""
    return os.getenv("DM_RUNTIME_CONFIG_EDITABLE", "true").strip().lower() not in (
        "0", "false", "no", "off")


def to_stored_value(spec: ConfigKeySpec, py: Any) -> str:
    """Canonical string stored in config_overrides.value (before encryption)."""
    if spec.type == "list":
        return json.dumps(_parse_list(py))
    return _to_env_str(py, spec.type)


def wait_until_ready(timeout: float) -> bool:
    """Block up to `timeout` seconds for the first successful config load."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _config_ready:
            return True
        time.sleep(0.2)
    return _config_ready


def start_background(stop_event: threading.Event, role: str | None = None) -> list[threading.Thread]:
    """Start the sync loop + NOTIFY listener as daemon threads. Reusable by the
    FastAPI lifespan and the worker entrypoint."""
    snapshot_baseline()
    threads = [
        threading.Thread(target=run_config_sync_loop, args=(stop_event, role),
                         daemon=True, name="dm-config-sync"),
        threading.Thread(target=run_notify_listener, args=(stop_event,),
                         daemon=True, name="dm-config-notify"),
    ]
    for t in threads:
        t.start()
    return threads


# ── DB helpers ────────────────────────────────────────────────────────────
def _bootstrap_url() -> str | None:
    from .services.db import db_url_bootstrap
    return db_url_bootstrap()


def get_current_generation(conn) -> int | None:
    with conn.cursor() as cur:
        cur.execute("SELECT generation FROM config_state WHERE id = TRUE")
        row = cur.fetchone()
    return int(row[0]) if row else None


def reload_overrides(conn) -> int | None:
    """Reload all overrides from DB, apply them, mark ready. Returns generation."""
    global _applied_generation, _config_ready, _OVERRIDES_META
    from .services.crypto import decrypt_secret
    gen = get_current_generation(conn)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT key, value, value_type, is_secret, updated_by, updated_at "
            "FROM config_overrides")
        rows = cur.fetchall()
    overrides_py: dict[str, Any] = {}
    meta: dict[str, dict] = {}
    for key, value, vtype, is_secret, updated_by, updated_at in rows:
        if key not in EDITABLE_KEYS:
            continue  # ignore stale/unknown keys
        try:
            raw = decrypt_secret(value) if is_secret else value
            py = _coerce(raw, vtype)
        except Exception as exc:
            logger.warning("skipping override %s (decode failed): %s", key, exc)
            continue
        overrides_py[key] = py
        meta[key] = {"value": py, "is_secret": is_secret,
                     "updated_by": updated_by, "updated_at": updated_at}
    with _LOCK:
        _OVERRIDES_META = meta
    apply_state(overrides_py)
    _applied_generation = gen if gen is not None else _applied_generation
    _config_ready = True
    return gen


def bump_generation(conn, actor: str | None) -> int:
    """Increment the generation and NOTIFY listeners (payload = generation only)."""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE config_state SET generation = generation + 1, updated_at = now(), "
            "updated_by = %s WHERE id = TRUE RETURNING generation", (actor,))
        gen = int(cur.fetchone()[0])
        cur.execute("SELECT pg_notify(%s, %s)", (NOTIFY_CHANNEL, str(gen)))
    return gen


def force_local_reload() -> int | None:
    """Open a short-lived connection, reload overrides immediately. Best-effort."""
    from .services.db import get_db_connection
    conn = get_db_connection()
    if conn is None:
        return None
    try:
        conn.autocommit = True
        return reload_overrides(conn)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def bootstrap_env_overrides(connect_timeout: int = 3) -> None:
    """Apply persisted overrides to os.environ + settings AT IMPORT, before the
    modules that capture config at import time run (CORS/MAX_BODY constants, admin
    auth globals like CLIENT_SECRET). This is what makes 'restart-required' keys
    actually take effect on the next boot.

    Called at the very top of app/main.py and app/worker_main.py. Order matters:
    1) snapshot_baseline() captures the deploy-time ENV (before any apply) so the
       admin diff stays correct; 2) overrides are then applied over it.

    Best-effort: if the DB is unreachable or the schema is not yet applied (first
    deploy), the import proceeds on the ENV baseline; the sync loop retries later
    and the /readyz gate holds traffic until the first successful load.

    One-shot: guarded so the worker's explicit call + the app.main import-side
    call don't read the DB twice.
    """
    global _bootstrapped
    if _bootstrapped:
        return
    _bootstrapped = True
    try:
        snapshot_baseline()
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("bootstrap: snapshot_baseline failed: %s", exc)
        return
    if psycopg2 is None:
        return
    url = _bootstrap_url()
    if not url:
        return
    conn = None
    try:
        conn = psycopg2.connect(url, connect_timeout=connect_timeout)
        conn.autocommit = True
        gen = reload_overrides(conn)
        logger.info("bootstrap: runtime overrides applied at import (generation=%s)", gen)
    except Exception as exc:
        logger.info("bootstrap: no overrides applied at import (%s); using ENV baseline", exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# ── Pod enrollment + heartbeat ────────────────────────────────────────────
def _pod_identity(role: str | None) -> dict:
    return {
        "pod_name": socket.gethostname(),
        "node_name": os.getenv("NODE_NAME"),
        "runtime_mode": role or os.getenv("DM_RUNTIME_MODE", "api"),
        "pid": os.getpid(),
        "pod_ip": os.getenv("POD_IP"),
        "port": int(os.getenv("DM_PORT", "3001") or 3001),
        "app_version": os.getenv("DM_APP_VERSION") or os.getenv("APP_VERSION") or "dev",
    }


def enroll(conn, role: str | None) -> None:
    """Register this pod (process start). Increments restart_count on re-enroll."""
    ident = _pod_identity(role)
    h = health.read_health()
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO config_pod_state
                (pod_name, node_name, runtime_mode, pid, pod_ip, port,
                 applied_generation, app_version, restart_count,
                 rss_bytes, mem_limit_bytes, load1, cpu_count, requests_total,
                 started_at, last_heartbeat_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,0,%s,%s,%s,%s,%s, now(), now())
            ON CONFLICT (pod_name) DO UPDATE SET
                restart_count = config_pod_state.restart_count + 1,
                node_name = EXCLUDED.node_name,
                runtime_mode = EXCLUDED.runtime_mode,
                pid = EXCLUDED.pid,
                pod_ip = EXCLUDED.pod_ip,
                port = EXCLUDED.port,
                applied_generation = EXCLUDED.applied_generation,
                app_version = EXCLUDED.app_version,
                rss_bytes = EXCLUDED.rss_bytes,
                mem_limit_bytes = EXCLUDED.mem_limit_bytes,
                load1 = EXCLUDED.load1,
                cpu_count = EXCLUDED.cpu_count,
                requests_total = EXCLUDED.requests_total,
                started_at = now(),
                last_heartbeat_at = now()
            """,
            (ident["pod_name"], ident["node_name"], ident["runtime_mode"], ident["pid"],
             ident["pod_ip"], ident["port"], _applied_generation, ident["app_version"],
             h["rss_bytes"], h["mem_limit_bytes"], h["load1"], h["cpu_count"], h["requests_total"]),
        )


def heartbeat(conn, role: str | None) -> None:
    """Refresh heartbeat + health + applied generation (does not touch restart_count).

    If our row was reaped while we are still alive (transient DB loss longer than
    the TTL), the UPDATE matches nothing — fall back to enroll so the pod
    reappears in the fleet on its next tick.
    """
    ident = _pod_identity(role)
    h = health.read_health()
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE config_pod_state SET
                applied_generation = %s,
                runtime_mode = %s,
                pod_ip = %s,
                rss_bytes = %s,
                mem_limit_bytes = %s,
                load1 = %s,
                cpu_count = %s,
                requests_total = %s,
                last_heartbeat_at = now()
            WHERE pod_name = %s
            """,
            (_applied_generation, ident["runtime_mode"], ident["pod_ip"],
             h["rss_bytes"], h["mem_limit_bytes"], h["load1"], h["cpu_count"],
             h["requests_total"], ident["pod_name"]),
        )
        updated = cur.rowcount
    if not updated:
        enroll(conn, role)


def _pod_ttl_seconds() -> int:
    """A pod silent longer than this is considered gone and reaped from the fleet."""
    try:
        return max(60, int(os.getenv("DM_CONFIG_POD_TTL_SECONDS", "600")))
    except ValueError:
        return 600


def reap_stale_pods(conn) -> int:
    """Delete pods whose heartbeat is older than the TTL. Returns rows removed."""
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM config_pod_state "
            "WHERE last_heartbeat_at < now() - (%s || ' seconds')::interval",
            (str(_pod_ttl_seconds()),))
        return cur.rowcount


# ── Background loops ──────────────────────────────────────────────────────
_wake = threading.Event()
_loop_conn = None
_loop_conn_lock = threading.Lock()


def request_wake() -> None:
    """Wake the sync loop immediately (called by the NOTIFY listener / shutdown)."""
    _wake.set()


def _get_loop_conn():
    global _loop_conn
    with _loop_conn_lock:
        if _loop_conn is not None:
            return _loop_conn
        from .services.db import get_db_connection
        conn = get_db_connection()
        if conn is not None:
            conn.autocommit = True
            _loop_conn = conn
        return _loop_conn


def _reset_loop_conn() -> None:
    global _loop_conn
    with _loop_conn_lock:
        if _loop_conn is not None:
            try:
                _loop_conn.close()
            except Exception:
                pass
        _loop_conn = None


def _poll_interval() -> float:
    try:
        return max(0.5, float(os.getenv("DM_CONFIG_POLL_INTERVAL_SECONDS", "3")))
    except ValueError:
        return 3.0


def run_config_sync_loop(stop_event: threading.Event, role: str | None = None) -> None:
    """Per-pod loop: poll generation, reload on change, enroll/heartbeat. Resilient."""
    snapshot_baseline()
    enrolled = False
    # Stale-pod GC runs only on the admin/all role (single writer) and at most
    # once per minute, so it never races across the fleet.
    reaper_role = (role or "").strip().lower() in ("admin", "all")
    last_reap = 0.0
    logger.info("config sync loop started (role=%s)", role)
    while not stop_event.is_set():
        try:
            conn = _get_loop_conn()
            if conn is None:
                logger.debug("config sync: DB unavailable, retrying")
            else:
                gen = get_current_generation(conn)
                if gen is not None and gen != _applied_generation:
                    reload_overrides(conn)
                if not enrolled:
                    enroll(conn, role)
                    enrolled = True
                else:
                    heartbeat(conn, role)
                if reaper_role and (time.monotonic() - last_reap) > 60:
                    removed = reap_stale_pods(conn)
                    last_reap = time.monotonic()
                    if removed:
                        logger.info("reaped %d stale pod(s) from fleet", removed)
        except Exception as exc:
            logger.warning("config sync loop iteration failed: %s", exc)
            _reset_loop_conn()
            enrolled = False
        _wake.wait(_poll_interval() + random.uniform(0, 0.5))  # nosec B311: random non-crypto, jitter du poll (pas de la crypto)
        _wake.clear()
    _reset_loop_conn()
    logger.info("config sync loop stopped (role=%s)", role)


def run_notify_listener(stop_event: threading.Event) -> None:
    """Dedicated LISTEN connection; on NOTIFY, wake the sync loop. Optional accelerator."""
    if psycopg2 is None:
        return
    import select
    logger.info("config NOTIFY listener started")
    while not stop_event.is_set():
        conn = None
        try:
            url = _bootstrap_url()
            if not url:
                stop_event.wait(5)
                continue
            conn = psycopg2.connect(url)
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(f"LISTEN {NOTIFY_CHANNEL}")
            while not stop_event.is_set():
                if select.select([conn], [], [], 5)[0]:
                    conn.poll()
                    had = bool(conn.notifies)
                    conn.notifies.clear()
                    if had:
                        request_wake()  # poll loop will see the new generation
        except Exception as exc:
            logger.warning("config NOTIFY listener error: %s", exc)
            stop_event.wait(2)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    logger.info("config NOTIFY listener stopped")
