/*
 * nand_live.c -- raw W25N01GV page commands + the live-telemetry bring-up run.
 * Command formats: Winbond W25N01GV datasheet rev G (see nand_live.h).
 */
#include "nand_live.h"

#include <string.h>
#include <inttypes.h>
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "esp_rom_sys.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "health_gate.h"
#include "ota_state_machine.h"

static const char *TAG = "nand_live";

#define CMD_RESET          0xFF
#define CMD_WRITE_ENABLE   0x06
#define CMD_BLOCK_ERASE    0xD8
#define CMD_PROG_LOAD      0x02
#define CMD_PROG_EXECUTE   0x10
#define CMD_PAGE_READ      0x13
#define CMD_READ_DATA      0x03
#define CMD_BBM_LINK       0xA1

#define SR2_ECC_E          (1u << 4)
#define SR2_BUF            (1u << 3)

/* Upper bounds from the datasheet AC table, with margin. */
#define T_RESET_US         1000
#define T_READ_US          200
#define T_PROG_US          2000
#define T_ERASE_US         20000

/* == operational_gate_config() in simulator/src/simulate.py (same as host_ota.c). */
static const gate_config_t NAND_OPERATING_CONFIG = { 0.60f, 0.25f, 120, 3 };

/* One DMA-capable scratch buffer pair, big enough for a full page plus the command header. */
#define XFER_MAX (4 + W25N01_PAGE_DATA_BYTES)
static uint8_t *s_tx;
static uint8_t *s_rx;

static esp_err_t ensure_buffers(void)
{
    if (s_tx == NULL) s_tx = heap_caps_malloc(XFER_MAX, MALLOC_CAP_DMA | MALLOC_CAP_8BIT);
    if (s_rx == NULL) s_rx = heap_caps_malloc(XFER_MAX, MALLOC_CAP_DMA | MALLOC_CAP_8BIT);
    return (s_tx && s_rx) ? ESP_OK : ESP_ERR_NO_MEM;
}

/* Full-duplex transfer of `len` bytes from s_tx into s_rx (one /CS-low frame). */
static esp_err_t xfer(w25n01_dev_t *dev, size_t len)
{
    spi_transaction_t t;
    memset(&t, 0, sizeof(t));
    t.length = len * 8;
    t.tx_buffer = s_tx;
    t.rx_buffer = s_rx;
    return spi_device_polling_transmit(dev->spi, &t);
}

static esp_err_t send_cmd(w25n01_dev_t *dev, const uint8_t *bytes, size_t n)
{
    esp_err_t err = ensure_buffers();
    if (err != ESP_OK) return err;
    memcpy(s_tx, bytes, n);
    return xfer(dev, n);
}

static esp_err_t write_enable(w25n01_dev_t *dev)
{
    const uint8_t c = CMD_WRITE_ENABLE;
    return send_cmd(dev, &c, 1);
}

static esp_err_t write_sr(w25n01_dev_t *dev, uint8_t addr, uint8_t val)
{
    const uint8_t c[3] = { W25N01_CMD_WRITE_STATUS_REG, addr, val };
    return send_cmd(dev, c, sizeof(c));
}

/* Poll SR3 until BUSY clears. Returns the final SR3 in *sr3_out (may be NULL). */
static esp_err_t wait_ready(w25n01_dev_t *dev, uint32_t timeout_us, uint8_t *sr3_out)
{
    int64_t start = esp_timer_get_time();
    uint8_t sr3 = 0;
    for (;;) {
        esp_err_t err = w25n01_read_status_register(dev, W25N01_SR_STATUS, &sr3);
        if (err != ESP_OK) return err;
        if ((sr3 & W25N01_SR3_BUSY) == 0) break;
        if (esp_timer_get_time() - start > (int64_t)timeout_us) {
            ESP_LOGE(TAG, "chip still BUSY after %" PRIu32 " us (SR3=0x%02X)", timeout_us, sr3);
            return ESP_ERR_TIMEOUT;
        }
        esp_rom_delay_us(10);
    }
    if (sr3_out) *sr3_out = sr3;
    return ESP_OK;
}

static uint16_t page_addr(uint32_t block, uint32_t page)
{
    return (uint16_t)((block << 6) | (page & 0x3F));
}

