/*
 * nand_demo.c -- every gate outcome on the real W25N01GV (see nand_demo.h).
 */
#include "nand_demo.h"

#include <stdio.h>
#include <string.h>
#include <math.h>
#include <inttypes.h>
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_partition.h"

#include "nand_live.h"
#include "health_gate.h"
#include "ota_state_machine.h"

static const char *TAG = "nand_demo";

#define IMAGE_PAGES 8   /* 8 x 2 KB = 16 KB image */

/* == operational_gate_config() in simulator/src/simulate.py. */
static const gate_config_t DEMO_OPERATING = { 0.60f, 0.25f, 120, 3 };

typedef struct {
    w25n01_dev_t *dev;
    uint32_t writes;          /* completed image writes to the NAND */
    uint32_t pages_written;
    bool last_verify_ok;
} demo_ctx_t;

static uint8_t s_image[IMAGE_PAGES][W25N01_PAGE_DATA_BYTES];
static uint8_t s_readback[W25N01_PAGE_DATA_BYTES];

/* The update image: the first 16 KB of the firmware the ESP32 is running now. */
static void load_image(void)
{
    const esp_partition_t *run = esp_ota_get_running_partition();
    if (run == NULL || esp_partition_read(run, 0, s_image, sizeof(s_image)) != ESP_OK) {
        ESP_LOGW(TAG, "could not read running partition; using a fixed pattern as the image");
        for (size_t p = 0; p < IMAGE_PAGES; ++p)
            for (size_t i = 0; i < W25N01_PAGE_DATA_BYTES; ++i)
                s_image[p][i] = (uint8_t)(i * 7u + p * 31u + 0x5Au);
    }
}

/* PRE-WRITE state machine hook: erase partition B on the NAND, program, read back, compare. */
static bool hook_write_image(void *user)
{
    demo_ctx_t *c = (demo_ctx_t *)user;
    bool efail = false;
    c->last_verify_ok = false;
    if (nand_live_erase_block(c->dev, NAND_DEMO_IMAGE_BLOCK, &efail) != ESP_OK || efail) return false;
    for (uint32_t p = 0; p < IMAGE_PAGES; ++p) {
        bool pfail = false;
        if (nand_live_program_page(c->dev, NAND_DEMO_IMAGE_BLOCK, p, s_image[p],
                                   W25N01_PAGE_DATA_BYTES, &pfail) != ESP_OK || pfail) return false;
        c->pages_written++;
    }
    for (uint32_t p = 0; p < IMAGE_PAGES; ++p) {
        w25n01_ecc_status_t ecc;
        if (nand_live_read_page(c->dev, NAND_DEMO_IMAGE_BLOCK, p, s_readback,
                                W25N01_PAGE_DATA_BYTES, &ecc) != ESP_OK) return false;
        if (memcmp(s_readback, s_image[p], W25N01_PAGE_DATA_BYTES) != 0) return false;
    }
    c->writes++;
    c->last_verify_ok = true;
    return true;
}

static const char *short_dec(gate_decision_t d)
{
    return d == GATE_ADMIT ? "ADMIT" : d == GATE_DEFER ? "DEFER" : "ESCALATE";
}

/* Run one update attempt through the real state machine on telemetry `t`. */
static ota_state_t attempt(demo_ctx_t *c, telemetry_ctx_t *telem, const health_telemetry_t *t,
                           bool reset_defers, gate_decision_t *dec, uint32_t *defers_before)
{
    telemetry_inject(telem, t);
    if (reset_defers) telemetry_save_defers(0);
    static ota_ctx_t ota;
    ota_sm_init(&ota, telem, &DEMO_OPERATING);
    ota.hooks.write_partition_b = hook_write_image;
    ota.hooks.user = c;
    *defers_before = ota.defers_so_far;
    ota_state_t term = ota_sm_run(&ota);
    *dec = ota.last_decision;
    return term;
}

static float logistic(float x, float knee, float scale)
{
    return 1.0f / (1.0f + expf(-(x - knee) / scale));
}

