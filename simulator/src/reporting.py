"""Small table/figure reporting helpers, reused by both experiments.

Keeps the experiments focused on the science; this module handles pretty-printing,
CSV export, and the results directory. No matplotlib import at module load -- figures
are optional and imported lazily so the table-only path has no hard GUI dependency.
"""

from __future__ import annotations

import csv
from pathlib import Path

SIMULATOR_ROOT = Path(__file__).resolve().parent.parent
RESULTS_DIR = SIMULATOR_ROOT / "results"


def ensure_results_dir() -> Path:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    return RESULTS_DIR


def print_table(title: str, headers: list[str], rows: list[list]) -> None:
    """Print a fixed-width table to stdout."""
    cols = [headers] + [[str(c) for c in r] for r in rows]
    widths = [max(len(str(row[i])) for row in cols) for i in range(len(headers))]
    sep = "  "
    line = sep.join(h.ljust(widths[i]) for i, h in enumerate(headers))
    print()
    print(title)
    print("-" * len(line))
    print(line)
    print("-" * len(line))
    for r in rows:
        print(sep.join(str(c).ljust(widths[i]) for i, c in enumerate(r)))
    print("-" * len(line))


def write_csv(name: str, headers: list[str], rows: list[list]) -> Path:
    """Write a results table to results/<name>.csv. Returns the path."""
    ensure_results_dir()
    path = RESULTS_DIR / name
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        for r in rows:
            w.writerow(r)
    return path


def save_figure(fig, name: str) -> Path:
    """Save a matplotlib figure to results/<name>. Returns the path."""
    ensure_results_dir()
    path = RESULTS_DIR / name
    fig.savefig(path, dpi=130, bbox_inches="tight")
    return path
