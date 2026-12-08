"""Composite-gate negative result (RQ2): a trained combination of ALL THREE telemetry
signals does not meaningfully beat the BBM-LUT signal alone.

Design -- deliberately falsifiable, not assumed
-----------------------------------------------
We train a logistic regression on (ecc_correction_rate, bbm_lut_fullness, pe_fail_count)
to predict ground-truth vulnerability (defect-induced brick probability >= 0.5), and
compare it against the single BBM-fullness score, on held-out populations, over multiple
seeds. Two comparisons:

  * AUC (threshold-free ranking quality), and
  * protective recall at a MATCHED over-block (false-defer) operating point -- the LR
    threshold is chosen on the training population to block the same fraction of safe
    devices as the operational BBM gate, then both are evaluated on the test population.

Pre-registered margins (declared before looking at results):
  the composite "meaningfully beats" BBM alone iff its improvement exceeds
  MARGIN_AUC = 0.01 AUC or MARGIN_RECALL = 0.02 recall, with 95% confidence.
The conclusion printed at the end is COMPUTED from the CIs against these margins, so if
future (e.g. chip-calibrated) parameters make the composite genuinely better, this
experiment will say so -- the negative result is a measurement, not an assumption.

Run:  python -m experiments.composite_negative
"""

from __future__ import annotations

import numpy as np
from scipy.optimize import minimize

from experiments._common import SEEDS, preamble, seed_ci, vulnerable_labels
from src.fleet import sample_fleet
from src.reporting import print_table, write_csv
from src.simulate import operational_gate_config

N_POP = 20_000
DISTRIBUTION = "aging"

# Pre-registered "meaningful improvement" margins (see module docstring).
MARGIN_AUC = 0.01
MARGIN_RECALL = 0.02


# ---- features / scores -------------------------------------------------------
def features(devices) -> np.ndarray:
    """The gate's three telemetry signals, as reported by the devices."""
    return np.array([
        [
            d.health.ecc_correction_rate,
            d.health.bbm_lut_used / max(d.health.bbm_lut_capacity, 1),
            float(d.health.pe_fail_count),
        ]
        for d in devices
    ])


def fit_logreg(X: np.ndarray, y: np.ndarray, l2: float = 1e-4) -> np.ndarray:
    """L2-regularised logistic regression via L-BFGS (weights incl. intercept)."""
    n, k = X.shape
    Xb = np.hstack([np.ones((n, 1)), X])
    yy = y.astype(float)

    def nll(w):
        z = Xb @ w
        # log(1+e^z) - y*z, numerically stable
        return float(np.mean(np.logaddexp(0.0, z) - yy * z) + l2 * np.sum(w[1:] ** 2))

    def grad(w):
        p = 1.0 / (1.0 + np.exp(-(Xb @ w)))
        g = Xb.T @ (p - yy) / n
        g[1:] += 2 * l2 * w[1:]
        return g

    res = minimize(nll, np.zeros(k + 1), jac=grad, method="L-BFGS-B", options={"maxiter": 500})
    return res.x


def auc(scores: np.ndarray, y: np.ndarray) -> float:
    """ROC AUC via the rank-sum (Mann-Whitney) statistic."""
    order = np.argsort(scores, kind="mergesort")
    ranks = np.empty_like(order, dtype=float)
    ranks[order] = np.arange(1, len(scores) + 1)
    # midranks for ties
    sorted_scores = scores[order]
    i = 0
    while i < len(sorted_scores):
        j = i
        while j + 1 < len(sorted_scores) and sorted_scores[j + 1] == sorted_scores[i]:
            j += 1
        if j > i:
            ranks[order[i:j + 1]] = (i + 1 + j + 1) / 2.0
        i = j + 1
    n_pos = int(y.sum())
    n_neg = len(y) - n_pos
    if n_pos == 0 or n_neg == 0:
        return 0.5
    return float((ranks[y].sum() - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg))


def threshold_for_overblock(scores: np.ndarray, y: np.ndarray, target_fpr: float) -> float:
    """Smallest threshold whose false-defer rate on SAFE devices is <= target_fpr.
    (Blocking rule: protect iff score >= threshold.)"""
    safe_scores = np.sort(scores[~y])
    if len(safe_scores) == 0:
        return np.inf
    k = int(np.ceil((1.0 - target_fpr) * len(safe_scores)))
    k = min(max(k, 0), len(safe_scores) - 1)
    return float(safe_scores[k])


def protect_metrics(scores: np.ndarray, y: np.ndarray, thr: float) -> dict[str, float]:
    protected = scores >= thr
    n_vuln = int(y.sum())
    n_safe = len(y) - n_vuln
    recall = float(protected[y].mean()) if n_vuln else 0.0
    return {
        "recall": recall,
        "false_admit": 1.0 - recall,
        "false_defer": float(protected[~y].mean()) if n_safe else 0.0,
    }


