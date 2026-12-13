#!/usr/bin/env bash
# corriger-fiches-catalogue.sh — corrige des données de fiches du catalogue qu'aucune route ne sait modifier,
# et ouvre la campagne de la version générale d'un plug-in. Rejouable d'un DM à l'autre (intégration, production).
#
#   scripts/k8s/corriger-fiches-catalogue.sh [--appliquer] <opération> [<opération> …]
#
# Opérations :
#   --extension-id <slug>=<identifiant>   identifiant d'extension de la fiche (flux de mise à jour natif :
#                                         LibreOffice update.xml, appid du flux Chromium). Sans lui, le flux
#                                         LibreOffice répond 404 « Identifiant d'extension non renseigné ».
#   --type <slug>=<type>                  type d'appareil de la fiche ET de ses paquets (même transaction).
#                                         Aucune route de l'admin ne le modifie.
#   --version-generale <slug>=<version>   désigne la version générale de la fiche (POST
#                                         /admin/catalog/<id>/general-version, jeton de service). Le DM refuse
#                                         une version en brouillon, retirée, ou sans binaire servable.
#                                         Valeur vide : retire la générale.
#   --campagne-generale <slug>            campagne active sur tout le parc pour la version générale
#                                         (POST /admin/catalog/<id>/general-campaign, jeton de service).
#                                         Sans campagne, /config ne pousse jamais la version générale.
#
# Sans --appliquer : RIEN N'EST ÉCRIT. Le script relève l'état de chaque fiche et dit ce qu'il ferait.
# Avec --appliquer : il écrit l'état d'avant dans un fichier (ETAT_AVANT, sinon ./etat-avant-<date>.json),
# applique, relit, et affiche les commandes de retour arrière.
#
# Garde-fous : chaque UPDATE ne touche que la fiche nommée, vérifie la valeur d'avant et doit modifier
# exactement une fiche, sinon toute la transaction est annulée. Une valeur déjà bonne est laissée telle quelle.
#
# Environnement :
#   KUBE_CONTEXT   contexte kubectl du cluster du DM (obligatoire : pas de valeur par défaut, pour ne jamais
#                  écrire sur le mauvais DM par inadvertance)
#   NAMESPACE      espace de noms du DM (obligatoire, même raison)
#   DM_API         déploiement de l'API du DM, qui porte DATABASE_URL (défaut : dm-device-management-api)
#   DM_URL         adresse publique du DM, pour --campagne-generale et les relectures (obligatoire)
#   ETAT_AVANT     fichier où ranger l'état d'avant
#
# Le jeton de service (DM_QUEUE_ADMIN_TOKEN) est lu dans le pod de l'API et n'est jamais affiché.
#
# Il faut pouvoir faire « kubectl exec » dans le pod de l'API : c'est le cas sur l'intégration, PAS en
# production (voir docs/operations/corriger-fiches-catalogue.md, « Rejouer en production »).
#
# Exemple, intégration :
#   KUBE_CONTEXT=<contexte> NAMESPACE=<espace> DM_URL=https://<dm> scripts/k8s/corriger-fiches-catalogue.sh \
#     --extension-id mirai-libreoffice=fr.gouv.interieur.mirai --type pablo=pablo --campagne-generale pablo
set -euo pipefail

ICI="$(cd "$(dirname "$0")" && pwd)"
APPLIQUER=0
OPS=()
CAMPAGNES=()
GENERALES=()
while [ $# -gt 0 ]; do
  case "$1" in
    --appliquer) APPLIQUER=1 ;;
    --extension-id) OPS+=("extension_id:${2:?--extension-id <slug>=<identifiant>}"); shift ;;
    --type) OPS+=("device_type:${2:?--type <slug>=<type>}"); shift ;;
    --version-generale) GENERALES+=("${2:?--version-generale <slug>=<version>}"); shift ;;
    --campagne-generale) CAMPAGNES+=("${2:?--campagne-generale <slug>}"); shift ;;
    -h|--help) sed -n '2,36p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Argument inconnu : $1" >&2; exit 2 ;;
  esac
  shift
