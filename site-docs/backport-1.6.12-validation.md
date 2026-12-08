# Validation du backport 1.6.12 — 8 décembre 2026

Les cinq lots ont été explicitement autorisés pour publication sur `main` de
`PCFiL/Omnibattery`, après les tests. La base exacte est
[1c02024f](https://github.com/PCFiL/Omnibattery/commit/1c02024fc8c5006c48f52b9c9ded402d8e783984)
(version 1.6.11). Une copie intacte de cette révision sert de référence aux
échecs préexistants. Les tests sont exécutés avant la création du commit.
Aucune installation Home Assistant ni batterie réelle n'est contactée.

## Sources et décisions de backport

L'upstream a publié la [2.0.0 finale](https://github.com/ffunes/Omnibattery/releases/tag/v2.0.0)
le 7 décembre. Ce travail conserve l'architecture du fork en 1.6 : la migration
16 → 22, les nouvelles plages SOC et les changements de priorité upstream ne
font pas partie de cette adaptation.

| Lot | Sources upstream | Adaptation retenue |
| --- | --- | --- |
| 1 — Recorder et métadonnées | [f65a5dc](https://github.com/ffunes/Omnibattery/commit/f65a5dc65bc3071f886ea164306d12aca4fd220d), [b376ff1](https://github.com/ffunes/Omnibattery/commit/b376ff14d24c8fb33bace0e802d0647799d09b2e), #990 | Exclusion des attributs volatils, maintien des états et des vraies statistiques. Adaptation spécifique aux diagnostics PD de chaque phase. |
| 2 — Puissance prédictive | [9de93f1](https://github.com/ffunes/Omnibattery/commit/9de93f1b34c220941381e72058e6eda08dbe09c4), [65c6253](https://github.com/ffunes/Omnibattery/commit/65c6253e95e067ba3a303870b5060a2b93371dc8), #984 | Le plan utilise la puissance configurée disponible pour les futurs créneaux, sans confondre réduction instantanée et capacité de la nuit. |
| 2 — Prévisions et réglages | [d39f19c](https://github.com/ffunes/Omnibattery/commit/d39f19c9d4bfce4057f029568c21f83142de2ac3), [30d241f](https://github.com/ffunes/Omnibattery/commit/30d241f5bc597a658a8742b18d85b1bf890c5ae7), #978 | Révision datée à 0,1 kWh, délai de 30 minutes, changement des plafonds invalidant le plan. Absence de couverture distincte d'une prévision nulle. |
| 3 — Limites de puissance | [7eb2f7a](https://github.com/ffunes/Omnibattery/commit/7eb2f7a9aa70952ceb70627cc97e4161d65aec1f), [64690fa](https://github.com/ffunes/Omnibattery/commit/64690fa97848d5bf2e5dfe1c1c7521638b237502), #1005 | Plafond de décharge dans les projections et adaptations des budgets optionnels au runtime indépendant L1/L2/L3. |
| 4 — Réserves et charge hebdomadaire | [106ecf6](https://github.com/ffunes/Omnibattery/commit/106ecf6d7928d18af9adf11adf99641a91402679), [4cf25c0](https://github.com/ffunes/Omnibattery/commit/4cf25c0e017889ca49569b758276112347ceeb6b), #1006 | Comportement comparé, pas de transplantation de la fin de maintien upstream dès le plein : le fork maintient jusqu'à l'heure de fin configurée. Correction supplémentaire du repli après erreur prédictive. |
| 5 — Notifications | [2241c1b](https://github.com/ffunes/Omnibattery/commit/2241c1b7ae4d34514f42d801832c928d6c09d89e), [ab539de](https://github.com/ffunes/Omnibattery/commit/ab539de6b225dd3438f714665afd095ae34a6cc2), #955 | Énergie du créneau et retrait des messages STARTED obsolètes, y compris les sorties anticipées du contrôleur. |
| 5 — Équipements exclus | [61c11a0](https://github.com/ffunes/Omnibattery/commit/61c11a08a9a33f5b5a1009e70c26d919442af917), [7367416](https://github.com/ffunes/Omnibattery/commit/7367416b4b7dd80b903eafd980ac3a69df8f2330), [b05a3f1](https://github.com/ffunes/Omnibattery/commit/b05a3f1399bc94a88244bfbf64cdbdc86a510a07), [f885adc](https://github.com/ffunes/Omnibattery/commit/f885adc95ac32321931dcabcb9eb73e3d2792e6b) | États entiers, sélecteurs effaçables, suppression individuelle et nettoyage limité aux entités devenues orphelines. |
| 5 — Zendure 2400 Pro | [80c1966](https://github.com/ffunes/Omnibattery/commit/80c1966f91806f840e0f6fe1a6fd3cb975dd1e78), #848 | Passage solaire au SOC minimum, avec mesures finies fraîches, marge de 20 W et protection contre le rebond SOC sur chaque phase. |

## Régulation, puissance et prévisions

Les contrôleurs PD de L1, L2 et L3 gardent leurs propres mesures, états et
consignes. Une réserve énergétique n'est pas déplacée vers une autre phase.
La projection de l'espace futur d'une batterie pleine sert au dimensionnement
des créneaux ; les quotas effectifs restent bornés par les besoins propres
aux phases et leurs limites physiques.

La capacité de planification est distincte de la capacité instantanée. Une
batterie limitée à 200 W en fin de charge peut être planifiée à sa puissance
configurée pour la nuit suivante. Les limitations de température, du pilote,
du SOC, des créneaux et des protections électriques continuent de s'appliquer
aux commandes réelles. Un plan reste une prévision, pas une garantie que la
batterie atteindra cette puissance.

Le plafond système optionnel était absent du chemin indépendant des phases.
Il est maintenant appliqué séparément à la charge et à la décharge, sans
compenser les flux de signes opposés. Les commandes engagées réservent leur
budget ; la capacité libre suit l'ordre de traitement des phases configurées.
Une diminution de plafond force une réduction avant la bande morte ou la
limitation de fréquence PD. Un ACK perdu ne prouve pas qu'une commande a été
refusée : les watts restent réservés jusqu'à des mesures fraîches après une
réduction acceptée et le délai de stabilisation. Les puissances commandées
et mesurées des batteries hors runtime sont observées, sans reprise de leur
contrôle. Un appareil autonome peut donc dépasser le budget par ses propres
commandes ; ce mécanisme ne le pilote pas.

Le nouveau seuil de 0,1 kWh est utilisé par le chemin partagé des modes
**Time Slot** et **Dynamic Pricing**. Les intervalles datés de la fin de la
journée et du lendemain sont comparés, y compris à 23 h et après minuit.
Les absences de données ne deviennent pas du soleil nul ; les périodes
explicitement nulles restent des données valides. Une nouvelle couverture
ou sa récupération réarme le calcul. Le délai de 30 minutes limite ces
recalculs ; les réévaluations périodiques et les anciens déclencheurs de
variations importantes propres aux phases sont conservés.

Un scénario exécuté à 23:00 vérifie une variation de 0,16 kWh à 23:01, une
nouvelle variation à 23:11 et la reprise à 23:31. La petite variation déclenche
bien le mode Time Slot ; le traitement de la charge continue pendant le
délai. Les dates, les créneaux HC et les changements d'heure sont couverts.

## Réserves et priorités conservées

Le planning hebdomadaire explicite conserve le début configuré et le maintien
à 100 % jusqu'à la fin, avec hystérésis propre à chaque batterie. Le scénario
du dimanche **22:30** au lundi **06:00** passe, y compris un plein anticipé,
une batterie pleine pendant que les autres chargent, la reprise après baisse
du SOC et l'arrêt exact à 06:00. Un plein récent ne supprime pas ce planning.

Les deux échecs connus de `test_predictive_dispatch_error.py` venaient d'une
relance par la mémoire de réserve juste après l'échec du planificateur.
Les réapprovisionnements de réserve sont maintenant suspendus tant que le
dernier dispatch prédictif échoue. La réserve conservée continue de limiter
la décharge et la récupération SOC reste autorisée selon ses règles. Les
scénarios sont exercés séparément sur L1, L2 et L3.

Tempo conserve sa préparation des jours rouges et la distinction HC/HP.
La pause VE interdit toujours toutes les consignes non nulles ; les prises
de contrôle manuelles gardent leurs droits. Les notifications s'ajustent
après le traitement de puissance, de sorte qu'un service de notification
indisponible ne puisse empêcher un arrêt de sécurité.

Le passage solaire au SOC minimum est propre au SolarFlow 2400 Pro. Il ne
s'applique pas aux MIX PRO 4000 et MIX AC+. Un rapport sans puissance solaire
annule la mesure mise en cache pour le 2400 Pro. La disparition du soleil
après rebond du SOC de 10 à 11 % arrête la consigne au lieu de vider les
cellules ; le test échouait avant l'adaptation du registre des blocages.

## Recorder et compatibilité HACS

Les attributs exclus restent visibles en direct. Les valeurs d'état, unités,
classes statistiques, compteurs d'énergie et identifiants sont conservés.
Les fenêtres de qualité PD et les compteurs d'incidents restent enregistrés
pour ne pas supprimer les indicateurs propres au fork. L'optimisation ne
purge aucun historique déjà stocké. Le joker de l'entité des batteries
actives peut être moins efficace sur d'anciennes versions HA.

`hacs.json` est inchangé ; le seul changement du manifeste est la version
**1.6.11 → 1.6.12**. Le domaine reste `omnibattery`, la configuration en
version **16**, et la dépendance `pymodbus>=3.8.0`. Aucun nouveau moteur 2.0,
NumPy ou Workday n'est ajouté. Les identifiants de notification et leurs
titres existants sont conservés pour les automatisations.

La suppression d'un équipement exclu ne retire que les entités reconnues
sans équipement correspondant et appartenant à cette entrée. La liste reste
indexée comme avant : les équipements suivants occupent les positions
libérées ; les automatisations liées à ces équipements doivent tenir compte
d'une suppression demandée dans les options.

Le minimum HA déclaré par HACS reste **2024.4.1**. La validation ci-dessous
utilise **2026.10.4** ; elle ne prétend pas avoir exécuté toutes les versions
intermédiaires ni un téléchargement HACS sur l'installation de l'utilisateur.

## Validation exécutée

Environnement : **Python 3.14.10**, **Home Assistant 2026.10.4**,
pytest **9.0.3**, `pytest-homeassistant-custom-component` **0.13.375**,
pymodbus **3.16.2**. Entrées/sorties des batteries simulées.

| Vérification | Résultat |
| --- | --- |
| Sélection CI `upstream-backports` | **848/848** |
| Sélection CI `nightly-charging` | **518/518** |
| Sélection CI `phase-transitions` | **189/189** |
| Sélection CI `ha-flows`, plugin HA actif | **23/23** |
| Sélection CI `historical-regressions` | **4/4** |
| Script de réserves SOC persistantes | **45/45** |
| Nouveaux cas ajoutés | **213**, dont 210 exécutés dans la suite unitaire et 3 avec le plugin HA |
| Suite complète de référence 1.6.11 | **3 847 réussis, 126 échecs, 4 erreurs, 28 ignorés** |
| Suite complète après backport | **4 062 réussis, 121 échecs, 4 erreurs, 31 ignorés** |

**Aucun nouvel échec ni nouvelle erreur** par comparaison des identifiants
avec la base exacte. Les 3 nouveaux tests ignorés dans la suite unitaire
sont les tests Recorder de véritables entités HA ; ils passent dans
`ha-flows`. Quatre anciens tests ont été renommés pour refléter les nouvelles
règles de puissance configurée et l'abandon du quota quotidien de recalcul.
Leurs scénarios restent présents, avec les assertions adaptées.

Les deux échecs fonctionnels de repli après erreur prédictive sont résolus.
Trois autres anciens échecs sont corrigés en simulant correctement
l'écriture d'état des entités numériques détachées dans leurs fixtures HA,
sans assouplissement du code de production. Les 121 échecs et 4 erreurs
restants reproduisent la référence ; la suite générale n'est donc pas
entièrement verte. Les quatre erreurs restent dans
`test_configured_sensor_missing.py`.

La relecture indépendante du budget système a révélé trois cas supplémentaires,
corrigés avant publication : consigne finale plus faible que la proposition,
mesure AC périmée d'une batterie hors runtime, et restitution de commande après
mode manuel global. Les **38 cas de budget** passent, dont **4** utilisant le
véritable contrôleur et le véritable limiteur de phase avec transport simulé.
Le contrôleur transmet la consigne finale acceptée au runtime ; un simple
réveil ou un ACK perdu ne constitue pas un reçu de cette consigne. Les doubles
de transport des tests de passthrough ont été adaptés à ce même contrat.
Une reprise après manuel/VE rétablit le zéro et attend les mesures nécessaires.

Les sélections se recouvrent ; leurs nombres ne s'additionnent pas.
Les tests HA de registre et de Recorder sont exécutés avec le plugin HA actif,
séparément de la suite unitaire. Les nouvelles sélections sont intégrées au
workflow `Tests` du dépôt.

Les preuves sur la base exacte incluent **52 échecs parmi les 71 nouveaux
cas de planification/prévisions**, et **20 échecs parmi 28 cas Recorder,
notification et réserve**. Tous ces cas passent après correction. Les cas
qui réussissaient déjà sont des contrôles de conservation du comportement.

La compilation Python, les JSON, le diff, les chemins de tests CI, le domaine,
le schéma et les dépendances ont été vérifiés. Les résultats portent sur
le code et des échanges simulés, sans validation électrotechnique sur matériel.