# ---- experiment ---------------------------------------------------------------
def main() -> None:
    _, model = preamble("composite_negative")
    cfg = operational_gate_config()
    print(f"[composite_negative] pre-registered margins: dAUC >= {MARGIN_AUC}, "
          f"dRecall >= {MARGIN_RECALL} (else: no meaningful improvement)")
    print(f"[composite_negative] population: {DISTRIBUTION} x {N_POP}, "
          f"BBM operating point: lut_escalate_frac={cfg.lut_escalate_frac}")

    rows: list[list] = []
    d_auc, d_recall = [], []
    auc_bbm_all, auc_lr_all, rec_bbm_all, rec_lr_all = [], [], [], []
    weights_all = []

    for seed in SEEDS:
        rng = np.random.default_rng(seed)
        train = sample_fleet(N_POP, DISTRIBUTION, model, rng)
        test = sample_fleet(N_POP, DISTRIBUTION, model, rng)
        Xtr, Xte = features(train), features(test)
        ytr, yte = vulnerable_labels(model, train), vulnerable_labels(model, test)

        # Standardize by train stats (fit-time information only).
        mu, sd = Xtr.mean(axis=0), Xtr.std(axis=0) + 1e-12
        w = fit_logreg((Xtr - mu) / sd, ytr)
        weights_all.append(w)
        score_lr_te = ((Xte - mu) / sd) @ w[1:] + w[0]
        score_bbm_te = Xte[:, 1]  # BBM fullness alone

        # (a) threshold-free ranking quality.
        a_lr, a_bbm = auc(score_lr_te, yte), auc(score_bbm_te, yte)

        # (b) matched over-block operating point. BBM gate = operational escalate frac.
        bbm_thr = cfg.lut_escalate_frac
        target_fpr = protect_metrics(Xtr[:, 1], ytr, bbm_thr)["false_defer"]
        lr_thr = threshold_for_overblock(((Xtr - mu) / sd) @ w[1:] + w[0], ytr, target_fpr)
        m_bbm = protect_metrics(score_bbm_te, yte, bbm_thr)
        m_lr = protect_metrics(score_lr_te, yte, lr_thr)

        d_auc.append(a_lr - a_bbm)
        d_recall.append(m_lr["recall"] - m_bbm["recall"])
        auc_bbm_all.append(a_bbm); auc_lr_all.append(a_lr)
        rec_bbm_all.append(m_bbm["recall"]); rec_lr_all.append(m_lr["recall"])
        rows.append([
            seed, f"{a_bbm:.4f}", f"{a_lr:.4f}", f"{a_lr - a_bbm:+.4f}",
            f"{m_bbm['recall']:.4f}", f"{m_lr['recall']:.4f}",
            f"{m_lr['recall'] - m_bbm['recall']:+.4f}",
            f"{m_bbm['false_defer']:.4f}", f"{m_lr['false_defer']:.4f}",
        ])

    ci_auc, ci_rec = seed_ci(d_auc), seed_ci(d_recall)

    headers = ["seed", "AUC_bbm", "AUC_composite", "dAUC",
               "recall_bbm", "recall_composite", "dRecall",
               "overblock_bbm", "overblock_composite"]
    print_table("Composite (LR on ecc+bbm+pe) vs BBM alone -- per seed", headers, rows)
    summary_rows = [
        ["mean", f"{np.mean(auc_bbm_all):.4f}", f"{np.mean(auc_lr_all):.4f}",
         f"{ci_auc.mean:+.4f}",
         f"{np.mean(rec_bbm_all):.4f}", f"{np.mean(rec_lr_all):.4f}",
         f"{ci_rec.mean:+.4f}", "", ""],
        ["95% CI", "", "", f"[{ci_auc.ci_low:+.4f}, {ci_auc.ci_high:+.4f}]",
         "", "", f"[{ci_rec.ci_low:+.4f}, {ci_rec.ci_high:+.4f}]", "", ""],
    ]
    print_table("Summary (improvement of composite over BBM alone)", headers, summary_rows)
    write_csv("composite_negative.csv", headers, rows + summary_rows)

    wmean = np.mean(np.array(weights_all), axis=0)
    print(f"\n[composite_negative] mean LR weights (standardized features): "
          f"intercept={wmean[0]:+.3f}  ecc={wmean[1]:+.3f}  bbm={wmean[2]:+.3f}  pe={wmean[3]:+.3f}")

    # ---- computed conclusion against the pre-registered margins ----
    beats_auc = ci_auc.ci_low > MARGIN_AUC
    beats_rec = ci_rec.ci_low > MARGIN_RECALL
    no_beat_auc = ci_auc.ci_high < MARGIN_AUC
    no_beat_rec = ci_rec.ci_high < MARGIN_RECALL
    print()
    if beats_auc or beats_rec:
        print("[composite_negative] CONCLUSION: the composite DOES meaningfully beat BBM "
              "alone (negative result REFUTED) -- revisit the one-signal claim.")
    elif no_beat_auc and no_beat_rec:
        print("[composite_negative] CONCLUSION: the composite does NOT meaningfully beat "
              "BBM alone (95% CI upper bounds below the pre-registered margins). "
              "The one-signal (BBM) claim stands. (RQ2)")
    else:
        print("[composite_negative] CONCLUSION: inconclusive at these margins -- "
              "increase seeds/population.")
    print("[composite_negative] wrote results/composite_negative.csv")


if __name__ == "__main__":
    main()
