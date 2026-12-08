#!/usr/bin/env python3
"""Vendor side: build the next signed release and put it in the update server folder.

The laptop is the device being updated (see tools/device_agent.py). Its "firmware" is a small
application. Every release differs from the last one: the version number, the build time and a
random build id change, so every release has a different SHA-256 and a new signature.

Signing uses the project's existing format and keys (tools/sign_image.py, checked by
firmware/main/image_verify.c and tools/verify_image.py): ECDSA P-256 over a 56-byte manifest
that commits to the body's SHA-256 and to fw_version, plus an RFC 3161 timestamp token from the
local test authority. The private key stays in tools/private (vendor side only, never on the
device and never in git).

    python tools/make_release.py                # next version, into ota_server/
    python tools/make_release.py --broken       # signed, but the app fails its boot check
    python tools/make_release.py --publish OWNER/fyp-ota-releases

--publish uploads the signed release to a PUBLIC GitHub repo as a GitHub Release (tag vN),
through the GitHub REST API. It needs a token with write access to that repo in the
GITHUB_TOKEN environment variable, on the vendor laptop only. Publishing signed releases is
safe: without the private key nobody can make one the device will accept.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives import serialization

import sign_image

REPO = Path(__file__).resolve().parent.parent
SERVER = REPO / "ota_server"            # stands in for the vendor's HTTPS update server

APP_TEMPLATE = '''# Storage-health OTA demo: the application ("firmware") of the laptop-as-device.
VERSION = {version}
BUILD = "{stamp}"
BUILD_ID = "{build_id}"
HEALTHY = {healthy}


def main() -> int:
    print(f"device app v{{VERSION}} (build {{BUILD}}, id {{BUILD_ID}}) running")
    return 0 if HEALTHY else 1


if __name__ == "__main__":
    raise SystemExit(main())
'''


def release_versions(server: Path = SERVER) -> list[int]:
    return sorted(int(m.group(1)) for p in server.glob("release_v*.signed.bin")
                  if (m := re.fullmatch(r"release_v(\d+)\.signed\.bin", p.name)))


def make_release(version: int | None = None, broken: bool = False, pad_kb: int = 256,
                 server: Path = SERVER) -> Path:
    server.mkdir(parents=True, exist_ok=True)
    if version is None:
        version = (release_versions(server) or [0])[-1] + 1
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    source = APP_TEMPLATE.format(version=version, stamp=stamp, build_id=os.urandom(4).hex(),
                                 healthy=not broken)
    # Pad to a realistic image size with comment lines, so the write is not trivially small.
    filler = "# " + "." * 61 + "\n"
    body = (source + filler * (pad_kb * 1024 // len(filler))).encode("ascii")

    digest = hashlib.sha256(body).digest()
    token = sign_image.build_local_token(digest)
    key = serialization.load_pem_private_key((sign_image.PRIVATE / "vendor_priv.pem").read_bytes(),
                                             password=None)
    blob = sign_image.build_manifest(body, version, token, key) + body
    out = server / f"release_v{version}.signed.bin"
    out.write_bytes(blob)
    print(f"  vendor: built release v{version}{' (BROKEN app, for the rollback test)' if broken else ''}: "
          f"{len(body)} byte body, SHA-256 {digest.hex()[:16]}..., signed + timestamped -> {out.name}")
    return out


def published_versions(repo: str) -> list[int]:
    """Version numbers of the releases already on `repo` (tags vN)."""
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/releases?per_page=100",
                                 headers={"Accept": "application/vnd.github+json",
                                          "User-Agent": "fyp-vendor-release"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return [int(m.group(1)) for rel in json.load(r)
                if (m := re.fullmatch(r"v(\d+)", rel.get("tag_name", "")))]


def publish(path: Path, repo: str) -> str:
    """Create GitHub Release vN on `repo` and attach the signed file. Returns the release URL."""
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise SystemExit("set GITHUB_TOKEN (a token with write access to the releases repo) first")
    version = re.fullmatch(r"release_v(\d+)\.signed\.bin", path.name).group(1)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "User-Agent": "fyp-vendor-release"}

    body = json.dumps({"tag_name": f"v{version}", "name": f"Release v{version}",
                       "body": "Signed OTA release (ECDSA P-256 + RFC 3161 token). Verify before use."}).encode()
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/releases", data=body,
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        rel = json.load(r)

    upload = rel["upload_url"].split("{")[0] + f"?name={path.name}"
    req = urllib.request.Request(upload, data=path.read_bytes(), method="POST",
                                 headers=dict(headers, **{"Content-Type": "application/octet-stream"}))
    with urllib.request.urlopen(req, timeout=120) as r:
        json.load(r)
    print(f"  vendor: published {path.name} as release v{version} of {repo} -> {rel['html_url']}")
    return rel["html_url"]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", type=int, help="default: one more than the newest release")
    ap.add_argument("--broken", action="store_true", help="app fails its boot check (rollback test)")
    ap.add_argument("--publish", metavar="OWNER/REPO", help="also publish to this public GitHub repo")
    args = ap.parse_args()
    version = args.version
    if args.publish and version is None:
        # Versions must keep rising across machines, or devices block the release as a rollback.
        version = max(release_versions() + published_versions(args.publish) + [0]) + 1
    path = make_release(version, args.broken)
    if args.publish:
        publish(path, args.publish)


if __name__ == "__main__":
    main()
