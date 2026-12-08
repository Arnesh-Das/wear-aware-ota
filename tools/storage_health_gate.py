#!/usr/bin/env python3
"""Run the health gate on REAL storage telemetry from an NVMe/SATA drive (smartmontools).

NVMe drives report "Available Spare" (percent of spare capacity left) in their SMART log.
That is a real spare-reserve counter, the same kind of signal the W25N01GV bad-block table
gives. This tool maps it onto the gate's telemetry struct and prints the gate decision.

Mapping (labelled proxies, not the W25N01GV table):
    bbm_lut_used     = 100 - available_spare        (out of capacity 100)
    pe_fail_count    = media_errors                 (proxy for program/erase failures)
    ecc_correction   = 0.0                          (NVMe does not expose an ECC rate)

Usage:
    python tools/storage_health_gate.py --disk 0                (Windows, no admin, no smartctl)
    python tools/storage_health_gate.py --device /dev/nvme0     (smartmontools; admin on Windows)
    python tools/storage_health_gate.py --json my_drive.json
    python tools/storage_health_gate.py --disk 0 --what-if

--disk N reads the NVMe SMART/health log (log page 02h) of \\.\PhysicalDriveN through the Windows
storage API (IOCTL_STORAGE_QUERY_PROPERTY, NVMe protocol-specific query). This is the same source
as Settings > Storage > Disks & volumes > Drive health, and it also works when the SSD sits
behind an Intel RST VMD controller, where smartctl cannot reach it.

--what-if re-runs the gate with other "available spare" values on the same drive, to show
how the decision changes as the reserve is used up. Those rows are SIMULATED, not measured.

--serial COM7 also sends the telemetry to a board and prints its decision next to the Python one.
With the ESP-IDF firmware (RUN_HOST_TELEMETRY) the board also runs the OTA state machine, and
for the measured reading the update target is the SAME drive the telemetry came from: on ADMIT
the board tells this tool to write the update image into an A/B slot folder on that drive
(--target-dir, default <repo>/ota_target), check it, and switch the active slot. The drive's
health is read again after the update. With the Arduino sketch (esp8266_ssd_gate) the board
only returns the gate decision.
    python tools/storage_health_gate.py --device "/dev/sda -d nvme" --serial COM7 --what-if --defer-demo
"""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "simulator"))

from src.gate import HealthTelemetry, DEFAULT_CONFIG, health_gate_evaluate  # noqa: E402
from src.simulate import operational_gate_config  # noqa: E402


def parse_smartctl(doc: dict) -> dict:
    """Pull the fields we need from a `smartctl -j -a` document (NVMe)."""
    log = doc.get("nvme_smart_health_information_log")
    if not log:
        raise ValueError("no NVMe SMART health log in this document (is it an NVMe drive?)")
    return {
        "model": doc.get("model_name", "unknown"),
        "available_spare": int(log["available_spare"]),
        "available_spare_threshold": int(log.get("available_spare_threshold", 0)),
        "percentage_used": int(log.get("percentage_used", 0)),
        "media_errors": int(log.get("media_errors", 0)),
        "power_on_hours": int(log.get("power_on_hours", 0)),
        "critical_warning": int(log.get("critical_warning", 0)),
    }


