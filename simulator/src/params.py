"""Provenance-tagged parameter store.

Loads ``data/literature/wear_params.json`` and exposes the parameters along with
their provenance (datasheet / literature / assumption / chip). This single loader is
reused by:

  * wear_model.py   -- to build the failure/telemetry curves,
  * calibration.py  -- to rewrite assumption/literature params with chip-anchored ones
                       and to drive the sensitivity sweep,
  * the assumptions report -- printed on every sim run, listing every 'assumption'.

Keeping provenance attached to each value is what lets us honestly answer the
reviewer question "where did this number come from?" for every constant.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path


# Resolve data/literature/wear_params.json relative to the simulator/ root.
_THIS = Path(__file__).resolve()
SIMULATOR_ROOT = _THIS.parent.parent          # simulator/
DATA_DIR = SIMULATOR_ROOT / "data"
LITERATURE_DIR = DATA_DIR / "literature"
CHIP_LOGS_DIR = DATA_DIR / "chip_logs"
DEFAULT_PARAMS_FILE = LITERATURE_DIR / "wear_params.json"

# Provenance classes, ordered weakest -> strongest evidence.
PROVENANCE_CLASSES = ("assumption", "literature", "datasheet", "chip")


@dataclass(frozen=True)
class Param:
    """A single parameter with its value and provenance."""

    name: str
    value: float
    units: str
    provenance: str   # one of PROVENANCE_CLASSES
    source: str

    @property
    def is_assumption(self) -> bool:
        return self.provenance == "assumption"


class ParamStore:
    """Dict-like container of Param objects loaded from a JSON params file."""

    def __init__(self, params: dict[str, Param], origin: Path | None = None):
        self._params = params
        self.origin = origin

    # ---- construction -------------------------------------------------------
    @classmethod
    def load(cls, path: Path | str = DEFAULT_PARAMS_FILE) -> ParamStore:
        path = Path(path)
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        params: dict[str, Param] = {}
        for name, entry in doc["params"].items():
            prov = entry["provenance"]
            if prov not in PROVENANCE_CLASSES:
                raise ValueError(
                    f"param '{name}' has unknown provenance '{prov}' "
                    f"(expected one of {PROVENANCE_CLASSES})"
                )
            params[name] = Param(
                name=name,
                value=float(entry["value"]),
                units=entry.get("units", ""),
                provenance=prov,
                source=entry.get("source", ""),
            )
        return cls(params, origin=path)

    # ---- access -------------------------------------------------------------
    def __getitem__(self, name: str) -> Param:
        return self._params[name]

    def __contains__(self, name: str) -> bool:
        return name in self._params

    def value(self, name: str) -> float:
        """Convenience: numeric value of a parameter."""
        return self._params[name].value

    def values(self) -> dict[str, float]:
        """All parameters as a plain name->value dict (handy for wear-model math)."""
        return {n: p.value for n, p in self._params.items()}

    def all(self) -> list[Param]:
        return list(self._params.values())

    def assumptions(self) -> list[Param]:
        return [p for p in self._params.values() if p.is_assumption]

    def by_provenance(self) -> dict[str, list[Param]]:
        out: dict[str, list[Param]] = {c: [] for c in PROVENANCE_CLASSES}
        for p in self._params.values():
            out[p.provenance].append(p)
        return out

    # ---- mutation (returns new stores; ParamStore stays effectively immutable) ----
    def with_override(self, name: str, value: float, provenance: str, source: str) -> ParamStore:
        """Return a new store with one parameter replaced.

        Used by calibration.py to swap an 'assumption'/'literature' value for a
        chip-anchored one while recording the new provenance/source.
        """
        if provenance not in PROVENANCE_CLASSES:
            raise ValueError(f"unknown provenance '{provenance}'")
        new = dict(self._params)
        old = new.get(name)
        if old is None:
            new[name] = Param(name, value, "", provenance, source)
        else:
            new[name] = replace(old, value=value, provenance=provenance, source=source)
        return ParamStore(new, origin=self.origin)

    def with_scaled(self, name: str, factor: float) -> ParamStore:
        """Return a new store with ``name`` multiplied by ``factor`` (sensitivity sweep)."""
        old = self._params[name]
        return self.with_override(
            name, old.value * factor, old.provenance,
            old.source + f" [sensitivity x{factor:g}]",
        )


def format_assumptions_report(store: ParamStore) -> str:
    """Render the assumptions report printed on every sim run.

    Lists every parameter tagged 'assumption' so a reviewer can see, at run time,
    exactly which numbers are NOT yet sourced.
    """
    lines = []
    lines.append("=" * 72)
    lines.append("ASSUMPTIONS REPORT  (non-sourced values -- calibration targets)")
    lines.append(f"params file: {store.origin}")
    lines.append("=" * 72)
    by_prov = store.by_provenance()
    counts = {c: len(by_prov[c]) for c in PROVENANCE_CLASSES}
    lines.append(
        "provenance tally: "
        + ", ".join(f"{c}={counts[c]}" for c in PROVENANCE_CLASSES)
    )
    lines.append("-" * 72)
    assumptions = store.assumptions()
    if not assumptions:
        lines.append("(none -- every parameter is datasheet/literature/chip derived)")
    else:
        for p in assumptions:
            lines.append(f"  [ASSUMPTION] {p.name} = {p.value:g} {p.units}")
            lines.append(f"               {p.source}")
    lines.append("=" * 72)
    return "\n".join(lines)
