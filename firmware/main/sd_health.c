/*
 * sd_health.c -- SanDisk Industrial microSD health over CMD56. See sd_health.h.
 */
#include "sd_health.h"

#include <string.h>
#include "esp_log.h"
#include "esp_heap_caps.h"
#include "driver/sdmmc_host.h"
#include "sdmmc_cmd.h"

static const char *TAG = "sd_health";

#define SD_CMD56_GEN_CMD 56u

static sdmmc_card_t s_card;
static bool s_ready;

bool sd_health_parse_sandisk(const uint8_t *block, sd_health_sandisk_t *out)
{
    if (block == NULL || out == NULL) {
        return false;
    }
    if (!(block[0] == 0x44 && (block[1] == 0x53 || block[1] == 0x57))) {
        return false;
    }
    memset(out, 0, sizeof(*out));
    memcpy(out->manufacture_yymmdd, &block[2], 6);
    out->manufacture_yymmdd[6] = '\0';
    out->percent_used     = block[8];
    out->feature_revision = block[11];
    out->generation       = block[14];
    out->power_on_times   = ((uint32_t)block[24] << 16) | ((uint32_t)block[25] << 8) | block[26];
    memcpy(out->product, &block[49], 32);
    out->product[32] = '\0';
    return true;
}

void sd_health_to_telemetry(const sd_health_sandisk_t *h, health_telemetry_t *out)
{
    if (h == NULL || out == NULL) {
        return;
    }
    memset(out, 0, sizeof(*out));
    uint8_t used = h->percent_used;
    if (used > SD_HEALTH_PROXY_CAPACITY) {
        used = (uint8_t)SD_HEALTH_PROXY_CAPACITY;
    }
    out->bbm_lut_used        = used;
    out->bbm_lut_capacity    = (uint8_t)SD_HEALTH_PROXY_CAPACITY;
    out->ecc_correction_rate = 0.0f;
    out->pe_fail_count       = 0u;
}

esp_err_t sd_health_init(void)
{
    sdmmc_host_t host = SDMMC_HOST_DEFAULT();
    host.slot = SDMMC_HOST_SLOT_1;
    host.max_freq_khz = SDMMC_FREQ_DEFAULT;   /* 20 MHz; jumper wires dislike more */

    sdmmc_slot_config_t slot = SDMMC_SLOT_CONFIG_DEFAULT();
    slot.width = 1;
    /* Weak internal pull-ups only help; the 10 kOhm external resistors are still required. */
    slot.flags |= SDMMC_SLOT_FLAG_INTERNAL_PULLUP;

    esp_err_t err = sdmmc_host_init();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        ESP_LOGE(TAG, "sdmmc_host_init: %s", esp_err_to_name(err));
        return err;
    }
    err = sdmmc_host_init_slot(host.slot, &slot);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "sdmmc_host_init_slot: %s", esp_err_to_name(err));
        return err;
    }
    err = sdmmc_card_init(&host, &s_card);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "no card / card init failed: %s -- check wiring and pull-ups",
                 esp_err_to_name(err));
        return err;
    }
    sdmmc_card_print_info(stdout, &s_card);
    s_ready = true;
    return ESP_OK;
}

esp_err_t sd_health_read_sandisk(sd_health_sandisk_t *out)
{
    if (out == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    if (!s_ready) {
        return ESP_ERR_INVALID_STATE;
    }
    uint8_t *buf = heap_caps_calloc(1, SD_HEALTH_BLOCK_LEN, MALLOC_CAP_DMA);
    if (buf == NULL) {
        return ESP_ERR_NO_MEM;
    }

    sdmmc_command_t cmd = {
        .opcode     = SD_CMD56_GEN_CMD,
        .arg        = SD_HEALTH_SANDISK_CMD56_ARG,
        .flags      = SCF_CMD_ADTC | SCF_CMD_READ | SCF_RSP_R1,
        .data       = buf,
        .datalen    = SD_HEALTH_BLOCK_LEN,
        .buflen     = SD_HEALTH_BLOCK_LEN,
        .blklen     = SD_HEALTH_BLOCK_LEN,
        .timeout_ms = 1000,
    };
    esp_err_t err = sdmmc_host_do_transaction(s_card.host.slot, &cmd);
    if (err == ESP_OK) {
        err = cmd.error;
    }
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "CMD56 failed: %s (consumer cards usually reject it)",
                 esp_err_to_name(err));
    } else if (!sd_health_parse_sandisk(buf, out)) {
        ESP_LOGE(TAG, "CMD56 answered but signature is %02X %02X, expected 44 53/57 -- "
                      "not a SanDisk health-reporting card", buf[0], buf[1]);
        err = ESP_ERR_NOT_SUPPORTED;
    }
    heap_caps_free(buf);
    return err;
}