static void log_regs(w25n01_dev_t *dev, const char *when)
{
    uint8_t s1 = 0, s2 = 0, s3 = 0;
    w25n01_read_status_register(dev, W25N01_SR_PROTECT, &s1);
    w25n01_read_status_register(dev, W25N01_SR_CONFIG, &s2);
    w25n01_read_status_register(dev, W25N01_SR_STATUS, &s3);
    ESP_LOGI(TAG, "%s: SR1(protect)=0x%02X SR2(config)=0x%02X SR3(status)=0x%02X "
                  "[ECC-E=%d BUF=%d LUT-F=%d]",
             when, s1, s2, s3, (s2 & SR2_ECC_E) ? 1 : 0, (s2 & SR2_BUF) ? 1 : 0,
             (s3 & W25N01_SR3_LUTF) ? 1 : 0);
}

esp_err_t nand_live_init(w25n01_dev_t *dev)
{
    esp_err_t err = ensure_buffers();
    if (err != ESP_OK) return err;

    const uint8_t rst = CMD_RESET;
    if ((err = send_cmd(dev, &rst, 1)) != ESP_OK) return err;
    esp_rom_delay_us(T_RESET_US);
    if ((err = wait_ready(dev, T_RESET_US, NULL)) != ESP_OK) return err;
    log_regs(dev, "after reset");

    /* Factory default sets BP[3:0] and TB, so every block is write-protected. Clear SR1. */
    if ((err = write_sr(dev, W25N01_SR_PROTECT, 0x00)) != ESP_OK) return err;

    /* ECC on, buffer-read mode (the -IG part powers up this way; set it explicitly anyway). */
    uint8_t s2 = 0;
    if ((err = w25n01_read_status_register(dev, W25N01_SR_CONFIG, &s2)) != ESP_OK) return err;
    uint8_t want = (uint8_t)(s2 | SR2_ECC_E | SR2_BUF);
    if (want != s2 && (err = write_sr(dev, W25N01_SR_CONFIG, want)) != ESP_OK) return err;

    log_regs(dev, "after unlock");
    uint8_t s1 = 0xFF;
    w25n01_read_status_register(dev, W25N01_SR_PROTECT, &s1);
    if (s1 & 0x7C) {
        ESP_LOGE(TAG, "block protection still set (SR1=0x%02X): tie the Click's WP pin to 3.3 V",
                 s1);
        return ESP_ERR_INVALID_STATE;
    }
    return ESP_OK;
}

/* Load page `pa` into the chip's data buffer (13h) and return SR3 afterwards. */
static esp_err_t page_data_read(w25n01_dev_t *dev, uint16_t pa, uint8_t *sr3)
{
    const uint8_t c[4] = { CMD_PAGE_READ, 0x00, (uint8_t)(pa >> 8), (uint8_t)pa };
    esp_err_t err = send_cmd(dev, c, sizeof(c));
    if (err != ESP_OK) return err;
    return wait_ready(dev, T_READ_US, sr3);
}

/* Read `len` bytes from the data buffer starting at `column` (03h, buffer mode). */
static esp_err_t read_buffer(w25n01_dev_t *dev, uint16_t column, uint8_t *out, size_t len)
{
    if (len > W25N01_PAGE_DATA_BYTES + 64) return ESP_ERR_INVALID_SIZE;
    esp_err_t err = ensure_buffers();
    if (err != ESP_OK) return err;
    memset(s_tx, 0, 4 + len);
    s_tx[0] = CMD_READ_DATA;
    s_tx[1] = (uint8_t)(column >> 8);
    s_tx[2] = (uint8_t)column;
    s_tx[3] = 0x00;  /* 8 dummy clocks */
    if ((err = xfer(dev, 4 + len)) != ESP_OK) return err;
    memcpy(out, s_rx + 4, len);
    return ESP_OK;
}

esp_err_t nand_live_block_is_factory_bad(w25n01_dev_t *dev, uint32_t block, bool *bad)
{
    /* Only the first SPARE byte is checked. Byte 0 of the data area also carries the factory
     * marker on a never-written chip, but it holds user data once a block has been programmed
     * (our own test patterns would then look "bad"). This firmware never writes the spare
     * area: Program Data Load (02h) leaves it at FFh. */
    uint8_t sr3 = 0, spare0 = 0xFF;
    esp_err_t err = page_data_read(dev, page_addr(block, 0), &sr3);
    if (err == ESP_OK) err = read_buffer(dev, W25N01_PAGE_DATA_BYTES, &spare0, 1);
    if (err == ESP_OK) *bad = (spare0 != 0xFF);
    return err;
}

