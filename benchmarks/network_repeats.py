"""Repete la mesure TCP sequentiellement et produit un bilan des series."""
import argparse
import csv
import statistics
import subprocess
import sys
from pathlib import Path

from network_benchmark import RATES, plot_svg


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, help="nouveau repertoire de sortie")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--seconds", type=float, default=3)
    parser.add_argument("--ack-wait", type=float, default=5)
    args = parser.parse_args()
    if args.runs < 1 or args.seconds <= 0 or args.ack_wait <= 0:
        parser.error("les nombres de series et durees doivent etre positifs")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=False)
    all_rows = []
    for number in range(1, args.runs + 1):
        target = out / f"run_{number}"
        print(f"Serie {number}/{args.runs}", flush=True)
        subprocess.run([sys.executable, str(Path(__file__).with_name("network_benchmark.py")),
                        "--out", str(target), "--seconds", str(args.seconds),
                        "--ack-wait", str(args.ack_wait)], check=True)
        with (target / "network_summary.csv").open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                row["run"] = number
                all_rows.append(row)
    combined = []
    for rate in RATES:
        rows = [r for r in all_rows if int(r["target_rate"]) == rate]
        means = [float(r["rtt_mean_ms"]) for r in rows if r["rtt_mean_ms"]]
        maxima = [float(r["rtt_max_ms"]) for r in rows if r["rtt_max_ms"]]
        combined.append(dict(target_rate=rate, runs=len(rows), seconds_per_run=args.seconds,
                             sent=sum(int(r["sent"]) for r in rows),
                             acknowledged=sum(int(r["acknowledged"]) for r in rows),
                             unconfirmed=sum(int(r["unconfirmed"]) for r in rows),
                             duplicates=sum(int(r["duplicates"]) for r in rows),
                             mean_ack_rate_per_s=statistics.mean(float(r["ack_rate_per_s"]) for r in rows),
                             rtt_mean_ms=statistics.mean(means) if means else None,
                             rtt_max_ms=max(maxima) if maxima else None))
    with (out / "network_repeated_summary.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=combined[0].keys())
        writer.writeheader(); writer.writerows(combined)
    plot_svg(combined, out / "network_repeated_rtt.svg")
    print(f"Bilan : {out / 'network_repeated_summary.csv'}")


if __name__ == "__main__":
    main()
