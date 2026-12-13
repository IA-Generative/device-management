-- Device Management — Schema v2 (fresh start)
-- Usage: psql -v ON_ERROR_STOP=1 -d bootstrap -f db/schema.sql

CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS citext;

DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='dev') THEN CREATE ROLE dev LOGIN PASSWORD 'dev'; END IF;
EXCEPTION WHEN insufficient_privilege THEN NULL; END $$;

CREATE OR REPLACE FUNCTION set_updated_at() RETURNS TRIGGER AS $$
BEGIN NEW.updated_at = now(); RETURN NEW; END; $$ LANGUAGE plpgsql;

-- ═══════════════════════════════════════════════════════════════
-- CORE : enrollment, connections, relay, queue
-- ═══════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS provisioning (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    email CITEXT NOT NULL,
    device_name TEXT NOT NULL,
    client_uuid UUID NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING','ENROLLED','REVOKED','FAILED')),
    encryption_key TEXT NOT NULL,
    comments TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_prov_active ON provisioning(client_uuid) WHERE status IN ('PENDING','ENROLLED');
CREATE INDEX IF NOT EXISTS idx_prov_email ON provisioning(email);
CREATE INDEX IF NOT EXISTS idx_prov_client ON provisioning(client_uuid);

CREATE TABLE IF NOT EXISTS device_connections (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    email CITEXT NOT NULL,
    client_uuid UUID NOT NULL,
    action TEXT NOT NULL DEFAULT 'UNKNOWN',
    encryption_key_fingerprint TEXT NOT NULL,
    connected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    source_ip INET,
    user_agent TEXT
);
CREATE INDEX IF NOT EXISTS idx_dc_client ON device_connections(client_uuid, connected_at DESC);
CREATE INDEX IF NOT EXISTS idx_dc_email ON device_connections(email, connected_at DESC);

CREATE TABLE IF NOT EXISTS relay_clients (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    client_uuid UUID NOT NULL,
    email CITEXT NOT NULL,
    relay_client_id TEXT NOT NULL,
    relay_key_hash TEXT NOT NULL,
    allowed_targets TEXT[] NOT NULL DEFAULT ARRAY['keycloak']::text[],
    expires_at TIMESTAMPTZ,
    revoked_at TIMESTAMPTZ,
    comments TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_relay_active_client ON relay_clients(client_uuid) WHERE revoked_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_relay_active_id ON relay_clients(relay_client_id) WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_relay_email ON relay_clients(email);

CREATE TABLE IF NOT EXISTS queue_jobs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    topic TEXT NOT NULL,
    payload JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','processing','done','dead')),
    attempts INT NOT NULL DEFAULT 0,
    max_attempts INT NOT NULL DEFAULT 8,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    locked_at TIMESTAMPTZ,
    lock_owner TEXT,
    dedupe_key TEXT,
    completed_at TIMESTAMPTZ,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_qj_poll ON queue_jobs(status, next_attempt_at, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_qj_dedupe ON queue_jobs(topic, dedupe_key);

CREATE TABLE IF NOT EXISTS queue_job_dead_letters (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    job_id UUID NOT NULL,
    topic TEXT NOT NULL,
    payload JSONB NOT NULL,
    dedupe_key TEXT,
    attempts INT NOT NULL,
    max_attempts INT NOT NULL,
    last_error TEXT
);

-- move_to_dead_letter() fait ON CONFLICT (job_id) : sans cette contrainte,
-- Postgres refuse la requête (InvalidColumnReference), l'exception remonte la
-- boucle du worker et la TUE. Un amont OTLP injoignable suffisait alors à
-- arrêter définitivement le traitement de TOUTE la file — télémétrie comme
-- enrôlements — jusqu'au redémarrage du conteneur.
CREATE UNIQUE INDEX IF NOT EXISTS idx_queue_job_dead_letters_job_id
    ON queue_job_dead_letters (job_id);

-- ═══════════════════════════════════════════════════════════════
-- CATALOGUE : plugins, versions, aliases, env overrides
-- ═══════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS plugins (
    id SERIAL PRIMARY KEY,
    slug VARCHAR(100) NOT NULL,
    name VARCHAR(200) NOT NULL,
    description TEXT,
    intent TEXT,
    key_features JSONB DEFAULT '[]'::jsonb,
    changelog JSONB DEFAULT '[]'::jsonb,
    icon_url TEXT,
    icon_path TEXT,
    source_url TEXT,
    device_type VARCHAR(50) NOT NULL,
    category VARCHAR(100) DEFAULT 'productivity',
    homepage_url TEXT,
    support_email TEXT,
    doc_url TEXT,
    license VARCHAR(100),
    publisher VARCHAR(200) DEFAULT 'DNUM',
    visibility VARCHAR(20) DEFAULT 'public'
        CHECK (visibility IN ('public','internal','hidden')),
    status VARCHAR(20) DEFAULT 'active'
        CHECK (status IN ('draft','active','deprecated','removed')),
    maturity VARCHAR(20) DEFAULT 'release'
        CHECK (maturity IN ('dev','alpha','beta','pre-release','release')),
    access_mode VARCHAR(20) DEFAULT 'open'
        CHECK (access_mode IN ('open','waitlist','keycloak_group')),
    required_group VARCHAR(200),
    config_template JSONB,
    -- Identité d'auto-update (génération des manifests). Constants par plugin.
    extension_id VARCHAR(64),    -- ex. Chrome/Edge ext id (appid gupdate XML)
    gecko_id VARCHAR(128),       -- ex. Firefox/Thunderbird addon id (manifest JSON)
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ DEFAULT now()
);
-- Annoncer la version candidate au catalogue public (bloc « Préversion »).
ALTER TABLE plugins ADD COLUMN IF NOT EXISTS show_candidate BOOLEAN NOT NULL DEFAULT false;
-- Source GitHub des paquets (issue #108) : {repository, component, asset_pattern, channel}.
-- Le jeton d'accès n'est jamais en base (DM_GITHUB_TOKEN, environnement).
ALTER TABLE plugins ADD COLUMN IF NOT EXISTS github_source JSONB;
-- Slug must be unique among non-removed plugins (allows re-using a slug after deletion)
CREATE UNIQUE INDEX IF NOT EXISTS uq_plugins_slug_active ON plugins(slug) WHERE status <> 'removed';
CREATE INDEX IF NOT EXISTS idx_plugins_status ON plugins(status);
CREATE INDEX IF NOT EXISTS idx_plugins_device_type ON plugins(device_type);

CREATE TABLE IF NOT EXISTS plugin_aliases (
    alias VARCHAR(100) PRIMARY KEY,
    plugin_id INT NOT NULL REFERENCES plugins(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_pa_plugin ON plugin_aliases(plugin_id);

CREATE TABLE IF NOT EXISTS plugin_env_overrides (
    id SERIAL PRIMARY KEY,
    plugin_id INT NOT NULL REFERENCES plugins(id) ON DELETE CASCADE,
    environment VARCHAR(50) NOT NULL,
    key VARCHAR(200) NOT NULL,
    value TEXT NOT NULL,
    is_secret BOOLEAN DEFAULT false,
    description TEXT,
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ DEFAULT now(),
    UNIQUE (plugin_id, environment, key)
);
CREATE INDEX IF NOT EXISTS idx_peo ON plugin_env_overrides(plugin_id, environment);

CREATE TABLE IF NOT EXISTS plugin_waitlist (
    id SERIAL PRIMARY KEY,
    plugin_id INT NOT NULL REFERENCES plugins(id) ON DELETE CASCADE,
    email VARCHAR(255) NOT NULL,
    client_uuid VARCHAR(255),
    reason TEXT,
    status VARCHAR(20) DEFAULT 'pending'
        CHECK (status IN ('pending','approved','rejected')),
    reviewed_by VARCHAR(255),
    reviewed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ DEFAULT now(),
    UNIQUE (plugin_id, email)
);
CREATE INDEX IF NOT EXISTS idx_wl ON plugin_waitlist(plugin_id, status);

-- Relevé des releases GitHub d'un plugin (issue #108), tenu par le worker.
-- state : available (importable), imported (déjà au catalogue), refused
-- (import refusé, raison dans reason), ignored (hors canal, sans artefact…).
CREATE TABLE IF NOT EXISTS plugin_github_releases (
    id BIGSERIAL PRIMARY KEY,
    plugin_id INT NOT NULL REFERENCES plugins(id) ON DELETE CASCADE,
    tag VARCHAR(200) NOT NULL,
    version VARCHAR(100) NOT NULL,
    prerelease BOOLEAN NOT NULL DEFAULT false,
    nature VARCHAR(20) NOT NULL DEFAULT 'other',
    asset_name TEXT,
    asset_api_url TEXT,
    signature_api_url TEXT,
    release_url TEXT,
    release_notes TEXT,
    published_at TIMESTAMPTZ,
    state VARCHAR(20) NOT NULL DEFAULT 'available'
        CHECK (state IN ('available','imported','refused','ignored')),
    reason TEXT,
    checked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (plugin_id, tag)
);

-- État du relevé par plugin : dernier essai, dernier succès, erreur lisible,
-- compteur d'échecs (espace les essais), demande « Vérifier maintenant »
-- déposée par l'administration et relevée par le worker.
CREATE TABLE IF NOT EXISTS plugin_github_state (
    plugin_id INT PRIMARY KEY REFERENCES plugins(id) ON DELETE CASCADE,
    checked_at TIMESTAMPTZ,
    succeeded_at TIMESTAMPTZ,
    status VARCHAR(20),
    error_code VARCHAR(40),
    message TEXT,
    failures INT NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ,
    requested_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS alias_access_log (
    id BIGSERIAL PRIMARY KEY,
    alias VARCHAR(100) NOT NULL,
    slug VARCHAR(100) NOT NULL,
    plugin_id INT NOT NULL,
    client_uuid VARCHAR(255),
    source_ip INET,
    accessed_at TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_aal ON alias_access_log(alias, accessed_at DESC);

-- ═══════════════════════════════════════════════════════════════
-- ARTIFACTS, VERSIONS, INSTALLATIONS
-- ═══════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS artifacts (
    id SERIAL PRIMARY KEY,
    device_type VARCHAR(50) NOT NULL,
    platform_variant VARCHAR(50),
    version VARCHAR(50) NOT NULL,
    s3_path TEXT,
    checksum VARCHAR(128),
    min_host_version VARCHAR(50),
    max_host_version VARCHAR(50),
    changelog_url TEXT,
    is_active BOOLEAN DEFAULT true,
    released_at TIMESTAMPTZ DEFAULT now(),
    -- Liste de DM que porte le paquet, relevée à l'envoi (issue #133).
    bootstrap_info JSONB
    -- Unicité : (plugin_id, device_type, platform_variant, version), posée plus bas
    -- avec la colonne plugin_id (issue #62).
);
ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS bootstrap_info JSONB;
-- Enveloppe signée du paquet servi et provenance du paquet reçu (ADR-0006).
ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS signature JSONB;
ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS provenance JSONB;

CREATE TABLE IF NOT EXISTS plugin_versions (
    id SERIAL PRIMARY KEY,
    plugin_id INT NOT NULL REFERENCES plugins(id) ON DELETE CASCADE,
    artifact_id INT REFERENCES artifacts(id),
    version VARCHAR(50) NOT NULL,
    release_notes TEXT,
    download_url TEXT,
    min_host_version VARCHAR(50),
    max_host_version VARCHAR(50),
    status VARCHAR(20) DEFAULT 'draft'
        CHECK (status IN ('draft','published','deprecated','yanked','experimental')),
    distribution_mode VARCHAR(20) DEFAULT 'managed'
        CHECK (distribution_mode IN ('managed','download_link','store','manual')),
    -- Ligne de version : NULL = main/stable (servie par défaut) ; sinon
    -- identifiant de branche (RC, prototype) qui sert de tag d'URL au catalogue.
    -- Une version 'experimental' n'est jamais servie comme « latest main » : elle
    -- n'est atteignable que par version/tag explicite (pull opt-in).
    tag VARCHAR(80),
    hypotheses JSONB,   -- list[str] : questions clés testées par cette version
    published_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ DEFAULT now(),
    UNIQUE (plugin_id, version)
);
CREATE INDEX IF NOT EXISTS idx_pv_plugin ON plugin_versions(plugin_id);
CREATE INDEX IF NOT EXISTS idx_pv_experimental
    ON plugin_versions(plugin_id, tag) WHERE status = 'experimental';

-- Lien 1:N version → artefacts : une release peut porter plusieurs binaires
-- (ex. .crx Chromium + .xpi Gecko) × cibles, désambiguïsés par platform_variant
-- (ex. "chromium-scaleway", "gecko-dgx"). plugin_versions.artifact_id reste utilisé
-- comme artefact principal/legacy (mono-binaire) ; cette table ajoute les variantes.
CREATE TABLE IF NOT EXISTS plugin_version_artifacts (
    id SERIAL PRIMARY KEY,
    plugin_version_id INT NOT NULL REFERENCES plugin_versions(id) ON DELETE CASCADE,
    artifact_id INT NOT NULL REFERENCES artifacts(id) ON DELETE CASCADE,
    platform_variant VARCHAR(50) NOT NULL,
    created_at TIMESTAMPTZ DEFAULT now(),
    UNIQUE (plugin_version_id, platform_variant)
);
CREATE INDEX IF NOT EXISTS idx_pva_version ON plugin_version_artifacts(plugin_version_id);

-- Version générale (issue #40) : « publiée » = disponible pour des campagnes,
-- « générale » = destinée à tout le parc. Les canaux que le logiciel lit seul
-- (feed LibreOffice, manifestes Chromium/Gecko, téléchargement sans version)
-- n'annoncent que la générale ; NULL = repli sur la dernière publiée servable.
-- Ajoutée ICI (et non dans CREATE TABLE plugins) parce que la FK vise
-- plugin_versions, créée après, et parce que le déploiement applique ce fichier
-- par psql sur des bases existantes. Initialisation une seule fois, à l'ajout de
-- la colonne : une générale remise à NULL par l'admin n'est jamais réécrite.
DO $$ BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = current_schema() AND table_name = 'plugins'
      AND column_name = 'general_version_id'
  ) THEN
    ALTER TABLE plugins ADD COLUMN general_version_id INT
      REFERENCES plugin_versions(id) ON DELETE SET NULL;
    UPDATE plugins p SET general_version_id = (
      SELECT pv.id FROM plugin_versions pv
      LEFT JOIN artifacts a ON a.id = pv.artifact_id
      WHERE pv.plugin_id = p.id AND pv.status = 'published'
        AND ((pv.distribution_mode = 'managed'
              AND a.s3_path IS NOT NULL AND a.s3_path <> '')
             OR (pv.distribution_mode IN ('download_link','store')
                 AND pv.download_url IS NOT NULL AND pv.download_url <> ''))
      ORDER BY pv.published_at DESC NULLS LAST, pv.id DESC
      LIMIT 1
    );
  END IF;
END $$;

CREATE TABLE IF NOT EXISTS plugin_installations (
    id SERIAL PRIMARY KEY,
    -- CASCADE comme les FK sœurs (plugin_versions/aliases/…) : sans lui, la
    -- purge d'un plugin 'removed' ayant des installations est bloquée (FK
    -- NO ACTION — constaté DGX). Bases existantes : fixup dans apply_schema.
    plugin_id INT NOT NULL REFERENCES plugins(id) ON DELETE CASCADE,
    client_uuid VARCHAR(255) NOT NULL,
    email VARCHAR(255),
    installed_version VARCHAR(50),
    installed_at TIMESTAMPTZ DEFAULT now(),
    last_seen_at TIMESTAMPTZ DEFAULT now(),
    status VARCHAR(20) DEFAULT 'active'
        CHECK (status IN ('active','inactive','uninstalled')),
    UNIQUE (plugin_id, client_uuid)
);
CREATE INDEX IF NOT EXISTS idx_pi_plugin ON plugin_installations(plugin_id);

-- ═══════════════════════════════════════════════════════════════
-- CAMPAGNES, COHORTES, FEATURE FLAGS
-- ═══════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS cohorts (
    id SERIAL PRIMARY KEY,
    name VARCHAR(100) UNIQUE NOT NULL,
    description TEXT,
    type VARCHAR(20) NOT NULL CHECK (type IN ('manual','percentage','email_pattern','keycloak_group')),
    config JSONB,
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cohort_members (
    cohort_id INT NOT NULL REFERENCES cohorts(id) ON DELETE CASCADE,
    identifier_type VARCHAR(20) NOT NULL CHECK (identifier_type IN ('email','client_uuid')),
    identifier_value VARCHAR(255) NOT NULL,
    added_at TIMESTAMPTZ DEFAULT now(),
    PRIMARY KEY (cohort_id, identifier_type, identifier_value)
);

CREATE TABLE IF NOT EXISTS campaigns (
    id SERIAL PRIMARY KEY,
    name VARCHAR(200) NOT NULL,
    description TEXT,
    type VARCHAR(30) DEFAULT 'plugin_update'
        CHECK (type IN ('plugin_update','config_patch','feature_set')),
    status VARCHAR(20) DEFAULT 'draft'
        CHECK (status IN ('draft','active','paused','completed','rolled_back')),
    environment VARCHAR(50),
    plugin_id INT REFERENCES plugins(id),
    version_id INT REFERENCES plugin_versions(id),
    target_cohort_id INT REFERENCES cohorts(id),
    artifact_id INT REFERENCES artifacts(id),
    rollback_artifact_id INT REFERENCES artifacts(id),
    rollout_config JSONB,
    urgency VARCHAR(10) DEFAULT 'normal' CHECK (urgency IN ('low','normal','critical')),
    deadline_at TIMESTAMPTZ,
    created_by VARCHAR(255),
    -- Campagne d'expérimentation : coexiste avec le rollout général (non
    -- auto-complétée par lui) et sert sa version cible en mode « pin » (contourne
    -- la comparaison de versions, pour les builds suffixées). priority départage
    -- le cas où un device matche plusieurs campagnes actives.
    is_experiment BOOLEAN NOT NULL DEFAULT false,
    priority INT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ DEFAULT now()
);
-- Demander le redémarrage du logiciel hôte après l'installation (directive restart_required).
ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS restart_required BOOLEAN NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS idx_camp_plugin ON campaigns(plugin_id, environment);
CREATE INDEX IF NOT EXISTS idx_camp_experiment
    ON campaigns(plugin_id) WHERE is_experiment = true AND status = 'active';

CREATE TABLE IF NOT EXISTS campaign_device_status (
    campaign_id INT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    client_uuid VARCHAR(255) NOT NULL,
    email VARCHAR(255),
    status VARCHAR(20) DEFAULT 'pending'
        CHECK (status IN ('pending','notified','updated','failed','rolled_back')),
    version_before VARCHAR(50),
    version_after VARCHAR(50),
    error_message TEXT,
    last_contact_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ DEFAULT now(),
    PRIMARY KEY (campaign_id, client_uuid)
);
CREATE INDEX IF NOT EXISTS idx_cds ON campaign_device_status(campaign_id, status);

-- Catalogue des feature flags, SCOPÉ par plugin (plugin_slug, ''=global/legacy).
-- default_value est TRI-ÉTAT (surcharge admin appliquée dans /config) :
--   NULL  = transparent (le template par profil ⊕ overrides cohorte décident),
--   true  = forcé ON, false = forcé OFF.
-- Un flag est enregistré transparent (NULL) au premier import ; le reconcile ne
-- réécrit jamais un état admin déjà posé. deprecated = orphelin (flag disparu du
-- template au dernier import) — marqué, jamais auto-supprimé. Migration des
-- tables existantes : ALTERs idempotents dans app/services/db.py (apply_schema).
CREATE TABLE IF NOT EXISTS feature_flags (
    id SERIAL PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    plugin_slug VARCHAR(100) NOT NULL DEFAULT '',
    description TEXT,
    default_value BOOLEAN,  -- NULL=transparent | true=forcé ON | false=forcé OFF
    deprecated BOOLEAN NOT NULL DEFAULT false,
    -- Version plugin minimale à partir de laquelle le flag s'applique
    -- (NULL = toutes les versions). Gate fail-safe : version inconnue = pas
    -- d'application des overrides de ce flag.
    min_plugin_version VARCHAR(50),
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_feature_flags_slug_name ON feature_flags (plugin_slug, name);
CREATE INDEX IF NOT EXISTS ix_feature_flags_plugin_slug ON feature_flags (plugin_slug);

CREATE TABLE IF NOT EXISTS feature_flag_overrides (
    feature_id INT NOT NULL REFERENCES feature_flags(id) ON DELETE CASCADE,
    cohort_id INT NOT NULL REFERENCES cohorts(id) ON DELETE CASCADE,
    value BOOLEAN NOT NULL,
    min_plugin_version VARCHAR(50),
    -- Référencée par get_flag_overrides et l'ON CONFLICT de create_override :
    -- son absence historique cassait /admin/flags/{id} (UndefinedColumn).
    updated_at TIMESTAMPTZ DEFAULT now(),
    PRIMARY KEY (feature_id, cohort_id)
);

-- ═══════════════════════════════════════════════════════════════
-- COMMUNICATIONS, SONDAGES
-- ═══════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS communications (
    id SERIAL PRIMARY KEY,
    type VARCHAR(20) NOT NULL CHECK (type IN ('announcement','alert','survey','changelog')),
    title VARCHAR(300) NOT NULL,
    body TEXT NOT NULL,
    priority VARCHAR(10) DEFAULT 'normal' CHECK (priority IN ('low','normal','high','critical')),
    target_plugin_id INT REFERENCES plugins(id),
    target_cohort_id INT REFERENCES cohorts(id),
    min_plugin_version VARCHAR(50),
    max_plugin_version VARCHAR(50),
    starts_at TIMESTAMPTZ DEFAULT now(),
    expires_at TIMESTAMPTZ,
    survey_question TEXT,
    survey_choices JSONB,
    survey_allow_multiple BOOLEAN DEFAULT false,
    survey_allow_comment BOOLEAN DEFAULT false,
    status VARCHAR(20) DEFAULT 'draft'
        CHECK (status IN ('draft','active','paused','completed','expired')),
    created_by VARCHAR(255),
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_comm_status ON communications(status, starts_at);

CREATE TABLE IF NOT EXISTS survey_responses (
    id SERIAL PRIMARY KEY,
    communication_id INT NOT NULL REFERENCES communications(id) ON DELETE CASCADE,
    client_uuid VARCHAR(255) NOT NULL,
    email VARCHAR(255),
    choices JSONB NOT NULL,
    comment TEXT,
    responded_at TIMESTAMPTZ DEFAULT now(),
    UNIQUE (communication_id, client_uuid)
);

CREATE TABLE IF NOT EXISTS communication_acks (
    communication_id INT NOT NULL REFERENCES communications(id) ON DELETE CASCADE,
    client_uuid VARCHAR(255) NOT NULL,
    acked_at TIMESTAMPTZ DEFAULT now(),
    PRIMARY KEY (communication_id, client_uuid)
);

-- ═══════════════════════════════════════════════════════════════
-- KEYCLOAK CLIENTS
-- ═══════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS keycloak_clients (
    id SERIAL PRIMARY KEY,
    client_id VARCHAR(200) UNIQUE NOT NULL,
    realm VARCHAR(100) NOT NULL,
    description TEXT,
    client_type VARCHAR(20) DEFAULT 'public' CHECK (client_type IN ('public','confidential')),
    redirect_uris JSONB DEFAULT '[]'::jsonb,
    web_origins JSONB DEFAULT '["*"]'::jsonb,
    pkce_enabled BOOLEAN DEFAULT true,
    direct_access_grants BOOLEAN DEFAULT false,
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS plugin_keycloak_clients (
    plugin_id INT NOT NULL REFERENCES plugins(id) ON DELETE CASCADE,
    keycloak_client_id INT NOT NULL REFERENCES keycloak_clients(id) ON DELETE CASCADE,
    environment VARCHAR(50) NOT NULL,
    PRIMARY KEY (plugin_id, keycloak_client_id, environment)
);

-- ═══════════════════════════════════════════════════════════════
-- TELEMETRIE (events extraits)
-- ═══════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS device_telemetry_events (
    id BIGSERIAL PRIMARY KEY,
    client_uuid VARCHAR(255),
    email VARCHAR(255),
    span_name VARCHAR(100),
    span_ts TIMESTAMPTZ,
    attributes JSONB,
    plugin_version VARCHAR(50),
    source_ip INET,
    created_at TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_dte ON device_telemetry_events(client_uuid, span_ts DESC);

-- ═══════════════════════════════════════════════════════════════
-- EXPORT PARC → bus de la bêta (agrégats d'usage, expurgés à la source)
-- ═══════════════════════════════════════════════════════════════

-- Compteur de téléchargements du catalogue : une ligne par 302 servi par
-- /catalog/{slug}/download (best-effort — un échec d'insert ne casse jamais le
-- téléchargement). Alimente telechargements_cumules de l'export parc.
CREATE TABLE IF NOT EXISTS download_events (
    id BIGSERIAL PRIMARY KEY,
    plugin_slug VARCHAR(100) NOT NULL,
    version_tag VARCHAR(80) NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    via TEXT CHECK (via IN ('catalog','alias'))
);
CREATE INDEX IF NOT EXISTS idx_de_plugin_version ON download_events(plugin_slug, version_tag);

-- Agrégats d'usage locaux (une ligne par jour × plugin × version × fonction),
-- mis à jour INCRÉMENTALEMENT par curseur sur device_telemetry_events.id —
-- jamais de re-scan complet. Valeurs ABSOLUES pour le jour. seq = marqueur du
-- dernier delta où la ligne a changé (sélection delta : seq > dernier acquitté).
CREATE TABLE IF NOT EXISTS parc_agregat (
    jour DATE NOT NULL,
    plugin VARCHAR(50) NOT NULL,
    version VARCHAR(50) NOT NULL,
    fonction VARCHAR(50) NOT NULL,
    appels INT NOT NULL DEFAULT 0,
    postes INT NOT NULL DEFAULT 0,
    erreurs INT NOT NULL DEFAULT 0,
    seq BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (jour, plugin, version, fonction)
);
CREATE INDEX IF NOT EXISTS idx_parc_agregat_seq ON parc_agregat(seq);

-- État des lignes « versions » exportées (miroir local de ce que le bus
-- connaît) : permet de ne mettre dans un delta que les lignes MODIFIÉES, et de
-- calculer l'empreinte de TOUT l'état de la fenêtre. jour = jour de rattachement
-- (les installations sont rattachées au jour courant ; les jours passés restent
-- figés tels qu'exportés).
CREATE TABLE IF NOT EXISTS parc_version_etat (
    jour DATE NOT NULL,
    plugin VARCHAR(50) NOT NULL,
    version VARCHAR(50) NOT NULL,
    canal VARCHAR(20) NOT NULL,
    publiee_le DATE,
    installations INT NOT NULL DEFAULT 0,
    installations_recentes INT NOT NULL DEFAULT 0,
    telechargements_cumules INT NOT NULL DEFAULT 0,
    seq BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (jour, plugin, version)
);

-- État de l'export (ligne unique) : curseur d'agrégation, seq acquitté,
-- dernier envoi. dernier_jour = jour UTC du dernier envoi ACQUITTÉ — sert à
-- détecter la clôture de journée (premier cycle après minuit UTC → instantané).
CREATE TABLE IF NOT EXISTS parc_export_etat (
    id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    curseur_dte BIGINT NOT NULL DEFAULT 0,
    seq BIGINT NOT NULL DEFAULT 0,
    dernier_envoi TIMESTAMPTZ,
    dernier_code INT,
    resyncs INT NOT NULL DEFAULT 0,
    dernier_jour DATE,
    -- « Exporter maintenant » depuis l'admin : demande déposée ici, relevée et
    -- effacée par le worker à son prochain réveil (seul lui a le secret).
    demande_forcee TIMESTAMPTZ
);
ALTER TABLE parc_export_etat ADD COLUMN IF NOT EXISTS demande_forcee TIMESTAMPTZ;
INSERT INTO parc_export_etat (id) VALUES (1) ON CONFLICT (id) DO NOTHING;

-- Journal des cycles d'export (débogage admin) : petite table bornée (~50
-- lignes, taillée à chaque écriture) plutôt qu'un état en mémoire process —
-- visible de tous les pods et survit aux redémarrages.
CREATE TABLE IF NOT EXISTS parc_export_journal (
    id BIGSERIAL PRIMARY KEY,
    heure TIMESTAMPTZ NOT NULL DEFAULT now(),
    type VARCHAR(20) NOT NULL,
    seq BIGINT,
    lignes INT NOT NULL DEFAULT 0,
    code INT,
    duree_ms INT,
    -- Quel pod a fait le cycle (HOSTNAME) : le diagnostic « qui exporte ? » se
    -- lit sur /admin/debug au lieu d'un Job.
    pod VARCHAR(80)
);
ALTER TABLE parc_export_journal ADD COLUMN IF NOT EXISTS pod VARCHAR(80);

-- ═══════════════════════════════════════════════════════════════
-- AUDIT
-- ═══════════════════════════════════════════════════════════════

CREATE TABLE IF NOT EXISTS admin_audit_log (
    id BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor_email TEXT,
    actor_sub TEXT,
    action TEXT NOT NULL,
    resource_type TEXT,
    resource_id TEXT,
    payload JSONB,
    ip_address INET,
    user_agent TEXT,
    -- Plugin concerné, rempli À L'ÉCRITURE par le helper audit_log (dérivation
    -- ressource/payload/catalogue). Migration + backfill one-shot de
    -- l'historique : app/services/db.py (apply_schema).
    plugin_slug VARCHAR(100)
);
CREATE INDEX IF NOT EXISTS idx_audit_at ON admin_audit_log(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_actor ON admin_audit_log(actor_email);
CREATE INDEX IF NOT EXISTS idx_audit_plugin ON admin_audit_log(plugin_slug);

-- ═══════════════════════════════════════════════════════════════
-- RUNTIME CONFIG OVERRIDES (admin-editable, propagated across pods)
-- ═══════════════════════════════════════════════════════════════

-- Single-row monotonically increasing generation counter for cross-pod change
-- detection. Pods poll this row; a bump means "reload overrides".
CREATE TABLE IF NOT EXISTS config_state (
    id          BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),  -- enforces one row
    generation  BIGINT NOT NULL DEFAULT 1,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by  TEXT
);
INSERT INTO config_state (id, generation) VALUES (TRUE, 1) ON CONFLICT (id) DO NOTHING;

-- Per-key overrides. Effective value = override ?? ENV baseline. DELETE = reset.
CREATE TABLE IF NOT EXISTS config_overrides (
    key         TEXT PRIMARY KEY,        -- canonical ENV name (e.g. LLM_BASE_URL)
    value       TEXT NOT NULL,           -- value; Fernet-encrypted if is_secret; JSON if value_type='list'
    value_type  TEXT NOT NULL CHECK (value_type IN ('bool','int','float','str','list')),
    is_secret   BOOLEAN NOT NULL DEFAULT FALSE,
    updated_by  TEXT,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Enrollment + propagation + health, one row per running pod.
CREATE TABLE IF NOT EXISTS config_pod_state (
    pod_name           TEXT PRIMARY KEY,            -- socket.gethostname() (k8s pod name)
    node_name          TEXT,                        -- k8s node (Downward API spec.nodeName)
    runtime_mode       TEXT NOT NULL,               -- api | admin | worker | all
    pid                INT,
    pod_ip             TEXT,                        -- POD_IP (Downward API) for active verify
    port               INT,
    applied_generation BIGINT NOT NULL DEFAULT 0,
    app_version        TEXT,
    restart_count      INT NOT NULL DEFAULT 0,      -- restarts detected for this pod_name
    rss_bytes          BIGINT,                      -- process resident memory
    mem_limit_bytes    BIGINT,                      -- cgroup limit (if available)
    load1              REAL,                        -- 1-min load average
    cpu_count          INT,
    requests_total     BIGINT,                      -- requests served since start (cumulative)
    started_at         TIMESTAMPTZ NOT NULL DEFAULT now(),  -- current process start → uptime
    last_heartbeat_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_cps_heartbeat ON config_pod_state(last_heartbeat_at DESC);

-- ═══════════════════════════════════════════════════════════════
-- PROXY LLM : compteurs de quota par utilisateur (fenêtre fixe)
-- ═══════════════════════════════════════════════════════════════

-- Une ligne par (subject = client_uuid du relay client, fenêtre) ; créée lazy à
-- la première requête via UPSERT atomique. Compteurs PARTAGÉS entre tous les
-- réplicas llm-proxy (aucun état local) — cf. app/llm/throttle.py.
CREATE TABLE IF NOT EXISTS llm_quota_counters (
    subject       TEXT        NOT NULL,
    window_start  TIMESTAMPTZ NOT NULL,
    count         INT         NOT NULL DEFAULT 0,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (subject, window_start)
);
CREATE INDEX IF NOT EXISTS idx_llm_quota_window ON llm_quota_counters(window_start);

-- Trafic LLM agrégé par bucket de 5 min (app/llm/traffic.py, flush périodique
-- UPSERT) — alimente l'histogramme chat/embeddings du dashboard admin. Table
-- volontairement AGRÉGÉE (jamais une ligne par appel : rafales d'embeddings).
CREATE TABLE IF NOT EXISTS llm_traffic (
    bucket_ts TIMESTAMPTZ NOT NULL,
    route VARCHAR(30) NOT NULL,            -- 'chat' | 'embeddings' | 'models'
    model VARCHAR(200) NOT NULL DEFAULT '',
    status_class VARCHAR(5) NOT NULL,      -- '2xx' | '4xx' | '5xx' | '0xx'
    count INT NOT NULL DEFAULT 0,
    duration_ms_sum BIGINT NOT NULL DEFAULT 0,
    duration_ms_max INT NOT NULL DEFAULT 0,
    tokens_sum BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (bucket_ts, route, model, status_class)
);
CREATE INDEX IF NOT EXISTS idx_llm_traffic_bucket ON llm_traffic(bucket_ts DESC);

-- ═══════════════════════════════════════════════════════════════
-- ═══════════════════════════════════════════════════════════════
-- GRANTS (dev role)
-- ═══════════════════════════════════════════════════════════════

DO $$ BEGIN
  PERFORM 1 FROM pg_roles WHERE rolname = 'dev';
  IF FOUND THEN
    GRANT CONNECT ON DATABASE bootstrap TO dev;
    GRANT USAGE ON SCHEMA public TO dev;
    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO dev;
    GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO dev;
    ALTER DEFAULT PRIVILEGES IN SCHEMA public
      GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO dev;
    ALTER DEFAULT PRIVILEGES IN SCHEMA public
      GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO dev;
  END IF;
EXCEPTION WHEN insufficient_privilege THEN NULL;
END $$;

-- Clés d'API personnelles (migration 013) : appeler l'API au nom de quelqu'un.
-- Seul le SHA-256 du secret est stocké ; la clé n'est montrée qu'à sa création.
CREATE TABLE IF NOT EXISTS api_keys (
    id BIGSERIAL PRIMARY KEY,
    key_id VARCHAR(12) NOT NULL UNIQUE,
    secret_hash CHAR(64) NOT NULL,
    label VARCHAR(100) NOT NULL,
    owner_email TEXT NOT NULL,
    scopes TEXT[] NOT NULL DEFAULT '{}',
    plugins TEXT[] NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by TEXT,
    expires_at TIMESTAMPTZ NOT NULL,
    last_used_at TIMESTAMPTZ,
    last_used_ip TEXT,
    renewed_at TIMESTAMPTZ,
    renewed_by TEXT,
    revoked_at TIMESTAMPTZ,
    revoked_by TEXT
);
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS renewed_at TIMESTAMPTZ;
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS renewed_by TEXT;
CREATE INDEX IF NOT EXISTS api_keys_owner_idx ON api_keys (owner_email);

-- Un artefact appartient à un plugin (issue #62). Sans cette colonne, deux plugins
-- du catalogue de même device_type publiant le même numéro se disputaient un seul
-- artefact. Ajoutée ICI, après campaigns, parce que l'initialisation lit les tables
-- qui référencent l'artefact. Initialisation une seule fois, à l'ajout de la
-- colonne, et seulement quand le propriétaire est certain : un seul plugin
-- référence l'artefact, ou un seul plugin porte ce device_type. Les autres restent
-- NULL : le premier plugin qui republie ce numéro les reprend (create_artifact).
DO $$ BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = current_schema() AND table_name = 'artifacts'
      AND column_name = 'plugin_id'
  ) THEN
    ALTER TABLE artifacts ADD COLUMN plugin_id INT
      REFERENCES plugins(id) ON DELETE SET NULL;
    WITH owners AS (
      SELECT artifact_id, plugin_id FROM plugin_versions
       WHERE artifact_id IS NOT NULL AND plugin_id IS NOT NULL
      UNION
      SELECT pva.artifact_id, pv.plugin_id
        FROM plugin_version_artifacts pva
        JOIN plugin_versions pv ON pv.id = pva.plugin_version_id
       WHERE pv.plugin_id IS NOT NULL
      UNION
      SELECT artifact_id, plugin_id FROM campaigns
       WHERE artifact_id IS NOT NULL AND plugin_id IS NOT NULL
      UNION
      SELECT rollback_artifact_id, plugin_id FROM campaigns
       WHERE rollback_artifact_id IS NOT NULL AND plugin_id IS NOT NULL
    ), single_owner AS (
      SELECT artifact_id, MIN(plugin_id) AS plugin_id
        FROM owners GROUP BY artifact_id
      HAVING COUNT(DISTINCT plugin_id) = 1
    )
    UPDATE artifacts a SET plugin_id = s.plugin_id
      FROM single_owner s WHERE a.id = s.artifact_id;
    UPDATE artifacts a SET plugin_id = (
      SELECT MIN(p.id) FROM plugins p WHERE p.device_type = a.device_type
    )
    WHERE a.plugin_id IS NULL
      AND (SELECT COUNT(*) FROM plugins p WHERE p.device_type = a.device_type) = 1;
  END IF;
END $$;
CREATE INDEX IF NOT EXISTS idx_artifacts_plugin ON artifacts (plugin_id);
-- Le plugin dans la clé (issue #62) : deux plugins de même type publient chacun
-- leur artefact pour un même numéro. Nouvel index d'abord, ancienne contrainte
-- ensuite (alembic 015).
CREATE UNIQUE INDEX IF NOT EXISTS artifacts_plugin_number_key
    ON artifacts (plugin_id, device_type, platform_variant, version);
ALTER TABLE artifacts DROP CONSTRAINT IF EXISTS artifacts_device_type_platform_variant_version_key;

-- Une cohorte désigne des personnes, par leur adresse (issue #179) : un membre
-- désigné par un UUID d'installation est remplacé par l'adresse connue de cette
-- installation (paire relais en cours, sinon la plus récente, sinon la dernière
-- vue par /config). Sans adresse connue, il reste, ignoré (alembic 016).
-- Une seule fois par base : la ligne laissée au journal d'audit empêche de le
-- refaire, pour qu'un membre resté sans adresse ne soit pas relu à un démarrage suivant.
WITH known AS (
  SELECT * FROM (
    SELECT cm.cohort_id, cm.identifier_value AS installation, cm.added_at,
           CASE WHEN position('@' in cm.identifier_value) > 0 THEN btrim(cm.identifier_value)
           ELSE COALESCE(
             (SELECT btrim(rc.email::text) FROM relay_clients rc
               WHERE rc.client_uuid::text = lower(cm.identifier_value)
                 AND btrim(rc.email::text) <> ''
               ORDER BY (rc.revoked_at IS NULL) DESC, rc.created_at DESC LIMIT 1),
             (SELECT btrim(pi.email) FROM plugin_installations pi
               WHERE pi.client_uuid = cm.identifier_value
                 AND btrim(COALESCE(pi.email, '')) <> ''
               ORDER BY pi.last_seen_at DESC NULLS LAST LIMIT 1)
           ) END AS address
      FROM cohort_members cm
     WHERE cm.identifier_type = 'client_uuid'
       AND NOT EXISTS (SELECT 1 FROM admin_audit_log WHERE action = 'cohort.uuid_members_replaced')
  ) candidates
  WHERE address IS NOT NULL AND length(address) <= 255
), added AS (
  INSERT INTO cohort_members (cohort_id, identifier_type, identifier_value, added_at)
  SELECT DISTINCT ON (k.cohort_id, lower(k.address)) k.cohort_id, 'email', k.address, k.added_at
    FROM known k
   WHERE NOT EXISTS (
           SELECT 1 FROM cohort_members m
            WHERE m.cohort_id = k.cohort_id AND m.identifier_type = 'email'
              AND lower(m.identifier_value) = lower(k.address))
   ORDER BY k.cohort_id, lower(k.address), k.added_at, k.address
  ON CONFLICT DO NOTHING
), removed AS (
  DELETE FROM cohort_members cm USING known k
   WHERE cm.identifier_type = 'client_uuid'
     AND cm.cohort_id = k.cohort_id AND cm.identifier_value = k.installation
  RETURNING 1
)
INSERT INTO admin_audit_log (actor_email, actor_sub, action, resource_type, payload)
SELECT 'migration', 'alembic-016', 'cohort.uuid_members_replaced', 'cohort',
       jsonb_build_object(
         'replaced', (SELECT count(*) FROM removed),
         'left', (SELECT count(*) FROM cohort_members WHERE identifier_type = 'client_uuid')
                 - (SELECT count(*) FROM removed))
 WHERE NOT EXISTS (SELECT 1 FROM admin_audit_log WHERE action = 'cohort.uuid_members_replaced')
RETURNING (payload->>'replaced')::int, (payload->>'left')::int;

-- Un seul pourcentage, le palier de campagne (issue #188) : une campagne ordinaire
-- qui visait une cohorte « pourcentage » perd sa cohorte et reçoit un palier fixe à
-- ce pourcentage, écrit aussi comme un palier de cent ans pour la version précédente.
-- La cohorte que plus rien ne vise est supprimée ; les autres restent, et n'admettent
-- plus personne (alembic 017).
-- Rejoué, il ne convertit que ce qu'un pod de la version précédente a écrit depuis ; il
-- n'écrit au journal d'audit qu'au premier passage et quand il change quelque chose.
WITH todo AS (
  SELECT c.id AS campaign_id,
         LEAST(GREATEST(
           CASE
             WHEN jsonb_typeof(cfg.config -> 'percentage') = 'number'
                  AND (cfg.config ->> 'percentage')::numeric = trunc((cfg.config ->> 'percentage')::numeric)
               THEN (cfg.config ->> 'percentage')::numeric
             WHEN jsonb_typeof(cfg.config -> 'percentage') = 'string'
                  AND btrim(cfg.config ->> 'percentage') ~ '^[+-]?[0-9]+$'
               THEN btrim(cfg.config ->> 'percentage')::numeric
             ELSE 0
           END, 0), 100)::int AS pct
    FROM campaigns c
    JOIN cohorts co ON co.id = c.target_cohort_id
    CROSS JOIN LATERAL (SELECT CASE
             WHEN jsonb_typeof(co.config) = 'string' AND pg_input_is_valid(co.config #>> '{}', 'jsonb')
               THEN (co.config #>> '{}')::jsonb
             ELSE co.config
           END AS config) cfg
   WHERE co.type = 'percentage'
     AND COALESCE(c.is_experiment, false) = false
), moved AS (
  UPDATE campaigns c
     SET target_cohort_id = NULL,
         rollout_config = CASE WHEN t.pct >= 100 THEN NULL ELSE jsonb_build_object(
           'fixed_percent', t.pct,
           'stages', jsonb_build_array(jsonb_build_object(
             'percent', t.pct, 'duration_hours', 876000, 'label', 'Palier fixe'))) END,
         updated_at = now()
    FROM todo t
   WHERE c.id = t.campaign_id
  RETURNING 1
), deleted AS (
  DELETE FROM cohorts co
   WHERE co.type = 'percentage'
     AND NOT EXISTS (SELECT 1 FROM campaigns c
                      WHERE c.target_cohort_id = co.id
                        AND c.id NOT IN (SELECT campaign_id FROM todo))
     AND NOT EXISTS (SELECT 1 FROM feature_flag_overrides o WHERE o.cohort_id = co.id)
     AND NOT EXISTS (SELECT 1 FROM communications m WHERE m.target_cohort_id = co.id)
  RETURNING 1
)
INSERT INTO admin_audit_log (actor_email, actor_sub, action, resource_type, payload)
SELECT 'migration', 'alembic-017', 'cohort.percentage_retired', 'cohort',
       jsonb_build_object(
         'moved', (SELECT count(*) FROM moved),
         'deleted', (SELECT count(*) FROM deleted),
         'kept', (SELECT count(*) FROM cohorts WHERE type = 'percentage')
                 - (SELECT count(*) FROM deleted),
         'experiments', (SELECT count(*) FROM campaigns c
                           JOIN cohorts co ON co.id = c.target_cohort_id
                          WHERE co.type = 'percentage' AND COALESCE(c.is_experiment, false) = true))
 WHERE NOT EXISTS (SELECT 1 FROM admin_audit_log WHERE action = 'cohort.percentage_retired')
    OR EXISTS (SELECT 1 FROM moved) OR EXISTS (SELECT 1 FROM deleted)
RETURNING (payload->>'moved')::int, (payload->>'deleted')::int,
          (payload->>'kept')::int, (payload->>'experiments')::int;

-- Cohortes qui suivent des groupes Keycloak (#181, migration 018) : origine des
-- membres, adresses exclues à la main, état de la dernière lecture.
ALTER TABLE cohort_members
    ADD COLUMN IF NOT EXISTS source VARCHAR(20) NOT NULL DEFAULT 'manual'
    CHECK (source IN ('manual','keycloak'));

CREATE TABLE IF NOT EXISTS cohort_exclusions (
    cohort_id INT NOT NULL REFERENCES cohorts(id) ON DELETE CASCADE,
    address VARCHAR(255) NOT NULL,
    source VARCHAR(20) NOT NULL DEFAULT 'keycloak' CHECK (source IN ('manual','keycloak')),
    excluded_at TIMESTAMPTZ DEFAULT now(),
    PRIMARY KEY (cohort_id, address)
);

CREATE TABLE IF NOT EXISTS cohort_keycloak_sync (
    cohort_id INT PRIMARY KEY REFERENCES cohorts(id) ON DELETE CASCADE,
    synced_at TIMESTAMPTZ,
    error TEXT,
    error_at TIMESTAMPTZ,
    missing_groups JSONB NOT NULL DEFAULT '[]'::jsonb
);
