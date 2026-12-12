# Developer README

Guide operations pour le service Device Management (dev local + Kubernetes).

## Services

| Service | Port | Description |
|---------|------|-------------|
| device-management | 8089 | API FastAPI + Admin UI |
| relay-assistant | 8088 | Proxy nginx (Keycloak, LLM, MCR) |
| queue-worker | — | Worker asynchrone (telemetrie, jobs) |
| postgres | 5432 | Base de donnees |
| adminer | 8080 | Admin DB |

## Plugins geres

| device_name | device_type | Alias | Maturite |
|-------------|-------------|-------|----------|
| `mirai-libreoffice` | libreoffice | `libreoffice` | release |
| `mirai-matisse` | matisse | `matisse` | beta |

- `device_name` = identifiant universel (URL, catalogue, matching)
- `device_type` = detail interne (chargement template config)
- `alias` = retrocompatibilite (les anciens chemins fonctionnent toujours)

## Quick Start (Docker Compose)

```bash
cd deploy/docker
docker compose up -d --build
```

Verification :
```bash
curl -sS http://localhost:8089/healthz | python3 -m json.tool
curl -sS 'http://localhost:8089/config/mirai-libreoffice/config.json?profile=dev' | python3 -m json.tool
```

Admin UI : http://localhost:8089/admin/ (auto-login en dev)

## Pipeline de configuration

Quand un plugin appelle `/config/{x}/config.json?profile=dev` :

```
 1. RESOLVE     x → (device_name, device_type, plugin_id, resolved_via)
                slug "mirai-libreoffice" → match | alias "libreoffice" → lookup + LOG | → 400
 2. TEMPLATE    plugins.config_template (DB) → merge default + section profil
                Fallback : config/{device_name}/ ou config/{device_type}/ (fichier)
 3. INJECTION   force device_name, config_path, bootstrap_url
 4. SUBSTITUTION ${{VAR}} → valeurs env systeme (LLM, Keycloak, etc.)
 5. OVERRIDES DM telemetrie, relay, links (DM_LINKS ⊕ DM_LINKS_BY_APP[device_type] ⊕ template)
 6. OVERRIDES CATALOGUE  plugin_env_overrides (par plugin + profil ; cle `links` fusionnee par id)
 7. KEYCLOAK    plugin_keycloak_clients → injecte client_id + realm
 8. ACCESS CTRL open | waitlist | keycloak_group
 9. SCRUB       secrets masques si pas de relay credentials
10. ENRICHMENT  campaigns, features, communications
```

Templates config :
- **Source principale** : `plugins.config_template` (JSONB en DB, format dm-config.json)
- **Fallback fichier** : `config/{device_name}/` puis `config/{device_type}/`
- **Profils libres** : `?profile=local|dev|int|prod|staging|dgx|...`

Format dm-config.json (default + sections par env) :
```json
{ "default": {...}, "local": {...}, "dev": {"llm_base_urls": "${{LLM_BASE_URL}}"}, "prod": {...} }
```
Les sections serveur sont auto-completees avec les placeholders `${{VAR}}` si manquants.

> **Regle mainteneur — ecriture de `plugins.config_template`.** Six chemins ecrivent
> cette colonne (api deploy, admin deploy/create, edition config-template, migration,
> creation catalogue, upload de version), dont des INSERT invisibles a un grep
> `UPDATE plugins`. Toute logique « a l'import » (reconciliation des feature flags,
> etc.) DOIT passer par le wrapper unique `flags.safe_reconcile_catalog` — un chemin
> qui le contourne diverge silencieusement (constate en reel : flags non importes
> sur les 2 chemins Catalogue, DM 0.9.10).

Fichiers sur disque (fallback, retrocompat) :
```
config/
  mirai-libreoffice/config.json, config.dev.json, config.int.json
  matisse/config.json, config.dev.json, config.int.json
```

## Base de donnees

### Schema unique consolide

Un seul fichier `db/schema.sql` contient tout le schema (plus de migrations incrementales).

