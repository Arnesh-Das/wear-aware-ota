# ESP32 + W25N01GV hardware bring-up

This guide reflects the recorded NAND demonstration dated 27 November 2026. The corresponding condensed serial log is in `docs/hardware_runs/nand_demo_2026-11-27.txt` at the repository root.

## Tested setup recorded in the log

- ESP32 DevKit V1, ESP32-D0WD-V3 (revision 3.1)
- MikroElektronika Flash 5 Click (MIKROE-3780) carrying a Winbond W25N01GV raw NAND device
- ESP-IDF v5.5.5
- SPI clock: 10 MHz

Recorded wiring:

| Flash 5 Click signal | ESP32 connection |
|---|---|
| SDI | GPIO23 |
| SDO | GPIO19 |
| SCK | GPIO18 |
| CS | GPIO5 |
| VCC | 3V3 |
| GND | GND |
| WP | 3V3 |
| HLD | 3V3 |

Check the board/module pinout and electrical compatibility before connecting hardware. Do not assume the wiring applies to a different ESP32 board or NAND breakout.

## Build and flash

Open an ESP-IDF v5.5.5 terminal, then run from this directory:

```bash
idf.py set-target esp32
idf.py build
idf.py -p COM7 flash monitor
```

Replace `COM7` with the serial port assigned to your ESP32.

The current source selects `RUN_NAND_DEMO 1` in `main/main.c`. The firmware checks the NAND JEDEC ID, initializes/unlocks the chip, runs the 15-vector gate parity self-test, and executes the NAND demonstration. The recorded JEDEC ID was `EF AA 21`.

## What the recorded demo proves

- The ESP32 communicated with the W25N01GV over SPI.
- The chip's real telemetry was read: 0/20 bad-block LUT entries used, ECC correction rate 0.0000, and zero P/E failures.
- The gate returned ADMIT for that real, healthy telemetry.
- A 16 KB image was erased/programmed to a NAND block and read back successfully.
- Injected telemetry was then used to exercise DEFER and ESCALATE decisions and bounded deferral behaviour. Those telemetry values were not physically produced by a worn chip.

This is not a W25N01GV run-to-failure ageing test. The simulated ageing section uses a wear-model curve as input to the real gate/state machine and NAND write path.

## Safety warning

The firmware contains additional modes for live telemetry, wear stress, and bad-block management. Some options can permanently consume bad-block reserve entries or repeatedly erase/program NAND blocks. Do not enable them casually, and do not use a device containing data you need.

The default configuration and exact run mode are defined by the macros near the top of `main/main.c`. Review those macros and the relevant implementation before changing modes.
