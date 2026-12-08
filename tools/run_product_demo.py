#!/usr/bin/env python3
"""Full demo of the laptop as a self-updating device, one scenario after another.

  1. release v1 -> install                       (measured health -> ADMIT -> COMMIT)
  2. release v2 -> install                       (new image, other slot -> COMMIT)
  3. release v3, one bit flipped in transit      (signature/integrity check -> ABORT, no write)
  4. old release v1 offered again                (anti-rollback -> ABORT, no write)
  5. release v4 with a broken app                (written, fails boot check -> ROLLBACK to v2)
  6. release v5, SIMULATED worn drive (spare 30%) (gate -> ESCALATE, no write)
  7. release v5, SIMULATED media errors 130, x4   (DEFER, DEFER, DEFER, ESCALATE; count kept on device)
  8. release v5, measured health again           (ADMIT -> COMMIT; deferral count cleared)

Health is always read from the drive that holds the device storage (checked). Rows 6 and 7
replace the measured values with simulated ones and say so.

    python tools/run_product_demo.py --fresh     # wipe ota_server/ and ota_target/ first
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from device_agent import DEVICE, Device, update     # noqa: E402
from make_release import SERVER, make_release        # noqa: E402


def slots_digest(device: Device) -> str:
    parts = []
    for s in ("a", "b"):
        p = device.slot_path(s)
        parts.append(f"{s}:{hashlib.sha256(p.read_bytes()).hexdigest()[:8] if p.exists() else 'empty'}")
    return " ".join(parts)


def scenario(n: int, title: str) -> None:
    print()
    print("=" * 100)
    print(f"SCENARIO {n}: {title}")
    print("=" * 100)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fresh", action="store_true", help="start from an empty server and device")
    args = ap.parse_args()

    if args.fresh:
        for p in list(SERVER.glob("release_v*.signed.bin")) + list(DEVICE.glob("slot_*.signed.bin")) \
                + list(DEVICE.glob("device_state.*")):
            p.unlink()

    dev = Device()
    results = []

    scenario(1, "first release, measured health")
    v1 = make_release()
    results.append(("1 install v1 (measured)", update(dev, v1)))

    scenario(2, "next release (image changed: version, build time, build id)")
    results.append(("2 install v2 (measured)", update(dev, make_release())))

    scenario(3, "tampered download")
    before = slots_digest(dev)
    results.append(("3 tampered v3", update(dev, make_release(), tamper=True)))
    print(f"  slots before {before} | after {slots_digest(dev)}  (unchanged = nothing written)")

    scenario(4, "rollback attack: genuine but old release v1 offered again")
    before = slots_digest(dev)
    results.append(("4 replay old v1", update(dev, v1)))
    print(f"  slots before {before} | after {slots_digest(dev)}  (unchanged = nothing written)")

    scenario(5, "signed release whose app is broken")
    results.append(("5 broken v4", update(dev, make_release(broken=True))))

    scenario(6, "SIMULATED worn drive: available spare 30% (reserve 70% used)")
    v5 = make_release()
    before = slots_digest(dev)
    results.append(("6 v5, spare 30% (sim)", update(dev, v5, what_if_spare=30)))
    print(f"  slots before {before} | after {slots_digest(dev)}  (unchanged = nothing written)")

    scenario(7, "SIMULATED media errors 130 (above the defer threshold), four attempts")
    for i in range(4):
        print(f"  --- attempt {i + 1} (a fresh Device() each time: the count is read back from the device) ---")
        dev = Device()
        results.append((f"7.{i + 1} v5, 130 errors (sim)", update(dev, v5, what_if_media_errors=130)))

    scenario(8, "same release, measured health again")
    dev = Device()
    results.append(("8 install v5 (measured)", update(dev, v5)))

    print()
    print("=" * 100)
    print("SUMMARY")
    for name, result in results:
        print(f"  {name:28s} -> {result}")
    print(f"  device now: active slot {dev.state['active']}, installed v{dev.state['installed_version']}, "
          f"defers_so_far {dev.state['defers_so_far']}")
    print("  booting the active slot:")
    dev.boot(dev.state["active"])


if __name__ == "__main__":
    main()
