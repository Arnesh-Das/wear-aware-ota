/*
 * nand_age.c -- run-to-failure aging of the W25N01GV with bad-block management.
 */
#include "nand_age.h"

#include <stdio.h>
#include <string.h>
#include <inttypes.h>
#include "esp_log.h"
#include "esp_timer.h"
#include "nvs.h"

#include "nand_live.h"
#include "nand_bbm.h"
#include "health_gate.h"

static const char *TAG = "nand_age";

#define AGE_NVS_NS     "nandage"
#define AGE_NVS_KEY    "state"
#define AGE_MAGIC      0x41474533u   /* bump if age_state_t changes */
#define NO_BLOCK       0xFFFFu

/* == operational_gate_config() in simulator/src/simulate.py. */
static const gate_config_t AGE_OPERATING_CONFIG = { 0.60f, 0.25f, 120, 3 };

typedef struct {
    uint32_t magic;
    uint32_t pool_first, pool_count, slots;   /* run identity: must match the config     */
    uint32_t run_cycle;
    uint32_t next_pool;                       /* next pool index to hand out             */
    uint32_t retired;
    uint32_t uncorrectable_total;
    uint32_t finished;                        /* 1 once the run has ended                */
    uint16_t lba[NAND_AGE_MAX_SLOTS];
    uint32_t slot_cycles[NAND_AGE_MAX_SLOTS];
} age_state_t;

static esp_err_t save_state(const age_state_t *st)
{
    nvs_handle_t h;
    esp_err_t err = nvs_open(AGE_NVS_NS, NVS_READWRITE, &h);
    if (err != ESP_OK) return err;
    err = nvs_set_blob(h, AGE_NVS_KEY, st, sizeof(*st));
    if (err == ESP_OK) err = nvs_commit(h);
    nvs_close(h);
    return err;
}

static bool load_state(age_state_t *st)
{
    nvs_handle_t h;
    if (nvs_open(AGE_NVS_NS, NVS_READONLY, &h) != ESP_OK) return false;
    size_t len = sizeof(*st);
    esp_err_t err = nvs_get_blob(h, AGE_NVS_KEY, st, &len);
    nvs_close(h);
    return err == ESP_OK && len == sizeof(*st) && st->magic == AGE_MAGIC;
}

/* Hand out the next usable block from the pool, or NO_BLOCK. */
static uint16_t next_fresh_block(age_state_t *st, const nand_bbm_t *bbm)
{
    while (st->next_pool < st->pool_count) {
        uint32_t blk = st->pool_first + st->next_pool++;
        if (nand_bbm_block_usable(bbm, blk)) return (uint16_t)blk;
    }
    return NO_BLOCK;
}

static void fill_page(uint8_t *buf, uint32_t block, uint32_t page, uint32_t cycle)
{
    /* Changes every cycle so that, over time, every cell is programmed to 0. */
    uint8_t salt = (uint8_t)(cycle * 0x3Bu);
    for (size_t i = 0; i < W25N01_PAGE_DATA_BYTES; ++i) {
        buf[i] = (uint8_t)((i * 7u + page * 31u + block * 13u) ^ 0xA5u ^ salt);
    }
}

static void emit_row(const age_state_t *st, telemetry_ctx_t *telem, w25n01_dev_t *dev,
                     uint32_t unc_window)
{
    health_telemetry_t t;
    if (telemetry_snapshot(telem, &t) != ESP_OK) {
        printf("# WARNING telemetry snapshot failed at cycle %" PRIu32 "\n", st->run_cycle);
        return;
    }
    bool lutf = false;
    w25n01_is_lut_full(dev, &lutf);
    uint32_t oldest = 0;
    for (uint32_t s = 0; s < st->slots; ++s) {
        if (st->lba[s] != NO_BLOCK && st->slot_cycles[s] > oldest) oldest = st->slot_cycles[s];
    }
    int g_def = (int)health_gate_evaluate(&t, &HEALTH_GATE_DEFAULT_CONFIG, 0);
    int g_op = (int)health_gate_evaluate(&t, &AGE_OPERATING_CONFIG, 0);
    printf("%" PRIu32 ",%.6f,%u,%u,%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32
           ",%" PRIu32 ",%" PRIu32 ",%d,%" PRIu32 ",%d,%d\n",
           st->run_cycle, t.ecc_correction_rate, (unsigned)t.bbm_lut_used,
           (unsigned)t.bbm_lut_capacity, t.pe_fail_count,
           telemetry_prog_latency_avg_us(telem), telemetry_erase_latency_avg_us(telem),
           telem->lat.prog_max_us, telem->lat.erase_max_us,
           unc_window, st->retired, lutf ? 1 : 0, oldest, g_def, g_op);
}

