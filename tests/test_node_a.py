"""Test TCP du noeud A avec des recepteurs B et C factices.

Compiler avec `make bin/node_a`, puis lancer `python3 tests/test_node_a.py`.
Les ports 5001, 5002 et 5003 doivent etre libres.
"""
import socket
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def listener(port):
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    sock.listen(10)
    sock.settimeout(3)
    return sock


def receive(sock):
    conn, _ = sock.accept()
    with conn, conn.makefile("r") as stream:
        return stream.readline().strip().split(";", 4)


def send(line):
    with socket.create_connection(("127.0.0.1", 5001), timeout=2) as conn:
        conn.sendall((line + "\n").encode())


class NodeATest(unittest.TestCase):
    def test_waiting_flights_are_reordered_after_risk_update(self):
        with listener(5003) as c:
            proc = subprocess.Popen([os.environ.get("AIRPORT_TEST_NODE_A", str(ROOT / "bin/node_a"))],
                                    cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        with socket.create_connection(("127.0.0.1", 5001), timeout=0.2): break
                    except OSError:
                        if proc.poll() is not None or time.monotonic() >= deadline: self.fail("Noeud A indisponible")
                        time.sleep(0.05)
                for seq, flight in enumerate(("TU701", "TU702", "TU703"), 1):
                    send(f"{seq};7;NODE_C;{seq};flight={flight},risk=0.5,policy=ai,ctx=1")
                    self.assertNotIn("gate=NONE", receive(c)[4])
                send("10;7;NODE_C;10;flight=TU704,risk=0.6,policy=ai,ctx=1")
                self.assertIn("gate=NONE", receive(c)[4])
                send("11;7;NODE_C;11;flight=TU701x2,risk=0.2,policy=ai,ctx=1")
                self.assertIn("gate=NONE", receive(c)[4])
                send("12;14;NODE_C;12;flight=TU701x2,risk=0.95,ctx=2")
                time.sleep(0.1)
                send("13;12;SIM;13;gate=G12")
                self.assertIn("flight=TU701x2,gate=G12", receive(c)[4])
            finally:
                proc.terminate(); proc.wait(timeout=3); proc.stderr.close()

    def test_nearest_free_gate_uses_distance_map_and_retry(self):
        with tempfile.TemporaryDirectory() as directory, listener(5003) as c:
            distance_file = Path(directory) / "distances.csv"
            distance_file.write_text("G12,G20,700\nG15,G20,400\nG18,G20,100\n"
                                     "G12,G21,50\nG15,G21,200\nG18,G21,900\n", encoding="utf-8")
            flights_file = Path(directory) / "flights.csv"
            catalog = (ROOT / "scenarios/flights.csv").read_text(encoding="utf-8")
            flights_file.write_text(catalog.replace("TU702,60,12,G12,G20,small", "TU702,60,12,G12,G21,small"), encoding="utf-8")
            env = os.environ.copy()
            env["AIRPORT_GATE_DISTANCES_FILE"] = str(distance_file)
            env["AIRPORT_FLIGHTS_FILE"] = str(flights_file)
            proc = subprocess.Popen([os.environ.get("AIRPORT_TEST_NODE_A", str(ROOT / "bin/node_a"))],
                                    cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        with socket.create_connection(("127.0.0.1", 5001), timeout=0.2):
                            break
                    except OSError:
                        if proc.poll() is not None or time.monotonic() >= deadline:
                            self.fail("Le noeud A ne demarre pas")
                        time.sleep(0.05)
                send("1;7;NODE_C;1;flight=TU701")
                self.assertEqual(receive(c)[4], "flight=TU701,gate=G18")
                send("3;7;NODE_C;1;flight=TU702")
                self.assertEqual(receive(c)[4], "flight=TU702,gate=G12")
                send("2;2;SIM;1;gate=G15")
                time.sleep(0.1)
                send("4;7;NODE_C;1;flight=TU703")
                self.assertEqual(receive(c)[4], "flight=TU703,gate=NONE")
                send("5;12;SIM;1;gate=G18")
                self.assertEqual(receive(c)[4], "flight=TU703,gate=G18")
            finally:
                proc.terminate()
                proc.wait(timeout=3)
                proc.stderr.close()

    def test_forwarding_and_gate_reservation(self):
        with listener(5002) as b, listener(5003) as c:
            proc = subprocess.Popen([os.environ.get("AIRPORT_TEST_NODE_A", str(ROOT / "bin/node_a"))], stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        with socket.create_connection(("127.0.0.1", 5001), timeout=0.2):
                            break
                    except OSError:
                        if proc.poll() is not None or time.monotonic() >= deadline:
                            self.fail("Le noeud A ne demarre pas")
                        time.sleep(0.05)
                src = "1700000000000000123"
                send(f"1;1;SIM;{src};flight=TU701,delay=20")
                expected = (f"flight=TU701,delay=20,src_ts={src},scheduled_buffer_min=55,"
                            "connecting_pax=35,gate_distance_m=450,aircraft_type=medium")
                self.assertEqual(receive(c)[4], expected)
                self.assertEqual(receive(b)[4], expected)
                send(f"99;1;SIM;{src};flight=TU701,delay=20,connecting_pax=27")
                changed = (f"flight=TU701,delay=20,src_ts={src},scheduled_buffer_min=55,"
                           "connecting_pax=27,gate_distance_m=450,aircraft_type=medium,drev=1")
                self.assertEqual(receive(c)[4], changed)
                self.assertEqual(receive(b)[4], changed)
                send("2;2;SIM;1;gate=G12")
                # Attendre la confirmation de traitement via une requete separee n'est
                # pas garanti par TCP : laisser l'alerte etre traitee avant la demande.
                time.sleep(0.1)
                send(f"3;7;NODE_C;1;flight=TU701,src_ts={src}")
                self.assertEqual(receive(c)[4], f"flight=TU701,gate=G15,src_ts={src},revision=1,distance=650")
                self.assertIn("gate_distance_m=650,revision=1", receive(b)[4])
                send(f"3;7;NODE_C;1;flight=TU701,src_ts={src}")
                self.assertEqual(receive(c)[4], f"flight=TU701,gate=G15,src_ts={src},revision=2,distance=650")
                self.assertIn("gate_distance_m=650,revision=2", receive(b)[4])
                send(f"3;7;NODE_C;1;flight=TU704,src_ts={src}")
                c.settimeout(0.3)
                with self.assertRaises(socket.timeout):
                    receive(c)
                c.settimeout(3)
                send(f"4;7;NODE_C;1;flight=TU701,src_ts={src}")
                self.assertEqual(receive(c)[4], f"flight=TU701,gate=G15,src_ts={src},revision=3,distance=650")
                self.assertIn("gate_distance_m=650,revision=3", receive(b)[4])
                send("5;7;NODE_C;1;flight=TU702")
                self.assertEqual(receive(c)[4], "flight=TU702,gate=G18")
                send(f"6;7;NODE_C;1;flight=TU703,src_ts={src}")
                self.assertEqual(receive(c)[4], f"flight=TU703,gate=NONE,src_ts={src}")
                send("7;12;SIM;1;gate=G15")
                self.assertEqual(receive(c)[4], f"flight=TU703,gate=G15,src_ts={src}")
            finally:
                proc.terminate()
                proc.wait(timeout=3)
                proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
