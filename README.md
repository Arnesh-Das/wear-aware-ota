# Wear-Aware OTA

**Pre-write flash-health gating and health-ordered firmware rollout for embedded devices.**

A collaborative final-year engineering project developed at VIT Vellore. This repository presents the technical implementation, reproducible simulator, tests, and selected validation evidence. It does not assign individual modules to individual team members.

## Why this project exists

A cryptographically valid firmware image can still be unsafe to install if the target storage is near failure. Conventional OTA checks focus on image authenticity and version freshness; this project adds a storage-health decision before the update writes to flash.

The health gate returns one of three decisions:

- **ADMIT** — storage telemetry is within the configured operating limits; the update may proceed.
- **DEFER** — telemetry indicates elevated risk; retry later, subject to a bounded deferral count.
- **ESCALATE** — the configured reserve threshold or repeated deferrals require operator intervention.

A companion fleet simulator compares rollout policies, including health-ordered, age-ordered, random, and staged rollout.

## System at a glance

1. **Telemetry:** collect storage-health indicators, including bad-block reserve usage, ECC correction rate, and program/erase failure count where the storage exposes them.
2. **Pre-write gate:** evaluate the telemetry before the update writes to the target partition.
3. **OTA state machine:** coordinate verification, gate decision, write, boot validation, commit, or rollback.
4. **Fleet simulation:** model device wear and compare rollout strategies under configurable assumptions and causal scenarios.

The repository contains an ESP-IDF firmware implementation under `firmware/`, a Python simulator under `simulator/`, shared gate test vectors in `gate_test_vectors.json`, and supporting scripts under `tools/`.

## Validation evidence

### ESP32 + raw NAND demonstration

The included 27 November 2026 serial log records a run on an ESP32 DevKit V1 with a Winbond W25N01GV on a MikroElektronika Flash 5 Click:

- JEDEC ID detected: `EF AA 21`.
- Gate parity self-test: 15/15 shared vectors passed.
- A 16 KB image was written to NAND and read back successfully.
- The chip's real telemetry reported 0/20 bad-block reserve entries used, ECC correction rate 0.0000, and zero P/E failures.
- With real telemetry, the gate returned ADMIT.

The log explicitly distinguishes real chip telemetry from injected test telemetry. The DEFER/ESCALATE combinations and simulated ageing curves use injected telemetry; the gate, state machine, and NAND erase/program/read-back operations are real in those sections. This is not a run-to-failure test of a physically worn NAND chip.

See [`docs/hardware_runs/nand_demo_2026-11-27.txt`](docs/hardware_runs/nand_demo_2026-11-27.txt).

### Laptop OTA prototype

The original project records a signed update flow using SHA-256, ECDSA P-256, HTTPS, anti-rollback checks, and A/B-style application partitions on a Windows laptop. This is a prototype application update, not an operating-system or BIOS update. SSD health telemetry is reported by the SSD controller; it is not a direct raw NAND bad-block table or ECC measurement.

The laptop workflow is retained in the source and tools, but machine-specific setup and release credentials are intentionally not included in this portfolio package.

### Python simulator

The simulator models 1,000-device fleets and compares multiple rollout policies. One reported ageing-fleet configuration (five seeds, 150 trials per seed, 95% confidence intervals, 30% defective-update probability, gate enabled) produced the following simulated bricks per 1,000 updates:

| Rollout policy | Simulated bricks per 1,000 | 95% confidence interval |
|---|---:|---:|
| Health-ordered | 0.007 | 0.000–0.015 |
| Age-ordered | 0.040 | 0.021–0.059 |
| Random | 0.133 | 0.098–0.168 |
| Staged | 0.349 | 0.282–0.417 |

These are model outputs, not field measurements. The model has assumed parameters and configurable thresholds. The experiments in `simulator/experiments/` include causal-world checks because the apparent advantage of a particular signal or rollout order depends on the failure mechanism represented by the model.

## Run the simulator

Requires Python 3.10 or later.

```bash
cd simulator
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# Linux/macOS: source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
python -m pytest
```

The checked source snapshot produced **74 passed, 8 skipped** when the test suite was run in the preparation environment. The skipped tests in `test_ota_security.py` require local signing material that is deliberately not included. Results may differ if dependencies or environment change.

Quick simulator demo and experiments:

```bash
python demo_live.py
python -m experiments.rollout_compare
python -m experiments.ablation
```

Generated outputs are written under `simulator/results/` and are excluded from version control.

## Build the ESP32 firmware

Requires Espressif ESP-IDF **v5.5.5** and a classic ESP32 target. From an ESP-IDF terminal:

```bash
cd firmware
idf.py set-target esp32
idf.py build
idf.py -p COM7 flash monitor
```

Replace `COM7` with the serial port for your board. The checked-in `firmware/main/main.c` selects the NAND demonstration by default (`RUN_NAND_DEMO 1`), which requires the W25N01GV module connected as described in [`firmware/HARDWARE_BRINGUP.md`](firmware/HARDWARE_BRINGUP.md).

**Warning:** do not enable destructive NAND ageing or bad-block-table modification modes unless you understand their effects and have explicitly chosen a test device. Never run destructive experiments on storage containing data you need.

## Repository layout

```text
firmware/                 ESP-IDF firmware and supporting ESP8266 experiments
  main/                   ESP32 gate, OTA state machine, NAND driver and demo
simulator/                Python fleet/wear model, experiments and tests
tools/                    Build, signing, verification, telemetry and analysis scripts
docs/
  hardware_runs/          Selected NAND hardware validation log
  wear_experiment.md      Controlled ESP8266 NOR endurance experiment
 gate_test_vectors.json   Shared C/Python health-gate test vectors
```

## Important limitations

- The NAND demonstration used a healthy chip. Worn-chip ageing to failure has not been demonstrated on the W25N01GV.
- The NAND demo's injected telemetry scenarios validate gate/state-machine behaviour; they are not measurements of a physically degraded NAND device.
- The laptop OTA prototype writes an application image to an A/B-style application partition; it does not update the laptop operating system or BIOS.
- NVMe health fields are controller-reported values and are not equivalent to direct raw-NAND telemetry.
- Fleet benefits and brick-rate reductions are simulated and depend on model assumptions, thresholds, and the represented failure mechanism.
- The ESP-IDF build was not independently reproduced as part of preparing this portfolio snapshot; the hardware run log is the evidence supplied with the project.

## Security

Private signing keys and release tokens must never be committed. The `.gitignore` excludes `tools/private/` and local signed images. The PEM files under `firmware/main/certs/` are public trust certificates used by the firmware. Before publishing, inspect any new local configuration, logs, or credentials added to this repository.

## Project status

This is an engineering prototype and research demonstrator, not production-ready OTA infrastructure. Review the limitations above before interpreting the results or reusing the code in a deployed system.
