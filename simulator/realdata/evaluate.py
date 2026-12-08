"""Compare the learned models with single-signal rules on held-out real drives.

Scores compared on the test split (other disks, later dates):
  * LightGBM (5-seed mean) and the LSTM, if their prediction files exist;
  * one rule per signal family: the single SMART column of that family that ranks validation
    drives best, used on its own. The "reserve" rule is the real-data counterpart of the
    project's gate signal. Each rule's direction (higher = worse or lower = worse) and the
    column are chosen on validation only.

All rates use real-population weights (common.population_weights), so precision and PR-AUC
reflect how rare failures really are, not the failure-rich sample.

Metrics: ROC-AUC, PR-AUC, recall at 1 % and 0.5 % false-alarm rate, and for drives that failed
in the test period, the share flagged at least once in their last 60 days and the median
warning time (threshold set on validation for a 1 % false-alarm rate).

Output: results_realdata/realdata_metrics.csv, fig_realdata_pr.png, fig_realdata_importance.png
"""

from __future__ import annotations

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score, precision_recall_curve, roc_auc_score, roc_curve

from .common import OUT, WORK, family_of, population_weights

SINGLE = ("reserve", "ecc", "pe_fail", "wear")
COLOURS = {"LightGBM": "#1f5fa8", "LSTM": "#7b3fa0", "reserve": "#2e7d32", "ecc": "#f2a900",
           "pe_fail": "#c62828", "wear": "#777777"}


def recall_at_fpr(y, s, w, fpr_target):
    fpr, tpr, _ = roc_curve(y, s, sample_weight=w)
    return float(np.interp(fpr_target, fpr, tpr))


def threshold_for_fpr(y, s, w, fpr_target):
    """Score above which the (weighted) share of healthy drive-days is fpr_target."""
    order = np.argsort(s[y == 0])
    neg, nw = s[y == 0][order], w[y == 0][order]
    above = 1.0 - np.cumsum(nw) / nw.sum()
    return float(neg[np.argmax(above <= fpr_target)])


def warning(df: pd.DataFrame, col: str, thr: float) -> tuple[float, float]:
    """Share of failing test drives flagged in their last 60 days, and median days of warning."""
    f = df[df.days_to_fail.le(60)]
    leads = []
    for _, g in f.groupby(["model", "disk_id"]):
        hit = g[g[col] >= thr]
        leads.append(hit.days_to_fail.max() if len(hit) else np.nan)
    leads = np.array(leads, dtype=float)
    return float(np.mean(~np.isnan(leads))), float(np.nanmedian(leads)) if np.any(~np.isnan(leads)) else np.nan


def best_rule(va: pd.DataFrame, w: np.ndarray, cols: list[str]) -> tuple[str, int]:
    """Column and sign (+1: higher = worse) with the best validation ROC-AUC."""
    best = (None, 1, 0.0)
    for c in cols:
        x = va[c].to_numpy(dtype=float)
        if np.isnan(x).all():
            continue
        for sign in (1, -1):
            s = np.nan_to_num(sign * x, nan=np.nanmin(sign * x))
            a = roc_auc_score(va.y, s, sample_weight=w)
            if a > best[2]:
                best = (c, sign, a)
    return best[0], best[1]