/* One erase + program + read-back cycle of one block. Returns a failure reason or NULL. */
static const char *age_one_block(w25n01_dev_t *dev, telemetry_ctx_t *telem, uint32_t blk,
                                 uint32_t cycle, uint32_t *unc, uint32_t *mismatch)
{
    static uint8_t page[W25N01_PAGE_DATA_BYTES];
    static uint8_t rb[64];

    bool efail = false, pfail_any = false;
    int64_t t0 = esp_timer_get_time();
    esp_err_t err = nand_live_erase_block(dev, blk, &efail);
    telemetry_note_erase_latency(telem, (uint32_t)(esp_timer_get_time() - t0));
    if (err != ESP_OK) return "erase timeout/SPI error";

    for (uint32_t p = 0; p < W25N01_PAGES_PER_BLOCK && !efail; ++p) {
        bool pfail = false;
        fill_page(page, blk, p, cycle);
        int64_t p0 = esp_timer_get_time();
        err = nand_live_program_page(dev, blk, p, page, sizeof(page), &pfail);
        telemetry_note_prog_latency(telem, (uint32_t)(esp_timer_get_time() - p0));
        if (err != ESP_OK) return "program timeout/SPI error";
        pfail_any |= pfail;
    }

    uint32_t unc_here = 0;
    if (!efail) {
        for (uint32_t p = 0; p < W25N01_PAGES_PER_BLOCK; ++p) {
            w25n01_ecc_status_t ecc = W25N01_ECC_NONE;
            if (nand_live_read_page(dev, blk, p, rb, sizeof(rb), &ecc) != ESP_OK) {
                return "read timeout/SPI error";
            }
            telemetry_note_read(telem, ecc);
            if (ecc == W25N01_ECC_UNCORRECTED || ecc == W25N01_ECC_CORR_HIGH) {
                unc_here++;
            } else {
                /* ECC says the data is good: it must match what was written. */
                fill_page(page, blk, p, cycle);
                if (memcmp(page, rb, sizeof(rb)) != 0) (*mismatch)++;
            }
        }
    }
    *unc += unc_here;
    telemetry_note_pe_result(telem, pfail_any, efail);

    if (efail) return "E-FAIL";
    if (pfail_any) return "P-FAIL";
    if (unc_here) return "uncorrectable ECC";
    return NULL;
}

