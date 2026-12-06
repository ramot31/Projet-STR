# Architecture distribuee et communication du membre 6

## Architecture

Le simulateur envoie les evenements de vols au noeud A et les evenements de
securite ou de bus au noeud P. A transmet une copie du retard a C et les
variables disponibles a B. B calcule le risque et l'envoie a C. C demande une
porte a A puis, apres attribution, le traitement du groupe a P ; A et P repondent a C. Chaque noeud
est un processus independant. Les portes appartiennent a A, les bus a P :
leurs protections sont locales et utilisees via le module de ressources M4.

## Noeud A et protocole

A enregistre les retards, transmet les evenements et leur `src_ts`, marque les
portes indisponibles et repond `GATE_ASSIGNED` avec une porte ou `NONE`. En cas
de `NONE`, le vol reste en attente ; apres `GATE_RELEASE gate=...`, A reessaie
et transmet une nouvelle attribution a C. Aucune liberation automatique ne
doit etre supposee : le simulateur ou le systeme doit envoyer cet evenement.
La variante `node_a_rt` utilise T1 toutes les 100 ms et une file de transmission
separee. Les buffers sont bornes : une file pleine rejette l'evenement avec une
trace ; cela n'assure pas une livraison garantie. La sortie du programme
presente les mesures T1 en fin d'execution normale.

Le protocole est celui du projet : une ligne UTF-8 de la forme
`id;type;origine;timestamp_ns;cle=valeur,...`, terminee par un saut de ligne.
Les types sont numeriques conformement a `common/protocol.h`. Les noeuds C
utilisent des entiers pour lire `src_ts` sans arrondi en virgule flottante.

TCP a ete retenu pour transporter les evenements en ordre sur une connexion et
beneficier de la fiabilite du flux. Cela ne garantit ni une deadline ni le
traitement par l'application : un succes de `net_send` signifie seulement que
les octets ont ete transmis au systeme local. `GATE_ASSIGNED` et `ACK` sont
des reponses metier, pas un accuse universel pour tous les messages.

La bibliotheque C delimite les lignes, reassemble les fragments et rejette
les trames trop longues ou incompletes. Elle gere les envois partiels, fixe des
timeouts de 1 s, et tente une connexion au plus trois fois avec 20 ms entre
les tentatives. Une interruption apres envoi partiel reste ambigue et n'est pas
rejouee automatiquement. Les identifiants sont locaux aux processus et
recommencent apres redemarrage : aucune garantie generale d'exactement une
execution n'est implementee. P reconnait les demandes `TRAITER_GROUPE` repetees
grace a leur origine, identifiant et horodatage ; il rejoue l'ACK deja produit
sans reserver un autre bus. Sa memoire est limitee a 512 entrees, ne survit pas
au redemarrage et les anciennes entrees peuvent etre evincees. Les autres
messages C sont dedupliques dans un cache de 1024 entrees par processus ; B
utilise un cache similaire. A renvoie la meme porte pour un vol deja attribue.
Ces caches ne constituent pas une garantie de traitement exactement une fois :
ils sont volatils, bornes et certains echecs de transmission restent ambigus.
Une connexion inactive plus d'une
seconde est fermee ; l'expediteur doit en ouvrir une autre.

Les horodatages `src_ts` utilisent l'horloge murale `CLOCK_REALTIME`. Les
differences entre machines ne sont interpretable que si leurs horloges sont
synchronisees et si l'erreur de synchronisation est connue. Les durees locales
du moteur RT utilisent une horloge monotone. Sur une seule machine, une
correction de l'horloge murale peut aussi affecter les calculs de bout en bout
existants ; elle ne doit pas etre assimilee a une garantie temps reel.
Les envois C utilisent actuellement un seul `AIRPORT_HOST` pour toutes les
destinations, avec des ports differents : la repartition de chaque noeud sur
une machine distincte necessite une configuration d'adresse par destination
et n'a pas ete validee par les essais locaux.

