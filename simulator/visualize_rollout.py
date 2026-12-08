"""Fleet rollout visualizer: watch one rollout of a DEFECTIVE update under the four policies.

Run from the simulator folder:

    python visualize_rollout.py                 # with the gate, opens a window
    python visualize_rollout.py --no-gate       # gate switched off (ordering alone)
    python visualize_rollout.py --save ../docs/figures/rollout_gate.gif

What you see: four panels, one per rollout policy, all on the SAME 1000-device fleet (paired,
like the Monte Carlo runs). Each cell is one device. Cells are laid out by true wear, healthiest
top-left, most worn bottom-right, so a health-ordered rollout sweeps from the top and a random
one sprays across the grid. Grey shade = wear of a device not reached yet.

Colours once a device is reached:
  green   updated fine (includes defect damage silently absorbed by spare blocks)
  amber   recoverable rollback: boot check failed, device rolled back (observable failure)
  red X   bricked: write failed for good (observable failure)
  blue    deferred by the gate (not written)
  purple  escalated by the gate (not written, flagged for replacement)

The rollout halts once fleet monitoring has noticed 4 failures (each failure is noticed with
probability 0.5). Staged rollout can only halt at a wave boundary (1 %, 5 %, 20 %, 74 % of the
fleet), which is why it keeps going after the failures start.

This is ONE illustrative trial, chosen by --seed (or found with --search). The averages over
thousands of trials are in results/rollout_headline_metrics.csv; one trial is luck-dependent.
"""

from __future__ import annotations

import argparse
import sys

import matplotlib.pyplot as plt
import numpy as np
from matplotlib import animation
from matplotlib.colors import ListedColormap

sys.path.insert(0, ".")

from src.fleet import sample_fleet                              # noqa: E402
from src.params import ParamStore                               # noqa: E402
from src.scheduler import StagedConfig, default_policies        # noqa: E402
from src.simulate import (ALL_SIGNALS, _rebuild_fleet, operational_gate_config,  # noqa: E402
                          run_rollout)
from src.wear_model import WearModel                            # noqa: E402

ROWS, COLS = 25, 40
POLICY_ORDER = ("health_ordered", "age_ordered", "random", "percentage_staged")
TITLES = {"health_ordered": "health-ordered", "age_ordered": "age-ordered",
          "random": "random", "percentage_staged": "percentage-staged (waves)"}

# Cell codes for the image: 0..9 = wear shade of an unreached device, then events.
EVENT_CODE = {"ok": 10, "silent_remap": 10, "rollback": 11, "brick": 12, "defer": 13,
              "escalate": 14, "blocked": 13}
SHADES = [plt.cm.Greys(x) for x in np.linspace(0.08, 0.45, 10)]
CMAP = ListedColormap(SHADES + ["#2e7d32", "#f2a900", "#c62828", "#5b9bd5", "#7b3fa0"])


def simulate(seed: int, gate: bool, distribution: str, n: int = ROWS * COLS):
    """One paired trial with a defective image. Returns fleet fullness and per-policy traces."""
    model = WearModel(ParamStore.load())
    rng = np.random.default_rng(seed)
    fleet = sample_fleet(n, distribution, model, rng)
    states = [d.health for d in fleet]
    signals = set(ALL_SIGNALS) if gate else set()
    traces, summaries = {}, {}
    policies = default_policies()
    for name in POLICY_ORDER:
        trace: list = []
        res = run_rollout(_rebuild_fleet(states), policies[name], name, model, operational_gate_config(),
                          defect_present=True, detection_threshold=4,
                          rng=np.random.default_rng([seed, POLICY_ORDER.index(name)]),
                          active_signals=signals,
                          staged=StagedConfig() if name == "percentage_staged" else None,
                          detection_prob=0.5, trace=trace)
        traces[name], summaries[name] = trace, res
    fullness = np.array([s.bbm_fullness for s in states])
    return fullness, traces, summaries


def search_seed(gate: bool, distribution: str, start: int, tries: int) -> int:
    """Find a trial that shows the typical pattern: health-ordered bricks nothing, staged the most.

    With the gate on, bricks are rare (that is the point of the gate), so one brick under
    staged rollout is enough to make the trial illustrative."""
    need = 1 if gate else 2
    for seed in range(start, start + tries):
        _, _, s = simulate(seed, gate, distribution)
        b = {k: v.bricked for k, v in s.items()}
        if b["health_ordered"] == 0 and b["percentage_staged"] >= need \
                and b["percentage_staged"] >= b["random"] >= b["age_ordered"]:
            return seed
    raise SystemExit("no illustrative trial found; try a larger --tries")


