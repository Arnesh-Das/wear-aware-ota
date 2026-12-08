/*
 * main.c -- app entry; wires the storage-health-aware OTA demo together.
 *
 * Boot sequence:
 *   1. init NVS (telemetry P/E-fail counter lives here),
 *   2. init the SPI bus + W25N01GV telemetry layer,
 *   3. run the gate parity self-test (must pass before we trust the gate),
 *   4. init telemetry, then EITHER run the OTA state machine once (demo) OR run the
 *      accelerated-wear stress harness to collect chip logs (set RUN_WEAR_STRESS).
 *
 * Reference firmware: targets ESP-IDF on an ESP32 that BOOTS FROM INTERNAL FLASH; the
 * W25N01GV is the OTA *target* storage (partition B). Not compiled in this repo.
 */
#include <stdio.h>
#include "esp_log.h"
#include "esp_err.h"
#include "nvs_flash.h"
#include "driver/spi_master.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "w25n01_driver.h"
#include "telemetry.h"
#include "health_gate.h"
#include "health_score.h"
#include "boot_health.h"
#include "ota_state_machine.h"
#include "ota_secure.h"
#include "wear_stress.h"
#include "sd_health.h"
#include "host_ota.h"
#include "nand_live.h"
#include "nand_age.h"
#include "nand_demo.h"

static const char *TAG = "main";

/* Flip to 1 to AGE THE W25N01GV until it wears out (nand_age.c), with bad-block
 * management (nand_bbm.c): a block that fails is linked to a spare with A1h, using one entry
 * of the chip's 20-entry reserve, and a fresh block takes its place. Stops when a block fails
 * with the reserve already full, when the pool runs out, or at NAND_AGE_MAX_CYCLES.
 * Capture with: python tools/capture_wear_run.py --port COM7 --out w25n01_age_run1.csv
 * DESTRUCTIVE for the aged blocks; the A1h links are permanent. */
#define RUN_WEAR_STRESS 0
#define NAND_AGE_POOL_FIRST 900      /* aged blocks come from 900..959                    */
#define NAND_AGE_POOL_COUNT 60
#define NAND_AGE_BLOCKS 2            /* aged together; each adds ~0.14 s per run cycle    */
#define NAND_AGE_MAX_CYCLES 0        /* 0 = run until the reserve is exhausted            */
#define WEAR_STRESS_SAMPLE_EVERY 50
/* 1 = ignore saved progress and start counting from 0. Only for a NEW chip: on a chip that
 * was already aged, the cycle counts would then be wrong. */
#define NAND_AGE_FRESH_START 0

/* Set to 1 to run a REAL secure OTA against OTA_UPDATE_URL: TLS fetch, manifest-first
 * verification (SHA-256 + ECDSA + anti-rollback + RFC 3161), health gate, then write.
 * Requires Wi-Fi to be up and firmware/main/certs/ to hold the right trust roots.
 * Leave at 0 for the offline demo below. */
#define RUN_SECURE_OTA 0
#define OTA_UPDATE_URL "https://updates.example.invalid/firmware.signed.bin"

/* No W25N01GV NAND attached? Keep this 1: the OTA demo then runs the real gate + PRE-WRITE
 * state machine over INJECTED telemetry, so ADMIT / DEFER / ESCALATE can be shown on a bare
 * ESP32. Set to 0 once the NAND chip is wired to read live telemetry instead. */
#define DEMO_NO_NAND 1

/* Stage 1 hardware: SanDisk Industrial microSD on the SDMMC slot (wiring in
 * HARDWARE_BRINGUP.md). Set to 1 to run the real gate on the card's OWN reported health.
 * That value is "percent of life used" -- a write-volume PROXY, not the spare-block reserve
 * the gate is designed around. Takes priority over DEMO_NO_NAND. */
#define RUN_SD_HEALTH 0

