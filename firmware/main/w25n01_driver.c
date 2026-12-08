/*
 * w25n01_driver.c -- telemetry-layer implementation for the W25N01GV.
 *
 * Reference firmware. Targets ESP-IDF (esp32) but is not compiled in this repo (no
 * toolchain/hardware on hand). The bulk page read/program/erase path is the official
 * `spi_nand_flash` component; here we only issue the small raw SPI transactions needed
 * to read status registers and the bad-block LUT.
 */
#include "w25n01_driver.h"

#include <string.h>
#include "esp_log.h"

static const char *TAG = "w25n01";

esp_err_t w25n01_telemetry_init(w25n01_dev_t *dev, spi_host_device_t host)
{
    if (dev == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    spi_device_interface_config_t devcfg = {
        .clock_speed_hz = W25N01_SPI_HZ,      /* see w25n01_driver.h */
        .mode = 0,                           /* SPI mode 0 */
        .spics_io_num = W25N01_PIN_CS,
        .queue_size = 4,
        .command_bits = 0,
        .address_bits = 0,
    };
    esp_err_t err = spi_bus_add_device(host, &devcfg, &dev->spi);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "spi_bus_add_device failed: %s", esp_err_to_name(err));
    }
    return err;
}

/* Full-duplex helper: send tx[0..len), receive into rx[0..len). */
static esp_err_t spi_xfer(w25n01_dev_t *dev, const uint8_t *tx, uint8_t *rx, size_t len)
{
    spi_transaction_t t;
    memset(&t, 0, sizeof(t));
    t.length = len * 8;
    t.tx_buffer = tx;
    t.rx_buffer = rx;
    return spi_device_polling_transmit(dev->spi, &t);
}

esp_err_t w25n01_check_jedec_id(w25n01_dev_t *dev)
{
    if (dev == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    /* 0x9F <dummy> then manufacturer, device ID high, device ID low. */
    uint8_t tx[5] = { W25N01_CMD_JEDEC_ID, 0x00, 0x00, 0x00, 0x00 };
    uint8_t rx[5] = { 0 };
    esp_err_t err = spi_xfer(dev, tx, rx, sizeof(tx));
    if (err != ESP_OK) {
        return err;
    }
    if (rx[2] != W25N01_JEDEC_MFR || rx[3] != W25N01_JEDEC_DEV_HI || rx[4] != W25N01_JEDEC_DEV_LO) {
        const char *hint = (rx[2] == 0xFF && rx[3] == 0xFF) ? "MISO floating / chip unpowered"
                         : (rx[2] == 0x00 && rx[3] == 0x00) ? "MISO shorted low / CS not reaching chip"
                         : "wrong part or miswired";
        ESP_LOGE(TAG, "JEDEC ID %02X %02X %02X, expected EF AA 21 (%s)", rx[2], rx[3], rx[4], hint);
        return ESP_ERR_NOT_FOUND;
    }
    ESP_LOGI(TAG, "JEDEC ID EF AA 21 -- W25N01GV detected");
    return ESP_OK;
}

esp_err_t w25n01_read_status_register(w25n01_dev_t *dev, uint8_t reg_addr, uint8_t *out)
{
    if (dev == NULL || out == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    /* 0x0F <reg_addr> <dummy> -> third byte is the register value. */
    uint8_t tx[3] = { W25N01_CMD_READ_STATUS_REG, reg_addr, 0x00 };
    uint8_t rx[3] = { 0 };
    esp_err_t err = spi_xfer(dev, tx, rx, sizeof(tx));
    if (err == ESP_OK) {
        *out = rx[2];
    }
    return err;
}

esp_err_t w25n01_read_ecc_status(w25n01_dev_t *dev, w25n01_ecc_status_t *out)
{
    uint8_t sr3 = 0;
    esp_err_t err = w25n01_read_status_register(dev, W25N01_SR_STATUS, &sr3);
    if (err != ESP_OK) {
        return err;
    }
    uint8_t ecc = ((sr3 & W25N01_SR3_ECC1) ? 2u : 0u) | ((sr3 & W25N01_SR3_ECC0) ? 1u : 0u);
    *out = (w25n01_ecc_status_t)ecc;
    return ESP_OK;
}

esp_err_t w25n01_read_pe_fail_flags(w25n01_dev_t *dev, bool *program_failed, bool *erase_failed)
{
    uint8_t sr3 = 0;
    esp_err_t err = w25n01_read_status_register(dev, W25N01_SR_STATUS, &sr3);
    if (err != ESP_OK) {
        return err;
    }
    if (program_failed) *program_failed = (sr3 & W25N01_SR3_PFAIL) != 0;
    if (erase_failed)   *erase_failed   = (sr3 & W25N01_SR3_EFAIL) != 0;
    return ESP_OK;
}

esp_err_t w25n01_is_lut_full(w25n01_dev_t *dev, bool *full)
{
    uint8_t sr3 = 0;
    esp_err_t err = w25n01_read_status_register(dev, W25N01_SR_STATUS, &sr3);
    if (err != ESP_OK) {
        return err;
    }
    if (full) *full = (sr3 & W25N01_SR3_LUTF) != 0;
    return ESP_OK;
}

esp_err_t w25n01_read_bbm_lut_used(w25n01_dev_t *dev, uint8_t *used)
{
    if (dev == NULL || used == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    /* 0xA5 <1 dummy> then 20 entries of {LBA(2), PBA(2)} = 80 bytes (datasheet rev L, 8.2.8). */
    uint8_t tx[2 + 4 * W25N01_BBM_LUT_CAPACITY];
    uint8_t rx[2 + 4 * W25N01_BBM_LUT_CAPACITY];
    memset(tx, 0, sizeof(tx));
    memset(rx, 0, sizeof(rx));
    tx[0] = W25N01_CMD_READ_BBM_LUT;

    esp_err_t err = spi_xfer(dev, tx, rx, sizeof(tx));
    if (err != ESP_OK) {
        return err;
    }

    uint8_t count = 0;
    for (int i = 0; i < W25N01_BBM_LUT_CAPACITY; ++i) {
        const uint8_t *entry = &rx[2 + i * 4];
        uint16_t lba = ((uint16_t)entry[0] << 8) | entry[1];
        /* LBA[15] = enable, LBA[14] = invalid. 00 = free; 10 = valid link; 11 = link that was
         * enabled and later invalidated. Both 10 and 11 have used up a slot, so count bit 15. */
        if (lba & 0x8000u) {
            count++;
        }
    }
    *used = count;
    return ESP_OK;
}
