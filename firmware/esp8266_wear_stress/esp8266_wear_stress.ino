/*
 * esp8266_wear_stress.ino -- run ONE expendable NOR sector to failure, with a built-in
 * thermal reference, a failure close-up, and a flash checkpoint that survives resets.
 *
 * PURPOSE
 * Find the point where a real flash sector actually breaks, and record what (if anything)
 * changes before it does. Earlier runs (docs/wear_experiment.md) reached 200,000 cycles --
 * twice rated endurance -- with zero failures and no measurable timing drift. This version
 * keeps going until the sector fails repeatedly or WEAR_MAX_CYCLES is reached.
 *
 * The question it answers for the project: does anything the host can see (erase time,
 * bit errors) warn BEFORE the first failure? If not, symptoms give no early warning and a
 * reserve counter is the only usable signal -- which is the gate's premise.
 *
 * WHAT IS NEW IN THIS VERSION
 *  1. Run to failure: stops after WEAR_STOP_AFTER_FAILED failed cycles, or at the cap.
 *  2. Close-up: after the first anomaly (a failed cycle or any bit error), one CSV row per
 *     cycle for WEAR_DETAIL_CYCLES cycles, instead of one per WEAR_SAMPLE_EVERY.
 *  3. Checkpoint: every CHECKPOINT_EVERY cycles the progress is saved to a third spare
 *     sector. After a reset or power loss the run resumes and the lifetime count is kept
 *     (at most CHECKPOINT_EVERY cycles of uncertainty).
 *  5. Bit-error diagnostics (added after 2 single-bit errors at lifetime ~556,768): every
 *     wrong byte prints a "# BITERR" line with stage, address, bit mask and 3 re-reads, and
 *     is classified STORED / TRANSIENT / INTERMITTENT / REPEAT. See diag_byte().
 *  4. A cycle is counted as FAILED at most once, whatever went wrong inside it. (The
 *     previous version counted one failure per bad byte in the erase check, and added
 *     erase-check bit errors to the error rate without counting the bytes checked. Neither
 *     affected earlier data: those runs had zero errors.)
 *
 * WHY THERE IS A REFERENCE SECTOR (docs/wear_experiment.md)
 * A single-sector run once produced a convincing +7 us "wear curve" that was entirely the
 * board warming up. At every normal sample point a REFERENCE sector is cycled too, at the
 * same die temperature; delta_erase_us = target - reference cancels thermal drift. Read the
 * SLOPE of delta against cycles, not delta itself (sectors differ by a constant ~3.5 us).
 * Close-up rows skip the reference (ref and delta columns left empty) so the reference is
 * not worn by the close-up.
 *
 * SAFETY -- READ THIS
 * All three sectors sit inside the OTA staging area: above the running sketch, below the
 * filesystem, unused unless an over-the-air update is in progress. The sketch refuses to
 * run unless it can prove that. If the target dies the board still boots and reflashes over
 * USB. A dead target sector could break a FUTURE over-the-air update large enough to reach
 * 0x053000 on this board; USB flashing is unaffected.
 *
 * Addresses are ABSOLUTE: the OTA base moves with sketch size, so offsets would silently
 * select different sectors between builds.
 *
 * WHAT NOR FLASH CAN AND CANNOT TELL US
 * No bad-block table and no ECC status register: bbm_lut_* columns are 0 and meaningless.
 * Measured: erase latency (target vs reference), raw read-back bit errors, failed cycles.
 *
 * ARMING
 * WEAR_ARMED 0 = dry run: prints the flash layout and any saved checkpoint, writes nothing.
 * WEAR_RESET_CHECKPOINT 1 = ignore and overwrite a saved checkpoint (start a new run).
 */
#include <Arduino.h>

