"""Host-side mirror of firmware/main/sd_health.c (SanDisk CMD56 health block).

Field offsets come from sdmon (github.com/Ognian/sdmon, src/sdmon.c). Keep this file and
sd_health_parse_sandisk() / sd_health_to_telemetry() in sync.

Usage:
    python tools/sd_health_parse.py dump.bin   # a raw 512-byte CMD56 answer
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

BLOCK_LEN = 512
PROXY_CAPACITY = 100


@dataclass(frozen=True)
class SanDiskHealth:
    manufacture_yymmdd: str
    percent_used: int
    feature_revision: int
    generation: int
    power_on_times: int
    product: str


def parse_sandisk(block: bytes) -> SanDiskHealth | None:
    """Parse a CMD56 answer. None if the signature is not 0x44 0x53 / 0x44 0x57."""
    if len(block) < BLOCK_LEN:
        raise ValueError(f"expected {BLOCK_LEN} bytes, got {len(block)}")
    if not (block[0] == 0x44 and block[1] in (0x53, 0x57)):
        return None
    return SanDiskHealth(
        manufacture_yymmdd=block[2:8].decode("ascii", errors="replace"),
        percent_used=block[8],
        feature_revision=block[11],
        generation=block[14],
        power_on_times=int.from_bytes(block[24:27], "big"),
        product=block[49:81].split(b"\x00", 1)[0].decode("ascii", errors="replace"),
    )


def to_telemetry(h: SanDiskHealth) -> dict:
    """Gate input as a PROXY: percent used out of 100; ECC and P/E failures not reported."""
    return {
        "ecc_correction_rate": 0.0,
        "bbm_lut_used": min(h.percent_used, PROXY_CAPACITY),
        "bbm_lut_capacity": PROXY_CAPACITY,
        "pe_fail_count": 0,
    }


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    h = parse_sandisk(Path(argv[1]).read_bytes()[:BLOCK_LEN])
    if h is None:
        print("signature mismatch: not a SanDisk health-reporting card")
        return 1
    print(h)
    print("gate input (proxy):", to_telemetry(h))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
