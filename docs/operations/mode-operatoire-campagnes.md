# Mode opératoire — Campagnes de déploiement & Feature Toggling

> Version : 1.0 — 2026-03-15
> Public : administrateurs DM, responsables de déploiement

---

## Vue d'ensemble du processus

```mermaid
flowchart TD
    A[Préparer l'artifact\nbinaire + checksum] --> B[Créer la cohorte\nde test]
    B --> C[Créer la campagne\nen statut DRAFT]
    C --> D{Tests headless\npassent ?}
    D -- non --> E[Corriger et relancer]
    E --> D
    D -- oui --> F[Test manuel\nposte pilote]
    F --> G{TC-M-01 validé ?}
    G -- non --> H[Rollback manuel\nanalyse logs]
    H --> C
    G -- oui --> I[Activer campagne\nau palier 5%]
    I --> J[Monitorer 30 min\ncampaign_device_status]
    J --> K{Taux erreur\n< 2% ?}
    K -- non --> L[Déclencher rollback]
    L --> M[Analyser logs\ntelemetry]
    K -- oui --> N[Élargir le palier\nà 25% puis 100%]
    N --> O[Campagne COMPLETED]
```

---

## 1. Préparer un artifact

### 1.1 Construire et uploader le binaire

```bash
# LibreOffice (.oxt)
cd AssistantMiraiLibreOffice
make build-oxt          # génère dist/mirai-2.0.0.oxt
sha256sum dist/mirai-2.0.0.oxt   # noter le hash

# Uploader en S3 ou stockage local
aws s3 cp dist/mirai-2.0.0.oxt \
  s3://<bucket>/binaries/libreoffice/2.0.0/mirai.oxt

# Thunderbird TB60
# ... même principe avec le XPI

# Chrome/Edge : le .crx est distribué via la webstore ou un serveur interne
```

### 1.2 Vérifier l'accessibilité

```bash
# Tester que le DM peut servir le binaire
curl -I https://bootstrap.example.com/binaries/libreoffice/2.0.0/mirai.oxt
# Doit retourner 200 ou 302

# Vérifier le checksum servi
curl -s https://bootstrap.example.com/binaries/libreoffice/2.0.0/mirai.oxt \
  | sha256sum
# Doit correspondre au hash ci-dessus
```

> **Liste de DM du paquet.** À l'envoi par l'admin ou par l'API, le DM réécrit dans le paquet la
> liste des DM que le poste interrogera pour y mettre la sienne (`DM_BOOTSTRAP_URLS`, à défaut
> `PUBLIC_BASE_URL`) : le binaire servi et son empreinte ne sont donc pas ceux du fichier construit.
> Un paquet déposé directement en stockage n'est ni contrôlé ni réécrit. Détail des formats et des
> cas de refus : `docs/plugin-developer/packaging-guide.md`, « Liste de DM inscrite dans le paquet ».

### 1.3 Enregistrer l'artifact en DB

```sql
INSERT INTO artifacts (
    device_type, platform_variant, version,
    s3_path, checksum,
    min_host_version, max_host_version,
    changelog_url, is_active
) VALUES (
    'libreoffice', NULL, '2.0.0',
    'libreoffice/2.0.0/mirai.oxt',
    'sha256:<hash_calculé>',
    NULL, NULL,
    'https://bootstrap.example.com/changelog/2.0.0',
    true
);
-- noter l'id retourné : <artifact_id>
```

### 1.4 Tirer une version depuis GitHub