/* ---- configuration -------------------------------------------------------- */
#define WEAR_ARMED              1         /* 0 = dry run (no writes). 1 = actually wear.   */
#define WEAR_RESET_CHECKPOINT   0         /* 1 = discard a saved checkpoint and restart    */
#define WEAR_MAX_CYCLES         2000000u  /* cap for this run (~17 h at ~33 cycles/s)      */
#define WEAR_SAMPLE_EVERY       100u      /* normal CSV row + one reference cycle every N  */
#define WEAR_STOP_AFTER_FAILED  10u       /* stop after this many failed cycles            */
#define WEAR_DETAIL_CYCLES      1000u     /* per-cycle rows after the first anomaly        */
#define CHECKPOINT_EVERY        10000u    /* save progress every N cycles                  */

/* Cycles sector 83 had already taken before this sketch version, used only when no
 * checkpoint exists: 10,000 (run 1) + ~350 (A/B control, incl. warm-up) + 200,000 (run 3).
 * Approximate to within a few hundred. */
#define PRIOR_LIFETIME_CYCLES   210350u

/* Absolute addresses -- see the header note on why these are not OTA-relative. */
#define TARGET_ADDR             0x053000u  /* the sector being aged                       */
#define REFERENCE_ADDR          0x073000u  /* thermal control                             */
#define CHECKPOINT_ADDR         0x06B000u  /* progress record, ~1 write per 10,000 cycles  */

extern "C" uint32_t _FS_start;
extern "C" uint32_t _FS_end;

#define FLASH_BASE      0x40200000u
#define SECTOR_SIZE     4096u

#define CKPT_MAGIC      0x57454152u   /* "WEAR" */
#define CKPT_VERSION    1u

/* Saved progress. Stored as whole uint32 words so it can be read and written directly. */
typedef struct {
    uint32_t magic;
    uint32_t version;
    uint32_t target_addr;
    uint32_t run_cycles;            /* cycles completed in this run                    */
    uint32_t lifetime_cycles;       /* all cycles ever taken by the target sector      */
    uint32_t failed_cycles;         /* cycles with any erase/program/verify failure    */
    uint32_t total_bit_errors;
    uint32_t first_anomaly_lifetime;/* lifetime cycle of the first anomaly; 0 = none   */
} checkpoint_t;

static uint32_t g_target = 0, g_reference = 0, g_ckpt_sector = 0;
static uint8_t  g_pattern[256];
static uint8_t  g_readback[256];
static checkpoint_t g_ck;

static uint32_t g_erase_us_sum = 0, g_erase_us_max = 0;
static uint32_t g_prog_us_sum  = 0, g_prog_us_max  = 0;
static uint32_t g_window_bits  = 0, g_window_bytes = 0;

static uint32_t popcount8(uint8_t v)
{
    uint32_t c = 0;
    while (v) { c += (v & 1u); v >>= 1; }
    return c;
}

/* ---- bit-error diagnostics ---------------------------------------------------
 * On any wrong byte, log WHERE (stage, sector offset, bit mask) and re-read that chunk
 * DIAG_REREADS times. A mismatch that persists on every re-read was stored wrong in the
 * cells (weak cell -> wear); one that vanishes was a transient read/bus glitch. Offsets
 * that fail again later are flagged as REPEAT (a genuinely failing cell). RAM-only; the
 * checkpoint format is unchanged so an in-progress run resumes. */
#define DIAG_REREADS          3u
#define DIAG_MAX_LINES_CYCLE  8u
#define DIAG_SEEN_MAX         32u

static uint16_t g_seen_off[DIAG_SEEN_MAX];
static uint8_t  g_seen_bits[DIAG_SEEN_MAX];
static uint32_t g_seen_n = 0;
static uint32_t g_diag_lines = 0;
static uint8_t  g_reread[256];

