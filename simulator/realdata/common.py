"""Paths, signal families and small helpers shared by the real-data pipeline."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
# Environment overrides exist only for pipeline tests on synthetic stand-in data, so that a
# test run can never write into the real results folder.
DATA = Path(os.environ.get("FYP_ALIBABA_DIR", REPO / "data_external" / "alibaba_ssd"))
WORK = DATA / "prepared"                              # intermediate parquet files
OUT = Path(os.environ.get("FYP_REALDATA_OUT", REPO / "simulator" / "results_realdata"))

SEEDS: tuple[int, ...] = (20260625, 20260626, 20260627, 20260628, 20260629)
HORIZON_DAYS = 30            # label: the drive fails within this many days
SEQ_DAYS = 30                # history window for the LSTM and the temporal features
SPLIT_DATE = "2019-07-01"    # train on days before, test on days after (and on other disks)

# SMART attribute IDs grouped into the project's signal families. Which of these exist is
# decided by the audit in prepare_alibaba.py; vendors report different subsets.
FAMILIES: dict[str, tuple[int, ...]] = {
    "reserve": (5, 170, 180, 232),        # reallocated / available reserved space / unused reserve
    "ecc": (187, 195, 197, 198, 199),     # uncorrectable, ECC recovered, pending, CRC
    "pe_fail": (171, 172, 181, 182),      # program / erase fail counts
    "wear": (173, 177, 233),              # wear levelling / media wearout
    "usage": (9, 12, 174, 241, 242),      # power-on hours, power cycles, unsafe shutdown, host I/O
}

_ATTR = re.compile(r"^([rn])_(\d+)$")


def attr_id(col: str) -> tuple[str, int] | None:
    """'r_5' -> ('r', 5); anything else -> None."""
    m = _ATTR.match(col)
    return (m.group(1), int(m.group(2))) if m else None


def family_of(col: str) -> str:
    """Signal family of a feature column (feature names start with r_<id> or n_<id>)."""
    base = col.split("__")[0]
    a = attr_id(base)
    if a:
        for fam, ids in FAMILIES.items():
            if a[1] in ids:
                return fam
    return "other"


def keep_healthy(model: str, disk_id: int, per_mille: int) -> bool:
    """Deterministic, seed-free sample of healthy drives: the same drives on every run."""
    h = hashlib.sha256(f"{model}|{disk_id}".encode()).digest()
    return int.from_bytes(h[:4], "little") % 1000 < per_mille


def in_test_disks(model: str, disk_id: int, test_share: int = 30) -> bool:
    """Disk-level split (percent of disks held out for testing), independent of the sample."""
    h = hashlib.sha256(f"split|{model}|{disk_id}".encode()).digest()
    return int.from_bytes(h[:4], "little") % 100 < test_share


def population_weights(df):
    """(mask, weights) that turn sampled drive-days back into the real population.

    Sampling kept every failed drive but only healthy_per_mille / 1000 of healthy ones, and every
    day before a failure but only every 7th day otherwise. Metrics that depend on how common
    failures are (precision, PR-AUC) are therefore computed on the 7-day grid only, with each
    healthy drive's rows weighted by 1000 / healthy_per_mille."""
    import json

    import numpy as np

    per_mille = json.loads((WORK / "meta.json").read_text())["healthy_per_mille"]
    mask = (df["age_rows"] % 7 == 0).to_numpy()
    weights = np.where(df["failure_date"].isna(), 1000.0 / per_mille, 1.0)
    return mask, weights


def ensure_dirs() -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    OUT.mkdir(parents=True, exist_ok=True)
