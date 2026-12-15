# Audit du fork PCFiL et comparaison avec Omnibattery 2.0.1

**15 décembre 2026 · Version 1.6.16 · Home Assistant**

Le contrôle porte sur le [fork 1.6.15](https://github.com/PCFiL/Omnibattery/tree/6f052045b60963d927c1c2551ea3aa9c41f09ae3) et sur le [tag officiel v2.0.1](https://github.com/ffunes/Omnibattery/tree/eefe4ed2e8dfc89e999b6110afbf7a0823432006). La priorité est la continuité de la charge sur trois phases, notamment en présence d'un véhicule électrique, d'un changement de jour ou d'une télémétrie Zendure incomplète.

## Anomalies reproduites et corrigées

| Priorité | Situation reproduite | Comportement de la 1.6.16 |
|---|---|---|
| Haute | Une Zendure à 99 % décharge à 800 W malgré une consigne de charge. La condition « puissance ≤ 10 W » acceptait aussi les fortes valeurs négatives. | Seule une puissance comprise entre −10 et +10 W peut confirmer un refus du BMS. La consigne positive, le délai de démarrage, le seuil de SOC et la confirmation dans le temps restent requis. |
| Haute | Deux batteries sont pleines. La troisième est hors ligne avec un ancien SOC à 100 % ou sans données. | La charge programmée attend le retour de la batterie manquante jusqu'à la fin du créneau. À sa reconnexion, son plafond matériel est reconfirmé. Les deux autres gardent leur maintien indépendant. |
| Haute | Une température `NaN` déclenche une erreur lors du calcul de puissance. Un rapport Zendure partiel peut simuler une puissance nulle. | Une température invalide suit la règle existante de mesure absente. Les deux sens de puissance doivent être connus pour publier une puissance nette. Les mesures valides du rapport restent utilisables. |
| Moyenne | Le serveur est en UTC et Home Assistant en heure locale. Un créneau du lundi 22 h au mardi 6 h est mal affiché après minuit. | Le contrôle, le capteur de décharge et le bilan horaire utilisent le jour de début du créneau. La planification dynamique et les compteurs quotidiens utilisent l'heure de Home Assistant. |
| Moyenne | Un arrêt après minuit, avant le prochain relevé, restaure 12 kWh de la veille sur le nouveau jour. | La sauvegarde vérifie séparément les dates de la production, de la maison et du réseau. Une prévision du nouveau jour déjà enregistrée est conservée. |
| Moyenne | Un tarif se termine à 14 h 35 alors que le cache couvre le quart d'heure en cours. | Le cache expire dès la première fin de tarif. Un changement de fournisseur invalide aussi les résultats. |

Les tests correspondants se trouvent dans [la détection BMS](../tests/test_weekly_bms_cutoff.py), [le maintien hebdomadaire](../tests/test_weekly_full_charge_hold.py), [le pilote Zendure](../tests/test_zendure_driver.py), [les horaires manuels](../tests/test_manual_slot_schedule.py), [l'horloge locale](../tests/test_local_clock_898.py) et [le cache des prix](../tests/test_single_clock.py).

## Décisions de reprise depuis la version 2.0.1

Le [journal officiel](https://github.com/ffunes/Omnibattery/blob/v2.0.1/CHANGELOG.md) distingue les changements de la 2.0.0 et les ajouts de la 2.0.1. Les deux reprises principales proviennent de la 2.0.0 et sont toujours présentes dans le tag examiné.

| Changement amont | Décision pour le fork |
|---|---|
| Horloge locale #898 et PR #932 | Adapté. La charge prédictive par créneau et EDF Tempo conservent l'heure de Paris. La fin à 06 h 00 reste exclusive pour les heures creuses. Les créneaux manuels conservent leur fin inclusive. |
| État de limitation thermique PR #924 | Intégré avec prise en charge des mesures inconnues et traductions dans les six langues du panneau. |
| Arrêt de décharge #1030, mode manuel #1031, rendement #1020, compteurs #621 | Déjà repris dans la 1.6.14, avec les adaptations du fork. Les tests de non-régression ont été rejoués. |
| SolarFlow 800 Pro 2 #995 | Le décodeur existant reconnaît déjà ce nom. Un test vérifie la sélection du profil 800 Pro. Aucun essai physique de ce modèle. |
| État individuel des appareils exclus PR #927 | Prochaine amélioration utile pour distinguer, par exemple, une borne active d'une suspension volontaire. À adapter aux règles de priorité du fork et au nettoyage des entités. |
| Production AC sur PV-IN des MIX AC+ #529 | À envisager uniquement si cette entrée est utilisée et si sa production est absente du total solaire externe. L'addition automatique à un total Enphase qui inclurait déjà cet onduleur compterait deux fois la même énergie. |
| Planification sans panneaux #1038, aide sur le prix d'injection #1043 | Hors du périmètre de la configuration solaire étudiée. En 1.6, le moteur dynamique réutilise la courbe d'achat si la courbe d'injection manque. Le texte d'aide de la 2.0.1 décrit une autre règle. |

Une migration complète en 2.x changerait le schéma de configuration de 16 à 22 et supprimerait des entités. La limitation globale de l'import peut aussi déclencher une décharge pendant une pause VE. La règle amont qui saute une charge hebdomadaire après une charge complète récente modifierait le calendrier choisi. Le fork conserve le schéma 16, les entités existantes, la régulation indépendante L1/L2/L3, la pause VE, AROME et la fenêtre hebdomadaire configurée.

## Lecture du nouvel indicateur

Lorsque l'option thermique est configurée, le panneau expose `binary_sensor.omnibattery_temperature_charge_limit_status` par défaut. Une entité déjà renommée dans Home Assistant peut avoir un autre identifiant.

- **Actif** si au moins une batterie subit une réduction thermique.
- **Inactif** si la fonction est désactivée ou si chaque batterie fournit une température et qu’aucune réduction ne s’applique.
- **Inconnu** si la fonction est activée, qu'une mesure manque et qu'aucune réduction n'est confirmée.

L'attribut `batteries` donne la température et le pourcentage du plafond théorique conservé. Par exemple, 70 % représente 2 100 W sur un plafond initial de 3 000 W, avant application des autres contraintes. Le BMS, la marge réseau et les limites du pilote déterminent encore la puissance réelle. Recorder garde les changements d'état et exclut le détail des températures instantanées.

## Validation et limites

L'environnement de test utilise Python 3.14.10, Home Assistant 2026.10.4, pytest-homeassistant-custom-component 0.13.375 et pymodbus 3.16.3.

| Exécution locale | Résultat |
|---|---|
| Référence 1.6.15 | 4 497 réussites, 121 échecs, 4 erreurs et 32 cas nécessitant le plugin Home Assistant |
| Suite principale 1.6.16 en UTC puis en Europe/Paris | 4 712 réussites dans chaque fuseau, 33 cas à exécuter avec le plugin |
| Cas exigeant Home Assistant, plugin actif | 33 réussites sur 33, dont la sérialisation Recorder de l'indicateur thermique |
| Ensemble dédupliqué par identifiant de test | **4 745 tests distincts réussis** |
| Sélections du dépôt | 636 cas de charge nocturne, 263 de transition entre phases, 1 047 de reprises amont, 223 d'observation, 25 de parcours HA et 4 régressions historiques |
| Contrôles complémentaires | Compilation Python, analyse statique ciblée, lecture JSON et YAML, syntaxe JavaScript et tests Chromium de la récupération de SOC sur ordinateur et mobile simulés |

Les sélections se recouvrent. Le total de 4 745 exclut ces doubles comptes et les exécutions répétées. Les 4 497 cas initialement réussis conservent tous leur identifiant et passent. Sur 23 modules qui échouaient, les anciens doubles de test, signatures, horloges et hypothèses de calcul ont été revus. Une première exécution de ces modules après correction des tests seuls a donné 730 réussites. Les 125 échecs et erreurs initiaux ne mesurent donc pas le nombre de défauts du produit. Des scénarios supplémentaires reproduisent les défauts de fonctionnement décrits plus haut.

Les calculs d'économies partagent désormais un horodatage par échantillon et évitent de résoudre plusieurs fois le même fuseau horaire. Aucun gain chiffré de CPU ou de mémoire sur Raspberry Pi n'a été mesuré. Les avertissements de dépréciation restants concernent notamment des dépendances Python et l'usage de `BasicAuth` dans le pilote Sessy.

La validation utilise Home Assistant en processus de test, des mesures simulées et des pilotes sans accès au matériel. Aucun équipement n'a reçu de commande. Après installation, les observations les plus utiles seront la disponibilité des deux champs Zendure `outputPackPower` et `packInputPower`, le passage de minuit et le maintien de chaque batterie jusqu'à 06 h lors de la prochaine charge hebdomadaire.
