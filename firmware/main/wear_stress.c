/*
 * wear_stress.c -- accelerated-wear stress loop + CSV telemetry emission.
 *
 * Reference firmware (targets ESP-IDF; not compiled in this repo).
 */
#include "wear_stress.h"

#include <string.h>
#include "esp_log.h"
#include "esp_timer.h"
#include "w25n01_driver.h"

static const char *TAG = "wear_stress";

void wear_stress_print_header(void)
{
    /* Printed on its own line so a host capture script can split header from rows. */
    printf("%s\n", WEAR_STRESS_CSV_HEADER);
}

static void emit_row(uint32_t cycle, const health_telemetry_t *t, const telemetry_ctx_t *tc)
{
    printf("%u,%.6f,%u,%u,%u,%u,%u,%u,%u\n",
           (unsigned)cycle,
           t->ecc_correction_rate,
           t->bbm_lut_used,
           t->bbm_lut_capacity,
           (unsigned)t->pe_fail_count,
           (unsigned)telemetry_prog_latency_avg_us(tc),
           (unsigned)telemetry_erase_latency_avg_us(tc),
           (unsigned)tc->lat.prog_max_us,
           (unsigned)tc->lat.erase_max_us);
}

esp_err_t wear_stress_run(wear_stress_cfg_t *cfg, uint32_t total_cycles)
{
    if (cfg == NULL || cfg->telemetry == NULL) {
        return ESP_ERR_INVALID_ARG;
    }

    static uint8_t page_buf[2048];   /* W25N01GV page = 2048 + 64 spare; data area only */
    memset(page_buf, 0xA5, sizeof(page_buf));

    for (uint32_t cycle = 1; cycle <= total_cycles; ++cycle) {
        /* 1. Erase the block; note any E-FAIL and how long the erase took. */
        int64_t t0 = esp_timer_get_time();
        bool erase_ok = cfg->ops.erase_block(cfg->ops.user, cfg->block);
        telemetry_note_erase_latency(cfg->telemetry, (uint32_t)(esp_timer_get_time() - t0));
        bool program_failed = false, erase_failed = false;
        w25n01_read_pe_fail_flags(cfg->telemetry->dev, &program_failed, &erase_failed);
        if (!erase_ok) erase_failed = true;

        /* 2. Program every page; note any P-FAIL, and read back to drive ECC telemetry.
         *    Program latency is the tProg wear proxy -- it climbs as the oxide ages. */
        for (uint32_t page = 0; page < cfg->pages_per_block; ++page) {
            int64_t p0 = esp_timer_get_time();
            bool prog_ok = cfg->ops.program_page(cfg->ops.user, cfg->block, page,
                                                 page_buf, sizeof(page_buf));
            telemetry_note_prog_latency(cfg->telemetry, (uint32_t)(esp_timer_get_time() - p0));
            bool pf = false, ef = false;
            w25n01_read_pe_fail_flags(cfg->telemetry->dev, &pf, &ef);
            if (!prog_ok || pf) program_failed = true;

            uint8_t rb[64];
            if (cfg->ops.read_page(cfg->ops.user, cfg->block, page, rb, sizeof(rb))) {
                w25n01_ecc_status_t ecc = W25N01_ECC_NONE;
                if (w25n01_read_ecc_status(cfg->telemetry->dev, &ecc) == ESP_OK) {
                    telemetry_note_read(cfg->telemetry, ecc);
                }
            }
        }

        /* 3. Update the persistent P/E-fail counter once per cycle. */
        telemetry_note_pe_result(cfg->telemetry, program_failed, erase_failed);

        /* 4. Periodically emit a telemetry sample row. */
        if (cfg->sample_every == 0 || (cycle % cfg->sample_every) == 0 || cycle == total_cycles) {
            health_telemetry_t snap;
            if (telemetry_snapshot(cfg->telemetry, &snap) == ESP_OK) {
                emit_row(cycle, &snap, cfg->telemetry);
            } else {
                ESP_LOGE(TAG, "telemetry_snapshot failed at cycle %u", (unsigned)cycle);
            }
            /* Latency is reported per sample window, not cumulatively, so the CSV shows
             * how tProg evolves with cycle count rather than a smeared lifetime mean. */
            telemetry_latency_reset(cfg->telemetry);
        }
    }
    return ESP_OK;
}
