#!/usr/bin/env python3
"""Device side: the laptop as a self-updating device with a storage-health gate.

The laptop reads the health of ITS OWN drive (the NVMe SSD that holds the update slots) and
updates ITSELF. One update attempt follows the same states, in the same order, as the firmware
state machine (firmware/main/ota_state_machine.c):

  DOWNLOADING       fetch the signed release (HTTPS or the local server folder) into RAM
  VERIFY_SIGNATURE  integrity (SHA-256), ECDSA P-256 signature, anti-rollback, RFC 3161
                    timestamp -- tools/verify_image.py, same checks as image_verify.c.
                    A reject here writes nothing.
  HEALTH_GATE       read this drive's NVMe health log and run the gate (simulator/src/gate.py,
                    the Python twin of health_gate.c, tied by the 15 shared test vectors).
                    DEFER and ESCALATE write nothing; the deferral count is stored on the device.
  WRITE_PARTITION_B write the signed image into the inactive slot (A/B), flushed to the drive
  SET_BOOT_FLAG     switch the active slot (atomic replace of the device state file)
  REBOOT            "boot" the new slot: secure-boot check (verify the stored image again),
                    then run the application from it
  VALIDATE_BOOT     the application must start and report the expected version; otherwise
                    ROLLBACK to the previous slot
  COMMIT            record the installed version, clear the deferral count

Device storage: <repo>/ota_target (must be on the measured drive; checked).

Where releases come from:
  --https OWNER/REPO   the newest release of a public GitHub repo, over HTTPS (TLS certificate
                       checked against the system trust store). The vendor laptop publishes with
                       tools/make_release.py --publish OWNER/REPO. Two-laptop setup:
                       docs/two_laptop_setup.md.
  (default)            the newest file in <repo>/ota_server, a local folder (offline fallback)

The device needs only the vendor PUBLIC key (firmware/main/certs/vendor_pub.pem). It never
imports the vendor tools, and it warns if the vendor private key is present on this machine.

    python tools/device_agent.py --https OWNER/fyp-ota-releases
    python tools/device_agent.py                        # newest release in ota_server/
    python tools/device_agent.py --release ota_server/release_v1.signed.bin
    python tools/device_agent.py --boot                 # run the active slot
    python tools/device_agent.py --what-if-spare 30     # SIMULATED worn drive
    python tools/device_agent.py --tamper               # flip one byte after download
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import storage_health_gate as shg                       # noqa: E402  (also puts simulator/ on sys.path)
from verify_image import VerifyError, verify_blob       # noqa: E402
from src.gate import health_gate_evaluate               # noqa: E402
from src.simulate import operational_gate_config        # noqa: E402

DEVICE = shg.REPO / "ota_target"
SERVER = shg.REPO / "ota_server"                         # local fallback "server" folder
VENDOR_PRIVATE_KEY = TOOLS / "private" / "vendor_priv.pem"


def local_releases() -> list[Path]:
    """Releases in the local server folder, oldest first."""
    found = [(int(m.group(1)), p) for p in SERVER.glob("release_v*.signed.bin")
             if (m := re.fullmatch(r"release_v(\d+)\.signed\.bin", p.name))]
    return [p for _, p in sorted(found)]


def fetch_https(repo: str) -> tuple[str, bytes]:
    """Download the newest signed release of a public GitHub repo over HTTPS.

    TLS is Python's default context: the server certificate must chain to the system trust
    store and match the host name, or the download fails. TLS protects the transfer; the
    ECDSA signature checked afterwards is what the device actually trusts."""
    ctx = ssl.create_default_context()
    api = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(api, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": "fyp-device-agent"})
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=30) as r:
            meta = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise SystemExit(f"{repo}: no published release found (is the repo public and has the "
                             "vendor published one?)") from None
        raise
    assets = [a for a in meta.get("assets", [])
              if re.fullmatch(r"release_v\d+\.signed\.bin", a["name"])]
    if not assets:
        raise SystemExit(f"latest release '{meta.get('tag_name')}' of {repo} has no release_v*.signed.bin asset")
    asset = assets[0]
    req = urllib.request.Request(asset["browser_download_url"], headers={"User-Agent": "fyp-device-agent"})
    with urllib.request.urlopen(req, context=ctx, timeout=60) as r:
        blob = r.read()
        host = urllib.parse.urlparse(r.geturl()).hostname
    print(f"  fetched {asset['name']} ({len(blob)} bytes) from release '{meta['tag_name']}' of {repo} "
          f"over HTTPS (final host {host}, certificate verified)")
    return asset["name"], blob


class Device:
    """The device's persistent state: active slot, installed version, deferral count."""

    def __init__(self, root: Path = DEVICE):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.state_file = root / "device_state.json"
        self.state = (json.loads(self.state_file.read_text()) if self.state_file.exists()
                      else {"active": "a", "installed_version": 0, "defers_so_far": 0})

    def save(self) -> None:
        tmp = self.state_file.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(self.state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_file)            # atomic: old or new state, never half

    def slot_path(self, slot: str) -> Path:
        return self.root / f"slot_{slot}.signed.bin"

    def inactive(self) -> str:
        return "b" if self.state["active"] == "a" else "a"

    def boot(self, slot: str, expect_version: int | None = None, log=print) -> bool:
        """Secure boot of one slot: verify the stored image, then run the application."""
        path = self.slot_path(slot)
        if not path.exists():
            log(f"    boot slot {slot}: empty")
            return False
        try:
            version, body = verify_blob(path.read_bytes(), log=lambda s: None)
        except VerifyError as e:
            log(f"    boot slot {slot}: secure-boot check FAILED ({e})")
            return False
        if expect_version is not None and version != expect_version:
            log(f"    boot slot {slot}: holds v{version}, expected v{expect_version}")
            return False
        run = subprocess.run([sys.executable, "-I", "-"], input=body, capture_output=True, timeout=30)
        out = run.stdout.decode(errors="replace").strip()
        log(f"    boot slot {slot}: signature OK, app says: \"{out}\" (exit code {run.returncode})")
        return run.returncode == 0 and f"v{version} " in out


