"""Monte Carlo rollout simulator -- produces the paper's headline metrics.

Model of one rollout
--------------------
An update image is *defective* with probability ``p_defect``. The image is rolled out
across a fleet in an order chosen by a scheduling policy. For each device, in order:

  1. The **gate** evaluates the device's telemetry:
       - ESCALATE -> device is flagged for replacement, NOT written (protected).
       - DEFER    -> device retries later, NOT written this rollout (protected).
       - ADMIT    -> the image is written.
  2. On ADMIT, the write is attempted. With probability ``p_write_failure(wear, defect)``
     it fails *fatally* -> the device is **permanently bricked** (cannot roll back).
  3. If the write succeeds but the image is defective, boot-validation fails and the
     device performs a **recoverable rollback** -- harmless, but it is an *observable
     failure signal* the fleet controller can see.
  4. Once cumulative observable failures (bricks + rollbacks) reach
     ``detection_threshold``, the defect is *caught* and the rollout is **halted**;
     all not-yet-updated devices are spared.

Why ordering matters: health-ordering puts the healthiest devices first. They fail
*recoverably* (rollback), which trips detection quickly, halting the rollout **before**
the worn devices -- which would brick -- are ever reached. Random and staged orderings
expose worn devices earlier, so some brick before detection halts the rollout.

The gate and the ordering are complementary: the gate protects worn devices it can
*identify* from telemetry; ordering protects worn devices regardless. The ablation study
weakens the gate (fewer telemetry signals) to show how much each signal contributes.

Metrics (fixed up front):
  * brick_rate_per_1000 -- permanent bricks per 1000 devices updated,
  * detection_latency   -- devices updated before the defect was caught,
  * telemetry_cost      -- number of telemetry signals the gate used.

Everything is seeded and the seed is printed; results reproduce.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from scipy import stats

from .device import Device, device_from_state
from .fleet import sample_fleet
from .wear_model import HealthState
from .gate import GateConfig, GateDecision, HealthTelemetry, health_gate_evaluate
from .scheduler import Policy, StagedConfig, wave_boundaries
from .wear_model import WearModel
from .write_cost import WriteCostConfig, cost_factor, sample_utilizations

# The three telemetry signals, by short name. Used for ablation masking.
ALL_SIGNALS: tuple[str, ...] = ("ecc", "bbm", "pe")

# Seed-sequence key for the write-cost utilization stream (any fixed constant).
_WRITE_COST_STREAM = 0x57C0


def mask_telemetry(t: HealthTelemetry, active_signals: set[str]) -> HealthTelemetry:
    """Return telemetry with disabled signals set to non-tripping values.

    Disabling a signal models a device/gate that does not collect it; the gate then
    cannot trip on that signal. 'bbm' must remain non-tripping when disabled, so we set
    used=0 while keeping a positive capacity to avoid the zero-capacity ESCALATE guard.
    """
    ecc = t.ecc_correction_rate if "ecc" in active_signals else 0.0
    pe = t.pe_fail_count if "pe" in active_signals else 0
    if "bbm" in active_signals:
        used, cap = t.bbm_lut_used, t.bbm_lut_capacity
    else:
        used, cap = 0, max(t.bbm_lut_capacity, 1)
    return HealthTelemetry(
        ecc_correction_rate=ecc,
        bbm_lut_used=used,
        bbm_lut_capacity=cap,
        pe_fail_count=pe,
    )


@dataclass
class RolloutResult:
    policy: str
    defect_present: bool
    n_devices: int
    updated: int           # devices that received a write (gate ADMIT)
    bricked: int           # permanent bricks
    rolled_back: int       # recoverable boot-validation failures
    escalated: int         # devices the gate flagged for replacement
    deferred: int          # devices the gate deferred this rollout
    detection_latency: int | None  # devices updated when defect caught (None if never)
    halted: bool           # rollout stopped early due to detection
    telemetry_cost: int    # number of active signals

    @property
    def brick_rate_per_1000(self) -> float:
        # Per 1000 *devices updated* (the population actually at risk).
        if self.updated == 0:
            return 0.0
        return 1000.0 * self.bricked / self.updated

    @property
    def brick_rate_per_1000_fleet(self) -> float:
        # Per 1000 *devices in the fleet* -- useful when 'updated' varies by policy.
        return 1000.0 * self.bricked / self.n_devices


def _rebuild_fleet(states: list[HealthState], cost_factors: list[float] | None = None) -> list[Device]:
    """Fresh devices reusing already-sampled latent states (mutable rollout state reset).

    Reusing the *same* latent states (including their per-device noise) across policies
    within a trial is what makes the policy comparison paired and fair. The same applies to
    per-device write cost when that model is enabled.
    """
    if cost_factors is None:
        return [device_from_state(i, s) for i, s in enumerate(states)]
    return [device_from_state(i, s, k) for i, (s, k) in enumerate(zip(states, cost_factors))]


def run_rollout(
    devices: list[Device],
    policy: Policy,
    policy_name: str,
    model: WearModel,
    cfg: GateConfig,
    defect_present: bool,
    detection_threshold: int,
    rng: np.random.Generator,
    active_signals: set[str] | None = None,
    staged: StagedConfig | None = None,
    detection_prob: float = 1.0,
    random_block_frac: float = 0.0,
    trace: list | None = None,
) -> RolloutResult:
    """Run a single rollout over ``devices`` under one policy. Mutates the devices.

    Detection model: each *observable* failure (a brick or a recoverable rollback of a
    defective image) is independently *noticed* by fleet monitoring with probability
    ``detection_prob`` (telemetry lag / partial reporting). The rollout is halted once
    ``detection_threshold`` failures have been noticed. With detection_prob < 1 the number
    of devices updated before detection varies trial-to-trial, so detection latency is a
    real distribution rather than a constant.

    ``random_block_frac`` is a NEGATIVE CONTROL: each device is blocked uniformly at
    random with this probability, *before* the gate runs. Comparing a telemetry gate
    against a random gate matched to the same block fraction shows whether protection
    comes from WHICH devices are blocked (signal) or merely HOW MANY (block rate).

    ``trace`` (optional, for visualisation): if a list is given, one tuple
    ``(position, device_id, event)`` is appended per device reached, with event one of
    "blocked", "defer", "escalate", "ok", "silent_remap", "rollback", "brick", followed by
    ("halt", position) if the rollout stops. Recording draws no random numbers, so results
    are identical with or without it.
    """
    active = set(ALL_SIGNALS if active_signals is None else active_signals)
    by_id = {d.device_id: d for d in devices}
    order = policy(devices, rng)
    n = len(order)

    # Staged baseline can only halt at wave boundaries; precompute them.
    boundaries = set(wave_boundaries(n, staged)) if staged is not None else None

    updated = bricked = rolled_back = escalated = deferred = 0
    observable_failures = 0   # bricks + rollbacks that occurred
    noticed_failures = 0      # of those, the ones fleet monitoring actually observed
    detection_latency: int | None = None
    halted = False

    for position, dev_id in enumerate(order, start=1):
        dev = by_id[dev_id]

        # Negative control: block uniformly at random (no telemetry involved).
        if random_block_frac > 0.0 and rng.random() < random_block_frac:
            deferred += 1
            dev.final_decision = GateDecision.DEFER
            if trace is not None:
                trace.append((position, dev_id, "blocked"))
            continue

        # Evaluate the gate on (possibly masked) telemetry.
        # PRE-WRITE invariant (mirrors firmware/main/ota_state_machine.c): the gate is the
        # formal step BEFORE the partition write -- never a post-write canary check. A
        # device that has already been written this rollout must never be re-gated.
        assert not dev.updated, \
            "PRE-WRITE invariant violated: gate evaluated after device was written"
        telem = mask_telemetry(dev.emit_telemetry(model), active)
        decision = health_gate_evaluate(telem, cfg, defers_so_far=dev.defers_so_far)
        if decision is GateDecision.DEFER:
            dev.defers_so_far += 1
            deferred += 1
            dev.final_decision = decision
            event = "defer"
        elif decision is GateDecision.ESCALATE:
            escalated += 1
            dev.final_decision = decision
            event = "escalate"
        else:  # ADMIT -> write
            dev.final_decision = decision
            updated += 1
            brick = dev.attempt_write(model, defect_present, rng)
            failure = False
            event = "ok"
            if brick:
                bricked += 1
                failure = True
                event = "brick"
            elif defect_present and rng.random() < model.p_defect_manifest(dev.health.bbm_fullness):
                # Defect damage manifested at boot validation -> recoverable rollback.
                # On devices with LUT headroom the damage is silently remapped instead
                # (update looks successful; monitoring sees nothing).
                rolled_back += 1
                failure = True
                event = "rollback"
            elif defect_present:
                event = "silent_remap"
            if failure:
                observable_failures += 1
                if rng.random() < detection_prob:
                    noticed_failures += 1

        if trace is not None:
            trace.append((position, dev_id, event))

        # Detection / halt logic (on noticed failures).
        if detection_threshold > 0 and noticed_failures >= detection_threshold:
            if detection_latency is None:
                detection_latency = updated
            if boundaries is None:
                halted = True          # continuous monitoring: halt immediately
            elif position in boundaries:
                halted = True          # staged: can only halt at a wave boundary
            if halted:
                if trace is not None:
                    trace.append(("halt", position))
                break

    return RolloutResult(
        policy=policy_name,
        defect_present=defect_present,
        n_devices=n,
        updated=updated,
        bricked=bricked,
        rolled_back=rolled_back,
        escalated=escalated,
        deferred=deferred,
        detection_latency=detection_latency,
        halted=halted,
        telemetry_cost=len(active),
    )


@dataclass
class MetricSummary:
    """Mean + 95% CI for one metric over many trials."""

    mean: float
    ci_low: float
    ci_high: float
    n: int

    def __str__(self) -> str:
        return f"{self.mean:.4f} [{self.ci_low:.4f}, {self.ci_high:.4f}]"


def summarize(samples: list[float], confidence: float = 0.95,
              non_negative: bool = True) -> MetricSummary:
    """Mean and 95% confidence interval via Student-t (scipy).

    All metrics here (brick rate, detection latency, telemetry cost) are non-negative, so
    by default the lower CI bound is clamped at 0: a t-interval can otherwise dip below
    zero on a near-zero mean, reporting an unphysical negative brick rate.
    """
    arr = np.asarray(samples, dtype=float)
    n = arr.size
    mean = float(arr.mean()) if n else 0.0
    if n < 2:
        return MetricSummary(mean, mean, mean, n)
    sem = stats.sem(arr)
    if sem == 0:
        return MetricSummary(mean, mean, mean, n)
    half = sem * stats.t.ppf(0.5 + confidence / 2.0, df=n - 1)
    lo = mean - half
    if non_negative and lo < 0.0:
        lo = 0.0
    return MetricSummary(mean, lo, mean + half, n)


@dataclass
class PolicyOutcome:
    policy: str
    brick_rate_per_1000: MetricSummary
    brick_rate_per_1000_fleet: MetricSummary
    detection_latency: MetricSummary
    telemetry_cost: int
    trials: int
    raw: list[RolloutResult] = field(default_factory=list)


def operational_gate_config() -> GateConfig:
    """The gate config a *deployed* fleet would actually run.

    Distinct from the canonical logic-test defaults in gate.py / gate_test_vectors.json
    (which exist to pin the decision *logic*, not to model an operating point). An
    operator cannot DEFER a large fraction of the fleet's security patches, so the
    deployed gate is tuned to:
      * ESCALATE hard on the true end-of-life BBM cliff (the brief's "one signal is
        enough" winner), and
      * DEFER only on genuinely alarming ECC / P-E-fail levels.
    This admits mid-wear devices -- which can brick under a defective image -- and is
    precisely the regime in which rollout *ordering* changes the brick count.
    """
    return GateConfig(
        lut_escalate_frac=0.6,     # cliff: escalate once the LUT is ~60% consumed --
                                   # aligned with the defect-induced brick onset so the
                                   # directly-measured BBM signal catches vulnerable devices
        ecc_defer_threshold=0.25,  # defer on high rolling ECC correction activity (proxy)
        pe_defer_threshold=120,    # defer on a high cumulative P/E-fail count (proxy)
        max_defers=3,
    )


@dataclass
class SimConfig:
    n_devices: int = 1000
    distribution: str = "mixed"
    p_defect: float = 0.2
    detection_threshold: int = 4   # NOTICED failures before a defect is caught + halt
    detection_prob: float = 0.5    # P(an observable failure is noticed by fleet monitoring)
    trials: int = 300
    active_signals: tuple[str, ...] = ALL_SIGNALS
    gate_cfg: GateConfig = field(default_factory=operational_gate_config)
    random_block_frac: float = 0.0  # negative control: block uniformly at random
    # Update write cost (src/write_cost.py). None = original model: every update costs the
    # same wear, and results are bit-identical to runs made before this existed.
    write_cost: WriteCostConfig | None = None


def monte_carlo(
    model: WearModel,
    policies: dict[str, Policy],
    sim: SimConfig,
    seed: int,
    staged_for: tuple[str, ...] = ("percentage_staged",),
    verbose: bool = True,
) -> dict[str, PolicyOutcome]:
    """Run ``sim.trials`` Monte Carlo rollouts for each policy and summarize.

    Within each trial, every policy sees the *same* freshly-sampled fleet and the *same*
    defect draw (paired comparison), so differences are attributable to ordering, not to
    fleet luck. Per-trial randomness is derived from ``seed`` for full reproducibility.
    """
    master = np.random.default_rng(seed)
    if verbose:
        print(f"[simulate] seed={seed}  trials={sim.trials}  n_devices={sim.n_devices}  "
              f"dist={sim.distribution}  p_defect={sim.p_defect}  "
              f"signals={sorted(sim.active_signals)}")

    results: dict[str, list[RolloutResult]] = {name: [] for name in policies}

    for trial in range(sim.trials):
        # One independent RNG stream per trial; split into sub-streams so the fleet sample
        # and defect draw are shared across policies, but each policy's own randomness
        # (shuffles, write outcomes) is independent yet reproducible.
        trial_seed = int(master.integers(0, 2**63 - 1))
        trial_rng = np.random.default_rng(trial_seed)

        # Shared fleet (with per-device noise) + shared defect draw for this trial.
        base_fleet = sample_fleet(sim.n_devices, sim.distribution, model, trial_rng)
        states = [d.health for d in base_fleet]
        defect_present = bool(trial_rng.random() < sim.p_defect)

        # Write cost draws come from their OWN stream keyed on the trial seed, so enabling
        # the model never shifts the fleet, defect or per-policy draws above/below.
        cost_factors = None
        if sim.write_cost is not None:
            util_rng = np.random.default_rng([trial_seed, _WRITE_COST_STREAM])
            utils = sample_utilizations(sim.n_devices, sim.write_cost, util_rng)
            cost_factors = [cost_factor(u, sim.write_cost) for u in utils]

        for name, policy in policies.items():
            # Fresh devices (reset mutable state) + independent per-policy RNG stream.
            devices = _rebuild_fleet(states, cost_factors)
            policy_rng = np.random.default_rng(int(trial_rng.integers(0, 2**63 - 1)))
            staged = StagedConfig() if name in staged_for else None
            res = run_rollout(
                devices, policy, name, model, sim.gate_cfg,
                defect_present=defect_present,
                detection_threshold=sim.detection_threshold,
                rng=policy_rng,
                active_signals=set(sim.active_signals),
                staged=staged,
                detection_prob=sim.detection_prob,
                random_block_frac=sim.random_block_frac,
            )
            results[name].append(res)

    outcomes: dict[str, PolicyOutcome] = {}
    for name, res_list in results.items():
        outcomes[name] = PolicyOutcome(
            policy=name,
            brick_rate_per_1000=summarize([r.brick_rate_per_1000 for r in res_list]),
            brick_rate_per_1000_fleet=summarize([r.brick_rate_per_1000_fleet for r in res_list]),
            detection_latency=summarize(
                [float(r.detection_latency) for r in res_list if r.detection_latency is not None]
            ),
            telemetry_cost=len(set(sim.active_signals)),
            trials=len(res_list),
            raw=res_list,
        )
    return outcomes
