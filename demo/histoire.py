#!/usr/bin/env python3
"""Une histoire d'aeroport : vrais noeuds, vrai modele, evenements observes.

Le programme joue le role de source d'evenements. Il ne produit pas de scores
ni de portes : les decisions affichees viennent des journaux des noeuds.
"""
import argparse
import itertools
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PORTS = {"A": 5001, "B": 5002, "C": 5003, "P": 5004}


class Journal:
    def __init__(self, label, process, folder):
        self.label, self.process = label, process
        self.lines, self.condition = [], threading.Condition()
        self.path = folder / f"{label}.log"
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        with self.path.open("w", encoding="utf-8") as output:
            for line in self.process.stdout:
                output.write(line); output.flush()
                with self.condition:
                    self.lines.append(line.rstrip())
                    self.condition.notify_all()
        with self.condition:
            self.condition.notify_all()

    def mark(self):
        with self.condition:
            return len(self.lines)

    def wait(self, pattern, start=0, timeout=25):
        regex = re.compile(pattern)
        deadline = time.monotonic() + timeout
        with self.condition:
            while True:
                for line in self.lines[start:]:
                    match = regex.search(line)
                    if match:
                        return line, match
                if self.process.poll() is not None:
                    raise RuntimeError(f"Le nœud {self.label} s'est arrêté ; consulter {self.path}.")
                left = deadline - time.monotonic()
                if left <= 0:
                    raise RuntimeError(f"Événement attendu absent dans {self.label} : {pattern}. Voir {self.path}.")
                self.condition.wait(min(left, 0.25))


def check_prerequisites():
    if sys.platform != "linux":
        raise RuntimeError("Cette démonstration nécessite Linux ou un terminal Ubuntu sous WSL.")
    paths = [ROOT / "bin" / name for name in ("node_a_rt", "node_c_rt", "node_p_rt", "libairport_t3.so")]
    missing = [str(p.relative_to(ROOT)) for p in paths if not p.is_file()]
    if missing:
        raise RuntimeError("Binaires absents : " + ", ".join(missing) +
                           ". Compiler avec : make bin/node_a_rt bin/node_c_rt bin/node_p_rt bin/libairport_t3.so")
    if not (ROOT / "ai/model/risk_model.joblib").is_file():
        raise RuntimeError("Modèle IA absent : ai/model/risk_model.joblib")
    for name, port in PORTS.items():
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
            except OSError as exc:
                raise RuntimeError(f"Le port {port} du nœud {name} est occupé. Arrêter le processus concerné avant la démonstration.") from exc
    # Tester le modele reel, y compris predict_proba, avant de lancer les noeuds.
    sys.path.insert(0, str(ROOT / "ai"))
    try:
        from predict import predict
        predict({"delay_min": 20, "scheduled_buffer_min": 55, "connecting_pax": 35,
                 "gate_distance_m": 450, "security_wait_min": 5, "buses_available": 2,
                 "aircraft_type": "medium", "weather": "normal", "peak_hour": 0})
    except Exception as exc:
        raise RuntimeError("Le véritable modèle IA ne peut pas être utilisé : " + str(exc) +
                           ". Activer un environnement compatible avec ai/requirements.txt.") from exc


def ready(port, process, journal):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Le nœud {journal.label} s'est arrêté au démarrage ; voir {journal.path}.")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"Le port {port} n'est pas prêt ; voir {journal.path}.")


def tell(title, explanation):
    print(f"\n{title}\n  {explanation}", flush=True)