def read_windows_nvme(disk: int) -> dict:
    """Read the NVMe SMART/health log of \\\\.\\PhysicalDrive<disk> via the Windows storage API."""
    import ctypes
    import ctypes.wintypes as wt
    import struct

    IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400
    StorageDeviceProperty, StorageDeviceProtocolSpecificProperty = 0, 50
    ProtocolTypeNvme, NVMeDataTypeLogPage, LOG_SMART_HEALTH = 3, 2, 0x02

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wt.HANDLE
    k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
    k32.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p,
                                    wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]

    # Access 0 (query only): enough for property queries, and needs no administrator rights.
    h = k32.CreateFileW(f"\\\\.\\PhysicalDrive{disk}", 0, 3, None, 3, 0, None)
    if h in (None, wt.HANDLE(-1).value):
        raise SystemExit(f"cannot open PhysicalDrive{disk} (Windows error {ctypes.get_last_error()})")

    def query(inbuf: bytes, outlen: int) -> bytes:
        buf = ctypes.create_string_buffer(inbuf, max(len(inbuf), outlen))
        n = wt.DWORD()
        if not k32.DeviceIoControl(h, IOCTL_STORAGE_QUERY_PROPERTY, buf, len(inbuf), buf, len(buf),
                                   ctypes.byref(n), None):
            raise SystemExit(f"NVMe health query failed on PhysicalDrive{disk} "
                             f"(Windows error {ctypes.get_last_error()}); is it an NVMe drive?")
        return buf.raw

    try:
        # STORAGE_PROPERTY_QUERY header, then STORAGE_PROTOCOL_SPECIFIC_DATA (10 DWORDs, 40 bytes),
        # then room for the 512-byte log page.
        proto = struct.pack("<10I", ProtocolTypeNvme, NVMeDataTypeLogPage, LOG_SMART_HEALTH, 0, 40, 512, 0, 0, 0, 0)
        raw = query(struct.pack("<2I", StorageDeviceProtocolSpecificProperty, 0) + proto + bytes(512), 0)
        data_offset = struct.unpack_from("<I", raw, 8 + 16)[0]    # ProtocolDataOffset, relative to byte 8
        log = raw[8 + data_offset: 8 + data_offset + 512]

        desc = query(struct.pack("<3I", StorageDeviceProperty, 0, 0), 1024)   # model name only
        pid_off = struct.unpack_from("<I", desc, 16)[0]
        model = desc[pid_off:desc.index(b"\0", pid_off)].decode(errors="replace").strip() if pid_off else "unknown"
    finally:
        k32.CloseHandle(h)

    u128 = lambda o: int.from_bytes(log[o:o + 16], "little")
    return {
        "model": model,
        "available_spare": log[3],
        "available_spare_threshold": log[4],
        "percentage_used": log[5],
        "media_errors": u128(160),
        "power_on_hours": u128(128),
        "critical_warning": log[0],
        "temperature_c": struct.unpack_from("<H", log, 1)[0] - 273,
        "data_units_written": u128(48),      # thousands of 512-byte units, whole drive lifetime
    }


def volume_disk_number(path: Path) -> int:
    """Physical disk number that holds the volume of `path` (Windows)."""
    import ctypes
    import ctypes.wintypes as wt
    import struct

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wt.HANDLE
    k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
    k32.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p,
                                    wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    drive = path.resolve().drive                      # "C:"
    h = k32.CreateFileW("\\\\.\\" + drive, 0, 3, None, 3, 0, None)
    if h in (None, wt.HANDLE(-1).value):
        raise SystemExit(f"cannot open volume {drive}")
    buf = ctypes.create_string_buffer(12)
    n = wt.DWORD()
    ok = k32.DeviceIoControl(h, 0x002D1080, None, 0, buf, 12, ctypes.byref(n), None)  # IOCTL_STORAGE_GET_DEVICE_NUMBER
    k32.CloseHandle(h)
    if not ok:
        raise SystemExit("could not find which disk holds the target folder")
    return struct.unpack("<3I", buf.raw)[1]


class HostStorageTarget:
    """A/B update slots in a folder on the drive the telemetry is read from.

    The writes are ordinary file writes, flushed to the drive with fsync. Windows decides which
    NAND blocks they land in; nothing here touches raw sectors or any other file."""

    def __init__(self, root: Path, image: Path):
        self.root = root
        self.image = image
        root.mkdir(parents=True, exist_ok=True)
        self.active_file = root / "active_slot.txt"
        self.data = b""
        self.sha = ""
        self.slot = ""

    def active(self) -> str:
        return self.active_file.read_text().strip() if self.active_file.exists() else "a"

    def step(self, name: str) -> tuple[bool, str]:
        import hashlib
        import os
        import time

        if name == "DOWNLOAD":
            if not self.image.exists():
                return False, f"image {self.image} not found"
            self.data = self.image.read_bytes()
            return True, f"loaded update image {self.image.name}, {len(self.data)} bytes"
        if name == "VERIFY":
            self.sha = hashlib.sha256(self.data).hexdigest()
            return True, f"SHA-256 {self.sha[:16]}... recorded (no vendor signature in this mode)"
        if name == "WRITE":
            self.slot = "b" if self.active() == "a" else "a"
            path = self.root / f"slot_{self.slot}.bin"
            t0 = time.perf_counter()
            with open(path, "wb") as f:
                f.write(self.data)
                f.flush()
                os.fsync(f.fileno())
            return True, f"wrote {len(self.data)} bytes to {path} in {1000 * (time.perf_counter() - t0):.0f} ms"
        if name == "BOOTFLAG":
            tmp = self.active_file.with_suffix(".tmp")
            with open(tmp, "w") as f:
                f.write(self.slot)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.active_file)
            return True, f"active slot -> {self.slot}"
        if name == "VALIDATE":
            got = hashlib.sha256((self.root / f"slot_{self.slot}.bin").read_bytes()).hexdigest()
            ok = got == self.sha
            return ok, f"read back slot_{self.slot}.bin, SHA-256 {'matches' if ok else 'DOES NOT match'}"
        return False, f"unknown step {name}"


