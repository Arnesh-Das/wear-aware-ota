/*
 * nand_demo.h -- one-minute demonstration of every gate outcome on the real W25N01GV.
 *
 *   A. REAL: write an "update image" (16 KB of the ESP32's own running firmware) to the NAND,
 *      read it back, read the chip's real health (reserve table, ECC status, P/E-fail count)
 *      and run the gate on it.
 *   B. PERMUTATIONS (SIMULATED telemetry, real pipeline): all 8 combinations of
 *      reserve / ECC / P/E-fail low or high, plus capacity 0. Each goes through the full
 *      PRE-WRITE state machine; on ADMIT the image is really written to the NAND and verified,
 *      on DEFER / ESCALATE nothing is written (the NAND write counter proves it).
 *   C. BOUNDED DEFERRAL: the same worn telemetry four times -> DEFER x3, then ESCALATE
 *      (deferral count persisted in NVS, as in the shipping path).
 *   D. SIMULATED AGING: wear 0..120 % of rated life mapped to telemetry with the simulator's
 *      mean wear curves (simulator/src/wear_model.py, data/literature/wear_params.json), gate
 *      + state machine at each step.
 * Telemetry in B-D is injected and labelled SIMULATED; the chip, the writes and the gate are real.
 */
#pragma once

#include "w25n01_driver.h"
#include "telemetry.h"

#ifdef __cplusplus
extern "C" {
#endif

#define NAND_DEMO_IMAGE_BLOCK 981   /* "partition B" on the NAND for the demo image */

void nand_demo_run(w25n01_dev_t *dev, telemetry_ctx_t *telem);

#ifdef __cplusplus
}
#endif