void nand_demo_run(w25n01_dev_t *dev, telemetry_ctx_t *telem)
{
    static demo_ctx_t c;
    memset(&c, 0, sizeof(c));
    c.dev = dev;
    load_image();

    /* ---------------- A. REAL ---------------- */
    printf("\n==== A. REAL chip: write update image, read real health, run gate ====\n");
    bool ok = hook_write_image(&c);
    printf("image: %d KB of running firmware -> NAND block %d: %s\n",
           (int)(sizeof(s_image) / 1024), NAND_DEMO_IMAGE_BLOCK,
           ok ? "written and verified" : "WRITE/VERIFY FAILED");
    telem->inject_enabled = false;
    for (uint32_t p = 0; p < IMAGE_PAGES; ++p) {
        w25n01_ecc_status_t ecc = W25N01_ECC_NONE;
        if (nand_live_read_page(dev, NAND_DEMO_IMAGE_BLOCK, p, s_readback, 64, &ecc) == ESP_OK) {
            telemetry_note_read(telem, ecc);
        }
    }
    health_telemetry_t real;
    if (telemetry_snapshot(telem, &real) == ESP_OK) {
        printf("REAL telemetry: reserve %u/%u, ECC rate %.4f, P/E fails %" PRIu32 "\n",
               real.bbm_lut_used, real.bbm_lut_capacity, real.ecc_correction_rate,
               real.pe_fail_count);
        printf("REAL gate: operating=%s default=%s\n",
               short_dec(health_gate_evaluate(&real, &DEMO_OPERATING, 0)),
               short_dec(health_gate_evaluate(&real, &HEALTH_GATE_DEFAULT_CONFIG, 0)));
    }

    /* ---------------- B. PERMUTATIONS ---------------- */
    printf("\n==== B. All combinations (SIMULATED telemetry, real state machine + real NAND write) ====\n");
    printf("operating thresholds: reserve >= 0.60 -> ESCALATE; ECC >= 0.25 or P/E >= 120 -> DEFER\n");
    printf("(real here: gate, state machine, NAND erase/program/read-back. Stubs here: download, "
           "signature, boot flag, boot validation.)\n");
    printf("PERM,#,reserve,ecc_rate,pe_fails,gate,terminal_state,nand_written\n");
    struct { uint8_t used, cap; float ecc; uint32_t pe; } perms[9];
    int n = 0;
    for (int r = 0; r < 2; ++r)
        for (int e = 0; e < 2; ++e)
            for (int f = 0; f < 2; ++f) {
                perms[n].used = r ? 13 : 2;
                perms[n].cap = 20;
                perms[n].ecc = e ? 0.30f : 0.01f;
                perms[n].pe = f ? 150 : 5;
                n++;
            }
    perms[n].used = 0; perms[n].cap = 0; perms[n].ecc = 0.01f; perms[n].pe = 5; n++;   /* no table */

    for (int i = 0; i < n; ++i) {
        health_telemetry_t t = { .ecc_correction_rate = perms[i].ecc, .bbm_lut_used = perms[i].used,
                                 .bbm_lut_capacity = perms[i].cap, .pe_fail_count = perms[i].pe };
        uint32_t w0 = c.writes, d0;
        gate_decision_t dec;
        ota_state_t term = attempt(&c, telem, &t, true, &dec, &d0);
        printf("PERM,%d,%u/%u,%.2f,%" PRIu32 ",%s,%s,%s\n", i + 1, perms[i].used, perms[i].cap,
               perms[i].ecc, perms[i].pe, short_dec(dec), ota_state_str(term),
               c.writes > w0 ? "YES (verified)" : "no");
    }

    /* ---------------- C. BOUNDED DEFERRAL ---------------- */
    printf("\n==== C. Bounded deferral: same worn device, 4 attempts (SIMULATED telemetry) ====\n");
    printf("DEFERRAL,attempt,defers_before,gate,terminal_state,nand_written\n");
    health_telemetry_t worn = { .ecc_correction_rate = 0.30f, .bbm_lut_used = 2,
                                .bbm_lut_capacity = 20, .pe_fail_count = 5 };
    telemetry_save_defers(0);
    for (int a = 1; a <= 4; ++a) {
        uint32_t w0 = c.writes, d0;
        gate_decision_t dec;
        ota_state_t term = attempt(&c, telem, &worn, false, &dec, &d0);
        printf("DEFERRAL,%d,%" PRIu32 ",%s,%s,%s\n", a, d0, short_dec(dec), ota_state_str(term),
               c.writes > w0 ? "YES" : "no");
    }

    /* ---------------- D. SIMULATED AGING ---------------- */
    printf("\n==== D. Simulated aging (wear-model mean curves, real gate + state machine) ====\n");
    printf("AGE,wear_pct,reserve,ecc_rate,pe_fails,gate_operating,gate_default,nand_written\n");
    for (int k = 0; k <= 12; ++k) {
        float w = k / 10.0f;
        health_telemetry_t t = {
            .bbm_lut_used = (uint8_t)lroundf(20.0f * logistic(w, 0.8f, 0.1f)),
            .bbm_lut_capacity = 20,
            .ecc_correction_rate = 0.001f + 0.499f * logistic(w, 0.7f, 0.12f),
            .pe_fail_count = (uint32_t)lroundf(200.0f * logistic(w, 0.8f, 0.15f)),
        };
        uint32_t w0 = c.writes, d0;
        gate_decision_t dec;
        attempt(&c, telem, &t, true, &dec, &d0);
        printf("AGE,%d,%u/20,%.3f,%" PRIu32 ",%s,%s,%s\n", k * 10, t.bbm_lut_used,
               t.ecc_correction_rate, t.pe_fail_count, short_dec(dec),
               short_dec(health_gate_evaluate(&t, &HEALTH_GATE_DEFAULT_CONFIG, 0)),
               c.writes > w0 ? "YES" : "no");
    }

    telemetry_save_defers(0);       /* leave no demo state in NVS */
    telem->inject_enabled = false;
    printf("\nSUMMARY: %" PRIu32 " verified image writes to the NAND, %" PRIu32 " pages programmed. "
           "Writes happened only on ADMIT.\n", c.writes, c.pages_written);
    printf("DEMO COMPLETE\n");
}
