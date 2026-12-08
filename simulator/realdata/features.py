"""Drive-day samples, labels and the train/validation/test split.

For each kept drive-day: the raw SMART values, their change over 7 and 30 days (signal
families only), and the label "this drive fails within HORIZON_DAYS". Rows on or after a
drive's failure day are dropped.

Split, built to avoid leakage:
  test  = held-out DISKS (common.in_test_disks) and days on/after SPLIT_DATE
  train = the other disks, days before SPLIT_DATE (15 % of those disks kept aside as validation)
Rows that are neither (other disks after the split date, test disks before it) are dropped,
so no disk and no time period appears on both sides.

Row thinning (keeps memory in check): every 7th day of every drive, plus every day in the
last 120 days before a failure.

Output: prepared/features.parquet, prepared/feature_columns.txt
"""

from __future__ import annotations

import hashlib

import numpy as np
import pandas as pd
import pyarrow.dataset as pads

from .common import FAMILIES, HORIZON_DAYS, OUT, SPLIT_DATE, WORK, attr_id, in_test_disks

MIN_COVERAGE = 0.5        # a raw column is used if it has values in >= 50 % of rows of some model
DENSE_DAYS_BEFORE_FAIL = 120


def chosen_columns() -> list[str]:
    cov = pd.read_csv(OUT / "audit_coverage.csv", index_col="model")
    cols = []
    for c in cov.columns:
        a = attr_id(c)
        if not a or cov[c].max() < MIN_COVERAGE:
            continue
        # raw values for everything; normalised values only for the reserve family, where the
        # vendor's 100 -> 0 scale is the meaningful "spare left" number
        if a[0] == "r" or a[1] in FAMILIES["reserve"]:
            cols.append(c)
    return cols


def _val_disk(model: str, disk_id: int) -> bool:
    h = hashlib.sha256(f"val|{model}|{disk_id}".encode()).digest()
    return int.from_bytes(h[:4], "little") % 100 < 15


def main() -> None:
    cols = chosen_columns()
    temporal = [c for c in cols if c.startswith("r_") and any(attr_id(c)[1] in ids for ids in FAMILIES.values())]
    print(f"[features] {len(cols)} SMART columns, temporal deltas for {len(temporal)}: {temporal}")

    ds = pads.dataset(WORK / "smart", format="parquet")
    df = ds.to_table(columns=["model", "disk_id", "ds"] + cols).to_pandas()
    labels = pd.read_parquet(WORK / "labels.parquet")
    df = df.merge(labels, on=["model", "disk_id"], how="left")
    df = df.sort_values(["model", "disk_id", "ds"]).reset_index(drop=True)
    print(f"[features] {len(df):,} drive-days, {df.groupby(['model', 'disk_id']).ngroups:,} drives")

    days_to_fail = (df["failure_date"] - df["ds"]).dt.days
    df = df[days_to_fail.isna() | (days_to_fail > 0)].copy()
    df["days_to_fail"] = (df["failure_date"] - df["ds"]).dt.days
    df["y"] = (df["days_to_fail"] <= HORIZON_DAYS).fillna(False).astype("int8")

    g = df.groupby(["model", "disk_id"], sort=False)
    for c in temporal:
        df[f"{c}__d7"] = (df[c] - g[c].shift(7)).astype("float32")
        df[f"{c}__d30"] = (df[c] - g[c].shift(30)).astype("float32")
    df["age_rows"] = g.cumcount().astype("int32")      # days of history seen so far

    dense = df["days_to_fail"].le(DENSE_DAYS_BEFORE_FAIL).fillna(False)
    df = df[dense | (df["age_rows"] % 7 == 0)].copy()

    keys = list(zip(df["model"], df["disk_id"]))
    test_disk = np.array([in_test_disks(m, int(d)) for m, d in keys])
    val_disk = np.array([_val_disk(m, int(d)) for m, d in keys])
    late = (df["ds"] >= pd.Timestamp(SPLIT_DATE)).to_numpy()
    split = np.full(len(df), "", dtype=object)
    split[test_disk & late] = "test"
    split[~test_disk & ~late & ~val_disk] = "train"
    split[~test_disk & ~late & val_disk] = "val"
    df["split"] = split
    df = df[df["split"] != ""].copy()

    feats = cols + [c for c in df.columns if "__d" in c] + ["age_rows"]
    df[["model", "disk_id", "ds", "failure_date", "days_to_fail", "y", "split"] + feats].to_parquet(
        WORK / "features.parquet", index=False)
    (WORK / "feature_columns.txt").write_text("\n".join(feats))

    # Leakage checks, printed so they are part of the run log.
    tr = set(zip(df.loc[df.split != "test", "model"], df.loc[df.split != "test", "disk_id"]))
    te = set(zip(df.loc[df.split == "test", "model"], df.loc[df.split == "test", "disk_id"]))
    print(f"[features] disks in both train/val and test: {len(tr & te)} (must be 0)")
    print(f"[features] last train/val day {df.loc[df.split != 'test', 'ds'].max().date()}, "
          f"first test day {df.loc[df.split == 'test', 'ds'].min().date()}")
    for s in ("train", "val", "test"):
        part = df[df.split == s]
        print(f"[features] {s:5s}: {len(part):,} rows, {part['y'].sum():,} positive "
              f"({100 * part['y'].mean():.2f} %), {part.groupby(['model', 'disk_id']).ngroups:,} drives")
    print(f"[features] {len(feats)} features -> {WORK / 'features.parquet'}")


if __name__ == "__main__":
    main()
