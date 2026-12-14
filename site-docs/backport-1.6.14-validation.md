# Validation du backport 1.6.14 — 14 décembre 2026

Les quatre lots ont été explicitement autorisés pour publication sur `main`
de `PCFiL/Omnibattery`, sous réserve de tests concluants. L'analyse et les tests
partent de la révision exacte
[`5750360e`, version 1.6.13](https://github.com/PCFiL/Omnibattery/commit/5750360ee9800315ebd5bb44877dd937131fc737).
Le code officiel examiné est
[`eefe4ed2`, version 2.0.1](https://github.com/ffunes/Omnibattery/commit/eefe4ed2e8dfc89e999b6110afbf7a0823432006).
Ces deux branches n'avaient pas changé depuis le rapport initial du 14 décembre.

## Sources et adaptations

| Lot | Sources officielles | Adaptation retenue |
| --- | --- | --- |
| 1 — Concurrence lecture/commande | [d3a72f5, #1030](https://github.com/ffunes/Omnibattery/commit/d3a72f52d0006b2f8cceccdc61d3172ee57fe96c) | Compteurs d'écriture par clé et par coordinateur ; suppression des lectures devenues obsolètes et de leurs horodatages. |
| 2 — Réserves SOC | [0b5c072](https://github.com/ffunes/Omnibattery/commit/0b5c072f3405828f936bdb88269abe5d8ff7e4c2), [12d2604](https://github.com/ffunes/Omnibattery/commit/12d2604cdcd32e442485a75e8c5cdd22fadc97c2), #1030 | Arrêt réitéré sur décharge mesurée et interdiction de décharge de conservation ; adaptation au contrôleur global et à chaque canal PD indépendant. |
| 3 — Charge prédictive et contrôle manuel | [5a22c30, #1031](https://github.com/ffunes/Omnibattery/commit/5a22c3009e0110c9999c454a1249cbfcb8a62b22) | Distinction entre batteries volontairement hors pilotage et données réellement manquantes. |
| 4 — Rendement | [9955f2c, #1020](https://github.com/ffunes/Omnibattery/commit/9955f2c294b9c9e8c1ef2c2b50ebc25e5c93754a) | Au moins 1 kWh et un rapport physiquement possible avant d'utiliser une conversion AC/DC. |
| 4 — Compteurs journaliers | [f950f3a, #621](https://github.com/ffunes/Omnibattery/commit/f950f3a20c21adcfcfc77033df48580e83fbb679) | Saut supérieur à deux fois la capacité traité comme un changement de référence, en conservant le cumul du jour. |

Les nouveaux moteurs et migrations de la branche officielle 2.x ne font pas
partie de ces backports. Les pilotes de nouvelles marques et les nouvelles
règles officielles de pause VE ou de fin de charge hebdomadaire ne sont pas
intégrés dans cette révision.

## 1. Ordre des lectures et des commandes

Une lecture de télémétrie libère le verrou entre ses groupes. Une commande
peut donc réussir avant que la lecture complète ne fusionne ses résultats.
Le correctif conserve l'écho de cette commande lorsqu'une valeur a été lue
avant elle. Une lecture effectuée après la commande conserve la priorité.
Les compteurs sont propres à chaque coordinateur : aucune phase ne partage
l'ordre d'écriture d'une autre batterie.

Le fork possède aussi des horodatages par clé, utilisés pour reconnaître des
mesures issues du même relevé. Une adaptation supplémentaire retire les
horodatages des valeurs écrasées par un écho de commande, ainsi que ceux des
lectures abandonnées. Un acquittement ne devient donc pas une mesure de
puissance AC réellement livrée. Les échecs de commande, les confirmations
manquantes et les exceptions du pilote conservent les règles précédentes.
Une absence initiale de télémétrie (`None` ou dictionnaire vide) reste une
absence de données : un écho partiel de commande ne rend pas à lui seul la
batterie éligible au calcul prédictif.

## 2. Protection des réserves avec trois PD indépendantes

Le chemin global reçoit le blocage de décharge dès le premier cycle et la
répétition de l'arrêt lorsque la télémétrie montre encore une décharge. Les
batteries possédées par les canaux indépendants ne déclenchent pas un arrêt
collectif à partir de cette télémétrie.

Lorsque la protection de capacité est activée, le runtime indépendant examine
le SOC de **chaque batterie**. Une réserve sur L1 ne peut pas bloquer la charge
ou la décharge normale de L2 et L3. La borne de décharge est appliquée avant
la bande morte et la temporisation de commandes. La charge solaire reste
autorisée et l'erreur locale continue d'être suivie pendant le maintien.
Une consigne nulle déjà acceptée ne prouve pas l'arrêt physique : si la
décharge mesurée persiste, l'arrêt est réitéré avec la temporisation de
sécurité existante.

La réserve ne doit pas provoquer un dépassement réseau en arrêtant une
décharge protectrice. Le calcul tient compte de l'import local et de la
décharge déjà en cours, du plafond contractuel par phase et des limites de
courant existantes. L'autorisation est bornée au besoin protecteur de la phase.
Une mesure AC trop ancienne ou antérieure au dernier ordre ne peut pas
autoriser une nouvelle décharge sous réserve. Elle peut encore justifier
la répétition d'un arrêt lorsque le matériel n'a pas confirmé son repos,
si la marge électrique le permet. Si cet arrêt risque de dépasser un plafond,
le diagnostic `capacity_reserve_waiting_ac_feedback` signale l'attente d'une
mesure AC fraîche ; aucune nouvelle commande n'est alors envoyée par ce garde.
Les blocages absolus et la perte du compteur restent prioritaires.

Exemple testé sur les trois phases : après un acquittement à zéro, une ancienne
mesure de décharge de −2 000 W avec un import de phase de 9 000 W provoque cette
attente. Une nouvelle mesure à zéro maintient la réserve ; une nouvelle mesure
à −2 000 W permet de réduire directement la décharge à −1 050 W, en gardant
50 W de marge sous le plafond de 10 kW.

Le plafond global optionnel reste distinct et n'est pas divisé par trois.
Une décharge déjà nécessaire à ce plafond global est conservée à hauteur du
besoin ; un pic sur une autre phase ne devient pas une nouvelle erreur PD
locale. Les réductions de décharge réservent leur hausse d'import pour les
phases traitées ensuite.

L'état global `conserving` ou `charging` n'est plus assimilé à lui seul à une
urgence électrique par la réserve prédictive. Les vérifications numériques
de la phase, du courant et de la marge globale restent actives ; les vrais
états d'écrêtage et les urgences conservent leurs exceptions existantes.

Les blocages de décharge, la propriété manuelle, les créneaux manuels, le
secours et la pause VE conservent leurs priorités. Le correctif ne peut pas
autoriser une nouvelle commande non nulle pendant la pause VE.

## 3. Données prédictives et propriété manuelle

L'évaluation utilise la même notion de propriété que le filtre existant de
ses batteries. Si toutes sont volontairement en manuel ou en calibration,
elle renvoie `no_controllable_battery` sans erreur répétée. Une flotte vide
ou une batterie automatique sans données continue à produire l'erreur
`No battery data available`. Dans une flotte mixte, les besoins de la
batterie automatique restent calculés normalement.

## 4. Statistiques et persistance

Le rendement obtenu en intégrant les puissances AC/DC attend une mesure
suffisante : au moins 1 kWh à la sortie de la conversion utilisée, avec une
énergie de sortie inférieure ou égale à l'énergie d'entrée. Une conversion
non fiable n'est pas utilisée. L'estimation d'affichage à partir de l'autre
conversion fiable reste possible ; l'arbitrage exige toujours ses deux
conversions fiables. Les valeurs non finies sont rejetées.

Pour les compteurs quotidiens dérivés d'un total, un saut **strictement
supérieur à deux fois la capacité de la batterie** est ignoré dans le cumul.
La nouvelle valeur devient la référence des incréments suivants. Le cumul
du jour, la nouvelle référence, les changements de jour, les remises à zéro
et la séparation de l'énergie de secours restent conservés après restauration.
Sans capacité valide, l'accumulation précédente reste utilisée. Une lecture
totale non finie ne remplace pas une référence valide.

**Limite de l'heuristique officielle :** elle ne reconnaît pas l'identité du
compteur source. Une accumulation réelle de plus de deux cycles pendant une
interruption de Home Assistant au cours de la même journée est donc également
ignorée. Le correctif empêche les nouveaux pics correspondants ; il ne réécrit
pas les statistiques historiques enregistrées.

## Contraintes conservées

- PD indépendantes L1/L2/L3 et mesures Shelly propres à chaque phase.
- Plafonds batterie distincts de la consommation maison et VE : avec un
  contrat de 30 000 W et des batteries configurées à 3 000 W, chaque phase
  conserve son plafond réseau de 10 000 W et son propre plafond de charge.
- Tempo, préparation des jours rouges et règles de créneaux HC.
- Prévisions AROME, besoins par phase et recalculs datés.
- Charge hebdomadaire dès le début configuré et maintien jusqu'à la fin,
  dont le scénario dimanche 22 h 30 → lundi 06 h 00.
- Réserves prédictives du matin, récupération SOC, contrôle manuel et pause
  VE absolue ; les protections matérielles continuent de s'appliquer.

## Vérification avant commit et push

Environnement : **Python 3.14.10**, **Home Assistant 2026.10.4**, pytest 9.0.3,
pytest-asyncio 1.4.0, pytest-homeassistant-custom-component 0.13.375,
pymodbus 3.16.2. Les dépendances Home Assistant sont réellement importées.
Les appareils et transports sont simulés ; aucune commande de test n'est
envoyée à l'installation.

Une copie détachée de la révision de départ a reproduit la baseline :
**4 151 réussites, 121 échecs, 4 erreurs, 31 tests ignorés**. Les identifiants
de cas, et pas seulement les nombres, servent à vérifier les régressions.

| Vérification locale | Résultat |
| --- | --- |
| Suite complète sur la référence `5750360e` | 4 151 réussites, 121 échecs, 4 erreurs, 31 ignorés ; 4 307 cas |
| Suite complète sur la version candidate 1.6.14 | 4 275 réussites, 121 échecs, 4 erreurs, 31 ignorés ; 4 431 cas |
| Comparaison par identifiant de test | 124 nouveaux cas, tous réussis ; aucune nouvelle régression, aucun cas supprimé ni nouvel abandon ; mêmes cas en échec ou en erreur |
| Sélection CI `nightly-charging` | 559/559 réussis |
| Sélection CI `phase-transitions` | 263/263 réussis |
| Sélection CI `upstream-backports` | 1 047/1 047 réussis |
| Sélection CI `historical-regressions` | 4/4 réussis |
| Parcours de configuration avec le plugin de test Home Assistant | 23/23 réussis sur la référence et sur la version candidate |
| Scénarios autonomes `scripts/test_predictive_soc_hold.py` | 45/45 réussis |
| Compilation Python et contrôle du diff | `compileall` et `git diff --check` réussis |

**Conclusion de non-régression :** les corrections et les parcours ciblés
passent. La suite générale n'est toutefois pas entièrement verte : ses
121 échecs et 4 erreurs sont reproduits sur la référence intacte, dans le
même environnement. Ils ne sont pas corrigés dans ces quatre lots.

Les nouveaux scénarios de concurrence et de propriété sont dans
[`test_poll_write_ordering_1614.py`](../tests/test_poll_write_ordering_1614.py)
et [`test_predictive_manual_ownership_1614.py`](../tests/test_predictive_manual_ownership_1614.py).
Les 72 scénarios de réserve et de télémétrie sont dans
[`test_capacity_reserve_backport.py`](../tests/test_capacity_reserve_backport.py).
Les suites existantes de rendement et d'énergie journalière sont enrichies
dans [`test_efficiency_sensor.py`](../tests/test_efficiency_sensor.py) et
[`test_cumulative_daily_energy.py`](../tests/test_cumulative_daily_energy.py).

Les commandes des sélections et leurs options sont conservées dans
[`.github/workflows/tests.yml`](../.github/workflows/tests.yml). La suite
complète est lancée avec la sélection `unit` de ce workflow ; le contrôle
autonome s'exécute avec `python scripts/test_predictive_soc_hold.py`.

Les sélections se recouvrent et leurs nombres ne s'additionnent pas. Les
tests ajoutés sont inclus dans la suite complète ; les sélections CI
`upstream-backports` et `phase-transitions` couvrent aussi les nouveaux chemins
concernés. La suite complète reste exécutée et ses échecs ne sont ni ignorés
ni requalifiés pour obtenir un résultat artificiellement vert.

## HACS et installation

Le manifeste ne change que la version **1.6.13 → 1.6.14**. Le domaine
`omnibattery`, les dépendances, `hacs.json` et le schéma de configuration **16**
sont conservés. Les constructeurs d'entités, identifiants, unités, classes
statistiques et formats de sérialisation des compteurs restent identiques.

Le minimum HA déclaré dans HACS reste **2024.4.1** ; les tests de ce backport
portent sur **2026.10.4**. Il s'agit d'une comparaison statique de compatibilité
et de tests Home Assistant, pas d'une certification sur toutes les versions
HA ni d'une exécution locale du validateur HACS complet.

Mettre à jour la révision `main` du dépôt **PCFiL/Omnibattery**, redémarrer
Home Assistant et vérifier la version **1.6.14**. Les réglages existants
restent utilisés. Les résultats décrits ici sont les exécutions locales
préalables à la publication, pas une affirmation de réussite des futurs
workflows GitHub Actions.
