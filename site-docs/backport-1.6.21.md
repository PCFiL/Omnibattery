# Omnibattery PCFiL 1.6.21

Cette version reprend huit changements de [ffunes/Omnibattery v2.1.0b7](https://github.com/ffunes/Omnibattery/releases/tag/v2.1.0b7)
sur la base du fork 1.6.20. Chaque batterie reste associée à sa propre phase.
Aucune migration vers le contrôleur triphasé 2.2 ni modification des entités existantes.

## Ce qui change

| Lot | Comportement dans le fork | Sources en amont |
| --- | --- | --- |
| 1 | Un compteur lent qui répète −421 W ne provoque plus trois baisses successives. Après une baisse de 1 425 à 1 004 W, la phase attend une évolution. Une hausse supplémentaire à mesure identique demande une confirmation AC et un relevé réseau après stabilisation. Les arrêts prioritaires restent possibles. | [2535fbfb](https://github.com/ffunes/Omnibattery/commit/2535fbfb8eff0cca57726084a2ef3a68829d5c5d) |
| 2 | La consigne reste bornée pendant le démarrage lent d’une Zendure. La phase voisine ne compense pas le retard. Seul le MIX AC+ utilise sa procédure de relance spécifique. | [b8ba4a6b](https://github.com/ffunes/Omnibattery/commit/b8ba4a6b52c15b4e272215e13a857ce3eb9c6012), [283007a0](https://github.com/ffunes/Omnibattery/commit/283007a04a7eb0b8a322ba9ed63c94229f1499f6), [1c72416a](https://github.com/ffunes/Omnibattery/commit/1c72416a1aeb2e0a2176499338819d6a4a532f22), [2ccca8e9](https://github.com/ffunes/Omnibattery/commit/2ccca8e955ffbf7cdad006244db65166a360906a) |
| 3 | Le planificateur estime la puissance de charge soutenue de chaque batterie. La puissance configurée reste disponible pour absorber la production solaire. | [8d33c2b0](https://github.com/ffunes/Omnibattery/commit/8d33c2b0f028dfd5317beee80f94b9e88ee91fa7), [d1d61467](https://github.com/ffunes/Omnibattery/commit/d1d614677a58aabd1bfe7350ef3fdcb720fcf5f7) |
| 4 | Au déchargement de l’intégration, une dernière tentative d’arrêt est possible après une lecture en échec pour une batterie déjà connue. Le mode secours reste prioritaire. La reprise automatique après le mode manuel bénéficie du délai normal de démarrage. | [09d5fbc3](https://github.com/ffunes/Omnibattery/commit/09d5fbc3358e0ec1a4b4faafcfffcabc30c4950d), [75ab7827](https://github.com/ffunes/Omnibattery/commit/75ab782768f74f60266fb8afb4da3b21dab872bd) |
| 5 | Le capteur de protection triphasée indique « Non configurée » si la fonction activée ne limite aucune phase. | [f970e753](https://github.com/ffunes/Omnibattery/commit/f970e75360f2d2be15cd548cd2cc0203b2db84bb) |
| 6 | Les diagnostics par batterie indiquent les délais de réponse et, avec des mesures AC et DC comparables, le rendement par plage de puissance. | [6c51441f](https://github.com/ffunes/Omnibattery/commit/6c51441f7aff9d84958c1a0ee72270cb2ecaf76c), [724b5143](https://github.com/ffunes/Omnibattery/commit/724b5143622d1d209b4041ebf86faffabe905cef), [b8f130c1](https://github.com/ffunes/Omnibattery/commit/b8f130c19ea0ff742dfffda624196584b97ad3cc), [2d908e85](https://github.com/ffunes/Omnibattery/commit/2d908e85263edb902bbb3a98223745a1419b22d0) |
| 7 | Une consommation exceptionnelle peut être annoncée pour une date, y compris en vacances. Seules les mesures réelles alimentent l’historique. | [42eb4bf9](https://github.com/ffunes/Omnibattery/commit/42eb4bf9bc54eeadccac8f4ec17b1f7b613a1ada) |
| 8 | La carte de chaque batterie estime la durée jusqu’au plafond de charge ou au seuil bas de décharge. Elle repart après une pause et tient compte des charges complètes Tempo et hebdomadaires. | [6ca0c2da](https://github.com/ffunes/Omnibattery/commit/6ca0c2dab50e9af954ddc70906e4048abef10ef3), [2e142e1f](https://github.com/ffunes/Omnibattery/commit/2e142e1ffc9952735c6185effb2b2bd831b2b369) |

## Annoncer une consommation exceptionnelle

Dans les outils de développement de Home Assistant, ouvrir **Actions** puis utiliser le mode YAML.
Cet exemple ajoute 4 kWh demain entre 18 h et 21 h, en heure locale.

```yaml
action: omnibattery.set_extra_consumption
data:
  date: "{{ (now() + timedelta(days=1)).date().isoformat() }}"
  energy_kwh: 4
  start_time: "18:00:00"
  end_time: "21:00:00"
```

L’énergie, comprise entre 0 et 100 kWh, s’applique à l’ensemble du logement.
Un nouvel appel pour la même date de début remplace le précédent.
Utiliser `energy_kwh: 0` pour l’annuler. Une fin antérieure au début correspond
au lendemain. Sans horaire, la prévision couvre la journée ou le reste de la
journée en cours. L’action invalide le plan existant et ne commande aucune batterie.

## Vérifier l’apprentissage

Le calcul utilise au moins trois sessions avec chacune 15 minutes admissibles
à pleine consigne, séparées d’au moins une heure. Il retient jusqu’à sept
sessions sur 30 jours et pondère leur médiane par la durée admissible.
Une baisse d’au moins 10 % par rapport à la puissance configurée peut allonger
la charge planifiée. Les limitations ponctuelles de l’installation, la montée
en puissance, les mesures périmées, la fin de charge et la pause VE sont écartées.

Les diagnostics exportés permettent de comparer les puissances retenues,
les délais de réponse (`power_timing`) et les rendements (`power_profile`).
Des séries vides sont normales au démarrage ou si le matériel ne fournit
pas les deux mesures nécessaires. Le temps restant est une estimation à la
puissance récente, sensible à la réduction de puissance en fin de charge.

## Mise à jour

Conserver le dépôt personnalisé `PCFiL/Omnibattery` et la branche `main`
dans HACS. Après mise à jour des fichiers, redémarrer Home Assistant et
actualiser le navigateur. Le domaine, la version de configuration 16, les
dépendances et la configuration HACS restent inchangés.

Sur une configuration avec heures creuses de 22 h à 6 h et charge
hebdomadaire le dimanche à 22 h 30, vérifier la reprise à 6 h, la pause VE
et la correspondance des capteurs L1, L2 et L3. Les plages horaires, seuils
de réserve et limites électriques déjà configurés restent en vigueur.
