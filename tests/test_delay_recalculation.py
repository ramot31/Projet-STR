"""Un risque arrive avant le retard correspondant : C attend la bonne version."""
import socket
import subprocess
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def listener(port):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", port)); s.listen(10); s.settimeout(5); return s


def send(line):
    with socket.create_connection(("127.0.0.1", 5003), timeout=2) as s:
        s.sendall((line + "\n").encode())


def receive(s):
    conn, _ = s.accept()
    with conn, conn.makefile() as f: return f.readline().strip().split(";", 4)


class DelayOrderingTest(unittest.TestCase):
    def test_second_delay_before_first_decision_uses_latest_fallback(self):
        with listener(5004) as p:
            processes = [subprocess.Popen([str(ROOT / "bin/node_c"), "--timeout-ms", "400"], cwd=ROOT,
                                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True),
                         subprocess.Popen([str(ROOT / "bin/node_a")], cwd=ROOT,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)]
            try:
                for port, proc in ((5001, processes[1]), (5003, processes[0])):
                    deadline = time.monotonic() + 5
                    while True:
                        try:
                            with socket.create_connection(("127.0.0.1", port), timeout=0.2): break
                        except OSError:
                            if proc.poll() is not None or time.monotonic() > deadline: self.fail("Noeud indisponible")
                            time.sleep(0.05)
                for seq, delay in ((1, 20), (2, 30)):
                    timestamp = time.time_ns()
                    with socket.create_connection(("127.0.0.1", 5001), timeout=2) as conn:
                        conn.sendall(f"{seq};1;SIM;{timestamp};flight=TU701,delay={delay}\n".encode())
                    time.sleep(0.15)
                group = receive(p)
                self.assertEqual(group[1], "9")
                self.assertIn("risk=0.792", group[4])
            finally:
                for proc in reversed(processes): proc.terminate()
                output, _ = processes[0].communicate(timeout=5)
                processes[1].communicate(timeout=5)
            self.assertIn("MODE DEGRADE : nouveau retard TU701 risque de repli=0.79", output)
            self.assertEqual(output.count("ENVOI RECHERCHE_PORTE -> A pour TU701"), 1)

    def test_result_before_delay_is_applied_once_and_stale_ignored(self):
        with listener(5001) as a, listener(5004) as p:
            proc = subprocess.Popen([str(ROOT / "bin/node_c"), "--timeout-ms", "1500"], cwd=ROOT,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        with socket.create_connection(("127.0.0.1", 5003), timeout=0.2): break
                    except OSError:
                        if proc.poll() is not None or time.monotonic() > deadline: self.fail("Noeud C indisponible")
                        time.sleep(0.05)
                src = time.time_ns()
                send(f"1;1;NODE_A;{src};flight=TU701,delay=20,scheduled_buffer_min=55,connecting_pax=35,src_ts={src}")
                send(f"2;6;NODE_B;{time.time_ns()};flight=TU701,risk=0.20,src_ts={src}")
                self.assertEqual(receive(a)[1], "7")
                send(f"3;8;NODE_A;{time.time_ns()};flight=TU701,gate=G12,revision=1,src_ts={src}")
                send(f"4;6;NODE_B;{time.time_ns()};flight=TU701,risk=0.30,revision=1,src_ts={src}")
                self.assertEqual(receive(p)[1], "9")
                send(f"5;6;NODE_B;{time.time_ns()};flight=TU701,risk=0.90,revision=1,drev=1,src_ts={src}")
                time.sleep(0.1)
                send(f"6;1;NODE_A;{time.time_ns()};flight=TU701,delay=30,scheduled_buffer_min=55,connecting_pax=35,revision=1,drev=1,src_ts={src}")
                update = receive(p)
                self.assertEqual(update[1], "14")
                self.assertIn("risk=0.900", update[4])
                send(f"7;6;NODE_B;{time.time_ns()};flight=TU701,risk=0.10,revision=1,src_ts={src}")
                p.settimeout(0.3)
                with self.assertRaises(socket.timeout): receive(p)
            finally:
                proc.terminate(); output, _ = proc.communicate(timeout=5)
            self.assertIn("RISQUE ACTUALISE TU701 revision=1 drev=1 risque=0.90", output)
            self.assertIn("Risque perime ignore pour TU701 drev=0", output)


if __name__ == "__main__": unittest.main()
