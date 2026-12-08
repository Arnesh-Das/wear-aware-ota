#!/usr/bin/env python3
"""Capture and analyse the worn-vs-fresh A/B control run.

Answers the one question the endurance curve cannot: was the erase-latency drift real
WEAR, or just the board warming up?

Because the two sectors are measured interleaved, any thermal/clock/supply drift over the
run hits both almost equally and cancels in the paired difference. So we analyse the
PAIRED differences (worn - fresh), not the two means separately -- that is what makes the
result robust to temperature.

    python tools/run_wear_ab.py --port COM7
    python tools/run_wear_ab.py --analyze simulator/data/chip_logs/wear_ab_....csv
"""

from __future__ import annotations

import argparse
import math
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
# A/B runs have their own three-column schema, so they must NOT land in chip_logs/:
# calibration.load_chip_logs() reads every CSV there and expects the wear-log schema.
OUT_DIR = REPO / "simulator" / "data" / "wear_ab"


def capture(port: str, baud: int, out_path: Path, timeout_min: float) -> None:
    try:
        import serial
    except ImportError:
        raise SystemExit("pyserial is required:  python -m pip install pyserial")

    print(f"opening {port} @ {baud}")
    with serial.Serial(port, baud, timeout=2) as ser:
        ser.dtr = False
        ser.rts = True
        time.sleep(0.1)
        ser.rts = False
        time.sleep(0.2)
        ser.reset_input_buffer()

        deadline = time.time() + timeout_min * 60
        started = False
        rows = 0
        with open(out_path, "w", encoding="utf-8", newline="") as fh:
            print(f"writing {out_path.relative_to(REPO)}\n")
            while time.time() < deadline:
                raw = ser.readline()
                if not raw:
                    continue
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if line.startswith("iter,"):
                    started = True
                if started:
                    fh.write(line + "\n")
                    fh.flush()
                    if not line.startswith(("iter,", "#")):
                        rows += 1
                        if rows % 50 == 0:
                            print(f"  {rows} pairs ...")
                else:
                    print(f"  | {line}")
                if "run complete" in line:
                    print("\nrun complete.")
                    break
            else:
                print("\ntimeout reached.")
    print(f"{rows} paired samples -> {out_path}")


def analyze(path: Path) -> None:
    worn, fresh = [], []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("iter,"):
            continue
        p = line.split(",")
        if len(p) < 3:
            continue
        w, f = int(p[1]), int(p[2])
        if w == 0 or f == 0:      # flash API failure marker
            continue
        worn.append(w)
        fresh.append(f)

    n = len(worn)
    if n < 30:
        raise SystemExit(f"only {n} usable pairs -- need at least 30 for a meaningful test")

    diffs = [w - f for w, f in zip(worn, fresh)]
    md = statistics.mean(diffs)
    sd = statistics.stdev(diffs)
    se = sd / math.sqrt(n)
    t = md / se if se > 0 else float("inf")
    # n is large, so the t distribution is ~normal; two-sided p via the error function.
    p = math.erfc(abs(t) / math.sqrt(2))
    ci = 1.96 * se

    print(f"\npaired samples      : {n}")
    print(f"worn  sector mean   : {statistics.mean(worn):8.2f} us  (sd {statistics.stdev(worn):.2f})")
    print(f"fresh sector mean   : {statistics.mean(fresh):8.2f} us  (sd {statistics.stdev(fresh):.2f})")
    print(f"\npaired difference   : {md:+.3f} us  (worn - fresh)")
    print(f"95% CI              : [{md - ci:+.3f}, {md + ci:+.3f}] us")
    print(f"t = {t:.2f}   p = {p:.3g}   (two-sided, paired)")

    sign_consistency = sum(1 for d in diffs if d > 0) / n
    print(f"pairs where worn is slower: {sign_consistency * 100:.1f}%")

    print("\nVERDICT")
    if p >= 0.05:
        print("  NOT SIGNIFICANT. The endurance-run drift is consistent with thermal")
        print("  warm-up, not measurable wear at 10k cycles. Report it as such, and")
        print("  re-run the endurance test to a higher cycle count if you need the signal.")
    elif md <= 0:
        print("  SIGNIFICANT BUT NEGATIVE -- the worn sector is FASTER. That is not wear;")
        print("  suspect a systematic difference between the two sectors or an ordering")
        print("  artefact. Do not report this as an endurance result.")
    else:
        print(f"  SIGNIFICANT WEAR. The worn sector erases {md:.2f} us slower than an")
        print("  interleaved fresh control, so the drift is NOT explained by temperature.")
        print("  This is a measured endurance effect at ~10k cycles.")
    print("\n  Caveats to state in the write-up: n=1 board, n=1 sector pair, one flash part.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", help="serial port, e.g. COM7")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--out", default=None)
    ap.add_argument("--analyze", type=Path, help="skip capture; analyse this CSV")
    ap.add_argument("--timeout-min", type=float, default=60.0)
    args = ap.parse_args()

    if args.analyze:
        analyze(args.analyze)
        return
    if not args.port:
        raise SystemExit("need --port (or --analyze <csv>)")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / (args.out or f"wear_ab_{datetime.now():%Y%m%d_%H%M%S}.csv")
    capture(args.port, args.baud, out, args.timeout_min)
    analyze(out)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\ninterrupted -- partial CSV retained; re-run with --analyze to use it.")
