"""Lance et controle la demonstration avec les quatre vrais noeuds sous WSL.

Par defaut, execute deux scenarios : avec B puis sans B. Ne touche jamais aux
processus deja en cours. Les ports 5001 a 5004 doivent etre libres.
"""
import argparse
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PORTS = {"A": 5001, "B": 5002, "C": 5003, "P": 5004}
ENV = os.environ.copy()
ENV["AIRPORT_HOST"] = "127.0.0.1"
ENV["PYTHONDONTWRITEBYTECODE"] = "1"


def check_ports():
    for name, port in PORTS.items():
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError as exc:
                raise RuntimeError(
                    f"Port {port} ({name}) deja utilise. Arretez les noeuds deja ouverts "
                    "avec Ctrl+C dans leurs terminaux, puis relancez le test."
                ) from exc


def wait_ready(name, process, port):
    limit = time.monotonic() + 30
    while time.monotonic() < limit:
        if process.poll() is not None:
            raise RuntimeError(f"Le noeud {name} s'est arrete au demarrage ; consulter son journal.")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"Le noeud {name} ne repond pas sur le port {port} apres 30 s.")


def stop_started(process):
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)


def run_case(name, out):
    print(f"\n--- {name.upper()} ---", flush=True)
    check_ports()
    folder = out / name
    folder.mkdir()
    running = []
    files = []

    def start(label, args):
        stream = (folder / f"{label}.log").open("w", encoding="utf-8")
        files.append(stream)
        process = subprocess.Popen(args, cwd=ROOT, env=ENV, stdout=stream,
                                   stderr=subprocess.STDOUT)
        running.append(process)
        return process

    try:
        if name != "degrade":
            b = start("B", [sys.executable, "-u", str(ROOT / "ai/node_b.py"), "--rt-priority", "--c-t3"])
            wait_ready("B", b, PORTS["B"])
        c = start("C", [str(ROOT / "bin/node_c_rt"), "--idle-exit", "2"])
        wait_ready("C", c, PORTS["C"])
        p = start("P", [str(ROOT / "bin/node_p_rt")])
        wait_ready("P", p, PORTS["P"])
        a = start("A", [str(ROOT / "bin/node_a_rt")])
        wait_ready("A", a, PORTS["A"])
        print("Noeuds prets : lancement du simulateur...", flush=True)
        scenario = "scenarios/incidents_simultanes.txt" if name == "simultane" else "scenarios/demo_tu701.txt"
        with (folder / "simulateur.log").open("w", encoding="utf-8") as log:
            sim = subprocess.run([str(ROOT / "bin/simulator"), "--scenario", scenario],
                                 cwd=ROOT, env=ENV, stdout=log, stderr=subprocess.STDOUT, timeout=20)
        if sim.returncode:
            raise RuntimeError("Le simulateur a echoue ; consulter simulateur.log.")
        try:
            c.wait(timeout=15)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("C n'a pas termine dans le delai ; consulter C.log.") from exc
        if c.returncode:
            raise RuntimeError("Le noeud C s'est arrete avec une erreur ; consulter C.log.")
    finally:
        for process in reversed(running):
            stop_started(process)
        for stream in files:
            stream.close()

    def content(label):
        path = folder / f"{label}.log"
        return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""

    logs = {label: content(label) for label in ("A", "B", "C", "P", "simulateur")}
    expected_count = 7 if name == "simultane" else 3
    checks = {
        "evenements du simulateur envoyes": "ECHEC envoi" not in logs["simulateur"] and
                                             f"Scenario termine : {expected_count} messages" in logs["simulateur"],
        "G12 indisponible": "GATE_UNAVAILABLE G12 : OK" in logs["A"],
        "alerte critique mesuree": "ALERTE G12 : R=" in logs["A"],
        "thread de recherche de porte": "TRAVAIL PORTE TU701" in logs["A"],
        "file de securite a 120 personnes": "FILE DE SECURITE : 120 personnes" in logs["P"],
    }
    if name == "simultane":
        flights = ("TU701", "TU702", "TU703")
        checks["panne : capacite reduite a 4 bus"] = "PANNE DE BUS : capacite 4 bus" in logs["P"]
        checks["trois retards recus"] = all(f"RECU FLIGHT_DELAY {flight}" in logs["C"] for flight in flights)
        checks["trois resultats IA recus"] = all(f"RECU RISK_RESULT {flight}" in logs["C"] for flight in flights)
        checks["trois bus confirmes"] = all(f"RECU ACK {flight}" in logs["C"] and
            re.search(rf"GROUPE {flight} .*bus \d+ obtenu", logs["P"]) for flight in flights)
        checks["trois trajets termines"] = all(f"RECU GROUP_ARRIVED {flight}" in logs["C"] for flight in flights)
        assigned = re.findall(r"RECU GATE_ASSIGNED (TU70[123]) -> porte (\w+)", logs["C"])
        first = assigned[:3]
        first_gates = [gate for _, gate in first if gate != "NONE"]
        waiting = [flight for flight, gate in first if gate == "NONE"]
        checks["pas de double attribution initiale"] = (
            len(first) == 3 and {flight for flight, _ in first} == set(flights) and
            len(first_gates) == 2 and set(first_gates) == {"G15", "G18"} and len(waiting) == 1)
        checks["porte liberee et vol en attente reaffecte"] = (
            "GATE_RELEASE G15 : OK" in logs["A"] and len(waiting) == 1 and
            (waiting[0], "G15") in assigned[3:])
        if len(waiting) == 1:
            real_gate = logs["C"].find(f"RECU GATE_ASSIGNED {waiting[0]} -> porte G15")
            group = logs["C"].find(f"ENVOI TRAITER_GROUPE -> P pour {waiting[0]}")
            checks["groupe en attente envoye apres attribution"] = real_gate >= 0 and group > real_gate
        else:
            checks["groupe en attente envoye apres attribution"] = False
        checks["mesure T4 pour chaque vol"] = all(f"T4 RESEAU {flight}" in logs["C"] for flight in flights)
    else:
        checks.update({
            "retard TU701 recu": "RECU FLIGHT_DELAY TU701" in logs["C"],
            "porte G15 attribuee": "RECU GATE_ASSIGNED TU701 -> porte G15" in logs["C"],
            "bus obtenu et confirme": bool(re.search(r"GROUPE TU701 .*bus \d+ obtenu", logs["P"])) and
                                       "RECU ACK TU701" in logs["C"],
            "trajet termine, notification simulee": "RECU GROUP_ARRIVED TU701" in logs["C"],
            "mesure T4 affichee": "T4 RESEAU TU701" in logs["C"],
        })
    if name != "degrade":
        checks["risque IA recu"] = "RECU RISK_RESULT TU701" in logs["C"]
        checks["mesure d'inference affichee"] = "T3 calcul TU701" in logs["B"]
        checks["inference dans un thread POSIX C"] = "T3 execution : thread POSIX cree en C" in logs["B"]
        checks["pas de repli inattendu"] = "MODE DEGRADE" not in logs["C"]
    else:
        checks["repli sans IA declenche"] = "MODE DEGRADE : pas de reponse de B" in logs["C"]

    for label, ok in checks.items():
        print(f"  {'OK' if ok else 'ECHEC'} : {label}")
    for label in ("A", "P", "C"):
        refused = re.search(r"SCHED_FIFO\s+\d+\s+refuse", logs[label])
        status = "SCHED_FIFO configure" if "SCHED_FIFO (priorites strictes)" in logs[label] and not refused else "repli ou non confirme"
        print(f"  Ordonnancement {label} : {status}")
    if name != "degrade":
        status = "SCHED_FIFO 70" if "T3 ordonnancement : SCHED_FIFO priorite 70" in logs["B"] else "repli ou non confirme"
        print(f"  Ordonnancement B/T3 : {status}")
    for line in logs["C"].splitlines():
        if "T4 RESEAU TU70" in line:
            print(f"  {line.strip()}")
        if "T4 RESEAU TU70" in line and "DEPASSEE" in line:
            print("  ATTENTION : deadline T4 depassee pendant cet essai.")
    print(f"  Journaux : {folder}")
    return all(checks.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("normal", "degrade", "simultane", "les-deux"), default="les-deux")
    args = parser.parse_args()
    for executable in ("simulator", "node_a_rt", "node_c_rt", "node_p_rt", "libairport_t3.so"):
        if not (ROOT / "bin" / executable).is_file():
            raise RuntimeError("Binaires manquants : lancez d'abord la commande make indiquee dans le guide.")
    # Controle avant creation des journaux et avant demarrage d'un processus.
    check_ports()
    base = ROOT / "logs"
    base.mkdir(exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix="demo_", dir=base))
    out.chmod(0o755)
    try:
        cases = ("normal", "degrade") if args.mode == "les-deux" else (args.mode,)
        results = [run_case(case, out) for case in cases]
        print("\nBilan : " + ("tous les controles fonctionnels ont reussi" if all(results) else "au moins un controle a echoue"))
        print(f"Dossier des journaux : {out}")
        return 0 if all(results) else 1
    finally:
        # Si le test est lance via sudo, rendre au compte appelant les seuls
        # journaux crees par ce test, sans toucher aux autres fichiers.
        uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
        if uid and gid and uid.isdecimal() and gid.isdecimal():
            for path in out.rglob("*"):
                os.chown(path, int(uid), int(gid))
            os.chown(out, int(uid), int(gid))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"ECHEC : {exc}", file=sys.stderr)
        raise SystemExit(1)
