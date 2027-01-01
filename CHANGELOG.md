# Changelog

Ce journal dit ce qui change pour les personnes qui utilisent ou exploitent le service, version par
version, la plus récente en tête. Il est servi tel quel par le service lui-même, sans authentification :
il ne porte ni détail d'infrastructure ni détail technique fin (ceux-là vivent dans les commits et la
documentation). Historique reconstitué le 2026-09-28 depuis les commits, puis reformulé ; les versions
suivantes seront tenues par release-please. Titres au format `## [X.Y.Z] - date`.

## [0.14.1](https://github.com/IA-Generative/device-management/compare/v0.14.0...v0.14.1) (2027-01-01)


### Corrections

* **catalogue:** un .xpi de navigateur s'installe au lieu de se télécharger ([#321](https://github.com/IA-Generative/device-management/issues/321)) ([680509a](https://github.com/IA-Generative/device-management/commit/680509ab9b3b7d390f69dbad3eb74ef5889e7ad0))

## [0.14.0](https://github.com/IA-Generative/device-management/compare/v0.13.1...v0.14.0) (2026-12-13)


### Nouveautés

* **aiguillage:** page « extension absente » servie par le DM, avec l'accusé de l'extension et le suivi des échecs ([#275](https://github.com/IA-Generative/device-management/issues/275)) ([7dce146](https://github.com/IA-Generative/device-management/commit/7dce14645367994cd32128c22c3507259d532d2b))
* **catalogue:** .crx et .xpi d'une extension navigateur sous un même numéro ([221113c](https://github.com/IA-Generative/device-management/commit/221113ce1cf713ea36ff13cebb9f87c30dd85518))
* **catalogue:** .crx et .xpi d'une extension navigateur sous un même numéro ([#212](https://github.com/IA-Generative/device-management/issues/212)) ([3869c76](https://github.com/IA-Generative/device-management/commit/3869c7651d663bcb10ea07646da4e4a904060a4c))
* **cohortes:** une cohorte désigne des personnes, par leur adresse ([c3165a0](https://github.com/IA-Generative/device-management/commit/c3165a0d72928e987a35bd21ad942a7b351c38ea))


### Corrections

* **admin:** list ignored members first on the cohort page ([87aa77e](https://github.com/IA-Generative/device-management/commit/87aa77e5ce1452544ff76f794d51729c94e55b52))
* **admin:** show every ignored member of a cohort, outside the window ([36c71f2](https://github.com/IA-Generative/device-management/commit/36c71f20dd09dc9faab46813696d2596e13b71c0))
* **aiguillage:** accusé sans repère accepté ; la page dit que l'extension n'est pas encore installée dans ce navigateur ([#276](https://github.com/IA-Generative/device-management/issues/276)) ([7dce146](https://github.com/IA-Generative/device-management/commit/7dce14645367994cd32128c22c3507259d532d2b))
* **catalogue:** cible d'une variante navigateur sans égard à la casse ([0b310cc](https://github.com/IA-Generative/device-management/commit/0b310cc53d163a73bb93c088b692c65a5e7ac65c))
* **catalogue:** cible d'une variante navigateur sans égard à la casse ([df3374a](https://github.com/IA-Generative/device-management/commit/df3374a3d430e14d85e1b24740c84aac2624bc46))
* **catalogue:** cible manquante signalée à l'étape 2, déduite du nom du paquet ([d90b0c2](https://github.com/IA-Generative/device-management/commit/d90b0c2964df040c6edf49cf590e107a6c063e68))
* **catalogue:** cible manquante signalée à l'étape 2, déduite du nom du paquet ([693b888](https://github.com/IA-Generative/device-management/commit/693b888edf0ef1a5344d63d97700541b2f8585b0))
* **catalogue:** client Keycloak d'un paquet gardé à l'import ([#267](https://github.com/IA-Generative/device-management/issues/267)) ([7dce146](https://github.com/IA-Generative/device-management/commit/7dce14645367994cd32128c22c3507259d532d2b))
* **catalogue:** identifiants Chrome et Firefox d'une extension repris du paquet ([439eaef](https://github.com/IA-Generative/device-management/commit/439eaef3b7a905228a6f9bc7be37af30dc390687))
* **catalogue:** identifiants Chrome et Firefox d'une extension repris du paquet ([950fe20](https://github.com/IA-Generative/device-management/commit/950fe204e994fde1af7eb360eea4672727715517))
* **catalogue:** un .crx demandé ne sert plus le .xpi ([#269](https://github.com/IA-Generative/device-management/issues/269)) ([7dce146](https://github.com/IA-Generative/device-management/commit/7dce14645367994cd32128c22c3507259d532d2b))
* **catalogue:** update.xml LibreOffice sans 404 quand il n'y a rien à annoncer ([#274](https://github.com/IA-Generative/device-management/issues/274)) ([7dce146](https://github.com/IA-Generative/device-management/commit/7dce14645367994cd32128c22c3507259d532d2b))
* **paquets:** un paquet signé est stocké et servi octet pour octet ([#266](https://github.com/IA-Generative/device-management/issues/266)) ([7dce146](https://github.com/IA-Generative/device-management/commit/7dce14645367994cd32128c22c3507259d532d2b))

## [0.13.1](https://github.com/IA-Generative/device-management/compare/v0.13.0...v0.13.1) (2026-12-06)


### Corrections

* **parc:** gestes LibreOffice comptés par leur plugin.action, table Matisse ([8063c96](https://github.com/IA-Generative/device-management/commit/8063c96edccf5d10e62e8449d195300739e02468))
* **parc:** gestes LibreOffice comptés par leur plugin.action, table Matisse ([abe387f](https://github.com/IA-Generative/device-management/commit/abe387fc4b8d6775ac8d04b9139f36f85125e814)), closes [#201](https://github.com/IA-Generative/device-management/issues/201)

## [0.13.0](https://github.com/IA-Generative/device-management/compare/v0.12.0...v0.13.0) (2026-12-05)


### Nouveautés

* **catalogue:** paquet LibreOffice servi sous le nom et l'identifiant de l'objet ([ac756e6](https://github.com/IA-Generative/device-management/commit/ac756e648d92df2a800b7914438657b8db312f34))


### Corrections

* **catalogue:** nom et logo d'un objet modifiables après sa création ([55e052d](https://github.com/IA-Generative/device-management/commit/55e052d93e8c81f10704fba02f416679f7dea17c))
* **cohortes:** trace d'un repli de /config écrite une fois par minute, aide de cohorte exacte ([b3eb3f9](https://github.com/IA-Generative/device-management/commit/b3eb3f9f8e7c997dbbb8182474462cb8785a2fe6))
* **cohortes:** une cohorte mal configurée ne prive plus le parc de ses mises à jour ([fb9ca2f](https://github.com/IA-Generative/device-management/commit/fb9ca2fa3cac0edf067cbb892e9838ebf26d8521))
* **debug:** secrets du relais signalés et modifiables, variables de déploiement ([7f7aa78](https://github.com/IA-Generative/device-management/commit/7f7aa78fb128ec1862735c0fe6c742b0f9a2c86d))
* **tools:** code upstream_error pour une erreur d'outil amont, blocked réservé aux refus ([587b524](https://github.com/IA-Generative/device-management/commit/587b52490a44e924561006eabc82f209039fbd88))

## [0.12.0](https://github.com/IA-Generative/device-management/compare/v0.11.0...v0.12.0) (2026-12-05)


### Nouveautés

* **parc:** export optionnel du plugin eloignement, postes masqués sous un seuil ([da0adac](https://github.com/IA-Generative/device-management/commit/da0adac1a1818ef11d7ac582f1baef15887d573d))
* **parc:** export optionnel du plugin eloignement, postes masqués sous un seuil ([4e4c744](https://github.com/IA-Generative/device-management/commit/4e4c744fc8074ed0c0257ea350016f903facaf71))


### Corrections

* **artefacts:** le plugin entre dans la clé d'unicité d'un artefact ([871ad82](https://github.com/IA-Generative/device-management/commit/871ad827f6601e4ee099c580defafb87ca17ae12))
* **artefacts:** le plugin entre dans la clé d'unicité d'un artefact ([9cb9643](https://github.com/IA-Generative/device-management/commit/9cb9643c22a99a02b6384ef59bbe2a0d7199fa19)), closes [#62](https://github.com/IA-Generative/device-management/issues/62)

## [0.11.0](https://github.com/IA-Generative/device-management/compare/v0.10.2...v0.11.0) (2026-11-29)


### Nouveautés

* **api:** clés d'API personnelles pour appeler l'API du DM ([#158](https://github.com/IA-Generative/device-management/issues/158)) ([c21ce67](https://github.com/IA-Generative/device-management/commit/c21ce67a4b3596c987cb4503c5e12ee4f4a66627))
* **campagnes:** demander le redémarrage du logiciel après l'installation (restart_required) ([#151](https://github.com/IA-Generative/device-management/issues/151)) ([22f560f](https://github.com/IA-Generative/device-management/commit/22f560f378533b29d454be1345bb232995b36645))
* **campagnes:** un plugin sert un binaire par plage de versions de l'hôte ([#170](https://github.com/IA-Generative/device-management/issues/170)) ([bdadf39](https://github.com/IA-Generative/device-management/commit/bdadf39f3d9ea68dd4eab8f3592c2190eafa7c45))
* **catalogue:** inviter à un essai, annoncer la candidate en « Préversion » ([#150](https://github.com/IA-Generative/device-management/issues/150)) ([e89972c](https://github.com/IA-Generative/device-management/commit/e89972c3dca85960376348d6cb5f52143970b95a))
* **catalogue:** la fiche liste les binaires d'une version avec leur plage d'hôte ([#171](https://github.com/IA-Generative/device-management/issues/171)) ([7277d73](https://github.com/IA-Generative/device-management/commit/7277d73513a14cbc8586195d95f2c631d1c74d60))
* **catalogue:** lire les releases GitHub d'un plugin et les importer par l'assistant ([#155](https://github.com/IA-Generative/device-management/issues/155)) ([fb7c68e](https://github.com/IA-Generative/device-management/commit/fb7c68e26763252022a000152350f2ceef3b6b9f))
* **config:** clés de config.json imposées par le déploiement via les values du chart (DM_CONFIG_OVERRIDES) ([#129](https://github.com/IA-Generative/device-management/issues/129)) ([84cfc48](https://github.com/IA-Generative/device-management/commit/84cfc481b217465f60e24fbbbd33b10adcfcaa5f))
* **libreoffice:** une pré-version s'annonce en chiffres dans le flux natif et s'importe ainsi ([#156](https://github.com/IA-Generative/device-management/issues/156)) ([a2a1f15](https://github.com/IA-Generative/device-management/commit/a2a1f1570992e43528faee78f28151d48fb1339f))
* **outils:** protocole passthrough du relais, pour la fonctionnalité Éloignement ([#163](https://github.com/IA-Generative/device-management/issues/163)) ([5f3caab](https://github.com/IA-Generative/device-management/commit/5f3caabae46d0fc3e48f3abe6eba00e39b663cea))
* **paquets:** chaîne de confiance — origine vérifiée, paquet adapté puis signé par le DM ([#149](https://github.com/IA-Generative/device-management/issues/149)) ([cfca751](https://github.com/IA-Generative/device-management/commit/cfca751927f1068d8b0c23a13457b0254092cd9d))
* **paquets:** lever l'exigence de signature d'origine à l'envoi pour un plugin qui ne signe pas encore ([#157](https://github.com/IA-Generative/device-management/issues/157)) ([bf3c30b](https://github.com/IA-Generative/device-management/commit/bf3c30b480ac831449332612b4bbced450be0a9a))
* **tools:** relais d'outils /tools/v1 vers les services MirAI (REST et MCP), identité de la personne ([#123](https://github.com/IA-Generative/device-management/issues/123)) ([c3e6809](https://github.com/IA-Generative/device-management/commit/c3e680940895e5878b06300c3894ec8e538f914b))
* **word:** servir le complément Word sous /addins/word/ ([#164](https://github.com/IA-Generative/device-management/issues/164)) ([e4d0ca6](https://github.com/IA-Generative/device-management/commit/e4d0ca6d0a51227be0e68dc09855b6786f4ba827))
* **word:** télécharger le complément Word depuis le catalogue, avec la marche à suivre ([#165](https://github.com/IA-Generative/device-management/issues/165)) ([067d977](https://github.com/IA-Generative/device-management/commit/067d9778b13827fd20531eee29a7add11c5b4336))


### Corrections

* **admin:** suivre la redirection après un envoi, enregistrer le gabarit du paquet ([#136](https://github.com/IA-Generative/device-management/issues/136)) ([b11d5bb](https://github.com/IA-Generative/device-management/commit/b11d5bbbfe796024fea431e788d548385971fa9f))
* **artefacts:** un artefact appartient à son plugin, plus à tout son type ([#167](https://github.com/IA-Generative/device-management/issues/167)) ([467e5d2](https://github.com/IA-Generative/device-management/commit/467e5d2e7e05f479ce56cc4f97fc9284cf20180f))
* **catalogue:** le DM connaît le plugin Thunderbird 31 « pablo » ([#166](https://github.com/IA-Generative/device-management/issues/166)) ([39e0ae6](https://github.com/IA-Generative/device-management/commit/39e0ae6996d8a2742dc266b7d2ca55cb680822c0))
* **chart:** adresse interne du composant d'administration posée par le chart ([#148](https://github.com/IA-Generative/device-management/issues/148)) ([0c85a85](https://github.com/IA-Generative/device-management/commit/0c85a859c9451988e2c1ffe13ad840ca5d03c0a6))
* **chart:** une seule déclaration de DATABASE_ADMIN_URL par conteneur ([#144](https://github.com/IA-Generative/device-management/issues/144)) ([e0b5062](https://github.com/IA-Generative/device-management/commit/e0b5062aaf68913ea9b67d01d876b1c027cc9d7d))
* **config:** l'adresse vérifiée à l'enrôlement prime sur l'en-tête X-User-Email ([#140](https://github.com/IA-Generative/device-management/issues/140)) ([7bcb6b3](https://github.com/IA-Generative/device-management/commit/7bcb6b318a5a45f12e9615330e7a665ebbc69b1b))
* **config:** les repères de télémétrie d'un gabarit restent résolus ([#159](https://github.com/IA-Generative/device-management/issues/159)) ([5d672f3](https://github.com/IA-Generative/device-management/commit/5d672f37faa8485abe8b5c899f7bdd219c604145))
* **deploiement:** guider l'envoi d'une version, pré-versions ordonnées, menu Campagnes ([#134](https://github.com/IA-Generative/device-management/issues/134)) ([e94bc67](https://github.com/IA-Generative/device-management/commit/e94bc6709f06b19bd759622cd2889287dd740cb6))
* **paquets:** un paquet servi par un DM ramène ses postes vers ce DM ([#135](https://github.com/IA-Generative/device-management/issues/135)) ([f9ca209](https://github.com/IA-Generative/device-management/commit/f9ca2092da0ea45caa6066605f7d43f7e1e49094))
* **tools:** une redirection de l'amont (302 vers /login) devient unavailable, jamais un 200 ([#126](https://github.com/IA-Generative/device-management/issues/126)) ([226fbde](https://github.com/IA-Generative/device-management/commit/226fbdee15b29810a1ab5fcdc8aaa287c60398f9))

## [0.10.2](https://github.com/IA-Generative/device-management/compare/v0.10.1...v0.10.2) (2026-11-11)


### Corrections

* **parc:** l'export ne tourne que dans le worker, « Exporter maintenant » délègue, jamais d'envoi sans secret ([#109](https://github.com/IA-Generative/device-management/issues/109)) ([f797c1f](https://github.com/IA-Generative/device-management/commit/f797c1f279dd4c64cd907350fc13209cc3a33c29))

## [0.10.1](https://github.com/IA-Generative/device-management/compare/v0.10.0...v0.10.1) (2026-11-08)


### Corrections

* **ops:** relais nginx « non déployé » et sonde de la chaîne du relais par le proxy de sortie ([#97](https://github.com/IA-Generative/device-management/issues/97)) ([9a70bc5](https://github.com/IA-Generative/device-management/commit/9a70bc5fb85aef5a6e0d4d4791dd895aec42efdf))

## [0.10.0](https://github.com/IA-Generative/device-management/compare/v0.9.23...v0.10.0) (2026-11-08)


### Nouveautés

* **config:** liens distribués aux applications (clé `links`) — portail de recherche et communauté bêta ([#84](https://github.com/IA-Generative/device-management/issues/84)) ([8ed937b](https://github.com/IA-Generative/device-management/commit/8ed937b2b75062a29f22ecd6af82221a947eb1ae))

## [0.9.23](https://github.com/IA-Generative/device-management/compare/v0.9.22...v0.9.23) (2026-11-04)


### Corrections

* **db:** /config et /catalog ne tombent plus en erreur après quelques requêtes sans poste ([d7cd918](https://github.com/IA-Generative/device-management/commit/d7cd91802b55cc75186871d264720d8003a03511))
* **helm:** ordre de synchronisation Argo CD — prérequis, puis migration, puis pods ([8f305e7](https://github.com/IA-Generative/device-management/commit/8f305e7f9f26eb39996b72fd07a4bdf638537421))
* **helm:** stratégie Recreate sans le bloc rollingUpdate des valeurs par défaut (api, admin, worker) ([268dd89](https://github.com/IA-Generative/device-management/commit/268dd89b4482f2abf2114a486a995acdec70e46c))
* **migrations:** la mise à jour du schéma fonctionne de nouveau sur une base neuve ([8da9b97](https://github.com/IA-Generative/device-management/commit/8da9b97751e69418c6e237100e74d04c6710a645))

## [0.9.22] - 2026-11-01

### Nouveautés

* Le service peut indiquer aux extensions quels sites web ont le droit de dialoguer avec elles sur le
  poste, par exemple le portail de recherche. Tant qu'il n'indique rien, l'extension garde son propre
  réglage.

## [0.9.21] - 2026-11-01

### Nouveautés

* Le service sait désormais **reclasser les résultats d'une recherche** par pertinence : la recherche
  dans les documents du poste remonte d'abord les passages qui répondent le mieux à la question.
  Une extension n'y a accès qu'une fois connectée.
* Le service annonce sa **version** et le **journal de ses changements** (ce document), consultables par tous.

## [0.9.20] - 2026-09-26

La 0.9.19 a été publiée depuis une branche de release ; ses changements sont repris ici.

### Nouveautés

* Chaque extension a désormais une **version générale** : celle que reçoivent tous les postes qui ne sont pas dans une expérimentation. L'administrateur la choisit dans la fiche de l'extension.
* LibreOffice peut vérifier lui-même s'il existe une mise à jour d'une extension, par son mécanisme natif ; le catalogue lui répond.
* Les **communications** (annonces, alertes, sondages) parviennent aux extensions installées, qui peuvent en accuser réception. Elles se ciblent par cohorte et par version.
* La fiche d'une extension permet de renseigner son identifiant d'extension LibreOffice.

### Corrections

* Le mécanisme de mise à jour natif de LibreOffice n'annonce qu'une version réellement disponible, et le fait de façon plus sûre.
* Un accusé de réception n'est plus accepté sur une communication encore en brouillon.
* Le suivi d'une campagne compte correctement un poste qui a différé sa mise à jour : il n'est plus compté en échec.
* Diverses corrections issues de la revue de qualité.

### Pour les développeurs d'extensions

* La documentation décrit la version générale, la vérification de mise à jour par LibreOffice, le contrat des communications et le comportement en cas d'accès refusé.

### Sous le capot

* Un seul composant lit les numéros de version dans tout le service. Fiabilisation interne, tests supplémentaires.

## [0.9.18] - 2026-09-06

### Nouveautés

* À l'import d'une extension, sa version et son type se lisent d'abord dans son manifeste.

### Corrections

* Le service déclare lui-même sa version : l'écran d'administration n'affiche plus une valeur tenue à la main qui pouvait rester en retard.
* Un binaire d'extension servi depuis le cache est vérifié avant envoi : un fichier altéré n'est plus distribué.
* La session d'administration ne conserve plus qu'une référence légère ; un appel expiré ne crée plus de cookies inutiles.
* L'origine de la version détectée est correctement indiquée à l'import.
* La création automatique de la base et de ses rôles au démarrage devient optionnelle, à activer explicitement.
* Un message de télémétrie impossible à traiter est mis de côté sans arrêter le traitement des autres.
* Les mesures de télémétrie typées sont enregistrées avec leur type.
* L'export du parc retrouve une extension par son nom d'export comme par son identifiant, et signale une absence.

### Sous le capot

* Corrections de qualité de code ; tests supplémentaires sur la distribution des binaires et la sonde de concordance du parc.

## [0.9.17] - 2026-09-04

### Nouveautés

* Le service exporte périodiquement des agrégats d'usage du parc (nombre de postes, interactions) vers le tableau de bord de la bêta, avec un export manuel depuis l'écran d'administration.

### Corrections

* L'activité des appareils s'affiche de nouveau dans l'administration.

### Sous le capot

* Le contrat d'export du parc est verrouillé par des tests.

## [0.9.16] - 2026-08-30

### Nouveautés

* Le tableau de bord indique combien de versions différentes circulent réellement sur le parc.
* Le catalogue explique la cohabitation entre la version générale et les branches d'expérimentation : quelle version l'emporte, et pour qui.

### Corrections

* Une version marquée expérimentale n'apparaît plus comme la dernière version par erreur de tri.
* Un message de télémétrie impossible à traiter est mis de côté sans arrêter le traitement des autres.
* Diverses corrections issues de la revue de qualité.

### Sous le capot

* Documentation développeur référencée depuis l'accueil ; un test vérifie que l'API et les pages disent la même chose.

## [0.9.15] - 2026-07-26

### Corrections

* L'adresse d'une branche d'expérimentation est figée à la création ; la saisie assistée est unifiée.
* Corrections issues du second contrôle de qualité.

### Sous le capot

* La construction de l'image dans le cluster est fiabilisée et change d'outil.
* Tests étendus à la cohabitation de plusieurs branches d'expérimentation.

## [0.9.14] - 2026-07-25

### Nouveautés

* **Branches d'expérimentation** : plusieurs versions d'une extension peuvent coexister, chacune destinée à une cohorte de postes.
* Le service est prêt pour un hébergement infonuagique : stockage des fichiers en objet, observabilité, arrêt propre, et un paquet de déploiement documenté.
* L'image tourne sans privilèges et embarque ses migrations de base.

### Corrections

* Une campagne de mise à jour ne s'applique qu'à l'extension du poste qui la demande.
* La configuration livrée à un poste est choisie de façon déterministe, même en présence de doublons.
* Un refus d'accès à l'administration ne révèle plus quel groupe est requis.
* Le déploiement démarre correctement sur les plateformes qui exigent un utilisateur non privilégié.

## [0.9.12] - 2026-07-14

### Nouveautés

* Le tableau de bord montre l'historique du trafic vers le modèle de langage, et affiche la version du service avec une alerte quand plusieurs versions tournent en même temps.

## [0.9.11] - 2026-07-14

### Nouveautés

* Un drapeau de fonctionnalité peut être laissé au choix du poste, forcé activé ou forcé désactivé.

## [0.9.10] - 2026-07-14

### Corrections

* La suppression d'une extension entraîne celle de ses installations ; les drapeaux sont réconciliés sur tous les chemins d'import.

## [0.9.9] - 2026-07-14

### Corrections

* Le catalogue des drapeaux est réconcilié quel que soit le chemin d'import ; l'adresse de télémétrie remise aux postes est correcte derrière un préfixe d'URL.

### Sous le capot

* Décisions d'architecture documentées : frontière du service, choix du modèle de vectorisation, mode opératoire des drapeaux.

## [0.9.8] - 2026-07-14

### Corrections

* Le journal d'audit résout correctement une extension désignée par son numéro, et gère l'entrée « toutes les extensions ».

## [0.9.7] - 2026-07-14

### Nouveautés

* Le journal d'audit mémorise durablement l'extension concernée par chaque action.

## [0.9.6] - 2026-07-14

### Nouveautés

* Le journal d'audit gagne une colonne « Extension » avec un filtre à saisie assistée.

## [0.9.5] - 2026-07-14

### Nouveautés

* Journal d'audit plus dense : filtres instantanés avec saisie assistée, période, recherche dans les détails, défilement continu.

## [0.9.4] - 2026-07-14

### Nouveautés

* Tableau de bord : courbes par extension avec légende, tuiles cohérentes (appareils et interactions), bascule Appareils / Utilisateurs sur l'adoption.

### Corrections

* Chaque poste a une identité stable dans la télémétrie : plus de faux appareils.
* Une installation n'est enregistrée qu'avec sa version : plus d'installation fantôme.

## [0.9.3] - 2026-07-14

### Corrections

* Les installations sont enfin enregistrées ; un drapeau se crée pour une extension et une version données ; la page d'un drapeau fonctionne de nouveau.

## [0.9.2] - 2026-07-13

Première version suivie par ce journal.

### Nouveautés

* Les extensions obtiennent leur configuration auprès du service et peuvent la voir évoluer sans redémarrer : écran de configuration en direct (édition, comparaison, retour arrière), santé de chaque instance, secrets chiffrés.
* Drapeaux de fonctionnalité résolus côté service, par extension et par cohorte.
* Relais vers le modèle de langage compatible avec l'interface OpenAI, y compris la vectorisation de texte, avec journalisation des erreurs par les extensions.
* Les pages d'accueil et d'administration se rejoignent depuis la racine du service.
* Les journaux ne sont plus saturés par les sondes de santé et le rafraîchissement de l'administration.

### Corrections

* La connexion des extensions par le relais et la déconnexion de l'administration fonctionnent dans toutes les configurations de déploiement.
* Les adresses remises aux postes respectent le préfixe d'URL du déploiement.
* L'image tourne sans privilèges ; la base est protégée contre deux démarrages simultanés.

### Sous le capot

* Décisions d'architecture documentées : réversibilité du fournisseur de modèle, frontières du service. Guide opérateur du relais et harnais de développement local.
* Qualité du code : analyse de sécurité unifiée, corrections de style, tests bout en bout des drapeaux.
