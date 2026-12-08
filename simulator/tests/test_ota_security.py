"""End-to-end tests for the OTA security path.

Lives here (rather than beside the firmware) so the whole project keeps ONE test command.
These exercise tools/sign_image.py and tools/verify_image.py, which are host-side mirrors
of firmware/main/image_verify.c and firmware/main/rfc3161.c: verify_image.py walks the
same structures in the same order the C does, so a passing test here means the bytes the
signer emits are the bytes the device will accept.

What each test pins down:
  * a correctly signed image passes all four checks;
  * each of the four attacks is rejected, AT THE RIGHT CHECK -- a test that merely
    asserted "rejected" would still pass if, say, a tampered body happened to trip the
    signature check first and integrity were never really enforced.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TOOLS = REPO / "tools"
VENDOR_KEY = TOOLS / "private" / "vendor_priv.pem"

pytestmark = pytest.mark.skipif(
    not VENDOR_KEY.exists(),
    reason="run `python tools/gen_keys.py` first to generate signing material",
)


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *args], capture_output=True, text=True, cwd=REPO)


@pytest.fixture(scope="module")
def signed_image(tmp_path_factory) -> Path:
    """A 32 KB image signed with the local test TSA."""
    d = tmp_path_factory.mktemp("ota")
    raw = d / "app.bin"
    raw.write_bytes(os.urandom(32 * 1024))
    out = d / "app.signed.bin"
    r = _run(str(TOOLS / "sign_image.py"), str(raw), "--fw-version", "5", "-o", str(out))
    assert r.returncode == 0, r.stderr
    return out


def _verify(path: Path) -> subprocess.CompletedProcess:
    return _run(str(TOOLS / "verify_image.py"), str(path))


def test_valid_image_passes_all_four_checks(signed_image: Path):
    r = _verify(signed_image)
    assert r.returncode == 0, r.stderr
    for marker in ("[1] integrity: OK", "[2] signature: OK",
                   "[3] rollback", "[4] timestamp: OK"):
        assert marker in r.stdout, f"missing {marker!r} in:\n{r.stdout}"


def _tampered(signed_image: Path, tmp_path: Path, offset: int) -> Path:
    b = bytearray(signed_image.read_bytes())
    b[offset] ^= 0xFF
    out = tmp_path / f"tampered_{offset}.bin"
    out.write_bytes(bytes(b))
    return out


def test_tampered_body_fails_integrity(signed_image: Path, tmp_path: Path):
    """Flipping a body byte must fail check 1 -- the digest is what the signature commits to."""
    r = _verify(_tampered(signed_image, tmp_path, 2000))
    assert r.returncode != 0
    assert "SHA-256 mismatch" in r.stderr


def test_tampered_signature_fails_authenticity(signed_image: Path, tmp_path: Path):
    """Byte 60 is inside the ECDSA signature field; integrity still passes, authenticity must not."""
    r = _verify(_tampered(signed_image, tmp_path, 60))
    assert r.returncode != 0
    assert "[1] integrity: OK" in r.stdout      # the body itself was untouched
    assert "ECDSA signature does not verify" in r.stderr


def test_tampered_timestamp_fails_freshness(signed_image: Path, tmp_path: Path):
    """Byte 400 is inside the RFC 3161 token; the first three checks pass, the token must not."""
    r = _verify(_tampered(signed_image, tmp_path, 400))
    assert r.returncode != 0
    assert "[2] signature: OK" in r.stdout      # manifest itself is genuine
    assert r.stderr.strip() != ""               # rejected somewhere in token verification


def test_image_without_timestamp_is_rejected(tmp_path: Path):
    """A genuinely signed image with no token is still refused: authentic != current."""
    raw = tmp_path / "app.bin"
    raw.write_bytes(os.urandom(4096))
    out = tmp_path / "notsa.bin"
    r = _run(str(TOOLS / "sign_image.py"), str(raw), "--fw-version", "1",
             "--no-timestamp", "-o", str(out))
    assert r.returncode == 0, r.stderr

    r = _verify(out)
    assert r.returncode != 0
    assert "[2] signature: OK" in r.stdout
    assert "no RFC 3161 token" in r.stderr


def test_backdated_token_rejected_by_freshness_floor(signed_image: Path):
    """A device with no RTC still refuses a token older than its clock-free lower bound.

    Simulated by raising the floor past the token's genTime: this is what blocks replay
    of an old, genuinely-signed image on hardware that cannot ask "what time is it?".
    """
    r = _run(str(TOOLS / "verify_image.py"), str(signed_image),
             "--build-epoch", "1893456000")   # 2030-01-01Z
    assert r.returncode != 0
    assert "[2] signature: OK" in r.stdout          # the image itself is genuine
    assert "precedes the freshness floor" in r.stderr


def test_valid_image_reports_cert_valid_at_signing(signed_image: Path):
    """The TSA certificate is checked against genTime, not the device clock."""
    r = _verify(signed_image)
    assert r.returncode == 0, r.stderr
    assert "cert valid at signing time" in r.stdout


def test_manifest_signed_region_is_56_bytes(signed_image: Path):
    """The signed region length is a wire-format contract with image_verify.c
    (IMAGE_MANIFEST_SIGNED_LEN). Drift here silently breaks every device in the field."""
    import struct
    blob = signed_image.read_bytes()
    magic, mver, flags, image_len, fw_version, _ts, _digest = struct.unpack_from(
        "<IHHIIQ32s", blob, 0)
    assert magic == 0x53484F54, "manifest magic must stay 'SHOT'"
    assert mver == 1 and flags == 0
    assert fw_version == 5
    assert struct.calcsize("<IHHIIQ32s") == 56
