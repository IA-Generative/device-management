import os

from pydantic import Field

try:
    # Pydantic v2 stack (preferred)
    from pydantic_settings import BaseSettings, SettingsConfigDict
    _HAS_PYDANTIC_V2_SETTINGS = True
except Exception:
    # Compatibility for environments still pinned to pydantic v1.
    from pydantic import BaseSettings
    SettingsConfigDict = None
    _HAS_PYDANTIC_V2_SETTINGS = False


def _default_database_url() -> str:
    if os.getenv("DATABASE_URL"):
        return os.getenv("DATABASE_URL", "")
    if os.getenv("RELOAD", "").lower() == "true":
        return "postgresql://dev:dev@localhost:5432/bootstrap"
    return ""


def _env_default(*keys: str, default: str) -> str:
    for key in keys:
        value = os.getenv(key)
        if value is not None and value != "":
            return value
    return default


def _keycloak_realm_url() -> str:
    """Derive the full realm issuer URL from KEYCLOAK_ISSUER_URL + KEYCLOAK_REALM.

    Returns e.g. ``https://sso.example.com/realms/openwebui``.
    Falls back to KEYCLOAK_ISSUER_URL alone when KEYCLOAK_REALM is not set.
    """
    base = os.getenv("KEYCLOAK_ISSUER_URL", "").strip().rstrip("/")
    realm = os.getenv("KEYCLOAK_REALM", "").strip()
    if base and realm:
        return f"{base}/realms/{realm}"
    return base


