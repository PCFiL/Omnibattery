# 1.6.15 — Diagnostic solaire et coûts d'énergie

## Utilisation

Deux cartes sont ajoutées à la vue d'ensemble : **Solaire pour la charge
hebdomadaire** et **Coûts et économies d'énergie**. Elles lisent les mesures et
les prévisions ; elles ne modifient aucune consigne de batterie.

Après la mise à jour du dépôt PCFiL sur `main`, redémarrer Home Assistant et
vérifier la version **1.6.15**. Les réglages de régulation existants restent
utilisés. Aucun tag ni aucune release supplémentaire n'est nécessaire pour
installer cette révision de `main`.

### Configurer les tarifs, y compris avec EDF Tempo

Dans les options de l'intégration, ouvrir **Coûts et économies d'énergie** :

1. Choisir le **capteur du prix d'achat actuel**. Avec EDF/RTE Tempo, choisir
   celui qui donne le montant courant du kWh selon la couleur et HC/HP, pas
   le capteur de couleur ni un indicateur de créneau. Aucun tarif EDF n'est
   inscrit en dur dans le code. Sans capteur dédié, la source de prix
   prédictive existante est utilisée lorsqu'elle fournit un vrai tarif.
2. Choisir le **capteur du prix de vente actuel**, ou renseigner un **prix de
   vente fixe** dans la devise Home Assistant par kWh. Le capteur est
   prioritaire sur le prix fixe. Saisir explicitement **0** pour une injection
   non rémunérée. Laisser les deux champs vides signifie **tarif inconnu**.
3. Enregistrer. Ces paramètres sont séparés de Tempo et des paramètres du
   planificateur ; ils ne changent pas les autorisations de charge.

Les prix doivent être numériques, finis et dans une unité monétaire par
énergie reconnue : par exemple `EUR/kWh`, `€/kWh`, `€/MWh` ou `ct/kWh`.
Les centimes et MWh sont convertis ; une devise incohérente avec celle de
Home Assistant est refusée. Les prix négatifs sont conservés. Un tarif
scalaire déclaré « actuel » reste valable tant que son capteur est disponible,
sous réserve de ses éventuelles bornes explicites de validité. Une période
Tempo de plusieurs heures ne devient donc pas périmée après une heure.

Les créneaux horaires de charge contiennent parfois un prix technique de
zéro pour représenter une permission. Ce zéro n'est **jamais** utilisé comme
prix d'électricité par le suivi financier.

## Diagnostic de la charge hebdomadaire

Le bilan considère uniquement la période restante jusqu'à la **fin exacte
du créneau configuré**. Pour dimanche 22 h 30 → lundi 06 h 00, la production
du lundi après 06 h 00 ne participe pas au calcul.

Les périodes datées AROME sont utilisées lorsque leur couverture est
suffisante. Une courbe absente, périmée, partielle ou limitée à un total
journalier sans répartition temporelle produit un résultat inconnu. Un zéro
daté couvrant toute la fenêtre est une information valide.

| Affichage | Sens |
| --- | --- |
| Diagnostic inactif / fonction désactivée | Aucun bilan actif sur cette fenêtre. |
| En pause | Pause VE ou mode manuel global ; l'ancien verdict est effacé. |
| Données insuffisantes | SOC, prévision datée ou prévision de consommation nécessaires manquants. |
| Solaire insuffisant | Le budget solaire ne couvre pas le déficit, ou le bilan après consommation mature reste insuffisant. |
| Bilan global suffisant | Estimation énergétique favorable, sans garantie que le solaire disponible sur chaque phase suffise. |
| SOC à 100 % mesurés | Les SOC et SOC de packs concernés sont réellement lus à 100 %, avec une fraîcheur vérifiée. Cela ne signifie pas que l'équilibrage BMS est terminé. |

Le besoin est affiché par batterie et par phase. La prévision globale n'est
pas divisée arbitrairement par trois. Sans prévision solaire attribuée à chaque
phase, un bilan favorable reste une estimation globale, jamais une promesse
de remplissage de L1, L2 et L3. Les limites électriques, les pertes et les
autorisations de charge ne sont pas simulées par ce diagnostic.

