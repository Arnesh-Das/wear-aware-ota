#!/usr/bin/env python3
"""Figures for the ESP8266 NOR endurance experiment (docs/wear_experiment.md).

    python tools/plot_nor_endurance.py        -> docs/figures/nor_endurance.png, nor_ab_control.png
"""

from __future__ import annotations

import csv
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np

REPO = Path(__file__).resolve().parent.parent
LOGS = REPO / "simulator" / "data"
OUT = REPO / "docs" / "figures"


def rows(path: Path) -> list[dict]:
    with open(path, newline="") as f:
        return list(csv.DictReader(line for line in f if not line.startswith("#")))


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)

    # Run 3 (200k, sector already carried 10,000 cycles from run 1) + run 4 (to failure).
    r3 = [r for r in rows(LOGS / "chip_logs" / "esp8266_nor_200k.csv") if r["ref_erase_us"]]
    r4 = rows(LOGS / "chip_logs" / "esp8266_nor_to_failure.csv")
    r4n = [r for r in r4 if r["row_kind"] == "normal" and r["ref_erase_us"]]
    life = np.array([10_000 + int(r["cycle"]) for r in r3] + [int(r["lifetime_cycles"]) for r in r4n])
    target = np.array([int(r["erase_latency_us"]) for r in r3 + r4n], dtype=float)
    ref = np.array([int(r["ref_erase_us"]) for r in r3 + r4n], dtype=float)
    delta = np.array([float(r["delta_erase_us"]) for r in r3 + r4n])
    errors = [int(r["lifetime_cycles"]) for r in r4 if int(r["bit_errors"]) > 0]

    k = 25

    def smooth(x, y):
        """Moving mean without edge artefacts; x is trimmed to match."""
        return x[k // 2: len(x) - k // 2], np.convolve(y, np.ones(k) / k, mode="valid")

    # Plot run 3 and run 4 separately so the line does not bridge the gap between them.
    split = len(r3)
    pieces = [slice(0, split), slice(split, len(life))]
    fig, (a, b) = plt.subplots(2, 1, figsize=(10, 6.6), sharex=True)
    for j, s in enumerate(pieces):
        a.plot(*smooth(life[s] / 1000, target[s]), color="#1f5fa8", lw=1.3,
               label="worn target sector 83" if j == 0 else None)
        a.plot(*smooth(life[s] / 1000, ref[s]), color="#9a9a9a", lw=1.3,
               label="fresh reference sector 115" if j == 0 else None)
        b.plot(*smooth(life[s] / 1000, delta[s]), color="#1f5fa8", lw=1.3,
               label="target minus reference" if j == 0 else None)
    a.set_ylabel("erase time (us)")
    a.set_title("ESP8266 NOR flash: erase timing vs lifetime cycles (real hardware, 25-sample moving mean)")
    a.legend(loc="lower right", frameon=False)
    for i, e in enumerate(errors):
        b.axvline(e / 1000, color="#c62828", ls="--", lw=1.2,
                  label="the two single-bit read errors" if i == 0 else None)
    b.axvline(100, color="#555555", ls=":", lw=1.2, label="datasheet rated 100k cycles")
    b.set_ylabel("difference (us)")
    b.set_ylim(1.0, 5.0)
    b.set_xlabel("lifetime erase/program cycles on the target sector (thousands)")
    b.legend(loc="lower left", frameon=False, ncol=3)
    for ax in (a, b):
        ax.grid(alpha=0.3)
        ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    fig.savefig(OUT / "nor_endurance.png", dpi=120)

    ab = rows(LOGS / "wear_ab" / "wear_ab_20260907_141143.csv")
    d = np.array([int(r["worn_us"]) - int(r["fresh_us"]) for r in ab if r.get("fresh_us")])
    fig, ax = plt.subplots(figsize=(7.5, 3.8))
    vals, counts = np.unique(d, return_counts=True)
    ax.bar(vals, counts, width=0.6, color="#1f5fa8")
    ax.axvline(7, color="#c62828", ls="--", lw=1.4, label="+7 us 'wear' seen in the uncontrolled run 1")
    ax.axvline(d.mean(), color="#2e7d32", lw=1.6, label=f"paired mean difference {d.mean():+.3f} us")
    ax.set_xlabel("worn minus fresh erase time, same moment (us)")
    ax.set_ylabel("number of pairs")
    ax.set_title(f"A/B control: worn (10k cycles) vs never-used sector, {len(d)} interleaved pairs")
    ax.legend(frameon=False, loc="upper right")
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    fig.savefig(OUT / "nor_ab_control.png", dpi=120)
    print(f"wrote {OUT / 'nor_endurance.png'} and {OUT / 'nor_ab_control.png'}; "
          f"lifetime {life.min()}..{life.max()}, bit errors at {errors}")


if __name__ == "__main__":
    main()
