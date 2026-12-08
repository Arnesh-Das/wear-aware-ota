# Validation and limitations

This note separates the project's recorded demonstrations from simulation and injected test inputs.

## Recorded physical demonstrations

### ESP32 + W25N01GV (27 November 2026)

The serial log records JEDEC detection (`EF AA 21`), a 15/15 health-gate self-test, a 16 KB NAND write/read-back, and real telemetry of 0/20 bad-block LUT entries, ECC correction rate 0.0000, and zero P/E failures. The gate returned ADMIT for this healthy-chip telemetry.

The same run exercises multiple DEFER/ESCALATE combinations using injected telemetry. The gate, state machine, and NAND erase/program/read-back remain real in those sections, but download, signature, boot-flag, and boot-validation stages are stubs in that NAND demo.

### Laptop update prototype

The project records signed application-update demonstrations using a Windows laptop's NVMe health telemetry and an HTTPS release flow. This is an application-level A/B update demonstration, not an OS/BIOS update. The NVMe health values are controller-reported and do not expose the raw NAND bad-block table or ECC correction rate.

### ESP8266 NOR endurance experiment

`wear_experiment.md` documents a separate NOR-flash experiment, including controls for thermal drift. It reports no measurable wear on the host-visible channels at 200,000 cycles (twice the stated datasheet minimum) and explicitly explains why a statistically detectable timing slope was not interpreted as meaningful wear.

## Simulation

The Python simulator compares rollout policies and storage-health gating under modeled device populations. Its headline numbers are conditional on the model, parameters, thresholds, seeds, and update-defect assumptions. The simulator includes alternative causal worlds because a gate signal can appear effective when it is also built into the simulated failure mechanism.

Do not present simulated brick-rate reductions as measured field reliability improvements.

## Test-suite snapshot

The source snapshot was tested with `python -m pytest simulator/tests -q` in the preparation environment: 74 passed and 8 skipped. The skipped tests require signing material that is not included. This does not constitute a build or test of the ESP-IDF firmware.

## Not demonstrated

- Run-to-failure ageing of the W25N01GV chip.
- DEFER/ESCALATE arising from physically degraded W25N01GV telemetry.
- Fleet-scale field validation of the rollout policy.
- Production deployment readiness or certification.
- Independent reproduction of the ESP-IDF build while preparing this repository snapshot.