esp_err_t nand_age_run(const nand_age_cfg_t *cfg)
{
    if (cfg == NULL || cfg->slots == 0 || cfg->slots > NAND_AGE_MAX_SLOTS || cfg->sample_every == 0) {
        return ESP_ERR_INVALID_ARG;
    }
    w25n01_dev_t *dev = cfg->dev;
    telemetry_ctx_t *telem = cfg->telemetry;

    static nand_bbm_t bbm;
    esp_err_t err = nand_bbm_init(&bbm, dev, /*scan_factory=*/true);
    if (err != ESP_OK) return err;
    nand_live_dump_lut(dev);

    static age_state_t st;
    bool resumed = !cfg->fresh_start && load_state(&st) && st.pool_first == cfg->pool_first &&
                   st.pool_count == cfg->pool_count && st.slots == cfg->slots;
    if (!resumed) {
        memset(&st, 0, sizeof(st));
        st.magic = AGE_MAGIC;
        st.pool_first = cfg->pool_first;
        st.pool_count = cfg->pool_count;
        st.slots = cfg->slots;
        for (uint32_t s = 0; s < NAND_AGE_MAX_SLOTS; ++s) st.lba[s] = NO_BLOCK;
        for (uint32_t s = 0; s < cfg->slots; ++s) st.lba[s] = next_fresh_block(&st, &bbm);
        save_state(&st);
    }

    if (resumed && st.finished) {
        printf("# already finished at run cycle %" PRIu32 " (blocks retired %" PRIu32
               ", reserve used %u/20). Set NAND_AGE_FRESH_START only for a NEW chip.\n",
               st.run_cycle, st.retired, bbm.used);
        printf("# run complete\n");
        return ESP_OK;
    }

    /* ECC rate is reported per sample window: never let telemetry reset it mid-window. */
    telem->window = UINT32_MAX;
    telem->reads_total = 0;
    telem->reads_corrected = 0;
    telemetry_latency_reset(telem);

    printf("# W25N01GV accelerated wear with bad-block management. Pool blocks %" PRIu32
           "-%" PRIu32 ", %" PRIu32 " aged at a time, spares %d-%d. Reserve used at start %u/20, "
           "factory-bad blocks %" PRIu32 ".\n",
           cfg->pool_first, cfg->pool_first + cfg->pool_count - 1, cfg->slots,
           NAND_BBM_SPARE_FIRST, NAND_BBM_SPARE_FIRST + NAND_BBM_SPARE_COUNT - 1,
           bbm.used, bbm.factory_bad_count);
    printf("# ARMED: max %" PRIu32 " cycles, %s, resuming from run cycle %" PRIu32 "\n",
           cfg->max_cycles, resumed ? "resumed from NVS" : "new run", st.run_cycle);
    for (uint32_t s = 0; s < st.slots; ++s) {
        printf("# slot %" PRIu32 ": block %u, %" PRIu32 " cycles so far\n", s,
               (unsigned)st.lba[s], st.slot_cycles[s]);
    }
    printf("%s\n", NAND_AGE_CSV_HEADER);

    uint32_t unc_window = 0, mismatch_reported = 0;
    bool ended = false;   /* reserve exhausted or pool empty: the run cannot continue */
    for (;;) {
        if (cfg->max_cycles && st.run_cycle >= cfg->max_cycles) {
            printf("# stopped: reached max cycles %" PRIu32 "\n", cfg->max_cycles);
            break;
        }
        st.run_cycle++;

        uint32_t active = 0;
        bool stop = false;
        for (uint32_t s = 0; s < st.slots && !stop; ++s) {
            if (st.lba[s] == NO_BLOCK) continue;
            active++;
            uint32_t blk = st.lba[s];
            uint32_t mismatch = 0;
            const char *why = age_one_block(dev, telem, blk, st.run_cycle, &unc_window, &mismatch);
            st.slot_cycles[s]++;
            if (mismatch && mismatch_reported < 20) {
                mismatch_reported++;
                printf("# ANOMALY: block %" PRIu32 " cycle %" PRIu32 ": %" PRIu32 " page(s) read back "
                       "wrong although ECC reported OK -- check wiring\n", blk, st.run_cycle, mismatch);
            }
            if (why == NULL) continue;

            if (strstr(why, "timeout") || strstr(why, "SPI")) {
                /* A bus problem is not wear: report it and do not retire the block. */
                printf("# WARNING: %s on block %" PRIu32 " at cycle %" PRIu32 " (not counted as wear)\n",
                       why, blk, st.run_cycle);
                continue;
            }

            printf("# BLOCK FAILED: block %" PRIu32 " after %" PRIu32 " cycles (%s)\n",
                   blk, st.slot_cycles[s], why);
            uint32_t spare = 0;
            esp_err_t r = nand_bbm_retire(&bbm, blk, &spare);
            if (r == ESP_ERR_NO_MEM) {
                printf("# RESERVE EXHAUSTED: block %" PRIu32 " failed at run cycle %" PRIu32
                       " and cannot be remapped (20/20 used). On a real device this failure "
                       "would corrupt data or brick it.\n", blk, st.run_cycle);
                stop = true;
            } else if (r == ESP_OK) {
                st.retired++;
                printf("# RETIRED: block %" PRIu32 " -> spare %" PRIu32 " (A1h link verified), "
                       "reserve used %u/20\n", blk, spare, bbm.used);
            } else {
                st.retired++;
                printf("# WARNING: could not link block %" PRIu32 " (%s); dropped without a "
                       "reserve entry\n", blk, esp_err_to_name(r));
            }
            st.lba[s] = next_fresh_block(&st, &bbm);
            st.slot_cycles[s] = 0;
            if (st.lba[s] == NO_BLOCK) {
                printf("# slot %" PRIu32 ": no fresh blocks left in the pool\n", s);
            } else {
                printf("# slot %" PRIu32 ": continuing on fresh block %u\n", s, (unsigned)st.lba[s]);
            }
            /* Log the state right at the failure, not only at the next sample. */
            emit_row(&st, telem, dev, unc_window);
        }

        bool sample = (st.run_cycle % cfg->sample_every) == 0;
        if (sample || stop || active == 0) {
            emit_row(&st, telem, dev, unc_window);
            telem->reads_total = 0;
            telem->reads_corrected = 0;
            telemetry_latency_reset(telem);
            unc_window = 0;
            if (save_state(&st) != ESP_OK) ESP_LOGW(TAG, "could not save progress to NVS");
        }
        if (stop) { ended = true; break; }
        if (active == 0) {
            ended = true;
            printf("# stopped: every block in the pool has been retired\n");
            break;
        }
    }

    st.finished = ended ? 1 : 0;   /* a max-cycles stop can be continued by raising the limit */
    save_state(&st);
    printf("# totals: run cycles %" PRIu32 ", blocks retired %" PRIu32 ", reserve used %u/20\n",
           st.run_cycle, st.retired, bbm.used);
    nand_live_dump_lut(dev);
    printf("# run complete\n");
    return ESP_OK;
}
