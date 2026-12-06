"""Boucle distribuee : changement de file, panne bus et nouvel ordre d'attente."""
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def send(port, line):
    with socket.create_connection(("127.0.0.1", port), timeout=2) as conn:
        conn.sendall((line + "\n").encode())


def wait_port(port, proc):
    end = time.monotonic() + 10
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise RuntimeError(f"processus du port {port} termine")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"port {port} indisponible")


def wait_text(path, *parts, timeout=12):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        text = path.read_text(encoding="utf-8", errors="replace")
        if all(part in text for part in parts):
            return text
        time.sleep(0.05)
    raise AssertionError(f"Texte absent {parts} dans {path}:\n{text}")


class ContextLoopTest(unittest.TestCase):
    def test_new_delay_during_trip_does_not_reserve_second_bus(self):
        env = os.environ.copy(); env["AIRPORT_HOST"] = "127.0.0.1"; env["PYTHONDONTWRITEBYTECODE"] = "1"
        with tempfile.TemporaryDirectory() as tmp:
            processes, streams, logs = [], [], {}
            def start(name, command, port):
                path = Path(tmp) / (name + ".log"); stream = path.open("w", encoding="utf-8")
                streams.append(stream); logs[name] = path
                proc = subprocess.Popen(command, cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT)
                processes.append(proc); wait_port(port, proc)
            try:
                start("B", [sys.executable, "-u", str(ROOT / "tests/fake_context_predictor.py")], 5002)
                start("C", [str(ROOT / "bin/node_c"), "--timeout-ms", "1200"], 5003)
                start("P", [str(ROOT / "bin/node_p"), "--trip-ms", "1500"], 5004)
                start("A", [str(ROOT / "bin/node_a")], 5001)
                send(5001, f"1;1;SIM;{time.time_ns()};flight=TU701,delay=20")
                wait_text(logs["P"], "GROUPE TU701 (35 correspondances", "bus 1 obtenu")
                send(5001, f"2;1;SIM;{time.time_ns()};flight=TU701,delay=30")
                wait_text(logs["C"], "RECU FLIGHT_DELAY TU701 retard=30", "RISQUE ACTUALISE TU701")
                wait_text(logs["P"], "NOTIFICATION SIMULEE : trajet termine pour TU701", timeout=8)
                output = logs["P"].read_text(encoding="utf-8")
                self.assertEqual(output.count("GROUPE TU701 (35 correspondances"), 1)
                self.assertEqual(output.count("FILE BUS : selection TU701"), 1)
            finally:
                for proc in reversed(processes): proc.terminate()
                for proc in reversed(processes):
                    try: proc.wait(timeout=8)
                    except subprocess.TimeoutExpired: proc.kill(); proc.wait()
                for stream in streams: stream.close()

    def test_new_delay_reorders_flights_waiting_for_gate(self):
        env = os.environ.copy(); env["AIRPORT_HOST"] = "127.0.0.1"; env["PYTHONDONTWRITEBYTECODE"] = "1"
        with tempfile.TemporaryDirectory() as tmp:
            processes, streams, logs = [], [], {}
            def start(name, command, port):
                path = Path(tmp) / (name + ".log"); stream = path.open("w", encoding="utf-8")
                streams.append(stream); logs[name] = path
                proc = subprocess.Popen(command, cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT)
                processes.append(proc); wait_port(port, proc)
            try:
                start("B", [sys.executable, "-u", str(ROOT / "tests/fake_context_predictor.py")], 5002)
                start("C", [str(ROOT / "bin/node_c"), "--timeout-ms", "1200"], 5003)
                start("P", [str(ROOT / "bin/node_p"), "--trip-ms", "1000"], 5004)
                start("A", [str(ROOT / "bin/node_a")], 5001)
                for n, flight in enumerate(("TU701x2", "TU702x2", "TU703x2"), 1):
                    stamp = time.time_ns()
                    send(5001, f"{n};7;FILL;{stamp};flight={flight},risk=0.1,policy=ai,src_ts={stamp}")
                    wait_text(logs["A"], f"GATE_ASSIGNED {flight} -> G")
                for n, flight, delay in ((20, "TU701", 5), (21, "TU702", 20)):
                    stamp = time.time_ns(); send(5001, f"{n};1;SIM;{stamp};flight={flight},delay={delay}")
                wait_text(logs["A"], "GATE_ASSIGNED TU701 -> NONE", "GATE_ASSIGNED TU702 -> NONE")
                send(5001, f"30;1;SIM;{time.time_ns()};flight=TU702,delay=30")
                wait_text(logs["A"], "PRIORITE ACTUALISEE TU702 risque=0.950", timeout=8)
                send(5001, f"31;12;SIM;{time.time_ns()};gate=G12")
                wait_text(logs["A"], "GATE_ASSIGNED TU702 -> G12", timeout=5)
                output = logs["A"].read_text(encoding="utf-8")
                self.assertNotIn("GATE_ASSIGNED TU701 -> G12", output)
            finally:
                for proc in reversed(processes): proc.terminate()
                for proc in reversed(processes):
                    try: proc.wait(timeout=8)
                    except subprocess.TimeoutExpired: proc.kill(); proc.wait()
                for stream in streams: stream.close()

    def test_new_delay_uses_fallback_if_ai_stops(self):
        env = os.environ.copy(); env["AIRPORT_HOST"] = "127.0.0.1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        with tempfile.TemporaryDirectory() as tmp:
            processes, streams, logs = [], [], {}
            def start(name, command, port):
                path = Path(tmp) / (name + ".log"); stream = path.open("w", encoding="utf-8")
                streams.append(stream); logs[name] = path
                proc = subprocess.Popen(command, cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT)
                processes.append(proc); wait_port(port, proc); return proc
            try:
                b = start("B", [sys.executable, "-u", str(ROOT / "tests/fake_context_predictor.py")], 5002)
                start("C", [str(ROOT / "bin/node_c"), "--timeout-ms", "500"], 5003)
                start("P", [str(ROOT / "bin/node_p"), "--trip-ms", "4000"], 5004)
                start("A", [str(ROOT / "bin/node_a")], 5001)
                for n in range(1, 6):
                    stamp = time.time_ns()
                    send(5004, f"{n};9;FILL;{stamp};flight=F{n},conn=1,level=FAIBLE,src_ts={stamp},risk=0.01,policy=ai")
                wait_text(logs["P"], *(f"GROUPE F{n} " for n in range(1, 6)))
                stamp = time.time_ns(); send(5001, f"20;1;SIM;{stamp};flight=TU701,delay=20")
                wait_text(logs["C"], "ENVOI TRAITER_GROUPE -> P pour TU701")
                b.terminate(); b.wait(timeout=5)
                send(5001, f"21;1;SIM;{time.time_ns()};flight=TU701,delay=30")
                wait_text(logs["C"], "MODE DEGRADE : nouveau retard TU701 risque de repli=0.79")
                wait_text(logs["P"], "PRIORITE ACTUALISEE TU701 risque=0.792")
            finally:
                for proc in reversed(processes):
                    if proc.poll() is None: proc.terminate()
                for proc in reversed(processes):
                    try: proc.wait(timeout=8)
                    except subprocess.TimeoutExpired: proc.kill(); proc.wait()
                for stream in streams: stream.close()

    def test_new_delay_reorders_waiting_group_without_duplicate_transport(self):
        env = os.environ.copy(); env["AIRPORT_HOST"] = "127.0.0.1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        with tempfile.TemporaryDirectory() as tmp:
            processes, streams, logs = [], [], {}
            def start(name, command, port):
                path = Path(tmp) / (name + ".log"); stream = path.open("w", encoding="utf-8")
                streams.append(stream); logs[name] = path
                proc = subprocess.Popen(command, cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT)
                processes.append(proc); wait_port(port, proc)
            try:
                start("B", [sys.executable, "-u", str(ROOT / "tests/fake_context_predictor.py")], 5002)
                start("C", [str(ROOT / "bin/node_c"), "--timeout-ms", "1200"], 5003)
                start("P", [str(ROOT / "bin/node_p"), "--trip-ms", "5000", "--bus-timeout-ms", "12000"], 5004)
                start("A", [str(ROOT / "bin/node_a")], 5001)
                for n in range(1, 6):
                    stamp = time.time_ns()
                    send(5004, f"{n};9;FILL;{stamp};flight=F{n},conn=1,level=FAIBLE,src_ts={stamp},risk=0.01,policy=ai")
                wait_text(logs["P"], *(f"GROUPE F{n} " for n in range(1, 6)))
                for n, flight, delay in ((20, "TU701", 5), (21, "TU702", 20)):
                    stamp = time.time_ns(); send(5001, f"{n};1;SIM;{stamp};flight={flight},delay={delay}")
                wait_text(logs["C"], "ENVOI TRAITER_GROUPE -> P pour TU701", "ENVOI TRAITER_GROUPE -> P pour TU702")
                send(5001, f"30;1;SIM;{time.time_ns()};flight=TU702,delay=30")
                wait_text(logs["A"], "NOUVEAU RETARD TU702 retard=30 drev=1")
                wait_text(logs["C"], "RECU FLIGHT_DELAY TU702 retard=30", "RISQUE ACTUALISE TU702", timeout=6)
                wait_text(logs["P"], "PRIORITE ACTUALISEE TU702 risque=0.950")
                output = wait_text(logs["P"], "FILE BUS : selection TU701", "FILE BUS : selection TU702", timeout=12)
                self.assertLess(output.index("FILE BUS : selection TU702"), output.index("FILE BUS : selection TU701"))
                self.assertEqual(output.count("FILE BUS : selection TU702"), 1)
                wait_text(logs["P"], "NOTIFICATION SIMULEE : trajet termine pour TU702", timeout=8)
                time.sleep(0.2)
                send(5001, f"31;1;SIM;{time.time_ns()};flight=TU702,delay=40")
                wait_text(logs["A"], "retard ignore pour TU702 : trajet termine")
            finally:
                for proc in reversed(processes): proc.terminate()
                for proc in reversed(processes):
                    try: proc.wait(timeout=8)
                    except subprocess.TimeoutExpired: proc.kill(); proc.wait()
                for stream in streams: stream.close()

    def test_no_bus_is_retried_when_a_bus_is_released(self):
        env = os.environ.copy(); env["AIRPORT_HOST"] = "127.0.0.1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        with tempfile.TemporaryDirectory() as tmp:
            processes, streams, logs = [], [], {}
            def start(name, command, port):
                path = Path(tmp) / (name + ".log"); stream = path.open("w", encoding="utf-8")
                streams.append(stream); logs[name] = path
                proc = subprocess.Popen(command, cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT)
                processes.append(proc); wait_port(port, proc)
            try:
                start("B", [sys.executable, "-u", str(ROOT / "tests/fake_context_predictor.py")], 5002)
                start("C", [str(ROOT / "bin/node_c"), "--timeout-ms", "1000"], 5003)
                start("P", [str(ROOT / "bin/node_p"), "--trip-ms", "1800", "--bus-timeout-ms", "300"], 5004)
                start("A", [str(ROOT / "bin/node_a")], 5001)
                for n in range(1, 6):
                    stamp = time.time_ns()
                    send(5004, f"{n};9;FILL;{stamp};flight=F{n},conn=1,level=FAIBLE,src_ts={stamp},risk=0.01,policy=ai")
                wait_text(logs["P"], *(f"GROUPE F{n} " for n in range(1, 6)))
                stamp = time.time_ns()
                send(5001, f"20;1;SIM;{stamp};flight=TU701,delay=20")
                wait_text(logs["C"], "RECU ACK TU701 (reservation bus : NO_BUS)")
                output = wait_text(logs["C"], "BUS DISPONIBLE : nouvelle demande pour TU701",
                                   "RECU ACK TU701 (reservation bus : OK)", timeout=12)
                self.assertEqual(output.count("BUS DISPONIBLE : nouvelle demande pour TU701"), 1)
                wait_text(logs["P"], "GROUPE TU701 (35 correspondances", "NOTIFICATION SIMULEE : trajet termine pour TU701", timeout=8)
            finally:
                for proc in reversed(processes): proc.terminate()
                for proc in reversed(processes):
                    try: proc.wait(timeout=8)
                    except subprocess.TimeoutExpired: proc.kill(); proc.wait()
                for stream in streams: stream.close()

    def test_security_and_bus_events_recalculate_and_reorder_waiting_groups(self):
        env = os.environ.copy()
        env["AIRPORT_HOST"] = "127.0.0.1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        with tempfile.TemporaryDirectory() as tmp:
            processes, streams, logs = [], [], {}
            def start(name, command, port):
                path = Path(tmp) / (name + ".log")
                stream = path.open("w", encoding="utf-8")
                streams.append(stream); logs[name] = path
                proc = subprocess.Popen(command, cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT)
                processes.append(proc); wait_port(port, proc)
            try:
                start("B", [sys.executable, "-u", str(ROOT / "tests/fake_context_predictor.py")], 5002)
                start("C", [str(ROOT / "bin/node_c"), "--timeout-ms", "2000"], 5003)
                start("P", [str(ROOT / "bin/node_p"), "--trip-ms", "5000", "--bus-timeout-ms", "10000"], 5004)
                start("A", [str(ROOT / "bin/node_a")], 5001)
                for n in range(1, 6):
                    stamp = time.time_ns()
                    send(5004, f"{n};9;FILL;{stamp};flight=F{n},conn=1,level=FAIBLE,src_ts={stamp},risk=0.01,policy=ai")
                wait_text(logs["P"], *(f"GROUPE F{n} " for n in range(1, 6)))
                for n, flight, delay in [(20, "TU701", 20), (21, "TU702", 5)]:
                    stamp = time.time_ns()
                    send(5001, f"{n};1;SIM;{stamp};flight={flight},delay={delay}")
                wait_text(logs["C"], "ENVOI TRAITER_GROUPE -> P pour TU701", "ENVOI TRAITER_GROUPE -> P pour TU702")
                stamp = time.time_ns()
                send(5004, f"30;3;SIM;{stamp};queue=150")
                wait_text(logs["C"], "CONTEXTE : risque actualise TU701 risque=0.60", timeout=6)
                send(5004, f"31;4;SIM;{time.time_ns()};buses=4")
                wait_text(logs["P"], "PANNE DE BUS : capacite 4 bus", "PRIORITE ACTUALISEE TU701", "PRIORITE ACTUALISEE TU702")
                output = wait_text(logs["P"], "FILE BUS : selection TU701", "FILE BUS : selection TU702", timeout=12)
                self.assertLess(output.index("FILE BUS : selection TU701"), output.index("FILE BUS : selection TU702"))
                self.assertIn("risque=0.600", output[output.index("FILE BUS : selection TU701"):])
            finally:
                for proc in reversed(processes):
                    proc.terminate()
                for proc in reversed(processes):
                    try:
                        proc.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        proc.kill(); proc.wait()
                for stream in streams:
                    stream.close()


if __name__ == "__main__":
    unittest.main()
