/*
 * nand_live.h -- raw page commands + live-telemetry bring-up for the W25N01GV
 * (MikroElektronika Flash 5 Click, MIKROE-3780, chip W25N01GVZEIG).
 *
 * w25n01_driver.c only READS health (status registers, bad-block table). This module adds
 * the few commands needed to exercise the chip so those health readings mean something:
 * reset, unlock, block erase, page program, page read, and (opt-in only) the bad-block
 * "swap" command 0xA1 that writes a link into the chip's 20-entry table.
 *
 * Command formats follow the Winbond W25N01GV datasheet, revision G (docs/datasheets/):
 *   FFh reset (tRST <= 500 us)        06h write enable
 *   1Fh <SR addr> <value>             write status register
 *   D8h <dummy> <PA15-8> <PA7-0>      block erase      (tBE <= 10 ms)
 *   02h <CA15-8> <CA7-0> <data...>    program data load (resets buffer to FFh)
 *   10h <dummy> <PA15-8> <PA7-0>      program execute  (tPP <= 700 us)
 *   13h <dummy> <PA15-8> <PA7-0>      page data read   (tRD <= 60 us with ECC)
 *   03h <CA15-8> <CA7-0> <dummy> ...  read data (buffer mode, BUF = 1)
 *   A1h <LBA15-8> <LBA7-0> <PBA15-8> <PBA7-0>  add a bad-block link (PERMANENT, tPP)
 * PA = page address: PA[15:6] = block (0..1023), PA[5:0] = page in block (0..63).
 */
#pragma once

#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include "esp_err.h"
#include "w25n01_driver.h"
#include "telemetry.h"
#include "wear_stress.h"

#ifdef __cplusplus
extern "C" {
#endif

#define W25N01_PAGE_DATA_BYTES   2048
#define W25N01_PAGES_PER_BLOCK   64
#define W25N01_BLOCKS            1024

/* Reset the chip, unlock every block (SR1 = 0; factory default locks the whole array) and
 * make sure ECC is on and buffer-read mode is selected (SR2 ECC-E = 1, BUF = 1).
 * Logs SR1/SR2/SR3 before and after. Call once after the JEDEC check. */
esp_err_t nand_live_init(w25n01_dev_t *dev);

/* Factory bad-block check: the first spare-area byte of page 0 is non-FFh on a block that
 * was bad when shipped. Such a block must never be erased (erasing removes the
 * marker). Sets *bad. */
esp_err_t nand_live_block_is_factory_bad(w25n01_dev_t *dev, uint32_t block, bool *bad);

/* Erase one block. Returns ESP_OK if the chip finished; *efail is the chip's E-FAIL flag. */
esp_err_t nand_live_erase_block(w25n01_dev_t *dev, uint32_t block, bool *efail);

/* Program up to 2048 bytes into one page (column 0). *pfail is the chip's P-FAIL flag. */
esp_err_t nand_live_program_page(w25n01_dev_t *dev, uint32_t block, uint32_t page,
                                 const uint8_t *buf, size_t len, bool *pfail);

/* Read up to 2048 bytes from one page (column 0). *ecc is the chip's ECC result for it. */
esp_err_t nand_live_read_page(w25n01_dev_t *dev, uint32_t block, uint32_t page,
                              uint8_t *buf, size_t len, w25n01_ecc_status_t *ecc);

/* Read the 20 raw bad-block-table entries (A5h). LBA bit 15 = link enabled, bit 14 = link
 * invalidated, bits 9:0 = block. */
esp_err_t nand_live_read_lut(w25n01_dev_t *dev, uint16_t lba[20], uint16_t pba[20]);

/* Print all 20 bad-block-table entries (raw LBA/PBA words and their state). */
void nand_live_dump_lut(w25n01_dev_t *dev);

/* PERMANENT: add one LBA -> PBA link to the chip's bad-block table with command A1h.
 * The 20 table entries can never be freed again. Used only by the opt-in reserve-fill
 * demonstration in main.c (NAND_FILL_LUT_TO). */
esp_err_t nand_live_bbm_link(w25n01_dev_t *dev, uint16_t lba_block, uint16_t pba_block);

/* Erase/program/read hooks for the wear-stress harness, bound to this chip. */
wear_stress_ops_t nand_live_wear_ops(w25n01_dev_t *dev);

/*
 * The live-telemetry run (main.c, RUN_NAND_LIVE):
 *   1. erase test_block, program its 64 pages with a known pattern, read every page back
 *      (feeds the rolling ECC rate; checks the data; P-FAIL/E-FAIL feed the NVS counter),
 *   2. read the bad-block table, take a telemetry snapshot, run the gate with both the
 *      default and the operating thresholds, then one full PRE-WRITE state-machine pass,
 *   3. every period_ms afterwards: re-read the 64 pages (reads only, no wear) and print
 *      one line starting "NANDTELEM," that a PC can log.
 * Never returns.
 */
void nand_live_run(w25n01_dev_t *dev, telemetry_ctx_t *telem, uint32_t test_block,
                   uint32_t period_ms);

#ifdef __cplusplus
}
#endif
