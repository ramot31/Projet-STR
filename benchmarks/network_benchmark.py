"""Mesure locale du transport TCP avec ACK, sans IA ni decision metier.

Compiler `make bin/network_echo` puis lancer :
python3 benchmarks/network_benchmark.py --out logs/network_essai_1 --seconds 3
Le repertoire de sortie doit etre nouveau pour ne jamais ecraser des mesures.
"""
import argparse
import csv
import os
import platform
import socket
import statistics
import subprocess
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RATES = (10, 100, 1000)


def listen():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(256)
    sock.settimeout(0.2)
    return sock


def free_port():
    with listen() as sock:
        return sock.getsockname()[1]


def experiment(rate, seconds, timeout_s):
    with listen() as replies:
        request_port = free_port()
        env = os.environ.copy()
        env["AIRPORT_HOST"] = "127.0.0.1"
        server = subprocess.Popen([str(ROOT / "bin/network_echo"), str(request_port),
                                   str(replies.getsockname()[1])], cwd=ROOT, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        sent, received, latencies = {}, {}, {}
        lock = threading.Lock()
        stop = threading.Event()
        def read_replies():
            while not stop.is_set():
                try:
                    conn, _ = replies.accept()
                except socket.timeout:
                    continue
                with conn:
                    conn.settimeout(1)
                    data = b""
                    try:
                        while b"\n" not in data and len(data) < 256:
                            part = conn.recv(256 - len(data))
                            if not part:
                                break
                            data += part
                    except OSError:
                        continue
                arrival = time.perf_counter_ns()
                try:
                    seq = int(data.split(b";", 4)[4].split(b"=", 1)[1].strip())
                except (ValueError, IndexError):
                    continue
                with lock:
                    received[seq] = received.get(seq, 0) + 1
                    if seq in sent and seq not in latencies:
                        latencies[seq] = (arrival - sent[seq]) / 1_000_000

        try:
            if server.stdout.readline().strip() != "READY":
                raise RuntimeError("Le serveur de mesure ne demarre pas")
            worker = threading.Thread(target=read_replies, daemon=True)
            worker.start()
            total = int(rate * seconds)
            start = time.perf_counter_ns()
            failed = 0
            with socket.create_connection(("127.0.0.1", request_port), timeout=2) as conn:
                conn.settimeout(2)
                for seq in range(1, total + 1):
                    due = start + int((seq - 1) * 1_000_000_000 / rate)
                    delay = (due - time.perf_counter_ns()) / 1_000_000_000
                    if delay > 0:
                        time.sleep(delay)
                    line = f"{seq};11;BENCH;1;seq={seq}\n".encode("ascii")
                    with lock:
                        sent[seq] = time.perf_counter_ns()
                    try:
                        conn.sendall(line)
                    except OSError:
                        with lock:
                            sent.pop(seq, None)
                        failed = total - seq + 1
                        break
                elapsed_send = (time.perf_counter_ns() - start) / 1_000_000_000
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                with lock:
                    if len(latencies) >= len(sent):
                        break
                time.sleep(0.01)
            elapsed_ack = (time.perf_counter_ns() - start) / 1_000_000_000
            stop.set()
            worker.join(timeout=2)
            with lock:
                samples = sorted(latencies.items())
                unique = len(samples)
                duplicates = sum(max(0, n - 1) for n in received.values())
                unknown = sum(n for seq, n in received.items() if seq not in sent)
                durations = list(latencies.values())
                row = dict(target_rate=rate, duration_s=seconds, attempted=total,
                           sent=len(sent), send_failed=failed, acknowledged=unique,
                           unconfirmed=len(sent) - unique, duplicates=duplicates,
                           unknown_acks=unknown,
                           send_rate_per_s=len(sent) / max(elapsed_send, seconds),
                           ack_rate_per_s=unique / max(elapsed_ack, seconds),
                           rtt_mean_ms=statistics.mean(durations) if durations else None,
                           rtt_max_ms=max(durations) if durations else None)
            return row, samples
        finally:
            stop.set()
            server.terminate()
            server.wait(timeout=3)
            server.stdout.close()


def plot_svg(rows, path):
    # SVG autonome : permet d'inclure la figure sans dependance graphique.
    values = [row["rtt_mean_ms"] for row in rows]
    ymax = max(max((v for v in values if v is not None), default=0) * 1.2, 1)
    xs = [90, 300, 510]
    pts = [(x, 220 - 160 * v / ymax) if v is not None else None for x, v in zip(xs, values)]
    lines = ['<svg xmlns="http://www.w3.org/2000/svg" width="600" height="300" viewBox="0 0 600 300">',
             '<rect width="600" height="300" fill="white"/>',
             '<text x="300" y="28" text-anchor="middle" font-family="sans-serif" font-size="17">RTT moyen observe - boucle locale</text>',
             '<path d="M60 55 V220 H550" fill="none" stroke="#333"/>',
             f'<text x="10" y="65" font-family="sans-serif" font-size="12">{ymax:.1f} ms</text>',
             '<text x="35" y="224" font-family="sans-serif" font-size="12">0</text>']
    for x, point, rate, val in zip(xs, pts, RATES, values):
        lines.append(f'<text x="{x}" y="245" text-anchor="middle" font-family="sans-serif" font-size="12">{rate}</text>')
        if point is None:
            lines.append(f'<text x="{x}" y="205" text-anchor="middle" font-family="sans-serif" font-size="12">aucun ACK</text>')
        else:
            _, y = point
            lines.extend([f'<circle cx="{x}" cy="{y:.1f}" r="4" fill="#1463a8"/>',
                          f'<text x="{x}" y="{y-8:.1f}" text-anchor="middle" font-family="sans-serif" font-size="12">{val:.2f}</text>'])
    for left, right in zip(pts, pts[1:]):
        if left is not None and right is not None:
            lines.append(f'<line x1="{left[0]}" y1="{left[1]:.1f}" x2="{right[0]}" y2="{right[1]:.1f}" stroke="#1463a8" stroke-width="2"/>')
    lines.append('<text x="300" y="275" text-anchor="middle" font-family="sans-serif" font-size="13">Charge cible (messages/s)</text></svg>')
    path.write_text('\n'.join(lines), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True, help="nouveau repertoire de resultats")
    ap.add_argument("--seconds", type=float, default=3)
    ap.add_argument("--ack-wait", type=float, default=5)
    args = ap.parse_args()
    if args.seconds <= 0 or args.ack_wait <= 0:
        ap.error("les durees doivent etre positives")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=False)
    rows, all_samples = [], []
    for rate in RATES:
        row, samples = experiment(rate, args.seconds, args.ack_wait)
        rows.append(row)
        all_samples.extend((rate, seq, rtt) for seq, rtt in samples)
        print(f"{rate}/s : {row['acknowledged']}/{row['sent']} confirmes, "
              f"debit envoi {row['send_rate_per_s']:.1f}/s, RTT moy {row['rtt_mean_ms']} ms", flush=True)
    with (out / "network_summary.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys())
        writer.writeheader(); writer.writerows(rows)
    with (out / "network_rtt.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f); writer.writerow(("target_rate", "seq", "rtt_ms")); writer.writerows(all_samples)
    (out / "environment.txt").write_text(
        f"Plateforme: {platform.platform()}\nPython: {platform.python_version()}\n"
        f"Transport: boucle locale TCP, connexion requetes persistante, ACK TCP separe\n"
        f"Duree cible: {args.seconds}s; attente ACK: {args.ack_wait}s\n"
        "RTT inclut le programme echo et les deux connexions, pas l'IA.\n"
        "Non confirmes = pas d'ACK dans la fenetre, pas necessairement perdus.\n",
        encoding="utf-8")
    plot_svg(rows, out / "network_rtt.svg")
    print(f"Resultats : {out}")


if __name__ == "__main__":
    main()
