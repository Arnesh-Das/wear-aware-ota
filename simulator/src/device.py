"""A virtual device: latent health + telemetry emission + the gate decision.

A Device wraps a latent ``HealthState`` (produced by the WearModel from its P/E-cycle
count) and knows how to:

  * emit the telemetry struct the gate consumes,
  * evaluate the gate for an incoming update (tracking its bounded-defer counter),
  * attempt a write and report whether it bricked.

The device deliberately does NOT know anything about fleets, schedulers, or the
firmware. It only speaks the shared telemetry/gate vocabulary.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .gate import GateConfig, GateDecision, HealthTelemetry, health_gate_evaluate
from .wear_model import HealthState, WearModel
from .write_cost import scale_failure_probability


@dataclass
class Device:
    device_id: int
    health: HealthState
    defers_so_far: int = 0
    # Wear cost of this update relative to an ordinary one (src/write_cost.py). 1.0 = the
    # original model; > 1 when a large image or garbage collection on full storage
    # multiplies the physical writes.
    cost_factor: float = 1.0
    # outcome bookkeeping (filled during a rollout)
    bricked: bool = False
    updated: bool = False
    final_decision: GateDecision | None = None
    history: list[GateDecision] = field(default_factory=list)

    # ---- telemetry ----------------------------------------------------------
    def emit_telemetry(self, model: WearModel) -> HealthTelemetry:
        """Project latent health onto the gate's telemetry struct."""
        return model.telemetry(self.health)

    # ---- gate ---------------------------------------------------------------
    def evaluate_gate(self, model: WearModel, cfg: GateConfig) -> GateDecision:
        """Run the gate on this device's current telemetry, honoring the defer counter.

        PRE-WRITE invariant: the gate decides BEFORE the partition write (the core
        distinction from post-write canary prior art); a written device is never re-gated.
        """
        assert not self.updated, \
            "PRE-WRITE invariant violated: gate evaluated after device was written"
        telem = self.emit_telemetry(model)
        decision = health_gate_evaluate(telem, cfg, defers_so_far=self.defers_so_far)
        if decision is GateDecision.DEFER:
            # Mirrors the firmware: the count persists (NVS on device) and is cleared only
            # when an update COMMITs, never on ADMIT. A single rollout never commits a
            # deferred device, so within the simulator it only ever accumulates.
            self.defers_so_far += 1
        self.history.append(decision)
        self.final_decision = decision
        return decision

    # ---- write attempt ------------------------------------------------------
    def attempt_write(
        self,
        model: WearModel,
        defect_present: bool,
        rng: np.random.Generator,
    ) -> bool:
        """Attempt the partition-B write. Returns True if it bricked the device.

        A brick happens only when the gate ADMITTED the write (handled by the caller)
        and the physical write fails fatally -- probability from the wear model (a function
        of the device's true bad-block-LUT fullness), raised if a defect is present.
        """
        p_fail = scale_failure_probability(
            model.p_write_failure(self.health, defect_present), self.cost_factor)
        bricked = bool(rng.random() < p_fail)
        self.updated = True
        if bricked:
            self.bricked = True
        return bricked


def make_device(device_id: int, pe_cycles: float, model: WearModel,
                rng: np.random.Generator) -> Device:
    """Construct a Device at a given P/E-cycle wear level, sampling per-device noise."""
    return Device(device_id=device_id, health=model.sample_health_state(pe_cycles, rng))


def device_from_state(device_id: int, health: HealthState, cost_factor: float = 1.0) -> Device:
    """Construct a fresh Device reusing an already-sampled latent state.

    Used to give every rollout policy *identical* devices within a Monte Carlo trial
    (same noise draw), so differences are attributable to ordering, not fleet luck.
    """
    return Device(device_id=device_id, health=health, cost_factor=cost_factor)
