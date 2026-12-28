"""Backward-compatible shim forwarding to benchmarks.epistemic.policy_tournament.blind_decomp_protocol."""

from pathlib import Path
import runpy
import sys

if __name__ in ("__main__", "<run_path>") or __name__ not in sys.modules:
    _target = (
        Path(__file__).resolve().parents[3]
        / "benchmarks"
        / "epistemic"
        / "policy_tournament"
        / "blind_decomp_protocol.py"
    )
    globals().update(runpy.run_path(str(_target), run_name=__name__))
else:
    from benchmarks.epistemic.policy_tournament import blind_decomp_protocol as _impl

    sys.modules[__name__] = _impl
