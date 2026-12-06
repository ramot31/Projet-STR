"""Integration locale des vrais noeuds A, B, C, P et du simulateur.

Compiler les programmes C puis lancer : python tests/test_distributed.py
Les ports 5001 a 5004 doivent etre libres. Le second test arrete B.
"""
import os
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV = os.environ.copy()
ENV["AIRPORT_HOST"] = "127.0.0.1"


def executable(name):
    override = os.environ.get("AIRPORT_TEST_" + name.upper())
    if override:
        return override
    path = ROOT / "bin" / name
    if os.name == "nt":
        path = path.with_suffix(".exe")
    return str(path)


def wait_port(port, process):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Processus port {port} arrete : {process.stdout.read()}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.1)
    raise TimeoutError(f"Port {port} indisponible")


class DistributedTest(unittest.TestCase):
    def run_scenario(self, with_ai):
        processes = []

        def start(args):
            proc = subprocess.Popen(args, cwd=ROOT, env=ENV, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                    errors="replace")
            processes.append(proc)
            return proc

        try:
            for port in (5001, 5002, 5003, 5004):
                with socket.socket() as sock:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sock.bind(("127.0.0.1", port))
            if with_ai:
                b_args = [sys.executable, "-u", str(ROOT / "ai/node_b.py")]
                if os.environ.get("AIRPORT_TEST_B_RT"):
                    b_args.append("--rt-priority")
                if os.environ.get("AIRPORT_TEST_B_C_T3"):
                    b_args.append("--c-t3")
                b = start(b_args)
                wait_port(5002, b)
            c = start([executable("node_c"), "--idle-exit", "2"])
            wait_port(5003, c)
            p = start([executable("node_p")])
            wait_port(5004, p)
            a = start([executable("node_a")])
            wait_port(5001, a)
            sim = subprocess.run([executable("simulator"), "--scenario", "scenarios/demo_tu701.txt", "--set", "TU701.connecting_pax=27"],
                                 cwd=ROOT, env=ENV, capture_output=True, text=True, timeout=15)
            self.assertEqual(sim.returncode, 0, sim.stdout + sim.stderr)
            self.assertNotIn("ECHEC envoi", sim.stdout)
            output, _ = c.communicate(timeout=12)
            if with_ai and "RECU RISK_RESULT TU701" not in output:
                b.terminate()
                b_output, _ = b.communicate(timeout=5)
                self.fail(f"Aucun resultat IA. Journal de C :\n{output}\nJournal de B :\n{b_output}")
            self.assertIn("RECU FLIGHT_DELAY TU701", output)
            self.assertIn("correspondances=27", output)
            self.assertIn("RECU GATE_ASSIGNED TU701 -> porte G15", output)
            self.assertIn("RECU ACK TU701", output)
            self.assertIn("RECU GROUP_ARRIVED TU701", output)
            if os.environ.get("AIRPORT_TEST_NODE_C"):
                self.assertIn("T4 RESEAU TU701", output)
                self.assertIn("Mesures T4 distribue", output)
            if with_ai:
                self.assertIn("RECU RISK_RESULT TU701", output)
                self.assertNotIn("MODE DEGRADE", output)
                b.terminate()
                b_output, _ = b.communicate(timeout=5)
                self.assertIn("T3 calcul TU701", b_output)
                self.assertIn("passagers=27", b_output)
                self.assertIn("hors reception et envoi reseau", b_output)
                if os.environ.get("AIRPORT_TEST_B_RT"):
                    self.assertTrue("T3 ordonnancement : SCHED_FIFO" in b_output or
                                    "T3 SCHED_FIFO indisponible" in b_output)
                if os.environ.get("AIRPORT_TEST_B_C_T3"):
                    self.assertIn("T3 execution : thread POSIX cree en C", b_output)
                print(b_output)
            else:
                self.assertIn("MODE DEGRADE : pas de reponse de B", output)
            if os.environ.get("AIRPORT_TEST_NODE_A"):
                a.terminate()
                a_output, _ = a.communicate(timeout=5)
                self.assertIn("Mesures T1 distribue", a_output)
                self.assertIn("FLIGHT_DELAY TU701", a_output)
                self.assertIn("TRAVAIL PORTE TU701", a_output)
                self.assertIn("ALERTE G12 : R=", a_output)
                print(a_output)
            if os.environ.get("AIRPORT_TEST_NODE_P"):
                p.terminate()
                p_output, _ = p.communicate(timeout=5)
                self.assertIn("Mesures T2 distribue", p_output)
                self.assertIn("dernier releve T2 : file=120", p_output)
                if os.environ.get("AIRPORT_TEST_NODE_C"):
                    self.assertIn("TRAVAIL VOL TU701 : politique IA", p_output)
                print(p_output)
            print(output)
        finally:
            for proc in reversed(processes):
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()

    def test_normal(self):
        self.run_scenario(True)

    def test_without_ai(self):
        self.run_scenario(False)


if __name__ == "__main__":
    unittest.main()