esp_err_t nand_live_erase_block(w25n01_dev_t *dev, uint32_t block, bool *efail)
{
    esp_err_t err = write_enable(dev);
    if (err != ESP_OK) return err;
    uint16_t pa = page_addr(block, 0);
    const uint8_t c[4] = { CMD_BLOCK_ERASE, 0x00, (uint8_t)(pa >> 8), (uint8_t)pa };
    if ((err = send_cmd(dev, c, sizeof(c))) != ESP_OK) return err;
    uint8_t sr3 = 0;
    err = wait_ready(dev, T_ERASE_US, &sr3);
    if (efail) *efail = (sr3 & W25N01_SR3_EFAIL) != 0;
    return err;
}

esp_err_t nand_live_program_page(w25n01_dev_t *dev, uint32_t block, uint32_t page,
                                 const uint8_t *buf, size_t len, bool *pfail)
{
    if (len > W25N01_PAGE_DATA_BYTES) return ESP_ERR_INVALID_SIZE;
    esp_err_t err = ensure_buffers();
    if (err != ESP_OK) return err;
    if ((err = write_enable(dev)) != ESP_OK) return err;

    /* 02h: column 0, data. Resets the rest of the buffer to FFh. */
    s_tx[0] = CMD_PROG_LOAD;
    s_tx[1] = 0x00;
    s_tx[2] = 0x00;
    memcpy(s_tx + 3, buf, len);
    if ((err = xfer(dev, 3 + len)) != ESP_OK) return err;

    uint16_t pa = page_addr(block, page);
    const uint8_t c[4] = { CMD_PROG_EXECUTE, 0x00, (uint8_t)(pa >> 8), (uint8_t)pa };
    if ((err = send_cmd(dev, c, sizeof(c))) != ESP_OK) return err;
    uint8_t sr3 = 0;
    err = wait_ready(dev, T_PROG_US, &sr3);
    if (pfail) *pfail = (sr3 & W25N01_SR3_PFAIL) != 0;
    return err;
}

esp_err_t nand_live_read_page(w25n01_dev_t *dev, uint32_t block, uint32_t page,
                              uint8_t *buf, size_t len, w25n01_ecc_status_t *ecc)
{
    if (len > W25N01_PAGE_DATA_BYTES) return ESP_ERR_INVALID_SIZE;
    uint8_t sr3 = 0;
    esp_err_t err = page_data_read(dev, page_addr(block, page), &sr3);
    if (err != ESP_OK) return err;
    if (ecc) {
        *ecc = (w25n01_ecc_status_t)((((sr3 & W25N01_SR3_ECC1) ? 2u : 0u)) |
                                     ((sr3 & W25N01_SR3_ECC0) ? 1u : 0u));
    }
    return read_buffer(dev, 0, buf, len);
}

esp_err_t nand_live_read_lut(w25n01_dev_t *dev, uint16_t lba[20], uint16_t pba[20])
{
    esp_err_t err = ensure_buffers();
    if (err != ESP_OK) return err;
    const size_t n = 2 + 4 * W25N01_BBM_LUT_CAPACITY;
    memset(s_tx, 0, n);
    s_tx[0] = W25N01_CMD_READ_BBM_LUT;
    if ((err = xfer(dev, n)) != ESP_OK) return err;
    for (int i = 0; i < W25N01_BBM_LUT_CAPACITY; ++i) {
        const uint8_t *e = s_rx + 2 + 4 * i;
        lba[i] = (uint16_t)((e[0] << 8) | e[1]);
        pba[i] = (uint16_t)((e[2] << 8) | e[3]);
    }
    return ESP_OK;
}

void nand_live_dump_lut(w25n01_dev_t *dev)
{
    uint16_t lba[20], pba[20];
    if (nand_live_read_lut(dev, lba, pba) != ESP_OK) {
        ESP_LOGE(TAG, "bad-block table read failed");
        return;
    }
    int used = 0;
    for (int i = 0; i < W25N01_BBM_LUT_CAPACITY; ++i) {
        bool en = lba[i] & 0x8000u, inv = lba[i] & 0x4000u;
        if (en) used++;
        ESP_LOGI(TAG, "  LUT[%2d] LBA=0x%04X PBA=0x%04X  %s  (block %u -> %u)", i, lba[i],
                 pba[i], !en ? "free" : (inv ? "used, invalidated" : "used"),
                 (unsigned)(lba[i] & 0x3FF), (unsigned)(pba[i] & 0x3FF));
    }
    ESP_LOGI(TAG, "bad-block table: %d of %d entries used", used, W25N01_BBM_LUT_CAPACITY);
}

