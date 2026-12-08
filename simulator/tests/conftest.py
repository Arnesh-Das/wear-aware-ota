"""Make the simulator/ directory importable as the test root.

Allows ``from src.gate import ...`` regardless of where pytest is invoked from.
"""

import sys
from pathlib import Path

SIM_ROOT = Path(__file__).resolve().parent.parent
if str(SIM_ROOT) not in sys.path:
    sys.path.insert(0, str(SIM_ROOT))

# Repo root holds the shared gate_test_vectors.json (one level above simulator/).
REPO_ROOT = SIM_ROOT.parent
