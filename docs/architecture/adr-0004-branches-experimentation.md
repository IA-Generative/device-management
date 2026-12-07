# ADR-0004 : Branches d'expérimentation — tester plusieurs versions d'un plugin en parallèle

**Date** : 2026-07-25
**Statut** : En vigueur (0.9.14 ; corrigée en 0.9.15 — cf. « URL épinglée » ci-dessous)
**Auteurs** : eric.tiquet + Claude Opus 4.8
**Portée** : coexistence de campagnes par cohorte + mode PIN (push, `app/main.py`,
`app/admin/services/campaigns.py`) ; canal `experimental` + `tag` + `hypotheses` au
catalogue (pull, `app/catalog/`) ; invalidation du cache binaire (`app/services/binaries.py`).

---

## Contexte

Besoin : tester **plusieurs versions d'un même plugin en même temps**, selon deux usages
qui ne se recouvrent pas.

- **Future version main (RC)** — la valider sur une **cohorte de testeurs** pendant que le
  rollout stable continue, en poussant automatiquement (auto-update via `/config`).
- **Versions martyres / prototypes** — builds jetables d'une branche d'expérimentation d'un
  principe, à **essayer manuellement** (pull opt-in), sans les imposer à personne.

Le système était conçu « **une seule campagne active par plugin, la plus récente gagne** » :
l'écriture auto-complétait toute campagne active du même plugin, la lecture prenait
`ORDER BY created_at DESC LIMIT 1`, et la comparaison de versions
(`_parse_version_tuple`) réduit toute version suffixée (`1.6.0-rc1`) à `(0,)` — donc aucun
update ne partait. Côté catalogue, seule la dernière version `published` était servable :
impossible d'exposer une build expérimentale sans en faire la « latest » de tout le monde.

## Décision

**Deux mécanismes complémentaires, additifs et gatés** (rien ne change tant qu'aucune donnée
d'expérimentation n'existe).

### 1. Push — campagnes coexistantes par cohorte

- `campaigns.is_experiment` / `campaigns.priority`.
- **Auto-complétion scopée** (`autocomplete_superseded`) : une release générale supersede
  les campagnes non-expé du plugin (sémantique historique) ; une expé ne remplace que
  l'expé **même-plugin/même-cohorte**. Ni l'une ni l'autre ne touche la classe opposée.
  Appliquée aussi aux transitions manuelles `activate/resume` (auparavant non gardées).
- **Précédence déterministe** : `ORDER BY (target_cohort_id IS NOT NULL) DESC, priority DESC,
  created_at DESC` — un bras ciblé bat le rollout général ; le device hors cohorte reste
  témoin sur le stable.
- **Mode PIN** : une campagne d'expé sert sa version cible dès que le device n'y est pas
  déjà, **sans** exiger cible > courante — c'est ce qui rend déployables les builds suffixées.
  L'URL servie est **épinglée sur cette version** (route versionnée, repli sur le chemin
  brut) : l'URL catalogue générique résout `status='published'`, elle aurait servi la main
  sous l'étiquette de la RC.

### 2. Pull — versions expérimentales au catalogue

- Statut `plugin_versions.status = 'experimental'` : servable par **version/tag précis** mais
  **jamais** comme « latest main ». Choix clé : élargir le CHECK plutôt qu'ajouter un booléen
  orthogonal — toutes les requêtes « dernière publiée » filtrent déjà `= 'published'`, donc
  `experimental` est exclu **par construction** (fail-safe : impossible d'oublier un filtre).
- `tag` (NULL = ligne main ; sinon branche, sert de tag d'URL) + `hypotheses` (JSONB : les
  questions clés testées, portées par la **version** donc partagées push/pull).
- Accès : `/catalog/<slug>?exp=<tag>` (section révélée par tag uniquement — invisible au
  public), `/catalog/<slug>/download?tag=<tag>`, et depuis 0.9.15
  `/catalog/api/plugins/<slug>?exp=<tag>` (même barrière ; sans `exp`, la clé
  `experiments` n'existe pas et la réponse est inchangée).

### 3. Invalidation du cache binaire

Corollaire du cycle de vie des versions : purge/dépréciation supprime le binaire **à la
source** (PVC admin / S3) pour couper re-pull et raw-serve ; `POST /api/files/evict`
(self-healing) et `DELETE /api/files/<path>` évincent les caches locaux des pods.

Ces mécanismes ne couvrent pas le **ré-upload d'un même numéro de version** — le geste
courant d'une branche d'expérimentation : `s3_path` ne change pas, la ligne `artifacts`
reste vivante, et le blob périmé n'est donc pas orphelin (issue **#5**). C'est la
vérification du checksum **au moment de servir** qui le couvre : chaque pod compare son
cache à `artifacts.checksum`, évince et re-pull en cas de divergence.

## Alternatives écartées

- **Booléen `is_experimental` orthogonal au statut** (pull) : imposait d'ajouter
  `AND is_experimental = false` à ~6 requêtes « latest » — un oubli = fuite de l'expé comme
  version stable. Le statut dédié échoue en sécurité.
- **Imposer un schéma de version « supérieur à la baseline »** (au lieu du PIN) : fragile
  (tout suffixe s'effondre en `(0,)`) et interdit de tester des branches parallèles/inférieures.
- **Cohortes `percentage` pour partitionner** : deux cohortes % partagent le même hash
  `sha256(uuid)%100` → elles se **recouvrent** au lieu de diviser. Les expés utilisent des
  cohortes explicites (manuelle / email_pattern / groupe Keycloak).

## Conséquences

- **Compatibilité ascendante totale** : colonnes additives + CHECK élargi (sur-ensemble),
  migration idempotente (`003` + fixup `apply_schema` verrouillé). Comportement inchangé
  tant qu'`is_experiment`/`experimental`/`?exp=` ne sont pas utilisés.
- **À surveiller** : le client d'une expé doit renvoyer la version cible **exacte** (sinon
  re-update en boucle) ; ne pas utiliser de cohorte `percentage` pour un bras.
  *Mise à jour (2026-12, issue #188)* : le type `percentage` a depuis été retiré. Toute campagne qui le
  vise est refusée, d'expérimentation comme ordinaire ; la mise en garde ci-dessus n'a plus d'objet.
- **Le fail-safe est désormais gardé par des tests** (0.9.15). Il reposait sur une
  discipline — `status = 'published'` dans toutes les requêtes « dernière version » — que
  rien n'attestait : un `status IN (…)` ajouté par distraction serait passé inaperçu.
  `tests/test_experiment_campaigns_pg.py` vérifie sur un vrai PostgreSQL, à chaque push,
  qu'aucune surface publique (liste, fiche JSON, téléchargement) n'expose une version
  `experimental` sans son tag, et que chaque tag ne révèle que sa propre branche.
- **Leçon d'affichage** : élargir un domaine de valeurs en base sans élargir les cascades
  d'affichage rend la nouveauté *invisible*. Les versions expérimentales sont apparues
  sans statut dans l'admin pendant deux versions. Les cascades de badges portent
  maintenant un `{% else %}` de repli — voir mode opératoire §9.3.
- **Non couvert (volontairement)** : pas de plateforme A/B (bras aléatoires disjoints, groupe
  témoin formel, comparaison de métriques par bras). Extension possible si le besoin émerge.

Détail opérateur : [../operations/mode-operatoire-campagnes.md](../operations/mode-operatoire-campagnes.md)
§3.3 (push) et §9 (pull + cache). Voir aussi [adr-0002](adr-0002-proxy-llm-relais.md)
(sécabilité) et le scoping par plugin (0.9.13, issue #14) dont ceci hérite.
