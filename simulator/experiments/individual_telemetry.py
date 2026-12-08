"""Per-signal telemetry power (RQ2): how good is EACH single signal on its own?

The ablation (ablation.py) sweeps telemetry *subsets*; this experiment zooms in on the
four atomic cases -- no gate, BBM only, ECC only, P/E only -- and reports, for each single
signal, both its classification quality and its operational consequence:

  (A) Classification (policy-independent). Over a large sampled population, label each
      device "vulnerable" if a defective image would brick it with probability >=
      VULN_THRESHOLD. For each single signal the gate either protects (DEFER/ESCALATE) or
      admits. We report:
        * recall        = P(protect | vulnerable)      -- catching the dangerous devices
        * precision     = P(vulnerable | protect)      -- how many blocks were warranted
        * false-admit   = P(admit  | vulnerable)       -- the DANGEROUS miss (= 1 - recall)
        * false-defer   = P(protect | NOT vulnerable)  -- the over-block COST

  (B) End-to-end brick reduction (operational). Full Monte Carlo under the industry-default
      'random' policy (the negative control -- attributes the change to the SIGNAL, not to
      any ordering) with each single signal, vs the no-gate baseline, multi-seed with 95%
      CIs over per-seed means.

The headline: BBM-LUT fullness alone gives high recall and a large brick reduction; ECC and
P/E alone are weak (they are noisy proxies of the causal reserve variable).

Run:  python -m experiments.individual_telemetry
"""

from __future__ import annotations

import numpy as np

from experiments._common import (
    SEEDS,
    preamble,
    seed_ci,
    per_seed_metric,
    protective_mask,
    vulnerable_labels,
    VULN_THRESHOLD,
)
from experiments._plotstyle import (
    new_axes,
    style_titles,
    clean_legend,
    SLOT_1_BLUE,
    SLOT_3_YELLOW,
    INK_PRIMARY,
    SURFACE,
)
from src.scheduler import random_policy
from src.simulate import SimConfig, operational_gate_config
from src.fleet import sample_fleet
from src.reporting import print_table, write_csv, save_figure

# The four atomic cases: no gate, then each single signal on its own.
SINGLE_SIGNALS: dict[str, tuple[str, ...]] = {
    "none (no gate)": (),
    "bbm only": ("bbm",),
    "ecc only": ("ecc",),
    "pe only": ("pe",),
}

N_POP = 20000          # classification population (large -> stable single-seed estimates)
DISTRIBUTION = "aging"  # vulnerable-rich fleet, so recall/precision are meaningful
P_DEFECT = 0.3
TRIALS = 200
N_DEVICES = 1000


def classification_table(model, seed: int = SEEDS[0]):
    """Analysis (A): per-signal recall / precision / false-admit / false-defer."""
    rng = np.random.default_rng(seed)
    cfg = operational_gate_config()
    pop = sample_fleet(N_POP, DISTRIBUTION, model, rng)
    vuln = vulnerable_labels(model, pop)              # ground-truth boolean mask
    n_vuln, n_safe = int(vuln.sum()), int((~vuln).sum())

    rows: list[list] = []
    figdata: dict[str, tuple[float, float]] = {}      # signal -> (recall, false_defer)
    for label, signals in SINGLE_SIGNALS.items():
        protected = protective_mask(model, pop, signals, cfg)
        tp = int((protected & vuln).sum())
        fp = int((protected & ~vuln).sum())
        fn = int((~protected & vuln).sum())
        recall = tp / n_vuln if n_vuln else 0.0
        precision = tp / (tp + fp) if (tp + fp) else 0.0
        false_admit = fn / n_vuln if n_vuln else 0.0      # dangerous miss (= 1 - recall)
        false_defer = fp / n_safe if n_safe else 0.0      # over-block cost
        rows.append([
            label, len(signals),
            f"{recall:.3f}", f"{precision:.3f}", f"{false_admit:.3f}", f"{false_defer:.3f}",
        ])
        figdata[label] = (recall, false_defer)
    return rows, n_vuln, n_safe, figdata


