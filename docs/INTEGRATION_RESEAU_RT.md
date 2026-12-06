# Integration des noeuds et des mesures temps reel sous WSL

Cette variante experimentale conserve quatre processus : A possede les portes,
B calcule le risque, C decide, et P gere les bus et la file de securite.
Elle ne lance pas `rt_engine` en parallele : celui-ci reste une simulation autonome.

## Compilation

Dans Ubuntu WSL, depuis la racine du projet :

```bash
make bin/simulator bin/node_a_rt bin/node_c_rt bin/node_p_rt bin/libairport_t3.so
```

Installer les dependances Python du noeud B dans un environnement virtuel selon
`ai/requirements.txt`. Le modele doit etre charge avec les versions indiquees.

## Demarrage manuel

Utiliser quatre terminaux Ubuntu WSL, depuis la racine du projet. Activer
l'environnement virtuel Python dans le terminal de B :

```bash
# Terminal 1
python ai/node_b.py --rt-priority --c-t3
# Terminal 2
./bin/node_c_rt
# Terminal 3
./bin/node_p_rt
# Terminal 4
./bin/node_a_rt
```

Dans un cinquieme terminal :

```bash
./bin/simulator --scenario scenarios/demo_tu701.txt
```

La sortie de B indique `T3 calcul` : ce temps ne comprend pas la reception ni
l'envoi reseau ; en mode C, il inclut le callback Python et son attente eventuelle
du verrou GIL. A l'arret, A et P
affichent leurs mesures periodiques T1 et T2 ; C affiche ses mesures T4. T2
observe l'etat de P : les evenements et les reservations restent geres par P.
Pour arreter les noeuds, utiliser Ctrl+C dans chaque terminal.

## Tests automatiques

Apres compilation et activation de l'environnement Python :

Pour jouer le scenario de demonstration avec puis sans le noeud B, et afficher
un bilan simple avec les journaux de chaque noeud :

```bash
sudo /chemin/vers/venv/bin/python tests/lancer_demo.py
```

Le script ne demarre pas si un port du projet est deja occupe. Il ne ferme que
les processus qu'il a lui-meme lances. L'option `--mode normal` ou
`--mode degrade` permet de ne jouer qu'un seul scenario. Pour tester une panne
de porte, une panne de bus et trois retards a la meme date simulee :

```bash
sudo /chemin/vers/venv/bin/python tests/lancer_demo.py --mode simultane
```

Le fichier `scenarios/incidents_simultanes.txt` decrit ce cas. Les trois retards
ont la meme date prevue, mais le simulateur les transmet successivement par TCP ;
il ne garantit pas une reception exactement simultanee. G15 est liberee ensuite :
le vol qui avait recu `NONE` est reaffecte, puis son groupe est pris en charge.
Avec une premiere version de C qui attendait chaque porte avant de continuer,
un essai a observe deux depassements T4 (134,68 et 195,41 ms). Cette attente a
ete retiree. Dans l'essai suivant, les trois valeurs observees etaient 14,08,
26,84 et 29,28 ms ; un autre essai a donne 23,36, 18,59 et 24,74 ms. Il s'agit
d'observations sous WSL2, pas d'une garantie pour toutes les charges.

Pour les tests de developpement :

```bash
AIRPORT_TEST_NODE_A=./bin/node_a_rt \
AIRPORT_TEST_NODE_P=./bin/node_p_rt \
AIRPORT_TEST_NODE_C=./bin/node_c_rt AIRPORT_TEST_B_RT=1 AIRPORT_TEST_B_C_T3=1 \
python tests/test_distributed.py
python tests/test_ai_contract.py
make test_net test_duplicate_group test_priority_groups
```

Les ports 5001 a 5004 doivent etre libres. Le premier test demarre et arrete
ses propres processus, avec puis sans B. Les valeurs observees dependent de
la machine et ne sont pas des bornes garanties.

## Limites actuelles

- T1 et T2 utilisent le moteur periodique de M3 ; T4 utilise son thread et ses
  mesures dans C. Les evenements de P sont toujours traites par P a reception.
- Avec `--c-t3`, un thread POSIX cree en C execute le vrai modele via un
  callback Python. `--rt-priority` lui demande la priorite FIFO 70 ; un refus
  est journalise. C'est une adaptation du role de T3 au service B, pas une
  execution de la fonction autonome `ai_main` de M3. Les threads internes
  eventuels des bibliotheques du modele ne recoivent pas cette priorite.
- C transmet risque, politique et rang a A et P. A lance un thread de recherche
  de porte ; apres attribution effective, P lance un thread de groupe avec les
  priorites M3/M5. Le trajet est simule et `GROUP_ARRIVED` signale une
  notification simulee, sans SMS ni service de passagers reel. La file de P
  choisit le risque le plus eleve en politique IA (FIFO a egalite) tant que le
  bus n'est pas attribue. Les trajets deja lances ne sont pas preemptes.
- L'alerte de porte indisponible est deposee dans une file dediee et traitee
  par le thread ALR, avec mesure locale depuis la reception et deadline 50 ms.
  Une porte non disponible est indiquee par `NONE` ; A la reessaie ensuite.
  Une porte occupee ne se libere qu'apres un evenement explicite `GATE_RELEASE`.
- Sans droits temps reel, les variantes C utilisent le repli `SCHED_OTHER` et
  `nice`, affiche au demarrage. Le succes de SCHED_FIFO depend des droits du
  systeme et doit etre verifie dans les journaux de chaque noeud.
- Les durees `IA(ms)` affichees par C incluent le passage dans T1 et le reseau :
  elles ne mesurent pas uniquement l'inference. La duree T4 distribuee inclut
  la fenetre de regroupement et l'envoi de la demande a A ; la demande a P est
  declenchee plus tard, apres l'attribution effective d'une porte.
- Les tests ne garantissent pas le comportement sous surcharge, la fiabilite
  des retransmissions ou le respect des deadlines dans tous les cas.
