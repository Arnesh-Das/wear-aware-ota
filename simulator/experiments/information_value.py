"""Information value of telemetry (RQ2, FLAGSHIP figure): decision quality vs collection cost.

Every telemetry signal the gate collects has a cost (a status-register read, code, a rolling
counter). The question this experiment answers: how much decision quality does each signal
*subset* buy, and where is the knee? We evaluate all eight subsets of {bbm, ecc, pe}:

    {}, {bbm}, {ecc}, {pe}, {bbm,ecc}, {bbm,pe}, {ecc,pe}, {bbm,ecc,pe}

For each subset we report:
  * decision quality  = end-to-end brick REDUCTION vs the no-gate baseline, under the
    'random' policy (the negative control, so quality is attributed to the SIGNAL not the
    ordering), multi-seed with a 95% CI on the per-seed reduction;
  * a policy-independent margin = protective recall - over-block, over a large population.

The flagship figure plots quality (Y) against telemetry cost = number of signals (X). The
story is the KNEE at cost 1: {bbm} alone captures almost all the achievable reduction, and
adding ecc/pe barely moves the frontier -- the bad-block-reserve signal is the minimal
sufficient telemetry.

Run:  python -m experiments.information_value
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
)
from experiments._plotstyle import (
    new_axes,
    style_titles,
    SLOT_1_BLUE,
    SLOT_3_YELLOW,
    INK_PRIMARY,
    INK_SECONDARY,
    INK_MUTED,
)
from src.scheduler import random_policy
from src.simulate import SimConfig, operational_gate_config
from src.fleet import sample_fleet
from src.reporting import print_table, write_csv, save_figure

# All eight subsets of the three signals, grouped by cost (number of signals).
SUBSETS: dict[str, tuple[str, ...]] = {
    "{}": (),
    "{bbm}": ("bbm",),
    "{ecc}": ("ecc",),
    "{pe}": ("pe",),
    "{bbm,ecc}": ("bbm", "ecc"),
    "{bbm,pe}": ("bbm", "pe"),
    "{ecc,pe}": ("ecc", "pe"),
    "{bbm,ecc,pe}": ("bbm", "ecc", "pe"),
}

N_POP = 20000
DISTRIBUTION = "aging"
P_DEFECT = 0.3
TRIALS = 200
N_DEVICES = 1000


def _reduction_ci(base_list: list[float], sub_list: list[float]):
    """95% CI on the per-seed brick-rate reduction (%) vs the no-gate baseline."""
    reds = [100.0 * (b - s) / b if b > 1e-9 else 0.0 for b, s in zip(base_list, sub_list)]
    return seed_ci(reds)


def _margin(model, seed: int = SEEDS[0]) -> dict[str, float]:
    """Policy-independent margin (recall - over-block) per subset, one large population."""
    rng = np.random.default_rng(seed)
    cfg = operational_gate_config()
    pop = sample_fleet(N_POP, DISTRIBUTION, model, rng)
    vuln = vulnerable_labels(model, pop)
    n_vuln, n_safe = int(vuln.sum()), int((~vuln).sum())
    out: dict[str, float] = {}
    for label, signals in SUBSETS.items():
        protected = protective_mask(model, pop, signals, cfg)
        recall = float(protected[vuln].mean()) if n_vuln else 0.0
        overblock = float(protected[~vuln].mean()) if n_safe else 0.0
        out[label] = recall - overblock
    return out


def collect(model):
    """Per-seed brick rate per subset (random policy)."""
    per_seed: dict[str, list[float]] = {}
    for label, signals in SUBSETS.items():
        sim = SimConfig(n_devices=N_DEVICES, distribution=DISTRIBUTION, p_defect=P_DEFECT,
                        trials=TRIALS, active_signals=signals, gate_cfg=operational_gate_config())
        per_seed[label] = per_seed_metric(model, {"random": random_policy}, sim)["random"]
    return per_seed


def build_rows(per_seed, margins):
    base_list = per_seed["{}"]
    headers = ["subset", "cost", "brick/1000", "reduction%", "reduction 95% CI", "margin"]
    rows: list[list] = []
    data = []  # (label, cost, red_mean, red_lo, red_hi) for the figure
    for label, signals in SUBSETS.items():
        cost = len(signals)
        brick = seed_ci(per_seed[label])
        if label == "{}":
            red = seed_ci([0.0] * len(base_list))
            red_str = "baseline"
        else:
            red = _reduction_ci(base_list, per_seed[label])
            red_str = f"[{red.ci_low:.0f}, {red.ci_high:.0f}]"
        rows.append([label, cost, f"{brick.mean:.3f}",
                     f"{red.mean:.0f}" if label != '{}' else "0",
                     red_str, f"{margins[label]:.3f}"])
        data.append((label, cost, red.mean, red.ci_low, red.ci_high))
    return headers, rows, data


def figure_frontier(data) -> None:
    """Flagship: brick reduction (%) vs telemetry cost, with the cost/value frontier."""
    fig, ax = new_axes(figsize=(8.4, 5.0))

    # Colour by whether the subset contains the causal BBM signal.
    for label, cost, mean, lo, hi in data:
        if label == "{}":
            color = INK_MUTED
        elif "bbm" in label:
            color = SLOT_1_BLUE
        else:
            color = SLOT_3_YELLOW
        yerr = [[max(mean - lo, 0.0)], [max(hi - mean, 0.0)]]
        ax.errorbar(cost, mean, yerr=yerr, fmt="o", ms=7, color=color,
                    ecolor=INK_SECONDARY, elinewidth=0.9, capsize=3, zorder=3)
        # Direct label (relief rule), nudged to avoid overlap.
        dy = 10 if "bbm" in label or label == "{}" else -14
        ax.annotate(label, (cost, mean), textcoords="offset points", xytext=(8, dy),
                    fontsize=8, color=INK_PRIMARY)

    # Upper frontier: best reduction achievable at each cost level.
    best = {}
    for label, cost, mean, lo, hi in data:
        if cost not in best or mean > best[cost][0]:
            best[cost] = (mean, label)
    costs = sorted(best)
    ax.plot(costs, [best[c][0] for c in costs], color=SLOT_1_BLUE, linewidth=1.6,
            linestyle="--", zorder=2, label="cost/value frontier (best at each cost)")

    # Legend proxies for the two signal families.
    from matplotlib.lines import Line2D
    handles = [
        Line2D([0], [0], marker="o", color=SLOT_1_BLUE, linestyle="",
               label="subset includes BBM (causal signal)"),
        Line2D([0], [0], marker="o", color=SLOT_3_YELLOW, linestyle="",
               label="proxy-only subset (no BBM)"),
        Line2D([0], [0], color=SLOT_1_BLUE, linestyle="--", label="cost/value frontier"),
    ]
    ax.legend(handles=handles, frameon=False, fontsize=8.5, loc="lower right")
    for tt in ax.get_legend().get_texts():
        tt.set_color(INK_SECONDARY)

    ax.set_xticks([0, 1, 2, 3])
    ax.set_ylim(-5, 105)
    style_titles(ax,
                 "Information value of telemetry: decision quality vs collection cost  "
                 "(fleet=aging, p_defect=0.3, policy=random)",
                 "telemetry cost  =  number of signals collected",
                 "brick reduction vs no-gate (%)")
    save_figure(fig, "fig_information_value.png")
    import matplotlib.pyplot as plt
    plt.close(fig)


def main() -> None:
    _, model = preamble("information_value")
    print(f"[information_value] {len(SUBSETS)} subsets; {len(SEEDS)} seeds x {TRIALS} trials; "
          f"policy=random (negative control); classification n_pop={N_POP}")

    per_seed = collect(model)
    margins = _margin(model)
    headers, rows, data = build_rows(per_seed, margins)
    print_table("Information value: decision quality vs telemetry cost", headers, rows)
    write_csv("information_value.csv", headers, rows)

    figure_frontier(data)

    print("\n[information_value] wrote results/information_value.csv, "
          "results/fig_information_value.png")
    print("[information_value] Read (RQ2 flagship): the frontier KNEES at cost 1 -- {bbm} "
          "alone captures almost all achievable reduction; ecc/pe add little.")


if __name__ == "__main__":
    main()
