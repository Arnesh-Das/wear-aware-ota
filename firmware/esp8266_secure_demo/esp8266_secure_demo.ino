/*
 * esp8266_secure_demo.ino -- the full secure-OTA decision path on real ESP8266 hardware.
 *
 * This is the successor to esp8266_gate_demo (kept intact alongside it). That sketch
 * proved the health gate runs on real silicon; this one proves the whole PRE-WRITE
 * pipeline does:
 *
 *     VERIFY (SHA-256 + ECDSA P-256 + anti-rollback + RFC 3161)  ->  HEALTH GATE  ->  write
 *
 * and, critically, that a rejected image NEVER REACHES THE GATE -- so a forged, stale, or
 * replayed update costs zero flash endurance. That ordering is the project's core claim,
 * and this sketch demonstrates it end to end on hardware.
 *
 * WHAT IS REAL HERE
 *   - the gate: health_gate.c, byte-identical to firmware/main/ (15 parity vectors)
 *   - the crypto: real SHA-256 and real ECDSA P-256 via BearSSL, over really-signed images
 *   - the RFC 3161 walk: real CMS/TSTInfo parse, real messageImprint and signedAttrs
 *     checks, real signature verification
 *   - the attacks: images tampered by tools/make_esp8266_fixtures.py, not simulated failures
 *
 * WHAT IS NOT
 *   - no network: images are compiled in (fixtures.h) so the demo is offline and
 *     deterministic. The ESP32 build does the TLS fetch.
 *   - no NAND: this board has NOR flash with no bad-block LUT, so gate telemetry is
 *     injected. The gate LOGIC is the shipping code path.
 *   - the TSA signer key is pinned rather than chain-built (see secure_verify.h).
 */
extern "C" {
  #include "health_gate.h"
}
#include "secure_verify.h"
#include "fixtures.h"

/* Device state that would live in NVS on the ESP32 build. */
static uint32_t g_fw_version = 5;              /* last installed version              */
static uint64_t g_ts_floor   = 1767225600ULL;  /* 2026-01-01Z: the build-epoch floor  */

/* Fixtures live in PROGMEM; copy one at a time into this staging buffer. */
static uint8_t g_img[2600];

static size_t load(const uint8_t *src, size_t len)
{
    if (len > sizeof(g_img)) return 0;
    memcpy_P(g_img, src, len);
    return len;
}

/*
 * Run one image through the real pipeline and report what happened.
 * `expect` is the verification result we predict; a mismatch prints [MISMATCH].
 */
static void run_case(const char *name, const uint8_t *img, size_t img_len,
                     sv_result_t expect, bool expect_reaches_gate)
{
    Serial.println();
    Serial.printf("--- %s ---\n", name);

    size_t n = load(img, img_len);
    if (n == 0) { Serial.println("  [error] fixture too large for the staging buffer"); return; }

    sv_info_t info;
    uint32_t t0 = micros();
    sv_result_t r = sv_verify_image(g_img, n, g_fw_version, g_ts_floor, &info);
    uint32_t dt = micros() - t0;

    Serial.printf("  verify        : %-17s (%lu us)  %s\n",
                  sv_result_str(r), (unsigned long)dt,
                  (r == expect) ? "[ok]" : "[MISMATCH]");

    if (r != SV_OK) {
        /* THE POINT: we stop here. The gate is never consulted, no erase, no program,
         * no P/E cycles spent on an image that was never going to be installed. */
        Serial.println("  gate          : NOT REACHED (rejected before the gate)");
        Serial.printf("  flash written : 0 bytes   %s\n",
                      expect_reaches_gate ? "[MISMATCH]" : "[ok]");
        return;
    }

    Serial.printf("  fw_version    : %lu (device has %lu)\n",
                  (unsigned long)info.fw_version, (unsigned long)g_fw_version);
    Serial.printf("  TSA genTime   : %lu\n", (unsigned long)info.gen_time);

    /* Only now, on a proven-genuine and proven-current image, do we spend the gate's
     * telemetry read -- and only if the gate ADMITs would we write anything. */
    health_telemetry_t worn = { 0.005f, 3, 20, 4 };   /* healthy-ish injected snapshot */
    gate_decision_t d = health_gate_evaluate(&worn, &HEALTH_GATE_DEFAULT_CONFIG, 0);
    Serial.printf("  gate          : %s  %s\n", gate_decision_str(d),
                  expect_reaches_gate ? "[ok]" : "[MISMATCH]");
    Serial.printf("  would write   : %s\n",
                  (d == GATE_ADMIT) ? "YES -- partition B" : "NO -- deferred/escalated");
}

void setup()
{
    Serial.begin(115200);
    delay(400);
    Serial.println();
    Serial.println(F("=== Storage-Health-Aware OTA :: secure update path (ESP8266) ==="));
    Serial.println(F("[note] images compiled in; crypto and gate logic are the real code."));

    /* 1. Gate parity: the C gate still matches the shared contract. */
    Serial.println();
    bool ok = health_gate_selftest();
    Serial.printf("[selftest] %s\n", ok ? "PASS -- gate matches gate_test_vectors.json"
                                        : "FAIL -- gate has drifted, do not ship");

    Serial.printf("\n[device] installed fw_version=%lu, timestamp floor=%lu\n",
                  (unsigned long)g_fw_version, (unsigned long)g_ts_floor);

    /* 2. The genuine image: all four checks pass, gate runs, write would proceed. */
    run_case("1 genuine signed image", IMG_GENUINE, sizeof(IMG_GENUINE),
             SV_OK, true);

    /* 3. The four attacks. Each must fail at its OWN check -- a demo where everything
     *    merely 'fails' would not show that each defence is independently doing work. */
    run_case("2 tampered body (integrity attack)", IMG_TAMPERED_BODY,
             sizeof(IMG_TAMPERED_BODY), SV_BAD_HASH, false);

    run_case("3 tampered signature (forgery)", IMG_TAMPERED_SIG,
             sizeof(IMG_TAMPERED_SIG), SV_BAD_SIGNATURE, false);

    run_case("4 tampered timestamp (token forgery)", IMG_TAMPERED_TOKEN,
             sizeof(IMG_TAMPERED_TOKEN), SV_BAD_TIMESTAMP, false);

    run_case("5 rollback: genuine but OLD version", IMG_ROLLED_BACK,
             sizeof(IMG_ROLLED_BACK), SV_ROLLBACK_BLOCKED, false);

    /* 4. Freshness floor: the same genuine image is refused once the device has already
     *    accepted a NEWER timestamp. This is the replay defence working without any RTC. */
    Serial.println();
    Serial.println(F("--- 6 replay after a newer timestamp was accepted ---"));
    g_ts_floor = 4102444800ULL;   /* pretend we already accepted a 2100-era token */
    run_case("6 genuine image, now stale", IMG_GENUINE, sizeof(IMG_GENUINE),
             SV_STALE_TIMESTAMP, false);
    g_ts_floor = 1767225600ULL;

    Serial.println();
    Serial.println(F("DEMO complete: verification precedes the gate; rejected images"));
    Serial.println(F("never reach it, and cost zero flash endurance."));
}

void loop()
{
    delay(10000);
}
