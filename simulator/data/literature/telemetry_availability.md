# Wear-telemetry availability across SPI NAND parts

Which of the gate's three signals are exposed, at register level, by commodity SPI NAND
flash. This table is the evidence that the gate's telemetry needs are not W25N01GV-quirks:
all three signal *classes* are readable on the mainstream SPI NAND parts below, so the
framework generalizes across vendors. **NAND parts only** — see the one-line contrast at
the bottom for why NOR/managed flash is out of scope as a comparison.

| Signal (gate input) | Winbond W25N01GV | Micron MT29F (SPI NAND) | GigaDevice GD5F (SPI NAND) |
|---|---|---|---|
| **ECC status** (per-read correction activity) | SR3 (`0x0F`/`0xC0`), ECC0/ECC1 bits: none / corrected / uncorrectable / corrected-at-threshold | Status register (`0x0F`/`0xC0`), ECCS0/ECCS1 bits: none / corrected / uncorrectable / corrected-above-threshold | Status register (`0x0F`/`0xC0`), ECCS bits; some family members additionally report corrected-bit *count* |
| **Bad-block remap fullness** (cliff-edge signal) | On-chip BBM LUT, **20 entries**, host-readable via `0xA5` (Read BBM LUT); LUT-F "full" flag in SR3 | No on-chip remap LUT: bad-block management is host-side (FTL). Fullness equivalent = host count of factory + grown bad-block marks (readable from spare area) | No on-chip remap LUT on most family members: host-side BBM; grown-bad-block count maintained by the host from P_FAIL/E_FAIL history and spare-area marks |
| **P-FAIL / E-FAIL flags** (program/erase failure events) | SR3 P-FAIL (bit 3) / E-FAIL (bit 2) | Status register P_FAIL / E_FAIL bits | Status register P_FAIL / E_FAIL bits |

Reading of the table:

- **ECC status and P/E-fail flags are universal** across these vendors' SPI NAND status
  registers — the cheap-telemetry claim (RQ2) does not depend on Winbond.
- **The W25N01GV is unusually convenient** for the cliff-edge signal: its 20-entry remap
  LUT is on-chip and directly host-readable (`0xA5`), so `bbm_lut_used / 20` is a single
  SPI transaction. On MT29F/GD5F the *same quantity* (fraction of the bad-block budget
  consumed) is host-maintained by the FTL/driver rather than chip-reported — available,
  just accounted on the host. The gate consumes the fraction either way; only the
  collection mechanism differs.
- Verify exact bit positions and LUT-entry validity flags against the specific part's
  datasheet revision before flashing (noted in `w25n01_driver.c` as a
  confirm-on-silicon item).

**NOR / managed-flash contrast (one line):** NOR flash parts and managed devices
(eMMC-style) are a different class and are not comparison chips here — commodity SPI NOR
does not expose register-level wear telemetry (no ECC-activity bits, no bad-block
accounting, no P/E-fail flags), which is precisely why this framework targets raw NAND.

Sources: Winbond W25N01GV datasheet (status registers, BBM LUT command set);
Micron MT29F SPI NAND datasheet family (status register, internal ECC);
GigaDevice GD5F SPI NAND datasheet family (status register, ECC status encoding).