static void diag_byte(const char *stage, uint32_t lifetime, uint32_t chunk_addr,
                      uint32_t sector_off, size_t i, uint8_t expected, uint8_t got)
{
    if (g_diag_lines >= DIAG_MAX_LINES_CYCLE) return;
    g_diag_lines++;

    uint8_t xr = (uint8_t)(expected ^ got);
    uint32_t persist = 0;
    char rereads[48];
    size_t pos = 0;
    for (uint32_t k = 0; k < DIAG_REREADS; ++k) {
        uint8_t v = 0xEE;
        bool ok = ESP.flashRead(chunk_addr, (uint32_t *)g_reread, sizeof(g_reread));
        if (ok) {
            v = g_reread[i];
            if (v != expected) persist++;
        }
        pos += snprintf(rereads + pos, sizeof(rereads) - pos, "%s%s%02X",
                        k ? ":" : "", ok ? "" : "ERR", v);
    }

    uint16_t off = (uint16_t)(sector_off + i);
    bool repeat = false;
    for (uint32_t s = 0; s < g_seen_n; ++s) {
        if (g_seen_off[s] == off && (g_seen_bits[s] & xr)) { repeat = true; break; }
    }
    if (!repeat && g_seen_n < DIAG_SEEN_MAX) {
        g_seen_off[g_seen_n] = off;
        g_seen_bits[g_seen_n] = xr;
        g_seen_n++;
    }

    Serial.printf("# BITERR lifetime=%u stage=%s addr=0x%06X offset=%u expected=0x%02X got=0x%02X "
                  "xor=0x%02X rereads=%s persistent=%u/%u %s\n",
                  lifetime, stage, (unsigned)(chunk_addr + i), (unsigned)off, expected, got, xr,
                  rereads, persist, DIAG_REREADS,
                  repeat ? "REPEAT" : (persist == DIAG_REREADS ? "STORED" :
                           (persist == 0 ? "TRANSIENT" : "INTERMITTENT")));
}

