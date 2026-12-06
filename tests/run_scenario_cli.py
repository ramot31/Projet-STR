"""Orchestrateur CLI du systeme complet (A, B, C, P + simulateur).

Concu pour etre importe par une future interface visuelle via `run_scenario(...)`,
tout en etant directement executable en ligne de commande pour les tests.
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PORTS = {"A": 5001, "B": 5002, "C": 5003, "P": 5004}


def check_ports():
    """Verifie que les ports 5001..5004 sont libres."""
    for name, port in PORTS.items():
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError as exc:
                raise RuntimeError(
                    f"Port {port} ({name}) deja occupe. Fermez les autres noeuds avant de relancer."
                ) from exc


def wait_ready(name, process, port, timeout_s=20.0):
    """Attend qu'un noeud ecoute sur son port TCP."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Le noeud {name} s'est arrete prematurement (code {process.returncode}).")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"Le noeud {name} ne repond pas sur le port {port} apres {timeout_s:.0f}s.")


def stop_process(process):
    """Arrete proprement un sous-processus."""
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)


def ensure_built(use_rt=False, force=False, on_event=None):
    """Compile automatiquement les binaires C du systeme avec `make` si absents."""
    targets = ["bin/simulator"]
    bases = ("node_a", "node_c", "node_p")
    suffix = "_rt" if use_rt else ""
    targets.extend(f"bin/{base}{suffix}" for base in bases)
    if use_rt:
        targets.append("bin/libairport_t3.so")

    missing = [t for t in targets if force or not (ROOT / t).is_file()]
    if not missing:
        return
    if on_event is not None:
        on_event("SYSTEM", f"Compilation avec make ({', '.join(missing)})...")
    res = subprocess.run(["make", *missing], cwd=ROOT, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(
            f"Echec de `make` (code {res.returncode}) :\n{res.stdout}\n{res.stderr}"
        )


def _node_binary(base_name, use_rt):
    suffix = "_rt" if use_rt else ""
    path = ROOT / "bin" / f"{base_name}{suffix}"
    if not path.is_file():
        raise FileNotFoundError(
            f"Binaire introuvable : {path}. Verifiez que `make` est installe."
        )
    return str(path)


def run_scenario(
    scenario="scenarios/scenario_dynamique.txt",
    policy="ai",
    use_rt=False,
    use_b=True,
    speed=1.0,
    idle_exit=3,
    timeout_s=45.0,
    force_build=False,
    on_event=None,
):
    """Execute un scenario complet et retourne un resultat structure (logs + timeline).

    `on_event(source, line)` est un callback optionnel prevu pour alimenter une future UI.
    """
    scenario_path = Path(scenario)
    if not scenario_path.is_absolute():
        scenario_path = ROOT / scenario_path
    if not scenario_path.is_file():
        raise FileNotFoundError(f"Scenario introuvable : {scenario_path}")

    ensure_built(use_rt=use_rt, force=force_build, on_event=on_event)

    sim_bin = _node_binary("simulator", False)
    a_bin = _node_binary("node_a", use_rt)
    c_bin = _node_binary("node_c", use_rt)
    p_bin = _node_binary("node_p", use_rt)

    check_ports()
    env = os.environ.copy()
    env["AIRPORT_HOST"] = "127.0.0.1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    def emit(source, message):
        if on_event is not None:
            on_event(source, message)

    running = []
    streams = []
    with tempfile.TemporaryDirectory(prefix="airport_cli_") as tmpdir:
        out_dir = Path(tmpdir)

        def start_node(label, cmd):
            stream = (out_dir / f"{label}.log").open("w", encoding="utf-8")
            streams.append(stream)
            proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT)
            running.append(proc)
            return proc

        try:
            if use_b:
                b_cmd = [sys.executable, "-u", str(ROOT / "ai" / "node_b.py")]
                if use_rt:
                    b_cmd.extend(["--rt-priority", "--c-t3"])
                b_proc = start_node("B", b_cmd)
                wait_ready("B", b_proc, PORTS["B"])
                emit("SYSTEM", "Noeud B pret (port 5002)")

            c_proc = start_node("C", [c_bin, "--policy", policy, "--idle-exit", str(idle_exit)])
            wait_ready("C", c_proc, PORTS["C"])
            emit("SYSTEM", f"Noeud C pret (port 5003, politique={policy})")

            p_proc = start_node("P", [p_bin])
            wait_ready("P", p_proc, PORTS["P"])
            emit("SYSTEM", "Noeud P pret (port 5004)")

            a_proc = start_node("A", [a_bin])
            wait_ready("A", a_proc, PORTS["A"])
            emit("SYSTEM", "Noeud A pret (port 5001)")

            sim_cmd = [sim_bin, "--scenario", str(scenario_path), "--speed", str(speed)]
            sim_res = subprocess.run(
                sim_cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout_s
            )
            (out_dir / "SIM.log").write_text(sim_res.stdout + sim_res.stderr, encoding="utf-8")
            if sim_res.returncode != 0:
                raise RuntimeError(f"Echec du simulateur (code {sim_res.returncode}).")

            c_proc.wait(timeout=timeout_s)
        finally:
            for proc in reversed(running):
                stop_process(proc)
            for stream in streams:
                stream.close()

        logs = {}
        for label in ("SIM", "A", "B", "C", "P"):
            log_file = out_dir / f"{label}.log"
            logs[label] = log_file.read_text(encoding="utf-8", errors="replace") if log_file.exists() else ""

    return {
        "scenario": str(scenario_path.relative_to(ROOT)) if scenario_path.is_relative_to(ROOT) else str(scenario_path),
        "policy": policy,
        "use_rt": use_rt,
        "use_b": use_b,
        "logs": logs,
        "summary": summarize_logs(logs),
    }