def main() -> None:
    feats = (WORK / "feature_columns.txt").read_text().split("\n")
    df = pd.read_parquet(WORK / "features.parquet")
    df = df[df.split.isin(["val", "test"])].copy()
    scores: dict[str, str] = {}
    for name, file, col in (("LightGBM", "gbm_pred.parquet", "p_gbm"), ("LSTM", "lstm_pred.parquet", "p_lstm")):
        if (WORK / file).exists():
            p = pd.read_parquet(WORK / file)[["model", "disk_id", "ds", col]]
            df = df.merge(p, on=["model", "disk_id", "ds"], how="left")
            scores[name] = col

    # Population weights (see common.population_weights): grid rows, healthy drives up-weighted.
    grid, weight = population_weights(df)
    df["_w"] = weight
    df = df.assign(_grid=grid)
    va, te = df[df.split == "val"], df[df.split == "test"]
    vg = va[va._grid]
    rule_info = []
    for fam in SINGLE:
        cols = [c for c in feats if "__" not in c and family_of(c) == fam]
        if not cols:
            print(f"[evaluate] no {fam} column in this dataset; rule skipped")
            continue
        c, sign = best_rule(vg, vg._w.to_numpy(), cols)
        if c is None:
            continue
        name = f"rule_{fam}"
        fill = np.nanmin(sign * va[c].to_numpy(dtype=float))
        df[name] = np.nan_to_num(sign * df[c].to_numpy(dtype=float), nan=fill)
        scores[fam] = name
        rule_info.append((fam, c, "higher = worse" if sign > 0 else "lower = worse"))
    va, te = df[df.split == "val"], df[df.split == "test"]
    vg, tg = va[va._grid], te[te._grid]

    rows = []
    fig, ax = plt.subplots(figsize=(7.5, 5))
    for label, col in scores.items():
        ok = tg[col].notna()
        y, s, w = tg.y[ok].to_numpy(), tg[col][ok].to_numpy(), tg._w[ok].to_numpy()
        thr = threshold_for_fpr(vg.y.to_numpy(), vg[col].fillna(-np.inf).to_numpy(), vg._w.to_numpy(), 0.01)
        share, lead = warning(te[te[col].notna()], col, thr)      # all days of failing drives
        rows.append([label, round(roc_auc_score(y, s, sample_weight=w), 4),
                     round(average_precision_score(y, s, sample_weight=w), 4),
                     round(recall_at_fpr(y, s, w, 0.01), 3), round(recall_at_fpr(y, s, w, 0.005), 3),
                     round(share, 3), lead])
        pr, rc, _ = precision_recall_curve(y, s, sample_weight=w)
        ax.plot(rc, pr, color=COLOURS.get(label, "#333"), lw=1.6, label=label if label in ("LightGBM", "LSTM")
                else f"{label} rule")
    base = float(np.average(tg.y, weights=tg._w))
    ax.axhline(base, color="#999", ls=":", lw=1, label=f"random ({base:.3f})")
    ax.set_xlabel("recall (share of failing drive-days caught)")
    ax.set_ylabel("precision")
    ax.set_title(f"Real SSDs, test disks after the split date: fails within 30 days?")
    ax.legend(frameon=False)
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    fig.savefig(OUT / "fig_realdata_pr.png", dpi=120)

    out = pd.DataFrame(rows, columns=["score", "roc_auc", "pr_auc", "recall_at_1pct_fpr", "recall_at_0.5pct_fpr",
                                      "failing_drives_flagged", "median_warning_days"])
    out.to_csv(OUT / "realdata_metrics.csv", index=False)
    pd.DataFrame(rule_info, columns=["family", "column", "direction"]).to_csv(OUT / "realdata_rules.csv", index=False)
    print(out.to_string(index=False))
    for fam, c, d in rule_info:
        print(f"[evaluate] {fam} rule uses {c} ({d})")

    imp_path = OUT / "gbm_importance.csv"
    if imp_path.exists():
        imp = pd.read_csv(imp_path)
        fam = imp.groupby("family")["mean_abs_shap"].sum().sort_values()
        fig, ax = plt.subplots(figsize=(7, 3.8))
        ax.barh(fam.index, 100 * fam / fam.sum(), color=["#2e7d32" if f == "reserve" else "#1f5fa8" for f in fam.index])
        ax.set_xlabel("share of the model's attention (sum of mean |SHAP|, %)")
        ax.set_title("What the LightGBM model relies on, by signal family (real SSDs)")
        ax.spines[["top", "right"]].set_visible(False)
        fig.tight_layout()
        fig.savefig(OUT / "fig_realdata_importance.png", dpi=120)
        rank = list(fam.sort_values(ascending=False).index)
        where = rank.index("reserve") + 1 if "reserve" in rank else None
        print(f"[evaluate] KEY QUESTION: reserve family ranks {where} of {len(rank)} "
              f"by SHAP importance ({100 * fam.get('reserve', 0) / fam.sum():.1f} % of total)")


if __name__ == "__main__":
    main()
