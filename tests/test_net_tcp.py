"""Teste les limites de trames TCP de common/net.c sur le serveur de test."""
import queue
import socket
import subprocess
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TCPFramingTest(unittest.TestCase):
    def test_fragments_multiple_lines_and_oversize(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        proc = subprocess.Popen([str(ROOT / "bin/net_test_server"), str(port)], cwd=ROOT,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        lines = queue.Queue()
        reader = threading.Thread(target=lambda: [lines.put(line.strip()) for line in proc.stdout], daemon=True)
        reader.start()
        try:
            self.assertEqual(lines.get(timeout=5), "READY")
            with socket.create_connection(("127.0.0.1", port), timeout=2) as conn:
                conn.sendall(b"1;1;SIM;123;fl")
                conn.sendall(b"ight=TU701,delay=20\n2;2;SIM;123;gate=G12\n")
                self.assertEqual(lines.get(timeout=3), "MESSAGE 1 flight=TU701,delay=20")
                self.assertEqual(lines.get(timeout=3), "MESSAGE 2 gate=G12")
                conn.sendall(b"1;1;SIM;123;flight=TU701,delay=20\n")
                conn.sendall(b"1;1;SIM;123;flight=TU701,delay=99\n")
                with self.assertRaises(queue.Empty):
                    lines.get(timeout=0.2)
                # Une trame trop longue et un payload plus long que 159 ne sont jamais livres.
                conn.sendall(b"3;1;SIM;123;x=" + b"a" * 300 + b"\n")
                conn.sendall(b"4;1;SIM;123;x=" + b"a" * 160 + b"\n")
                conn.sendall(b"5;1;SIM;123;flight=OK,delay=1\n")
                self.assertEqual(lines.get(timeout=3), "MESSAGE 5 flight=OK,delay=1")
                conn.sendall(b"7;7;NODE_C;123;flight=TU701\n7;7;NODE_C;123;flight=TU701\n")
                self.assertEqual(lines.get(timeout=3), "MESSAGE 7 flight=TU701")
                self.assertEqual(lines.get(timeout=3), "MESSAGE 7 flight=TU701")
                conn.sendall(b"7;7;NODE_C;123;flight=TU702\n")
                conn.sendall(b"6;1;SIM;123;flight=INCOMPLETE")
            with self.assertRaises(queue.Empty):
                lines.get(timeout=0.3)
        finally:
            proc.terminate()
            proc.wait(timeout=3)
            proc.stdout.close()
            proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