done
[ $(( ${#OPS[@]} + ${#CAMPAGNES[@]} + ${#GENERALES[@]} )) -gt 0 ] || { echo "Aucune opération demandée (voir --help)." >&2; exit 2; }
: "${KUBE_CONTEXT:?KUBE_CONTEXT est obligatoire : le contexte kubectl du cluster du DM visé}"
: "${DM_URL:?DM_URL est obligatoire : l adresse publique du DM visé}"
: "${NAMESPACE:?NAMESPACE est obligatoire : l espace de noms du DM visé}"
DM_API="${DM_API:-dm-device-management-api}"
DM_URL="${DM_URL%/}"
ETAT_AVANT="${ETAT_AVANT:-$PWD/etat-avant-$(date +%Y%m%d-%H%M%S).json}"
k() { kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" "$@"; }
# Dans le pod de l'API : même base et mêmes droits que le DM lui-même.
dans_api() { k exec -i "deploy/$DM_API" -- python3 - "$@" < "$ICI/corriger_fiches_catalogue.py"; }

echo "DM visé : $DM_URL  (contexte $KUBE_CONTEXT, espace $NAMESPACE)"
[ "$APPLIQUER" = 1 ] && echo "MODE : écriture" || echo "MODE : lecture seule (ajouter --appliquer pour écrire)"

SLUGS=()
for op in ${OPS[@]+"${OPS[@]}"}; do s="${op#*:}"; SLUGS+=("${s%%=*}"); done
for s in ${GENERALES[@]+"${GENERALES[@]}"}; do SLUGS+=("${s%%=*}"); done
for s in ${CAMPAGNES[@]+"${CAMPAGNES[@]}"}; do SLUGS+=("$s"); done

echo; echo "== État relevé avant"
AVANT="$(dans_api lire "${SLUGS[@]}")"
echo "$AVANT"
if [ "$APPLIQUER" = 1 ]; then
  printf '%s\n' "$AVANT" > "$ETAT_AVANT"
  echo "État d'avant rangé dans : $ETAT_AVANT"
fi

if [ ${#OPS[@]} -gt 0 ]; then
  echo; echo "== Fiches"
  if [ "$APPLIQUER" = 1 ]; then dans_api appliquer "${OPS[@]}"; else dans_api prevoir "${OPS[@]}"; fi
fi

# Appel d'une route d'admin avec le jeton de service. L'en-tête passe par l'entrée standard : le jeton
# n'apparaît pas dans la liste des processus. 303 = fait (redirection vers la fiche), 400 = refus motivé.
appeler() {  # <chemin> [<donnée de formulaire>]
  local jeton code sortie="/tmp/dm-admin-$$.txt"
  jeton="$(k exec "deploy/$DM_API" -- printenv DM_QUEUE_ADMIN_TOKEN)"
  [ -n "$jeton" ] || { echo "Jeton de service absent du pod de l'API." >&2; exit 1; }
  code="$(printf 'x-admin-token: %s\n' "$jeton" | curl -sS -m 30 -o "$sortie" -w '%{http_code}' -X POST -H @- ${2:+--data-urlencode "$2"} "$DM_URL$1")"
  case "$code" in
    303) echo "Fait." ;;
    400) echo "Refus du DM : $(cat "$sortie")" ;;
    *) echo "Réponse inattendue ($code) : $(head -c 300 "$sortie")" >&2; rm -f "$sortie"; exit 1 ;;
  esac
  rm -f "$sortie"
}
# Champ d'une fiche dans l'état relevé avant : <slug> <expression Python sur la fiche f>
champ() { printf '%s\n' "$AVANT" | python3 -c "
import json, sys
f = next((x for x in json.load(sys.stdin) if x['slug'] == sys.argv[1]), None)
print('' if f is None else eval(sys.argv[2]))" "$1" "$2"; }

for op in ${GENERALES[@]+"${GENERALES[@]}"}; do
  slug="${op%%=*}"; version="${op#*=}"
  echo; echo "== Version générale : $slug = ${version:-(aucune)}"
  ID="$(champ "$slug" "f['id']")"
  [ -n "$ID" ] || { echo "Fiche introuvable : $slug" >&2; exit 1; }
  VID=""
  if [ -n "$version" ]; then
    VID="$(champ "$slug" "next((v['id'] for v in f['dernieres_versions'] if v['version'] == '$version'), '')")"
    [ -n "$VID" ] || { echo "Version $version introuvable parmi les dernières versions de $slug." >&2; exit 1; }
    [ "$(champ "$slug" "next(v['binaire_heberge'] for v in f['dernieres_versions'] if v['id'] == $VID)")" = True ] \
      || echo "Attention : cette version n'a pas de binaire hébergé par le DM. Elle peut devenir générale, mais aucune campagne ne pourra la servir."
  fi
  if [ "$(champ "$slug" "f['version_generale_id']")" = "${VID:-None}" ]; then echo "Déjà en place : rien à faire."; continue; fi
  if [ "$APPLIQUER" != 1 ]; then
    echo "Serait appelé : POST $DM_URL/admin/catalog/$ID/general-version (version_id=${VID:-vide}, jeton de service)"
    continue
  fi
  appeler "/admin/catalog/$ID/general-version" "version_id=$VID"
done

for slug in ${CAMPAGNES[@]+"${CAMPAGNES[@]}"}; do
  echo; echo "== Campagne de la version générale : $slug"
  ID="$(printf '%s\n' "$AVANT" | python3 -c "
import json, sys
f = next((x for x in json.load(sys.stdin) if x['slug'] == sys.argv[1]), None)
print(f['id'] if f else '')" "$slug")"
  [ -n "$ID" ] || { echo "Fiche introuvable : $slug" >&2; exit 1; }
  if [ "$APPLIQUER" != 1 ]; then
    echo "Serait appelé : POST $DM_URL/admin/catalog/$ID/general-campaign (jeton de service)"
    continue
  fi
  appeler "/admin/catalog/$ID/general-campaign"
  # « pas de version générale » : la fiche n'en a désigné aucune (le catalogue public affiche alors la
  # dernière publiée, par repli). La désigner d'abord : --version-generale <slug>=<version>.
done

if [ "$APPLIQUER" = 1 ]; then
  echo; echo "== État relu après"
  dans_api lire "${SLUGS[@]}"
  echo
  echo "Retour arrière des fiches : rejouer ce script avec les valeurs du fichier $ETAT_AVANT"
  echo "  (un identifiant vide se remet avec --extension-id <slug>=)."
  echo "Retour arrière d'une version générale : --version-generale <slug>= (valeur vide), ou la version d'avant."
  echo "Retour arrière d'une campagne : dans l'admin, onglet Déploiements de la fiche, « Arrêter »."
fi