```bash
# Reset complet (Scaleway)
kubectl -n bootstrap exec deploy/device-management -- python -c "
import psycopg2
conn = psycopg2.connect('postgresql://postgres:postgres@postgres:5432/bootstrap')
conn.autocommit = True
cur = conn.cursor()
cur.execute('DROP SCHEMA public CASCADE')
cur.execute('CREATE SCHEMA public')
with open('/app/db/schema.sql') as f: cur.execute(f.read())
cur.execute(\"SELECT COUNT(*) FROM pg_tables WHERE schemaname='public'\")
print(f'{cur.fetchone()[0]} tables creees')
conn.close()
"
```

### Tables principales

| Groupe | Tables |
|--------|--------|
| **Core** | `provisioning`, `device_connections`, `relay_clients`, `queue_jobs` |
| **Catalogue** | `plugins`, `plugin_aliases`, `plugin_versions`, `plugin_installations`, `plugin_env_overrides`, `plugin_waitlist`, `alias_access_log` |
| **Deploiement** | `artifacts`, `campaigns`, `campaign_device_status`, `cohorts`, `cohort_members` |
| **Features** | `feature_flags`, `feature_flag_overrides` |
| **Communications** | `communications`, `survey_responses`, `communication_acks` |
| **Keycloak** | `keycloak_clients`, `plugin_keycloak_clients` |
| **Telemetrie** | `device_telemetry_events` |
| **Audit** | `admin_audit_log` |

## Version de l'image — `/__version__`

L'image porte son propre journal de version, écrit au moment où elle se construit
(convention ADR-0004 de la plateforme MirAI next, format [Dockerflow](https://github.com/mozilla-services/Dockerflow/blob/main/docs/version_object.md)) :
`/app/version.json` servi sur `GET /__version__` — `source`, `version`, `commit`, `build`,
`code_date`, `changes` (la section de cette version dans `CHANGELOG.md`) et `history` (tout le
`CHANGELOG.md`, section par section : ce qui a été fait avant voyage avec l'image). Sans authentification, hors logs d'accès ; hors image la route
répond `"version": "dev"`, jamais une erreur.

```bash
curl -s http://localhost:8089/__version__ | python3 -m json.tool          # l'application
docker run --rm --entrypoint cat device-management:latest /app/version.json   # l'image
bash scripts/verif-version.sh --image device-management:latest --tag "$(cat VERSION)"
```

Les scripts de build (`build-local.sh`, `build-k8s.sh`, `build-incluster.sh`) passent les
build-args ; `VERSION` est aliasée sur `DM_IMAGE_TAG`. Un nouveau chemin de build doit faire
pareil, sinon l'image dira `dev`. `CHANGELOG.md` est la mémoire du projet : une section par
version, la plus récente en tête. Depuis la 0.9.23, **release-please** la rédige à partir des
messages de commit (`feat` → Nouveautés, `fix` → Corrections ; les autres types restent hors du
journal) et tient `VERSION` et l'`appVersion` du chart : on n'y touche plus à la main.

## Branches, fusions et releases

| Étape | PR | Fusion | Effet |
|---|---|---|---|
| Travail | `feat/…`, `fix/…` → `develop` | **squash** (`gh pr merge N --squash`) | image `develop-<sha8>`, déployée sur l'intégration par Argo CD |
| Promotion | `develop` → `main` | **commit de fusion** (`--merge`) | release-please ouvre la PR « release X.Y.Z » |
| Release | `release-please--branches--main--…` → `main` | **commit de fusion** | tag `vX.Y.Z`, image `X.Y.Z` attestée, PR de resynchronisation `main` → `develop` |
| Resynchronisation | `main` → `develop` | **commit de fusion** | `develop` reprend `VERSION` et le CHANGELOG |

- **Squash vers `develop`** : une PR devient un seul commit, titré comme la PR (réglage du
  dépôt). Le **titre de la PR** est donc le message que lit release-please : format
  conventionnel (`fix(db): …`), moins de 100 caractères, minuscule après les deux-points, et
  rédigé pour le public (il finit dans `/__version__`). Avec un commit de fusion, release-please
  compte la correction deux fois : le commit, et la fusion qui porte le titre de la PR.
- **Jamais de squash** vers `main` ni pour la resynchronisation : il effacerait l'historique
  partagé entre `main` et `develop`, et la resynchronisation suivante partirait en conflit.
- `main` n'accepte que des PR venues de `develop` ou de release-please (contrôle
  `source-autorisee`).
- Les PR ouvertes par release-please (release, resynchronisation) ne déclenchent pas la CI
  exigée tant que la GitHub App fabnum n'est pas installée : les fermer puis les rouvrir.

## Build et deploiement

### Docker local (arm64, rapide)

```bash
./scripts/build-local.sh [tag]
docker compose -f deploy/docker/docker-compose.yml up -d
```

### Kubernetes (multi-arch)

```bash
./scripts/build-k8s.sh 0.1.1-catalog    # build amd64+arm64 + push
./scripts/k8s/deploy.sh scaleway         # deploy

# Verifier (~12s)
kubectl -n bootstrap rollout status deployment/device-management
```

### Helm (chart officiel, en transition depuis kustomize)

Un chart autonome et documente vit dans `deploy/helm/device-management/`
(README complet : provisioning des secrets, premiere installation, upgrade,
rollback, airgap). Points cles :

- Job de migration Alembic en hook `pre-install`/`pre-upgrade` (necessite
  `DATABASE_ADMIN_URL` pour `CREATE EXTENSION`) ; base vide auto-bootstrappee.
- `existingSecret` pour brancher un secret provisionne ; securityContext
  non-root par defaut (`runAsUser: 10001`, profil OpenShift via flag) ;
  postgres interne optionnel pour le dev ; `values.schema.json`.
- Validation : `helm lint deploy/helm/device-management`.

Kustomize (`deploy/k8s/`) et le chart coexistent pendant la transition ;
la bascule definitive (retrait de kustomize et des scripts) est portee par
la branche `feat/drop-kustomize`.

### Probes optimisees

| Service | Ready en | Strategie |
|---------|----------|-----------|
| device-management (x4) | 3-7s | startupProbe period=2s, maxSurge=2 |
| queue-worker (x2) | 2s | aucune probe |
| relay-assistant | 1s | readinessProbe period=3s |
| telemetry-relay | 11s | startupProbe period=2s |
| postgres | 3s | pg_isready, Recreate (PVC RWO) |
| adminer | 7s | readinessProbe period=3s |

Rollout complet 6 services : ~12s.

## Variables d'environnement

### Essentielles

| Variable | Exemple |
|----------|---------|
| `PUBLIC_BASE_URL` | `http://localhost:8089` |
| `DM_CONFIG_PROFILE` | `dev` |
| `DATABASE_URL` | `postgresql://dev:dev@postgres:5432/bootstrap` |
| `KEYCLOAK_ISSUER_URL` | `http://localhost:8082/realms/openwebui` |
| `KEYCLOAK_REALM` | `openwebui` |
| `KEYCLOAK_CLIENT_ID` | `bootstrap-iassistant` |

### Releases GitHub des plugins

Le DM peut relever les releases du dépôt d'un plugin et en tirer les paquets (mode opératoire :
`mode-operatoire-campagnes.md`, § 1.4). À poser sur le **worker** (relevé périodique) et sur
l'**admin** (téléchargement à l'import), avec les variables de proxy habituelles.

