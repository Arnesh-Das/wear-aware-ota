"""Short live demo for the panel (about 30 seconds).

Run from the simulator folder:   python demo_live.py

Part 1 shows the health gate deciding for a few example devices.
Part 2 runs a small seeded Monte Carlo rollout comparison (fewer trials than the report,
so the numbers are close to the report but not identical).
"""

import sys
import time

sys.path.insert(0, ".")

from src.gate import HealthTelemetry, health_gate_evaluate, DEFAULT_CONFIG
from src.params import ParamStore
from src.wear_model import WearModel
from src.scheduler import default_policies
from src.simulate import SimConfig, monte_carlo, operational_gate_config

SEEDS = (20260625, 20260626, 20260627)
TRIALS = 50

print("=" * 66)
print("PART 1: health gate decisions (default configuration)")
print("=" * 66)
examples = [
    ("healthy device", HealthTelemetry(0.00, 0, 20, 0), 0),
    ("lightly worn", HealthTelemetry(0.01, 4, 20, 10), 0),
    ("ECC rate high, first time", HealthTelemetry(0.05, 2, 20, 0), 0),
    ("ECC rate high, deferred 3 times", HealthTelemetry(0.05, 2, 20, 0), 3),
    ("reserve 16 of 20 used", HealthTelemetry(0.00, 16, 20, 0), 0),
    ("reserve unknown (capacity 0)", HealthTelemetry(0.00, 0, 0, 0), 0),
]
print(f"{'device':34s} {'ECC':>5s} {'used/cap':>9s} {'P/E':>5s} {'defers':>6s}  decision")
for name, t, d in examples:
    dec = health_gate_evaluate(t, DEFAULT_CONFIG, d)
    dec = getattr(dec, "value", str(dec)).replace("GATE_", "")
    print(f"{name:34s} {t.ecc_correction_rate:5.2f} {t.bbm_lut_used:>4d}/{t.bbm_lut_capacity:<4d} {t.pe_fail_count:5d} {d:6d}  {dec}")

print()
print("=" * 66)
print("PART 2: rollout comparison (aging fleet, 30% defect probability)")
print(f"1000 devices per fleet, seeds {list(SEEDS)}, {TRIALS} trials per seed")
print("=" * 66)

model = WearModel(ParamStore.load())
policies = default_policies()
start = time.time()


def run(signals):
    per_policy = {name: [] for name in policies}
    for seed in SEEDS:
        sim = SimConfig(n_devices=1000, distribution="aging", p_defect=0.3, trials=TRIALS,
                        active_signals=signals, gate_cfg=operational_gate_config())
        out = monte_carlo(model, policies, sim, seed=seed, verbose=False)
        for name in policies:
            per_policy[name].append(out[name].brick_rate_per_1000_fleet.mean)
    return per_policy


gate = run(("ecc", "bbm", "pe"))
nogate = run(())
avg = lambda xs: sum(xs) / len(xs)

print(f"{'policy':20s} {'bricks/1000 with gate':>24s} {'bricks/1000 no gate':>22s}")
for name in ("health_ordered", "age_ordered", "random", "percentage_staged"):
    print(f"{name:20s} {avg(gate[name]):24.3f} {avg(nogate[name]):22.3f}")
print()
print(f"Finished in {time.time() - start:.0f} seconds. Same seeds give the same numbers every time.")
