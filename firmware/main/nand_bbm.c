/*
 * nand_bbm.c -- host-side bad-block management for the W25N01GV (see nand_bbm.h).
 */
#include "nand_bbm.h"

#include <string.h>
#include <inttypes.h>
#include "esp_log.h"
#include "nand_live.h"

static const char *TAG = "nand_bbm";

static void mark_unusable(nand_bbm_t *b, uint32_t block)
{
    if (block < 1024) b->unusable[block / 8] |= (uint8_t)(1u << (block % 8));
}

static bool is_marked(const nand_bbm_t *b, uint32_t block)
{
    return block >= 1024 || (b->unusable[block / 8] & (1u << (block % 8)));
}

static bool in_table(const nand_bbm_t *b, uint32_t block)
{
    for (int i = 0; i < W25N01_BBM_LUT_CAPACITY; ++i) {
        if (!(b->lut_lba[i] & 0x8000u)) continue;
        if ((b->lut_lba[i] & 0x3FFu) == block || (b->lut_pba[i] & 0x3FFu) == block) return true;
    }
    return false;
}

esp_err_t nand_bbm_refresh(nand_bbm_t *bbm)
{
    esp_err_t err = nand_live_read_lut(bbm->dev, bbm->lut_lba, bbm->lut_pba);
    if (err != ESP_OK) return err;
    uint8_t used = 0;
    for (int i = 0; i < W25N01_BBM_LUT_CAPACITY; ++i) {
        if (bbm->lut_lba[i] & 0x8000u) used++;
    }
    bbm->used = used;
    return ESP_OK;
}

esp_err_t nand_bbm_init(nand_bbm_t *bbm, w25n01_dev_t *dev, bool scan_factory)
{
    memset(bbm, 0, sizeof(*bbm));
    bbm->dev = dev;
    esp_err_t err = nand_bbm_refresh(bbm);
    if (err != ESP_OK) return err;

    if (scan_factory) {
        for (uint32_t blk = 0; blk < 1024; ++blk) {
            bool bad = false;
            if (nand_live_block_is_factory_bad(dev, blk, &bad) != ESP_OK) {
                ESP_LOGE(TAG, "marker read failed at block %" PRIu32, blk);
                return ESP_FAIL;
            }
            if (bad) {
                mark_unusable(bbm, blk);
                bbm->factory_bad_count++;
                ESP_LOGW(TAG, "block %" PRIu32 " carries a factory bad-block marker", blk);
            }
        }
    }
    ESP_LOGI(TAG, "init: reserve used %u/%d, factory-bad blocks %" PRIu32 "%s",
             bbm->used, W25N01_BBM_LUT_CAPACITY, bbm->factory_bad_count,
             scan_factory ? "" : " (not scanned)");
    return ESP_OK;
}

bool nand_bbm_block_usable(const nand_bbm_t *bbm, uint32_t block)
{
    return !is_marked(bbm, block) && !in_table(bbm, block);
}

esp_err_t nand_bbm_retire(nand_bbm_t *bbm, uint32_t failed_block, uint32_t *spare_out)
{
    esp_err_t err = nand_bbm_refresh(bbm);
    if (err != ESP_OK) return err;
    bool lut_full = false;
    w25n01_is_lut_full(bbm->dev, &lut_full);
    if (lut_full || bbm->used >= W25N01_BBM_LUT_CAPACITY) {
        return ESP_ERR_NO_MEM;
    }

    for (uint32_t s = NAND_BBM_SPARE_FIRST; s < NAND_BBM_SPARE_FIRST + NAND_BBM_SPARE_COUNT; ++s) {
        if (!nand_bbm_block_usable(bbm, s)) continue;

        /* A replacement must itself be good: erase it and check E-FAIL. */
        bool efail = false;
        if (nand_live_erase_block(bbm->dev, s, &efail) != ESP_OK || efail) {
            ESP_LOGW(TAG, "spare block %" PRIu32 " failed its erase check -- skipped", s);
            mark_unusable(bbm, s);
            continue;
        }

        uint8_t before = bbm->used;
        err = nand_live_bbm_link(bbm->dev, (uint16_t)failed_block, (uint16_t)s);
        if (err != ESP_OK) return err;

        /* Verify: the table must now hold failed -> s with the enable bit set. */
        if ((err = nand_bbm_refresh(bbm)) != ESP_OK) return err;
        for (int i = 0; i < W25N01_BBM_LUT_CAPACITY; ++i) {
            if ((bbm->lut_lba[i] & 0x8000u) && (bbm->lut_lba[i] & 0x3FFu) == failed_block &&
                (bbm->lut_pba[i] & 0x3FFu) == s && bbm->used == before + 1) {
                *spare_out = s;
                return ESP_OK;
            }
        }
        ESP_LOGE(TAG, "A1h sent for %" PRIu32 " -> %" PRIu32 " but the table does not show it "
                      "(used %u -> %u)", failed_block, s, before, bbm->used);
        return ESP_FAIL;
    }
    return ESP_ERR_NOT_FOUND;
}
