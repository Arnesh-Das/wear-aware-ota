"""Guard the firmware's compiled-in parity vectors against drift.

The C gate ships a self-test (firmware/main/health_gate.c, kVectors[]) that mirrors the
shared gate_test_vectors.json. We can't run the on-device C self-test here, but we CAN
assert that the C vector table lists the same cases with the same expected decisions as
the JSON. If someone edits the JSON (or gate.py) without updating the C table, this fails.

This complements test_gate_parity.py (which proves gate.py == JSON). Together they pin all
three artifacts -- gate.py, the JSON, and the C self-test table -- to one contract.
"""

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
VECTORS = REPO_ROOT / "gate_test_vectors.json"
FIRMWARE_GATE_C = REPO_ROOT / "firmware" / "main" / "health_gate.c"

_GATE_TOKEN = re.compile(r"GATE_(ADMIT|DEFER|ESCALATE)")


def _c_expectations() -> dict[str, str]:
    """Parse {name -> expected GATE_* decision} from the C kVectors table.

    For each case the expected decision is the LAST GATE_* token in that case's block
    (the per-case config never contains GATE_* tokens, so the first GATE_* after the name
    is the expected value)."""
    text = FIRMWARE_GATE_C.read_text(encoding="utf-8")
    # Names appear as the first string literal of each kVectors entry: { "name",
    name_iter = list(re.finditer(r'\{\s*"([a-z0-9_]+)"\s*,', text))
    out: dict[str, str] = {}
    for i, m in enumerate(name_iter):
        name = m.group(1)
        start = m.end()
        end = name_iter[i + 1].start() if i + 1 < len(name_iter) else len(text)
        block = text[start:end]
        tok = _GATE_TOKEN.search(block)
        if tok:
            out[name] = "GATE_" + tok.group(1)
    return out


def test_firmware_table_matches_json():
    doc = json.loads(VECTORS.read_text(encoding="utf-8"))
    json_expected = {c["name"]: c["expected"] for c in doc["cases"]}
    c_expected = _c_expectations()

    missing = set(json_expected) - set(c_expected)
    assert not missing, f"cases in JSON but missing from firmware health_gate.c: {sorted(missing)}"

    mismatched = {
        name: (json_expected[name], c_expected[name])
        for name in json_expected
        if c_expected[name] != json_expected[name]
    }
    assert not mismatched, f"firmware vector expectations differ from JSON: {mismatched}"
