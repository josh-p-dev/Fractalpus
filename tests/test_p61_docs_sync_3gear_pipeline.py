"""Behavioral tests for the P61 3-Gear Living Docs pipeline (S0 -> S1 Jev -> S2 DeepSeek)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.docs_sync import run_living_docs_pipeline
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0


def _create_minimal_repo(tmp_path: Path, readme_text: str) -> Path:
    """Create a minimal hermetic repo with pyproject.toml, manifest, and README.md."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus-test-fixture"\nversion = "3.4.0"\n',
        encoding="utf-8",
    )
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": "1.0",
        "generator": "scripts/sync_living_docs.py",
        "remediation_command": "python -B scripts/sync_living_docs.py --write",
        "version_source": "pyproject.toml",
        "truth_invariants": {"forbidden_phrases": []},
        "docs": [
            {
                "path": "README.md",
                "required": True,
            }
        ],
    }
    (docs_dir / "LIVING_DOCS_MANIFEST.json").write_text(
        json.dumps(manifest, indent=2),
        encoding="utf-8",
    )
    (tmp_path / "README.md").write_text(readme_text, encoding="utf-8")
    return tmp_path


class _FakeS2Result:
    """Minimal OpenRouter IntelResult-compatible response object."""

    def __init__(
        self,
        parsed_json: dict[str, Any],
        *,
        model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        latency_ms: float = 18.5,
        input_tokens: int = 180,
        output_tokens: int = 55,
        estimated_cost_usd: float = 0.0002,
        cache_hit: bool = False,
        ok: bool = True,
    ) -> None:
        self.parsed_json = parsed_json
        self.text = json.dumps(parsed_json)
        self.model = model
        self.latency_ms = latency_ms
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.estimated_cost_usd = estimated_cost_usd
        self.cache_hit = cache_hit
        self.ok = ok
        self.error = None


class _RepairS2Client:
    """Test double that returns a surgical prose repair payload."""

    def __init__(self, repair_payload: dict[str, Any]) -> None:
        self._payload = repair_payload
        self.calls: list[dict[str, Any]] = []

    def has_api_key(self) -> bool:
        return True

    def ask_json(self, prompt: str, *, system: str = "", **kwargs: Any) -> _FakeS2Result:
        self.calls.append({"prompt": prompt, "system": system, "kwargs": dict(kwargs)})
        return _FakeS2Result(self._payload)


class _SentinelS2Client:
    """Sentinel S2 client that fails the test if S2 is invoked."""

    def __init__(self) -> None:
        self.called = False

    def has_api_key(self) -> bool:
        return True

    def ask_json(self, prompt: str, *, system: str = "", **kwargs: Any) -> _FakeS2Result:
        self.called = True
        raise AssertionError("S2 must not be called on zero-drift fast-skip")


def _make_ask_pack_fn(
    *,
    probabilities: dict[str, float],
    call_id: str = "jev-receipt-p61-001",
    latency_ms: int = 37,
) -> Any:
    """Build a fake hosted-Jev ask_pack_fn returning calibrated noul probabilities."""

    def _ask_pack(
        state: dict[str, Any],
        questions: list[dict[str, Any]],
        **kwargs: Any,
    ) -> SimpleNamespace:
        answers: dict[str, dict[str, float]] = {}
        for q in questions:
            qid = str(q["id"])
            answers[qid] = {"noul": float(probabilities.get(qid, 0.05))}
        return SimpleNamespace(
            status="ok",
            ok=True,
            answer=answers,
            call_id=call_id,
            latency_ms=latency_ms,
        )

    return _ask_pack


