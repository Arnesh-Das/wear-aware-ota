"""Organic fleet simulator: rollouts over REAL drives with a LEARNED risk.

Differences from src/simulate.py (the hand-made model):
  * a fleet is 1000 real test drives, each at a random real day of its history;
  * a device's risk is the LightGBM probability that this drive fails within 30 days,
    calibrated on the validation disks (isotonic regression), instead of the logistic wear
    curve in which the spare reserve causes bricks by construction.

The one link that is still an assumption: an update write on a drive that is about to fail can
kill it. Brick probability per written device = min(1, k x risk), with the stress factor k swept
over K_VALUES. Everything else mirrors the existing simulator: the image is defective with
probability 0.3; a defective image that does not brick a device fails its boot check with
probability P_ROLLBACK (recoverable, observable); monitoring notices each failure with
probability 0.5 and halts after 4 noticed failures; staged rollout halts only at wave ends.

Gates compared:
  none        every reached device is written
  project     the project's gate (src/gate.py, operating config) on telemetry mapped from SMART:
              reserve used = the validation-chosen reserve column, scaled to 0..1;
              P/E failures = sum of the program/erase fail columns; no ECC rate (set to 0).
              Its 0.60 threshold was designed for the W25N01GV table and may block few SSDs.
  reserve@b   hold back the share b of each fleet with the most reserve used
  ml@b        hold back the share b of each fleet with the highest learned risk
The reserve@b / ml@b pairs hold back the SAME number of devices, so they compare the two
signals like for like, for b in BUDGETS.
Policies: random, percentage_staged, age_ordered (power-on hours), health_ordered (reserve
used), ml_ordered (calibrated risk). Within a trial all policies and gates see the same fleet
and the same random draws (paired comparison).

Output: results_realdata/organic_rollout.csv, fig_organic_rollout.png
"""

from __future__ import annotations

import json

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from sklearn.isotonic import IsotonicRegression

from src.gate import HealthTelemetry, health_gate_evaluate
from src.scheduler import StagedConfig, wave_boundaries
from src.simulate import operational_gate_config, summarize

from .common import OUT, SEEDS, WORK, attr_id, ensure_dirs, family_of

N_DEVICES = 1000
TRIALS_PER_SEED = 200
K_VALUES = (1.0, 2.0, 5.0)
P_DEFECT = 0.3
P_ROLLBACK = 0.05
P_NOTICE = 0.5
DETECTION_THRESHOLD = 4
POLICIES = ("random", "percentage_staged", "age_ordered", "health_ordered", "ml_ordered")
BUDGETS = (0.01, 0.05)
GATES = ("none", "project") + tuple(f"{kind}@{int(100 * b)}%" for b in BUDGETS for kind in ("reserve", "ml"))


def load_pool() -> pd.DataFrame:
    """Test drive-days with calibrated risk and the telemetry the gates and policies need.

    The prepared data keeps every failed drive but only a sample of healthy ones, and keeps
    every day before a failure but only every 7th day otherwise. Both are undone here so
    fleets look like the real population: only the regular 7-day grid of days is used, and
    each healthy drive carries weight 1000 / healthy_per_mille (in calibration and in the
    fleet draw)."""
    feats = pd.read_parquet(WORK / "features.parquet")
    pred = pd.read_parquet(WORK / "gbm_pred.parquet")
    per_mille = json.loads((WORK / "meta.json").read_text())["healthy_per_mille"]
    df = feats.merge(pred[["model", "disk_id", "ds", "p_gbm"]], on=["model", "disk_id", "ds"])
    df = df[df.age_rows % 7 == 0].copy()
    df["weight"] = np.where(df.failure_date.isna(), 1000.0 / per_mille, 1.0)
    va, te = df[df.split == "val"], df[df.split == "test"].copy()

    iso = IsotonicRegression(out_of_bounds="clip", y_min=0.0, y_max=1.0).fit(
        va.p_gbm, va.y, sample_weight=va.weight)
    te["risk"] = iso.predict(te.p_gbm)

    rules = pd.read_csv(OUT / "realdata_rules.csv").set_index("family")
    col, direction = rules.loc["reserve", "column"], rules.loc["reserve", "direction"]
    x = te[col].astype(float)
    if attr_id(col)[0] == "n":                       # vendor normalised: 100 = all spare left
        used = 1.0 - x / 100.0
    elif direction == "higher = worse":              # raw count of spares consumed
        used = x / np.nanpercentile(va[col].astype(float), 99.9)
    else:                                            # raw count of spares left
        used = 1.0 - x / np.nanpercentile(va[col].astype(float), 99.9)
    te["reserve_used"] = used.clip(0, 1).fillna(0.0)
    pe_cols = [c for c in feats.columns if "__" not in c and family_of(c) == "pe_fail" and c.startswith("r_")]
    te["pe_fails"] = te[pe_cols].fillna(0).sum(axis=1) if pe_cols else 0.0
    te["power_on"] = te["r_9"].fillna(te["age_rows"]) if "r_9" in te.columns else te["age_rows"]

    cfg = operational_gate_config()
    te["project_block"] = [
        health_gate_evaluate(HealthTelemetry(0.0, int(round(100 * u)), 100, int(p)), cfg, 0).value != "GATE_ADMIT"
        for u, p in zip(te.reserve_used, te.pe_fails)]
    w = te.weight / te.weight.sum()
    print(f"[organic] pool {len(te):,} test drive-days from {te.groupby(['model', 'disk_id']).ngroups:,} drives "
          f"(healthy drives weighted x{1000 / per_mille:g}); reserve column {col}; project gate blocks "
          f"{100 * (w * te.project_block).sum():.2f} % of a real-prevalence fleet; "
          f"mean calibrated 30-day risk {(w * te.risk).sum():.5f}")
    return te


