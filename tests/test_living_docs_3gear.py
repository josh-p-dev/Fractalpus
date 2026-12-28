"""Focused, hermetic tests for the 3-Gear living-docs synchronization pipeline."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.docs_sync import s0_facts, s1_jev_gate, s2_deepseek_repair
from fractalpus.smartscripts.dag import lift_plan

REPO_ROOT = Path(__file__).resolve().parents[1]
SMARTSCRIPT_PATH = REPO_ROOT / "smartscripts" / "living_docs_sync.smartscript.json"
FACADE_SCRIPT_PATH = REPO_ROOT / "scripts" / "sync_living_docs.py"


def _load_sync_facade() -> Any:
    """Import ``scripts/sync_living_docs.py`` cleanly by path."""
    spec = importlib.util.spec_from_file_location("sync_living_docs_facade_test", FACADE_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeS2Result:
    """Minimal OpenRouter IntelResult-compatible stub."""

    def __init__(
        self,
        parsed_json: dict[str, Any],
        *,
        model: str = "fake-s2-model",
        latency_ms: float = 12.5,
        input_tokens: int = 120,
        output_tokens: int = 40,
        estimated_cost_usd: float = 0.0001,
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


class _SequencedS2Client:
    """Return pre-programmed JSON responses across exploration turns."""

    def __init__(self, responses: list[_FakeS2Result]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, str]] = []

    def has_api_key(self) -> bool:
        return True

    def ask_json(self, prompt: str, *, system: str = "") -> _FakeS2Result:
        self.calls.append({"prompt": prompt, "system": system})
        assert self._responses, "Unexpected extra ask_json call"
        return self._responses.pop(0)


# ---------------------------------------------------------------------------
# 1. SmartScript DAG contract
# ---------------------------------------------------------------------------


def test_smartscript_dag_has_3gear_nodes_and_p0_doctrine() -> None:
    raw_text = SMARTSCRIPT_PATH.read_text(encoding="utf-8")
    raw_plan = json.loads(raw_text)
    plan = lift_plan(raw_plan)

    assert plan.plan_id == "living_docs_sync"
    assert plan.schema_version == "smartscript.v2"

    nodes_by_id = {node.id: node for node in plan.nodes}
    assert [node.id for node in plan.nodes] == [
        "s0_extract_facts",
        "s1_jev_semantic_gate",
        "s2_deepseek_prose_repair",
    ]
    assert nodes_by_id["s0_extract_facts"].kind == "det"
    assert nodes_by_id["s1_jev_semantic_gate"].kind == "jev_s1"
    assert nodes_by_id["s2_deepseek_prose_repair"].kind == "embedded_s2"

    s2_spec = nodes_by_id["s2_deepseek_prose_repair"].spec
    assert s2_spec["context_strategy"] == "full_neighborhood"
    assert s2_spec["exploration_tools"] == [
        "read_file",
        "search_code",
        "list_files",
        "git_log",
    ]

    # No hardcoded model slugs anywhere in the raw DAG definition.
    lowered = raw_text.lower()
    assert "jev-1.16.0" not in lowered
    assert "deepseek/" not in lowered
    for raw_node in raw_plan["nodes"]:
        assert "model" not in raw_node.get("spec", {})


# ---------------------------------------------------------------------------
# 2. System-0 deterministic factual extractor
# ---------------------------------------------------------------------------


def test_s0_extract_bundle_on_real_repo_and_no_prose_regex_table() -> None:
    bundle = s0_facts.extract_s0_bundle(REPO_ROOT, write=False)

    assert bundle["engine"] == "s0_facts"
    assert isinstance(bundle["facts"], dict)
    assert isinstance(bundle["facts_sha256"], str)
    assert len(bundle["facts_sha256"]) == 64
    assert isinstance(bundle["doc_digests"], dict)
    assert len(bundle["doc_digests"]) > 0
    assert isinstance(bundle["docs_checked"], list)
    assert len(bundle["docs_checked"]) > 0
    assert len(bundle["docs_checked"]) == len(bundle["doc_digests"])

    assert not hasattr(s0_facts, "_DEFAULT_TRUTH_FORBIDDEN_RE_SPECS")
    s0_source = Path(s0_facts.__file__).read_text(encoding="utf-8")
    assert "_DEFAULT_TRUTH_FORBIDDEN_RE_SPECS" not in s0_source


# ---------------------------------------------------------------------------
# 3. System-1 hosted Jev semantic contradiction gate
# ---------------------------------------------------------------------------


def test_s1_jev_gate_offline_makes_zero_calls() -> None:
    calls = 0

    def _boom(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise AssertionError("ask_pack_fn must not be called in offline mode")

    result = s1_jev_gate.evaluate_docs_semantic_truth(
        {"version": "5.3.7", "cli_count": 100},
        {"README.md": "Sample doc content."},
        offline=True,
        ask_pack_fn=_boom,
    )

    assert result["engine"] == "jev_s1"
    assert result["status"] == "offline"
    assert result["findings"] == []
    assert result["skipped_reason"] == "offline_mode"
    assert calls == 0


def test_s1_jev_gate_detects_high_prob_contradiction_with_receipt() -> None:
    def _mock_ask_pack(
        state: dict[str, Any],
        questions: list[dict[str, str]],
        *,
        model: str,
        caller_scope: str,
    ) -> SimpleNamespace:
        assert any(q["type"] == "noul" for q in questions)
        return SimpleNamespace(
            status="ok",
            call_id="jev-call-test-001",
            answered_model=model,
            latency_ms=87,
            answer={
                "contradicts_hosted_jev_truth": {"noul": 0.94},
                "contradicts_3substrate_architecture": {"noul": 0.05},
                "contradicts_version_or_roadmap_facts": {"noul": 0.02},
                "has_stale_or_fabricated_claims": {"noul": 0.03},
            },
        )

    result = s1_jev_gate.evaluate_docs_semantic_truth(
        {"version": "5.3.7", "cli_count": 100},
        {"README.md": "Fractalpus uses local Jev at $0."},
        threshold=0.70,
        ask_pack_fn=_mock_ask_pack,
    )

    assert result["status"] == "drift"
    assert result["jev_call_id"] == "jev-call-test-001"
    assert isinstance(result["model"], str) and result["model"]
    assert result["latency_ms"] == 87
    assert result["docs_evaluated"] == 1
    assert len(result["findings"]) == 1
    finding = result["findings"][0]
    assert finding["file"] == "README.md"
    assert finding["question_id"] == "contradicts_hosted_jev_truth"
    assert finding["probability"] == pytest.approx(0.94)


def test_s1_jev_gate_reports_runtime_error_honestly() -> None:
    def _failing_ask_pack(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("hosted Jev endpoint unavailable")

    result = s1_jev_gate.evaluate_docs_semantic_truth(
        {"version": "5.3.7"},
        {"README.md": "Sample doc."},
        ask_pack_fn=_failing_ask_pack,
    )

    assert result["status"] == "error"
    assert "hosted Jev endpoint unavailable" in result.get("error", "")


# ---------------------------------------------------------------------------
# 4. System-2 OpenRouter DeepSeek prose repair & exploration tools
# ---------------------------------------------------------------------------


def test_s2_offline_and_skipped_clean() -> None:
    facts = {"version": "5.3.7"}
    docs = {"README.md": "Clean doc."}

    offline_res = s2_deepseek_repair.repair_semantic_doc_drift(
        facts, docs, [], offline=True
    )
    assert offline_res["engine"] == "openrouter_s2"
    assert offline_res["status"] == "offline"
    assert offline_res["skipped_reason"] == "offline_mode"
    assert offline_res["repairs"] == []
    assert offline_res["applied_files"] == []

    clean_res = s2_deepseek_repair.repair_semantic_doc_drift(
        facts, docs, [], offline=False, force_audit=False
    )
    assert clean_res["engine"] == "openrouter_s2"
    assert clean_res["status"] == "skipped_clean"
    assert clean_res["skipped_reason"] == "no_s1_semantic_drift"
    assert clean_res["repairs"] == []
    assert clean_res["applied_files"] == []


def test_s2_two_turn_exploration_loop_updates_file_atomically(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    readme.write_text("# Demo\n\nFractalpus runs local Jev.\n", encoding="utf-8")
    source_note = tmp_path / "policy.txt"
    source_note.write_text("Jev runs via hosted HTTPS API.\n", encoding="utf-8")

    client = _SequencedS2Client(
        [
            _FakeS2Result(
                {
                    "action": "tool",
                    "tool": "read_file",
                    "args": {"path": "policy.txt", "start_line": 1, "end_line": 10},
                }
            ),
            _FakeS2Result(
                {
                    "action": "final",
                    "summary": "Aligned Jev wording with policy.txt.",
                    "repairs": [
                        {
                            "original_excerpt": "Fractalpus runs local Jev.",
                            "replacement_excerpt": "Fractalpus invokes hosted HTTPS Jev.",
                            "reason": "Match verified hosted API policy.",
                        }
                    ],
                }
            ),
        ]
    )

    result = s2_deepseek_repair.repair_semantic_doc_drift(
        {"version": "5.3.7"},
        {"README.md": readme.read_text(encoding="utf-8")},
        [{"file": "README.md", "question_id": "contradicts_hosted_jev_truth", "probability": 0.95}],
        repo_root=tmp_path,
        write=True,
        client=client,
    )

    assert result["status"] == "repaired"
    assert result["applied_files"] == ["README.md"]
    assert result["tool_calls_count"] == 1
    assert len(result["exploration_steps"]) == 1
    assert result["exploration_steps"][0]["tool"] == "read_file"
    assert "Fractalpus invokes hosted HTTPS Jev." in readme.read_text(encoding="utf-8")
    assert "Fractalpus runs local Jev." not in readme.read_text(encoding="utf-8")


@pytest.mark.parametrize("bad_path", [".env", "../outside.txt", ".git/config"])
def test_s2_blocks_path_traversal_and_secret_files(tmp_path: Path, bad_path: str) -> None:
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / ".git").mkdir(exist_ok=True)
    (tmp_path / ".git" / "config").write_text("[core]\n", encoding="utf-8")

    assert s2_deepseek_repair._resolve_target_path(tmp_path, bad_path) is None

    tool_result, summary = s2_deepseek_repair._execute_exploration_tool(
        tmp_path,
        "read_file",
        {"path": bad_path},
        doc_texts={},
    )
    assert "error" in tool_result
    assert summary.startswith("blocked:")


# ---------------------------------------------------------------------------
# 5. Backward-compatible scripts/sync_living_docs.py facade
# ---------------------------------------------------------------------------


def test_sync_living_docs_facade_exports_and_offline_cli() -> None:
    facade = _load_sync_facade()
    for name in (
        "discover_top_level_cli_commands",
        "load_truth_invariant_patterns",
        "_extract_cli_subcommands_ast",
    ):
        assert callable(getattr(facade, name, None)), f"Missing export: {name}"

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(FACADE_SCRIPT_PATH),
            "--offline",
            "--check",
            "--json",
            "--repo-root",
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert proc.stdout.strip(), f"Expected JSON stdout, stderr={proc.stderr!r}"
    payload = json.loads(proc.stdout)

    assert payload["engine"] == "living_docs_3gear_smartscript"
    assert payload["smartscript_id"] == "living_docs_sync"
    assert isinstance(payload["facts_sha256"], str) and len(payload["facts_sha256"]) == 64
    assert isinstance(payload["docs_checked"], list) and len(payload["docs_checked"]) > 0
