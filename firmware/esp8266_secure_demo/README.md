# ESP8266 Secure OTA Demo

Demonstrates the **complete PRE-WRITE pipeline** on real hardware:

```
VERIFY (SHA-256 + ECDSA P-256 + anti-rollback + RFC 3161)  ->  HEALTH GATE  ->  write
```

and, crucially, that a rejected image **never reaches the gate** - so a forged, stale, or
replayed update costs **zero flash endurance**. That ordering is the project's core claim.

This sits alongside `../esp8266_gate_demo/` (kept intact), which demonstrated the gate
alone. This one adds the security path in front of it.

## What is real

- **The gate** - `health_gate.c` is byte-identical to `firmware/main/` (enforced by
  `test_esp8266_fixtures.py::test_gate_sources_are_byte_identical_to_firmware_main`).
  Runs the 15 shared parity vectors at boot.
- **The crypto** - real SHA-256 and real ECDSA P-256 via BearSSL, over genuinely signed
  images produced by `tools/sign_image.py`.
- **The RFC 3161 walk** - real CMS/TSTInfo parse, real `messageImprint` comparison, real
  `signedAttrs` `messageDigest` check, real signature verification over the `SET OF`
  re-encoding.
- **The attacks** - images really tampered by `tools/make_esp8266_fixtures.py`. Each
  fails at its *own* check, verified on the host by the test suite. The serial log is
  evidence of real cryptographic failure, not printed strings.

## What is not

| Reduction | Why |
|---|---|
| No network - images are compiled into `fixtures.h` | Makes the demo offline and deterministic. The ESP32 build does the TLS fetch. |
| No NAND - gate telemetry is injected | This board has NOR flash with no bad-block LUT. The gate **logic** is the shipping code path. |
| TSA signer key is **pinned**, not chain-built | X.509 chain construction needs RAM the ESP8266 does not have. For a fixed authority this is cryptographically equivalent - less flexible, not less sound. |
| No cert-valid-at-genTime check | Follows from pinning (there is no certificate). The clock-free freshness floor still applies and is what blocks replay here. |

## Build and run

```bash
# once: generate signing material and the compiled-in fixtures
python tools/gen_keys.py
python tools/make_esp8266_fixtures.py

# validate the fixtures on the host before flashing
python -m pytest simulator/tests/test_esp8266_fixtures.py -v

# compile and flash (adjust the port)
arduino-cli compile --fqbn esp8266:esp8266:nodemcuv2 firmware/esp8266_secure_demo
arduino-cli upload  --fqbn esp8266:esp8266:nodemcuv2 -p COM7 firmware/esp8266_secure_demo
arduino-cli monitor -p COM7 --config baudrate=115200
```

> The ESP8266 boot ROM chatters at 74880 baud, so the **first line after reset is
> garbage** at 115200. That is expected - the sketch output follows it cleanly.

Regenerate `fixtures.h` after any `gen_keys.py` run, or the pinned public keys will no
longer match the signatures.

## Expected output

Six cases. Case 1 passes verification and reaches the gate; cases 2-6 are each rejected
**before** it, with `gate: NOT REACHED` and `flash written: 0 bytes`:

| # | Case | Expected result |
|---|---|---|
| 1 | genuine signed image | `SV_OK` -> gate runs -> would write |
| 2 | tampered body | `SV_BAD_HASH` |
| 3 | tampered signature | `SV_BAD_SIGNATURE` |
| 4 | tampered timestamp | `SV_BAD_TIMESTAMP` |
| 5 | genuine but **old** version | `SV_ROLLBACK_BLOCKED` |
| 6 | replay after a newer timestamp | `SV_STALE_TIMESTAMP` |

Every line carries `[ok]` or `[MISMATCH]`, so the log is self-checking. Capture it to
`serial_log.txt` as the evidence artefact.

## Footprint (nodemcuv2, core 3.1.2)

| Resource | Used | Total |
|---|---|---|
| RAM (globals/static) | 32,904 B | 80,192 B (41%) |
| Flash (code) | 282,684 B | 1,048,576 B (26%) |

Comfortable headroom - verification runs on the stack with no dynamic allocation.