def to_telemetry(info: dict, available_spare: int | None = None) -> HealthTelemetry:
    spare = info["available_spare"] if available_spare is None else available_spare
    used = max(0, min(100, 100 - spare))
    return HealthTelemetry(
        ecc_correction_rate=0.0,
        bbm_lut_used=used,
        bbm_lut_capacity=100,
        pe_fail_count=info["media_errors"],
    )


def decide(t: HealthTelemetry, cfg, defers: int = 0) -> str:
    d = health_gate_evaluate(t, cfg, defers)
    return getattr(d, "value", str(d)).replace("GATE_", "")


class Board:
    """ESP32 or ESP8266 running firmware/esp8266_ssd_gate: send telemetry, read back the C gate's decision."""

    def __init__(self, port: str):
        import time
        import serial  # pyserial

        self.ser = serial.Serial(port, 115200, timeout=15)
        self.name = "board"
        deadline = time.time() + 8          # opening the port resets the board; wait for READY
        while time.time() < deadline:
            line = self.ser.readline().decode(errors="replace").strip()
            if line.startswith("# ===") and "health gate" in line:
                self.name = line.split()[2]          # "ESP32" or "ESP8266"
            if line.startswith("# running from"):
                print(f"  board: {line[2:]}")
            if line.startswith("# selftest"):
                print(f"  board: {line[2:]}")
            if line == "READY":
                return
        raise SystemExit(f"no READY from the board on {port} (is esp8266_ssd_gate flashed?)")

    def ask(self, t: HealthTelemetry, cfg_id: int, host: "HostStorageTarget | None" = None) -> str:
        """With `host`, the request is measured telemetry and the board may ask this tool to carry
        out the update steps on the host drive (ESP-IDF firmware only)."""
        target = 2 if host else 0
        self.ser.write(f"T {t.ecc_correction_rate:.4f} {t.bbm_lut_used} {t.bbm_lut_capacity} "
                       f"{t.pe_fail_count} {cfg_id} {target}\n".encode())
        while True:
            line = self.ser.readline().decode(errors="replace").strip()
            if not line:
                raise SystemExit("board did not answer")
            if line.startswith("X ") and host:
                step = line.split()[1]
                ok, detail = host.step(step)
                print(f"      board asks host: {step:9s} -> {'ok' if ok else 'FAILED'}: {detail}")
                self.ser.write(f"K {int(ok)} {detail[:80]}\n".encode())
            elif line.startswith("D "):
                parts = line.split()           # D <decision> <defers> [<terminal state>]
                # The terminal state only means something when the update steps were real.
                terminal = f", {parts[3]}" if host and len(parts) > 3 else ""
                return f"{parts[1]} (board defers {parts[2]}{terminal})"

    def reset_defers(self) -> None:
        self.ser.write(b"R\n")
        while not self.ser.readline().decode(errors="replace").startswith("D RESET"):
            pass


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--disk", type=int, help="Windows disk number (0 = PhysicalDrive0); reads NVMe health directly")
    ap.add_argument("--device", help="device for smartctl, for example /dev/nvme0")
    ap.add_argument("--json", help="read a saved `smartctl -j -a` file instead of running smartctl")
    ap.add_argument("--what-if", action="store_true", help="show simulated lower available-spare values")
    ap.add_argument("--serial", help="COM port of an ESP32 or ESP8266 running firmware/esp8266_ssd_gate")
    ap.add_argument("--defer-demo", action="store_true",
                    help="simulated high media-error count sent 4 times: DEFER x3, then ESCALATE")
    ap.add_argument("--target-dir", default=str(REPO / "ota_target"),
                    help="A/B slot folder for the update; must be on the drive given by --disk")
    ap.add_argument("--image", default=str(REPO / "firmware" / "build" / "storage_health_ota.bin"),
                    help="update image written on ADMIT")
    args = ap.parse_args()
    board = Board(args.serial) if args.serial else None

    if args.disk is not None:
        info = read_windows_nvme(args.disk)
    elif args.json:
        info = parse_smartctl(json.loads(Path(args.json).read_text(encoding="utf-8")))
    elif args.device:
        smartctl = shutil.which("smartctl") or r"C:\Program Files\smartmontools\bin\smartctl.exe"
        try:
            # --device may carry a type, as `smartctl --scan` prints it: "/dev/sda -d nvme"
            out = subprocess.run([smartctl, "-j", "-a", *shlex.split(args.device)],
                                 capture_output=True, text=True, check=False)
        except FileNotFoundError:
            raise SystemExit("smartctl not found. Install smartmontools and run the terminal as administrator.")
        doc = json.loads(out.stdout)
        if "nvme_smart_health_information_log" not in doc:
            msgs = "; ".join(m.get("string", "") for m in doc.get("smartctl", {}).get("messages", []))
            raise SystemExit(f"smartctl could not read the drive ({msgs}). "
                             "Run the terminal as administrator and use the name from `smartctl --scan`.")
        info = parse_smartctl(doc)
    else:
        raise SystemExit("give --disk, --device or --json")

    print(f"Drive: {info['model']}")
    print(f"  available spare      : {info['available_spare']}%   (drive's own alarm threshold {info['available_spare_threshold']}%)")
    print(f"  percentage used      : {info['percentage_used']}%")
    print(f"  media errors         : {info['media_errors']}")
    print(f"  power on hours       : {info['power_on_hours']}")
    if "temperature_c" in info:
        print(f"  temperature          : {info['temperature_c']} C")
    print()

    t = to_telemetry(info)
    print("Gate input (measured): reserve used %d / %d, P/E-fail proxy %d, ECC 0.0 (not exposed)"
          % (t.bbm_lut_used, t.bbm_lut_capacity, t.pe_fail_count))
    print(f"  decision, default config     (escalate at 0.80): {decide(t, DEFAULT_CONFIG)}")
    print(f"  decision, operating config   (escalate at 0.60): {decide(t, operational_gate_config())}")
    if board:
        print(f"  decision on the {board.name:7s}, default config   : {board.ask(t, 0)}  (decision only)")
        host = None
        if args.disk is not None:
            host = HostStorageTarget(Path(args.target_dir), Path(args.image))
            on_disk = volume_disk_number(host.root)
            if on_disk != args.disk:
                raise SystemExit(f"{host.root} is on PhysicalDrive{on_disk}, not the measured PhysicalDrive{args.disk}")
            print()
            print(f"UPDATE ATTEMPT on the measured drive (PhysicalDrive{args.disk}), operating config, "
                  f"controlled by the {board.name}")
            print(f"  update slots: {host.root} (on PhysicalDrive{on_disk}, the drive the telemetry came from)")
            print(f"  active slot before: {host.active()}")
        result = board.ask(t, 1, host)
        print(f"  decision on the {board.name:7s}, operating config : {result}")
        if host:
            after = read_windows_nvme(args.disk)
            mb = (after["data_units_written"] - info["data_units_written"]) * 512_000 / 1e6
            print(f"  active slot after: {host.active()}")
            print("  drive health after the update (measured again):")
            print(f"    available spare {info['available_spare']}% -> {after['available_spare']}%, "
                  f"percentage used {info['percentage_used']}% -> {after['percentage_used']}%, "
                  f"media errors {info['media_errors']} -> {after['media_errors']}")
            print(f"    data units written {info['data_units_written']} -> {after['data_units_written']} "
                  f"(+{mb:.1f} MB; this counter also counts other Windows writes in the same interval)")

    if args.what_if:
        print()
        print("WHAT-IF (simulated values, NOT measured): same drive, lower available spare")
        print(f"{'available spare':>16s} {'used/100':>9s}  default  operating" + (f"  {board.name} (operating)" if board else ""))
        for spare in (100, 90, 50, 40, 25, 20, 10):
            tt = to_telemetry(info, spare)
            row = f"{spare:>15d}% {tt.bbm_lut_used:>9d}  {decide(tt, DEFAULT_CONFIG):8s} {decide(tt, operational_gate_config()):9s}"
            print(row + (f"  {board.ask(tt, 1)}" if board else ""))

    if args.defer_demo:
        # Last on purpose: any ADMIT above clears the board's stored count. Re-running the tool
        # afterwards resets the board, and its boot line shows the count survived in flash.
        bad = dict(info, media_errors=DEFAULT_CONFIG.pe_defer_threshold + 10)
        tt = to_telemetry(bad)
        print()
        print(f"DEFER DEMO (simulated values, NOT measured): media errors {bad['media_errors']}, "
              f"default config (defer at {DEFAULT_CONFIG.pe_defer_threshold}, max {DEFAULT_CONFIG.max_defers} defers)")
        if board:
            board.reset_defers()
        print(f"{'attempt':>8s}  {'python':9s}" + (f"  {board.name}" if board else ""))
        defers = 0
        for attempt in range(1, DEFAULT_CONFIG.max_defers + 2):
            py = decide(tt, DEFAULT_CONFIG, defers)
            if py == "DEFER":
                defers += 1
            print(f"{attempt:>8d}  {py:9s}" + (f"  {board.ask(tt, 0)}" if board else ""))
        if board:
            print("Now power-cycle the board (or just run this tool again): its boot line should show "
                  f"'stored defers_so_far = {DEFAULT_CONFIG.max_defers}'.")


if __name__ == "__main__":
    main()