esp_err_t nand_live_bbm_link(w25n01_dev_t *dev, uint16_t lba_block, uint16_t pba_block)
{
    bool full = false;
    esp_err_t err = w25n01_is_lut_full(dev, &full);
    if (err != ESP_OK) return err;
    if (full) return ESP_ERR_NO_MEM;
    /* The datasheet does not list WEL for A1h; setting it first is harmless. */
    if ((err = write_enable(dev)) != ESP_OK) return err;
    const uint8_t c[5] = { CMD_BBM_LINK,
                           (uint8_t)(lba_block >> 8), (uint8_t)lba_block,
                           (uint8_t)(pba_block >> 8), (uint8_t)pba_block };
    if ((err = send_cmd(dev, c, sizeof(c))) != ESP_OK) return err;
    return wait_ready(dev, T_PROG_US, NULL);
}

/* ---- wear-stress hooks --------------------------------------------------------------- */

static bool ws_erase(void *user, uint32_t block)
{
    bool efail = false;
    return nand_live_erase_block((w25n01_dev_t *)user, block, &efail) == ESP_OK && !efail;
}

static bool ws_program(void *user, uint32_t block, uint32_t page, const uint8_t *buf, size_t len)
{
    bool pfail = false;
    return nand_live_program_page((w25n01_dev_t *)user, block, page, buf, len, &pfail) == ESP_OK
           && !pfail;
}

static bool ws_read(void *user, uint32_t block, uint32_t page, uint8_t *buf, size_t len)
{
    return nand_live_read_page((w25n01_dev_t *)user, block, page, buf, len, NULL) == ESP_OK;
}

wear_stress_ops_t nand_live_wear_ops(w25n01_dev_t *dev)
{
    wear_stress_ops_t ops = { .erase_block = ws_erase, .program_page = ws_program,
                              .read_page = ws_read, .user = dev };
    return ops;
}

/* ---- live-telemetry run -------------------------------------------------------------- */

static void fill_pattern(uint8_t *buf, uint32_t block, uint32_t page)
{
    for (size_t i = 0; i < W25N01_PAGE_DATA_BYTES; ++i) {
        buf[i] = (uint8_t)(i * 7u + page * 31u + block * 13u + 0x5Au);
    }
}

/* Read all pages of the test block: feeds the ECC window, returns pages whose data differ. */
static uint32_t read_back_block(w25n01_dev_t *dev, telemetry_ctx_t *telem, uint32_t block,
                                uint8_t *expect, uint8_t *got, uint32_t *read_errors)
{
    uint32_t mismatched = 0;
    for (uint32_t p = 0; p < W25N01_PAGES_PER_BLOCK; ++p) {
        w25n01_ecc_status_t ecc = W25N01_ECC_NONE;
        if (nand_live_read_page(dev, block, p, got, W25N01_PAGE_DATA_BYTES, &ecc) != ESP_OK) {
            (*read_errors)++;
            continue;
        }
        telemetry_note_read(telem, ecc);
        fill_pattern(expect, block, p);
        if (memcmp(expect, got, W25N01_PAGE_DATA_BYTES) != 0) mismatched++;
    }
    return mismatched;
}

static void report(w25n01_dev_t *dev, telemetry_ctx_t *telem, const char *tag,
                   uint32_t mismatched, uint32_t read_errors)
{
    health_telemetry_t t;
    if (telemetry_snapshot(telem, &t) != ESP_OK) {
        ESP_LOGE(TAG, "telemetry snapshot failed");
        return;
    }
    bool lutf = false;
    w25n01_is_lut_full(dev, &lutf);
    gate_decision_t g_def = health_gate_evaluate(&t, &HEALTH_GATE_DEFAULT_CONFIG, 0);
    gate_decision_t g_op = health_gate_evaluate(&t, &NAND_OPERATING_CONFIG, 0);
    /* One machine-readable line per sample (grep NANDTELEM on the PC). */
    printf("NANDTELEM,%s,%" PRIu64 ",%u,%u,%d,%.4f,%" PRIu32 ",%" PRIu32 ",%" PRIu32 ",%s,%s\n",
           tag, (uint64_t)(esp_timer_get_time() / 1000000), (unsigned)t.bbm_lut_used,
           (unsigned)t.bbm_lut_capacity, lutf ? 1 : 0, t.ecc_correction_rate,
           t.pe_fail_count, mismatched, read_errors,
           gate_decision_str(g_def), gate_decision_str(g_op));
}

