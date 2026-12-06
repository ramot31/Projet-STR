# AI Smart Airport — Gestion intelligente des correspondances

Projet de systèmes temps réel de l’INSAT. Le programme simule un aéroport dans lequel des vols, des portes, des bus et des files de sécurité évoluent en même temps. Un modèle d’intelligence artificielle estime le risque qu’un groupe de passagers manque sa correspondance ; ce risque aide à organiser son traitement.

> **Périmètre :** les vols, les distances, les déplacements en bus et les notifications sont simulés. Le projet n’est pas connecté à un véritable aéroport.

## Sommaire

1. [Objectif et décisions](#objectif-et-décisions)
2. [Architecture](#architecture)
3. [Exemple de fonctionnement](#exemple-de-fonctionnement)
4. [Événements et réactions](#événements-et-réactions)
5. [Portes et distances](#portes-et-distances)
6. [Priorités IA et ordonnancement temps réel](#priorités-ia-et-ordonnancement-temps-réel)
7. [Intelligence artificielle](#intelligence-artificielle)
8. [Installation et compilation](#installation-et-compilation)
9. [Lancer une démonstration](#lancer-une-démonstration)
10. [Scénarios et paramètres](#scénarios-et-paramètres)
11. [Tests](#tests)
12. [Limites](#limites)
13. [Organisation du dépôt](#organisation-du-dépôt)

## Objectif et décisions

Un vol arrive en retard et certains de ses passagers doivent rejoindre un autre vol. Le retard, la distance à parcourir, l’attente au contrôle et la disponibilité des bus peuvent rendre la correspondance difficile. Le système cherche à limiter ce risque en décidant comment utiliser les ressources et dans quel ordre traiter les demandes.

| Décision | Responsable | Résultat attendu |
|---|---|---|
| Estimer le risque de correspondance manquée | B | Produire un score entre 0 et 1. |
| Déterminer l’ordre des vols prêts | C | Donner une priorité aux situations à risque dans le mode IA. |
| Réserver une porte d’arrivée | A | Choisir une porte libre proche de la correspondance. |
| Organiser la prise en charge | C, puis P | Envoyer le groupe à P et réserver un bus disponible. |
| Réagir à une évolution | A, B, C ou P selon l’événement | Actualiser les données, le risque et les priorités des travaux encore en attente. |

La priorité ne transporte pas elle-même les passagers : elle influence l’ordre des demandes de porte et des groupes en attente de bus. Un trajet déjà commencé n’est pas interrompu pour un autre groupe.

## Architecture

```text
Simulateur ──retard──> A ──données du vol──> B ──risque──> C
     │                 ▲                                    │
     │                 └─────────demande de porte───────────┤
     │                                                      │
     └──file / panne──> P ──contexte──> B                   │
                        ▲                                   │
                        └──────demande de transport─────────┘
                        └──────confirmation vers C──────────>
```

Les nœuds sont des processus distincts qui échangent des messages TCP. Par défaut, ils communiquent sur la même machine.

| Composant | Port | Responsabilités principales |
|---|---:|---|
| **A — vols et portes** | 5001 | Reçoit les retards, consulte les données des vols, attribue les portes et gère leur indisponibilité. |
| **B — IA** | 5002 | Utilise le modèle entraîné et le contexte au sol pour calculer le risque. |
| **C — décision** | 5003 | Classe les vols prêts, demande les portes et déclenche la prise en charge des groupes. |
| **P — passagers** | 5004 | Suit la sécurité et les bus, classe les groupes en attente et simule leur transport. |
| **Simulateur** | — | Lit un scénario et envoie les événements aux nœuds concernés. |

**Qui décide quoi ?** C décide de l’ordre des demandes de porte. A connaît l’état des portes et réserve une porte libre. B calcule un risque sans réserver de ressources. P gère les bus et les groupes en attente.

## Exemple de fonctionnement

Prenons le vol fictif **TU701**, avec 35 passagers en correspondance vers un vol partant de G20.

| Étape | Action |
|---:|---|
| 1 | Le simulateur annonce que TU701 a 20 minutes de retard. |
| 2 | A complète l’événement avec les données du vol et la distance entre les portes prévues. |
| 3 | B calcule un premier risque ; C classe le vol avec les autres vols prêts. |
| 4 | C demande une porte à A. A choisit la porte libre la plus proche de G20. |
| 5 | A consulte la distance de la porte attribuée vers G20 et demande à B un nouveau calcul. |
| 6 | C reçoit le risque actualisé, puis demande à P de prendre en charge le groupe. |
| 7 | P confirme la mise en attente, réserve un bus disponible, puis simule le trajet. |
| 8 | P signale la fin du trajet aux autres nœuds. |

Si G12 est disponible, la carte indique **450 m** vers G20. Si G12 est indisponible et que G15 est choisie, la distance utilisée devient **650 m**. Ces valeurs sont fictives et proviennent du fichier de distances du projet.

## Événements et réactions

Le système ne calcule pas seulement une liste de risques : il reçoit des événements et adapte certains traitements en cours.

```text
Événement → mise à jour de la situation → nouveau calcul si nécessaire
         → actualisation des priorités → action sur les ressources
```

| Événement | Destinataire | Réaction actuelle |
|---|---|---|
| `FLIGHT_DELAY` | A | A transmet le retard à B et C. Un nouveau retard pour un vol actif déclenche un nouveau calcul. |
| `GATE_UNAVAILABLE` | A | La porte est retirée du service. Si elle était attribuée à un vol actif, celui-ci attend une nouvelle porte. |
| `GATE_RELEASE` | A | Une porte est libérée et A réessaie les vols en attente. |
| `QUEUE_UPDATE` | P | P met à jour la file de sécurité et transmet le contexte à B. |
| `SECURITY_SLOWDOWN` | P | P modifie le facteur de ralentissement et recalcule l’attente estimée. |
| `BUS_BREAKDOWN` | P | P réduit la capacité de bus et transmet le nouveau contexte à B. |

### Exemple : la file de sécurité augmente

1. P reçoit la nouvelle longueur de la file et estime l’attente.
2. P transmet cette information à B.
3. B recalcule le risque des vols actifs dont il conserve les données.
4. C actualise les priorités à partir des résultats reçus.
5. Un vol qui attend une porte peut être reclassé chez A ; un groupe qui attend un bus peut être reclassé chez P.

Une augmentation de la file ne garantit pas mathématiquement que le score du modèle augmentera : le score dépend de toutes ses entrées.

### Exemple : le retard d’un vol augmente

Si TU701 passe de 20 à 30 minutes de retard, A conserve son identité et sa porte déjà attribuée, puis transmet le nouveau retard. B recalcule le risque avec la distance actuelle. C ajuste la priorité des actions encore en attente.

Les résultats sont versionnés pour éviter qu’une ancienne réponse remplace les données plus récentes. Le système ne réserve pas un deuxième bus si le groupe a déjà été envoyé ; un trajet terminé n’est pas relancé par un retard tardif.

### Si l’IA ne répond pas

C attend **300 ms par défaut** pour le résultat de B. Si le résultat initial ou celui d’un nouveau retard n’arrive pas, C applique une règle de repli locale basée sur le retard et le temps restant. Pour un recalcul après attribution de porte, il peut conserver le risque précédent.

Ce mécanisme évite de bloquer la décision initiale, mais ne garantit pas tous les recalculs ou toutes les relances pendant une panne prolongée de B.

## Portes et distances

Les données communes sont chargées par A au démarrage :

| Fichier | Contenu |
|---|---|
| [`scenarios/flights.csv`](scenarios/flights.csv) | Marge prévue, passagers en correspondance, porte d’arrivée prévue, porte du vol suivant et type d’avion. |
| [`scenarios/gate_distances.csv`](scenarios/gate_distances.csv) | Distances simulées entre paires de portes. |

La porte prévue sert au **premier calcul** : elle ne constitue pas une réservation. Pour attribuer une porte, A compare les distances des portes disponibles vers la porte du vol suivant et réserve la plus proche. À égalité, l’ordre interne des portes départage les choix.

| Exemple du catalogue | Distance vers G20 |
|---|---:|
| G12 → G20 | 450 m |
| G15 → G20 | 650 m |
| G18 → G20 | 850 m |

Les portes d’arrivée attribuables sont G12, G15 et G18. G20 est ici une porte de correspondance dans les données du scénario. Si aucune porte d’arrivée n’est libre, le vol attend. Une porte se libère sur événement explicite : il ne faut pas supposer une libération automatique à la fin du trajet.

Pour modifier les données, éditer les CSV puis **redémarrer A**. Pour indiquer d’autres fichiers, définir `AIRPORT_FLIGHTS_FILE` et `AIRPORT_GATE_DISTANCES_FILE` avant son lancement. Chaque porte d’arrivée disponible doit avoir une distance connue vers la porte de correspondance du vol.

## Priorités IA et ordonnancement temps réel

| Question | Mécanisme | Exemple |
|---|---|---|
| Quelle **tâche technique** doit être prioritaire ? | Priorités temps réel inspirées de **Deadline Monotonic (DM)**. | Une alerte avec échéance de 50 ms est prioritaire sur une inférence avec échéance de 200 ms. |
| Quel **vol ou groupe en attente** traiter d’abord ? | Politique fondée sur le risque IA, ou politique fixe pour comparaison. | Un groupe à risque 0,80 peut être choisi avant un groupe à 0,30. |

### Tâches principales

| Tâche | Fonction | Type | Période | Deadline indiquée |
|---|---|---|---:|---:|
| ALR | Alerte porte indisponible | Sporadique | — | 50 ms |
| T1 | Surveillance des vols | Périodique | 100 ms | 100 ms |
| T4 | Décision | Sporadique | — | 100 ms |
| T3 | Inférence IA | Sporadique | — | 200 ms |
| T2 | Surveillance du contexte passagers | Périodique | 500 ms | 500 ms |

Les variantes temps réel utilisent des priorités de threads inspirées de DM. Si `SCHED_FIFO` n’est pas autorisé, elles affichent un repli vers `SCHED_OTHER` avec `nice` : l’ordre strict des priorités n’est alors pas garanti. Une mesure observée ne prouve pas à elle seule le respect de toutes les deadlines.

### Ordre des vols et des bus

- **`--policy ai`** : C trie les vols prêts par risque décroissant. A et P peuvent réordonner les travaux encore en attente selon le risque actualisé.
- **`--policy fixed`** : la comparaison est basée sur l’ordre d’arrivée plutôt que sur le risque.
- C regroupe les vols prêts pendant une fenêtre de **20 ms par défaut** ; un vol arrivé plus tard ne passe pas rétroactivement avant une action déjà envoyée.
- P conserve les groupes dans sa file tant qu’un bus ne leur a pas été attribué. En mode IA, il choisit le risque le plus élevé ; à égalité, l’ordre d’attente est conservé.

Le dossier [`scheduler/`](scheduler/) contient une **simulation autonome** pour étudier RM, DM et EDF. Le moteur [`rt/`](rt/) est également une expérience autonome ; ses mesures ne sont pas celles du système distribué.

## Intelligence artificielle

Le nœud B utilise le modèle sauvegardé dans `ai/model/risk_model.joblib`. Il estime le risque de correspondance manquée à partir des variables du vol et du contexte au sol.

| Entrée | Signification |
|---|---|
| `delay_min` | Retard du vol. Le protocole transmet généralement `delay`, converti par B. |
| `scheduled_buffer_min` | Marge prévue entre l’arrivée et le départ du vol suivant. |
| `connecting_pax` | Nombre de passagers en correspondance. |
| `gate_distance_m` | Distance prévue ou distance de la porte attribuée vers la correspondance. |
| `security_wait_min` | Attente estimée au contrôle de sécurité. |
| `buses_available` | Nombre de bus libres communiqué par P. |
| `aircraft_type`, `weather`, `peak_hour` | Type d’avion, météo et indicateur d’heure de pointe. |

`delay_min` et `scheduled_buffer_min` sont obligatoires. Les autres valeurs absentes peuvent être remplacées par des valeurs par défaut du modèle, avec un avertissement dans le journal de B.

| Score reçu par C | Niveau |
|---:|---|
| inférieur à 0,35 | Faible |
| de 0,35 à moins de 0,85 | Moyen |
| de 0,85 à 1 | Critique |

Les données d’entraînement sont simulées. Le générateur se trouve dans `ai/generatorCSV.py`, la règle de génération de la cible dans `ai/label_rule.py`, et l’entraînement dans `ai/train_risk_model.ipynb`. Le modèle prédit un risque ; ce n’est ni une certitude sur le voyage ni une garantie de délai temps réel.

## Installation et compilation

Les commandes ci-dessous sont à lancer **depuis la racine du dépôt**, sous Linux ou dans un terminal Ubuntu sous WSL. Les ports locaux **5001 à 5004** doivent être libres.

### 1. Préparer les outils

Il faut notamment GCC, `make`, Python et le support des environnements virtuels. Sur Ubuntu, si ces outils manquent :

```bash
sudo apt update
sudo apt install build-essential python3 python3-venv
```

### 2. Préparer Python

```bash
python3 -m venv ai/.venv
source ai/.venv/bin/activate
python -m pip install -r ai/requirements.txt
```

Le fichier `ai/model/risk_model.joblib` doit être présent. Les versions des dépendances sont fixées dans `ai/requirements.txt` : le modèle doit être chargé avec des versions compatibles avec son entraînement.

### 3. Compiler

```bash
make
```

Cette commande crée les répertoires nécessaires et compile les programmes de base. **Elle ne lance pas les tests.** Pour compiler aussi les variantes temps réel et le travailleur C de B :

```bash
make bin/node_a_rt bin/node_c_rt bin/node_p_rt bin/libairport_t3.so
```

## Lancer une démonstration

### Démonstration racontée — une escale sous pression

Après l’installation et la compilation ci-dessus, lancer :

```bash
source ai/.venv/bin/activate
python demo/histoire.py
```

Le script lance les quatre nœuds **avec le véritable modèle IA** et raconte une
escale en plusieurs étapes : deux vols utilisent les ressources, une porte
devient indisponible, deux autres vols attendent, puis un retard et la file de
sécurité augmentent. Les portes se libèrent après la fin des trajets simulés.
Le script attend les événements réellement observés avant de poursuivre et
affiche les scores, attributions et confirmations renvoyés par les nœuds ; il
ne les prédéfinit pas. Les journaux complets sont conservés dans `logs/`.

TU704 arrive dans la file avant TU701. La démonstration affiche leurs risques
actualisés et montre quel vol reçoit la première porte libérée. En mode fixe,
l’ordre d’attente compte ; en mode IA, le risque est pris en compte. Les scores
et l’ordre observés dépendent du modèle et du déroulement effectif.

Le scénario utilise des données fictives et une horloge accélérée : il montre
des décisions de simulation, pas un service d’aéroport réel. La fin de chaque
escale et la libération de sa porte sont des événements déclenchés par le script
après le trajet simulé : le projet ne simule pas le décollage d’un avion. Un trajet dure
12 secondes réelles par défaut ; `--trip-ms 5000` le raccourcit. Pour comparer
l’ordre fixe à l’ordre IA, utiliser `python demo/histoire.py --policy fixed`.
Les ports 5001 à 5004 doivent être libres. Si le vrai modèle ne peut pas être
chargé ou exécuté, la démonstration s’arrête avec un message d’erreur.

### Option A — Script automatique

Après compilation des variantes temps réel et installation des dépendances Python :

```bash
source ai/.venv/bin/activate
python tests/lancer_demo.py --mode normal
```

Autres modes : `degrade` lance le scénario sans B ; `simultane` joue les incidents rapprochés ; `les-deux` joue les modes normal et dégradé. Le script crée des journaux dans `logs/` et n’utilise que les processus qu’il a lancés.

Le script demande des priorités temps réel. Si elles sont refusées, consulter les journaux pour voir le mode réellement utilisé. Pour les détails et les commandes avec privilèges, voir [le guide d’intégration](docs/INTEGRATION_RESEAU_RT.md).

### Option B — Lancement manuel

Ouvrir cinq terminaux Ubuntu/WSL à la racine du projet :

```bash
# Terminal 1 — nœud B
source ai/.venv/bin/activate
python ai/node_b.py
```

```bash
# Terminal 2 — nœud C, politique IA
./bin/node_c --policy ai
```

```bash
# Terminal 3 — nœud P
./bin/node_p
```

```bash
# Terminal 4 — nœud A
./bin/node_a
```

```bash
# Terminal 5 — envoi du scénario
./bin/simulator --scenario scenarios/demo_tu701.txt
```

Lire les journaux des quatre nœuds pour suivre les messages. Arrêter les nœuds avec `Ctrl+C` dans leurs terminaux. Pour comparer avec l’ordre d’arrivée, lancer C avec `--policy fixed`.

## Scénarios et paramètres

| Scénario | Utilité |
|---|---|
| `scenarios/demo_tu701.txt` | Porte G12 indisponible, file de sécurité et retard de TU701. |
| `scenarios/multi_flights.txt` | Trois vols rapprochés pour observer l’ordre de traitement. |
| `scenarios/incidents_simultanes.txt` | Panne de porte, panne de bus, file de sécurité et trois retards. |
| `scenarios/surcharge.txt` | Quatre vols, avec possibilité de multiplier les événements. |

Les événements du simulateur utilisent le format :

```text
temps_en_secondes ; nœud_cible ; TYPE ; clé=valeur,clé=valeur
```

Exemple de deux annonces successives pour un même vol :

```text
0 ; A ; FLIGHT_DELAY ; flight=TU701,delay=20
1 ; A ; FLIGHT_DELAY ; flight=TU701,delay=30
```

L’effet du second événement dépend du stade atteint par le groupe : un travail en attente peut être reclassé, tandis qu’un trajet terminé n’est pas relancé. Pour observer plus facilement un trajet en cours, on peut lancer P avec `--trip-ms 5000`.

```bash
# Changer des valeurs sans recompiler
./bin/simulator --scenario scenarios/demo_tu701.txt --set TU701.delay=25 --set queue=150

# Multiplier les retards pour un essai de charge
./bin/simulator --scenario scenarios/surcharge.txt --load 5
```

| Paramètre | Programme | Effet |
|---|---|---|
| `--policy ai\|fixed` | C | Choisit la politique IA ou l’ordre fixe. |
| `--timeout-ms N` | C | Délai d’attente du résultat IA ; 300 ms par défaut. |
| `--window-ms N` | C | Fenêtre de regroupement ; 20 ms par défaut. |
| `--trip-ms N` | P | Durée simulée du trajet en bus. |
| `--bus-timeout-ms N` | P | Limite facultative d’attente d’un bus ; attente sans limite par défaut. |
| `--set [VOL.]clé=valeur` | Simulateur | Remplace une valeur du scénario ou ajoute une valeur spécifique à un vol. |
| `--load K` | Simulateur | Multiplie les événements de retard avec des identifiants de copie. |

## Tests

Les tests réseau démarrent des processus et utilisent les ports locaux du projet. Les lancer depuis la racine, avec les ports libres.

```bash
# Tests de base : ressources, temps réel, protocole et repli
make test

# Réseau, nœud A et doublons de groupes
make test_net test_node_a test_duplicate_group

# Modèle et contrat de B ; nécessite les dépendances Python
python -m unittest tests.test_ai_contract

# Système distribué avec et sans B ; nécessite le modèle et ses dépendances
python tests/test_distributed.py
```

Tests des décisions et des réactions :

```bash
python tests/test_gate_recalculation.py
python tests/test_delay_recalculation.py
python tests/test_context_loop.py
```

Ces tests vérifient notamment les changements de porte, un nouveau retard, les réponses reçues dans le désordre, les groupes en attente et une panne d’IA. **Les tests intégrés de la boucle utilisent un prédicteur déterministe de test**, pas le modèle IA entraîné ; ils vérifient le flux et les décisions, pas la qualité statistique du modèle.

Pour l’étude autonome des politiques d’ordonnancement :

```bash
python -m unittest scheduler.test_scheduler
python -m scheduler.run_experiments
```

La seconde commande régénère des résultats dans `scheduler/results/`. Pour la comparaison des threads à priorités fixes et IA, voir `make rt-compare` et [la documentation du moteur RT](docs/MEMBER3_RT.md).

## Limites

| Sujet | Limite actuelle |
|---|---|
| **Données** | Vols, portes et distances de démonstration ; données d’entraînement synthétiques. |
| **Bus** | P réserve actuellement un bus par groupe ; le trajet est simulé. |
| **Trajet déjà commencé** | Un changement ultérieur ne réoriente pas automatiquement le trajet en cours. |
| **Panne IA** | Le repli local permet de continuer certaines décisions, mais les recalculs et relances dépendant de B ne sont pas garantis. |
| **Fiabilité** | Les caches sont bornés et en mémoire ; ils ne garantissent pas une exécution unique après redémarrage. |
| **Réseau** | TCP et les mesures locales ne garantissent pas les deadlines. Le déploiement sur plusieurs machines n’a pas été validé par les essais locaux décrits. |
| **Temps réel** | WSL et les droits disponibles influencent l’ordonnancement et les mesures. Une mesure observée n’est pas une borne garantie. |
| **Transport réel** | Aucun bus réel, SMS ou service opérationnel de notification n’est commandé. |

## Organisation du dépôt

```text
Projet-STR/
├── ai/          Modèle, données, entraînement et nœud B
├── common/      Types, protocole, réseau et règle de repli
├── node_a/      Vols et portes
├── node_c/      Décision et ordre de traitement
├── node_p/      Passagers, bus et synchronisation
├── rt/          Moteur autonome de tâches POSIX
├── scheduler/   Simulation RM, DM et EDF
├── sim/         Simulateur d’événements
├── scenarios/   Données communes et scénarios
├── tests/       Tests unitaires et d’intégration
├── benchmarks/  Mesures réseau
└── docs/        Guides et résultats techniques
```

Documents complémentaires : [intégration distribuée et temps réel](docs/INTEGRATION_RESEAU_RT.md), [étude des tâches RT](docs/MEMBER3_RT.md), [étude RM/DM/EDF](docs/MEMBER5_REPORT.md) et [réseau](docs/MEMBER6_NETWORK.md).

## Travail en équipe

- La branche `main` est protégée : y intégrer du code qui compile.
- Utiliser une branche par partie, par exemple `m2-ia` ou `m6-network`.
- Prévenir l’équipe avant de modifier les contrats communs dans `common/`.
- Utiliser des messages de commit courts et explicites, par exemple `m4: ajout de la réservation de porte`.

## Interface visuelle de démonstration (Tour de Contrôle)

Une interface mono-page (`tests/airport_ui.py`) permet de visualiser en direct l'arrivée des vols, les incidents (porte HS, pluie, heure de pointe, file de sécurité, panne de bus), les prédictions de B, l'attribution des portes et l'allocation des bus. Elle s'appuie directement sur `tests/run_scenario_cli.py` (qui lance les vrais nœuds `A`, `B`, `C`, `P` et le simulateur, et compile automatiquement avec `make` si besoin).

### Prérequis (Linux / Ubuntu WSL)

1. Vérifier que les ports **5001 à 5004** (et **8765** pour l'interface) sont libres.
2. Activer l'environnement virtuel Python contenant les dépendances de `ai/requirements.txt` (nécessaire pour que le nœud B charge `ai/model/risk_model.joblib`) :

```bash
python3 -m venv ai/.venv
source ai/.venv/bin/activate
python -m pip install -r ai/requirements.txt
```

### Lancement

1. Tester d'abord en ligne de commande (optionnel) :

```bash
python3 tests/run_scenario_cli.py
```

2. Lancer l'interface visuelle :

```bash
python3 tests/airport_ui.py
```

3. Ouvrir **`http://127.0.0.1:8765`** dans le navigateur, choisir le scénario (ex. `Scénario dynamique (complet)`) et cliquer sur **▶ Lancer le scénario**.
