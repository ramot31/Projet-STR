"""Un message TRAITER_GROUPE rejoue ne doit pas reserver deux bus."""
import socket
import subprocess
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class DuplicateGroupTest(unittest.TestCase):
    def test_replay_same_ack_without_processing_twice(self):
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 5003))
            listener.listen(8)
            listener.settimeout(3)
            proc = subprocess.Popen([str(ROOT / "bin/node_p"), "--trip-ms", "1000"], cwd=ROOT,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            def send(payload):
                with socket.create_connection(("127.0.0.1", 5004), timeout=2) as conn:
                    conn.sendall(payload)
            def receive():
                while True:
                    conn, _ = listener.accept()
                    with conn, conn.makefile("r") as stream:
                        line = stream.readline()
                    if ";10;" in line:  # ignorer GROUP_ARRIVED, qui n'est pas un ACK
                        return line
            try:
                end = time.monotonic() + 5
                while True:
                    try:
                        with socket.create_connection(("127.0.0.1", 5004), timeout=0.2):
                            break
                    except OSError:
                        if proc.poll() is not None or time.monotonic() >= end:
                            self.fail("Noeud P indisponible")
                        time.sleep(0.05)
                request = b"42;9;NODE_C;12345;flight=TU701,conn=35,level=MOYEN,src_ts=1700000000000000123\n"
                send(request)
                original_ack = receive()
                self.assertIn("flight=TU701,bus=1,status=OK", original_ack)
                self.assertIn("src_ts=1700000000000000123", original_ack)
                send(request)
                self.assertEqual(receive(), original_ack)
                # Meme cle mais contenu modifie : refus, pas de second traitement.
                send(request.replace(b"TU701", b"TU702"))
                listener.settimeout(0.4)
                with self.assertRaises(socket.timeout):
                    receive()
                proc.terminate()
                output, _ = proc.communicate(timeout=5)
                self.assertIn("Groupes traites : 1 ", output)
                self.assertIn("en conflit", output)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.communicate(timeout=5)

    def test_duplicate_while_waiting_for_a_bus_is_not_queued_twice(self):
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 5003))
            listener.listen(16)
            listener.settimeout(3)
            proc = subprocess.Popen([str(ROOT / "bin/node_p"), "--trip-ms", "1500"], cwd=ROOT,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            def send(seq):
                line = f"{seq};9;NODE_C;{seq};flight=TU{seq},conn=10,level=MOYEN,src_ts=123\n"
                with socket.create_connection(("127.0.0.1", 5004), timeout=2) as conn:
                    conn.sendall(line.encode())
            def receive():
                while True:
                    conn, _ = listener.accept()
                    with conn, conn.makefile("r") as stream:
                        line = stream.readline()
                    if ";10;" in line:
                        return line
            try:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        with socket.create_connection(("127.0.0.1", 5004), timeout=0.2):
                            break
                    except OSError:
                        if proc.poll() is not None or time.monotonic() >= deadline:
                            self.fail("Noeud P indisponible")
                        time.sleep(0.05)
                for seq in range(1, 6):
                    send(seq)
                    self.assertIn("status=OK", receive())
                send(6)
                send(6)
                self.assertIn("flight=TU6", receive())
                listener.settimeout(0.4)
                with self.assertRaises(socket.timeout):
                    receive()
                proc.terminate()
                output, _ = proc.communicate(timeout=6)
                self.assertIn("Groupes traites : 6 ", output)
                self.assertIn("doublon en cours", output)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.communicate(timeout=6)


if __name__ == "__main__":
    unittest.main()
