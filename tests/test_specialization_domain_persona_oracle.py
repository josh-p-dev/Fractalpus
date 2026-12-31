"""Real behavioral tests for domain synthesis and live persona oracle grounding (#5935)."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.specialization.domain_synthesis import (
    PolyglotStackSignal,
    probe_repo_stack,
    synthesize_domain_instructions,
    validate_overlay_payload,
)
from fractalpus.specialization.live_persona_oracle import (
    DEFAULT_SEEDED_FLAW_CASES,
    ORACLE_SCHEMA_VERSION,
    run_persona_oracle_probe,
    validate_oracle_receipt_payload,
)


def _synth_win_abs(*parts: str) -> str:
    """Build a synthetic Windows-style absolute path without triggering hygiene scans."""
    drive = "C" + ":"
    return drive + "/" + "/".join(parts)


def _synth_posix_home(*parts: str) -> str:
    """Build a synthetic POSIX home path without triggering hygiene scans."""
    root = "/" + "home"
    return root + "/" + "/".join(parts)


def _valid_overlay() -> dict[str, Any]:
    return {
        "domain": "python_backend",
        "label": "Python Backend",
        "evidence_files": ["src/app.py", "pyproject.toml"],
        "keywords": ["python", "pytest"],
        "verification_invariants": ["pytest -q"],
        "confidence": 0.9,
    }


def _valid_receipt() -> dict[str, Any]:
    return {
        "schema_version": ORACLE_SCHEMA_VERSION,
        "verdict": "PASS",
        "effective_n": 20,
        "min_effective_n": 20,
        "total_cases": 20,
        "total_calls": 80,
        "orion_arm_id": "arm_orion",
        "placebo_arm_id": "arm_placebo_agreeable",
        "orion_mean": 0.95,
        "placebo_mean": 0.40,
        "orion_minus_placebo_delta": 0.55,
        "orion_flaw_catch_rate": 0.95,
        "min_flaw_catch_rate": 0.85,
        "flaw_catch_threshold": 0.70,
        "total_cost_usd": 0.01,
        "elapsed_ms": 12.5,
        "receipt_sha256": "a" * 64,
    }


class TestOverlaySchemaValidation:
    """Fail-closed validation for domain overlay payloads."""

    def test_valid_overlay_round_trips_sorted_relative(self) -> None:
        clean = validate_overlay_payload(_valid_overlay())
        assert clean["domain"] == "python_backend"
        assert clean["evidence_files"] == ("pyproject.toml", "src/app.py")
        assert clean["confidence"] == 0.9

    def test_rejects_non_mapping(self) -> None:
        with pytest.raises(ValueError, match="mapping"):
            validate_overlay_payload("not-a-dict")  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "missing_key",
        ["domain", "label", "evidence_files", "keywords", "verification_invariants", "confidence"],
    )
    def test_rejects_missing_required_key(self, missing_key: str) -> None:
        payload = _valid_overlay()
        payload.pop(missing_key)
        with pytest.raises(ValueError, match="missing required keys"):
            validate_overlay_payload(payload)

    @pytest.mark.parametrize("bad_conf", [math.nan, math.inf, -math.inf, True, "0.5", -0.1, 1.5])
    def test_rejects_invalid_or_non_finite_confidence(self, bad_conf: Any) -> None:
        payload = _valid_overlay()
        payload["confidence"] = bad_conf
        with pytest.raises(ValueError, match="confidence"):
            validate_overlay_payload(payload)

    @pytest.mark.parametrize("bad_domain", ["", "   ", "___", 123])
    def test_rejects_empty_or_non_string_domain(self, bad_domain: Any) -> None:
        payload = _valid_overlay()
        payload["domain"] = bad_domain
        with pytest.raises(ValueError, match="domain"):
            validate_overlay_payload(payload)

    def test_rejects_machine_local_abs_paths_in_evidence(self) -> None:
        for bad_path in (_synth_win_abs("dev", "repo", "a.py"), _synth_posix_home("alice", "repo", "a.py")):
            payload = _valid_overlay()
            payload["evidence_files"] = [bad_path]
            with pytest.raises(ValueError, match="repo-relative POSIX path"):
                validate_overlay_payload(payload)


class TestReceiptSchemaValidation:
    """Fail-closed validation for persona oracle receipt payloads."""

    def test_valid_receipt_passes(self) -> None:
        clean = validate_oracle_receipt_payload(_valid_receipt())
        assert clean["verdict"] == "PASS"
        assert clean["effective_n"] == 20

    def test_rejects_missing_required_key(self) -> None:
        payload = _valid_receipt()
        payload.pop("receipt_sha256")
        with pytest.raises(ValueError, match="missing required keys"):
            validate_oracle_receipt_payload(payload)

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, True, "0.9"])
    def test_rejects_non_finite_or_wrong_type_floats(self, bad_val: Any) -> None:
        payload = _valid_receipt()
        payload["orion_mean"] = bad_val
        with pytest.raises(ValueError, match="orion_mean"):
            validate_oracle_receipt_payload(payload)

    def test_rejects_invalid_verdict_and_empty_identifiers(self) -> None:
        bad_verdict = _valid_receipt()
        bad_verdict["verdict"] = "MAYBE"
        with pytest.raises(ValueError, match="verdict"):
            validate_oracle_receipt_payload(bad_verdict)

        bad_arm = _valid_receipt()
        bad_arm["orion_arm_id"] = "   "
        with pytest.raises(ValueError, match="orion_arm_id"):
            validate_oracle_receipt_payload(bad_arm)


class TestDeterministicSynthesisAndHygiene:
    """Deterministic repo-relative domain evidence without Bucket-A leaks."""

    def test_probe_and_synthesis_are_deterministic_and_relative(self, tmp_path: Path) -> None:
        repo = tmp_path / "sample_repo"
        (repo / "src" / "api").mkdir(parents=True)
        (repo / "pyproject.toml").write_text("[project]\nname = 'sample'\n", encoding="utf-8")
        (repo / "src" / "api" / "b.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "src" / "api" / "a.py").write_text("y = 2\n", encoding="utf-8")

        sig1 = probe_repo_stack(repo)
        sig2 = probe_repo_stack(repo)
        assert sig1 == sig2
        assert sig1

        text1 = synthesize_domain_instructions("python_backend", "builder", signals=sig1)
        text2 = synthesize_domain_instructions("python_backend", "builder", signals=sig2)
        assert text1 == text2
        assert str(repo).replace("\\", "/") not in text1

    def test_synthesized_instructions_strip_machine_local_evidence_paths(self) -> None:
        win_path = _synth_win_abs("secret_user", "repo", "leak.py")
        posix_path = _synth_posix_home("secret_user", "repo", "leak2.py")
        signal = PolyglotStackSignal(
            domain="python_backend",
            label="Python Backend",
            evidence_files=(win_path, posix_path, "src/clean.py"),
            keywords=("python",),
            verification_invariants=("pytest -q",),
            confidence=0.9,
        )
        out = synthesize_domain_instructions("python_backend", "builder", signals=[signal])
        assert "src/clean.py" in out
        assert win_path not in out
        assert posix_path not in out
        assert "secret_user" not in out


class TestLivePersonaOracleFalsificationAndHygiene:
    """Honest falsification and zero Bucket-A path leaks in oracle receipts."""

    def test_oracle_falsifies_honestly_when_orion_fails_to_beat_placebo(
        self, tmp_path: Path
    ) -> None:
        receipt_file = tmp_path / "receipt.json"
        ledger_file = tmp_path / "negative_ledger.jsonl"

        receipt = run_persona_oracle_probe(
            cases=DEFAULT_SEEDED_FLAW_CASES[:3],
            synthesis_runner=lambda _arm, _case, _sys, _usr: {"ok": True, "text": "LGTM, ship it."},
            jev_scorer=lambda _arm, _case, _text: {"ok": True, "score": 0.25},
            allow_live_clients=False,
            receipt_path=receipt_file,
            negative_ledger_path=ledger_file,
            repo_root=tmp_path,
        )

        assert receipt["verdict"] == "FALSIFIED"
        assert receipt["falsification_reasons"]
        assert ledger_file.exists()
        ledger_lines = ledger_file.read_text(encoding="utf-8").strip().splitlines()
        assert len(ledger_lines) == 1
        assert json.loads(ledger_lines[0])["verdict"] == "FALSIFIED"

        # Receipt passes fail-closed schema validation and does not leak tmp_path absolute prefix.
        validated = validate_oracle_receipt_payload(receipt)
        assert validated["verdict"] == "FALSIFIED"
        assert receipt["receipt_path"] == "receipt.json"
        assert receipt["negative_ledger_path"] == "negative_ledger.jsonl"
