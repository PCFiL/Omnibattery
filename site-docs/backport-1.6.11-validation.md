# Validation du backport 1.6.11 — 30 novembre 2026

Les quatre lots approuvés sont adaptés au fork `PCFiL/Omnibattery`, sur la
base exacte [878cc84](https://github.com/PCFiL/Omnibattery/commit/878cc84d248d5c5b87a3021f631b9aed41123ba5)
(1.6.10). Le contenu de cette base a été vérifié par ses objets Git et son
arbre complet avant les changements. Les tests ci-dessous précèdent la
publication. Aucune installation Home Assistant ni batterie réelle n'est
contactée par cette validation.

## Changements et adaptations

| Lot | Sources upstream | Résultat dans le fork |
| --- | --- | --- |
| Fiabilité #945 | [303130b](https://github.com/ffunes/Omnibattery/commit/303130b61445aa5994597969de69ce0e57cd92b1) | Une écriture réussie ou une consigne native déjà conforme clôt l'incident de communication. Un vrai défaut de puissance délivrée reste suivi. Le chemin commun couvre les trois phases. |
| Énergie et Recorder #956 | [00bf46b](https://github.com/ffunes/Omnibattery/commit/00bf46b9c9238720bc36c0915259779dedaa5e73) | Gel des accumulations à l'arrêt HA, arrêt des tâches, puis sauvegardes indépendantes des compteurs, profils par phase, bilan horaire et chronologie. Seul le diagnostic Capture perd sa classe statistique. |
| Zendure MPPT | [2f8b842](https://github.com/ffunes/Omnibattery/commit/2f8b8422ad28881eabccc55bad7b1b6449a18c8c) | Le paramètre réservé aux Marstek ne masque plus les MPPT des MIX PRO. Un seul identifiant solaire, puissance native des cellules et mesure AC séparée ; pas de double comptage. |
| Zendure veille et LED | [f7c57ee](https://github.com/ffunes/Omnibattery/commit/f7c57ee75ac4612f5b723bc07b13c9f7241af6b9), [d4fb27c](https://github.com/ffunes/Omnibattery/commit/d4fb27c7098e2496d02f98e336e617f149bc008b), [afff41f](https://github.com/ffunes/Omnibattery/commit/afff41f5ee853d8040b49e38d966f2dceba0d09e) | Veille AC+ après 15 minutes d'inactivité explicite et admissible ; rafraîchissement des LED activées toutes les 20 minutes. Les droits de commande sont revérifiés avant les écritures et leurs nouvelles tentatives. |
| PD #911 | [5f20867](https://github.com/ffunes/Omnibattery/commit/5f208670a62e7b7c308b2501550691c1755cd10d) | Maintien global plafonné à la puissance précédente. Pour le runtime indépendant : passage à zéro accepté, délai propre à l'onduleur et nouvelle mesure de sa phase avant recalcul d'une inversion. |

La veille exclut les modèles Pro/MPPT, les sorties hors réseau actives et la
calibration. Sur MIX AC+, `pvacSwitch=0` doit être explicitement rapporté.
Les puissances absentes, booléennes ou autrement malformées ne prouvent pas
l'inactivité. Une intention non nulle encore connue du pilote peut différer
la veille jusqu'à une écriture zéro explicite, même si le contrôleur a pu
sauter une écriture zéro devenue redondante : ce choix conserve la commande
potentiellement active. Une consigne autorisée non nulle réveille le pilote.

La maintenance Zendure respecte la pause VE, le mode manuel global et individuel,
le secours, les créneaux manuels dès leur début et l'arrêt de l'intégration.
Elle ne réveille pas immédiatement un appareil après une demande de veille,
y compris si la réponse HTTP à cette demande est incertaine. Les commandes PD
fréquentes ne reportent pas indéfiniment l'entretien LED, et un ancien rapport
ne peut pas annuler immédiatement une extinction demandée par l'utilisateur.

## Indépendance et transitions des phases

Le correctif global #911 ne s'applique pas directement au planificateur indépendant,
qui n'appelle pas le maintien de relais global. Son durcissement reste donc dans
le runtime de phase, sans changer les affectations ni les gains Kp/Kd.

Une inversion normale exige un zéro accepté, puis `max(5 s, 2 × latence de
l'onduleur)` — **6 secondes pour Zendure** — et un échantillon valide postérieur
à ce délai. Chaque phase possède son état et son délai. La commande suivante
est recalculée ; une ancienne demande opposée n'est pas mise en attente pour
être rejouée. Un ACK perdu peut correspondre à une commande reçue. Une prise
de contrôle manuelle ou une pause VE invalide l'ancien arrêt accepté. Les
réductions de sécurité restent prioritaires. Un ACK et un délai ne constituent
pas une mesure de puissance AC réellement nulle.

Les scénarios vérifient la reprise des modes Tempo, hebdomadaire, prédictif et
récupération SOC après la transition. Les règles de prévision AROME datée et
de réserve du matin introduites en 1.6.10 conservent leur logique.

## Résultats exécutés avant publication

Environnement : **Python 3.14.10**, **Home Assistant 2026.10.4**,
`pytest-homeassistant-custom-component` **0.13.375**, pytest **9.0.3**,
pymodbus **3.16.2**. Les entrées/sorties des appareils sont simulées.

| Vérification | Résultat |
| --- | --- |
| Nouveaux cas des quatre lots | **185/185** : 184 unitaires et 1 événement réel HA |
| Sélection CI `nightly-charging` | **518/518** |
| Sélection CI `phase-transitions` | **151/151** |
| Sélection CI `ha-flows`, plugin HA actif | **20/20** |
| Sélection CI `historical-regressions` | **4/4** |
| Script de maintien SOC persistant | **45/45** |
| Sélection CI `upstream-backports` | **482 réussis, 2 échecs préexistants** |
| Suite unitaire complète de la base | **3 631 réussis, 158 échecs, 4 erreurs, 27 ignorés** |
| Suite unitaire complète après backport | **3 847 réussis, 126 échecs, 4 erreurs, 28 ignorés** |
| Compilation, différences, manifeste, schéma et références CI | **OK** |

Les sélections se recouvrent ; leurs nombres ne s'additionnent pas. Le test
d'événement HA ajouté est ignoré dans la suite qui désactive le plugin HA,
puis exécuté avec succès dans `ha-flows`.

La comparaison par identifiant de test montre **zéro nouvel échec ou erreur**
et **aucun test existant supprimé**. Les 32 anciens échecs désormais réussis
proviennent du double de contrôleur partagé par les tests d'écriture : il
déclare maintenant explicitement la pause VE inactive et le nouveau hook de
communication, sans assouplir le code de production.

Deux assertions Tempo attendaient une inversion immédiate. Elles vérifient
maintenant le zéro intermédiaire, le maintien pendant le délai, puis la reprise
effective de la décharge et le retour du réseau dans la bande morte, y compris
sur deux jours rouges consécutifs. La charge solaire stable et la sortie HC à
06:00 restent contrôlées dans ces mêmes scénarios.

Preuves de reproduction : les **3 nouveaux cas #911 global** échouent avant
correction ; les **49 nouveaux cas de transition par phase** échouent sur la
base ; **6 cas #945** échouent sans les hooks d'écriture ; **8 cas #956**
échouent sans le gel et le gestionnaire d'arrêt.

### Limites encore connues

La suite générale n'est pas entièrement verte : ses 126 échecs et 4 erreurs
restants sont aussi présents sur la base 1.6.10. La sélection des backports
conserve notamment ces deux échecs dans `test_predictive_dispatch_error.py` :

- `test_planner_failure_releases_the_running_phase_charge[time_slot]` ;
- `test_phase_recovery_remains_available_after_predictive_failure`.

Ils concernent le repli après une erreur du planificateur et restent des points
à traiter séparément. Les quatre erreurs de la suite générale appartiennent à
`test_configured_sensor_missing.py`. Aucune validation sur matériel réel n'est
déduite de ces résultats.

## HACS et migration

Le domaine `omnibattery`, la structure `custom_components/omnibattery`,
`hacs.json`, les dépendances et la version de schéma de configuration **16**
sont conservés. Le manifeste passe uniquement de 1.6.10 à **1.6.11**.
La compatibilité avec d'anciennes versions de HA n'a pas été réexécutée :
l'environnement validé est indiqué ci-dessus.

Le fork ne publiait aucune release GitHub lors du contrôle. Son mode habituel
de distribution reste la branche par défaut : c'est le comportement décrit
par la [documentation HACS](https://hacs.dev/docs/publish/integration/).
La vérification locale contrôle la structure et les métadonnées ; elle ne
remplace pas l'action distante HACS/hassfest.

Après mise à jour, Home Assistant peut signaler les anciennes statistiques
du seul diagnostic **Consumption Profile Capture**, dont la classe d'état a
été retirée. Leur examen se fait dans **Outils de développement → Statistiques**.
Le backport ne supprime automatiquement aucun historique et conserve les
statistiques des vrais compteurs quotidiens.