/* Host-fed telemetry: the laptop sends storage health (for example its NVMe SSD's real
 * SMART/health log, via tools/storage_health_gate.py) over the USB serial port, and the full
 * OTA state machine runs on it. The host picks the write target per request: 2 = the laptop's
 * own drive (the board drives each step and the host writes the A/B slot files on the measured
 * SSD), 1 = the ESP32's own partition B, 0 = no write. Takes priority over RUN_SD_HEALTH and
 * DEMO_NO_NAND. */
#define RUN_HOST_TELEMETRY 1

/* Live chip telemetry: W25N01GV on a MikroElektronika Flash 5 Click, wired per
 * HARDWARE_BRINGUP.md. Erases + programs one test block, reads it back, then reads the
 * bad-block table, ECC status and P/E-fail flags FROM THE CHIP and runs the gate on them.
 * Prints NANDTELEM lines every NAND_SAMPLE_PERIOD_MS. Takes priority over RUN_HOST_TELEMETRY. */
#define RUN_NAND_LIVE 0

/* One-minute demonstration of EVERY gate outcome on the real W25N01GV (nand_demo.c): real
 * image write + real health read, then all 8 reserve/ECC/P-E combinations, bounded deferral
 * and simulated aging through the real state machine (telemetry labelled SIMULATED).
 * Takes priority over every other mode except RUN_SECURE_OTA. */
#define RUN_NAND_DEMO 1
#define NAND_TEST_BLOCK 980          /* not in the aging pool, spares or NAND_FILL_LUT_TO range */
#define NAND_SAMPLE_PERIOD_MS 10000

/* PERMANENT, opt-in only. With RUN_NAND_LIVE 1, add bad-block links with command A1h until
 * the chip's table holds this many entries (max 20). The entries can never be freed, so the
 * reserve is used up BY COMMAND, not by wear -- say so in any result. 12 of 20 = 0.60 reaches
 * the operating ESCALATE threshold; 16 reaches the default one. Leave at 0 otherwise. */
#define NAND_FILL_LUT_TO 0

/* Does the selected mode talk to the W25N01GV? Only then is the JEDEC ID checked, so the
 * no-NAND demo and the microSD mode still boot on a bare board. */
#define NEEDS_NAND (RUN_SECURE_OTA || RUN_WEAR_STRESS || RUN_NAND_LIVE || RUN_NAND_DEMO || \
                    (!RUN_HOST_TELEMETRY && !RUN_SD_HEALTH && !DEMO_NO_NAND))

#define SPI_HOST_USED SPI2_HOST   /* HSPI; pins per w25n01_driver.h */

static esp_err_t init_spi_bus(void)
{
    spi_bus_config_t buscfg = {
        .mosi_io_num = W25N01_PIN_MOSI,
        .miso_io_num = W25N01_PIN_MISO,
        .sclk_io_num = W25N01_PIN_CLK,
        .quadwp_io_num = -1,
        .quadhd_io_num = -1,
        .max_transfer_sz = 4096,
    };
    return spi_bus_initialize(SPI_HOST_USED, &buscfg, SPI_DMA_CH_AUTO);
}

void app_main(void)
{
    /* 1. NVS. */
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ESP_ERROR_CHECK(nvs_flash_init());
    }

    /* 1b. Post-write validation accounting, as early as possible: this reads the reset
     * reason before anything here has a chance to crash, so a boot loop caused by a bad
     * image is counted rather than masked. */
    ESP_ERROR_CHECK(boot_health_init());

    /* 2. SPI + telemetry layer. */
    ESP_ERROR_CHECK(init_spi_bus());
    static w25n01_dev_t nand;
    ESP_ERROR_CHECK(w25n01_telemetry_init(&nand, SPI_HOST_USED));
