/*
 * esp8266_gate_demo.ino -- runs THE health gate on a real ESP8266.
 *
 * Fallback hardware demo for Claim 1 when only an ESP8266 (not the target ESP32 +
 * W25N01GV) is available. It compiles the REAL, unmodified gate code -- health_gate.c
 * / health_gate.h, byte-identical copies of firmware/main/ -- and runs:
 *   1. health_gate_selftest(): the 15 shared parity vectors (mirrors gate_test_vectors.json).
 *   2. four injected telemetry scenarios -> ADMIT / DEFER / ESCALATE.
 *   3. the bounded-deferral promotion (DEFER ... -> ESCALATE at max_defers).
 *
 * Honesty: telemetry is INJECTED (no NAND chip); the gate DECISION LOGIC is the real
 * shipping code path and is identical to what the ESP32 build compiles. The board here
 * is an ESP8266, not the ESP32/W25N01GV of the written scope -- this demonstrates the
 * gate running on real embedded silicon, not the full ESP-IDF OTA state machine.
 */
extern "C" {
  #include "health_gate.h"
}

static void run_scenario(const char *name, health_telemetry_t t,
                         uint32_t defers, gate_decision_t expected) {
  gate_decision_t got = health_gate_evaluate(&t, &HEALTH_GATE_DEFAULT_CONFIG, defers);
  Serial.printf("  %-34s lut=%u/%u ecc=%.2f pe=%lu defers=%lu -> %-13s %s\n",
                name, t.bbm_lut_used, t.bbm_lut_capacity,
                t.ecc_correction_rate, (unsigned long)t.pe_fail_count,
                (unsigned long)defers, gate_decision_str(got),
                (got == expected) ? "[ok]" : "[MISMATCH]");
}

void setup() {
  Serial.begin(115200);
  Serial.setDebugOutput(true);   // route the gate's own printf() (the "15/15" line) to Serial
  delay(400);
  Serial.println();
  Serial.println(F("=== Storage-Health-Aware OTA :: on-device health gate (ESP8266) ==="));
  Serial.println(F("[note] telemetry INJECTED (no NAND); gate logic is the real shipping code."));

  // 1. Parity self-test: proves the C gate matches the shared contract (prints 15/15).
  Serial.println();
  bool ok = health_gate_selftest();
  Serial.printf("[selftest] %s\n", ok ? "PASS -- gate matches gate_test_vectors.json"
                                       : "FAIL -- gate has drifted, do not ship");

  // 2. Injected OTA scenarios (default config: lut>=0.8 escalate, ecc>=0.02 or pe>=50 defer).
  Serial.println();
  Serial.println(F("--- injected OTA scenarios (pre-write gate decision) ---"));
  run_scenario("1 healthy device",            { 0.01f, 2,  20, 5   }, 0, GATE_ADMIT);
  run_scenario("2 elevated ECC rate",         { 0.30f, 6,  20, 40  }, 0, GATE_DEFER);
  run_scenario("3 high P/E-fail count",       { 0.00f, 6,  20, 120 }, 0, GATE_DEFER);
  run_scenario("4 reserve near exhaustion",   { 0.00f, 19, 20, 0   }, 0, GATE_ESCALATE);

  // 3. Bounded deferral: a worn device deferring, promoted to ESCALATE at max_defers (3).
  Serial.println();
  Serial.println(F("--- bounded deferral (max_defers=3) ---"));
  health_telemetry_t worn = { 0.05f, 2, 20, 0 };
  for (uint32_t d = 0; d <= HEALTH_GATE_DEFAULT_CONFIG.max_defers; ++d) {
    gate_decision_t got = health_gate_evaluate(&worn, &HEALTH_GATE_DEFAULT_CONFIG, d);
    Serial.printf("  defers_so_far=%lu -> %s\n", (unsigned long)d, gate_decision_str(got));
  }

  Serial.println();
  Serial.println(F("DEMO complete: the health gate ran on real ESP8266 hardware."));
}

void loop() {
  delay(10000);
}
