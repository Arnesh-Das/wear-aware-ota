#!/usr/bin/env python3
"""Device-side demo in one run, with on-screen captions (for the live demo and the demo video).

Runs tools/device_agent.py against the GitHub releases in a fixed order and shows the key lines
of each real run under a large caption. Nothing here is faked: every result comes from a real
device_agent.py run on this laptop. Only the output is shortened (the full output of the same
commands is what device_agent.py prints on its own). Steps 3 and 4 use the SIMULATED health
options and say so on screen.

Order (the newest release on GitHub must be a good one, newer than what the device has):
  1  what is installed now                 (--boot)
  2  tampered download                     -> ABORT
  3  simulated worn reserve (spare 30%)    -> ESCALATE
  4  simulated media errors 130, 4 tries   -> DEFER x3, then ESCALATE
  5  real drive health                     -> COMMIT
  6  same release again                    -> ABORT (anti-rollback)
     pause: the vendor publishes a signed but broken release (--broken --publish)
  7  broken release                        -> ROLLBACK
  8  still running the good version        (--boot)

Run (device laptop, from C:\\FYP):   python tools/demo_run.py
Options: --repo OWNER/REPO (required), --slow (longer pauses),
         --skip-broken (stop after step 6, e.g. if no vendor is available).
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
AGENT = REPO / "tools" / "device_agent.py"

os.system("")   # enables ANSI colours in the Windows console
BOLD, DIM, RESET = "\033[1m", "\033[2m", "\033[0m"
GREEN, RED, YELLOW, CYAN, MAGENTA = "\033[92m", "\033[91m", "\033[93m", "\033[96m", "\033[95m"

KEEP = ("fetched ", "device: active slot", "[1] integrity", "[2] signature", "[3] rollback",
        "[4] timestamp", "REJECTED", "ATTACK", "[HEALTH_GATE]", "reserve used", "[WRITE_PARTITION_B]",
        "[SET_BOOT_FLAG]", "boot slot", "[VALIDATE_BOOT]", "-> ", "own drive after")

SHORTEN = [
    (r" \(final host [^,]+, certificate verified\)", " (TLS certificate verified)"),
    (r"release_v(\d+)\.signed\.bin \(\d+ bytes\) from release 'v\d+' of ", r"release v\1 from "),
    (r"OK \(([0-9a-f]{8})[0-9a-f]*\.\.\.\)", r"OK (sha256 \1...)"),
    (r", operating config \(escalate at ([0-9.]+), defer at (\d+) errors, max (\d+) defers\)",
     r" (escalate at \1, defer at \2 errors)"),
    (r"own drive PhysicalDrive\d+ \(([^)]+)\)", r"own SSD (\1)"),
    (r" to [A-Z]:\\[^ ]*\\(slot_[ab]\.signed\.bin)", r" to \1"),
    (r", data units written .*$", ""),
    (r" \(build [^,]+, id [0-9a-f]+\)", ""),
]


def colour(line: str) -> str:
    if "SIMULATED" in line:
        line = line.replace("SIMULATED", f"{YELLOW}{BOLD}SIMULATED{RESET}")
    if line.lstrip().startswith("-> "):
        c = (GREEN if "COMMIT" in line else RED if "ABORT" in line else MAGENTA if "ESCALATED" in line
             else YELLOW)
        return f"{c}{BOLD}{line}{RESET}"
    if "REJECTED" in line or "ATTACK" in line or "FAILED" in line:
        return f"{RED}{line}{RESET}"
    if "[HEALTH_GATE]" in line:
        return f"{CYAN}{line}{RESET}"
    return line


def show(lines, delay):
    for ln in lines:
        print(colour(ln))
        time.sleep(delay)


NETWORK_ERRORS = ("URLError", "getaddrinfo", "timed out", "ConnectionResetError", "RemoteDisconnected")


def run_agent(args: list[str]) -> list[str]:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    for attempt in range(4):
        # A failed download writes nothing (the agent stops before any check or write), so a
        # network hiccup can simply be retried.
        out = subprocess.run([sys.executable, str(AGENT), *args], cwd=REPO, env=env,
                             capture_output=True, text=True, encoding="utf-8", errors="replace")
        if out.returncode == 0 or not any(k in out.stdout + out.stderr for k in NETWORK_ERRORS):
            break
        time.sleep(2)
    lines = []
    for raw in (out.stdout + out.stderr).splitlines():
        if not any(k in raw for k in KEEP) or raw.startswith("-> "):
            continue
        s = raw.rstrip()
        for pat, rep in SHORTEN:
            s = re.sub(pat, rep, s)
        lines.append(s)
    if out.returncode not in (0, None) and not lines:
        lines = [f"(device_agent.py exited with code {out.returncode})"] + out.stderr.splitlines()[-5:]
    return lines


def caption(title: str, sub: str = ""):
    print("\033[2J\033[H", end="")          # clear screen
    print(f"{BOLD}{CYAN}{'=' * 78}{RESET}")
    print(f"{BOLD}  {title}{RESET}")
    if sub:
        print(f"  {sub}")
    print(f"{BOLD}{CYAN}{'=' * 78}{RESET}\n")


def step(title, sub, args, pause, line_delay):
    caption(title, sub)
    shown = " ".join(a if " " not in a else f'"{a}"' for a in args)
    print(f"{DIM}> python tools/device_agent.py {shown}{RESET}\n")
    time.sleep(pause / 2)
    show(run_agent(args), line_delay)
    time.sleep(pause)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", required=True, help="GitHub OWNER/REPO containing signed OTA releases")
    ap.add_argument("--slow", action="store_true", help="longer pauses (live demo with talking)")
    ap.add_argument("--skip-broken", action="store_true", help="stop after step 6")
    a = ap.parse_args()
    pause, line_delay = (6.0, 0.35) if a.slow else (3.3, 0.12)
    https = ["--https", a.repo]
    t0 = time.time()

    caption("Wear-Aware OTA: pre-write storage health gate",
            "This laptop = the DEVICE (vendor public key only). The VENDOR laptop signs releases on GitHub.")
    time.sleep(pause)

    step("STEP 1   What the device is running now", "", ["--boot"], pause, line_delay)
    step("STEP 2   A tampered download",
         "One bit flipped in transit. Expected: rejected before anything is written.",
         https + ["--tamper"], pause, line_delay)
    step("STEP 3   Worn storage (SIMULATED: available spare 30%)",
         "Genuine release, but the reserve is 70% used. Expected: ESCALATE, nothing written.",
         https + ["--what-if-spare", "30"], pause, line_delay)
    caption("STEP 4   Repeated media errors (SIMULATED: 130 errors), four attempts",
            "Expected: DEFER, DEFER, DEFER, then ESCALATE. The count is stored on the device.")
    for i in range(4):
        lines = [ln for ln in run_agent(https + ["--what-if-media-errors", "130"])
                 if "->" in ln or "[HEALTH_GATE]" in ln]
        print(f"{DIM}attempt {i + 1}{RESET}")
        show(lines, line_delay)
        print()
    time.sleep(pause)
    step("STEP 5   Real drive health: install the update",
         "Measured SSD health. Expected: ADMIT -> write slot -> boot check -> COMMIT.",
         https, pause * 1.3, line_delay)
    step("STEP 6   The same release again (replay)",
         "Expected: refused by anti-rollback, nothing written.", https, pause, line_delay)

    if not a.skip_broken:
        caption("VENDOR: publish a signed but BROKEN release now",
                "On the vendor laptop:  python tools\\make_release.py --broken --publish " + a.repo)
        input(f"{DIM}(press Enter on this laptop when it is published){RESET}")
        step("STEP 7   A signed release whose application is broken",
             "Expected: written to the spare slot, boot check fails, ROLLBACK.", https, pause, line_delay)
        step("STEP 8   After the rollback", "The device is still running the last good version.",
             ["--boot"], pause, line_delay)

    caption("Security checks first. Health gate before the write. A/B rollback after.",
            f"{DIM}(demo ran for {time.time() - t0:.0f} s including the vendor pause){RESET}")


if __name__ == "__main__":
    main()
