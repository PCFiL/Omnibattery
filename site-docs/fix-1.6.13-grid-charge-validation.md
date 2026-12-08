# 1.6.13 — Recharge batterie et plafond réseau par phase

Validation du **8 décembre 2026**, avant commit et publication sur `main`.
Base examinée : [1.6.12, `04bf00c`](https://github.com/PCFiL/Omnibattery/commit/04bf00caa1f80159867ad26a47bd0326e91904ec).

## Défaut confirmé

La recharge forcée indépendante — hebdomadaire, Tempo, prédictive et récupération
SOC — transmettait `tempo_phase_import_limit_w` comme plafond d'import **total**
de la phase. La demande maison et VE était donc soustraite d'un budget de
2 500 ou 3 000 W. Avec une phase consommant déjà 3 000 W et un plafond Tempo de
3 000 W, la batterie recevait une consigne de recharge nulle.

Ce défaut explique le mécanisme signalé : un VE peut empêcher la recharge de
la batterie pendant le créneau du dimanche soir. Aucun journal de l'installation
n'a été fourni pour reconstituer précisément la nuit ayant laissé une phase à
20 % le lundi à 06 h.

La formule de marge était correcte pour un vrai plafond réseau ; le mauvais
plafond lui était fourni. La limitation de puissance propre à chaque batterie
existait déjà et reste la source de référence pour ses watts de recharge.

## Correction appliquée

Le helper commun [`phase_grid_import_limit_w`](../custom_components/omnibattery/control/grid_charge_limits.py)
calcule **abonnement total / 3**. Le nombre de canaux PD actifs ne change pas
le nombre de phases physiques. Le plafond de protection globale éventuellement
plus bas reste une contrainte distincte : il n'est pas divisé par trois pour
remplacer le plafond de phase.

Avec un abonnement configuré à **30 000 W** et chaque batterie réglée à
**3 000 W** de charge :

| Maison + VE sur une phase | Recharge batterie maximale | Import total de la phase |
| ---: | ---: | ---: |
| 3 000 W | 3 000 W | 6 000 W |
| 6 000 W | 3 000 W | 9 000 W |
| 7 000 W | 3 000 W | 10 000 W |
| 8 000 W | 2 000 W | 10 000 W |
| 8 500 W | 1 500 W | 10 000 W |
| 9 500 W | 500 W | 10 000 W |
| 10 000 W | 0 W | 10 000 W |

Ces valeurs sont des plafonds en régime établi. La montée suit la rampe
configurée. Les limites BMS, SOC, température, créneau, fusible/courant et les
budgets système optionnels peuvent réduire la puissance disponible.

Les chemins suivants utilisent la même séparation :

- [`PhaseRuntime`](../custom_components/omnibattery/control/phase_runtime.py) :
  recharge hebdomadaire, Tempo, prédictive et récupération SOC ; vérification
  de la marge avant d'arrêter une décharge ; réserve SOC qui cède à la
  protection contractuelle de phase lorsque nécessaire.
- [`physical_limits`](../custom_components/omnibattery/pricing/physical_limits.py) :
  capacité future de recharge par phase, déduction de la consommation prévue,
  conservation du plafond de fusible déjà appliqué par le planificateur.
- [`tempo_adapter`](../custom_components/omnibattery/forecast/tempo_adapter.py) :
  aperçu avec les plafonds batterie, réseau de phase et réseau global distincts.
  L'aperçu reste une estimation de capacité configurée, sans simulation de
  tous les blocages matériels instantanés.
- Formulaire Tempo, diagnostics et documentation : suppression du champ ambigu
  et affichage du vrai plafond réseau total par phase.

L'ancien champ `tempo_phase_import_limit_w` peut rester dans les données
enregistrées, mais il est **ignoré**. Il n'est ni transformé en plafond batterie
supplémentaire ni remplacé par une nouvelle configuration à renseigner. Les
réglages existants de chaque batterie et de l'abonnement font autorité.

## Protections conservées et vérifiées

La régulation PD reste indépendante sur L1, L2 et L3. Une phase peu chargée ne
prête pas sa capacité réseau à une autre. Le compteur global conserve son
plafond, y compris si ses mesures arrivent après celles des phases. Les ordres
acceptés ou incertains restent réservés tant que leur effet n'est pas observé.
Une consigne envoyée n'est pas assimilée à une puissance AC réellement livrée.

Les réductions protectrices restent immédiates. L'essai avec une demande
domestique passant à 8 500 W ramène une recharge de 3 000 W à 1 500 W dès le
cycle suivant, simulé une seconde plus tard, sans attendre le délai normal
des hausses.

Arrêter une décharge de 2 000 W alors que le compteur mesure déjà 9 000 W
ferait monter l'import à 11 000 W. La conservation de réserve SOC ne peut plus
imposer cet arrêt en dépassant le plafond contractuel de phase.

La pause VE explicitement activée reste absolue : arrêt des trois batteries,
refus des nouvelles commandes automatiques, puis reprise après désactivation.
La simple consommation du VE utilise la marge électrique disponible. Les
propriétaires manuels, secours, exclusions et autres interverrouillages gardent
leurs règles existantes.

Les créneaux hebdomadaires, le maintien à 100 % jusqu'à leur fin, les règles
Tempo de 22 h à 06 h, les journées rouges consécutives, les réserves du matin
et les recalculs AROME sont conservés. Une configuration contractuelle absente,
nulle ou invalide n'autorise pas de recharge forcée.

## Tests exécutés avant publication

Environnement : **Python 3.14.10**, **Home Assistant 2026.10.4**, pytest 9.0.3,
pytest-homeassistant-custom-component 0.13.375, pymodbus 3.16.2.
Les dépendances HA sont réellement importées ; les appareils et leur transport
HTTP sont simulés. Aucune commande n'a été envoyée à l'installation réelle.

| Vérification | Résultat |
| --- | ---: |
| Suite complète sur la base 1.6.12 | 4 062 réussites, 121 échecs, 4 erreurs, 31 ignorés |
| Suite complète après correction | **4 151 réussites**, 121 échecs, 4 erreurs, 31 ignorés |
| Nouveaux cas ajoutés | **89, tous réussis** |
| Nouveaux identifiants en échec ou en erreur | **0** |
| Sélection CI `nightly-charging` | **559 / 559** |
| Sélection CI `phase-transitions` | **191 / 191** |
| Sélection CI `upstream-backports` | **889 / 889** |
| Sélection CI `ha-flows`, plugin HA activé | **23 / 23** |
| Sélection CI `historical-regressions` | **4 / 4** |
| Script autonome de réserves SOC | **45 / 45** |
| Compilation Python, JSON, syntaxe JavaScript, `git diff --check` | Réussis |

Les sélections se recouvrent : leurs nombres ne doivent pas être additionnés
pour annoncer un total de tests distincts. Les 121 échecs et 4 erreurs de la
suite générale ont été reproduits dans un worktree de la révision de départ.
La comparaison par identifiant de cas confirme que leurs ensembles sont
strictement inchangés. La suite générale n'est donc pas entièrement verte.

Les nouvelles régressions principales sont dans
[`test_weekly_grid_charge_headroom.py`](../tests/test_weekly_grid_charge_headroom.py),
[`test_grid_charge_limits.py`](../tests/test_grid_charge_limits.py),
[`test_predictive_physical_limits.py`](../tests/test_predictive_physical_limits.py),
[`test_phase_soc_recovery_adapter.py`](../tests/test_phase_soc_recovery_adapter.py)
et [`test_predictive_reserve_runtime.py`](../tests/test_predictive_reserve_runtime.py).
Le parcours Zendure exerce le vrai gestionnaire hebdomadaire, le contrôleur,
les coordinateurs, les pilotes et le writer protégé. Il couvre notamment les
acquittements perdus, les retours AC et compteurs décalés, les trois modes
principaux de recharge et les anciens réglages Tempo absents ou enregistrés.

Les fixtures historiques qui exprimaient un petit plafond via l'ancien champ
utilisent désormais un véritable abonnement ou une puissance batterie explicite.
Les assertions de sécurité sont conservées ; le test de durée exacte de
l'aperçu a été renforcé en vérifiant l'énergie attendue à l'arrondi près.

Les résultats indiqués sont ceux des exécutions locales avant publication,
pas une affirmation de réussite de GitHub Actions sur le futur commit.

## Compatibilité et installation

Le manifeste passe de **1.6.12 à 1.6.13**. Le domaine `omnibattery`, la structure
HACS, le schéma de configuration **16**, les dépendances et les identifiants
d'entités ne changent pas. `hacs.json` conserve son minimum HA déclaré
2024.4.1 ; les tests ci-dessus ont été exécutés sur HA 2026.10.4, pas sur toutes
les versions intermédiaires.

Installer la révision `main` de **PCFiL/Omnibattery**, redémarrer Home Assistant,
puis vérifier la version **1.6.13**, l'abonnement **30 000 W** et les plafonds
de charge **3 000 W sur chacune des batteries**. Le diagnostic réseau de phase
doit afficher **10 000 W**. Un rafraîchissement complet du navigateur recharge
le libellé actualisé du tableau de bord.

Lors d'un prochain créneau autorisé, contrôler conjointement la puissance AC
des batteries et les mesures Shelly L1/L2/L3. Omnibattery limite la puissance
supplémentaire de recharge d'après les mesures fraîches disponibles ; il ne
pilote pas les appels de puissance spontanés d'un VE ou d'un autre appareil et
ne garantit donc pas l'absence de tout pic instantané externe.