def budget_block(score: np.ndarray, share: float, tie: np.ndarray) -> np.ndarray:
    """Hold back the `share` of this fleet with the highest score."""
    n = int(round(share * len(score)))
    blocked = np.zeros(len(score), bool)
    if n:
        blocked[np.lexsort((tie, -score))[:n]] = True
    return blocked


def one_rollout(order, blocked, brick_u, roll_u, notice_u, risk, k, defect, staged_ends):
    """Bricks in one rollout, computed for the whole order at once."""
    written = ~blocked[order]
    brick = written & (brick_u[order] < np.minimum(1.0, k * risk[order]))
    rollback = written & ~brick & defect & (roll_u[order] < P_ROLLBACK)
    noticed = (brick | rollback) & (notice_u[order] < P_NOTICE)
    cum = np.cumsum(noticed)
    hit = np.flatnonzero(cum >= DETECTION_THRESHOLD)
    stop = len(order)
    if hit.size:
        stop = hit[0] + 1
        if staged_ends is not None:
            stop = staged_ends[np.searchsorted(staged_ends, stop)]
    return int(brick[:stop].sum()), int(written[:stop].sum())


def main() -> None:
    ensure_dirs()
    pool = load_pool()
    drives = pool.groupby(["model", "disk_id"]).indices
    groups = list(drives.values())
    drive_w = np.array([pool.weight.iloc[g[0]] for g in groups])
    drive_p = drive_w / drive_w.sum()
    print(f"[organic] fleets: {N_DEVICES} drives drawn with replacement from {len(groups):,} test drives, "
          "weighted to the real failure prevalence")
    ends = np.array(wave_boundaries(N_DEVICES, StagedConfig()))
    results: dict[tuple, list[float]] = {}

    for seed in SEEDS:
        rng = np.random.default_rng(seed)
        for _ in range(TRIALS_PER_SEED):
            pick = rng.choice(len(groups), N_DEVICES, replace=True, p=drive_p)
            rows = np.array([rng.choice(groups[g]) for g in pick])        # one random day per drive
            f = pool.iloc[rows]
            risk = f.risk.to_numpy()
            tie = rng.random(N_DEVICES)
            blocked = {"none": np.zeros(N_DEVICES, bool), "project": f.project_block.to_numpy()}
            for b in BUDGETS:
                tag = f"{int(100 * b)}%"
                blocked[f"reserve@{tag}"] = budget_block(f.reserve_used.to_numpy(), b, tie)
                blocked[f"ml@{tag}"] = budget_block(risk, b, tie)
            orders = {"random": rng.permutation(N_DEVICES),
                      "age_ordered": np.lexsort((tie, f.power_on.to_numpy())),
                      "health_ordered": np.lexsort((tie, f.reserve_used.to_numpy())),
                      "ml_ordered": np.lexsort((tie, risk))}
            orders["percentage_staged"] = orders["random"]
            u = rng.random((3, N_DEVICES))
            defect = bool(rng.random() < P_DEFECT)
            for k in K_VALUES:
                for gate in GATES:
                    for pol in POLICIES:
                        b, _ = one_rollout(orders[pol], blocked[gate], u[0], u[1], u[2], risk, k, defect,
                                           ends if pol == "percentage_staged" else None)
                        results.setdefault((k, gate, pol), []).append(1000.0 * b / N_DEVICES)

    rows = []
    for (k, gate, pol), v in results.items():
        s = summarize(v)
        rows.append([k, gate, pol, round(s.mean, 3), f"[{s.ci_low:.3f}, {s.ci_high:.3f}]", s.n])
    out = pd.DataFrame(rows, columns=["k", "gate", "policy", "bricks_per_1000", "95% CI", "trials"])
    out.to_csv(OUT / "organic_rollout.csv", index=False)
    print(out.to_string(index=False))

    fig, axes = plt.subplots(1, len(K_VALUES), figsize=(15, 4.4), sharey=False)
    colours = ["#1f5fa8", "#17b07a", "#f2a900", "#2e7d32", "#7b3fa0"]
    for ax, k in zip(axes, K_VALUES):
        sub = out[out.k == k]
        x = np.arange(len(GATES))
        for j, pol in enumerate(POLICIES):
            vals = [sub[(sub.gate == g) & (sub.policy == pol)].bricks_per_1000.iloc[0] for g in GATES]
            ax.bar(x + (j - 2) * 0.16, vals, 0.16, color=colours[j], label=pol if k == K_VALUES[0] else None)
        ax.set_xticks(x, ["no gate", "project"] + [g.replace("@", "\n") for g in GATES[2:]], fontsize=8)
        ax.set_title(f"stress factor k = {k:g}")
        ax.set_ylabel("bricks per 1000 devices")
        ax.spines[["top", "right"]].set_visible(False)
    fig.legend(loc="lower center", ncol=5, frameon=False)
    fig.suptitle("Organic simulator: real SSDs, learned 30-day failure risk, 5 seeds x 200 trials")
    fig.tight_layout(rect=(0, 0.08, 1, 0.95))
    fig.savefig(OUT / "fig_organic_rollout.png", dpi=120)


if __name__ == "__main__":
    main()