void nand_live_run(w25n01_dev_t *dev, telemetry_ctx_t *telem, uint32_t test_block,
                   uint32_t period_ms)
{
    static uint8_t expect[W25N01_PAGE_DATA_BYTES];
    static uint8_t got[W25N01_PAGE_DATA_BYTES];

    ESP_LOGW(TAG, "RUN_NAND_LIVE: gate input is READ FROM THE W25N01GV CHIP (measured, not "
                  "injected).");
    nand_live_dump_lut(dev);

    /* Pick a test block that was not marked bad at the factory. */
    uint32_t block = test_block;
    for (int tries = 0; tries < 16; ++tries, ++block) {
        bool bad = true;
        if (nand_live_block_is_factory_bad(dev, block, &bad) == ESP_OK && !bad) break;
        ESP_LOGW(TAG, "block %" PRIu32 " is factory-marked bad -- skipping", block);
    }
    ESP_LOGI(TAG, "test block %" PRIu32 " (pages %" PRIu32 "..%" PRIu32 ")", block,
             block * 64, block * 64 + 63);

    /* 1. One erase + program cycle with a known pattern. */
    bool efail = false, any_pfail = false;
    int64_t t0 = esp_timer_get_time();
    esp_err_t err = nand_live_erase_block(dev, block, &efail);
    telemetry_note_erase_latency(telem, (uint32_t)(esp_timer_get_time() - t0));
    ESP_LOGI(TAG, "erase: %s, E-FAIL=%d, %" PRIu32 " us", esp_err_to_name(err), efail,
             telem->lat.erase_last_us);

    uint32_t prog_errors = 0;
    for (uint32_t p = 0; p < W25N01_PAGES_PER_BLOCK; ++p) {
        bool pfail = false;
        fill_pattern(expect, block, p);
        int64_t p0 = esp_timer_get_time();
        if (nand_live_program_page(dev, block, p, expect, sizeof(expect), &pfail) != ESP_OK) {
            prog_errors++;
        }
        telemetry_note_prog_latency(telem, (uint32_t)(esp_timer_get_time() - p0));
        any_pfail |= pfail;
    }
    telemetry_note_pe_result(telem, any_pfail, efail);
    ESP_LOGI(TAG, "programmed 64 pages: P-FAIL=%d, SPI/timeout errors=%" PRIu32
                  ", mean tPROG=%" PRIu32 " us",
             any_pfail, prog_errors, telemetry_prog_latency_avg_us(telem));

    /* 2. Read every page back: ECC status per page + data check. */
    uint32_t read_errors = 0;
    uint32_t mismatched = read_back_block(dev, telem, block, expect, got, &read_errors);
    ESP_LOGI(TAG, "read back 64 pages: data mismatches=%" PRIu32 ", read errors=%" PRIu32
                  ", ECC correction rate=%.4f",
             mismatched, read_errors, telemetry_ecc_rate(telem));
    if (mismatched == W25N01_PAGES_PER_BLOCK) {
        ESP_LOGE(TAG, "every page differs: check MOSI/MISO wiring and that WP/HLD are at 3.3 V");
    }

    /* 3. Gate on the measured telemetry, then one full PRE-WRITE state-machine pass. */
    printf("NANDTELEM,header,uptime_s,lut_used,lut_capacity,lut_full,ecc_rate,pe_fail_count,"
           "pages_mismatched,read_errors,gate_default,gate_operating\n");
    report(dev, telem, "initial", mismatched, read_errors);

    static ota_ctx_t ota;
    ota_sm_init(&ota, telem, &NAND_OPERATING_CONFIG);
    ota_state_t terminal = ota_sm_run(&ota);
    ESP_LOGI(TAG, "state machine on live chip telemetry: terminal=%s gate=%s (operating config)",
             ota_state_str(terminal), gate_decision_str(ota.last_decision));

    /* 4. Keep sampling: reads only, so this loop adds no wear. */
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(period_ms));
        read_errors = 0;
        mismatched = read_back_block(dev, telem, block, expect, got, &read_errors);
        report(dev, telem, "sample", mismatched, read_errors);
    }
}
