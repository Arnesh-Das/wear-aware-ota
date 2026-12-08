idf_component_register(
    SRCS
        "main.c"
        "w25n01_driver.c"
        "telemetry.c"
        "health_gate.c"          # parity-locked with simulator/src/gate.py -- do not edit lightly
        "health_score.c"         # graded score; deliberately NOT part of the gate contract
        "boot_health.c"          # post-write COMMIT/ROLLBACK vetoes
        "rfc3161.c"              # RFC 3161 trusted-timestamp verification
        "image_verify.c"         # SHA-256 + ECDSA + anti-rollback + freshness
        "ota_transport.c"        # TLS fetch (manifest first)
        "ota_secure.c"           # production hook set for the state machine
        "ota_state_machine.c"
        "wear_stress.c"
        "sd_health.c"            # Stage 1: microSD self-reported health over CMD56
        "host_ota.c"             # host-fed telemetry (laptop SSD) + real partition-B write
        "nand_live.c"            # W25N01GV raw page commands + live chip telemetry run
        "nand_bbm.c"             # bad-block management: retire failed blocks to spares (A1h)
        "nand_age.c"             # run-to-failure aging of the W25N01GV, CSV over serial
        "nand_demo.c"            # every gate outcome on the real chip (one-minute demo)
    INCLUDE_DIRS "."
    REQUIRES
        driver          # spi_master
        nvs_flash       # persistent P/E-fail counter + freshness anchors
        esp_partition
        app_update      # esp_ota_ops: boot partition selection
        esp_http_client # TLS transport for the OTA image
        esp-tls
        mbedtls         # SHA-256, ECDSA, X.509, ASN.1 (RFC 3161)
        esp_timer       # tProg / erase latency measurement
        sdmmc           # card init + CMD56 health query
        esp_driver_sdmmc
        esp_driver_uart # host request line on UART0
        bootloader_support # esp_image_verify for the image integrity check
    EMBED_TXTFILES
        # Trust roots, compiled in. Regenerate with tools/gen_keys.py; the private half of
        # vendor_pub.pem must never live in this repository.
        "certs/vendor_pub.pem"
        "certs/tsa_root.pem"
        "certs/server_root.pem"
)
