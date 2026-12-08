"""Experiment drivers. Run from the simulator/ directory, e.g.::

    python -m experiments.rollout_compare
    python -m experiments.ablation

Each writes tables (and figures) to simulator/results/ and prints them to stdout.
Both print the assumptions report and the RNG seed so results are reproducible and
the provenance of every number is visible at run time.
"""
