# Corriger une fiche du catalogue et ouvrir la campagne de la version générale

Trois défauts de données empêchent un plug-in de se mettre à jour, sans que le code soit en cause.
Ils ont été relevés sur le DM d'intégration le 13/12/2026 ; le même contrôle est à faire sur chaque DM,
production comprise, avant d'annoncer qu'un plug-in « se met à jour tout seul ».

| Symptôme | Cause | Correction |
|---|---|---|
| `GET /catalog/<slug>/update.xml` répond 404 « Identifiant d'extension non renseigné » ; LibreOffice ne trouve jamais de mise à jour par son gestionnaire d'extensions | `extension_id` vide sur la fiche | `--extension-id <slug>=<identifiant>` |
| La fiche d'un paquet Thunderbird 31 est rangée `libreoffice` : hôte affiché « LibreOffice », extension `.oxt` proposée au téléchargement, réponse parasite au flux LibreOffice | `device_type` faux, qu'aucune route ne modifie | `--type <slug>=pablo` |
| `/config/<slug>/config.json` rend `update: null` à un poste en retard, alors que la fiche a une version générale | aucune campagne active : la version générale n'alimente que les flux natifs | `--campagne-generale <slug>` |
| la campagne est refusée, « pas de version générale », alors que le catalogue public en affiche une | aucune version générale désignée : le catalogue public replie sur la dernière publiée | `--version-generale <slug>=<version>` |

## Contrôler, sans rien écrire

Ces lectures suffisent à savoir si un DM est touché. `DM` est l'adresse publique du DM.

```bash
curl -s "$DM/catalog/api/plugins" | python3 -m json.tool | grep -E '"slug"|"device_type"|"latest_version"|"general_version"'
curl -s -o /dev/null -w '%{http_code}\n' "$DM/catalog/mirai-libreoffice/update.xml"
curl -s "$DM/config/pablo/config.json?profile=int" -H 'X-Plugin-Version: 0.24.0-rc.200' -H 'X-Platform-Type: thunderbird' -H 'X-Platform-Version: 31.8.0' | python3 -c "import json,sys; print(json.load(sys.stdin).get('update'))"
```

Ne pas envoyer `X-Client-UUID` dans ces lectures : le DM inscrirait un poste fantôme.

## Corriger

`scripts/k8s/corriger-fiches-catalogue.sh` fait les trois corrections. Sans `--appliquer`, il n'écrit rien :
il relève l'état et dit ce qu'il ferait. Avec `--appliquer`, il range l'état d'avant dans un fichier, écrit
dans une seule transaction, relit, et rappelle le retour arrière.

```bash
export KUBE_CONTEXT=<contexte kubectl du DM visé>
export NAMESPACE=<espace de noms du DM visé>
export DM_URL=https://<adresse du DM visé>

scripts/k8s/corriger-fiches-catalogue.sh \
  --extension-id mirai-libreoffice=fr.gouv.interieur.mirai \
  --type pablo=pablo \
  --campagne-generale pablo

scripts/k8s/corriger-fiches-catalogue.sh --appliquer \
  --extension-id mirai-libreoffice=fr.gouv.interieur.mirai \
  --type pablo=pablo \
  --campagne-generale pablo
```