def test_s0_s1_s2_handoff_applies_surgical_repair_and_exposes_honest_receipts(
    tmp_path: Path,
) -> None:
    """Drift detected by S1 triggers S2 repair, writes the edit to disk, and populates receipts."""
    stale_line = "Fractalpus currently runs only a single-gear manual doc script."
    repaired_line = "Fractalpus runs a 3-gear Living Docs pipeline (S0 facts, S1 hosted Jev, S2 DeepSeek)."
    readme_before = f"# Fractalpus Fixture\n\n{stale_line}\n"
    repo_root = _create_minimal_repo(tmp_path, readme_before)

    ask_pack_fn = _make_ask_pack_fn(
        probabilities={"has_stale_or_fabricated_claims": 0.91},
        call_id="jev-p61-drift-42",
        latency_ms=48,
    )
    s2_client = _RepairS2Client(
        {
            "action": "final",
            "summary": "Replaced stale single-gear description with accurate 3-gear pipeline summary.",
            "repairs": [
                {
                    "original_excerpt": stale_line,
                    "replacement_excerpt": repaired_line,
                    "reason": "Align prose with canonical 3-gear Living Docs architecture.",
                }
            ],
        }
    )

    res = run_living_docs_pipeline(
        repo_root,
        write=True,
        force_s2_audit=False,
        ask_pack_fn=ask_pack_fn,
        s2_client=s2_client,
    )

    # S2 repair applied to disk
    assert res["s2_status"] == "repaired"
    assert "README.md" in res["updated_files"]
    assert "README.md" in res["s2_applied_files"]
    assert len(s2_client.calls) >= 1

    readme_after = (repo_root / "README.md").read_text(encoding="utf-8")
    assert repaired_line in readme_after
    assert stale_line not in readme_after

    # Honest hosted-Jev & DeepSeek receipt fields
    assert res["jev_endpoint"] == HOSTED_JEV_ENDPOINT
    assert res["s1"]["hosted_endpoint"] == HOSTED_JEV_ENDPOINT
    assert res["jev_model"] == MODEL_SLUG_JEV_1_16_0
    assert isinstance(res["jev_call_id"], str) and res["jev_call_id"] == "jev-p61-drift-42"
    assert res["jev_latency_ms"] >= 0
    assert res["openrouter_model"] == OPENROUTER_DEEPSEEK_V41_1214_MODEL
    assert res["s2_provider_sort"] == "price"
    assert res["s2"]["provider_sort"] == "price"


def test_zero_drift_fast_skip_never_invokes_s2_and_exposes_honest_receipts(
    tmp_path: Path,
) -> None:
    """When S1 reports zero drift and force_s2_audit=False, S2 is skipped without being called."""
    clean_readme = (
        "# Fractalpus Fixture\n\n"
        "Fractalpus uses Python orchestration, Blood runtime, and Rust Ghost Hands.\n"
        "Jev runs via the hosted HTTPS API.\n"
    )
    repo_root = _create_minimal_repo(tmp_path, clean_readme)

    ask_pack_fn = _make_ask_pack_fn(
        probabilities={},
        call_id="jev-p61-clean-07",
        latency_ms=21,
    )
    sentinel_s2 = _SentinelS2Client()

    res = run_living_docs_pipeline(
        repo_root,
        write=False,
        force_s2_audit=False,
        ask_pack_fn=ask_pack_fn,
        s2_client=sentinel_s2,
    )

    assert res["status"] == "ok"
    assert res["exit_code"] == 0
    assert res["s1"]["status"] == "ok"
    assert res["s1"]["findings"] == []
    assert res["s2_status"] == "skipped"
    assert res["s2_skipped_reason"] == "zero_drift_fast_skip"
    assert sentinel_s2.called is False

    # Honest hosted-Jev & DeepSeek receipt fields even on fast-skip
    assert res["jev_endpoint"] == HOSTED_JEV_ENDPOINT
    assert res["s1"]["hosted_endpoint"] == HOSTED_JEV_ENDPOINT
    assert res["jev_model"] == MODEL_SLUG_JEV_1_16_0
    assert isinstance(res["jev_call_id"], str) and res["jev_call_id"] == "jev-p61-clean-07"
    assert res["jev_latency_ms"] >= 0
    assert res["openrouter_model"] == OPENROUTER_DEEPSEEK_V41_1214_MODEL
    assert res["s2_provider_sort"] == "price"
    assert res["s2"]["provider_sort"] == "price"


def test_live_docs_sync_entrypoint_dispatches_s0_s1_s2(tmp_path: Path) -> None:
    """Package entrypoint fractalpus.docs_sync.run_living_docs_pipeline is callable and runs S0->S1->S2."""
    assert callable(run_living_docs_pipeline)

    repo_root = _create_minimal_repo(
        tmp_path,
        "# Fractalpus Fixture\n\nClean living doc.\n",
    )
    ask_pack_fn = _make_ask_pack_fn(
        probabilities={},
        call_id="jev-p61-entrypoint-99",
        latency_ms=15,
    )
    sentinel_s2 = _SentinelS2Client()

    res = run_living_docs_pipeline(
        repo_root,
        write=False,
        force_s2_audit=False,
        ask_pack_fn=ask_pack_fn,
        s2_client=sentinel_s2,
    )

    assert res["status"] == "ok"
    assert res["exit_code"] == 0
    assert res["s0"] is not None
    assert res["s1"] is not None
    assert res["s2"] is not None
    assert "README.md" in res["docs_checked"]
    assert res["s0"]["facts"]["version"] == "3.4.0"
