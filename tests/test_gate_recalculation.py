"""Exercice reseau A/C avec IA et P factices, sans dependance ML."""
import socket
import subprocess
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def listener(port):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", port))
    s.listen(20)
    s.settimeout(8)
    return s


def send(port, msg):
    with socket.create_connection(("127.0.0.1", port), timeout=2) as s:
        s.sendall((msg + "\n").encode())


def receive(s):
    conn, _ = s.accept()
    with conn, conn.makefile() as f:
        return f.readline().strip().split(";", 4)[4]


class GateRecalculation(unittest.TestCase):
    def test_gate_failure_recalculates_using_new_distance(self):
        with listener(5002) as b, listener(5004) as p:
            processes = [subprocess.Popen([str(ROOT / "bin/node_c"), "--timeout-ms", "1000"],
                                          cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True),
                         subprocess.Popen([str(ROOT / "bin/node_a")], cwd=ROOT,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)]
            try:
                for port, process in ((5001, processes[1]), (5003, processes[0])):
                    deadline = time.monotonic() + 5
                    while True:
                        try:
                            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                                break
                        except OSError:
                            if process.poll() is not None or time.monotonic() > deadline:
                                self.fail(f"noeud {port} non disponible")
                            time.sleep(0.05)
                src = time.time_ns()
                send(5001, f"1;1;SIM;{src};flight=TU701,delay=20")
                self.assertIn("gate_distance_m=450", receive(b))
                send(5003, f"2;6;NODE_B;{time.time_ns()};flight=TU701,risk=0.20,src_ts={src}")
                revised = receive(b)
                self.assertIn("gate_distance_m=450,revision=1", revised)
                send(5003, f"3;6;NODE_B;{time.time_ns()};flight=TU701,risk=0.50,revision=1,src_ts={src}")
                self.assertIn("risk=0.500", receive(p))
                send(5001, f"4;2;SIM;{time.time_ns()};gate=G12")
                revised = receive(b)
                self.assertIn("gate_distance_m=650,revision=3", revised)
                send(5003, f"5;6;NODE_B;{time.time_ns()};flight=TU701,risk=0.90,revision=3,src_ts={src}")
                send(5003, f"6;6;NODE_B;{time.time_ns()};flight=TU701,risk=0.10,revision=1,src_ts={src}")
                time.sleep(0.3)
            finally:
                for process in processes:
                    process.terminate()
                output, _ = processes[0].communicate(timeout=5)
                _, errors = processes[1].communicate(timeout=5)
            self.assertIn("RISQUE ACTUALISE TU701 revision=1 risque=0.50", output)
            self.assertIn("RECU GATE_ASSIGNED TU701 -> porte NONE", output)
            self.assertIn("RECU GATE_ASSIGNED TU701 -> porte G15", output)
            self.assertIn("RISQUE ACTUALISE TU701 revision=3 risque=0.90", output)
            self.assertIn("Risque perime ignore pour TU701 revision=1", output)
            self.assertIn("Groupe TU701 deja lance", output)


if __name__ == "__main__":
    unittest.main()