Les nouveaux détails sont également accessibles dans `solar_outlook` du
capteur de charge hebdomadaire, avec les alias `solar_sufficient`,
`energy_needed_kwh` et `net_solar_kwh`. Les détails volatils sont exclus de
Recorder. Un état HA indisponible ou un diagnostic trop ancien n'affiche pas
un ancien résultat positif dans la carte.

## Coûts et économies : méthode et périmètre

Le calcul utilise le compteur réseau signé configuré, les puissances **AC
réellement mesurées** des batteries et les tarifs applicables à l'intervalle.
Pour une installation triphasée, il utilise le bilan du compteur global ;
il ne somme pas séparément les imports positifs des trois phases.

Avec `G` l'import réseau signé et `B` la puissance de charge AC signée
(positive en charge), le réseau sans les batteries gérées serait `G − B`.
Le coût d'une puissance est son import au prix d'achat moins son export au
prix de vente. La différence entre ces deux coûts est l'économie estimée
des batteries. Les passages par zéro sont séparés : une charge et une
décharge successives ne s'annulent pas artificiellement dans les postes.

Lorsque la production solaire externe est mesurée, un troisième scénario
est calculé **sans panneaux ni batteries gérées**, et la part solaire est
présentée séparément. Les disponibilités des comparatifs batterie et solaire
peuvent différer : leurs heures comptabilisées sont affichées séparément.

Les valeurs sont disponibles pour le jour, depuis le début du suivi et par
mois calendaire. Les jours et les mois suivent le fuseau Home Assistant ;
les durées suivent le temps écoulé réel, notamment les journées de 23 h et
25 h en Europe/Paris. Les cumuls sont sauvegardés périodiquement et à l'arrêt
ou au rechargement. Une indisponibilité n'est pas interpolée après redémarrage.
Le suivi commence avec les premiers échantillons valorisables après
installation ; il ne reconstitue pas les coûts des journées antérieures.

### Limites affichées et données inconnues

- Les montants concernent les **périodes comptabilisées**, pas une facture
  exhaustive. L'abonnement et les coûts absents du capteur de tarif ne sont
  pas ajoutés. Il n'y a pas de compensation horaire de facturation déduite
  automatiquement d'un réglage de régulation.
- Un tarif de vente absent n'est ni remplacé par le prix d'achat ni considéré
  comme nul. Seuls les intervalles nécessitant cette valorisation sont écartés.
- Les mesures périmées, non finies ou incomplètes ne produisent pas de faux
  zéro. Les comparatifs batterie et coût réel couvrent les mêmes intervalles.
- Le mode manuel, individuel ou global, et la pause VE n'interrompent pas
  l'observation d'une puissance AC fiable.
- Une production DC intégrée active ou inconnue ne doit pas être attribuée
  à tort à la batterie. Une capacité MPPT déclarée ne prouve pas qu'un panneau
  est branché : les MIX PRO avec une puissance solaire fraîche à zéro restent
  comptabilisés normalement. Un flux ambigu suspend le comparatif et en
  expose la raison.
- Un flux sur une sortie secours peut inclure un bypass réseau. Le suivi
  ne le retranche pas arbitrairement comme s'il s'agissait de stockage ; le
  comparatif est suspendu lorsque cette séparation ne peut pas être établie.
- Une économie journalière peut être négative pendant la charge ou lorsque
  de l'énergie reste stockée pour un autre jour. Ce suivi ne calcule pas le
  retour sur investissement matériel ni la dégradation des batteries.
- Un changement de devise ne réétiquette pas les anciens montants. Un fichier
  de stockage incompatible ou illisible est préservé et le suivi est suspendu.

Les nouveaux capteurs monétaires utilisent la classe statistique `TOTAL`,
qui accepte les montants signés. Les détails et l'historique mensuel volumineux
sont exclus de Recorder, tout en restant disponibles à l'affichage.

## Sources et compatibilité