#if NEEDS_NAND
    if (w25n01_check_jedec_id(&nand) != ESP_OK) {
        ESP_LOGE(TAG, "W25N01GV not detected -- fix wiring (HARDWARE_BRINGUP.md) before trusting "
                      "any gate decision. Halting.");
        while (1) { vTaskDelay(pdMS_TO_TICKS(1000)); }
    }
    /* Reset, then clear the factory write-protect bits so erase/program are accepted. */
    if (nand_live_init(&nand) != ESP_OK) {
        ESP_LOGE(TAG, "W25N01GV init/unlock failed -- see log above. Halting.");
        while (1) { vTaskDelay(pdMS_TO_TICKS(1000)); }
    }
#endif

    /* 3. Gate parity self-test -- refuse to proceed if the C gate has drifted. */
    if (!health_gate_selftest()) {
        ESP_LOGE(TAG, "GATE PARITY SELF-TEST FAILED -- halting (do not ship)");
        while (1) { vTaskDelay(pdMS_TO_TICKS(1000)); }
    }

    /* 4. Telemetry context. */
    static telemetry_ctx_t telem;
    ESP_ERROR_CHECK(telemetry_init(&telem, &nand, /*rolling_window=*/256));

    /* 5. We are up: clear the abnormal-reset counter so this image is considered healthy.
     * Anything that crashes before this point leaves the counter incremented, and three
     * such boots in a row make boot_health_check() veto the image (-> ROLLBACK). */
    boot_health_mark_boot_ok();

#if RUN_SECURE_OTA
    /* Full secure update: TLS fetch -> manifest verification -> gate -> write -> validate.
     * Nothing is written to flash until the gate ADMITs, so a forged, stale, or replayed
     * image costs one small HTTPS request and zero P/E cycles. */
    ESP_LOGI(TAG, "starting secure OTA from %s", OTA_UPDATE_URL);
    static ota_secure_ctx_t secure;
    ESP_ERROR_CHECK(ota_secure_init(&secure, OTA_UPDATE_URL));

    static ota_ctx_t ota;
    ota_sm_init(&ota, &telem, &HEALTH_GATE_DEFAULT_CONFIG);
    ota_secure_attach(&secure, &ota);

    ota_state_t terminal = ota_sm_run(&ota);
    ESP_LOGI(TAG, "secure OTA finished: terminal=%s gate=%s verify=%d boot=%d",
             ota_state_str(terminal), gate_decision_str(ota.last_decision),
             ota.last_verify_error, ota.last_boot_verdict);
    if (terminal == OTA_COMMIT) {
        /* Advance the freshness anchors only now: committing earlier would let a failed
         * install permanently lock the device out of retrying this version. */
        ESP_ERROR_CHECK(ota_secure_commit(&secure));
    }
    ota_secure_free(&secure);
#elif RUN_NAND_DEMO
    nand_demo_run(&nand, &telem);
#elif RUN_WEAR_STRESS
    nand_age_cfg_t age = {
        .dev = &nand,
        .telemetry = &telem,
        .pool_first = NAND_AGE_POOL_FIRST,
        .pool_count = NAND_AGE_POOL_COUNT,
        .slots = NAND_AGE_BLOCKS,
        .sample_every = WEAR_STRESS_SAMPLE_EVERY,
        .max_cycles = NAND_AGE_MAX_CYCLES,
        .fresh_start = NAND_AGE_FRESH_START,
    };
    esp_err_t age_err = nand_age_run(&age);
    ESP_LOGI(TAG, "aging run ended: %s", esp_err_to_name(age_err));
