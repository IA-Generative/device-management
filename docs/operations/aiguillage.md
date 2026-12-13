# Aiguillage : page « extension absente »

Issue #272. Quand le courrielleur remet des identités à l'extension IAssistant-Direct, il ouvre une
adresse d'aiguillage, que l'extension reprend dans l'onglet. Si le navigateur par défaut n'a pas
l'extension, le DM sert à cette adresse une page qui explique quoi faire. Chaque passage laisse
une trace.

## Routes

| Route | Rôle |
|---|---|
| `GET /aiguillage/alias?n=<repère>#v1.<charge>` | page « extension absente » |
| `GET /aiguillage/etranger?n=<repère>#<dix chiffres>` | même page |
| `POST /aiguillage/recu` | accusé de l'extension : `{n, route, etat, version}` → 204 |

Toute autre adresse sous `/aiguillage/` répond 404.

- Les identités restent après le `#` : un navigateur n'envoie jamais cette partie au serveur.
- La page dit que l'extension IAssistant-Direct n'est pas encore installée dans ce navigateur,
  propose un bouton « Installer l'extension » vers la fiche du catalogue, et explique quoi faire
  si elle est installée dans un autre navigateur. Même texte pour les deux adresses ; mode
  sombre suivi, mise en page adaptée au mobile.
- La page ne contient aucun script et ne charge aucune ressource (icônes en SVG dans la page).
  En-têtes :
  - `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'` ;
  - `Referrer-Policy: no-referrer` ;
  - `Cache-Control: no-store` ;
  - `X-Robots-Tag: noindex`.

  Une page qui exécuterait du code pourrait lire les identités dans l'adresse.
- Repère `n` : 8 caractères hexadécimaux tirés au sort par le courrielleur à chaque lien. S'il est
  mal formé, la page est servie quand même, mais sans repère.
- Accusé : `etat` vaut `recu` ou `eteinte` (extension présente, pré-remplissage non configuré).
  - `n` vide ou absent : accepté et compté sans repère, comme la page ; un `n` présent mais mal
    formé est refusé (400).
  - Corps de 1 Kio au plus. Le champ `version` fait 60 caractères au plus.
  - Sans authentification.
  - Limite de débit : 30 accusés par minute et par adresse, propre à chaque réplica.
  - L'extension l'envoie depuis son arrière-plan, qui a la permission d'hôte : pas de CORS.
- La fiche vers laquelle la page renvoie vaut `iassistant-direct-browser` par défaut, ou
  `DM_AIGUILLAGE_FICHE`. Son lien est bâti sur `PUBLIC_BASE_URL`.

## Traces

| Signal | Contenu |
|---|---|
| Journal (Loki) | logger `device-management.aiguillage`, une ligne JSON par événement : `aiguillage.page` (route, n, navigateur) et `aiguillage.recu` (n, route, etat, version, navigateur) |
| Métriques | `dm_aiguillage_pages_total{route}`, `dm_aiguillage_recus_total{route,etat}`, `dm_aiguillage_echecs_24h{route}` |
| Traces (Tempo) | attributs `aiguillage.n`, `aiguillage.route` (et `aiguillage.etat`) sur le span de la requête |
| Base | table `aiguillage_evenements`, une ligne par page et par accusé, purgée à 30 jours |

« Navigateur » = famille et version majeure (`firefox 128`), rien de plus fin. Aucun identifiant de
poste n'est reçu. Le journal d'accès porte le repère, comme toute chaîne de requête.

**Échec** : page servie avec un repère, sans accusé du même repère dans les 30 secondes. Le compte
est fait en base, sur 24 heures, au plus une fois par minute et par réplica, à chaque lecture de
`/metrics`. Seule la base voit la page et l'accusé quand ils tombent sur deux réplicas différents.

Lecture directe en base :

```sql
SELECT date_trunc('day', cree_le) AS jour, route, evenement, count(*)
  FROM aiguillage_evenements GROUP BY 1, 2, 3 ORDER BY 1 DESC;
```

## Configuration servie aux plug-ins

À poser dans les gabarits des plug-ins, sous la forme `${{PUBLIC_BASE_URL}}` : la même fiche marche
ainsi sur chaque instance.

- Courrielleur Éloignement : `eloignementAiguillageUrl = ${{PUBLIC_BASE_URL}}/aiguillage/alias`.
- Extension : `anefFpr.aiguillage = ${{PUBLIC_BASE_URL}}/aiguillage/`.

Une variable absente donne une chaîne vide : la relire dans `/config` après déploiement.

## Exposition

L'Ingress du chart envoie `/` à l'API, ce qui couvre `/aiguillage/`. Une passerelle qui ne publie
que certains chemins doit ajouter celui-ci, comme `/addins/word/`.

## Note pour la sécurité (SSI)

Chaque lien d'aiguillage porte un repère de huit caractères, tiré au sort et utilisé une seule
fois. Il ne contient aucune information sur le poste, l'agent ou le dossier. Il a deux usages :

1. vérifier qu'une ouverture de la page correspond à un lien émis et reçu ;
2. diagnostiquer après coup les postes où le lien n'a pas été pris en charge, en le rapprochant
   des traces techniques que le courrielleur envoie déjà.

Ni un secret, ni un moyen d'authentification, ni un identifiant de poste ou d'agent. Voir le
commentaire « Note pour la sécurité (SSI) » de l'issue #272 pour le texte complet.

## Reste à faire

- Point 6 de l'issue : remontée au suivi de la bêta (pages, accusés et échecs par jour), à
  convenir avec le service du suivi.
- Point 8 : encart « Aiguillage » dans l'admin.