Base du fork : [1.6.14, d0e85002](https://github.com/PCFiL/Omnibattery/commit/d0e85002d87844d0e7f137b7f41f22fda656553b).
Code officiel examiné : [2.0.1, eefe4ed2](https://github.com/ffunes/Omnibattery/commit/eefe4ed2e8dfc89e999b6110afbf7a0823432006).

- Diagnostic hebdomadaire : [e52b7860](https://github.com/ffunes/Omnibattery/commit/e52b7860a8c46aa92b86fa5f184b642619ed0b20) et [d7edcf46](https://github.com/ffunes/Omnibattery/commit/d7edcf467d6e42db6bce1d5d69701874687c3b80).
- Comptabilité énergétique : [7a0421a1](https://github.com/ffunes/Omnibattery/commit/7a0421a1be6e0c1bb6e13709947049e29ebf5cb8), avec les corrections de périmètre et de données solaires de [32d7eed7](https://github.com/ffunes/Omnibattery/commit/32d7eed7245cc50e1684675bc5d5b4ce0189cde1) et [961af3a2](https://github.com/ffunes/Omnibattery/commit/961af3a220d6df12a512d33ff64ef06df0a23164).

Le schéma de configuration **16**, `hacs.json`, les dépendances d'exécution
et les identifiants existants sont conservés. Les options et les entités
comptables sont additives. Les méthodes de pilotage hebdomadaire existantes
ne sont pas modifiées. La PD indépendante, Tempo, AROME, les heures creuses,
les limites batterie/réseau, la pause VE et le maintien hebdomadaire conservent
leurs règles. Le blueprint upstream qui relève la consigne PD globale n'est
pas inclus.

## Validation avant publication

Environnement : Python 3.14.10, Home Assistant 2026.10.4 et Node 24.24.0.
Les mesures et appareils sont simulés ; aucun test n'envoie de commande à
l'installation. La persistance est également vérifiée avec le vrai `Store`
Home Assistant, et le JavaScript du panneau est exécuté sur des cas de données
inconnues, négatives, périmées et de réserves par phase.

| Vérification | Résultat |
| --- | --- |
| Suite complète sur la référence 1.6.14 intacte | 4 275 réussis, 121 échecs, 4 erreurs, 31 ignorés ; 4 431 cas |
| Suite complète candidate 1.6.15 | 4 497 réussis, 121 échecs, 4 erreurs, 32 ignorés ; 4 654 cas |
| Comparaison par identifiant de test | Résultat identique pour chaque ancien cas ; aucune nouvelle régression, suppression ou mise à l'écart d'un ancien test |
| Nouveaux tests, sélection `observations` avec plugin HA actif | **223/223 réussis**, aucun ignoré |
| Parcours HA et vrai stockage HA | **24/24 réussis** |
| Charge nocturne et diagnostic hebdomadaire | **614/614 réussis** |
| Transitions par phase | **263/263 réussis** |
| Backports existants | **1 047/1 047 réussis** |
| Régressions historiques ciblées | **4/4 réussis** |
| Scénarios autonomes de maintien SOC | **45/45 réussis** |
| Vérification mathématique indépendante | 5 000 scénarios, 30 000 comparaisons correctes, écart maximal 1,3 × 10⁻¹⁴ |
| Vérifications statiques | Compilation Python, syntaxe JavaScript, JSON/YAML et contrôle du diff réussis |

Le test supplémentaire ignoré dans la sélection rapide `unit` demande le
véritable contexte HA : `test_real_home_assistant_store_round_trip`. Il passe
dans les sélections `observations` et `ha-flows`, qui activent ce contexte.
Les **223 nouveaux cas sont donc tous exécutés et réussis** avant publication.

Les 223 cas comprennent 55 tests du diagnostic solaire, 116 du tracker de
coûts, 30 de configuration, 21 de raccordement/entités et un test JavaScript
exécutant plusieurs scénarios du panneau. Les commandes et sélections sont
dans [le workflow de tests](../.github/workflows/tests.yml).

Les sélections se recouvrent. La suite générale conserve ses échecs
préexistants ; ils ne sont pas masqués. La vérification HACS est structurelle,
sans exécution du validateur complet ni essai sur toutes les versions Home
Assistant admises par le manifeste.