#elif RUN_NAND_LIVE
#if NAND_FILL_LUT_TO > 0
    {
        uint8_t used = 0;
        ESP_ERROR_CHECK(w25n01_read_bbm_lut_used(&nand, &used));
        ESP_LOGW(TAG, "NAND_FILL_LUT_TO=%d: PERMANENTLY adding bad-block links %u..%d "
                      "(reserve consumed by command, not by wear). Starting in 10 s -- unplug "
                      "now to cancel.", NAND_FILL_LUT_TO, (unsigned)used, NAND_FILL_LUT_TO - 1);
        vTaskDelay(pdMS_TO_TICKS(10000));
        /* Link i maps logical block 1023-i to physical block 1003-i: blocks 984..1023 are
         * never used by this firmware, and stay clear of NAND_TEST_BLOCK. */
        for (int i = used; i < NAND_FILL_LUT_TO && i < W25N01_BBM_LUT_CAPACITY; ++i) {
            esp_err_t e = nand_live_bbm_link(&nand, (uint16_t)(1023 - i), (uint16_t)(1003 - i));
            ESP_LOGW(TAG, "  link %d: block %d -> %d : %s", i, 1023 - i, 1003 - i,
                     esp_err_to_name(e));
            if (e != ESP_OK) break;
        }
    }
#endif
    nand_live_run(&nand, &telem, NAND_TEST_BLOCK, NAND_SAMPLE_PERIOD_MS);   /* never returns */
#elif RUN_HOST_TELEMETRY
    ESP_LOGW(TAG, "RUN_HOST_TELEMETRY: gate input comes from the host PC over serial (laptop SSD "
                  "health). Waiting for requests.");
    host_ota_run(&telem);   /* never returns */
#elif RUN_SD_HEALTH
    /* Real device-reported health -> real gate. Only the telemetry SOURCE differs from the
     * shipping path; health_gate.c and the PRE-WRITE state machine are unchanged. */
    ESP_LOGW(TAG, "RUN_SD_HEALTH: gate input is the microSD card's self-reported PERCENT LIFE "
                  "USED (write-volume PROXY), not the spare-block reserve. ECC rate and P/E "
                  "failures are not reported by the card and are passed as 0.");
    if (sd_health_init() != ESP_OK) {
        ESP_LOGE(TAG, "microSD init failed -- see HARDWARE_BRINGUP.md Stage 1. Halting.");
        while (1) { vTaskDelay(pdMS_TO_TICKS(1000)); }
    }
    sd_health_sandisk_t sd;
    err = sd_health_read_sandisk(&sd);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "health read failed (%s). Halting.", esp_err_to_name(err));
        while (1) { vTaskDelay(pdMS_TO_TICKS(1000)); }
    }
    ESP_LOGI(TAG, "card health: product='%s' manufactured=%s percent_used=%u "
                  "feature_rev=0x%02X generation=%u power_on_times=%u",
             sd.product, sd.manufacture_yymmdd, (unsigned)sd.percent_used,
             (unsigned)sd.feature_revision, (unsigned)sd.generation,
             (unsigned)sd.power_on_times);

    health_telemetry_t sd_t;
    sd_health_to_telemetry(&sd, &sd_t);
    telemetry_inject(&telem, &sd_t);

    health_observation_t obs;
    health_observation_init(&obs);
    health_observation_set(&obs, HS_STORAGE_LIFE_USED, (float)sd.percent_used);
    ESP_LOGI(TAG, "health score H=%.3f (storage-life signal only)",
             health_score_compute(&obs, NULL));

    static ota_ctx_t ota;
    ota_sm_init(&ota, &telem, &HEALTH_GATE_DEFAULT_CONFIG);
    ota_state_t terminal = ota_sm_run(&ota);
    ESP_LOGI(TAG, "SD_HEALTH: terminal=%s gate=%s (ESCALATE threshold: %.0f%% life used)",
             ota_state_str(terminal), gate_decision_str(ota.last_decision),
             HEALTH_GATE_DEFAULT_CONFIG.lut_escalate_frac * 100.0f);
