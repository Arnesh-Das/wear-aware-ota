/*
 * wear_stress.h -- accelerated-wear stress harness (test/data-collection only).
 *
 * Repeatedly erases + programs a region of the W25N01GV to age it quickly, sampling
 * telemetry every N cycles and emitting one CSV row per sample over UART. Capture that
 * UART stream to a file and drop it into simulator/data/chip_logs/ -- it is the seam
 * between the firmware and the simulator's calibration step.
 *
 * CSV schema (MUST match simulator/src/calibration.py and the chip_logs files):
 *   cycle,ecc_correction_rate,bbm_lut_used,bbm_lut_capacity,pe_fail_count,
 *   prog_latency_us,erase_latency_us,prog_max_us,erase_max_us
 *
 * The four latency columns were added alongside the tProg parameter (docs/parameters.md):
 * they are the wear signal an endurance run can actually measure on hardware that has no
 * bad-block LUT to read (e.g. the NOR flash of an ESP8266), and on NAND they rise for the
 * same physical reason the LUT fills. calibration.py tolerates their absence, so existing
 * chip_logs captured with the old 5-column schema still load.
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include "esp_err.h"
#include "telemetry.h"

#ifdef __cplusplus
extern "C" {
#endif

#define WEAR_STRESS_CSV_HEADER \
    "cycle,ecc_correction_rate,bbm_lut_used,bbm_lut_capacity,pe_fail_count," \
    "prog_latency_us,erase_latency_us,prog_max_us,erase_max_us"

/* Low-level flash operations the stress loop drives. Each returns true on success.
 * Wire these to the spi_nand_flash component (erase block, program page, read page). */
typedef struct {
    bool (*erase_block)(void *user, uint32_t block);
    bool (*program_page)(void *user, uint32_t block, uint32_t page, const uint8_t *buf, size_t len);
    bool (*read_page)(void *user, uint32_t block, uint32_t page, uint8_t *buf, size_t len);
    void *user;
} wear_stress_ops_t;

typedef struct {
    telemetry_ctx_t  *telemetry;
    wear_stress_ops_t ops;
    uint32_t          block;          /* block under stress                              */
    uint32_t          pages_per_block;
    uint32_t          sample_every;   /* emit a CSV row every this many P/E cycles         */
} wear_stress_cfg_t;

/* Print the CSV header once (call before the loop). */
void wear_stress_print_header(void);

/* Run `total_cycles` erase/program cycles on cfg->block, sampling telemetry and emitting
 * CSV rows. Updates the telemetry context (rolling ECC + persistent pe_fail counter). */
esp_err_t wear_stress_run(wear_stress_cfg_t *cfg, uint32_t total_cycles);

#ifdef __cplusplus
}
#endif