def read_own_health(device: Device) -> tuple[int, dict]:
    disk = shg.volume_disk_number(device.root)
    return disk, shg.read_windows_nvme(disk)


def update(device: Device, release: Path | tuple[str, bytes], tamper: bool = False,
           what_if_spare: int | None = None, what_if_media_errors: int | None = None) -> str:
    """One update attempt. `release` is a local file, or (name, bytes) already fetched over HTTPS."""
    cfg = operational_gate_config()
    say = print
    say(f"  device: active slot {device.state['active']}, installed v{device.state['installed_version']}, "
        f"stored defers_so_far {device.state['defers_so_far']}")

    if isinstance(release, Path):
        name, blob, source = release.name, bytearray(release.read_bytes()), "the local server folder"
    else:
        name, blob, source = release[0], bytearray(release[1]), "HTTPS"
    say("  [DOWNLOADING]      " + f"{name} from {source} ({len(blob)} bytes, into RAM)")
    if tamper:
        blob[-100] ^= 0x01
        say("                     ATTACK: one bit of the body flipped in transit")

    say("  [VERIFY_SIGNATURE] checks before anything is written:")
    try:
        version, _ = verify_blob(bytes(blob), stored_version=device.state["installed_version"],
                                 log=lambda s: say("    " + s.strip()))
    except VerifyError as e:
        say(f"    REJECTED: {e}")
        say("  -> ABORT: nothing written, no P/E cycles spent")
        return "ABORT"

    disk, health = read_own_health(device)
    simulated = what_if_spare is not None or what_if_media_errors is not None
    if what_if_spare is not None:
        health = dict(health, available_spare=what_if_spare)
    if what_if_media_errors is not None:
        health = dict(health, media_errors=what_if_media_errors)
    t = shg.to_telemetry(health)
    decision = health_gate_evaluate(t, cfg, device.state["defers_so_far"])
    decision = getattr(decision, "value", str(decision)).replace("GATE_", "")
    say(f"  [HEALTH_GATE]      own drive PhysicalDrive{disk} ({health['model']}): "
        f"spare {health['available_spare']}%, media errors {health['media_errors']}"
        f"{'   <-- SIMULATED values, not measured' if simulated else '   (measured)'}")
    say(f"                     reserve used {t.bbm_lut_used}/{t.bbm_lut_capacity}, operating config "
        f"(escalate at {cfg.lut_escalate_frac:.2f}, defer at {cfg.pe_defer_threshold} errors, "
        f"max {cfg.max_defers} defers), defers so far {device.state['defers_so_far']} -> {decision}")
    if decision == "DEFER":
        device.state["defers_so_far"] += 1
        device.save()
        say(f"  -> DEFERRED: nothing written; defers_so_far saved on the device = {device.state['defers_so_far']}")
        return "DEFERRED"
    if decision == "ESCALATE":
        say("  -> ESCALATED: nothing written; operator alerted (fleet-controller notification)")
        return "ESCALATED"

    before = health
    slot, previous = device.inactive(), device.state["active"]
    path = device.slot_path(slot)
    with open(path, "wb") as f:
        f.write(blob)
        f.flush()
        os.fsync(f.fileno())
    say(f"  [WRITE_PARTITION_B] wrote {len(blob)} bytes to {path} (inactive slot {slot}), flushed to the drive")

    device.state["active"] = slot
    device.save()
    say(f"  [SET_BOOT_FLAG]    active slot {previous} -> {slot}")

    say("  [REBOOT]           booting the new slot:")
    if not device.boot(slot, expect_version=version):
        device.state["active"] = previous
        device.save()
        say(f"  [VALIDATE_BOOT]    FAILED -> ROLLBACK: active slot back to {previous}, "
            f"still v{device.state['installed_version']}")
        device.boot(previous)
        return "ROLLBACK"

    device.state["installed_version"] = version
    device.state["defers_so_far"] = 0
    device.save()
    say(f"  [VALIDATE_BOOT]    OK -> COMMIT: installed v{version}, defers_so_far cleared")
    if not simulated:
        _, after = read_own_health(device)
        say(f"  own drive after the update (measured again): spare {before['available_spare']}% -> "
            f"{after['available_spare']}%, used {before['percentage_used']}% -> {after['percentage_used']}%, "
            f"media errors {before['media_errors']} -> {after['media_errors']}, data units written "
            f"+{after['data_units_written'] - before['data_units_written']} "
            "(1 unit = 512,000 bytes; includes other Windows writes)")
    return "COMMIT"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--https", metavar="OWNER/REPO", help="fetch the newest release from this GitHub repo")
    ap.add_argument("--release", type=Path, help="a local release file (default: newest in ota_server/)")
    ap.add_argument("--boot", action="store_true", help="only boot (run) the active slot")
    ap.add_argument("--tamper", action="store_true", help="flip one bit after download")
    ap.add_argument("--what-if-spare", type=int, help="SIMULATED available spare %%")
    ap.add_argument("--what-if-media-errors", type=int, help="SIMULATED media error count")
    args = ap.parse_args()

    if VENDOR_PRIVATE_KEY.exists():
        print(f"  WARNING: the vendor private key is on this device ({VENDOR_PRIVATE_KEY}). In the "
              "two-laptop setup it lives only on the vendor laptop; move it off this machine.")
    device = Device()
    if args.boot:
        device.boot(device.state["active"])
        return
    if args.https:
        release = fetch_https(args.https)
    elif args.release:
        release = args.release
    else:
        found = local_releases()
        if not found:
            raise SystemExit("no releases in ota_server/ -- give --https OWNER/REPO, or run "
                             "tools/make_release.py on the vendor side")
        release = found[-1]
    print(f"-> {update(device, release, args.tamper, args.what_if_spare, args.what_if_media_errors)}")


if __name__ == "__main__":
    main()
