/*
 * esp8266_ssd_gate.ino -- the health gate on a real ESP8266, fed with REAL storage telemetry.
 *
 * The laptop reads its own NVMe SSD's SMART log (tools/storage_health_gate.py --serial) and
 * sends the numbers over USB serial. This board runs the real gate code (health_gate.c, the
 * same file as firmware/main/) on them and replies with the decision.
 *
 * Honesty: the storage being measured is the laptop's SSD, not a W25N01GV. The SSD's
 * "available spare" is used as the reserve signal (used = 100 - spare, capacity 100). The
 * OTA write itself is not performed here; the board only reports what it would do.
 *
 * Protocol (one line per request, 115200 baud):
 *   host -> board:  T <ecc> <lut_used> <lut_cap> <pe_fails> <cfg>     cfg 0 = default, 1 = operating
 *   board -> host:  D <ADMIT|DEFER|ESCALATE> <defers_so_far_after>
 *   host -> board:  R                                                  reset the stored defer count
 *
 * The defer count is kept in flash (EEPROM emulation), so it survives a reset or power cycle,
 * like the NVS-backed count in the ESP32 state machine. It is cleared only on ADMIT (the
 * stand-in for a committed update), the same rule as ota_state_machine.c.
 *
 * LED (built-in): ADMIT = on, DEFER = slow blink, ESCALATE = fast blink.
 *
 * Builds for both the ESP8266 (NodeMCU) and the ESP32 (DevKit V1, ESP32-WROOM-32).
 */
#include <EEPROM.h>

#ifndef LED_BUILTIN
#define LED_BUILTIN 2            /* ESP32 DevKit V1 blue LED */
#endif
#ifdef ESP8266
#define LED_ON  LOW              /* NodeMCU LED is active low */
#define LED_OFF HIGH
#else
#define LED_ON  HIGH
#define LED_OFF LOW
#endif

extern "C" {
  #include "health_gate.h"
}

static const gate_config_t OPERATING_CONFIG = { 0.60f, 0.25f, 120, 3 };  /* == operational_gate_config() */

static const uint32_t EEPROM_MAGIC = 0x46595047;  /* "FYPG" */
static uint32_t defers_so_far = 0;
static gate_decision_t last = GATE_ADMIT;
static bool have_decision = false;

static void save_defers() {
  EEPROM.put(0, EEPROM_MAGIC);
  EEPROM.put(4, defers_so_far);
  EEPROM.commit();
}

static void load_defers() {
  uint32_t magic = 0;
  EEPROM.get(0, magic);
  if (magic == EEPROM_MAGIC) {
    EEPROM.get(4, defers_so_far);
  } else {
    defers_so_far = 0;
    save_defers();
  }
}

static const char *short_name(gate_decision_t d) {
  return d == GATE_ADMIT ? "ADMIT" : d == GATE_DEFER ? "DEFER" : "ESCALATE";
}

static void handle_request(char *line) {
  float ecc = 0;
  unsigned used = 0, cap = 0, cfg_id = 0;
  unsigned long pe = 0;
  if (sscanf(line + 1, "%f %u %u %lu %u", &ecc, &used, &cap, &pe, &cfg_id) != 5) {
    Serial.println(F("E bad request (expected: T ecc used cap pe cfg)"));
    return;
  }
  health_telemetry_t t = { ecc, (uint8_t)used, (uint8_t)cap, (uint32_t)pe };
  const gate_config_t *cfg = cfg_id ? &OPERATING_CONFIG : &HEALTH_GATE_DEFAULT_CONFIG;

  gate_decision_t d = health_gate_evaluate(&t, cfg, defers_so_far);
  if (d == GATE_DEFER) {
    defers_so_far++;
    save_defers();
  } else if (d == GATE_ADMIT && defers_so_far != 0) {
    defers_so_far = 0;
    save_defers();
  }
  last = d;
  have_decision = true;

  Serial.printf("# gate on ESP8266: reserve %u/%u ecc %.3f pe %lu config %s -> %s\n",
                used, cap, ecc, pe, cfg_id ? "operating" : "default", gate_decision_str(d));
  Serial.printf("D %s %lu\n", short_name(d), (unsigned long)defers_so_far);
}

void setup() {
  Serial.begin(115200);
  Serial.setDebugOutput(true);   // route the gate self-test printf() to Serial
  pinMode(LED_BUILTIN, OUTPUT);
  digitalWrite(LED_BUILTIN, LED_OFF);
  EEPROM.begin(16);
  load_defers();
  delay(300);
  Serial.println();
#ifdef ESP8266
  Serial.println(F("# === ESP8266 health gate, fed by real SSD telemetry from the host ==="));
#else
  Serial.println(F("# === ESP32 health gate, fed by real SSD telemetry from the host ==="));
#endif
  bool ok = health_gate_selftest();
  Serial.printf("# selftest %s, stored defers_so_far = %lu\n", ok ? "PASS 15/15" : "FAIL",
                (unsigned long)defers_so_far);
  Serial.println(F("READY"));
}

void loop() {
  static char buf[96];
  static size_t n = 0;
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      buf[n] = 0;
      if (buf[0] == 'T') handle_request(buf);
      else if (buf[0] == 'R') { defers_so_far = 0; save_defers(); Serial.println(F("D RESET 0")); }
      n = 0;
    } else if (n < sizeof(buf) - 1) {
      buf[n++] = c;
    }
  }

  if (have_decision) {
    unsigned long ms = millis();
    bool on = last == GATE_ADMIT ? true
            : last == GATE_DEFER ? (ms / 500) % 2 == 0
            : (ms / 100) % 2 == 0;
    digitalWrite(LED_BUILTIN, on ? LED_ON : LED_OFF);
  }
}
