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
while [ $# -gt 0 ]; do
  case "$1" in
    --appliquer) APPLIQUER=1 ;;
    --extension-id) OPS+=("extension_id:${2:?--extension-id <slug>=<identifiant>}"); shift ;;
    --type) OPS+=("device_type:${2:?--type <slug>=<type>}"); shift ;;
    --campagne-generale) CAMPAGNES+=("${2:?--campagne-generale <slug>}"); shift ;;
    -h|--help) sed -n '2,36p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Argument inconnu : $1" >&2; exit 2 ;;
  esac
  shift
done
[ $(( ${#OPS[@]} + ${#CAMPAGNES[@]} )) -gt 0 ] || { echo "Aucune opération demandée (voir --help)." >&2; exit 2; }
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
  JETON="$(k exec "deploy/$DM_API" -- printenv DM_QUEUE_ADMIN_TOKEN)"
  [ -n "$JETON" ] || { echo "Jeton de service absent du pod de l'API." >&2; exit 1; }
  # 303 = campagne créée (redirection vers la fiche). 400 = refus motivé (déjà couverte, pas de version générale).
  # L'en-tête est passé par l'entrée standard : le jeton n'apparaît pas dans la liste des processus.
  CODE="$(printf 'x-admin-token: %s\n' "$JETON" | curl -sS -m 30 -o /tmp/campagne-$$.txt -w '%{http_code}' -X POST -H @- "$DM_URL/admin/catalog/$ID/general-campaign")"
  unset JETON
  case "$CODE" in
    303) echo "Campagne créée pour $slug (fiche $ID)." ;;
    400) echo "Refus du DM : $(cat /tmp/campagne-$$.txt)"
         echo "  « pas de version générale » : la fiche n'en a désigné aucune (le catalogue public affiche alors"
         echo "  la dernière publiée, par repli). La désigner dans l'admin, fiche du plug-in, puis rejouer." ;;
    *) echo "Réponse inattendue ($CODE) : $(head -c 300 /tmp/campagne-$$.txt)" >&2; rm -f /tmp/campagne-$$.txt; exit 1 ;;
  esac
  rm -f /tmp/campagne-$$.txt
done

if [ "$APPLIQUER" = 1 ]; then
  echo; echo "== État relu après"
  dans_api lire "${SLUGS[@]}"
  echo
  echo "Retour arrière des fiches : rejouer ce script avec les valeurs du fichier $ETAT_AVANT"
  echo "  (un identifiant vide se remet avec --extension-id <slug>=)."
  echo "Retour arrière d'une campagne : dans l'admin, onglet Déploiements de la fiche, « Arrêter »."
fi
