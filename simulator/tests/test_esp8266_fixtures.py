"""Cross-validate the ESP8266 demo fixtures against the host verifier.

firmware/esp8266_secure_demo/ has its own verification code (BearSSL, no mbedTLS), so
there are now three implementations of the same checks: the ESP32 C, the ESP8266 C++, and
the Python mirror. These tests pin the FIXTURES -- proving each compiled-in image really
does exhibit the property the sketch claims, and therefore that the serial log the demo
produces is evidence of real cryptographic failure rather than a hard-coded message.

If a fixture ever stops failing at the check the sketch predicts, the demo would still
print something plausible while proving nothing. That is exactly what these tests catch.
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import struct
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
FIXTURES_H = REPO / "firmware" / "esp8266_secure_demo" / "fixtures.h"
CERTS = REPO / "firmware" / "main" / "certs"

pytestmark = pytest.mark.skipif(
    not FIXTURES_H.exists(),
    reason="run `python tools/gen_keys.py && python tools/make_esp8266_fixtures.py` first",
)


def _load_verifier():
    """Import tools/verify_image.py as a module (it is a script, not a package)."""
    spec = importlib.util.spec_from_file_location(
        "verify_image", REPO / "tools" / "verify_image.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _parse_arrays(text: str) -> dict[str, bytes]:
    """Pull every `static const uint8_t NAME[n] PROGMEM = { ... };` out of fixtures.h."""
    out: dict[str, bytes] = {}
    for m in re.finditer(
        r"static const uint8_t (\w+)\[\d+\] PROGMEM = \{(.*?)\};", text, re.S
    ):
        name, body = m.group(1), m.group(2)
        out[name] = bytes(int(b, 16) for b in re.findall(r"0x([0-9A-Fa-f]{2})", body))
    return out


@pytest.fixture(scope="module")
def fixtures() -> dict[str, bytes]:
    return _parse_arrays(FIXTURES_H.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def vi():
    return _load_verifier()


HEADER_LEN = 140


def _split(blob: bytes):
    magic, mver, flags, image_len, fw_version, ts, digest = struct.unpack_from(
        "<IHHIIQ32s", blob, 0)
    sig_len, sig_raw, token_len = struct.unpack_from("<H80sH", blob, 56)
    token = blob[HEADER_LEN:HEADER_LEN + token_len]
    body = blob[HEADER_LEN + token_len:]
    return {
        "magic": magic, "image_len": image_len, "fw_version": fw_version,
        "digest": digest, "sig": sig_raw[:sig_len], "token": token, "body": body,
    }


def test_all_expected_fixtures_present(fixtures):
    for name in ("VENDOR_PUB_POINT", "TSA_PUB_POINT", "IMG_GENUINE",
                 "IMG_TAMPERED_BODY", "IMG_TAMPERED_SIG", "IMG_TAMPERED_TOKEN",
                 "IMG_ROLLED_BACK"):
        assert name in fixtures, f"fixtures.h is missing {name}"


def test_pinned_keys_are_uncompressed_p256_points(fixtures):
    """BearSSL needs the raw 65-byte point; a PEM/SPKI blob here would silently fail."""
    for name in ("VENDOR_PUB_POINT", "TSA_PUB_POINT"):
        pt = fixtures[name]
        assert len(pt) == 65, f"{name} is {len(pt)}B, expected 65"
        assert pt[0] == 0x04, f"{name} is not an uncompressed point"


def test_genuine_fixture_passes_every_check(fixtures, vi):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    f = _split(fixtures["IMG_GENUINE"])
    assert f["magic"] == 0x53484F54
    assert hashlib.sha256(f["body"]).digest() == f["digest"], "integrity"

    pub = serialization.load_pem_public_key((CERTS / "vendor_pub.pem").read_bytes())
    vi._pk_verify(pub, f["sig"], fixtures["IMG_GENUINE"][:56])          # authenticity

    root = x509.load_pem_x509_certificate((CERTS / "tsa_root.pem").read_bytes())
    vi.verify_token(f["token"], f["digest"], root)                       # freshness
    assert f["fw_version"] == 9


def test_tampered_body_fails_only_integrity(fixtures, vi):
    """The signature must still be intact -- otherwise the demo would not be showing
    that the integrity check is what caught it."""
    from cryptography.hazmat.primitives import serialization

    f = _split(fixtures["IMG_TAMPERED_BODY"])
    assert hashlib.sha256(f["body"]).digest() != f["digest"]
    pub = serialization.load_pem_public_key((CERTS / "vendor_pub.pem").read_bytes())
    vi._pk_verify(pub, f["sig"], fixtures["IMG_TAMPERED_BODY"][:56])  # signature still valid


def test_tampered_signature_fails_only_authenticity(fixtures, vi):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import serialization

    blob = fixtures["IMG_TAMPERED_SIG"]
    f = _split(blob)
    assert hashlib.sha256(f["body"]).digest() == f["digest"], "body should be untouched"
    pub = serialization.load_pem_public_key((CERTS / "vendor_pub.pem").read_bytes())
    with pytest.raises(InvalidSignature):
        vi._pk_verify(pub, f["sig"], blob[:56])


def test_tampered_token_fails_only_freshness(fixtures, vi):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    blob = fixtures["IMG_TAMPERED_TOKEN"]
    f = _split(blob)
    assert hashlib.sha256(f["body"]).digest() == f["digest"]
    pub = serialization.load_pem_public_key((CERTS / "vendor_pub.pem").read_bytes())
    vi._pk_verify(pub, f["sig"], blob[:56])          # manifest itself is genuine

    root = x509.load_pem_x509_certificate((CERTS / "tsa_root.pem").read_bytes())
    with pytest.raises((vi.VerifyError, ValueError)):
        vi.verify_token(f["token"], f["digest"], root)


def test_rollback_fixture_is_genuine_but_older(fixtures, vi):
    """The rollback case must be a VALIDLY SIGNED old image -- if it were merely corrupt,
    the demo would be proving the wrong defence."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    blob = fixtures["IMG_ROLLED_BACK"]
    f = _split(blob)
    assert hashlib.sha256(f["body"]).digest() == f["digest"]
    pub = serialization.load_pem_public_key((CERTS / "vendor_pub.pem").read_bytes())
    vi._pk_verify(pub, f["sig"], blob[:56])
    root = x509.load_pem_x509_certificate((CERTS / "tsa_root.pem").read_bytes())
    vi.verify_token(f["token"], f["digest"], root)

    # ...and yet older than the device's stored counter (5 in the sketch).
    assert f["fw_version"] == 2
    assert f["fw_version"] < 5


def test_gate_sources_are_byte_identical_to_firmware_main():
    """Both ESP8266 demos compile THE gate, not a copy that has drifted. If this fails,
    the hardware demo is no longer evidence about the shipping gate."""
    for name in ("health_gate.c", "health_gate.h"):
        main = (REPO / "firmware" / "main" / name).read_bytes()
        for demo in ("esp8266_gate_demo", "esp8266_secure_demo"):
            copy = REPO / "firmware" / demo / name
            if copy.exists():
                assert copy.read_bytes() == main, f"{demo}/{name} has drifted"
