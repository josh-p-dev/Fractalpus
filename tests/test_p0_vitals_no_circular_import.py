"""Regression tests ensuring fractalpus.vitals has no circular import with compiler/autopilot."""

from __future__ import annotations

import subprocess
import sys


def test_smartscripts_compiler_and_vitals_import_cleanly() -> None:
    """Importing compiler -> reflex_harvester -> vitals in a fresh process must succeed."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import fractalpus.smartscripts.compiler; "
                "import fractalpus.consolidation.reflex_harvester; "
                "import fractalpus.vitals"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"


def test_vitals_wave_verifier_lazy_exports() -> None:
    """PEP 562 __getattr__ must lazily expose all wave_verifier_live_dispatch symbols."""
    from fractalpus import vitals

    expected = (
        "WAVE_VERIFIER_DISPATCH_SCHEMA_VERSION",
        "VerifierReceipt",
        "VerifierSpec",
        "WaveVerifierBatchReceipt",
        "build_default_wave_verifier_registry",
        "dispatch_wave_verifiers",
    )
    for name in expected:
        assert name in vitals.__all__
        value = getattr(vitals, name)
        assert value is not None

    registry = vitals.build_default_wave_verifier_registry()
    required_names = {
        "spec_code_drift",
        "artifact_retention_dr",
        "canon_law1_bypass_and_latency",
        "portfolio_rollup_certifier",
    }
    assert required_names.issubset({spec.name for spec in registry})


def test_vitals_import_does_not_eagerly_load_wave_verifier_or_autopilot() -> None:
    """Importing fractalpus.vitals alone must not pull in wave_verifier_live_dispatch or autopilot."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, fractalpus.vitals; "
                "assert 'fractalpus.vitals.wave_verifier_live_dispatch' not in sys.modules; "
                "assert 'fractalpus.autopilot' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