/* Validate an absolute address and return its sector index; 0 if unsafe. */
static uint32_t safe_sector(uint32_t addr, const char *label)
{
    uint32_t sketch_sz = ESP.getSketchSize();
    uint32_t free_ota  = ESP.getFreeSketchSpace();
    uint32_t fs_start  = (uint32_t)&_FS_start - FLASH_BASE;
    uint32_t ota_start = (sketch_sz + SECTOR_SIZE - 1u) & ~(SECTOR_SIZE - 1u);
    uint32_t ota_end   = ota_start + free_ota;

    addr &= ~(SECTOR_SIZE - 1u);
    if (addr < ota_start + SECTOR_SIZE) {
        Serial.printf("  [ABORT] %s 0x%06X is at/below the sketch (OTA base 0x%06X)\n",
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

static bool plan_targets(void)
{
    uint32_t chip_size = ESP.getFlashChipRealSize();
    uint32_t sketch_sz = ESP.getSketchSize();
    uint32_t free_ota  = ESP.getFreeSketchSpace();
    uint32_t fs_start  = (uint32_t)&_FS_start - FLASH_BASE;
    uint32_t fs_end    = (uint32_t)&_FS_end   - FLASH_BASE;
    uint32_t ota_start = (sketch_sz + SECTOR_SIZE - 1u) & ~(SECTOR_SIZE - 1u);

    Serial.println();
    Serial.println(F("--- flash layout ---"));
    Serial.printf("  chip size        : %u bytes (%u KB)\n", chip_size, chip_size / 1024u);
    Serial.printf("  running sketch   : 0x%06X .. 0x%06X\n", 0u, sketch_sz);
    Serial.printf("  OTA staging area : 0x%06X .. 0x%06X  (%u KB, unused unless OTA)\n",
                  ota_start, ota_start + free_ota, free_ota / 1024u);
    Serial.printf("  filesystem       : 0x%06X .. 0x%06X\n", fs_start, fs_end);

    g_target      = safe_sector(TARGET_ADDR, "target");
    g_reference   = safe_sector(REFERENCE_ADDR, "reference");
    g_ckpt_sector = safe_sector(CHECKPOINT_ADDR, "checkpoint");
    if (g_target == 0 || g_reference == 0 || g_ckpt_sector == 0) return false;
    if (g_target == g_reference || g_target == g_ckpt_sector || g_reference == g_ckpt_sector) {
        Serial.println(F("  [ABORT] target, reference and checkpoint must be different sectors"));
        return false;
    }

    Serial.printf("  >> TARGET     : sector %u (0x%06X) -- aged every cycle\n",
                  g_target, g_target * SECTOR_SIZE);
    Serial.printf("  >> REFERENCE  : sector %u (0x%06X) -- thermal control\n",
                  g_reference, g_reference * SECTOR_SIZE);
    Serial.printf("  >> CHECKPOINT : sector %u (0x%06X) -- progress record\n",
                  g_ckpt_sector, g_ckpt_sector * SECTOR_SIZE);
    Serial.println(F("     all: above the sketch, below the filesystem, inside OTA space."));
    return true;
}

/* ---- checkpoint ------------------------------------------------------------ */

static bool checkpoint_load(checkpoint_t *out)
{
    uint32_t words[sizeof(checkpoint_t) / sizeof(uint32_t)];
    if (!ESP.flashRead(g_ckpt_sector * SECTOR_SIZE, words, sizeof(words))) return false;
    memcpy(out, words, sizeof(*out));
    return out->magic == CKPT_MAGIC && out->version == CKPT_VERSION &&
           out->target_addr == TARGET_ADDR;
}

static void checkpoint_save(const checkpoint_t *ck)
{
    uint32_t words[sizeof(checkpoint_t) / sizeof(uint32_t)];
    memcpy(words, ck, sizeof(words));
    if (!ESP.flashEraseSector(g_ckpt_sector) ||
        !ESP.flashWrite(g_ckpt_sector * SECTOR_SIZE, words, sizeof(words))) {
        Serial.println(F("# WARNING checkpoint save failed"));
    }
}

/* ---- wear ------------------------------------------------------------------ */

/* Erase+program the reference sector. Returns erase duration in us (0 on failure). */
static uint32_t cycle_reference(void)
{
    uint32_t t0 = micros();
    bool ok = ESP.flashEraseSector(g_reference);
    uint32_t erase_us = micros() - t0;
    if (!ok) return 0;

    uint32_t addr = g_reference * SECTOR_SIZE;
    for (uint32_t off = 0; off < SECTOR_SIZE; off += sizeof(g_pattern)) {
        ESP.flashWrite(addr + off, (uint32_t *)g_pattern, sizeof(g_pattern));
        yield();
    }
    return erase_us;
}

/* One full wear cycle on the target: erase, verify erased, program, verify written.
 * Returns false if ANY step failed or any bit was wrong. Bit errors from both checks go
 * into the error window together with the bytes they were counted over. */
static bool wear_cycle(uint32_t *bits_out, uint32_t lifetime)
{
    uint32_t addr = g_target * SECTOR_SIZE;
    uint32_t bits = 0;
    bool ok = true;
    g_diag_lines = 0;

    uint32_t t0 = micros();
    bool erase_ok = ESP.flashEraseSector(g_target);
    uint32_t erase_us = micros() - t0;
    g_erase_us_sum += erase_us;
    if (erase_us > g_erase_us_max) g_erase_us_max = erase_us;
    if (!erase_ok) { *bits_out = 0; return false; }

    /* Verify the erase left 0xFF -- a weakening sector usually fails here first. */
    for (uint32_t off = 0; off < SECTOR_SIZE; off += sizeof(g_readback)) {
        if (!ESP.flashRead(addr + off, (uint32_t *)g_readback, sizeof(g_readback))) {
            *bits_out = bits;
            return false;
        }
        for (size_t i = 0; i < sizeof(g_readback); ++i) {
            if (g_readback[i] != 0xFF) {
                bits += popcount8((uint8_t)(g_readback[i] ^ 0xFF));
                diag_byte("erase_verify", lifetime, addr + off, off, i, 0xFF, g_readback[i]);
            }
        }
        g_window_bytes += sizeof(g_readback);
        yield();
    }

    t0 = micros();
    bool prog_ok = true;
    for (uint32_t off = 0; off < SECTOR_SIZE; off += sizeof(g_pattern)) {
        if (!ESP.flashWrite(addr + off, (uint32_t *)g_pattern, sizeof(g_pattern))) {
            prog_ok = false;
            break;
        }
    }
    uint32_t prog_us = micros() - t0;
    g_prog_us_sum += prog_us;
    if (prog_us > g_prog_us_max) g_prog_us_max = prog_us;
    if (!prog_ok) ok = false;

    /* Read back and count bit errors -- the NOR analogue of an ECC correction rate. */
    for (uint32_t off = 0; off < SECTOR_SIZE && prog_ok; off += sizeof(g_readback)) {
        if (!ESP.flashRead(addr + off, (uint32_t *)g_readback, sizeof(g_readback))) {
            ok = false;
            break;
        }
        for (size_t i = 0; i < sizeof(g_readback); ++i) {
            if (g_readback[i] != g_pattern[i]) {
                bits += popcount8((uint8_t)(g_readback[i] ^ g_pattern[i]));
                diag_byte("program_verify", lifetime, addr + off, off, i, g_pattern[i], g_readback[i]);
            }
        }
        g_window_bytes += sizeof(g_readback);
        yield();
    }

    *bits_out = bits;
    return ok && bits == 0;
}

static void print_header(void)
{
    Serial.println(F("# ESP8266 NOR run-to-failure. bbm_lut_* are 0: NOR has no bad-block table."));
    Serial.println(F("# ecc_correction_rate = raw read-back bit-error rate over the row's window."));
    Serial.println(F("# pe_fail_count = cumulative FAILED CYCLES (each cycle counted at most once)."));
    Serial.println(F("# Read the SLOPE of delta_erase_us vs cycle; ref/delta empty on close-up rows."));
    Serial.println(F("cycle,ecc_correction_rate,bbm_lut_used,bbm_lut_capacity,pe_fail_count,"
                     "prog_latency_us,erase_latency_us,prog_max_us,erase_max_us,"
                     "ref_erase_us,delta_erase_us,lifetime_cycles,bit_errors,row_kind"));
}

/* Emit one CSV row covering the cycles since the previous row. */
static void emit_row(uint32_t cycles_in_row, bool with_reference, const char *kind)
{
    uint32_t tgt_avg  = cycles_in_row ? (g_erase_us_sum / cycles_in_row) : 0u;
    uint32_t prog_avg = cycles_in_row ? (g_prog_us_sum / cycles_in_row) : 0u;
    float err_rate = (g_window_bytes > 0)
                   ? (float)g_window_bits / (float)(g_window_bytes * 8u) : 0.0f;

    Serial.printf("%u,%.8f,0,0,%u,%u,%u,%u,%u,",
                  g_ck.run_cycles, err_rate, g_ck.failed_cycles,
                  prog_avg, tgt_avg, g_prog_us_max, g_erase_us_max);
    if (with_reference) {
        /* Measure the reference IMMEDIATELY after the target, at the same die temperature. */
        uint32_t ref_us = cycle_reference();
        Serial.printf("%u,%d,", ref_us, (int)tgt_avg - (int)ref_us);
    } else {
        Serial.print(F(",,"));
    }
    Serial.printf("%u,%u,%s\n", g_ck.lifetime_cycles, g_window_bits, kind);

    g_erase_us_sum = g_erase_us_max = 0;
    g_prog_us_sum = g_prog_us_max = 0;
    g_window_bits = g_window_bytes = 0;
}

void setup()
{
    Serial.begin(115200);
    delay(500);
    Serial.println();
    Serial.println(F("=== Storage-Health-Aware OTA :: ESP8266 NOR run-to-failure ==="));

    for (size_t i = 0; i < sizeof(g_pattern); ++i) {
        g_pattern[i] = (uint8_t)(i * 7u + 13u);
    }

    if (!plan_targets()) {
        Serial.println(F("[halt] could not place all sectors safely -- nothing written."));
        return;
    }

    bool resumed = false;
#if !WEAR_RESET_CHECKPOINT
    resumed = checkpoint_load(&g_ck);
#endif
    if (resumed) {
        Serial.printf("  checkpoint: run cycle %u, lifetime %u, failed cycles %u, bit errors %u, "
                      "first anomaly at lifetime %u\n",
                      g_ck.run_cycles, g_ck.lifetime_cycles, g_ck.failed_cycles,
                      g_ck.total_bit_errors, g_ck.first_anomaly_lifetime);
    } else {
        memset(&g_ck, 0, sizeof(g_ck));
        g_ck.magic = CKPT_MAGIC;
        g_ck.version = CKPT_VERSION;
        g_ck.target_addr = TARGET_ADDR;
        g_ck.lifetime_cycles = PRIOR_LIFETIME_CYCLES;
        Serial.printf("  no checkpoint: new run, target lifetime starts at ~%u cycles\n",
                      PRIOR_LIFETIME_CYCLES);
    }

#if !WEAR_ARMED
    Serial.println();
    Serial.println(F("*** DRY RUN -- WEAR_ARMED is 0, nothing was written. ***"));
    Serial.println(F("Check the layout above, then set WEAR_ARMED to 1 and reflash."));
#else
    if (g_ck.failed_cycles >= WEAR_STOP_AFTER_FAILED || g_ck.run_cycles >= WEAR_MAX_CYCLES) {
        Serial.println(F("# checkpoint says this run already finished; set WEAR_RESET_CHECKPOINT 1 to start over"));
        Serial.println(F("# run complete"));
        return;
    }

    Serial.println();
    /* Parsed by tools/capture_wear_run.py for the progress bar -- keep the wording. */
    Serial.printf("ARMED: max %u cycles on sector %u, resuming from run cycle %u, lifetime %u.\n",
                  WEAR_MAX_CYCLES, g_target, g_ck.run_cycles, g_ck.lifetime_cycles);
    Serial.println(F("Capture this serial stream to a .csv file. Starting in 3s..."));
    delay(3000);

    print_header();
    uint32_t in_row = 0;
    uint32_t detail_left = 0;
    const char *stop_reason = "reached WEAR_MAX_CYCLES";

    while (g_ck.run_cycles < WEAR_MAX_CYCLES) {
        uint32_t bits = 0;
        bool ok = wear_cycle(&bits, g_ck.lifetime_cycles + 1u);
        g_ck.run_cycles++;
        g_ck.lifetime_cycles++;
        in_row++;
        g_window_bits += bits;
        g_ck.total_bit_errors += bits;

        bool anomaly = !ok || bits > 0;
        if (!ok) g_ck.failed_cycles++;
        if (anomaly && g_ck.first_anomaly_lifetime == 0) {
            g_ck.first_anomaly_lifetime = g_ck.lifetime_cycles;
            Serial.printf("# FIRST ANOMALY at run cycle %u (lifetime %u): failed=%d bit_errors=%u\n",
                          g_ck.run_cycles, g_ck.lifetime_cycles, ok ? 0 : 1, bits);
            /* Close the normal row so the close-up starts cleanly at this cycle. */
            emit_row(in_row, false, "pre_anomaly");
            in_row = 0;
            detail_left = WEAR_DETAIL_CYCLES;
            checkpoint_save(&g_ck);
        } else if (detail_left > 0) {
            emit_row(in_row, false, "close");
            in_row = 0;
            detail_left--;
        } else if ((g_ck.run_cycles % WEAR_SAMPLE_EVERY) == 0) {
            emit_row(in_row, true, "normal");
            in_row = 0;
        }

        if ((g_ck.run_cycles % CHECKPOINT_EVERY) == 0) {
            checkpoint_save(&g_ck);
        }
        if (g_ck.failed_cycles >= WEAR_STOP_AFTER_FAILED) {
            stop_reason = "failure threshold reached";
            break;
        }
        yield();
    }

    if (in_row > 0) emit_row(in_row, false, "close");
    checkpoint_save(&g_ck);
    Serial.printf("# stopped: %s\n", stop_reason);
    Serial.printf("# totals: run_cycles=%u lifetime_cycles=%u failed_cycles=%u bit_errors=%u "
                  "first_anomaly_lifetime=%u\n",
                  g_ck.run_cycles, g_ck.lifetime_cycles, g_ck.failed_cycles,
                  g_ck.total_bit_errors, g_ck.first_anomaly_lifetime);
    Serial.println(F("# run complete"));
#endif
}

void loop() { delay(10000); }