def brickrate_table(model):
    """Analysis (B): per-signal end-to-end brick rate + reduction vs no-gate (multi-seed)."""
    ci_by_label: dict[str, object] = {}
    for label, signals in SINGLE_SIGNALS.items():
        sim = SimConfig(
            n_devices=N_DEVICES, distribution=DISTRIBUTION, p_defect=P_DEFECT,
            trials=TRIALS, active_signals=signals, gate_cfg=operational_gate_config(),
        )
        per_seed = per_seed_metric(model, {"random": random_policy}, sim)["random"]
        ci_by_label[label] = seed_ci(per_seed)

    base = ci_by_label["none (no gate)"].mean
    rows: list[list] = []
    for label in SINGLE_SIGNALS:
        ci = ci_by_label[label]
        if label.startswith("none"):
            red = "baseline"
        elif base > 1e-9:
            red = f"{100.0 * (base - ci.mean) / base:.0f}%"
        else:
            red = "n/s"
        rows.append([
            label, len(SINGLE_SIGNALS[label]),
            f"{ci.mean:.3f}", f"[{ci.ci_low:.3f}, {ci.ci_high:.3f}]", red,
        ])
    return rows


def figure_recall_overblock(figdata: dict[str, tuple[float, float]]) -> None:
    """Grouped bars: protective recall vs over-block (false-defer) per single signal."""
    labels = [l for l in SINGLE_SIGNALS if not l.startswith("none")]
    recalls = [figdata[l][0] for l in labels]
    overblocks = [figdata[l][1] for l in labels]
    x = np.arange(len(labels))
    width = 0.38
    fig, ax = new_axes(figsize=(7.4, 4.4))
    b1 = ax.bar(x - width / 2, recalls, width, color=SLOT_1_BLUE,
                label="protective recall (want high)", edgecolor=SURFACE, linewidth=1.0, zorder=3)
    b2 = ax.bar(x + width / 2, overblocks, width, color=SLOT_3_YELLOW,
                label="over-block / false-defer (cost)", edgecolor=SURFACE, linewidth=1.0, zorder=3)
    for bars in (b1, b2):
        for b in bars:
            ax.annotate(f"{b.get_height():.2f}",
                        (b.get_x() + b.get_width() / 2, b.get_height()),
                        textcoords="offset points", xytext=(0, 3), ha="center",
                        fontsize=7.5, color=INK_PRIMARY)
    ax.set_xticks(x)
    ax.set_xticklabels([l.replace(" only", "") for l in labels])
    ax.set_ylim(0, 1.05)
    style_titles(ax,
                 "Per-signal gate quality (fleet=aging, single signal only)",
                 "telemetry signal used by the gate",
                 "fraction of devices")
    clean_legend(ax, ncols=1, loc="upper right")
    save_figure(fig, "fig_individual_telemetry.png")
    import matplotlib.pyplot as plt
    plt.close(fig)


def main() -> None:
    _, model = preamble("individual_telemetry")
    print(f"[individual_telemetry] classification n_pop={N_POP} dist={DISTRIBUTION} "
          f"seed={SEEDS[0]}  vuln_threshold={VULN_THRESHOLD}")
    print(f"[individual_telemetry] brick reduction: {len(SEEDS)} seeds x {TRIALS} trials, "
          f"policy=random (negative control), p_defect={P_DEFECT}")

    rows_a, n_vuln, n_safe, figdata = classification_table(model)
    print(f"\n[A] Per-signal classification  (population: {n_vuln} vulnerable, {n_safe} safe)")
    headers_a = ["signal", "cost", "recall", "precision", "false-admit", "false-defer"]
    print_table("Table A: per-signal protective classification", headers_a, rows_a)
    write_csv("individual_telemetry_classification.csv", headers_a, rows_a)

    rows_b = brickrate_table(model)
    headers_b = ["signal", "cost", "brick/1000", "95% CI", "reduction vs no-gate"]
    print_table("Table B: per-signal end-to-end brick rate (policy=random)", headers_b, rows_b)
    write_csv("individual_telemetry_brickrate.csv", headers_b, rows_b)

    figure_recall_overblock(figdata)

    print("\n[individual_telemetry] wrote results/individual_telemetry_classification.csv, "
          "individual_telemetry_brickrate.csv, fig_individual_telemetry.png")
    print("[individual_telemetry] Read (RQ2): 'bbm only' should dominate recall AND brick "
          "reduction; 'ecc only' / 'pe only' are weak (noisy proxies of the causal reserve).")


if __name__ == "__main__":
    main()
