# Hardware Endurance Experiment - ESP8266 NOR Flash

Measured wear data on real silicon, to sit alongside the Monte-Carlo simulation. This
records what was run, what was found, and - importantly - a false positive that was
caught by a control.

**Headline result: no measurable wear at 200,000 cycles -- twice the datasheet rated
endurance -- on any host-visible channel. An apparent wear signal at 10,000 cycles turned
out to be the board warming up, and a control experiment proved it.**

## Why one sector, not "the board"

Flash wear is **per-sector**, not per-device - there is no such thing as slightly ageing a
whole board. The experiment therefore ages one expendable 4 KB sector inside the **OTA
staging area** (above the running sketch, below the filesystem), a region unused unless an
OTA is in progress. If that sector died entirely the board would still boot, run, and
reflash over USB. The sketch refuses to run unless it can prove the target is in that
region.

## Run 1 - endurance curve (and the trap)

`firmware/esp8266_wear_stress/`, sector 83 (0x053000), 10,000 erase/program/verify cycles,
sampled every 100. ~15 minutes.

| Metric | Result |
|---|---|
| Erase latency | 2451 -> 2458 us (**+7 us, +0.22%**) |
| Trend | monotonic, **Pearson r = 0.915, r^2 = 0.84** |
| Slope | 0.55 us per 1000 cycles |
| Program latency | **24277 us - perfectly constant, every sample** |
| Read-back bit errors | 0 |
| P/E verification failures | 0 |

That erase-latency curve looks like a textbook wear signal: monotonic, strongly linear,
exactly the direction physics predicts. It is not.

**The confound:** the board warms up monotonically over a 15-minute continuous run, and
NOR erase timing is temperature-dependent. In single-sector data, *drift-vs-cycles* and
*drift-vs-elapsed-time* are indistinguishable - a regression against elapsed time fits
just as well. The r^2 = 0.84 is real; the causal attribution to wear was not established.

## Run 2 - the A/B control that settled it

`firmware/esp8266_wear_ab/` measures the **worn** sector (0x053000, 10k cycles) against a
**fresh** sector (0x063000, never written), **interleaved** - worn, fresh, worn, fresh  - 
with the order alternating each pair, after a 50-iteration warm-up to thermal steady
state. Any thermal, clock, or supply drift hits both sectors equally and **cancels in the
paired difference**. 300 paired samples.

| | Mean erase latency | sd |
|---|---|---|
| Worn sector (10,000 cycles) | 2459.06 us | 0.78 |
| Fresh sector (0 cycles) | 2459.02 us | 0.75 |

```
paired difference : +0.043 us   95% CI [-0.073, +0.159]
t = 0.73   p = 0.464   (two-sided, paired)
pairs where worn is slower: 33.0%
```

**Verdict: not significant.** Three things make this decisive rather than merely
inconclusive:

1. The 95% CI is **+/-0.16 us** - it excludes the +7 us "effect" by roughly 40x. This is a
   tight bound, not a failure to detect.
2. A **never-worn** sector, measured warm, reads **2459 us** - the same value the
   endurance run *ended* at. The fresh sector reproduces the entire "wear" curve.
3. Sample sd fell from 1.74 us (uncontrolled run) to 0.78 us once thermally settled,
   confirming temperature was the dominant variance source.

## What this means

- **No measurable endurance degradation at 10% of rated endurance.** Entirely expected:
  NOR is rated >=100,000 cycles and real parts often exceed that severalfold. A flat result
  here is the physically correct outcome, not a failed experiment.
- **Program timing carries no wear information at the host.** Program latency was
  *bit-for-bit constant* across 10,000 cycles because it is dominated by fixed SPI transfer
  cost. *(At the time this pointed to erase timing as the better channel. Run 3 below
  superseded that: erase timing showed no measurable wear either, so both are now logged
  only.)*
- **Latency measurements on a warming board are worthless without a control.** This is the
  transferable methodological finding.

## Consequence: the experiment now controls itself

`esp8266_wear_stress.ino` was rewritten so the control is built in. At every sample point
it also cycles a **reference sector**, and emits both plus their difference:

```
cycle,ecc_correction_rate,bbm_lut_used,bbm_lut_capacity,pe_fail_count,
prog_latency_us,erase_latency_us,prog_max_us,erase_max_us,ref_erase_us,delta_erase_us
```

**The wear signal is the SLOPE of `delta_erase_us` against cycle count** -- not the delta
itself. The delta carries a constant sector-to-sector offset (measured at +3.5 us between
sectors 83 and 115) that has nothing to do with wear and must be differenced out. `erase_latency_us` alone is thermally contaminated by construction and must not be fitted at all. The reference is cycled only at
sample points, so at `WEAR_SAMPLE_EVERY = 100` it accumulates 1% of the target's wear and
stays effectively fresh across the whole run.

Sector addresses are now **absolute**, not offsets from the OTA base. The OTA base moves
whenever sketch size changes, so an offset-based target would silently select a *different*
sector between builds - the run would appear to work perfectly while measuring the wrong
thing. (This bug was caught before it produced data.)

## Run 3 - 200,000 cycles (2x rated endurance), with the control built in

Sector 83 (already carrying the 10,000 cycles from run 1) against a fresh reference sector
115, the reference cycled once per 100 target cycles so it stays effectively unworn.

