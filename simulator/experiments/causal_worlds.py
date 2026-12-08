"""Circularity check: do the results survive if the reserve is NOT what causes bricks?

In the main model (world A) the true bad-block reserve fullness is the variable that decides
whether a write bricks a device and whether a defective image shows up at boot, and the
reported reserve (bbm_lut_used) reads it almost exactly. The reserve signal doing well is
therefore partly built in. This experiment re-runs the two key comparisons in worlds where
that assumption is changed:

  A  reserve-caused  the current model, unchanged (must reproduce the published numbers)
  B  ECC-caused      the hidden cause follows the device's own ECC rate; the reported
                     reserve becomes a noisy side-signal with its own device noise
  C  hidden-wear     the hidden cause follows true wear with its own independent device
                     noise; none of the three reported signals measures it directly

In every world the gate and the rollout orders see only the reported telemetry, with the same
operating thresholds. Only the hidden cause changes. Nothing in src/ is modified: the worlds
are a subclass of WearModel that replaces HealthState.bbm_fullness (the hidden cause used by
p_write_failure and by defect detection) after the normal sampling.

Expectations written before the run (so the reading cannot be chosen afterwards):
  * the gate and health ordering should reduce bricks in all three worlds, because every
    signal rises with wear;
  * which single signal is best should depend on the world (reserve in A, ECC in B).

Output: results/causal_worlds_signals.csv, results/causal_worlds_rollout.csv,
        results/fig_causal_worlds.png

Run:  python -m experiments.causal_worlds
"""

from __future__ import annotations

import time
from dataclasses import replace

import numpy as np

from experiments._common import SEEDS, preamble, seed_ci
from src.params import ParamStore
from src.reporting import print_table, save_figure, write_csv
from src.scheduler import default_policies
from src.simulate import SimConfig, monte_carlo, operational_gate_config
from src.wear_model import WearModel, _logistic

WORLDS = {
    "A": "reserve-caused (current model)",
    "B": "ECC-caused (reserve is a side-signal)",
    "C": "hidden wear (no signal is the cause)",
}
SIGNAL_SETS = {
    "no gate": (),
    "reserve only": ("bbm",),
    "ECC only": ("ecc",),
    "P/E only": ("pe",),
    "all three": ("ecc", "bbm", "pe"),
}
DISTRIBUTION = "aging"
P_DEFECT = 0.3
N_DEVICES = 1000
SIGNAL_TRIALS = 200       # same budget as individual_telemetry
ROLLOUT_TRIALS = 150      # same budget as the rollout headline table


class WorldModel(WearModel):
    """WearModel whose hidden brick cause depends on the chosen world."""

    def __init__(self, params: ParamStore, world: str):
        super().__init__(params)
        if world not in WORLDS:
            raise ValueError(f"unknown world {world!r}")
        self.world = world

    def _wear_from_ecc(self, ecc: float) -> float:
        """Invert the mean ECC curve: the wear level at which the mean ECC equals ``ecc``."""
        frac = (ecc - self.ecc_floor) / max(self.ecc_eol - self.ecc_floor, 1e-12)
        frac = min(max(frac, 1e-6), 1.0 - 1e-6)
        return float(self.ecc_knee + self.ecc_scale * np.log(frac / (1.0 - frac)))

    def sample_health_state(self, pe_cycles, rng):
        s = super().sample_health_state(pe_cycles, rng)
        if self.world == "A":
            return s                      # identical draws: reproduces the main results
        if self.world == "B":
            cause = self._mean_fullness(self._wear_from_ecc(s.ecc_correction_rate))
        else:  # "C": true wear with its own device noise, unseen by any reported signal
            cause = self._mean_fullness(s.normalized_wear) * float(
                rng.lognormal(mean=0.0, sigma=self.bbm_noise_sigma))
        # The reported reserve (bbm_lut_used) keeps its own draw and is now only a proxy.
        return replace(s, bbm_fullness=max(float(cause), 0.0))


def ecc_ordered_policy(fleet, rng):
    """Healthiest first by reported ECC rate (then reserve, then P/E): ordering by the
    signal that is the true cause in world B."""
    def key(d):
        h = d.health
        return (h.ecc_correction_rate, h.bbm_lut_used / max(h.bbm_lut_capacity, 1),
                h.pe_fail_count, d.device_id)
    return [d.device_id for d in sorted(fleet, key=key)]


def policies():
    p = default_policies()
    p["ecc_ordered"] = ecc_ordered_policy
    return p


POLICY_ORDER = ("random", "percentage_staged", "age_ordered", "health_ordered", "ecc_ordered")


def signal_table(model: WorldModel) -> dict[str, object]:
    """Bricks per 1000 under random order for each signal set (5 seeds)."""
    out = {}
    for label, signals in SIGNAL_SETS.items():
        sim = SimConfig(n_devices=N_DEVICES, distribution=DISTRIBUTION, p_defect=P_DEFECT,
                        trials=SIGNAL_TRIALS, active_signals=signals,
                        gate_cfg=operational_gate_config())
        per_seed = [monte_carlo(model, {"random": default_policies()["random"]}, sim, seed=s,
                                verbose=False)["random"].brick_rate_per_1000_fleet.mean
                    for s in SEEDS]
        out[label] = seed_ci(per_seed)
    return out


def rollout_table(model: WorldModel, signals: tuple[str, ...]) -> dict[str, object]:
    """Bricks per 1000 for each rollout order (5 seeds x 150 trials), given the gate inputs."""
    sim = SimConfig(n_devices=N_DEVICES, distribution=DISTRIBUTION, p_defect=P_DEFECT,
                    trials=ROLLOUT_TRIALS, active_signals=signals,
                    gate_cfg=operational_gate_config())
    pol = policies()
    per_seed = {p: [] for p in pol}
    for s in SEEDS:
        res = monte_carlo(model, pol, sim, seed=s, verbose=False)
        for p in pol:
            per_seed[p].append(res[p].brick_rate_per_1000_fleet.mean)
    return {p: seed_ci(v) for p, v in per_seed.items()}