def observed(node, line):
    print(f"  Observé [{node}] : {line}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trip-ms", type=int, default=12000,
                        help="durée réelle d'un trajet simulé en ms, 12000 par défaut")
    parser.add_argument("--policy", choices=("ai", "fixed"), default="ai")
    args = parser.parse_args()
    if args.trip_ms < 3000:
        parser.error("--trip-ms doit être au moins 3000 pour laisser le temps aux événements de se produire")
    check_prerequisites()
    logdir = ROOT / "logs"
    logdir.mkdir(exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="histoire_", dir=logdir))
    env = os.environ.copy()
    env.update(AIRPORT_HOST="127.0.0.1", PYTHONDONTWRITEBYTECODE="1",
               OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
    processes, journals = [], {}
    start_time = time.monotonic()
    sequence = itertools.count(1)
    event_log = (folder / "evenements.log").open("w", encoding="utf-8")

    def start(label, command):
        process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1)
        processes.append(process)
        journals[label] = Journal(label, process, folder)
        ready(PORTS[label], process, journals[label])

    def emit(node, kind, payload):
        stamp = time.time_ns()
        line = f"{next(sequence)};{kind};SIM;{stamp};{payload}\n"
        with socket.create_connection(("127.0.0.1", PORTS[node]), timeout=2) as conn:
            conn.sendall(line.encode("utf-8"))
        event_log.write(f"+{time.monotonic() - start_time:.3f}s -> {node}: {line}"); event_log.flush()

    def get(node, pattern, mark=0, timeout=25):
        line, match = journals[node].wait(pattern, mark, timeout)
        observed(node, line)
        return match

    try:
        print("\n=== AI SMART AIRPORT — UNE ESCALE SOUS PRESSION ===", flush=True)
        print("Simulation accélérée et données fictives. Les scores et décisions ci-dessous sont ceux des vrais nœuds.", flush=True)
        print(f"Politique : {args.policy} | durée d'un trajet simulé : {args.trip_ms / 1000:.1f} s", flush=True)
        start("B", [sys.executable, "-u", str(ROOT / "ai/node_b.py"), "--c-t3", "--rt-priority"])
        start("C", [str(ROOT / "bin/node_c_rt"), "--policy", args.policy, "--timeout-ms", "5000"])
        start("P", [str(ROOT / "bin/node_p_rt"), "--trip-ms", str(args.trip_ms)])
        start("A", [str(ROOT / "bin/node_a_rt")])
        print("Les quatre nœuds sont prêts. Les priorités système effectives figurent dans leurs journaux.", flush=True)

        tell("1. Début de l'escale", "Une restriction technique réduit la flotte de cinq à deux bus. La file de sécurité compte 50 personnes.")
        mark_p = journals["P"].mark(); mark_b = journals["B"].mark()
        emit("P", 4, "buses=2")
        get("P", r"PANNE DE BUS : capacite 2 bus", mark_p)
        get("B", r"Contexte mis à jour.*buses_available.*['\"]2['\"]", mark_b)
        mark_p = journals["P"].mark(); mark_b = journals["B"].mark()
        emit("P", 3, "queue=50")
        get("P", r"FILE DE SECURITE : 50 personnes", mark_p)
        get("B", r"Contexte mis à jour.*security_wait_min.*['\"]5\.0['\"]", mark_b)

        gates = {}
        for index, (flight, delay, passengers) in enumerate((("TU702", 5, 12), ("TU703", 15, 20)), 1):
            tell(f"2.{index} Prise en charge de {flight}", f"Le vol annonce {delay} min de retard ; {passengers} passagers ont une correspondance.")
            mark_c = journals["C"].mark(); mark_p = journals["P"].mark()
            emit("A", 1, f"flight={flight},delay={delay}")
            get("C", rf"RECU RISK_RESULT {flight} risque=[0-9.]+", mark_c)
            gates[flight] = get("C", rf"RECU GATE_ASSIGNED {flight} -> porte (G\d+)", mark_c).group(1)
            get("P", rf"GROUPE {flight} .*bus \d+ obtenu", mark_p)

        tell("3. Une porte devient inutilisable", "G18 est retirée du service. Les deux autres portes sont déjà attribuées aux vols en cours.")
        mark_a = journals["A"].mark(); emit("A", 2, "gate=G18")
        get("A", r"GATE_UNAVAILABLE G18 : OK", mark_a)

        tell("4. Arrivée de TU704", "TU704 annonce 10 min de retard et transporte 8 passagers en correspondance. Aucune porte n'est libre.")
        mark_c = journals["C"].mark(); emit("A", 1, "flight=TU704,delay=10")
        get("C", r"RECU RISK_RESULT TU704 risque=[0-9.]+", mark_c)
        get("C", r"RECU GATE_ASSIGNED TU704 -> porte NONE", mark_c)

        tell("4.1 Un autre vol attend", "TU701 annonce 20 min de retard et transporte 35 passagers en correspondance. Il attend à son tour une porte.")
        mark_c = journals["C"].mark(); emit("A", 1, "flight=TU701,delay=20")
        get("C", r"RECU RISK_RESULT TU701 risque=[0-9.]+", mark_c)
        get("C", r"RECU GATE_ASSIGNED TU701 -> porte NONE", mark_c)

        tell("5. La situation se dégrade", "Le retard de TU701 passe à 30 min, puis la file de sécurité atteint 150 personnes.")
        mark_a = journals["A"].mark(); mark_c = journals["C"].mark()
        emit("A", 1, "flight=TU701,delay=30")
        get("A", r"NOUVEAU RETARD TU701 retard=30", mark_a)
        get("C", r"RECU FLIGHT_DELAY TU701 retard=30", mark_c)
        get("C", r"RISQUE ACTUALISE TU701.*risque=[0-9.]+", mark_c)
        mark_p = journals["P"].mark(); mark_c = journals["C"].mark(); mark_a = journals["A"].mark()
        emit("P", 3, "queue=150")
        get("P", r"FILE DE SECURITE : 150 personnes", mark_p)
        get("C", r"CONTEXTE : risque actualise TU701 risque=[0-9.]+", mark_c)
        get("C", r"CONTEXTE : risque actualise TU704 risque=[0-9.]+", mark_c)
        get("A", r"PRIORITE ACTUALISEE TU701 risque=[0-9.]+", mark_a)
        get("A", r"PRIORITE ACTUALISEE TU704 risque=[0-9.]+", mark_a)

        tell("6. Une porte se libère", f"Après le trajet de TU702, la simulation suppose son escale terminée et déclenche la libération de {gates['TU702']}.")
        get("C", r"RECU GROUP_ARRIVED TU702", timeout=max(25, args.trip_ms / 1000 + 10))
        mark_a = journals["A"].mark(); mark_c = journals["C"].mark(); mark_p = journals["P"].mark()
        emit("A", 12, f"gate={gates['TU702']}")
        get("A", rf"GATE_RELEASE {gates['TU702']} : OK", mark_a)
        chosen = get("C", rf"RECU GATE_ASSIGNED (TU701|TU704) -> porte {gates['TU702']}", mark_c).group(1)
        other = "TU704" if chosen == "TU701" else "TU701"
        print(f"  {chosen} reçoit la première porte libérée ; {other} attend encore.", flush=True)
        get("P", rf"GROUPE {chosen} .*bus \d+ obtenu", mark_p)

        tell("6.1 La deuxième porte se libère", f"La simulation suppose aussi l'escale de TU703 terminée et libère {gates['TU703']} pour le vol restant.")
        get("C", r"RECU GROUP_ARRIVED TU703", timeout=max(25, args.trip_ms / 1000 + 10))
        mark_a = journals["A"].mark(); mark_c2 = journals["C"].mark(); mark_p2 = journals["P"].mark()
        emit("A", 12, f"gate={gates['TU703']}")
        get("A", rf"GATE_RELEASE {gates['TU703']} : OK", mark_a)
        get("C", rf"RECU GATE_ASSIGNED {other} -> porte {gates['TU703']}", mark_c2)
        get("P", rf"GROUPE {other} .*bus \d+ obtenu", mark_p2)

        tell("7. Fin de la prise en charge", "P signale la fin du trajet simulé. Les nœuds gardent les détails des décisions dans leurs journaux.")
        for flight in ("TU701", "TU704"):
            get("C", rf"RECU GROUP_ARRIVED {flight}", mark_c, timeout=max(25, args.trip_ms / 1000 + 10))
        print("\nDémonstration terminée : les actions observées proviennent des processus A, B, C et P.", flush=True)
        print("Le risque indique une estimation ; il ne prouve pas que les passagers ont réellement pris leur correspondance.", flush=True)
        return 0
    finally:
        for process in reversed(processes):
            if process.poll() is None: process.terminate()
        for process in reversed(processes):
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait()
        for journal in journals.values():
            journal.thread.join(timeout=3)
        event_log.close()
        print(f"\nJournaux complets : {folder}", flush=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"\nDémonstration interrompue : {exc}", file=sys.stderr)
        raise SystemExit(1)