def summarize_logs(logs):
    """Extrait les evenements cles des journaux pour affichage CLI ou UI."""
    c_lines = logs.get("C", "").splitlines()
    a_lines = logs.get("A", "").splitlines()
    p_lines = logs.get("P", "").splitlines()
    b_lines = logs.get("B", "").splitlines()
    return {
        "sim_sent": [line for line in logs.get("SIM", "").splitlines() if "-> noeud" in line],
        "alerts": [line for line in a_lines if "GATE_UNAVAILABLE" in line or "ALERTE" in line],
        "context_updates": [line for line in p_lines if "FILE DE SECURITE" in line or "CONTEXTE SOL" in line or "PANNE DE BUS" in line],
        "ai_predictions": [line for line in b_lines if "RISK_RESULT" in line or "Contexte mis à jour" in line],
        "decisions": [line for line in c_lines if "DECISION" in line or "RISQUE" in line or "GATE_ASSIGNED" in line or "ACK" in line],
    }


def print_cli_report(result):
    summary = result["summary"]
    print(f"\n=== Scenario : {result['scenario']} (politique={result['policy']}, B={'actif' if result['use_b'] else 'desactive'}) ===")
    sections = [
        ("1. Evenements injectes (SIM)", summary["sim_sent"]),
        ("2. Alertes portes (Noeud A)", summary["alerts"]),
        ("3. Contexte au sol & bus (Noeud P)", summary["context_updates"]),
        ("4. Predictions & recalculs IA (Noeud B)", summary["ai_predictions"]),
        ("5. Decisions & allocations (Noeud C)", summary["decisions"]),
    ]
    for title, lines in sections:
        print(f"\n--- {title} ---")
        if not lines:
            print("  (aucun)")
        else:
            for line in lines:
                print(f"  {line}")


def main():
    parser = argparse.ArgumentParser(description="Lance un scenario complet en CLI (base pour future UI).")
    parser.add_argument("--scenario", default="scenarios/scenario_dynamique.txt", help="Chemin du fichier scenario")
    parser.add_argument("--policy", choices=("ai", "fixed"), default="ai", help="Politique d'ordonnancement de C")
    parser.add_argument("--rt", action="store_true", help="Utiliser les binaires *_rt (Linux/WSL)")
    parser.add_argument("--no-b", action="store_true", help="Desactiver le noeud B pour tester le mode degrade")
    parser.add_argument("--speed", type=float, default=1.0, help="Facteur d'acceleration du simulateur")
    parser.add_argument("--build", action="store_true", help="Forcer la recompilation avec make avant de lancer")
    parser.add_argument("--json", action="store_true", help="Afficher le resultat complet en JSON")
    args = parser.parse_args()

    result = run_scenario(
        scenario=args.scenario,
        policy=args.policy,
        use_rt=args.rt,
        use_b=not args.no_b,
        speed=args.speed,
        force_build=args.build,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_cli_report(result)


if __name__ == "__main__":
    main()
