"""Verifie que les groupes reels recoivent la politique de M3 dans P."""
import socket
import subprocess
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PriorityGroupsTest(unittest.TestCase):
    def test_ai_priorities_are_applied_to_group_threads(self):
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 5003))
            listener.listen(8)
            listener.settimeout(3)
            proc = subprocess.Popen([str(ROOT / "bin/node_p_rt"), "--workers", "2", "--trip-ms", "100"],
                                    cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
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
                for seq, flight, risk in [(1, "TU701", "0.87"), (2, "TU702", "0.20")]:
                    line = (f"{seq};9;NODE_C;{seq};flight={flight},conn=10,level=MOYEN,"
                            f"src_ts=123,risk={risk},policy=ai,rank=0\n")
                    with socket.create_connection(("127.0.0.1", 5004), timeout=2) as conn:
                        conn.sendall(line.encode())
                received = 0
                while received < 2:
                    conn, _ = listener.accept()
                    with conn, conn.makefile("rb") as stream:
                        line = stream.readline()
                    if b";10;" in line:
                        self.assertIn(b"status=OK", line)
                        received += 1
                proc.terminate()
                output, _ = proc.communicate(timeout=5)
                if "SCHED_OTHER" in output:
                    self.assertIn("TRAVAIL VOL TU701 : politique IA, nice 3", output)
                    self.assertIn("TRAVAIL VOL TU702 : politique IA, nice 9", output)
                else:
                    self.assertIn("TRAVAIL VOL TU701 : politique IA, FIFO 18", output)
                    self.assertIn("TRAVAIL VOL TU702 : politique IA, FIFO 12", output)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