Plutôt que de télécharger le paquet d'une release puis de le téléverser à la main, le DM peut
relever lui-même les releases du dépôt du plugin et tirer celle qu'on lui désigne. **Rien n'est
publié ni déployé automatiquement** : une version tirée arrive dans l'assistant « Nouvelle
version », et la suite (publier, déployer, version d'essai) reste un geste de l'administrateur.

**1. Déclarer la source** — fiche du plugin, onglet **Versions**, bloc « Versions disponibles sur
GitHub » → « Déclarer une source GitHub » :

| Champ | Exemple | Rôle |
|---|---|---|
| Dépôt | `IA-Generative/iassistant-matisse` | `organisation/depot` (une adresse complète est acceptée) |
| Composant release-please | `IAssistant-tb60` | tags `IAssistant-tb60-vX.Y.Z` ; vide = tags `vX.Y.Z` |
| Motif du fichier | `mirai-matisse-*.xpi` | nom du paquet dans la release ; sa signature `<fichier>.sig.json` est cherchée à côté |
| Canal suivi | versions générales seulement | ou générales et candidates (`-rc.N`), ou toutes (`-dev.N` compris) |

Le jeton d'accès (dépôt privé, ou limite de débit) ne se saisit pas ici : c'est une variable du
serveur (`DM_GITHUB_TOKEN`, voir `docs/operations/developer-readme.md`).

**2. Lire le relevé** — le worker interroge le dépôt toutes les 15 minutes (réglable) ; « Vérifier
maintenant » lui demande de le faire sans attendre (pris en compte sous 15 secondes, la page se
recharge d'elle-même). Chaque release du composant porte un état :

| État | Sens |
|---|---|
| Disponible | importable ; une remarque signale un drapeau « pré-version » qui contredit le numéro, ou une signature absente |
| Importée | cette version est déjà au catalogue |
| Ignorée | hors du canal suivi, ou aucun fichier ne correspond au motif (la raison est écrite) |
| Refusée | un import a été refusé par les contrôles d'envoi (signature, numéro discordant…) ; « Réessayer » après correction |

C'est le **numéro de version** qui décide de la nature (générale, candidate, essai), pas le drapeau
« pré-version » de GitHub.

**3. Importer** — « Importer » télécharge le paquet et son `.sig.json`, puis ouvre l'assistant
pré-rempli (version, notes de la release, signature). L'aperçu est celui d'un fichier choisi à la
main : nature, origine vérifiée, adaptation de la configuration. Les contrôles sont les mêmes que
pour un envoi manuel — un paquet refusé à la main est refusé au tirage. Après publication, la
version indique « Tirée de GitHub » avec le tag, et l'artefact garde sa provenance
(`artifacts.provenance.github` : dépôt, tag, fichier, adresse et date de la release).

**Sans accès à GitHub** (site isolé, proxy de sortie qui refuse, délai dépassé, jeton refusé) : le
bloc l'indique avec la cause, le relevé espace ses essais (30 min, 1 h, 2 h… plafonnés à 6 h) et
n'écrit au journal qu'au changement d'état. **L'envoi manuel reste la voie** ; rien d'autre ne
change. Mettre `DM_GITHUB_POLL_INTERVAL=0` coupe le relevé périodique sur un site sans sortie.

> **Qui sort sur le réseau.** Le relevé périodique tourne dans le **worker** ; le téléchargement
> d'un paquet à l'import part du composant d'**administration**. Les deux ont donc besoin du proxy
> de sortie (variables `HTTPS_PROXY` / `NO_PROXY` habituelles) et, pour un dépôt privé, du jeton.
> L'API publique ne contacte jamais GitHub.

---

## 2. Créer et gérer les cohortes

L'écran « Cohortes » de l'administration crée trois types : la cohorte manuelle, qui est une liste d'adresses (§2.1), la cohorte par motif d'adresse (§2.2) et la cohorte par groupes Keycloak, dont les membres sont lus dans Keycloak (§2.4). Chaque ligne d'une cohorte manuelle s'enregistre comme une adresse : une ligne sans `@` fait refuser toute la saisie. Le pourcentage n'est plus une cohorte : c'est un palier de la campagne (§2.3, §3.1), que pose l'assistant de déploiement.

### 2.1 Cohorte manuelle (liste d'adresses)

Écran « Cohortes » : « + Créer une cohorte », type « Manuelle : une liste d'adresses », une adresse par ligne
dans « Membres ». Les membres s'ajoutent ensuite depuis la page de la cohorte (« + Ajouter des membres »).

Un membre est une adresse, comparée sans tenir compte de la casse : deux installations de la même
personne reçoivent la même chose. Un membre `client_uuid` n'admet plus personne. La migration 016
(ou `db/schema.sql` au premier démarrage hors chart) a remplacé, une seule fois, ceux dont l'adresse
était connue, par la paire relais ou par le dernier appel `/config` : le journal d'audit en garde la
ligne `cohort.uuid_members_replaced`, avec le nombre de membres remplacés et restés. La page de la
cohorte affiche les autres avec la mention « ignoré », et il reste à y ajouter l'adresse de la personne.

### 2.2 Cohorte par motif d'adresse

Écran « Cohortes » : « + Créer une cohorte », type « Motif d'adresse : une expression régulière », puis le motif.

- Expression régulière Python, sans tenir compte de la casse. Elle doit couvrir l'adresse entière :
  `.*@interieur\.gouv\.fr` admet `agent@interieur.gouv.fr`, mais pas `agent@interieur.gouv.fr.autre.com`.
- L'adresse est comparée sans espaces autour. Une adresse vide n'est couverte par aucun motif.
- 255 caractères au plus. Un motif vide, trop long ou qui ne compile pas est refusé (400).
- `/config` et les comptes de l'administration appliquent la même règle.

> **Changement de règle.** Un motif était ancré au début seulement : `.*@x\.fr` admettait aussi
> `bob@x.fr.autre.com`, et `alice` admettait toute adresse commençant par `alice`. Un motif qui visait un
> préfixe se termine désormais par `.*` (par exemple `alice.*`). Les motifs déjà enregistrés sont relus avec
> cette règle.

### 2.3 Cohorte pourcentage (retirée)

Le type `percentage` est retiré : plus rien ne le crée, et le serveur ne l'évalue plus. Une cohorte de ce
type restée en base n'admet personne, sans WARNING dans les journaux. L'écran « Cohortes » l'affiche
« retirée », et les dérogations de flag et les communications qui la visent ne s'appliquent plus. Toute
campagne qui la vise est refusée (400), ordinaire ou d'expérimentation.

La migration 017 (ou `db/schema.sql`, rejoué à chaque démarrage hors chart) a retiré le
type `percentage` : chaque campagne ordinaire qui visait une cohorte de ce type perd la cohorte et reçoit
un palier fixe au même pourcentage (ses paliers horaires sont abandonnés ; à 100 %, elle n'a plus de
palier). Une cohorte `percentage` que plus rien ne vise est supprimée ; celle qu'une expérimentation, une
dérogation de flag ou une communication vise encore reste, affichée « retirée ». Le journal d'audit en
garde la ligne `cohort.percentage_retired`, avec les comptes des campagnes déplacées, des cohortes
supprimées, des cohortes gardées et des expérimentations restées sur une cohorte retirée.

Rejouée, la migration ne change rien sur une base inchangée ; chaque passage qui convertit quelque chose
ajoute une ligne au journal d'audit. Dans la version précédente, la cible « n % » crée encore une cohorte
en pourcentage : une campagne créée ainsi pendant la montée de version, ou après un retour arrière, ne sert
personne dans cette version, et sa page le signale (« La cohorte en pourcentage visée est retirée »). Hors
chart, le démarrage suivant de cette version la convertit. Avec le chart, la base est déjà en 017 et le Job
de migration ne la rejoue pas : la rejouer à la main, avec les mêmes accès à la base que ce Job.

```bash
alembic stamp 016 && alembic upgrade head
```

Depuis cette version, le palier d'une campagne se tire sur l'adresse de la personne, et non plus sur
l'identifiant de l'installation. Sur une campagne en cours au moment de la montée de version, les postes
déjà mis à jour le restent et le palier désigne d'autres personnes : une campagne à 10 % peut atteindre
jusqu'à 20 % du parc.

Le pourcentage s'exprime désormais comme palier fixe de la campagne : création au §3.1, élargissement au §6.3.

### 2.4 Cohorte groupe Keycloak

**Créer.** Écran « Cohortes » : « + Créer une cohorte », type « Groupes Keycloak : les membres de groupes du realm ».
La liste reprend les groupes du realm, en arborescence, avec le chemin de chacun ; le champ « Filtrer les groupes »
aide à les trouver. Cochez un ou plusieurs groupes. La case « Inclure les sous-groupes des groupes cochés
(toutes profondeurs) » vaut pour toute la cohorte et n'est pas cochée par défaut.

La création est refusée si aucun groupe n'est coché (« Groupes Keycloak : cochez au moins un groupe. ») ou si un
groupe coché n'existe pas dans Keycloak (« Groupe introuvable dans Keycloak : <chemin>. »). Sinon, les membres sont
lus dans Keycloak aussitôt.

**Qui est membre.** Un compte Keycloak activé, qui a une adresse e-mail et qui appartient à l'un des groupes suivis.
L'adresse est comparée sans tenir compte de la casse, comme dans une cohorte manuelle. Une adresse n'a pas besoin
d'être vérifiée dans Keycloak, et une personne présente dans plusieurs groupes ne compte qu'une fois.

**Relecture.** Le processus d'administration relit chaque cohorte Keycloak toutes les 5 minutes, une cohorte à la fois. La liste lue est
stockée en base : `/config` et les comptes de l'administration la lisent comme une cohorte manuelle, sans appeler
Keycloak. Pour relire tout de suite, « Synchroniser maintenant », sur la page de la cohorte. Cette lecture est tracée
(`cohort.sync`, avec le nombre d'adresses entrées et sorties, et les groupes introuvables). La page indique la date de
la dernière lecture réussie (« Dernière lecture réussie de Keycloak : <date> »), ou « Jamais lue dans Keycloak :
seules les adresses ajoutées à la main comptent. », et, après une lecture qui a échoué, « Dernière erreur
(<date>) : <message> ».

**Keycloak injoignable ou qui refuse la lecture.** La liste ne change pas : la dernière liste lue reste servie, sans
limite d'âge. L'erreur est journalisée (WARNING `cohort <id> (<nom>): Keycloak read failed: <message>`) et affichée sur
la page. Si un seul des groupes échoue, toute la lecture est abandonnée, sans mise à jour partielle.

**Groupe supprimé dans Keycloak.** Il n'apporte plus personne, les autres groupes continuent de compter, et la cohorte
est marquée « groupe introuvable : <chemin> » dans la liste et sur sa page.

**Compte de service.** Les groupes sont lus avec un compte de service, à régler une fois dans Keycloak et dans le
déploiement. Dans Keycloak, un client confidentiel dédié, avec « Service accounts » activé (client credentials), dont
le compte de service porte les rôles `query-groups` et `view-users` du client `realm-management`. Sur un Keycloak
récent (constaté en 26.8), ce client doit aussi porter la portée de client `kc-admin-api`, en portée par défaut : elle
ajoute au jeton le destinataire que l'API d'administration exige. Sans elle, Keycloak délivre le jeton puis refuse la
lecture, et la page affiche « Keycloak a refusé le jeton du compte de service (401) ». Le message « Keycloak a refusé
le compte de service (401) », sans le mot jeton, désigne lui l'identifiant ou le secret. Les versions de Keycloak
avant et à partir de la 23 sont prises en charge. Dans le déploiement, sur l'administration seulement :

- `DM_KEYCLOAK_GROUPS_CLIENT_ID` : l'identifiant de ce client (chart : `config.keycloak.groupsClientId`) ;
- `DM_KEYCLOAK_GROUPS_CLIENT_SECRET` : le secret de ce client, à mettre dans la clé de même nom du Secret de
  l'application ;
- `DM_KEYCLOAK_GROUPS_REALM_URL`, facultatif : l'URL du realm, par exemple `https://sso.example.invalid/realms/<realm>`.
  Par défaut, c'est le realm qui sert déjà à la connexion à l'administration.

Sans ces réglages, la fonction est désactivée. L'écran l'annonce (« Le compte de service Keycloak n'est pas configuré
sur ce déploiement : les cohortes Keycloak ne peuvent pas être créées. ») et les cohortes existantes gardent leur
dernière liste, sans être relues.

**Anciennes cohortes.** Une cohorte créée en SQL avec `{"group_name": "pilotes"}` suit le groupe de premier niveau
`/pilotes`, sans sous-groupes. Sa configuration prend la nouvelle forme à la première lecture réussie.

> **Config illisible.** Une cohorte dont `config` ne se lit pas pour son type (`pattern` absent ou non
> compilable, aucun groupe pour une cohorte Keycloak, configuration illisible) n'admet personne. L'écran la marque
> « incomplète : <raison> » dans la liste et sur sa page (motif manquant, motif invalide, groupe manquant,
> configuration illisible) ; sur la page d'une cohorte Keycloak sans groupe, il est écrit « Cochez ses groupes
> ci-dessous. ». Le serveur la laisse de côté, journalise un
> WARNING `cohort <id> (<nom>, type <type>) ignored: <raison>` (au plus une fois toutes les 10 minutes par
> cohorte, par raison et par processus) et évalue les autres cohortes normalement. Une cohorte `percentage`
> n'est pas concernée : son type n'est plus lu, elle n'admet personne sans rien journaliser (§2.3).

### 2.5 Modifier, retirer des membres, supprimer

**Modifier.** Page de la cohorte, « Modifier la cohorte » : le nom (unique, 100 caractères au plus), la
description, pour une cohorte par motif d'adresse son motif, et pour une cohorte Keycloak ses groupes (même
sélecteur qu'à la création, avec les groupes actuels cochés) et l'option des sous-groupes. La page affiche une
ligne « Groupes » avec leurs chemins et « (sous-groupes inclus) ». Le type ne change jamais. Une cohorte en
pourcentage ne se modifie pas, elle se supprime. Chaque modification est tracée (`cohort.update`, avec l'état
avant et après).

Enregistrer un changement de groupes lit d'abord Keycloak : si Keycloak ne répond pas, le changement est refusé et
rien n'est écrit. Renommer une cohorte Keycloak sans changer ses groupes n'appelle jamais Keycloak. Les exclusions
sont conservées.

**Membres.** Une cohorte manuelle et une cohorte Keycloak acceptent des adresses ajoutées à la main (« + Ajouter
des membres », tracé `cohort.add_members`). Sur une cohorte Keycloak, une adresse ajoutée à la main reste membre
quoi que dise Keycloak, et la colonne « Origine » de la table des membres indique « Keycloak » ou « ajoutée à la
main ». Ajouter une adresse exclue lève son exclusion. Une cohorte par motif d'adresse, et une cohorte en
pourcentage retirée, refusent l'ajout (409). Le retrait se fait sur la page de la cohorte, dans « Retirer des
membres » :

- « Adresses » : une adresse par ligne, sans tenir compte de la casse. Le retrait est immédiat ; le message
  donne le nombre d'adresses retirées et les adresses introuvables.
- « Motif » : « Aperçu » liste les adresses que le motif couvre et leur nombre ; « Retirer ces n membres »
  les retire. Le motif est évalué de nouveau à la confirmation. Les lignes désignées par un identifiant
  d'installation (« ignoré ») ne sont jamais touchées par un motif.
- Les cases à cocher de la liste et « Retirer la sélection (n) » retirent exactement les lignes cochées,
  « ignoré » compris.

La liste affiche 100 adresses par page, de la plus récente à la plus ancienne ; au-delà, une ligne sous le
tableau indique les adresses affichées (« 101 à 200 sur 734 adresses ») avec les liens « Précédent » et
« Suivant », qui ne rechargent que la liste ; les lignes « ignoré » ne figurent qu'en tête de la première
page. « Tout cocher » ne coche que la page affichée, donc « Retirer la sélection (n) » n'agit que sur elle,
tandis que les retraits par « Adresses » et par « Motif » portent sur tous les membres, affichés ou non.
Un ajout ou un retrait ramène la liste à sa première page, et le titre « Membres (n) » compte toutes les
lignes de la cohorte, quelle que soit la page.

Le retrait est possible sur tout type de cohorte qui a des membres, et tracé (`cohort.remove_members`, avec le
nombre et le mode).

Sur une cohorte Keycloak, le bloc s'appelle « Exclure des membres » et un retrait exclut : l'adresse, qu'elle
vienne de Keycloak ou d'un ajout à la main, passe dans le bloc « Exclus (n) » de la page, et aucune lecture ne la
ramène. « Réintégrer la sélection » lève l'exclusion (tracé `cohort.reinstate_members`) et relit Keycloak
aussitôt : une adresse qu'un groupe suivi porte encore revient à cette lecture (à la suivante si Keycloak ne
répond pas), et une adresse qui avait été ajoutée à la main redevient membre tout de suite.

**Utilisée par.** La page de la cohorte liste les campagnes et communications qui la visent, avec leur statut,
et les surcharges de flag, avec le flag et la valeur.

**Suppression.** Refusée (409, le message nomme les campagnes et communications concernées) tant qu'une
campagne ou une communication en brouillon, active ou en pause la vise. Sinon :

- les campagnes terminées (`completed`, `rolled_back`) et les communications terminées (`completed`,
  `expired`) qui la visaient n'en visent plus aucune ;
- ses surcharges de flag sont supprimées avec elle (la confirmation annonce leur nombre) ;
- le journal reçoit `cohort.delete`, écrit après la suppression, avec le nom de la cohorte, les identifiants
  des campagnes et communications détachées et les surcharges supprimées.

Une cohorte inexistante répond 404, sans journal.

---

## 3. Créer une campagne

### 3.1 Campagne de mise à jour plugin

> **Depuis l'écran d'envoi.** « Publier et déployer » avec le type « Mise à jour ordinaire »
> crée la campagne active en un geste, et annonce avant validation le nombre de postes à qui
> la version sera proposée. « Publier sans déployer » et la case « version générale » ne
> mettent à jour aucun poste qui lit `/config` : la fiche du plugin le signale et propose la
> campagne par défaut. Les campagnes se retrouvent dans le menu **Campagnes**.

> **Scoping par plugin (0.9.13+)** : une campagne n'est servie qu'aux devices du
> plugin qu'elle cible — via `plugin_id` si renseigné, sinon via le
> `device_type` de l'artifact. Avant 0.9.13, la campagne active la plus récente
> fuyait vers TOUS les devices (issue #14 : un plugin LibreOffice recevait la
> version Matisse). Toujours renseigner `plugin_id` à la création manuelle ;
> le deploy via l'admin le fait automatiquement.

```sql
-- Campagne sans cohorte, palier fixe à 5 % (le pourcentage n'est plus une cohorte)
INSERT INTO campaigns (
    name, description, type, status,
    plugin_id, target_cohort_id, artifact_id, rollback_artifact_id,
    urgency, deadline_at, rollout_config,
    created_by
) VALUES (
    'Mirai LO 2.0.0 — canary 5%',
    'Déploiement version 2.0.0 au palier fixe de 5 %',
    'plugin_update',
    'draft',                      -- toujours créer en draft !
    <plugin_id_mirai_libreoffice>, -- scope la campagne au bon plugin
    NULL,                         -- pas de cohorte : le pourcentage est le palier
    <artifact_id_2_0_0>,
    <artifact_id_1_9_0>,          -- artifact de rollback
    'normal',
    NULL,
    jsonb_build_object(
      'fixed_percent', 5,
      'stages', jsonb_build_array(jsonb_build_object(
        'percent', 5, 'duration_hours', 876000, 'label', 'Palier fixe'))),
    'admin@example.com'
);
-- noter l'id : <campaign_id>
```

Les formulaires d'administration (« Nouvelle version » de la fiche du plugin, assistant de déploiement)
créent la même campagne quand la cible est « pourcentage » : sans cohorte, avec un palier fixe à n %.
Le palier reste à n % tant qu'on ne l'élargit pas (§6.3).

Une campagne à palier fixe est une campagne ordinaire : activée, elle remplace la campagne ordinaire en
cours du plugin (§5), et les postes hors du palier gardent la version qu'ils ont. Pour proposer une
version à des testeurs pendant que le reste du parc continue de recevoir la version générale, utiliser
un bras d'expérimentation (§3.3).

### 3.2 Campagne de feature toggle

```sql
-- Désactiver une feature pour tout le monde
INSERT INTO feature_flags (name, description, default_value)
VALUES ('calc_assistant', 'Assistant IA dans Calc', true);

INSERT INTO feature_flag_overrides (feature_id, cohort_id, value, min_plugin_version)
VALUES (<flag_id>, <cohort_all_id>, false, NULL);
```

### 3.3 Campagne d'expérimentation — tester une future version sur une cohorte (0.9.14+)

> **Depuis l'écran d'envoi (issue #132).** Tout se fait à l'étape « 3. Déployer » de
> **Catalogue → plugin → + Nouvelle version** : type de campagne « Expérimentation sur une
> cohorte », cible (cohorte existante ou liste d'adresses), stratégie, puis « Publier et
> déployer ». La version est publiée en version d'essai (`experimental`, elle ne déprécie
> rien) et la campagne d'expérimentation est créée active dans le même geste. Avant de
> valider, l'écran annonce « Proposée aujourd'hui à N poste(s) sur M », ou « à aucun poste »
> avec la raison. Le SQL ci-dessous reste valable pour les cas hors écran.

> **Coexistence.** Une campagne `is_experiment = true` **coexiste** avec le rollout
> général : créer/activer l'une ne complète PAS l'autre. On peut donc pousser une
> future version main (RC) à une cohorte de testeurs pendant que le stable continue
> de tourner. Utiliser une cohorte **manuelle / email_pattern**. Le type `percentage` est retiré
> (§2.3) : le formulaire de campagne et `POST /api/campaigns` refusent une campagne d'expérimentation
> qui ne vise pas une cohorte existante, ou qui vise une cohorte `percentage`, quel que soit son statut
> (400, avec le message de l'assistant). Le SQL ci-dessous n'a pas ce contrôle.

```sql
-- RC 1.6.0-rc1 servie à la cohorte de testeurs, en parallèle du rollout stable.
INSERT INTO campaigns (
    name, type, status, plugin_id, artifact_id, target_cohort_id,
    is_experiment, priority, urgency, created_by
) VALUES (
    'Mirai LO 1.6.0-rc1 — testeurs', 'plugin_update', 'active',
    <plugin_id>, <artifact_id_1_6_0_rc1>, <cohort_id_testeurs>,
    true,          -- exempte de l'auto-complétion + mode PIN
    10,            -- priority : départage si un device matche plusieurs campagnes
    'normal', 'admin@example.com'
);
```

Comportement à connaître :

- **Mode PIN.** Une campagne d'expérimentation sert sa version cible dès que le device
  n'y est pas déjà, **sans exiger cible > courante** : c'est ce qui permet de servir un
  libellé hors ordre (`1.6.0-test3`) ou de ramener une cohorte en arrière. Corollaire : le
  client DOIT renvoyer la version cible **exacte** (suffixe inclus) dans
  `X-Plugin-Version`, sinon il se met à jour à chaque poll.
- **Pré-versions en campagne ordinaire (issue #132).** Une campagne ordinaire compare les
  pré-versions : `1.6.0-rc.2` précède `1.6.0-rc.10`, qui précède `1.6.0`. Une « rc »
  déployée par « Publier et déployer » est donc servie aux postes en version antérieure,
  et la version finale la remplace. Avant ce correctif, une cible suffixée était lue comme
  `(0,)` et la campagne ne servait personne. Un libellé illisible (`v1.2`, `1.2.x`) garde
  ce repli : seule une campagne d'expérimentation le sert.
- **URL épinglée.** L'`artifact_url` d'un bras d'expé pointe la route versionnée
  `/catalog/<slug>/download/<slug>-<version>.<ext>` (et non `…/download`, qui résout
  `status='published'`, donc la main). Un bras dont l'artefact n'a pas d'extension
  reconnue retombe sur `/binaries/<s3_path>`. Les campagnes générales, elles, gardent
  l'URL catalogue générique : c'est bien la dernière publiée qu'elles servent.
- **Précédence.** Un device qui matche plusieurs campagnes actives résout dans l'ordre :
  bras ciblé (cohorte) > rollout général non ciblé, puis `priority` décroissante, puis
  `created_at`. Un device **hors** cohorte d'expé ne voit que le rollout général (témoin).
  Le palier s'applique après ce choix : un device hors du palier de la campagne retenue n'en
  reçoit rien et ne passe pas à la suivante. Une campagne à palier fixe ne vise aucune cohorte :
  elle compte comme le rollout général.
- **Portée de l'auto-complétion.** Une nouvelle **release générale** supersede toutes les
  campagnes non-expé du plugin (comme avant) mais laisse les expés. Une nouvelle **expé**
  ne remplace que l'expé active du **même plugin + même cohorte** (re-déploiement d'un bras).
- **Cohorte créée d'office.** Un déploiement (campagne ordinaire ou d'expérimentation) vers une liste
  d'adresses crée une cohorte manuelle nommée `auto-<device_type>-<version>-manual` par l'assistant de
  déploiement, ou `auto-<device_type>-<version>-<environnement>-manual` depuis le catalogue. Si ce nom est pris,
  le premier libre parmi `-2`, `-3`… est utilisé, tronqué à 100 caractères. Un second déploiement
  d'expérimentation de la même version vers une liste crée donc une seconde cohorte et un second bras : les
  deux restent actifs, chacun épingle la version pour sa cohorte, et un poste dans les deux cohortes ne reçoit
  que la version de la campagne retenue (précédence ci-dessus). « Ajouter à la cohorte » (§9 bis) ajoute les
  adresses à la cohorte de la plus récente des campagnes d'essai actives de la version.

```sql
-- Terminer un bras d'expérimentation (revient au stable pour cette cohorte)
UPDATE campaigns SET status = 'completed'
WHERE id = <campaign_exp_id> AND is_experiment = true;
```

---

## 4. Valider avant activation

### 4.1 Lancer les tests

```bash
# Depuis device-management/
pytest tests/test_enriched_config.py -v
# Depuis AssistantMiraiLibreOffice/
pytest tests/test_update_features.py -v
# E2E
bash scripts/run-e2e.sh
```

**Tous les tests doivent être verts. Aucune exception.**

### 4.2 Test sur poste pilote (TC-M-01)

1. Configurer un poste de test avec le plugin en version **inférieure** à la cible
2. Configurer `bootstrap_url` pointant vers le DM de staging
3. Ajouter l'email du poste à la cohorte manuelle `pilotes-dsi`
4. Lancer LibreOffice et attendre max 60 secondes
5. Observer la notification : `"Mirai 2.0.0 installé. Redémarrez LibreOffice..."`
6. Redémarrer LO, vérifier la version en `Aide > À propos de LibreOffice`

**Si la notification n'apparaît pas après 120 secondes :**
```bash
# Consulter les logs
tail -f ~/log.txt | grep -i "update\|enrich\|campaign"
```

---

## 5. Activer la campagne

Une campagne terminée (`completed`) ou annulée (`rolled_back`) ne se réactive pas et ne se met pas en pause :
elle ne passe qu'à l'autre statut terminé. Toute autre transition (activer, mettre en pause, reprendre,
démarrer) répond 409 sur chaque route : page de la campagne, écran de déploiement, onglet « Déploiements » du
catalogue, API. Les communications suivent la même règle (`completed` ↔ `expired`). Le SQL d'activation plus
bas n'agit que sur une campagne en brouillon ou en pause.

Le bouton « Activer » de la page de la campagne est le chemin recommandé : il applique la règle de
remplacement de l'écran et de l'API. Activée en SQL, une campagne ordinaire ne clôt pas les autres
campagnes ordinaires du plugin. Deux campagnes ordinaires actives ne se partagent pas les postes :
`/config` en retient une par poste, selon la précédence du §3.3, puis applique son palier. L'autre ne
sert alors personne, alors que sa page compte encore des postes éligibles, et un poste hors du palier
de la campagne retenue ne reçoit rien. Pour obtenir l'état que donne l'écran, une seule campagne
ordinaire active, clore les autres dans la même transaction :

```sql
-- Uniquement après validation complète
BEGIN;
UPDATE campaigns
SET status = 'active', updated_at = NOW()
WHERE id = <campaign_id> AND status IN ('draft', 'paused');

-- Campagne ordinaire seulement (pas une expérimentation) : elle remplace les autres campagnes
-- ordinaires du plugin, et les anciennes campagnes sans plugin, comme le bouton « Activer »
UPDATE campaigns
SET status = 'completed', updated_at = NOW()
WHERE (plugin_id = <plugin_id> OR plugin_id IS NULL) AND id <> <campaign_id>
  AND type = 'plugin_update' AND COALESCE(is_experiment, false) = false
  AND status IN ('active', 'paused');
COMMIT;
```

Exception : une campagne dont l'artefact sert une plage de versions d'hôte disjointe (le paquet
Thunderbird 31 face au paquet Thunderbird 60) reste active ; l'exclure de la seconde requête par son id.
Une campagne d'expérimentation (§3.3) n'est jamais close par la seconde requête ; pour activer un bras,
ne jouer que la première.

**Vérifier immédiatement :**

```sql
-- Les devices de la cohorte qui ont fetchés la config
SELECT client_uuid, email, status, version_before, last_contact_at
FROM campaign_device_status
WHERE campaign_id = <campaign_id>
ORDER BY last_contact_at DESC
LIMIT 20;
```

---

## 6. Monitorer la campagne

### 6.1 Tableau de bord SQL temps réel

```sql
-- Vue d'ensemble de la campagne
SELECT
    c.name,
    c.status,
    COUNT(cds.client_uuid)                                    AS total_devices,
    COUNT(cds.client_uuid) FILTER (WHERE cds.status='notified')  AS notified,
    COUNT(cds.client_uuid) FILTER (WHERE cds.status='updated')   AS updated,
    COUNT(cds.client_uuid) FILTER (WHERE cds.status='failed')    AS failed,
    ROUND(
        COUNT(cds.client_uuid) FILTER (WHERE cds.status='updated')::numeric
        / NULLIF(COUNT(cds.client_uuid), 0) * 100, 1
    )                                                          AS pct_success
FROM campaigns c
LEFT JOIN campaign_device_status cds ON cds.campaign_id = c.id
WHERE c.id = <campaign_id>
GROUP BY c.id, c.name, c.status;
```

```sql
-- Devices en échec
SELECT client_uuid, email, error_message, last_contact_at
FROM campaign_device_status
WHERE campaign_id = <campaign_id> AND status = 'failed'
ORDER BY last_contact_at DESC;
```

### 6.2 Seuils de décision

| Taux d'échec | Action |
|---|---|
| < 2% | Continuer, élargir à 25% (§6.3) |
| 2–10% | Pause, analyser les logs d'échec |
| > 10% | Rollback immédiat |

### 6.3 Élargir progressivement

Sur la page de la campagne, le formulaire « Élargir le palier fixe (actuellement n %) » élargit un palier fixe.
Il est proposé pour une campagne en brouillon, active ou en pause, dont le palier est fixe et qui n'est pas une
expérimentation. La valeur doit être un entier strictement supérieur au palier actuel et au plus égal à 100.
Les postes déjà servis le restent, puisque le tirage porte sur l'adresse. À 100 %, le palier est retiré et tout
le parc est servi, y compris les postes sans adresse.

Sont refusés, sans rien changer : une valeur inférieure ou égale à l'actuelle, une valeur au-delà de 100, une
campagne à paliers horaires, une expérimentation et une campagne terminée. L'élargissement est tracé
(`campaign.widen_stage`, avec l'ancien et le nouveau palier, et le plugin).

Un palier fixe ne s'élargit pas avec le temps (§3.1). En SQL, pour le faire passer à 25 %, puis le retirer et
servir tout le parc :

```sql
-- Élargir le palier fixe de la campagne à 25 %
UPDATE campaigns
   SET rollout_config = jsonb_build_object(
         'fixed_percent', 25,
         'stages', jsonb_build_array(jsonb_build_object(
           'percent', 25, 'duration_hours', 876000, 'label', 'Palier fixe'))),
       updated_at = NOW()
 WHERE id = <campaign_id> AND rollout_config ? 'fixed_percent';

-- Tout le parc : retirer le palier
UPDATE campaigns SET rollout_config = NULL, updated_at = NOW() WHERE id = <campaign_id>;
```

```sql
-- Palier courant de la campagne (NULL : pas de palier, tout le parc)
SELECT id, name, rollout_config FROM campaigns WHERE id = <campaign_id>;
```

Les deux valeurs (25 ici) doivent être le même nombre : `fixed_percent` et le `percent` du palier. Les postes
déjà servis restent servis, puisque le rang d'une adresse ne bouge pas. Un poste sans adresse n'est servi
qu'une fois le palier retiré. Un déploiement progressif (paliers temporisés) s'élargit seul et n'a pas
besoin de cette recette.

---

## 7. Clôturer ou rollback

### 7.1 Clôture normale

```sql
UPDATE campaigns
SET status = 'completed', completed_at = NOW(), updated_at = NOW()
WHERE id = <campaign_id>;
```

### 7.2 Rollback d'urgence

```sql
-- Basculer la campagne en rollback
UPDATE campaigns
SET status = 'rolled_back', updated_at = NOW()
WHERE id = <campaign_id>;
```

**Effet immédiat :** au prochain fetch config, les devices qui rapportent une version
supérieure à `rollback_artifact.version` reçoivent `action="rollback"`.

```sql
-- Vérifier que les devices reçoivent la directive rollback
SELECT status, COUNT(*) FROM campaign_device_status
WHERE campaign_id = <campaign_id>
GROUP BY status;
-- Le status 'rolled_back' doit apparaître au fil des fetches
```

### 7.3 Rollback manuel forcé (urgency critical)

Si le rollback doit être immédiat et bloquer l'utilisateur :

```sql
UPDATE campaigns
SET status = 'rolled_back',
    urgency = 'critical',
    deadline_at = NOW() + interval '1 hour'  -- forcer dans l'heure
WHERE id = <campaign_id>;
```

Les plugins verront `urgency=critical` + `deadline_at` dépassée → dialog bloquant.

---

## 8. Gestion des feature flags en production

### 8.1 Désactiver une feature pour tous

```sql
UPDATE feature_flags SET default_value = false WHERE name = 'calc_assistant';
```

**Effet :** au prochain fetch config (TTL ~5 min), tous les clients reçoivent le flag à false.

### 8.2 Activer pour une cohorte pilote uniquement

```sql
-- Flag global = false
UPDATE feature_flags SET default_value = false WHERE name = 'experimental_streaming';

-- Override = true pour la cohorte pilotes-dsi uniquement
INSERT INTO feature_flag_overrides (feature_id, cohort_id, value, min_plugin_version)
VALUES (<flag_id>, <cohort_pilotes_id>, true, '2.0.0');
-- min_plugin_version : la feature n'existe que depuis v2.0
```

### 8.3 Activer pour tout le monde

```sql
DELETE FROM feature_flag_overrides WHERE feature_id = <flag_id>;
UPDATE feature_flags SET default_value = true WHERE id = <flag_id>;
```

---

## 9. Versions expérimentales au catalogue (pull) & purge du cache binaire (0.9.14+)

Deux besoins distincts du multi-versions :

- **Push cohortes** (RC / future main) → campagne `is_experiment` (§3.3), auto-update.
- **Pull catalogue** (versions martyres / prototypes d'une branche) → téléchargement
  **manuel opt-in** depuis le catalogue, décrit ici.

### 9.1 Publier une version expérimentale

Depuis l'admin **Catalogue → onglet Versions → wizard** : renseigner un **Tag
expérimental** (ex. `exp-resume`) + les **Questions testées** (une par ligne), puis
**« Publier en version d'essai (lien, sans campagne) »** (ancien libellé : « Publier comme
expérimentale »). La version est créée en `status='experimental'` :
servable par version/tag précis mais **jamais** comme « latest main » (fail-safe — toutes
les requêtes « dernière publiée » filtrent `status='published'`). Aucune campagne n'est
créée (pas de push).

Modèle : `plugin_versions.tag` (NULL = ligne main ; sinon branche), `hypotheses` (JSONB,
les questions clés). Promouvoir une expé en main = repasser `published` + retirer le tag.

> **En promouvant, dépréciez l'ancienne.** Repasser une expé en `published` sans passer la
> précédente en `deprecated` laisse **deux versions publiées** pour le même plugin. Le code
> résout désormais « dernière version » par `published_at` partout (0.9.15), donc les
> endpoints restent cohérents — mais deux `published` simultanées restent une anomalie de
> données : le wizard d'upload, lui, déprécie automatiquement.
>
> ```sql
> UPDATE plugin_versions SET status = 'deprecated'
> WHERE plugin_id = <id> AND status = 'published' AND version <> '<nouvelle>';
> ```

### 9.2 Distribuer / accéder

- **Page catalogue** : `GET /catalog/<slug>?exp=<tag>` révèle la section « Versions
  expérimentales » (titre + version + questions + bouton de téléchargement). **Sans le
  tag, la section est invisible** au grand public → partager le lien `?exp=<tag>` aux
  testeurs.
- **Téléchargement direct** : `GET /catalog/<slug>/download?tag=<tag>` sert la dernière
  version de la branche taguée ; `…/download` (sans tag) sert toujours la main.
- **API JSON (0.9.15+)** : `GET /catalog/api/plugins/<slug>?exp=<tag>` renvoie la clé
  `experiments` — versions de la branche, `tag`, `hypotheses`, URL de téléchargement
  versionnée. Même barrière que la page HTML. **Sans `?exp=`, la clé n'existe pas** : la
  réponse par défaut est identique à celle d'avant 0.9.15, rien ne trahit l'existence
  d'une branche. Sert à outiller les testeurs (script d'installation, tableau de bord)
  sans gratter le HTML.

  ```bash
  curl -s "https://<host>/catalog/api/plugins/<slug>?exp=<tag>" | jq '.experiments'
  ```

### 9.3 Lire la cohabitation — où voir quoi (0.9.15+)

Créer la cohabitation ne suffit pas : il faut pouvoir la relire. Voici où chaque
information se trouve.

| Où | Ce qu'on y lit |
|---|---|
| Admin → Catalogue → *Versions* | Une ligne par version, badge **Experimental** et **tag** de la branche à côté du numéro (survol du tag = questions testées). C'est la vue « quelles versions existent ». |
| Admin → **Campagnes** | Badge **Expe** et colonne **Priorité**. C'est la vue « laquelle gagne » : bras ciblé > rollout général, puis `priority` décroissante. |
| Admin → Catalogue → *Installations* | Une version par appareil, et sous la tuile « Installations actives » : « sur N versions en circulation » — **affiché seulement si N > 1**, donc exactement quand il y a cohabitation. C'est la vue « qui est sur quoi ». |
| Catalogue public `?exp=<tag>` | La branche, ses questions, la version stable en regard et un lien de retour. **Sans le tag : rien.** |
| API `?exp=<tag>` | Idem en JSON (cf. §9.2). |

> Une version au statut inconnu s'affiche désormais avec son statut brut plutôt qu'une
> case vide : la 0.9.14 avait ajouté `experimental` en base sans l'ajouter à l'affichage,
> et les versions expérimentales apparaissaient **sans statut** pendant deux versions.

### 9.4 Purge / invalidation du cache binaire

En mode `local`, chaque pod de serving met le binaire **en cache disque** (pull-on-miss
depuis l'admin). Quand une version est **purgée / dépréciée**, le binaire est invalidé :

- **À la source (automatique).** La purge (`/admin/catalog/<id>/versions/purge` et
  `…/deployments/purge`) supprime désormais le fichier des artefacts orphelins (PVC admin
  en local, `delete_object` en S3) **avant** de supprimer la ligne → plus de re-pull ni de
  raw-serve d'une version supprimée.
- **Éviction des pods (self-healing).** `POST /api/files/evict` (token admin) balaie le
  cache local et supprime les binaires sans artifact vivant en base — à appeler après une
  purge de masse ou en cron. `DELETE /api/files/<path>` évince un fichier précis
  immédiatement. No-op hors mode `local`.

```bash
# Éviction des orphelins sur un pod de serving
curl -X POST -H "x-admin-token: $DM_QUEUE_ADMIN_TOKEN" https://<host>/api/files/evict
```

> **Ré-upload d'un même numéro de version : `evict` ne règle PAS ce cas.** `s3_path` est
> indexé par numéro de version. Republier le même numéro met à jour `artifacts.checksum`
> — celui que `/config` annonce — sans changer `s3_path` : la ligne `artifacts` reste
> vivante, le blob périmé n'est donc **pas orphelin** et survit à `POST /api/files/evict`
> (qui répond `removed: 0`). Le contournement « appeler evict après un ré-upload » est
> faux pour ce cas.
>
> Ce n'est plus nécessaire : depuis le correctif de l'issue **#5**, le pod compare le
> checksum du fichier caché à `artifacts.checksum` **au moment de servir**, et se répare
> seul (éviction locale + re-pull) au premier téléchargement qui suit le ré-upload —
> chaque pod indépendamment, sans invalidation à propager. Si le re-pull ne corrige pas
> la divergence, le pod rend un **404** plutôt qu'un binaire faux : dans les logs,
> `serve_binary: divergence persistante` pointe une source (PVC admin / S3) elle-même
> périmée.

---

## 9 bis. Natures de version, invitation à un essai, préversion au catalogue

**Trois natures, lues dans le numéro.** `X.Y.Z` est une version générale, `X.Y.Z-rc.N` une
candidate, `X.Y.Z-dev.N` un essai. La fiche du plugin l'affiche pour chaque version, avec
l'origine du paquet et qui la reçoit. Une candidate ou un essai se diffuse par une campagne
d'expérimentation sur une cohorte ; sur une instance de production, une campagne ordinaire
qui viserait une pré-version demande une confirmation.

**Inviter quelqu'un à un essai** (bouton « Inviter » d'une version d'essai) :

- *Envoyer un lien* : `/catalog/<slug>?exp=<tag>`, avec un message prêt à copier. La personne
  installe elle-même.
- *Ajouter à la cohorte* : ses adresses rejoignent la cohorte de la campagne d'essai active de
  cette version ; son plugin bascule à son prochain démarrage. Une personne ne doit appartenir
  qu'à un seul essai d'un plugin à la fois.

**Préversion au catalogue.** Par défaut une candidate n'est visible que par son lien.
« L'annoncer à tous » (onglet Versions) affiche sur la fiche publique un bloc « Préversion »
qui mène à la candidate la plus récente. Les essais ne sont jamais listés.

**Signature et origine des paquets** : voir
[chaine-confiance-paquets.md](chaine-confiance-paquets.md).

---

## 10. Diagnostics rapides

### Plugin ne reçoit pas l'update

```bash
# Sur le poste utilisateur
tail -f ~/log.txt | grep -E "DM bootstrap|update|feature|enrich"

# Questions à vérifier :
# 1. Le plugin envoie-t-il X-Plugin-Version ?
# 2. L'adresse du poste est-elle dans la cohorte ? Un poste sans adresse n'entre dans aucune cohorte manuelle, email_pattern ou Keycloak, ni dans aucun palier en dessous de 100 %.
#    Un poste hors du palier est un poste dont le rang de l'adresse dépasse le palier ; sans adresse, il attend 100 %.
# 3. La campagne est-elle en status='active' ?
# 4. L'artifact est-il compatible avec la platform_version déclarée ?
# 5. Une cohorte est-elle ignorée ? Côté DM, chercher « ignored: » (WARNING, avec la raison)
# 6. Une erreur a-t-elle eu lieu pendant /config ? Chercher « config enrichment failed »,
#    « cohorts could not be read » ou « cohort members could not be read » (trace incluse)
```

**« Version générale » ne suffit pas.** La version générale n'alimente que les canaux natifs
(feed LibreOffice, manifestes navigateur). Un plugin qui ne lit que `/config` (Thunderbird)
ne reçoit une version que par une campagne `plugin_update` active. Quand la version générale
n'est portée par aucune campagne active, la fiche du plugin l'affiche en rouge et propose
« Créer la campagne par défaut (tout le parc) ».

**Qui la campagne sert-elle ?** La fiche d'une campagne et l'onglet « Déploiements » du plugin
affichent le nombre de postes éligibles aujourd'hui sur les installations actives, et la
raison des autres (déjà à jour, en avance, hors cohorte, pas encore dans le palier). Une
campagne « Actif » à zéro éligible le dit, avec sa raison. Limites : la version de l'hôte
n'est pas mémorisée par poste (bornes min/max non évaluées), ni la précédence entre
campagnes actives.

```bash
# Sans passer par la base : campagnes d'un plugin, puis postes éligibles d'une campagne
curl -s -H "X-Admin-Token: $DM_QUEUE_ADMIN_TOKEN" "$DM/api/campaigns?plugin=<slug>&status=active"
curl -s -H "X-Admin-Token: $DM_QUEUE_ADMIN_TOKEN" "$DM/api/campaigns/<id>/progress"
```

```sql
-- Vérifier si le device a contacté le DM
SELECT * FROM device_connections
WHERE client_uuid = '<uuid_du_poste>'
ORDER BY created_at DESC LIMIT 10;

-- Vérifier l'appartenance à la cohorte (cohort manuelle). L'application compare elle-même les
-- adresses, sans casse ni espaces autour : sur une base en locale C, cette requête ne retrouve pas
-- une adresse qui diffère par une majuscule accentuée. En cas de doute, lister les adresses de la
-- cohorte : SELECT identifier_value FROM cohort_members
--           WHERE cohort_id = <cohort_id> AND identifier_type = 'email' ORDER BY 1;
SELECT * FROM cohort_members WHERE identifier_type = 'email' AND lower(identifier_value) = lower('<email>');
```

### Checksum mismatch

```bash
# Recalculer le checksum de l'artifact en production
curl -s https://bootstrap.example.com/binaries/libreoffice/2.0.0/mirai.oxt \
  | sha256sum

# Comparer avec la DB
SELECT checksum FROM artifacts WHERE version = '2.0.0' AND device_type = 'libreoffice';
```

### Feature flag non appliqué

```sql
-- Vérifier la priorité des overrides
SELECT
    ff.name, ff.default_value,
    ffo.value AS override_value,
    ffo.min_plugin_version,
    c.name AS cohort_name
FROM feature_flags ff
LEFT JOIN feature_flag_overrides ffo ON ffo.feature_id = ff.id
LEFT JOIN cohorts c ON c.id = ffo.cohort_id
WHERE ff.name = '<flag_name>';
```

---

## 11. Contacts et escalade

| Situation | Contact |
|---|---|
| Taux d'échec > 10% | Déclencher rollback, alerter responsable DM |
| Binaire corrompu (checksum) | Remplacer en S3, recréer l'artifact en DB |
| DB inaccessible | Failsafe : les plugins utilisent leur cache local |
| Feature flag non propagé | Vérifier le TTL cache (défaut 5 min) |
