#!/usr/bin/env python3
"""Capture an endurance run to a CSV file in simulator/data/chip_logs/.

Works for the ESP8266 NOR sketches and for the ESP32 + W25N01GV aging run
(RUN_WEAR_STRESS 1 in firmware/main/main.c), e.g.

    python tools/capture_wear_run.py --port COM7 --out w25n01_age_run1.csv --append

Resets the board, streams its serial output to disk, and draws a live progress bar:

    [##########--------------------]  33.1%  cycle 662,400/2,000,000  lifetime 872,750
    33.2 cyc/s  elapsed 5h32m  ETA 11h12m  failed 0  bit errors 0  delta +3.5 us

Stops on the sketch's "# run complete" marker, or on Ctrl-C -- and a Ctrl-C'd run still
leaves a valid CSV, because rows are flushed as they arrive.

    python tools/capture_wear_run.py --port COM7 --out esp8266_nor_to_failure.csv
    python tools/capture_wear_run.py --port COM7 --out esp8266_nor_to_failure.csv --append

Use --append after a reset or power loss: the sketch resumes from its flash checkpoint,
and the new rows are added to the same file. --no-reset attaches without rebooting the
board (useful if the capture script died but the board kept running).

The ESP8266 boot ROM prints at 74880 baud, so the first line or two after reset is
garbage at 115200. That is expected and is filtered out of the CSV.
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import serial
except ImportError:
    raise SystemExit("pyserial is required:  python -m pip install pyserial")

REPO = Path(__file__).resolve().parent.parent
CHIP_LOGS = REPO / "simulator" / "data" / "chip_logs"

ARMED_RE = re.compile(r"ARMED: max (\d+) cycles.*?resuming from run cycle (\d+)")


def fmt_duration(seconds: float) -> str:
    if seconds != seconds or seconds < 0:   # NaN or negative
        return "--"
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, _ = divmod(rem, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{s % 60:02d}s"


class Progress:
    """Single-line progress display, redrawn in place with a carriage return."""

    def __init__(self, total: int | None):
        self.total = total
        self.start_cycle: int | None = None
        self.start_time = time.time()
        self.cycle = 0
        self.lifetime = 0
        self.failed = 0
        self.bit_errors = 0
        self.delta: str = ""
        self.rate = 0.0
        self._last = (time.time(), 0)
        self.visible = False

    def update(self, row: dict[str, str]) -> None:
        now = time.time()
        self.cycle = int(row["cycle"])
        if self.start_cycle is None:
            self.start_cycle = self.cycle
            self._last = (now, self.cycle)
        self.lifetime = int(row.get("lifetime_cycles") or 0)
        self.failed = int(row.get("pe_fail_count") or 0)
        self.bit_errors += int(row.get("bit_errors") or 0)
        if row.get("delta_erase_us"):
            self.delta = row["delta_erase_us"]
        t0, c0 = self._last
        if now - t0 >= 5.0:   # smooth the rate over >= 5 s windows
            inst = (self.cycle - c0) / (now - t0)
            self.rate = inst if self.rate == 0 else 0.7 * self.rate + 0.3 * inst
            self._last = (now, self.cycle)
        self.draw()

    def draw(self) -> None:
        width = shutil.get_terminal_size((100, 20)).columns
        elapsed = fmt_duration(time.time() - self.start_time)
        if self.total:
            frac = min(self.cycle / self.total, 1.0)
            remaining = (self.total - self.cycle) / self.rate if self.rate > 0 else float("nan")
            bar_w = max(10, min(30, width - 100))
            filled = int(frac * bar_w)
            head = f"[{'#' * filled}{'-' * (bar_w - filled)}] {100 * frac:5.1f}% " \
                   f"{self.cycle:,}/{self.total:,}"
        else:
            remaining = float("nan")
            head = f"cycle {self.cycle:,}"
        # Highest priority first: failures and bit errors must never be cut off.
        parts = [
            head,
            f"failed {self.failed}",
            f"bits {self.bit_errors}",
            f"ETA {fmt_duration(remaining)}",
            f"{self.rate:.1f}/s",
            f"elapsed {elapsed}",
            f"life {self.lifetime:,}",
        ] + ([f"delta {self.delta}us"] if self.delta else [])
        line = parts[0]
        for part in parts[1:]:
            if len(line) + 3 + len(part) > width - 1:
                break
            line += " | " + part
        sys.stdout.write("\r" + line.ljust(width - 1))
        sys.stdout.flush()
        self.visible = True

    def message(self, text: str) -> None:
        """Print a normal line without leaving a half-drawn bar behind it."""
        if self.visible:
            sys.stdout.write("\r" + " " * (shutil.get_terminal_size((100, 20)).columns - 1) + "\r")
        print(text)
        if self.visible:
            self.draw()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", required=True, help="serial port, e.g. COM7")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--out", default=None,
                    help="output filename inside simulator/data/chip_logs/ "
                         "(default: esp8266_nor_<timestamp>.csv)")
    ap.add_argument("--append", action="store_true",
                    help="append to --out instead of overwriting (resume after a reset)")
    ap.add_argument("--no-reset", action="store_true",
                    help="attach without rebooting the board")
    ap.add_argument("--timeout-min", type=float, default=0.0,
                    help="give up after this many minutes (default 0 = never)")
    args = ap.parse_args()

    CHIP_LOGS.mkdir(parents=True, exist_ok=True)
    name = args.out or f"esp8266_nor_{datetime.now():%Y%m%d_%H%M%S}.csv"
    out_path = CHIP_LOGS / name
    mode = "a" if args.append else "w"

    print(f"opening {args.port} @ {args.baud}")
    with serial.Serial(args.port, args.baud, timeout=2) as ser:
        if not args.no_reset:
            # Toggle DTR/RTS to reset the board so we catch the run from its first line.
            ser.dtr = False
            ser.rts = True
            time.sleep(0.1)
            ser.rts = False
            time.sleep(0.2)
            ser.reset_input_buffer()

        deadline = time.time() + args.timeout_min * 60 if args.timeout_min > 0 else None
        rows = 0
        columns: list[str] | None = None
        progress = Progress(total=None)
        header_written = args.append and out_path.exists() and out_path.stat().st_size > 0

        with open(out_path, mode, encoding="utf-8", newline="") as fh:
            print(f"writing {out_path.relative_to(REPO)} ({'append' if args.append else 'new'})\n")
            while deadline is None or time.time() < deadline:
                raw = ser.readline()
                if not raw:
                    continue
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue

                m = ARMED_RE.search(line)
                if m:
                    progress.total = int(m.group(1))

                if line.startswith("cycle,"):
                    columns = line.split(",")
                    if not header_written:
                        fh.write(line + "\n")
                        header_written = True
                    fh.flush()
                    continue

                if line.startswith("#"):
                    fh.write(line + "\n")
                    fh.flush()
                    # Anomalies and the final summary must stay on screen.
                    if any(k in line for k in ("ANOMALY", "BITERR", "stopped", "totals", "WARNING", "already finished",
                                               "RETIRED", "BLOCK FAILED", "RESERVE EXHAUSTED")):
                        progress.message(f"  {line}")
                elif columns is not None and line[0].isdigit() and len(line.split(",")) == len(columns):
                    fh.write(line + "\n")
                    fh.flush()
                    rows += 1
                    progress.update(dict(zip(columns, line.split(","))))
                else:
                    progress.message(f"  | {line}")

                if "run complete" in line:
                    progress.message("\nrun complete.")
                    break
            else:
                progress.message("\ntimeout reached; stopping capture.")

    print(f"\n{rows} sample rows -> {out_path}")
    if rows == 0:
        print("No data captured. Is WEAR_ARMED set to 1 in the sketch?", file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\ninterrupted -- partial CSV retained and is still usable.")
