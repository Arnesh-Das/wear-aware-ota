"""Stream the Alibaba SSD zips, audit SMART coverage, and keep a manageable sample.

Input (data_external/alibaba_ssd/): smartlog2018ssd.zip, smartlog2019ssd.zip (one CSV per day,
columns disk_id, ds, model, n_<id>, r_<id>) and ssd_failure_label.csv.zip.

Output:
  prepared/labels.parquet            one row per failed drive: model, disk_id, failure_date
  prepared/smart/part-*.parquet      daily rows of all failed drives + a fixed sample of healthy ones
  results_realdata/audit_coverage.csv  share of rows with a value, per model and SMART column

The full data is ~200 million rows, more than this laptop's RAM, so each daily file is read,
filtered and written out before the next one is opened.

    python -m realdata.prepare_alibaba                    # healthy sample 40 per mille (~4 %)
    python -m realdata.prepare_alibaba --limit-days 20    # quick look
"""

from __future__ import annotations

import argparse
import io
import json
import zipfile

import numpy as np
import pandas as pd

from .common import DATA, OUT, WORK, attr_id, ensure_dirs, keep_healthy


def _norm_cols(df: pd.DataFrame) -> pd.DataFrame:
    df.columns = [c.strip().lower() for c in df.columns]
    return df.rename(columns={"disk": "disk_id", "serial_number": "disk_id", "date": "ds"})


def _to_date(s: pd.Series) -> pd.Series:
    """ds / failure_time come as 20180101, '2018-01-01' or '2018-01-01 12:00:00'."""
    s = s.astype(str).str.strip()
    out = pd.to_datetime(s, format="%Y%m%d", errors="coerce")
    rest = out.isna()
    out[rest] = pd.to_datetime(s[rest], errors="coerce")
    return out.dt.normalize()


def load_labels() -> pd.DataFrame:
    path = DATA / "ssd_failure_label.csv.zip"
    with zipfile.ZipFile(path) as z:
        name = next(n for n in z.namelist() if n.endswith(".csv"))
        lab = _norm_cols(pd.read_csv(z.open(name)))
    lab["failure_date"] = _to_date(lab["failure_time"])
    lab = (lab.dropna(subset=["failure_date"])
              .groupby(["model", "disk_id"], as_index=False)["failure_date"].min())
    return lab


def daily_members(z: zipfile.ZipFile) -> list[str]:
    return sorted(n for n in z.namelist() if n.endswith(".csv"))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--healthy-per-mille", type=int, default=40,
                    help="share of healthy drives kept (40 = ~20k drives, fits in 16 GB RAM)")
    ap.add_argument("--limit-days", type=int, default=0, help="only the first N days of each year")
    args = ap.parse_args()
    ensure_dirs()
    smart_dir = WORK / "smart"
    smart_dir.mkdir(exist_ok=True)
    for old in smart_dir.glob("part-*.parquet"):
        old.unlink()

    labels = load_labels()
    labels.to_parquet(WORK / "labels.parquet", index=False)
    # Needed downstream to undo the sampling: each kept healthy drive stands for
    # 1000 / healthy_per_mille real ones, each failed drive for itself.
    (WORK / "meta.json").write_text(json.dumps({"healthy_per_mille": args.healthy_per_mille}))
    failed = set(zip(labels["model"], labels["disk_id"]))
    print(f"[prepare] failure labels: {len(labels)} failed drives across "
          f"{labels['model'].nunique()} models")

    coverage: dict[str, pd.Series] = {}
    rows_per_model: dict[str, int] = {}
    seen: set[tuple[str, int]] = set()
    part = 0
    for year in ("2018", "2019"):
        path = DATA / f"smartlog{year}ssd.zip"
        with zipfile.ZipFile(path) as z:
            members = daily_members(z)
            if args.limit_days:
                members = members[:args.limit_days]
            for i, name in enumerate(members, 1):
                df = _norm_cols(pd.read_csv(io.BytesIO(z.read(name)), low_memory=False))
                df["ds"] = _to_date(df["ds"])
                attrs = [c for c in df.columns if attr_id(c)]
                df[attrs] = df[attrs].apply(pd.to_numeric, errors="coerce").astype("float32")

                # Coverage audit on ALL rows, before sampling.
                for model, g in df.groupby("model"):
                    cnt = g[attrs].notna().sum()
                    coverage[model] = coverage.get(model, 0) + cnt
                    rows_per_model[model] = rows_per_model.get(model, 0) + len(g)

                keys = list(zip(df["model"], df["disk_id"]))
                keep = np.fromiter(((k in failed) or keep_healthy(k[0], int(k[1]), args.healthy_per_mille)
                                    for k in keys), dtype=bool, count=len(keys))
                kept = df[keep]
                seen.update(zip(kept["model"], kept["disk_id"]))
                kept.to_parquet(smart_dir / f"part-{part:05d}.parquet", index=False)
                part += 1
                if i % 30 == 0 or i == len(members):
                    print(f"[prepare] {year}: {i}/{len(members)} days, kept {len(kept)} of {len(df)} rows today")

    cov = pd.DataFrame({m: coverage[m] / rows_per_model[m] for m in coverage}).T
    cov.index.name = "model"
    cov = cov[sorted(cov.columns, key=lambda c: (attr_id(c)[1], attr_id(c)[0]))]
    cov.round(3).to_csv(OUT / "audit_coverage.csv")
    n_failed_seen = len(failed & seen)
    print(f"[prepare] drives kept: {len(seen)} ({n_failed_seen} failed, {len(seen) - n_failed_seen} healthy)")
    print(f"[prepare] coverage audit -> {OUT / 'audit_coverage.csv'}")
    present = (cov > 0.5).sum()
    print("[prepare] SMART raw columns present (>50 % rows) per number of models:")
    print("  " + ", ".join(f"{c}:{int(present[c])}" for c in cov.columns if c.startswith("r_")))


if __name__ == "__main__":
    main()