| Variable | Defaut | Role |
|----------|--------|------|
| `DM_GITHUB_API_URL` | `https://api.github.com` | Adresse de l'API (miroir, ou `scripts/faux_github.py` sur un banc) |
| `DM_GITHUB_POLL_INTERVAL` | `900` | Secondes entre deux releves ; `0` = releve periodique desactive (« Verifier maintenant » reste servi) |
| `DM_GITHUB_TOKEN` | *(vide)* | Jeton de lecture, facultatif pour un depot public. Secret : jamais en base, jamais renvoye ni journalise |

Sans jeton, GitHub limite a 60 appels par heure et par adresse de sortie : un depot riche en
releases, releve pour plusieurs plugins, peut l'atteindre. Le DM le dit sur la fiche et espace ses
essais.

Banc local sans acces a GitHub :

```bash
python3 scripts/faux_github.py --dir ./releases --port 8765   # <org>/<depot>/<tag>/<fichiers>
export DM_GITHUB_API_URL=http://localhost:8765
```

### Cohortes suivant des groupes Keycloak

À poser sur l'**admin** seulement : le compte de service lit les groupes du realm (mode opératoire :
`mode-operatoire-campagnes.md`, § 2.4). Sans `DM_KEYCLOAK_GROUPS_CLIENT_ID`, la fonction est désactivée.

