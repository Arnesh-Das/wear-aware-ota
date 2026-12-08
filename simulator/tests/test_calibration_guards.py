"""Guards on which chip logs are allowed to reach the wear-model calibration.

simulator/data/chip_logs/ is a drop directory: real captures land there straight from the
serial capture tools. Two kinds of file must NOT be fitted, and both have actually
occurred during hardware bring-up:

  * files with a different schema entirely (an A/B thermal-control run has 3 columns) --
    these used to raise IndexError partway through loading;
  * NOR-flash logs, where bbm_lut_capacity is structurally 0 because the part has no
    bad-block LUT at all. These are real, valuable data (see docs/wear_experiment.md) but
    their ecc column is a raw bit-error rate, not an ECC correction rate. Fitting them
    would silently drag the calibrated parameters toward nonsense -- the worst kind of
    bug, because nothing crashes and the numbers merely become wrong.
"""

from __future__ import annotations

import pytest

from src.calibration import load_chip_logs

WEAR_HEADER = ("cycle,ecc_correction_rate,bbm_lut_used,bbm_lut_capacity,pe_fail_count,"
               "prog_latency_us,erase_latency_us,prog_max_us,erase_max_us")


def _write(tmp_path, name: str, text: str):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_nor_log_with_zero_lut_capacity_is_excluded(tmp_path):
    """bbm_lut_capacity=0 means 'this part has no LUT', not 'the LUT is empty'."""
    _write(tmp_path, "esp8266_nor.csv",
           f"# NOR run\n{WEAR_HEADER}\n"
           "100,0.0,0,0,0,24277,2451,24310,2455\n"
           "200,0.0,0,0,0,24277,2452,24281,2453\n")
    assert load_chip_logs(tmp_path) == []


def test_foreign_schema_is_skipped_not_fatal(tmp_path):
    """An A/B control run in the drop directory must not break the whole load."""
    _write(tmp_path, "wear_ab.csv", "iter,worn_us,fresh_us\n1,2459,2459\n2,2458,2459\n")
    _write(tmp_path, "good.csv",
           f"{WEAR_HEADER}\n"
           "100,0.01,1,20,0,300,2451,310,2455\n"
           "200,0.02,2,20,1,301,2452,311,2453\n")
    logs = load_chip_logs(tmp_path)
    assert [l.name for l in logs] == ["good.csv"], "the valid log must still load"


def test_valid_log_loads_with_latency_columns(tmp_path):
    _write(tmp_path, "nand.csv",
           f"{WEAR_HEADER}\n"
           "100,0.01,1,20,0,300,2451,310,2455\n"
           "200,0.02,2,20,1,301,2452,311,2453\n")
    logs = load_chip_logs(tmp_path)
    assert len(logs) == 1
    log = logs[0]
    assert log.bbm_capacity == 20
    assert list(log.pe_fail) == [0.0, 1.0]
    assert log.prog_latency_us is not None and list(log.prog_latency_us) == [300.0, 301.0]
    assert log.erase_latency_us is not None and list(log.erase_latency_us) == [2451.0, 2452.0]


def test_legacy_five_column_log_still_loads(tmp_path):
    """Captures predating the latency instrumentation must keep working."""
    _write(tmp_path, "legacy.csv",
           "cycle,ecc_correction_rate,bbm_lut_used,bbm_lut_capacity,pe_fail_count\n"
           "100,0.01,1,20,0\n200,0.02,2,20,1\n")
    logs = load_chip_logs(tmp_path)
    assert len(logs) == 1
    assert logs[0].prog_latency_us is None
    assert logs[0].erase_latency_us is None


def test_real_captured_nor_run_is_excluded_from_calibration():
    """The actual hardware capture in the repo must not reach the fitter."""
    names = [l.name for l in load_chip_logs()]
    assert not any(n.startswith("esp8266_nor") for n in names), \
        "a NOR endurance log leaked into calibration"