class Settings(BaseSettings):
    if _HAS_PYDANTIC_V2_SETTINGS:
        model_config = SettingsConfigDict(env_prefix="DM_", extra="ignore")
    else:
        class Config:
            env_prefix = "DM_"
            extra = "ignore"

    # API
    allow_origins: str = Field(default="*")  # CSV list
    max_body_size_mb: int = Field(default=10)
    uvicorn_workers: int = Field(default=1)
    uvicorn_access_log: bool = Field(default=False)
    uvicorn_timeout_keep_alive: int = Field(default=10)

    # Rate limiting léger (en mémoire, par IP). OFF par défaut pour ne rien
    # casser ; à activer via DM_RATELIMIT_ENABLED sur les environnements exposés.
    ratelimit_enabled: bool = Field(default=False)
    ratelimit_suggest_per_min: int = Field(default=30)

    # Config endpoint
    config_enabled: bool = Field(default=True)
    app_env: str = Field(default="dev")
    enroll_url: str = Field(default="/enroll")

    # Startup DB bootstrap (role/database/schema auto-creation via an admin
    # DSN — see _startup_db_init in main.py). OFF by default: production is
    # expected to be handed an already-existing database (created and
    # granted by ops/DBA out-of-band) that only the Alembic migration Job
    # populates, not something every replica creates for itself on boot.
    # Enable for local/dev convenience only (docker-compose sets this true).
    db_auto_bootstrap: bool = Field(default=False)

    # Local storage for enroll payloads
    enroll_dir: str = Field(default="/data/enroll")
    store_enroll_locally: bool = Field(default=True)

    # S3 for enroll payloads (optional)
    store_enroll_s3: bool = Field(default=False)
    s3_bucket: str | None = Field(default=None)
    s3_prefix_enroll: str = Field(default="enroll/")

    # S3 binaries
    s3_prefix_binaries: str = Field(default="binaries/")
    binaries_mode: str = Field(default="presign")  # "presign" or "proxy" or "local"
    presign_ttl_seconds: int = Field(default=300)
    s3_endpoint_url: str | None = Field(default=None)
    aws_region: str | None = Field(default=None)
    local_binaries_dir: str = Field(default="/data/content/binaries")
    config_dir: str = Field(default="/data/content/config")

    # Telemetry relay / token rotation
    telemetry_enabled: bool = Field(default=True)
    telemetry_public_endpoint: str = Field(
        default_factory=lambda: _env_default("TELEMETRY_PUBLIC_ENDPOINT", default="/telemetry/v1/traces")
    )
    telemetry_authorization_type: str = Field(
        default_factory=lambda: _env_default("TELEMETRY_AUTHORIZATION_TYPE", default="Bearer")
    )
    telemetry_upstream_endpoint: str = Field(
        default_factory=lambda: _env_default(
            "TELEMETRY_UPSTREAM_ENDPOINT",
            default="http://otel-collector.telemetry.svc.cluster.local:4318/v1/traces",
        )
    )
    telemetry_upstream_auth_type: str = Field(
        default_factory=lambda: _env_default("TELEMETRY_UPSTREAM_AUTH_TYPE", default="Bearer")
    )
    telemetry_upstream_key: str = Field(
        default_factory=lambda: _env_default("TELEMETRY_UPSTREAM_KEY", default="")
    )
    telemetry_token_ttl_seconds: int = Field(default=300)
    telemetry_token_signing_key: str = Field(default="")
    telemetry_require_token: bool = Field(default=True)
    telemetry_max_body_size_mb: int = Field(default=2)

    # Postgres queue / workers
    runtime_mode: str = Field(default="api")  # api | worker | all
    queue_enabled: bool = Field(default=False)
    queue_batch_size: int = Field(default=50)
    queue_poll_interval_seconds: float = Field(default=0.5)
    queue_lock_ttl_seconds: int = Field(default=60)
    queue_default_max_attempts: int = Field(default=8)
    queue_retry_base_seconds: int = Field(default=2)
    queue_retry_max_seconds: int = Field(default=300)
    queue_retry_jitter_seconds: float = Field(default=1.0)
    queue_admin_token: str = Field(default="")

    # Compte de service qui lit les groupes Keycloak et leurs membres pour les
    # cohortes (issue #181) : vide = fonction éteinte. Le realm est celui de la
    # connexion à l'administration, sauf adresse donnée ici.
    keycloak_groups_client_id: str = Field(default="")
    keycloak_groups_client_secret: str = Field(default="")
    keycloak_groups_realm_url: str = Field(
        default_factory=lambda: _env_default("ADMIN_OIDC_ISSUER_URL", default="") or _keycloak_realm_url()
    )
    metrics_enabled: bool = Field(default=True)

    # Relay auth (plugin -> relay -> DM authorize)
    relay_enabled: bool = Field(default=True)
    relay_proxy_shared_token: str = Field(default="")
    relay_secret_pepper: str = Field(default="change-me-relay-pepper")
    relay_key_ttl_seconds: int = Field(default=30 * 24 * 3600)
    relay_allowed_targets_csv: str = Field(default="keycloak")
    relay_require_key_for_secrets: bool = Field(default=True)
    relay_force_keycloak_endpoints: bool = Field(default=False)

    # PKCE/OIDC access-token verification
    auth_verify_access_token: bool = Field(default=True)
    auth_issuer_url: str = Field(
        default_factory=lambda: _env_default("AUTH_ISSUER_URL", default="") or _keycloak_realm_url()
    )
    auth_jwks_url: str = Field(
        default_factory=lambda: _env_default("AUTH_JWKS_URL", default="")
    )
    auth_audience: str = Field(
        default_factory=lambda: _env_default("AUTH_AUDIENCE", "KEYCLOAK_CLIENT_ID", default="")
    )
    auth_allowed_algorithms_csv: str = Field(default="RS256")
    auth_leeway_seconds: int = Field(default=30)
    auth_jwks_cache_ttl_seconds: int = Field(default=600)

    # Export parc → bus de la bêta (agrégats d'usage des plugins, expurgés à la
    # source). URL vide = export non configuré (le job ne fait rien).
    parc_export_url: str = Field(
        default_factory=lambda: _env_default("PARC_EXPORT_URL", default="")
    )
    parc_export_secret: str = Field(
        default_factory=lambda: _env_default("PARC_EXPORT_SECRET", default="")
    )
    # runtime-éditables depuis la page debug (DM_PARC_EXPORT_* prime, nom nu du
    # contrat accepté en repli, comme les clés télémétrie).
    parc_export_enabled: bool = Field(
        default_factory=lambda: _env_default("PARC_EXPORT_ENABLED", default="false")
    )
    parc_export_intervalle_s: int = Field(
        default_factory=lambda: _env_default("PARC_EXPORT_INTERVALLE_S", default="300")
    )
    parc_instance_label: str = Field(
        default_factory=lambda: _env_default("PARC_INSTANCE_LABEL", default="dm-x")
    )
    # Plugins optionnels du contrat ouverts par cette instance (liste à virgules,
    # ex. "eloignement"). À n'ouvrir qu'une fois le bus prêt à les recevoir.
    parc_export_plugins_optionnels: str = Field(
        default_factory=lambda: _env_default("PARC_EXPORT_PLUGINS_OPTIONNELS", default="")
    )
    # Plugins à petits effectifs : `postes` sort à 0 sous ce seuil.
    parc_export_seuil_postes: int = Field(
        default_factory=lambda: _env_default("PARC_EXPORT_SEUIL_POSTES", default="5")
    )
    # Rétention de la télémétrie brute locale (patron PURGE_AFTER_DAYS de
    # app/llm/traffic.py) : purge opportuniste des lignes plus vieilles que N jours.
    telemetry_retention_days: int = Field(default=30)

    # Deploy environments (JSON list or comma-separated names)
    # Each env: name, label, strategy (patch_all | progressive | choice), confirm_name (bool)
    deploy_environments_json: str = Field(default='[{"name":"dev","label":"Dev","strategy":"patch_all","confirm_name":false},{"name":"int","label":"Integration","strategy":"patch_all","confirm_name":false},{"name":"beta","label":"Beta","strategy":"choice","confirm_name":false},{"name":"preview","label":"Preview","strategy":"choice","confirm_name":false},{"name":"prod","label":"Production","strategy":"progressive","confirm_name":true}]')

    # Database (optional, used by local tooling)
    database_url: str = Field(default_factory=_default_database_url)


settings = Settings()
