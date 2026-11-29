"""Test TCP du noeud A avec des recepteurs B et C factices.

Compiler avec `make bin/node_a`, puis lancer `python3 tests/test_node_a.py`.
Les ports 5001, 5002 et 5003 doivent etre libres.
"""
import socket
import os
import subprocess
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
                self.assertEqual(receive(c)[4], f"flight=TU701,delay=20,src_ts={src}")
                self.assertEqual(receive(b)[4], f"flight=TU701,delay=20,src_ts={src}")
                send("2;2;SIM;1;gate=G12")
                # Attendre la confirmation de traitement via une requete separee n'est
                # pas garanti par TCP : laisser l'alerte etre traitee avant la demande.
                time.sleep(0.1)
                send(f"3;7;NODE_C;1;flight=TU701,src_ts={src}")
                self.assertEqual(receive(c)[4], f"flight=TU701,gate=G15,src_ts={src}")
                send(f"3;7;NODE_C;1;flight=TU701,src_ts={src}")
                self.assertEqual(receive(c)[4], f"flight=TU701,gate=G15,src_ts={src}")
                send(f"3;7;NODE_C;1;flight=TU704,src_ts={src}")
                c.settimeout(0.3)
                with self.assertRaises(socket.timeout):
                    receive(c)
                c.settimeout(3)
                send(f"4;7;NODE_C;1;flight=TU701,src_ts={src}")
                self.assertEqual(receive(c)[4], f"flight=TU701,gate=G15,src_ts={src}")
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