def classification(model: WorldModel, n_pop: int = 20000) -> dict[str, tuple[float, float]]:
    """Per signal set: (recall on at-risk devices, share of safe devices blocked), one seed."""
    from experiments._common import protective_mask, vulnerable_labels
    from src.fleet import sample_fleet

    pop = sample_fleet(n_pop, DISTRIBUTION, model, np.random.default_rng(SEEDS[0]))
    vuln = vulnerable_labels(model, pop)
    out = {}
    for label, signals in SIGNAL_SETS.items():
        if not signals:
            continue
        prot = protective_mask(model, pop, signals, operational_gate_config())
        out[label] = (float((prot & vuln).sum() / max(vuln.sum(), 1)),
                      float((prot & ~vuln).sum() / max((~vuln).sum(), 1)))
    return out


def fmt(ci) -> str:
    return f"{ci.mean:.3f} [{ci.ci_low:.3f}, {ci.ci_high:.3f}]"


def figure(signal_res, rollout_res):
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(1, 2, figsize=(11, 4.2))
    worlds = list(WORLDS)
    x = np.arange(len(worlds))
    shades = ["#000000", "#555555", "#888888", "#bbbbbb"]
    ax = axes[0]
    labels = ["reserve only", "ECC only", "P/E only", "all three"]
    w = 0.2
    for i, lab in enumerate(labels):
        red = [100.0 * (1 - signal_res[k][lab].mean / signal_res[k]["no gate"].mean) for k in worlds]
        ax.bar(x + (i - 1.5) * w, red, w, color=shades[i], label=lab, edgecolor="black", linewidth=0.5)
    ax.set_xticks(x, [f"World {k}" for k in worlds])
    ax.set_ylabel("brick reduction vs no gate (%)")
    ax.set_title("Gate with each signal, random order")
    ax.set_ylim(0, 105)
    ax.legend(frameon=False, fontsize=8)
    ax = axes[1]
    pols = ["random", "percentage_staged", "age_ordered", "health_ordered", "ecc_ordered"]
    names = ["random", "staged", "age", "health (ours)", "ECC-first"]
    shades2 = ["#000000", "#444444", "#777777", "#aaaaaa", "#dddddd"]
    w = 0.16
    for i, p in enumerate(pols):
        vals = [rollout_res[k]["gate on"][p].mean for k in worlds]
        ax.bar(x + (i - 2) * w, vals, w, color=shades2[i], label=names[i], edgecolor="black", linewidth=0.5)
    ax.set_xticks(x, [f"World {k}" for k in worlds])
    ax.set_ylabel("bricks per 1000 devices")
    ax.set_title("Rollout order, gate on (all three signals)")
    ax.legend(frameon=False, fontsize=8)
    for a in axes:
        a.spines[["top", "right"]].set_visible(False)
    fig.suptitle("Simulated: results when the cause of bricking is changed "
                 "(A reserve, B ECC, C hidden wear)", fontsize=10)
    fig.tight_layout()
    save_figure(fig, "fig_causal_worlds.png")
    plt.close(fig)


def main() -> None:
    params, _ = preamble("causal_worlds")
    print(f"[causal_worlds] dist={DISTRIBUTION} p_defect={P_DEFECT} n={N_DEVICES}; "
          f"signals {len(SEEDS)}x{SIGNAL_TRIALS}, rollout {len(SEEDS)}x{ROLLOUT_TRIALS}")
    signal_res, rollout_res = {}, {}
    for k, desc in WORLDS.items():
        t0 = time.time()
        model = WorldModel(params, k)
        signal_res[k] = signal_table(model)
        rollout_res[k] = {"gate on": rollout_table(model, ("ecc", "bbm", "pe")),
                          "gate off": rollout_table(model, ())}
        print(f"[causal_worlds] world {k} ({desc}) done in {time.time() - t0:.0f} s")

    cls = {k: classification(WorldModel(params, k)) for k in WORLDS}
    head_s = ["world", "signals", "bricks/1000 [95% CI]", "reduction vs no gate",
              "at-risk caught", "safe blocked"]
    rows_s = []
    for k in WORLDS:
        base = signal_res[k]["no gate"].mean
        for lab, ci in signal_res[k].items():
            red = "baseline" if lab == "no gate" else f"{100.0 * (1 - ci.mean / base):.0f}%"
            rec, fd = cls[k].get(lab, (float("nan"), float("nan")))
            rows_s.append([k, lab, fmt(ci), red,
                           "-" if lab == "no gate" else f"{rec:.2f}",
                           "-" if lab == "no gate" else f"{fd:.2f}"])
    print_table("Gate with each signal (random order)", head_s, rows_s)
    write_csv("causal_worlds_signals.csv", head_s, rows_s)

    head_r = ["world", "gate", "policy", "bricks/1000 [95% CI]"]
    rows_r = []
    for k in WORLDS:
        for g in ("gate on", "gate off"):
            for p in POLICY_ORDER:
                rows_r.append([k, g, p, fmt(rollout_res[k][g][p])])
    print_table("Rollout order in each world", head_r, rows_r)
    write_csv("causal_worlds_rollout.csv", head_r, rows_r)

    figure(signal_res, rollout_res)
    print("[causal_worlds] wrote results/causal_worlds_signals.csv, causal_worlds_rollout.csv, "
          "fig_causal_worlds.png")


if __name__ == "__main__":
    main()