#elif DEMO_NO_NAND
    /* No W25N01GV attached: drive the real gate + PRE-WRITE state machine over a table of
     * INJECTED telemetry snapshots. Everything except the telemetry SOURCE is the shipping
     * code path -- same gate logic, same [PRE-WRITE] ordering, same bounded-defer counter. */
    ESP_LOGW(TAG, "DEMO_NO_NAND: no NAND chip -- telemetry is INJECTED (synthetic). "
                  "Gate logic + PRE-WRITE ordering are the real firmware path.");
    const struct { const char *name; health_telemetry_t t; } scenarios[] = {
        { "healthy device (expect ADMIT)",
          { .ecc_correction_rate = 0.01f, .bbm_lut_used = 2,  .bbm_lut_capacity = 20, .pe_fail_count = 5   } },
        { "elevated ECC rate (expect DEFER)",
          { .ecc_correction_rate = 0.30f, .bbm_lut_used = 6,  .bbm_lut_capacity = 20, .pe_fail_count = 40  } },
        { "high P/E-fail count (expect DEFER)",
          { .ecc_correction_rate = 0.00f, .bbm_lut_used = 8,  .bbm_lut_capacity = 20, .pe_fail_count = 260 } },
        { "bad-block reserve near exhaustion (expect ESCALATE)",
          { .ecc_correction_rate = 0.05f, .bbm_lut_used = 19, .bbm_lut_capacity = 20, .pe_fail_count = 120 } },
    };
    for (size_t i = 0; i < sizeof(scenarios) / sizeof(scenarios[0]); ++i) {
        ESP_LOGI(TAG, "--- scenario %u/%u: %s ---",
                 (unsigned)(i + 1), (unsigned)(sizeof(scenarios) / sizeof(scenarios[0])),
                 scenarios[i].name);
        telemetry_inject(&telem, &scenarios[i].t);
        /* Each scenario is an independent device: clear the persisted deferral count so
         * one scenario's DEFER does not carry into the next (or into a later real run). */
        telemetry_save_defers(0);
        static ota_ctx_t ota;
        ota_sm_init(&ota, &telem, &HEALTH_GATE_DEFAULT_CONFIG);
        ota_state_t terminal = ota_sm_run(&ota);
        ESP_LOGI(TAG, "    -> terminal=%s  gate=%s",
                 ota_state_str(terminal), gate_decision_str(ota.last_decision));
    }

    /* Bounded-deferral demonstration: the SAME worn-but-not-cliff telemetry is admitted no
     * longer than max_defers times, then promoted to ESCALATE -- a worn device cannot skip
     * patches forever. Calls the pure gate directly with a rising defer counter. */
    ESP_LOGI(TAG, "--- bounded deferral (max_defers=%u) ---",
             (unsigned)HEALTH_GATE_DEFAULT_CONFIG.max_defers);
    const health_telemetry_t worn = {
        .ecc_correction_rate = 0.05f, .bbm_lut_used = 2, .bbm_lut_capacity = 20, .pe_fail_count = 0
    };
    for (uint32_t d = 0; d <= HEALTH_GATE_DEFAULT_CONFIG.max_defers + 1; ++d) {
        gate_decision_t g = health_gate_evaluate(&worn, &HEALTH_GATE_DEFAULT_CONFIG, d);
        ESP_LOGI(TAG, "    defers_so_far=%u -> %s", (unsigned)d, gate_decision_str(g));
    }
    telemetry_save_defers(0);   /* leave no demo state behind in NVS */
    ESP_LOGI(TAG, "DEMO_NO_NAND complete: the health gate ran on real ESP32 hardware.");
#else
    /* OTA demo: one update attempt through the gated state machine (reads live NAND). */
    static ota_ctx_t ota;
    ota_sm_init(&ota, &telem, &HEALTH_GATE_DEFAULT_CONFIG);
    ota_state_t terminal = ota_sm_run(&ota);
    ESP_LOGI(TAG, "OTA attempt finished in terminal state: %s (gate said %s)",
             ota_state_str(terminal), gate_decision_str(ota.last_decision));
#endif

    while (1) {
        vTaskDelay(pdMS_TO_TICKS(5000));
    }
}