| Measure | Result |
|---|---|
| Cycles | **200,000** (2x the datasheet rated minimum) |
| Samples | 2,000 |
| Program/erase failures | **0** |
| Bit errors | **0** (rate exactly 0.00 throughout) |
| Program latency | 24216-24217 us (two distinct values across 2,000 samples) |

Slope of the thermally-controlled delta against cycle count:

```
slope   +0.000588 us per 1,000 cycles
95% CI  [+0.000108, +0.001068]      <- excludes zero
r^2     0.0029
total effect over 200,000 cycles: +0.118 us
```

### That interval excludes zero. It is still not wear.

Four reasons, and this distinction matters more than the number:

1. **The effect is below measurement resolution.** Timings are integers with a 1 us
   quantum. The total effect across 200,000 cycles is 0.118 us -- one eighth of a single
   measurement step. You cannot measure a fraction of your own resolution.
2. **r^2 = 0.0029.** Cycle count explains 0.3% of the variance. Detectable, but
   explanatorily worthless.
3. **It does not accumulate.** Delta per 25,000-cycle block: +3.51, +3.56, +3.59, +3.45,
   +3.50, +3.61, +3.80, +3.49. It wanders, and the final block is lower than the second and
   third. Wear accumulates monotonically; this does not.
4. **This is the large-sample trap.** At n = 2,000 any minuscule systematic bias crosses
   p < 0.05. Significance asks "is it exactly zero?"; effect size asks "does it matter?"
   Here the answer is 0.118 us against a 3.5 us sector-to-sector manufacturing difference --
   the apparent signal is 30x smaller than the noise floor between two sectors on one die.

### The control demonstrably worked

Raw target erase drifted 2457.5 -> 2460.7 us over the run; the reference drifted
2454.0 -> 2457.3 us. Both moved together, and the delta stayed flat at about +3.5
throughout. Without the built-in reference this run would have produced another
+3 us "wear curve" -- the same false positive as run 1, at 20x the cycle count.

### Conclusion

**At twice rated endurance this NOR part shows no measurable wear on any host-visible
channel**: no timing degradation, no bit errors, no failures. The bound is tight -- any
erase-timing effect is under 0.25 us across 200,000 cycles.

This is a quantified negative result, not a failed experiment. Its practical implication is
that host-visible timing is the wrong instrument for this job: a readable spare-block table
is a direct counter, requiring no attempt to extract a sub-microsecond signal from beneath a
3.5 us noise floor.

## Run 4 - run to failure (set up 2026-09-17, not yet run)

Same target (sector 83, ~210,350 cycles already) and reference (sector 115). Runs until 10
failed cycles or 2,000,000 more cycles (~17 h). New in the sketch:

- **Close-up:** after the first failed cycle or bit error, one CSV row per cycle for 1,000
  cycles (`row_kind = close`), so the approach to failure is visible, not averaged away.
- **Checkpoint** in sector 107 (0x06B000) every 10,000 cycles: a reset resumes the run and
  keeps the lifetime count (`lifetime_cycles` column).
- **Counting fix:** a cycle is counted as failed at most once, and erase-check bit errors are
  now counted over the bytes checked. Earlier runs had zero errors, so their data is unaffected.

The question: does erase timing or the bit-error rate move **before** the first failure? If
not, host-visible symptoms give no warning, and only a reserve counter can.

```bash
python tools/capture_wear_run.py --port COM7 --out esp8266_nor_to_failure.csv
# after a reset or power loss: same command plus --append
```

## Reproducing

```bash
# dry run first: prints the flash map, writes nothing
tools\bin\arduino-cli.exe compile --fqbn esp8266:esp8266:nodemcuv2 firmware/esp8266_wear_stress
tools\bin\arduino-cli.exe upload  --fqbn esp8266:esp8266:nodemcuv2 -p COM7 firmware/esp8266_wear_stress
tools\bin\arduino-cli.exe monitor -p COM7 --config baudrate=115200

# then set WEAR_ARMED to 1, reflash, and capture
python tools/capture_wear_run.py --port COM7

# A/B control
python tools/run_wear_ab.py --port COM7
```

## Limitations to state in the write-up

- n = 1 board, n = 1 flash part, n = 1 sector pair. No device-to-device variation.
- 10,000 cycles is 10% of the rated minimum; absence of wear here says nothing about
  behaviour near end of life.
- NOR flash has **no bad-block LUT and no ECC status register**, so the cliff-edge reserve
  signal - the causal variable in the simulation - **cannot be measured on this hardware
  at all**. The `bbm_lut_*` columns are emitted as 0 and are meaningless here. Only the
  NAND part (W25N01GV) or an eMMC/industrial-SD device can supply that signal.
- Ambient temperature was not instrumented, only controlled for by pairing.

## Data

| File | Contents |
|---|---|
| `simulator/data/chip_logs/esp8266_nor_20260907_134904.csv` | Run 1, 100 samples over 10k cycles |
| `simulator/data/wear_ab/wear_ab_20260907_141143.csv` | Run 2, 300 paired A/B samples |
| `simulator/data/chip_logs/esp8266_nor_200k.csv` | Run 3, 2,000 samples over 200,000 cycles |
