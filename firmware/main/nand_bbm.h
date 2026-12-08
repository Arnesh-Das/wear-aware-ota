/*
 * nand_bbm.h -- bad-block management for the W25N01GV, host side.
 *
 * The chip has a 20-entry bad-block table (the "reserve") but does NOT fill it by itself:
 * the controller must notice a failing block and link it to a good spare with command A1h.
 * This module is that controller logic, as the storage software of a real product would do:
 *
 *   - at start-up: scan every block's factory bad-block marker and read the table,
 *   - keep a pool of spare blocks (NAND_BBM_SPARE_FIRST .. +NAND_BBM_SPARE_COUNT),
 *   - nand_bbm_retire(): when a block fails (P-FAIL, E-FAIL or an uncorrectable read), erase-
 *     check a spare, link failed -> spare with A1h, then RE-READ the table to confirm the
 *     link was stored. Returns ESP_ERR_NO_MEM once all 20 entries are used: from then on a
 *     failing block can no longer be replaced, which is the cliff the health gate guards.
 *
 * Links are permanent (the chip's table is non-volatile and entries cannot be freed).
 * The firmware never writes to a retired block again, so results do not depend on how the
 * chip redirects accesses to a linked block.
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include "esp_err.h"
#include "w25n01_driver.h"

#ifdef __cplusplus
extern "C" {
#endif

#define NAND_BBM_SPARE_FIRST 960   /* spares: blocks 960..979 (one per table entry)       */
#define NAND_BBM_SPARE_COUNT 20

typedef struct {
    w25n01_dev_t *dev;
    uint16_t lut_lba[W25N01_BBM_LUT_CAPACITY];  /* raw table words, as read with A5h   */
    uint16_t lut_pba[W25N01_BBM_LUT_CAPACITY];
    uint8_t  used;                               /* entries with the enable bit set     */
    uint32_t factory_bad_count;
    uint8_t  unusable[1024 / 8];                 /* bitmap: factory-bad or failed spare */
} nand_bbm_t;

/* Read the table; if scan_factory, also scan all 1024 blocks for factory markers (~0.3 s). */
esp_err_t nand_bbm_init(nand_bbm_t *bbm, w25n01_dev_t *dev, bool scan_factory);

/* Re-read the table from the chip (updates used / lut_*). */
esp_err_t nand_bbm_refresh(nand_bbm_t *bbm);

/* True if the block may be used for data: not factory-bad, not a failed spare, and not
 * already in the table as a retired (LBA) or replacement (PBA) block. */
bool nand_bbm_block_usable(const nand_bbm_t *bbm, uint32_t block);

/*
 * Retire a failed block: link it to the next good spare with A1h and verify the link.
 *   ESP_OK            linked; *spare_out = replacement block
 *   ESP_ERR_NO_MEM    reserve exhausted (20/20 used, or LUT-F set): cannot be remapped
 *   ESP_ERR_NOT_FOUND no good spare left in the spare range
 *   ESP_FAIL          the chip did not store the link (re-read table did not show it)
 */
esp_err_t nand_bbm_retire(nand_bbm_t *bbm, uint32_t failed_block, uint32_t *spare_out);

#ifdef __cplusplus
}
#endif