Garde-fous : `KUBE_CONTEXT`, `NAMESPACE` et `DM_URL` n'ont pas de valeur par défaut ; chaque écriture ne touche que la
fiche nommée, vérifie la valeur d'avant et doit modifier exactement une fiche, sinon rien n'est écrit ;
un type inconnu du DM est refusé ; rejouer le script ne change rien de plus. Le changement de type
emmène les paquets de la fiche dans la même transaction, pour que fiche et paquets restent d'accord
(`plugins` et `artifacts` sont les deux seules tables qui portent le type ; campagnes, versions et
installations sont rattachées par l'identifiant de la fiche). Si « 0 paquet » suit, c'est que les paquets
portaient déjà le bon type : la lecture d'avant (`paquets_par_type`) le montre.

Le script s'exécute avec les droits de l'API du DM (`kubectl exec` dans son pod) et lit le jeton de
service dans ce pod, sans l'afficher. Il faut donc pouvoir faire `kubectl exec` : c'est le cas sur
l'intégration, pas en production.

### La campagne est refusée : « Ce plugin n'a pas de version générale »

Rencontré sur l'intégration le 13/12/2026 pour `pablo`. Le catalogue public affichait pourtant une
`general_version` : c'est un repli sur la dernière version publiée quand la fiche n'en a désigné aucune.
La campagne, elle, exige une version générale désignée. Le relevé du script le montre sans ambiguïté :
`version_generale_id` vide, et `dernieres_versions` avec, pour chacune, son statut et si le DM héberge
son binaire. Désigner la version, puis ouvrir la campagne :

```bash
scripts/k8s/corriger-fiches-catalogue.sh --appliquer --version-generale pablo=0.24.0-rc.252 --campagne-generale pablo
```

Le DM refuse de désigner une version en brouillon ou retirée, et une campagne ne peut servir qu'une
version dont il héberge le binaire (`binaire_heberge`).

## Vérifier après

Rejouer les trois lectures du début. Attendu : `update.xml` en 200 avec le bon `identifier` ; la fiche
`pablo` en `device_type: pablo` ; une directive `update` pour un poste en rc.200 sous Thunderbird 31.8.0
(si l'artefact de la version générale porte des bornes d'hôte, la directive n'est servie qu'à l'intérieur).

## Ce que ces corrections ne font pas

Elles rendent le chemin sain, elles ne créent pas de mise à jour. Un poste ne reçoit quelque chose que si
le catalogue porte une version **plus récente que la sienne**, servie par une campagne qui le touche :

- LibreOffice : le flux sans paramètre annonce la version générale. Un poste plus récent qu'elle ne se
  voit rien proposer. Il faut publier un `.oxt` plus récent et ouvrir une campagne (parc ou cohorte).
- Thunderbird : un poste en avance sur la cible n'est jamais rétrogradé, sauf campagne avec retour arrière.
  Au 13/12/2026, la campagne générale de `pablo` (rc.252) ne touche aucun poste réel de l'intégration :
  tous sont à jour ou en avance.
- Les bornes d'hôte de l'artefact filtrent : une campagne bornée [60,61[ ne sert pas un Thunderbird 78.

### Un paquet sans bornes d'hôte est servi à tout hôte

Les bornes d'hôte ne sont pas lues dans le paquet (`install.rdf`, manifeste) : elles se saisissent à
l'envoi, dans le formulaire de l'admin ou par `/admin/catalog/{id}/versions/upload`, champs
`min_host_version` et `max_host_version`. Aucune route ne les modifie ensuite, et ce script non plus.

Un paquet réservé à une version d'hôte doit donc être envoyé avec ses bornes. Sinon `/config` le sert à
tout hôte qui se présente sous ce slug. Contrôle en lecture : rejouer `/config` avec un
`X-Platform-Version` hors plage ; la réponse attendue est `update: null`.

Au 13/12/2026, l'artefact rc.252 de `pablo` n'a pas de bornes sur l'intégration : il est servi aussi sous
`X-Platform-Version: 60.9.1`. Le risque est faible, le slug `pablo` n'étant porté que par le paquet
Thunderbird 31. À corriger au prochain envoi : `min_host_version=31`, `max_host_version=32`.

## Rejouer en production

La production n'offre pas `kubectl exec`, et les noms de la release y diffèrent : le script ne s'y lance
pas tel quel. Les mêmes corrections s'y font par trois voies, une par correction.

1. **Contrôler** : les trois lectures du début, avec les slugs de la production (les relever par
   `/catalog/api/plugins`, ils diffèrent de l'intégration) et `?profile=prod`.
2. **Identifiant d'extension** : dans l'admin de production, fiche du plug-in, onglet « Éditer ».
3. **Type d'appareil** : aucune route ne le modifie. Lancer un Job ponctuel depuis la console du cluster,
   avec l'image du DM et la `DATABASE_URL` du secret de la release, qui exécute
   `scripts/k8s/corriger_fiches_catalogue.py` : d'abord `prevoir device_type:<slug>=<type>`, relire ce
   qu'il annonce avec le responsable du DM, puis `appliquer` avec les mêmes arguments. Avant, relever
   l'état par `lire <slug>` et le garder : c'est le retour arrière.
4. **Version générale et campagne** : dans l'admin, fiche du plug-in (désigner la version, puis bouton de
   campagne de l'onglet Déploiements), ou les routes `POST /admin/catalog/<id>/general-version`
   (formulaire `version_id=<identifiant de la ligne de version>`) puis `…/general-campaign`, avec le jeton de service.
5. **Vérifier** : rejouer les lectures, puis le test de mise à jour de bout en bout du plug-in concerné
   (pour l'extension navigateur : `scripts/verif-installation/verifier-maj.sh` du dépôt IAssistant-Direct).