## Mode degrade

C attend le resultat de B pendant 300 ms apres la reception du retard, puis
applique la regle de repli de M1. Les essais d'integration sous WSL ont
confirme que la porte et le bus sont attribues lorsque B est arrete. Le temps
de 300 ms ne borne pas le delai depuis le simulateur : T1 et les communications
avant C ajoutent leur propre attente. B mesure le calcul et le passage du
callback Python, y compris une attente eventuelle du GIL ; cette mesure ne
comprend ni les communications ni la decision.

## Mesure reseau reproductible

```bash
make bin/network_echo test_net
python3 benchmarks/network_benchmark.py --out logs/network_nouvel_essai --seconds 3
python3 benchmarks/network_repeats.py --out logs/network_trois_series --runs 3 --seconds 3
```

Chaque dossier de sortie doit etre nouveau. Les series repetees sont executees
sequentiellement et leurs fichiers individuels sont conserves. Un processus Python envoie sur une
connexion TCP persistante ; un serveur C utilisant `common/net.c` renvoie
chaque ACK sur une nouvelle connexion TCP. Le RTT mesure comprend ces deux
trajets et le traitement de l'echo, ainsi que la gestion de l'ACK Python. Il
n'inclut ni inference IA, ni decision, ni attribution reelle. Les envois non
confirmes sont comptes apres cinq secondes d'attente ; ils ne prouvent pas a
eux seuls une perte definitive. Les CSV donnent le detail des temps et les
compteurs ; le SVG montre le RTT moyen. `environment.txt` decrit le contexte.

Trois series successives locales sous WSL2, trois secondes par charge, mesurees
apres ajout de la deduplication, sont dans `logs/network_repeats_final_20261129_01`.
Le RTT moyen ci-dessous est la moyenne des
trois moyennes par serie ; le maximum est le plus grand RTT observe :

| Cible (msg/s) | Envoyes | ACK distincts | Non confirmes | RTT moyen | RTT max | Debit ACK |
|---:|---:|---:|---:|---:|---:|---:|
| 10 | 90 | 90 | 0 | 0,787 ms | 2,054 ms | 10,0/s |
| 100 | 900 | 900 | 0 | 0,755 ms | 10,589 ms | 100,0/s |
| 1000 | 9000 | 9000 | 0 | 0,627 ms | 47,940 ms | 996,9/s |

Aucun doublon d'ACK n'a ete observe dans ces series. Il s'agit d'essais courts
sur une boucle locale, et non de mesures entre machines. La baisse du RTT moyen
a 1000/s ne demontre pas que la charge ameliore le reseau ; le maximum de
47,940 ms a 1000/s montre egalement que la moyenne masque des variations.

## Edge et cloud et limites

Le calcul d'inference et la decision sont executes localement, afin d'eviter
une dependance au trajet vers un service distant pendant la decision. Le modele
peut etre entraine hors ligne puis deploie localement ; ce depot ne constitue
pas une infrastructure cloud operationnelle. La prediction reste probabiliste,
et aucune deadline distribuee n'est garantie par TCP ou par l'IA.

Les variantes A et P utilisent les calculs de priorite de M3/M5 pour les threads
de recherche de porte et de groupe ; P trie les groupes en attente par risque en
politique IA, avec FIFO en cas d'egalite. Le chemin et la
notification sont simules, sans service reel de notification des passagers. B
peut executer le modele dans un thread POSIX C avec `--c-t3` et demander
SCHED_FIFO 70 avec `--rt-priority` ; il ne s'agit pas de la fonction `ai_main`
autonome de M3. Les resultats doivent mentionner le mode d'ordonnancement
effectivement affiche, ainsi que les limites de WSL2 et du multiprocesseur.
La comparaison de charge reseau ne remplace pas une mesure de bout en bout ni
une etude sous pannes et surcharge.
