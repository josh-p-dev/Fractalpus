"""Backward-compatible shim forwarding to benchmarks.epistemic.policy_tournament.extinction_tracker."""

from pathlib import Path
import runpy
import sys

if __name__ in ("__main__", "<run_path>") or __name__ not in sys.modules:
    _target = (
        Path(__file__).resolve().parents[3]
        / "benchmarks"
        / "epistemic"
        / "policy_tournament"
        / "extinction_tracker.py"
    )
    globals().update(runpy.run_path(str(_target), run_name=__name__))
else:
    from benchmarks.epistemic.policy_tournament import extinction_tracker as _impl

    sys.modules[__name__] = _impl
