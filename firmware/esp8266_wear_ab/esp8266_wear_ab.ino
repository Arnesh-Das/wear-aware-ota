/*
 * esp8266_wear_ab.ino -- A/B control: is the erase-latency drift WEAR or TEMPERATURE?
 *
 * THE PROBLEM THIS SOLVES
 * The endurance run (esp8266_wear_stress) measured erase latency climbing monotonically
 * with cycle count, r^2 = 0.84. But the board also warmed up monotonically over those 15
 * minutes, and NOR erase timing is temperature-dependent. Drift-vs-cycles and
 * drift-vs-temperature are indistinguishable in that data. Reporting it as wear without
 * separating the two would be unsupportable.
 *
 * THE DESIGN
 * Measure a WORN sector (the one the endurance run aged) against a FRESH sector, with the
 * measurements INTERLEAVED: worn, fresh, worn, fresh, ... Any thermal drift, clock drift,
 * or supply drift over the run affects both sectors almost equally, so it cancels in the
 * paired difference. What survives is the difference attributable to their differing
 * erase-cycle histories.
 *
 *   H0: the drift was thermal      -> mean(worn) - mean(fresh) ~ 0
 *   H1: the drift was real wear    -> mean(worn) - mean(fresh) ~ +5 us, consistent in sign
 *
 * Because the comparison is paired and interleaved, this is a far stronger design than
 * the raw endurance curve: it needs no assumption about how temperature evolved.
 *
 * COST
 * Each iteration adds ONE erase/program cycle to each sector. At the default 300
 * iterations the fresh sector ends up with 300 cycles (0.3% of rated endurance), so it
 * stays effectively fresh for any future comparison.
 *
 * SAFETY
 * Identical to the endurance sketch: both sectors sit inside the OTA staging area, above
 * the running sketch and below the filesystem, and the sketch refuses to run otherwise.
 */
#include <Arduino.h>

/* ---- configuration -------------------------------------------------------- */
#define AB_ITERATIONS      300u   /* paired measurements per sector                  */
#define AB_WARMUP          50u    /* discarded settling iterations before recording  */

/*
 * ABSOLUTE addresses, deliberately NOT an offset from the OTA base.
 *
 * The OTA area starts just past the running sketch, so its base moves whenever the
 * sketch's size changes. This sketch is a different size from the endurance sketch, so
 * resolving "64 KB into the OTA area" here could silently land on a DIFFERENT sector than
 * the one that was actually aged -- and the experiment would compare two fresh sectors
 * while appearing to work perfectly. Pinning the address removes that failure mode.
 *
 * WORN_ADDR must be the address the endurance run printed as its TARGET SECTOR.
 */
#define WORN_ADDR          0x053000u  /* <- from the endurance run's own output       */
#define FRESH_ADDR         0x063000u  /* 64 KB higher; never written before           */

extern "C" uint32_t _FS_start;
extern "C" uint32_t _FS_end;

#define FLASH_BASE   0x40200000u
#define SECTOR_SIZE  4096u

static uint32_t g_worn = 0, g_fresh = 0;
static uint8_t  g_pattern[256];

/* Validate an absolute address and return its sector index; 0 if it would be unsafe.
 * The same guards as the endurance sketch: inside the OTA staging area, clear of the
 * running sketch below and the filesystem above. */
static uint32_t safe_sector(uint32_t addr, const char *label)
{
    uint32_t sketch_sz = ESP.getSketchSize();
    uint32_t free_ota  = ESP.getFreeSketchSpace();
    uint32_t fs_start  = (uint32_t)&_FS_start - FLASH_BASE;
    uint32_t ota_start = (sketch_sz + SECTOR_SIZE - 1u) & ~(SECTOR_SIZE - 1u);
    uint32_t ota_end   = ota_start + free_ota;

    addr &= ~(SECTOR_SIZE - 1u);
    if (addr < ota_start + SECTOR_SIZE) {
        Serial.printf("  [ABORT] %s 0x%06X is at/below the running sketch (OTA base 0x%06X)\n",
                      label, addr, ota_start);
        return 0;
    }
    if (addr + SECTOR_SIZE > ota_end) {
        Serial.printf("  [ABORT] %s 0x%06X overruns the OTA area\n", label, addr);
        return 0;
    }
    if (addr + SECTOR_SIZE > fs_start) {
        Serial.printf("  [ABORT] %s 0x%06X collides with the filesystem\n", label, addr);
        return 0;
    }
    return addr / SECTOR_SIZE;
}

/* One erase+program cycle; returns the ERASE duration in microseconds (0 on failure). */
static uint32_t timed_cycle(uint32_t sector)
{
    uint32_t t0 = micros();
    bool ok = ESP.flashEraseSector(sector);
    uint32_t erase_us = micros() - t0;
    if (!ok) return 0;

    uint32_t addr = sector * SECTOR_SIZE;
    for (uint32_t off = 0; off < SECTOR_SIZE; off += sizeof(g_pattern)) {
        ESP.flashWrite(addr + off, (uint32_t *)g_pattern, sizeof(g_pattern));
        yield();
    }
    return erase_us;
}

void setup()
{
    Serial.begin(115200);
    delay(500);
    Serial.println();
    Serial.println(F("=== A/B control: worn vs fresh sector erase latency ==="));

    for (size_t i = 0; i < sizeof(g_pattern); ++i) {
        g_pattern[i] = (uint8_t)(i * 7u + 13u);
    }

    g_worn  = safe_sector(WORN_ADDR,  "worn");
    g_fresh = safe_sector(FRESH_ADDR, "fresh");
    if (g_worn == 0 || g_fresh == 0) {
        Serial.println(F("[halt] could not place both sectors safely -- nothing written."));
        return;
    }
    Serial.printf("  worn  sector : %u (0x%06X)  <- aged by the endurance run\n",
                  g_worn, g_worn * SECTOR_SIZE);
    Serial.printf("  fresh sector : %u (0x%06X)  <- previously untouched\n",
                  g_fresh, g_fresh * SECTOR_SIZE);
    Serial.printf("  interleaved paired measurements: %u (after %u warm-up)\n",
                  AB_ITERATIONS, AB_WARMUP);

    /* Warm-up: let the die reach a steady temperature BEFORE recording, so the paired
     * comparison starts from thermal equilibrium rather than a cold ramp. Both sectors
     * are exercised equally here. */
    Serial.println(F("  warming up to thermal steady state..."));
    for (uint32_t i = 0; i < AB_WARMUP; ++i) {
        timed_cycle(g_worn);
        timed_cycle(g_fresh);
        yield();
    }

    Serial.println(F("iter,worn_us,fresh_us"));
    for (uint32_t i = 1; i <= AB_ITERATIONS; ++i) {
        /* Alternate the ORDER each iteration too, so that any within-pair drift (the
         * second measurement always being marginally later/warmer) cancels rather than
         * biasing one sector consistently. */
        uint32_t w, f;
        if (i & 1u) { w = timed_cycle(g_worn);  f = timed_cycle(g_fresh); }
        else        { f = timed_cycle(g_fresh); w = timed_cycle(g_worn);  }
        Serial.printf("%u,%u,%u\n", i, w, f);
        yield();
    }
    Serial.println(F("# run complete"));
}

void loop() { delay(10000); }