| Variable | Défaut | Rôle |
|----------|--------|------|
| `DM_KEYCLOAK_GROUPS_CLIENT_ID` | *(vide)* | Identifiant du client confidentiel du compte de service (rôles `query-groups` et `view-users` de `realm-management` ; sur un Keycloak récent, portée de client `kc-admin-api`). Vide = fonction désactivée |
| `DM_KEYCLOAK_GROUPS_CLIENT_SECRET` | *(vide)* | Secret de ce client (dans le chart : clé de même nom du Secret de l'application) |
| `DM_KEYCLOAK_GROUPS_REALM_URL` | realm de la connexion à l'administration | URL du realm, ex. `https://sso.example.invalid/realms/<realm>` |

### LLM (catalogue IA)

| Variable | Description |
|----------|-------------|
| `LLM_BASE_URL` | Endpoint OpenAI-compatible |
| `LLM_API_TOKEN` | Token API |
| `DEFAULT_MODEL_NAME` | Modele par defaut |
| `EMBD_MODEL_NAME` | Modele d'embeddings (vide = embedder off) — cf. [llm-proxy.md](llm-proxy.md) |

### Observabilite & cloud-native (apres 0.9.12)

| Variable | Description |
|----------|-------------|
| `DM_LOG_FORMAT` | `json` = logs JSON structures ; sinon format texte (enrichi du `request_id`) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Active le tracing OpenTelemetry (absent = no-op, safe en airgap) |
| `DM_BINARIES_MODE` | `presign` (defaut) ou `proxy` : binaires servis via S3 sans PVC ; `local` = disque |
| `DM_S3_BUCKET` | Bucket S3 des binaires (requis hors mode `local`) |
| `DM_WORKER_HEARTBEAT_FILE` | Fichier heartbeat du queue-worker (sonde de liveness), defaut `/tmp/dm-worker-heartbeat` |

- **Correlation** : chaque requete porte un `X-Request-ID` (honore si fourni, sinon
  genere), propage dans les logs et l'audit LLM.
- **Resilience** : les appels reseau transitoires (JWKS/OIDC, LLM, S3) sont retentes
  3 fois avec backoff exponentiel + jitter (`app/resilience.py`, tenacity) —
  uniquement sur erreurs transitoires.
- **Arret gracieux** : uvicorn `--timeout-graceful-shutdown 20` (Dockerfile) ; le
  worker verifie le stop entre chaque job et ecrit son heartbeat.

### Dashboard admin (reperes d'exploitation, 0.9.12+)

- **Badge version DM** a cote du titre — source : heartbeat `config_pod_state`
  (chaque pod upsert son `app_version` ; pods frais < 15 min seulement). Plusieurs
  versions distinctes = rollout en cours ou pod en retard → badge warning
  « versions mixtes » avec le compte de pods par version + lien Debug.
- ⚠️ Piege connu : un rollout par `kubectl set image` seul ne met pas a jour l'env
  `DM_APP_VERSION` du pod — le badge (heartbeat) reste la source fiable, pas l'env.
- **Histogramme trafic LLM** (chat vs embeddings, taux d'erreur reel) : voir
  [llm-proxy.md](llm-proxy.md) § Observabilite (table `llm_traffic`).

## Health check

```bash
curl -sS http://localhost:8089/healthz
```
```json
{"type":"...","title":"OK","status":200,"detail":"All dependencies are healthy.",
 "checks":{"local_storage":{"status":"ok"},"s3":{"status":"ok"},"db":{"status":"ok"}}}
```

## Operations courantes

```bash
# Logs (sans probes)
kubectl -n bootstrap logs deploy/device-management --tail=50 | grep -v livez

# Redemarrer
kubectl -n bootstrap rollout restart deployment/device-management

# Tester un endpoint depuis le cluster
kubectl -n bootstrap exec deploy/device-management -- python -c "
import urllib.request; r = urllib.request.urlopen('http://localhost:8089/admin/')
print(r.status, r.read()[:100].decode())
"
```

## Profils Kubernetes

| Profil | URL | Commande |
|--------|-----|----------|
| local | `http://bootstrap.home` | `./scripts/k8s/deploy.sh local` |
| scaleway | `https://<SCALEWAY_HOSTNAME>` | `./scripts/k8s/deploy.sh scaleway` |
| dgx | `https://internal-domain/bootstrap` | `./scripts/k8s/deploy.sh dgx` |
