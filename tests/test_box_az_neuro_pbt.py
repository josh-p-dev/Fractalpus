"""Behavioral & adversarial tests for Neuro-Symbolic PBT Synthesizer & Shrinker (#2129)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from fractalpus.commands import discover_commands
from fractalpus.neuro_pbt import (
    render_pbt_harness,
    run_pbt_suite,
    shrink_counterexample,
    synthesize_invariants,
)

_CLEAN_MODULE_SRC = '''"""Sample domain module with algebraic, round-trip, and metamorphic contracts."""

from __future__ import annotations

import base64


def encode_text(text: str) -> str:
    """Encode UTF-8 text into URL-safe base64."""
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


def decode_text(payload: str) -> str:
    """Decode URL-safe base64 back into UTF-8 text."""
    return base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8")


def normalize_tag(tag: str) -> str:
    """Normalize a tag by stripping whitespace and lowercasing (idempotent)."""
    return " ".join(tag.strip().lower().split())


def sort_scores(scores: list[int]) -> list[int]:
    """Return a non-decreasing copy of scores (preserves length, permutation-invariant)."""
    return sorted(scores)


def add_pair(a: int, b: int) -> int:
    """Commutative integer addition."""
    return a + b


def clamp_unit(x: float) -> float:
    """Clamp x to be between 0.0 and 1.0."""
    return max(0.0, min(1.0, x))
'''

_BUGGY_MODULE_SRC = '''"""Module with an injected metamorphic bug on lists of length >= 3."""

from __future__ import annotations


def sort_numbers(xs: list[int]) -> list[int]:
    """Return a sorted list of integers."""
    out = sorted(xs)
    # Injected bug: corrupts ordering whenever list has 3+ distinct elements
    if len(out) >= 3 and out[0] < out[-1]:
        out[0], out[-1] = out[-1], out[0]
    return out
'''


def test_synthesize_and_run_clean_module_passes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")
    mod_file = tmp_path / "clean_domain.py"
    mod_file.write_text(_CLEAN_MODULE_SRC, encoding="utf-8")

    synth = synthesize_invariants(mod_file, use_jev=True)
    assert synth.extraction_mode == "deterministic_fallback"
    assert synth.jev_call_id is None

    kinds = {spec.kind for spec in synth.specs}
    assert "round_trip" in kinds
    assert "idempotence" in kinds
    assert "monotonicity" in kinds
    assert "length_preservation" in kinds
    assert "permutation_invariance" in kinds
    assert "commutativity" in kinds
    assert "boundedness" in kinds
    assert "type_contract" in kinds

    report = run_pbt_suite(mod_file, synth.specs, trials=40, seed=1337)
    assert report.ok, f"Unexpected counterexamples: {report.counterexamples}"
    assert report.passed == len(synth.specs)
    assert report.failed == 0


def test_runner_catches_injected_bug_and_shrinks_counterexample(tmp_path: Path) -> None:
    buggy_file = tmp_path / "buggy_sorter.py"
    buggy_file.write_text(_BUGGY_MODULE_SRC, encoding="utf-8")

    report = run_pbt_suite(buggy_file, trials=80, seed=7, use_jev=False)
    assert not report.ok
    assert report.failed >= 1

    mono_failures = [ce for ce in report.counterexamples if ce.kind == "monotonicity"]
    assert mono_failures, f"Expected monotonicity failure, got: {report.counterexamples}"
    ce = mono_failures[0]

    orig_xs = ce.original_input["xs"]
    min_xs = ce.minimal_counterexample["xs"]
    assert len(min_xs) == 3
    assert len(min_xs) <= len(orig_xs)
    assert ce.shrink_steps > 0
    # Verify the minimal counterexample is genuinely 1-minimal for the bug:
    # 3 elements with min < max (e.g. [0, 0, 1] or similar small ints)
    assert min(min_xs) < max(min_xs)
    assert sum(abs(v) for v in min_xs) <= sum(abs(v) for v in orig_xs)


def test_shrinker_reduces_large_input_to_minimal_witness() -> None:
    large = {"xs": [100, -45, 72, 19, -8, 33, 4]}
    res = shrink_counterexample(large, lambda d: len(d["xs"]) >= 3)
    assert res.minimal_counterexample == {"xs": [0, 0, 0]}
    assert res.shrink_steps > 0


def test_rendered_harness_compiles_and_executes(tmp_path: Path) -> None:
    mod_file = tmp_path / "clean_domain.py"
    mod_file.write_text(_CLEAN_MODULE_SRC, encoding="utf-8")

    synth = synthesize_invariants(mod_file, use_jev=False)
    harness_src = render_pbt_harness(synth.specs, str(mod_file), trials=20, seed=99)
    compile(harness_src, "generated_pbt_harness.py", "exec")

    harness_path = tmp_path / "run_pbt_harness.py"
    harness_path.write_text(harness_src, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    proc = subprocess.run(
        [sys.executable, str(harness_path)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"Harness failed:\n{proc.stdout}\n{proc.stderr}"
    assert "PBT Summary: passed=" in proc.stdout


def test_cli_auto_discovery_and_json_execution(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")
    registry = discover_commands()
    assert "neuro-pbt" in registry

    mod_file = tmp_path / "clean_domain.py"
    mod_file.write_text(_CLEAN_MODULE_SRC, encoding="utf-8")

    synth_proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "neuro-pbt", "synth", str(mod_file), "--json", "--no-jev"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert synth_proc.returncode == 0, synth_proc.stderr
    synth_payload = json.loads(synth_proc.stdout)
    assert synth_payload["extraction_mode"] == "deterministic_fallback"
    assert synth_payload["spec_count"] >= 5

    run_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "neuro-pbt",
            "run",
            str(mod_file),
            "--trials",
            "25",
            "--seed",
            "42",
            "--json",
            "--no-jev",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run_proc.returncode == 0, run_proc.stderr
    run_payload = json.loads(run_proc.stdout)
    assert run_payload["ok"] is True
    assert run_payload["failed"] == 0
    assert run_payload["trials"] == 25