def build_frames(fullness, traces, step: int):
    """Per policy: a list of grid states over time, plus running counters and halt position."""
    n = len(fullness)
    layout = np.argsort(fullness)                         # device ids, healthiest first
    cell_of = np.empty(n, dtype=int)
    cell_of[layout] = np.arange(n)
    base = np.empty(n, dtype=int)
    base[layout] = np.arange(n) * 10 // n                  # shade by wear rank (10 bands)

    frames = {}
    for name, trace in traces.items():
        events = [t for t in trace if t[0] != "halt"]
        halt = next((t[1] for t in trace if t[0] == "halt"), None)
        grid = np.empty(n, dtype=int)
        grid[cell_of] = base
        snaps = []
        counts = dict(updated=0, rollback=0, brick=0, defer=0, escalate=0)
        i = 0
        for k in range(step, n + step, step):
            while i < len(events) and events[i][0] <= k:
                _, dev, ev = events[i]
                grid[cell_of[dev]] = EVENT_CODE[ev]
                if ev in ("ok", "silent_remap", "rollback", "brick"):
                    counts["updated"] += 1
                for key in ("rollback", "brick", "defer", "escalate"):
                    counts[key] += ev == key
                i += 1
            reached = events[i - 1][0] if i else 0
            snaps.append((grid.reshape(ROWS, COLS).copy(), dict(counts), reached,
                          halt is not None and reached >= halt))
        frames[name] = (snaps, halt)
    return frames


def render(fullness, traces, summaries, seed: int, gate: bool, step: int, save: str | None, show: bool):
    frames = build_frames(fullness, traces, step)
    n_frames = len(next(iter(frames.values()))[0])
    hold = 15

    fig, axes = plt.subplots(2, 2, figsize=(12.5, 8.2))
    fig.patch.set_facecolor("white")
    gate_txt = "gate ON (operating config)" if gate else "gate OFF (ordering only)"
    fig.suptitle(f"One rollout of a defective update, 1000-device aging fleet, {gate_txt}, seed {seed}\n"
                 "cells sorted by true wear: healthiest top-left, most worn bottom-right",
                 fontsize=12)
    images, texts, axes_by = {}, {}, {}
    for ax, name in zip(axes.flat, POLICY_ORDER):
        im = ax.imshow(frames[name][0][0][0], cmap=CMAP, vmin=0, vmax=14, interpolation="nearest")
        ax.set_xticks([])
        ax.set_yticks([])
        ax.set_title(TITLES[name], fontsize=12, fontweight="bold")
        images[name] = im
        texts[name] = ax.text(0.0, -0.06, "", transform=ax.transAxes, va="top", fontsize=9.5,
                              family="monospace")
        axes_by[name] = ax
    brick_marks = {name: axes_by[name].plot([], [], "kx", ms=7, mew=2)[0] for name in POLICY_ORDER}

    legend = [plt.Rectangle((0, 0), 1, 1, color=CMAP(i / 14)) for i in (10, 11, 12, 13, 14)]
    fig.legend(legend, ["updated fine", "rollback (recoverable)", "bricked (X)", "deferred", "escalated"],
               loc="lower center", ncol=5, frameon=False, fontsize=10)
    fig.subplots_adjust(left=0.03, right=0.97, top=0.88, bottom=0.12, hspace=0.42, wspace=0.06)

    def draw(f):
        f = min(f, n_frames - 1)
        artists = []
        for name in POLICY_ORDER:
            snaps, halt = frames[name]
            grid, c, reached, halted = snaps[f]
            images[name].set_data(grid)
            ys, xs = np.nonzero(grid == 12)
            brick_marks[name].set_data(xs, ys)
            if halted and halt >= len(fullness):
                state = f"defect caught, but could only stop at the end of the last wave ({halt})"
            elif halted:
                state = f"HALTED after device {halt}"
            else:
                state = f"reached device {reached}"
            texts[name].set_text(f"{state}\nupdated {c['updated']:4d}  rollbacks {c['rollback']:2d}  "
                                 f"BRICKED {c['brick']:2d}\ndeferred {c['defer']:3d}  escalated {c['escalate']:3d}")
            artists += [images[name], texts[name], brick_marks[name]]
        return artists

    anim = animation.FuncAnimation(fig, draw, frames=n_frames + hold, interval=90, blit=False)
    if save:
        anim.save(save, writer=animation.PillowWriter(fps=11))
        draw(n_frames - 1)
        fig.savefig(save.rsplit(".", 1)[0] + "_final.png", dpi=110)
        print(f"saved {save} and {save.rsplit('.', 1)[0]}_final.png")
    print("final counts (this one trial):")
    for name in POLICY_ORDER:
        r = summaries[name]
        print(f"  {name:18s} updated {r.updated:4d}  rollbacks {r.rolled_back:2d}  bricked {r.bricked:2d}  "
              f"deferred {r.deferred:3d}  escalated {r.escalated:3d}  halted {r.halted}")
    if show:
        plt.show()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seed", type=int, help="trial seed (default: search for an illustrative one)")
    ap.add_argument("--search-from", type=int, default=20260625)
    ap.add_argument("--tries", type=int, default=3000)
    ap.add_argument("--no-gate", action="store_true", help="switch the gate off (ordering only)")
    ap.add_argument("--distribution", default="aging")
    ap.add_argument("--step", type=int, default=10, help="devices per animation frame")
    ap.add_argument("--save", help="write a GIF (and a _final.png of the last frame)")
    ap.add_argument("--no-show", action="store_true")
    args = ap.parse_args()

    gate = not args.no_gate
    seed = args.seed if args.seed is not None else search_seed(gate, args.distribution,
                                                               args.search_from, args.tries)
    print(f"seed {seed}, gate {'on' if gate else 'off'}, distribution {args.distribution}")
    fullness, traces, summaries = simulate(seed, gate, args.distribution)
    render(fullness, traces, summaries, seed, gate, args.step, args.save, show=not args.no_show)


if __name__ == "__main__":
    main()
