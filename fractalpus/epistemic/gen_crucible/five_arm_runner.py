"""Backward-compatible shim forwarding to benchmarks.epistemic.gen_crucible.five_arm_runner."""

from pathlib import Path
import runpy
import sys

if __name__ in ("__main__", "<run_path>") or __name__ not in sys.modules:
    _target = (
        Path(__file__).resolve().parents[3]
        / "benchmarks"
        / "epistemic"
        / "gen_crucible"
        / "five_arm_runner.py"
    )
    globals().update(runpy.run_path(str(_target), run_name=__name__))
else:
    from benchmarks.epistemic.gen_crucible import five_arm_runner as _impl

    sys.modules[__name__] = _impl
