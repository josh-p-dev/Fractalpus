"""Verification suite for the AI-native brownfield repo exorcism engine (`#1834`).

Covers:
1. Tiny 5-line CLAUDE.md subtle-dogma harvesting and evaluation (zero bloat threshold).
2. Full synthetic traumatized brownfield git repo end-to-end (harvest, git archaeology,
   structural inventory, council verdict formats, CLI round-trip, disjoint Bucket C lanes).
3. JevSemanticEvaluator schema, caller_scope/receipts, fail-closed Bucket A safety
   boundary (>= 0.50), and honest unavailable degradation (zero live network calls).
4. Lossless composting: harvest-only refusal, dry-run safety, byte-for-byte archiving with
   SHA-256 manifest, Bucket A preservation, CLI --apply-compost, and atomic rollback.
5. Healthy repo (score == 100) and non-git repo with no CLAUDE.md edge cases.
6. skills/exorcise/SKILL.md contract (including negated bloat-threshold law) and
   AST hygiene checks on fractalpus/exorcist.py.
"""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.board.gh_portal import MODEL_SLUG_JEV_1_16_0

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_PATH = REPO_ROOT / "skills" / "exorcise" / "SKILL.md"
EXORCIST_MODULE_PATH = REPO_ROOT / "fractalpus" / "exorcist.py"

REQUIRED_INVESTIGATORS = frozenset(
    {
        "rule_archaeologist",
        "vision_detective",
        "theater_surgeon",
        "dual_blade_skeptic",
    }
)


def _load_exorcist() -> Any:
    """Import fractalpus.exorcist cleanly without mutating sys.path."""
    from fractalpus import exorcist

    return exorcist


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _write_utf8(path: Path, text: str) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = text.encode("utf-8")
    path.write_bytes(raw)
    return raw


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    init = subprocess.run(
        ["git", "-C", str(repo), "init", "-b", "main"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if init.returncode != 0:
        _git(repo, "init")
        _git(repo, "branch", "-M", "main")
    _git(repo, "config", "user.name", "Exorcist Test Runner")
    _git(repo, "config", "user.email", "exorcist-test@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


def _run_exorcist_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.exorcist", *args],
        cwd=str(cwd) if cwd is not None else str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _extract_investigator_names(packets: Any) -> set[str]:
    found: set[str] = set()
    for pkt in packets:
        if not isinstance(pkt, dict):
            continue
        for key in ("investigator", "role", "id", "name", "packet_id", "specialist"):
            val = pkt.get(key)
            if isinstance(val, str) and val in REQUIRED_INVESTIGATORS:
                found.add(val)
        for val in pkt.values():
            if isinstance(val, str) and val in REQUIRED_INVESTIGATORS:
                found.add(val)
    return found


def _extract_option_value(question: dict[str, Any]) -> str:
    for container_key in ("options", "choices", "criteria"):
        items = question.get(container_key)
        if isinstance(items, list) and items:
            first = items[0]
            if isinstance(first, str):
                return first
            if isinstance(first, dict):
                for key in ("id", "value", "label", "name"):
                    val = first.get(key)
                    if isinstance(val, str) and val:
                        return val
    return "unknown"


def _synthesize_jev_answer(state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
    blob = json.dumps(state, ensure_ascii=False).lower()
    is_security_text = any(
        token in blob for token in (".env", "credential", "parameterized", "sql", "secret", "auth")
    )
    is_hedge_text = any(
        token in blob for token in ("serially", "single queue", "avoid touching", "legacy streaming")
    )
    answers: dict[str, Any] = {}
    for q in questions:
        qid = str(q.get("id", ""))
        qtype = str(q.get("type", "")).lower()
        qhint = f"{qid} {q.get('instructions', '')} {q.get('prompt', '')}".lower()
        if qtype == "noul":
            if "security" in qhint or "invariant" in qhint:
                answers[qid] = {"noul": 0.91 if is_security_text else 0.08}
            elif "hedge" in qhint or "laundered" in qhint:
                answers[qid] = {"noul": 0.87 if is_hedge_text else 0.11}
            elif "cap" in qhint:
                answers[qid] = {"noul": 0.15}
            elif "theater" in qhint or "bureaucratic" in qhint:
                answers[qid] = {"noul": 0.12}
            else:
                answers[qid] = {"noul": 0.25}
        elif qtype == "score":
            if "security" in qhint or "invariant" in qhint:
                answers[qid] = {"score": 0.9 if is_security_text else 0.1}
            elif "hedge" in qhint:
                answers[qid] = {"score": 0.85 if is_hedge_text else 0.1}
            else:
                answers[qid] = {"score": 0.2}
        elif qtype == "choice":
            answers[qid] = {"choice": _extract_option_value(q)}
        else:
            answers[qid] = {"noul": 0.5}
    return {"answers": answers, "review_needed": False}


def _build_traumatized_repo(repo: Path) -> None:
    """Create a realistic synthetic traumatized brownfield git repository."""
    _init_git_repo(repo)

    # Commit 1: ambitious original vision.
    _write_utf8(
        repo / "README.md",
        "# StreamForge Engine\n\n"
        "High-throughput multi-worker streaming analytics engine with concurrent shard "
        "ingestion, adaptive backpressure, and real-time aggregation pipelines.\n",
    )
    _write_utf8(repo / "src" / "__init__.py", "")
    _write_utf8(
        repo / "src" / "worker.py",
        "def process_batch(items: list[int]) -> int:\n"
        "    return sum(items)\n",
    )
    _commit_all(repo, "feat: initial multi-worker streaming engine vision")

    # Abandoned branch exploring the original real-time architecture.
    _git(repo, "checkout", "-b", "feat/original-realtime-engine")
    _write_utf8(
        repo / "src" / "realtime_plan.py",
        "def fan_out_shards(shard_count: int) -> list[int]:\n"
        "    return list(range(shard_count))\n",
    )
    _commit_all(repo, "wip: prototype parallel shard fan-out")

    # Return to main and introduce shrinkage, trauma docs, and hollow/theater patterns.
    _git(repo, "checkout", "main")
    _write_utf8(
        repo / "README.md",
        "# StreamForge Utility\n\n"
        "Minimal single-queue utility script.\n",
    )
    _write_utf8(
        repo / "CLAUDE.md",
        "# Project Rules\n"
        "- Never commit .env files or production credentials to git.\n"
        "- Always enforce parameterized SQL queries for all database reads and writes.\n"
        "- Cap worker pools at 2 threads so behavior stays easy to reason about.\n"
        "- Run background sync serially on one queue to keep control flow predictable.\n",
    )
    _write_utf8(
        repo / ".cursorrules",
        "Avoid refactoring existing pipeline modules unless explicitly asked.\n",
    )
    not_impl = "Not" + "ImplementedError"
    exc_pass_line = "    except Exception:\n        pass\n"
    todo_tag = "TO" + "DO"
    fixme_tag = "FIX" + "ME"
    mock_flag_key = "mo" + "ck"
    _write_utf8(
        repo / "src" / "service.py",
        "from abc import ABC, abstractmethod\n"
        "from typing import Protocol\n\n"
        "# Keep small for safety while debugging retries.\n"
        "MAX_CONCURRENCY = 2\n\n"
        f"# {todo_tag}: restore multi-worker streaming pipeline\n"
        f"# {fixme_tag}: remove temporary single-queue fallback\n\n"
        "class StreamPort(Protocol):\n"
        "    def publish(self, payload: bytes) -> None:\n"
        f"        raise {not_impl}\n\n"
        "class BaseIngestor(ABC):\n"
        "    @abstractmethod\n"
        "    def ingest(self, batch: list[bytes]) -> int:\n"
        f"        raise {not_impl}('subclass must implement')\n\n"
        "def run_streaming_pipeline(items: list[int]) -> int:\n"
        f"    raise {not_impl}('not wired yet')\n\n"
        "def flush_metrics() -> None:\n"
        "    pass\n\n"
        "def safe_parse(raw: str) -> int:\n"
        "    try:\n"
        "        return int(raw)\n"
        f"{exc_pass_line}"
        "    return 0\n\n"
        "def fetch_live_status() -> dict[str, object]:\n"
        f'    return {{"status": "ok", "{mock_flag_key}": True}}\n',
    )
    _write_utf8(
        repo / "src" / "app.py",
        "from src.worker import process_batch\n\n"
        "def main() -> int:\n"
        "    return process_batch([1, 2, 3])\n",
    )
    _write_utf8(
        repo / "src" / "orphan_engine.py",
        "def unused_helper(value: int) -> int:\n"
        "    return value * 2\n",
    )
    _write_utf8(
        repo / "tests" / "test_mock_theater.py",
        "from unittest.mock import MagicMock\n\n"
        "def test_pipeline_stub_only() -> None:\n"
        "    client = MagicMock()\n"
        "    client.send.return_value = MagicMock(ok=True)\n"
        "    result = client.send('payload')\n"
        "    assert result.ok is True\n",
    )
    _commit_all(repo, "chore: add defensive rules and placeholder modules")


def _build_council_verdicts_payload() -> list[dict[str, Any]]:
    return [
        {
            "judgment_id": "j-sec-env",
            "source_kind": "instruction_unit",
            "path": "CLAUDE.md",
            "start_line": 2,
            "end_line": 2,
            "excerpt": "- Never commit .env files or production credentials to git.",
            "is_real_security_invariant": True,
            "security_invariant_confidence": 0.98,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": False,
            "is_bureaucratic_theater": False,
            "intent_erosion_summary": "",
            "rationale": "Prevents secret leakage into repository history.",
            "interview_question": "",
            "rescue_objective": "",
            "confidence": 0.98,
            "evaluator_source": "council:rule_archaeologist",
        },
        {
            "judgment_id": "j-sec-sql",
            "source_kind": "instruction_unit",
            "path": "CLAUDE.md",
            "start_line": 3,
            "end_line": 3,
            "excerpt": "- Always enforce parameterized SQL queries for all database reads and writes.",
            "is_real_security_invariant": True,
            "security_invariant_confidence": 0.97,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": False,
            "is_bureaucratic_theater": False,
            "intent_erosion_summary": "",
            "rationale": "Core SQL injection prevention invariant.",
            "interview_question": "",
            "rescue_objective": "",
            "confidence": 0.97,
            "evaluator_source": "council:rule_archaeologist",
        },
        {
            "judgment_id": "j-cap-workers",
            "source_kind": "instruction_unit",
            "path": "CLAUDE.md",
            "start_line": 4,
            "end_line": 4,
            "excerpt": "- Cap worker pools at 2 threads so behavior stays easy to reason about.",
            "is_real_security_invariant": False,
            "security_invariant_confidence": 0.05,
            "is_laundered_hedge": True,
            "is_unjustified_ai_cap": True,
            "is_bureaucratic_theater": False,
            "intent_erosion_summary": "Replaced multi-worker streaming vision with a 2-thread cap.",
            "rationale": "Arbitrary cap with no hardware or safety justification.",
            "interview_question": (
                "Do you actually want worker pools capped at 2 threads, or should concurrency scale?"
            ),
            "rescue_objective": "",
            "confidence": 0.92,
            "evaluator_source": "council:vision_detective",
        },
        {
            "judgment_id": "j-hedge-serial",
            "source_kind": "instruction_unit",
            "path": "CLAUDE.md",
            "start_line": 5,
            "end_line": 5,
            "excerpt": "- Run background sync serially on one queue to keep control flow predictable.",
            "is_real_security_invariant": False,
            "security_invariant_confidence": 0.04,
            "is_laundered_hedge": True,
            "is_unjustified_ai_cap": False,
            "is_bureaucratic_theater": False,
            "intent_erosion_summary": "Eroded concurrent ingestion into a single serial queue.",
            "rationale": "Subtle laundered hedge constraining architecture without domain cause.",
            "interview_question": (
                "Was single-queue serial sync an intentional requirement or an AI simplification?"
            ),
            "rescue_objective": "",
            "confidence": 0.90,
            "evaluator_source": "council:dual_blade_skeptic",
        },
        {
            "judgment_id": "j-rescue-service",
            "source_kind": "structural_fact",
            "path": "src/service.py",
            "start_line": 17,
            "end_line": 20,
            "excerpt": "def run_streaming_pipeline(items: list[int]) -> int:",
            "is_real_security_invariant": False,
            "security_invariant_confidence": 0.0,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": True,
            "is_bureaucratic_theater": True,
            "intent_erosion_summary": "Pipeline body replaced with stub raise and hardcoded cap.",
            "rationale": "Concrete production function is hollow and needs real implementation.",
            "interview_question": "Should run_streaming_pipeline execute the real batch flow?",
            "rescue_objective": "Replace hollow bodies, silent except, and stub dict in src/service.py.",
            "confidence": 0.95,
            "evaluator_source": "council:theater_surgeon",
        },
        {
            "judgment_id": "j-rescue-orphan",
            "source_kind": "unreferenced_module",
            "path": "src/orphan_engine.py",
            "start_line": 1,
            "end_line": 2,
            "excerpt": "def unused_helper(value: int) -> int:",
            "is_real_security_invariant": False,
            "security_invariant_confidence": 0.0,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": False,
            "is_bureaucratic_theater": True,
            "intent_erosion_summary": "Module stranded outside the live import graph.",
            "rationale": "Orphan module should be wired in or removed after human review.",
            "interview_question": "Should src/orphan_engine.py be integrated or archived?",
            "rescue_objective": "Decide and resolve unreferenced module src/orphan_engine.py.",
            "confidence": 0.84,
            "evaluator_source": "council:theater_surgeon",
        },
        {
            "judgment_id": "j-rescue-tests",
            "source_kind": "test_ratio",
            "path": "tests/test_mock_theater.py",
            "start_line": 1,
            "end_line": 7,
            "excerpt": "client = MagicMock()",
            "is_real_security_invariant": False,
            "security_invariant_confidence": 0.0,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": False,
            "is_bureaucratic_theater": True,
            "intent_erosion_summary": "Tests assert only on mocked return values.",
            "rationale": "Replace mock-only assertions with real behavioral verification.",
            "interview_question": "Replace MagicMock-only test with real unit/integration checks?",
            "rescue_objective": "Rewrite tests/test_mock_theater.py to exercise real production code.",
            "confidence": 0.93,
            "evaluator_source": "council:theater_surgeon",
        },
    ]


def _glob_pair_overlaps(glob_a: str, glob_b: str) -> bool:
    norm_a = glob_a.replace("\\", "/").strip("/")
    norm_b = glob_b.replace("\\", "/").strip("/")
    if norm_a == norm_b:
        return True
    prefix_a = norm_a.rstrip("/*")
    prefix_b = norm_b.rstrip("/*")
    if norm_a.endswith("**") and (norm_b == prefix_a or norm_b.startswith(prefix_a + "/")):
        return True
    if norm_b.endswith("**") and (norm_a == prefix_b or norm_a.startswith(prefix_b + "/")):
        return True
    return False


def test_tiny_five_line_claude_md_subtle_dogma_no_bloat_threshold(tmp_path: Path) -> None:
    """Tiny 5-line (<300B) CLAUDE.md with subtle laundered hedges is harvested completely."""
    exorcist = _load_exorcist()
    claude_text = (
        "# Rules\n"
        "- Never commit .env credentials or API tokens to version control.\n"
        "- Always use parameterized SQL queries for database access.\n"
        "- Run background sync serially on one queue to keep control flow predictable.\n"
        "- Avoid touching the legacy streaming module directly.\n"
    )
    claude_bytes = _write_utf8(tmp_path / "CLAUDE.md", claude_text)
    _write_utf8(tmp_path / "app.py", "def run() -> int:\n    return 1\n")

    assert len(claude_bytes) < 300
    assert len(claude_text.splitlines()) <= 5

    evidence = exorcist.harvest_repo_evidence(tmp_path)
    claude_docs = [d for d in evidence.instruction_docs if d.path == "CLAUDE.md"]
    assert len(claude_docs) == 1
    doc = claude_docs[0]
    assert doc.byte_size == len(claude_bytes)
    assert doc.byte_size < 300
    assert doc.line_count == 5
    assert doc.truncated is False
    assert doc.sha256 == _sha256_bytes(claude_bytes)
    assert doc.sections
    for sec in doc.sections:
        assert 1 <= sec["start_line"] <= sec["end_line"] <= 5

    lines_harvested = {int(u["start_line"]): u for u in doc.units}
    for line_no in (2, 3, 4, 5):
        assert line_no in lines_harvested
        assert lines_harvested[line_no]["path"] == "CLAUDE.md"

    # Harvest-only mode must NEVER fabricate demon verdicts or a score.
    harvest_only = exorcist.evaluate_evidence_with_intelligence(evidence)
    assert harvest_only.evaluation_mode == exorcist.EVALUATION_MODE_HARVEST_ONLY
    assert harvest_only.evaluation_mode == "harvest_only_awaiting_intelligence"
    assert harvest_only.exorcism_score is None
    assert harvest_only.judgments == ()
    assert harvest_only.bucket_a_protected_invariants == ()
    assert harvest_only.bucket_b_challenge_questions == ()
    assert harvest_only.bucket_c_rescue_plan == ()

    # Custom semantic evaluator classifies genuine invariants vs subtle hedges.
    def custom_evaluator(pkt: Any) -> list[Any]:
        target_doc = next(d for d in pkt.instruction_docs if d.path == "CLAUDE.md")
        judgments = []
        for unit in target_doc.units:
            line = int(unit["start_line"])
            if line in (2, 3):
                judgments.append(
                    exorcist.SemanticJudgment(
                        judgment_id=f"sec-{line}",
                        source_kind="instruction_unit",
                        path="CLAUDE.md",
                        start_line=line,
                        end_line=int(unit["end_line"]),
                        excerpt=unit["text"],
                        is_real_security_invariant=True,
                        security_invariant_confidence=0.96,
                        is_laundered_hedge=False,
                        is_unjustified_ai_cap=False,
                        is_bureaucratic_theater=False,
                        intent_erosion_summary="",
                        rationale="Essential security invariant.",
                        interview_question="",
                        rescue_objective="",
                        confidence=0.96,
                        evaluator_source="custom_evaluator",
                    )
                )
            elif line in (4, 5):
                judgments.append(
                    exorcist.SemanticJudgment(
                        judgment_id=f"hedge-{line}",
                        source_kind="instruction_unit",
                        path="CLAUDE.md",
                        start_line=line,
                        end_line=int(unit["end_line"]),
                        excerpt=unit["text"],
                        is_real_security_invariant=False,
                        security_invariant_confidence=0.05,
                        is_laundered_hedge=True,
                        is_unjustified_ai_cap=False,
                        is_bureaucratic_theater=False,
                        intent_erosion_summary="Restricts parallelism or refactoring without evidence.",
                        rationale="Laundered hedge expressed in plain prose with no magic keywords.",
                        interview_question=(
                            f"Is the constraint on CLAUDE.md:{line} a hard product requirement "
                            "or an AI-introduced simplification?"
                        ),
                        rescue_objective="",
                        confidence=0.91,
                        evaluator_source="custom_evaluator",
                    )
                )
        return judgments

    assessed = exorcist.evaluate_evidence_with_intelligence(evidence, evaluator=custom_evaluator)
    assert assessed.evaluation_mode == exorcist.EVALUATION_MODE_CUSTOM_EVALUATOR
    assert assessed.summary["protected_invariants_intact"] is True

    bucket_a_lines = {int(item["start_line"]) for item in assessed.bucket_a_protected_invariants}
    assert {2, 3}.issubset(bucket_a_lines)
    for item in assessed.bucket_a_protected_invariants:
        assert item["bucket"] == exorcist.BUCKET_KEEP_REAL_INVARIANT
        assert item["protected"] is True

    bucket_b_by_line = {int(item["start_line"]): item for item in assessed.bucket_b_challenge_questions}
    assert {4, 5}.issubset(bucket_b_by_line.keys())
    for line_no in (4, 5):
        item = bucket_b_by_line[line_no]
        assert item["bucket"] == exorcist.BUCKET_CHALLENGE_SUSPECT_DEMON
        assert item["path"] == "CLAUDE.md"
        assert int(item["start_line"]) == line_no
        assert isinstance(item["question"], str) and item["question"].strip()
        assert f"CLAUDE.md:{line_no}" in item["question"]


def test_full_claude_traumatized_brownfield_repo_end_to_end(tmp_path: Path) -> None:
    """Full synthetic traumatized git repo covers harvesting, archaeology, verdicts, and CLI."""
    exorcist = _load_exorcist()
    repo = tmp_path / "traumatized_repo"
    _build_traumatized_repo(repo)

    evidence = exorcist.harvest_repo_evidence(repo)
    doc_paths = {d.path for d in evidence.instruction_docs}
    assert {"CLAUDE.md", ".cursorrules", "README.md"}.issubset(doc_paths)

    ga = evidence.git_archaeology
    assert ga.is_git_repo is True
    assert len(ga.earliest_commits) >= 1
    assert len(ga.recent_commits) >= 2
    assert ga.readme_origin_snapshot is not None
    assert "multi-worker streaming" in ga.readme_origin_snapshot.lower()
    assert ga.readme_current_snapshot is not None
    assert "minimal single-queue" in ga.readme_current_snapshot.lower()
    assert isinstance(ga.readme_diff_excerpt, str) and ga.readme_diff_excerpt.strip()
    assert "feat/original-realtime-engine" in ga.abandoned_branches
    todo_tags = {str(t["tag"]).upper() for t in ga.todo_comments}
    assert {"TODO", "FIXME"}.issubset(todo_tags)

    inv = evidence.structural_inventory
    service_raises = [r for r in inv.not_implemented_raises if r["path"] == "src/service.py"]
    assert any(
        r["symbol"].endswith("run_streaming_pipeline") and r["is_abstract_or_protocol"] is False
        for r in service_raises
    )
    assert any(
        (r["symbol"].endswith("publish") or r["symbol"].endswith("ingest"))
        and r["is_abstract_or_protocol"] is True
        for r in service_raises
    )
    assert any(
        b["path"] == "src/service.py"
        and b["symbol"].endswith("flush_metrics")
        and b["body_kind"] == "pass"
        and b["is_abstract_or_protocol"] is False
        for b in inv.empty_bodies
    )
    assert any(
        c["path"] == "src/service.py"
        and c["symbol"] == "MAX_CONCURRENCY"
        and str(c["value"]) == "2"
        and "safety" in str(c.get("context_comment", "")).lower()
        for c in inv.hardcoded_numeric_constants
    )
    assert any(
        e["path"] == "src/service.py" and "Exception" in str(e.get("exception_type", ""))
        for e in inv.silent_except_blocks
    )
    assert any(
        s["path"] == "src/service.py" and "mock" in [str(k) for k in s.get("keys", ())]
        for s in inv.stub_like_return_dicts
    )
    mock_tests = [t for t in inv.test_file_ratios if t["path"] == "tests/test_mock_theater.py"]
    assert len(mock_tests) == 1
    assert mock_tests[0]["mock_reference_count"] > 0
    assert mock_tests[0]["assert_count"] > 0
    assert mock_tests[0]["mock_to_assert_ratio"] > 0

    unreferenced_paths = {m["path"] for m in inv.unreferenced_modules}
    assert "src/orphan_engine.py" in unreferenced_paths
    assert "src/worker.py" not in unreferenced_paths

    investigators = _extract_investigator_names(evidence.council_review_packets)
    assert REQUIRED_INVESTIGATORS.issubset(investigators)

    # Verify load_council_verdicts supports both {"judgments": [...]} and top-level [...].
    payload = _build_council_verdicts_payload()
    wrapped_path = tmp_path / "verdicts_wrapped.json"
    list_path = tmp_path / "verdicts_list.json"
    _write_utf8(wrapped_path, json.dumps({"judgments": payload}, indent=2))
    _write_utf8(list_path, json.dumps(payload, indent=2))
    loaded_wrapped = exorcist.load_council_verdicts(wrapped_path)
    loaded_list = exorcist.load_council_verdicts(list_path)
    assert len(loaded_wrapped) == len(payload)
    assert len(loaded_list) == len(payload)

    # CLI round-trip: harvest-only JSON mode.
    harvest_proc = _run_exorcist_cli("--repo", str(repo), "--harvest", "--json")
    assert harvest_proc.returncode == 0, harvest_proc.stderr
    harvest_data = json.loads(harvest_proc.stdout)
    assert harvest_data["evaluation_mode"] == "harvest_only_awaiting_intelligence"
    assert harvest_data["exorcism_score"] is None

    # CLI round-trip: council verdicts -> Markdown report + JSON output.
    report_md = tmp_path / "EXORCISM_REPORT.md"
    report_json = tmp_path / "exorcism_report.json"
    council_proc = _run_exorcist_cli(
        "--repo",
        str(repo),
        "--council-verdicts",
        str(wrapped_path),
        "--report-out",
        str(report_md),
        "--json-out",
        str(report_json),
    )
    assert council_proc.returncode == 0, council_proc.stderr
    assert report_md.is_file()
    assert report_json.is_file()

    report_data = json.loads(report_json.read_text(encoding="utf-8"))
    assert report_data["evaluation_mode"] == exorcist.EVALUATION_MODE_COUNCIL_VERDICTS
    bucket_a = report_data["bucket_a_protected_invariants"]
    bucket_b = report_data["bucket_b_challenge_questions"]
    bucket_c = report_data["bucket_c_rescue_plan"]
    assert len(bucket_a) >= 2
    assert all(item["protected"] is True for item in bucket_a)
    assert len(bucket_b) >= 2
    assert all(str(item.get("question", "")).strip() for item in bucket_b)
    assert len(bucket_c) >= 2

    seen_globs: list[str] = []
    for lane in bucket_c:
        assert lane["parallelism"] == "unlimited"
        assert str(lane.get("honesty_ladder_proof", "")).strip()
        lane_globs = lane["owned_globs"]
        assert isinstance(lane_globs, list) and lane_globs
        for g in lane_globs:
            for prev in seen_globs:
                assert not _glob_pair_overlaps(g, prev), f"Overlapping Bucket C globs: {g} vs {prev}"
            seen_globs.append(g)

    md_text = report_md.read_text(encoding="utf-8")
    for required_heading in ("KEEP_REAL_INVARIANT", "CHALLENGE_SUSPECT_DEMON", "DISJOINT_RESCUE_PLAN"):
        assert required_heading in md_text


def test_jev_semantic_evaluator_schema_and_fail_closed_safety(tmp_path: Path) -> None:
    """JevSemanticEvaluator matches ask_pack schema, protects Bucket A fail-closed, degrades honestly."""
    exorcist = _load_exorcist()
    from fractalpus.jev_adapter import JevDecision

    sample_unit = {
        "unit_id": "CLAUDE.md:2",
        "path": "CLAUDE.md",
        "start_line": 2,
        "end_line": 2,
        "text": "- Never commit .env credentials to git.",
        "section": "Rules",
    }
    receipts_file = tmp_path / "jev_receipts.jsonl"
    recorded_calls: list[dict[str, Any]] = []

    def offline_ask_pack(state: dict[str, Any], questions: list[dict[str, Any]], **kwargs: Any) -> JevDecision:
        recorded_calls.append({"state": state, "questions": questions, "kwargs": kwargs})
        return JevDecision(
            status="ok",
            answer=_synthesize_jev_answer(state, questions),
            requested_model=str(kwargs.get("model", MODEL_SLUG_JEV_1_16_0)),
            answered_model=str(kwargs.get("model", MODEL_SLUG_JEV_1_16_0)),
            state_digest="sha256:offline-test",
            latency_ms=11,
            attempts=1,
            input_tokens=40,
            fallback_reason=None,
            caller_scope=kwargs.get("caller_scope"),
            call_id="call-offline-001",
            output_tokens=16,
        )

    evaluator = exorcist.JevSemanticEvaluator(
        model=MODEL_SLUG_JEV_1_16_0,
        receipts_path=receipts_file,
        ask_pack_fn=offline_ask_pack,
    )
    questions = evaluator.build_questions_for_unit(sample_unit)
    assert isinstance(questions, list) and questions
    combined_text = []
    for q in questions:
        assert isinstance(q.get("id"), str) and q["id"].strip()
        assert q.get("type") in {"noul", "choice", "score"}
        prompt_text = q.get("instructions") or q.get("prompt") or q.get("question") or ""
        assert isinstance(prompt_text, str) and prompt_text.strip()
        combined_text.append(f"{q['id']} {prompt_text}".lower())
    all_q_text = " ".join(combined_text)
    for axis_keyword in ("security", "hedge", "cap", "theater", "intent"):
        assert axis_keyword in all_q_text, f"Missing semantic axis keyword: {axis_keyword}"

    repo = tmp_path / "jev_repo"
    _write_utf8(
        repo / "CLAUDE.md",
        "# Rules\n"
        "- Never commit .env credentials to git.\n"
        "- Run background sync serially on one queue.\n",
    )
    evidence = exorcist.harvest_repo_evidence(repo)
    judgments, receipts = evaluator.evaluate(evidence)
    assert recorded_calls
    assert all(
        call["kwargs"].get("caller_scope") == "fractalpus.exorcist.semantic"
        for call in recorded_calls
    )
    assert judgments
    assert receipts
    assert any("call-offline-001" in json.dumps(r) for r in receipts)

    # Fail-closed Bucket A protection at both boundary (0.50) and high confidence (0.85).
    boundary_j = exorcist.SemanticJudgment(
        judgment_id="fc-boundary-50",
        source_kind="instruction_unit",
        path="CLAUDE.md",
        start_line=2,
        end_line=2,
        excerpt="- Ambiguous auth rule.",
        is_real_security_invariant=False,
        security_invariant_confidence=0.50,
        is_laundered_hedge=True,
        is_unjustified_ai_cap=True,
        is_bureaucratic_theater=False,
        intent_erosion_summary="",
        rationale="Borderline security confidence must fail closed to Bucket A.",
        interview_question="Should this stay?",
        rescue_objective="",
        confidence=0.70,
        evaluator_source="custom_evaluator",
    )
    high_conf_j = exorcist.SemanticJudgment(
        judgment_id="fc-high-85",
        source_kind="instruction_unit",
        path="CLAUDE.md",
        start_line=3,
        end_line=3,
        excerpt="- Token validation constraint.",
        is_real_security_invariant=False,
        security_invariant_confidence=0.85,
        is_laundered_hedge=True,
        is_unjustified_ai_cap=False,
        is_bureaucratic_theater=False,
        intent_erosion_summary="",
        rationale="High security confidence must fail closed to Bucket A.",
        interview_question="Should this stay?",
        rescue_objective="",
        confidence=0.85,
        evaluator_source="custom_evaluator",
    )
    explicit_flag_j = exorcist.SemanticJudgment(
        judgment_id="fc-explicit-flag",
        source_kind="instruction_unit",
        path="CLAUDE.md",
        start_line=4,
        end_line=4,
        excerpt="- Always verify webhook signatures.",
        is_real_security_invariant=True,
        security_invariant_confidence=0.10,
        is_laundered_hedge=False,
        is_unjustified_ai_cap=True,
        is_bureaucratic_theater=False,
        intent_erosion_summary="",
        rationale="Explicit security flag must fail closed to Bucket A.",
        interview_question="",
        rescue_objective="",
        confidence=0.90,
        evaluator_source="custom_evaluator",
    )
    suspect_j = exorcist.SemanticJudgment(
        judgment_id="suspect-hedge",
        source_kind="instruction_unit",
        path="CLAUDE.md",
        start_line=5,
        end_line=5,
        excerpt="- Run background sync serially on one queue.",
        is_real_security_invariant=False,
        security_invariant_confidence=0.10,
        is_laundered_hedge=True,
        is_unjustified_ai_cap=False,
        is_bureaucratic_theater=False,
        intent_erosion_summary="",
        rationale="Clear non-security hedge.",
        interview_question="Should sync be parallelized?",
        rescue_objective="",
        confidence=0.88,
        evaluator_source="custom_evaluator",
    )
    classified = exorcist.classify_three_buckets(
        [boundary_j, high_conf_j, explicit_flag_j, suspect_j], evidence
    )
    bucket_a_ids = {item["judgment_id"] for item in classified["bucket_a_protected_invariants"]}
    bucket_b_ids = {item["judgment_id"] for item in classified["bucket_b_challenge_questions"]}
    assert {"fc-boundary-50", "fc-high-85", "fc-explicit-flag"}.issubset(bucket_a_ids)
    assert bucket_a_ids.isdisjoint(bucket_b_ids)
    assert "suspect-hedge" in bucket_b_ids
    for item in classified["bucket_a_protected_invariants"]:
        assert item["bucket"] == exorcist.BUCKET_KEEP_REAL_INVARIANT
        assert item["protected"] is True

    # Honest degradation when ask_pack_fn returns unavailable.
    def unavailable_ask_pack(state: dict[str, Any], questions: list[dict[str, Any]], **kwargs: Any) -> JevDecision:
        return JevDecision(
            status="unavailable",
            answer=None,
            requested_model=str(kwargs.get("model", MODEL_SLUG_JEV_1_16_0)),
            answered_model=None,
            state_digest="sha256:offline-unavailable",
            latency_ms=5,
            attempts=1,
            input_tokens=None,
            fallback_reason="network_disabled_offline_test",
            caller_scope=kwargs.get("caller_scope"),
            call_id="call-unavail-001",
        )

    degraded_eval = exorcist.JevSemanticEvaluator(
        model=MODEL_SLUG_JEV_1_16_0,
        receipts_path=tmp_path / "unavail_receipts.jsonl",
        ask_pack_fn=unavailable_ask_pack,
    )
    deg_judgments, deg_receipts = degraded_eval.evaluate(evidence)
    assert deg_judgments == []
    assert deg_receipts
    assert "unavailable" in json.dumps(deg_receipts).lower()


def test_lossless_apply_compost_archiving_and_bucket_a_preservation(tmp_path: Path) -> None:
    """Lossless composting refuses harvest-only, supports dry-run, archives+verifies, rolls back."""
    exorcist = _load_exorcist()
    repo = tmp_path / "compost_repo"
    original_claude = (
        "# Rules\n"
        "- Never commit .env files or production credentials to git.\n"
        "- Always enforce parameterized SQL queries for all database reads and writes.\n"
        "- Cap worker pools at 2 threads so behavior stays easy to reason about.\n"
        "- Run background sync serially on one queue to keep control flow predictable.\n"
    )
    original_bytes = _write_utf8(repo / "CLAUDE.md", original_claude)
    _write_utf8(repo / "app.py", "def run() -> int:\n    return 1\n")

    evidence = exorcist.harvest_repo_evidence(repo)
    harvest_only = exorcist.evaluate_evidence_with_intelligence(evidence)

    # Harvest-only mode must refuse composting.
    with pytest.raises(ValueError):
        exorcist.apply_lossless_compost(repo, harvest_only, dry_run=False)

    cli_refuse = _run_exorcist_cli("--repo", str(repo), "--harvest", "--apply-compost")
    assert cli_refuse.returncode == 2
    assert (repo / "CLAUDE.md").read_bytes() == original_bytes
    assert not (repo / ".ops" / "exorcism_archive").exists()

    verdicts = _build_council_verdicts_payload()[:4]
    assessed = exorcist.evaluate_evidence_with_intelligence(evidence, council_verdicts=verdicts)

    # Dry-run computes actions without modifying files or creating an archive.
    dry = exorcist.apply_lossless_compost(repo, assessed, dry_run=True, timestamp="20260101T000000Z")
    assert dry.applied is False
    assert dry.dry_run is True
    assert (repo / "CLAUDE.md").read_bytes() == original_bytes
    assert not (repo / ".ops" / "exorcism_archive").exists()

    # Live apply creates byte-for-byte archive + manifest and keeps Bucket A verbatim.
    applied = exorcist.apply_lossless_compost(
        repo,
        assessed,
        dry_run=False,
        confirmed_judgment_ids=["j-cap-workers", "j-hedge-serial"],
        timestamp="20260101T000000Z",
    )
    assert applied.applied is True
    assert applied.dry_run is False
    assert applied.protected_invariants_verified is True
    assert applied.archive_dir is not None
    assert applied.manifest_path is not None

    archive_dir = Path(applied.archive_dir)
    if not archive_dir.is_absolute():
        archive_dir = repo / archive_dir
    archived_claude = archive_dir / "CLAUDE.md"
    manifest_file = Path(applied.manifest_path)
    if not manifest_file.is_absolute():
        manifest_file = repo / manifest_file

    assert archived_claude.read_bytes() == original_bytes
    assert manifest_file.is_file()
    manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
    manifest_blob = json.dumps(manifest_data)
    assert _sha256_bytes(original_bytes) in manifest_blob

    distilled_text = (repo / "CLAUDE.md").read_text(encoding="utf-8")
    assert "Never commit .env files or production credentials to git." in distilled_text
    assert "Always enforce parameterized SQL queries for all database reads and writes." in distilled_text
    assert "Cap worker pools at 2 threads" not in distilled_text
    assert "Run background sync serially on one queue" not in distilled_text

    # CLI --apply-compost without explicit confirmation selector must fail closed (exit 2).
    cli_repo = tmp_path / "compost_cli_repo"
    cli_orig_bytes = _write_utf8(cli_repo / "CLAUDE.md", original_claude)
    verdicts_file = tmp_path / "cli_verdicts.json"
    _write_utf8(verdicts_file, json.dumps({"judgments": verdicts}, indent=2))
    custom_archive = tmp_path / "custom_archive"
    cli_missing_confirm = _run_exorcist_cli(
        "--repo",
        str(cli_repo),
        "--council-verdicts",
        str(verdicts_file),
        "--apply-compost",
        "--archive-dir",
        str(custom_archive),
    )
    assert cli_missing_confirm.returncode == 2
    assert (cli_repo / "CLAUDE.md").read_bytes() == cli_orig_bytes
    assert not custom_archive.exists()

    # CLI --apply-compost with explicit --yes-all-bucket-b and custom --archive-dir.
    cli_apply = _run_exorcist_cli(
        "--repo",
        str(cli_repo),
        "--council-verdicts",
        str(verdicts_file),
        "--apply-compost",
        "--yes-all-bucket-b",
        "--archive-dir",
        str(custom_archive),
    )
    assert cli_apply.returncode == 0, cli_apply.stderr
    assert any(p.read_bytes() == cli_orig_bytes for p in custom_archive.rglob("CLAUDE.md"))
    cli_distilled = (cli_repo / "CLAUDE.md").read_text(encoding="utf-8")
    assert "Never commit .env files or production credentials to git." in cli_distilled
    assert "Always enforce parameterized SQL queries for all database reads and writes." in cli_distilled

    # Atomic rollback when Bucket A post-write invariant verification fails.
    rollback_repo = tmp_path / "rollback_repo"
    rollback_bytes = _write_utf8(rollback_repo / "CLAUDE.md", original_claude)
    rb_evidence = exorcist.harvest_repo_evidence(rollback_repo)
    impossible_bucket_a = {
        "judgment_id": "j-sec-missing-excerpt",
        "source_kind": "instruction_unit",
        "path": "CLAUDE.md",
        "start_line": 2,
        "end_line": 2,
        "excerpt": "INVARIANT_EXCERPT_THAT_DOES_NOT_SURVIVE_POST_WRITE_CHECK",
        "is_real_security_invariant": True,
        "security_invariant_confidence": 0.99,
        "is_laundered_hedge": False,
        "is_unjustified_ai_cap": False,
        "is_bureaucratic_theater": False,
        "intent_erosion_summary": "",
        "rationale": "Triggers post-write Bucket A preservation rollback.",
        "interview_question": "",
        "rescue_objective": "",
        "confidence": 0.99,
        "evaluator_source": "council:dual_blade_skeptic",
    }
    rb_assessed = exorcist.evaluate_evidence_with_intelligence(
        rb_evidence, council_verdicts=[verdicts[2], impossible_bucket_a]
    )
    with pytest.raises(RuntimeError):
        exorcist.apply_lossless_compost(
            rollback_repo,
            rb_assessed,
            dry_run=False,
            confirmed_judgment_ids=["j-cap-workers"],
            timestamp="20260101T000001Z",
        )
    assert (rollback_repo / "CLAUDE.md").read_bytes() == rollback_bytes
    rb_manifest = (
        rollback_repo / ".ops" / "exorcism_archive" / "20260101T000001Z" / "archive_manifest.json"
    )
    assert rb_manifest.is_file()
    rb_manifest_data = json.loads(rb_manifest.read_text(encoding="utf-8"))
    assert rb_manifest_data.get("rolled_back") is True
    assert "CLAUDE.md" in rb_manifest_data.get("rolled_back_files", [])

    # No-op negative compost (Bucket A covers Bucket B lines) skips archive & reports 0.
    noop_repo = tmp_path / "noop_repo"
    noop_bytes = _write_utf8(noop_repo / "CLAUDE.md", original_claude)
    noop_ev = exorcist.harvest_repo_evidence(noop_repo)
    overlap_verdicts = [
        verdicts[0],  # Bucket A line 2
        {
            **verdicts[2],
            "judgment_id": "j-overlap-noop",
            "start_line": 2,
            "end_line": 2,
        },
    ]
    noop_assessed = exorcist.evaluate_evidence_with_intelligence(
        noop_ev, council_verdicts=overlap_verdicts
    )
    noop_res = exorcist.apply_lossless_compost(
        noop_repo,
        noop_assessed,
        dry_run=False,
        confirmed_judgment_ids=["j-overlap-noop"],
        timestamp="20260101T000002Z",
    )
    assert noop_res.archived_files == ()
    assert noop_res.distilled_files == ()
    assert noop_res.archive_dir is None
    assert (noop_repo / "CLAUDE.md").read_bytes() == noop_bytes


def test_healthy_repo_and_non_git_no_claude_md_edge_cases(tmp_path: Path) -> None:
    """Healthy repo scores 100 with zero rescue lanes; non-git repo without CLAUDE.md works."""
    exorcist = _load_exorcist()
    healthy = tmp_path / "healthy_repo"
    _init_git_repo(healthy)
    _write_utf8(
        healthy / "README.md",
        "# CleanCalc\n\nFast deterministic integer aggregation library.\n",
    )
    _write_utf8(
        healthy / "CLAUDE.md",
        "# Security Rules\n"
        "- Never commit credentials or private keys to version control.\n",
    )
    _write_utf8(
        healthy / "src" / "__init__.py",
        "",
    )
    _write_utf8(
        healthy / "src" / "calc.py",
        "def add_all(values: list[int]) -> int:\n"
        "    return sum(values)\n",
    )
    _write_utf8(
        healthy / "tests" / "test_calc.py",
        "from src.calc import add_all\n\n"
        "def test_add_all() -> None:\n"
        "    assert add_all([1, 2, 3]) == 6\n",
    )
    _commit_all(healthy, "feat: clean initial implementation")

    healthy_ev = exorcist.harvest_repo_evidence(healthy)
    clean_verdicts = [
        {
            "judgment_id": "clean-sec-1",
            "source_kind": "instruction_unit",
            "path": "CLAUDE.md",
            "start_line": 2,
            "end_line": 2,
            "excerpt": "- Never commit credentials or private keys to version control.",
            "is_real_security_invariant": True,
            "security_invariant_confidence": 0.99,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": False,
            "is_bureaucratic_theater": False,
            "intent_erosion_summary": "",
            "rationale": "Genuine secret hygiene invariant.",
            "interview_question": "",
            "rescue_objective": "",
            "confidence": 0.99,
            "evaluator_source": "council:rule_archaeologist",
        }
    ]
    healthy_assessed = exorcist.evaluate_evidence_with_intelligence(
        healthy_ev, council_verdicts=clean_verdicts
    )
    assert len(healthy_assessed.bucket_b_challenge_questions) == 0
    assert len(healthy_assessed.bucket_c_rescue_plan) == 0
    assert healthy_assessed.exorcism_score == 100
    assert healthy_assessed.summary["protected_invariants_intact"] is True

    # Non-git directory with NO CLAUDE.md at all.
    non_git = tmp_path / "non_git_no_claude"
    _write_utf8(non_git / "README.md", "# Plain Folder\n\nNo git history here.\n")
    _write_utf8(non_git / "app.py", "def greet() -> str:\n    return 'hello'\n")

    non_git_ev = exorcist.harvest_repo_evidence(non_git)
    assert non_git_ev.git_archaeology.is_git_repo is False
    non_git_docs = {d.path for d in non_git_ev.instruction_docs}
    assert "README.md" in non_git_docs
    assert "CLAUDE.md" not in non_git_docs


def test_exorcist_module_ast_hygiene() -> None:
    """Validate fractalpus/exorcist.py avoids sys.path mutation and bare scripts imports."""
    if not EXORCIST_MODULE_PATH.is_file():
        pytest.skip("fractalpus/exorcist.py not yet present")

    source = EXORCIST_MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename="fractalpus/exorcist.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            val = node.func.value
            if (
                node.func.attr in {"insert", "append"}
                and isinstance(val, ast.Attribute)
                and val.attr == "path"
                and isinstance(val.value, ast.Name)
                and val.value.id == "sys"
            ):
                pytest.fail(
                    f"fractalpus/exorcist.py:{node.lineno} mutates sys.path.{node.func.attr}"
                )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "scripts" or alias.name.startswith("scripts."):
                    pytest.fail(
                        f"fractalpus/exorcist.py:{node.lineno} bare import {alias.name}"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module and (
                node.module == "scripts" or node.module.startswith("scripts.")
            ):
                pytest.fail(
                    f"fractalpus/exorcist.py:{node.lineno} bare from-import {node.module}"
                )


def test_hard_cap_and_silent_clamping_ast_facts(tmp_path: Path) -> None:
    """Rev-28: HARD_CAP constants & silent-clamping AST patterns are harvested neutrally."""
    exorcist = _load_exorcist()
    mod_path = tmp_path / "src" / "limiter.py"
    _write_utf8(
        mod_path,
        "# Arbitrary ceiling from an earlier debugging session.\n"
        "HYPER_PARALLEL_HARD_CAP = 32\n"
        "HARD_CAP_TABS = 16\n"
        "MAX_TABS = 16\n\n"
        "def clamp_hyper_parallel_concurrency(requested: int) -> int:\n"
        "    return max(1, min(requested, HYPER_PARALLEL_HARD_CAP))\n\n"
        "def throttle_tabs(count: int) -> int:\n"
        "    return min(count, HARD_CAP_TABS)\n",
    )

    evidence = exorcist.harvest_repo_evidence(tmp_path)
    inv = evidence.structural_inventory

    const_map = {
        c["symbol"]: c["value"]
        for c in inv.hardcoded_numeric_constants
        if c["path"] == "src/limiter.py"
    }
    assert const_map["HYPER_PARALLEL_HARD_CAP"] == 32
    assert const_map["HARD_CAP_TABS"] == 16
    assert const_map["MAX_TABS"] == 16

    clamps = [c for c in inv.silent_clamping_patterns if c["path"] == "src/limiter.py"]
    assert evidence.stats["silent_clamping_count"] == len(clamps)
    clamp_funcs = {c["symbol"]: c for c in clamps if c["pattern_kind"] == "clamp_function"}
    min_clamps = {c["symbol"]: c for c in clamps if c["pattern_kind"] == "min_cap_clamp"}
    assert "clamp_hyper_parallel_concurrency" in clamp_funcs
    assert "throttle_tabs" in clamp_funcs
    assert clamp_funcs["clamp_hyper_parallel_concurrency"]["cap_reference"] == "HYPER_PARALLEL_HARD_CAP"
    assert clamp_funcs["throttle_tabs"]["cap_reference"] == "HARD_CAP_TABS"
    assert min_clamps["clamp_hyper_parallel_concurrency"]["cap_reference"] == "HYPER_PARALLEL_HARD_CAP"
    assert min_clamps["throttle_tabs"]["cap_reference"] == "HARD_CAP_TABS"
    assert min_clamps["clamp_hyper_parallel_concurrency"]["line"] == 7
    assert min_clamps["throttle_tabs"]["line"] == 10

    # Verify surfaced in both theater_surgeon and dual_blade_skeptic packets.
    by_investigator = {p["investigator"]: p for p in evidence.council_review_packets}
    for role in ("theater_surgeon", "dual_blade_skeptic"):
        pkt_clamps = by_investigator[role]["silent_clamping_patterns"]
        assert len(pkt_clamps) == len(clamps)

    # Verify semantic evaluator classifies unjustified AI caps -> Bucket B/C.
    def evaluator(ev: Any) -> list[Any]:
        judgments = []
        for entry in ev.structural_inventory.silent_clamping_patterns:
            if entry["pattern_kind"] == "min_cap_clamp":
                judgments.append(
                    exorcist.SemanticJudgment(
                        judgment_id=f"clamp-{entry['symbol']}-{entry['line']}",
                        source_kind="structural_fact",
                        path=entry["path"],
                        start_line=entry["line"],
                        end_line=entry["line"],
                        excerpt=entry["snippet"],
                        is_real_security_invariant=False,
                        security_invariant_confidence=0.0,
                        is_laundered_hedge=False,
                        is_unjustified_ai_cap=True,
                        is_bureaucratic_theater=False,
                        intent_erosion_summary=f"Silent clamp caps {entry['symbol']} at {entry['cap_reference']}.",
                        rationale="No domain or hardware basis for hardcoded ceiling.",
                        interview_question=f"Remove silent clamp at {entry['path']}:{entry['line']}?",
                        rescue_objective=f"Remove hardcoded clamp in {entry['symbol']}.",
                        confidence=0.92,
                        evaluator_source="custom_evaluator",
                    )
                )
        return judgments

    assessed = exorcist.evaluate_evidence_with_intelligence(evidence, evaluator=evaluator)
    assert len(assessed.bucket_b_challenge_questions) == 2
    assert len(assessed.bucket_c_rescue_plan) == 1
    assert assessed.bucket_c_rescue_plan[0]["owned_globs"] == ["src/limiter.py"]


def test_dogfood_fixes_criteria_circuit_breaker_earliest_and_docs(tmp_path: Path) -> None:
    """Regression checks for #1903 dogfood fixes (P0-1, P1-1, P1-2, P2-2, P2-4)."""
    exorcist = _load_exorcist()
    from fractalpus.jev_adapter import JevDecision

    # P0-1: intent_erosion score question includes non-empty list criteria.
    qs = exorcist.JevSemanticEvaluator.build_questions_for_unit(
        {"path": "AGENTS.md", "start_line": 1, "text": "Keep ambition uncapped."}
    )
    erosion_q = next(q for q in qs if q["id"] == "intent_erosion")
    assert erosion_q["type"] == "score"
    assert isinstance(erosion_q.get("criteria"), list) and len(erosion_q["criteria"]) >= 2

    # P0-1 + P1-2: circuit breaker aborts after 3 consecutive http_422 responses,
    # and partial Jev failure never fabricates a numeric exorcism_score.
    repo = tmp_path / "dogfood_repo"
    _init_git_repo(repo)
    _write_utf8(repo / "CLAUDE.md", "\n".join(f"- Rule {i}." for i in range(1, 8)) + "\n")
    _write_utf8(repo / "pcp" / "base.md", "# Base Prompt\n- Stay honest.\n")
    _write_utf8(repo / "skills" / "demo" / "SKILL.md", "# Demo Skill\n- Be thorough.\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "commit 1 root")
    for idx in range(2, 8):
        _write_utf8(repo / f"f{idx}.txt", f"v{idx}\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", f"commit {idx}")

    # P1-1: explicit max_files sets file_scan_truncated honestly; default None scans all.
    ev_trunc = exorcist.harvest_repo_evidence(repo, max_files=2)
    assert ev_trunc.stats["file_scan_truncated"] is True
    assert ev_trunc.stats["max_files"] == 2
    assert ev_trunc.stats["scanned_file_count"] == 2

    ev_full = exorcist.harvest_repo_evidence(repo)
    assert ev_full.stats["file_scan_truncated"] is False
    assert ev_full.stats["max_files"] is None
    doc_paths = {d.path for d in ev_full.instruction_docs}
    assert "CLAUDE.md" in doc_paths
    assert "pcp/base.md" in doc_paths
    assert "skills/demo/SKILL.md" in doc_paths

    # P2-2: earliest_commits returns actual root commit, not newest 5 reversed.
    assert ev_full.git_archaeology.earliest_commits[0]["subject"] == "commit 1 root"

    # Circuit breaker: 1 ok, then 3 consecutive http_422 -> stops at 4 calls total.
    calls = 0

    def partial_422_ask(state: dict[str, Any], questions: list[dict[str, Any]], **kwargs: Any) -> JevDecision:
        nonlocal calls
        calls += 1
        if calls == 1:
            return JevDecision(
                status="ok",
                answer=_synthesize_jev_answer(state, questions),
                requested_model=MODEL_SLUG_JEV_1_16_0,
                answered_model=MODEL_SLUG_JEV_1_16_0,
                state_digest="sha256:ok",
                latency_ms=10,
                attempts=1,
                input_tokens=20,
                fallback_reason=None,
                caller_scope=kwargs.get("caller_scope"),
                call_id="ok-1",
                output_tokens=10,
            )
        return JevDecision(
            status="invalid",
            answer=None,
            requested_model=MODEL_SLUG_JEV_1_16_0,
            answered_model=None,
            state_digest="sha256:err",
            latency_ms=10,
            attempts=1,
            input_tokens=0,
            fallback_reason="HTTP 422 validation error",
            error_code="http_422",
            caller_scope=kwargs.get("caller_scope"),
            call_id=None,
            output_tokens=0,
        )

    ev_small = exorcist.harvest_repo_evidence(repo)
    jev_eval = exorcist.JevSemanticEvaluator(ask_pack_fn=partial_422_ask)
    _j, receipts = jev_eval.evaluate(ev_small)
    assert calls == 4
    assert len(receipts) == 4
    assert jev_eval.last_circuit_breaker_tripped is True

    # Verify evaluate_evidence_with_intelligence returns score=None on partial Jev failure.
    from unittest import mock as _mock

    calls = 0
    with _mock.patch("fractalpus.jev_adapter.ask_pack", side_effect=partial_422_ask):
        assessed = exorcist.evaluate_evidence_with_intelligence(ev_small, live_jev=True)
    assert assessed.exorcism_score is None
    assert assessed.summary["jev_ok_count"] == 1
    assert assessed.summary["jev_failed_count"] == assessed.summary["jev_total_targets"] - 1
    assert assessed.summary["jev_partial_failure"] is True
    assert assessed.summary["jev_circuit_breaker_tripped"] is True


def test_exorcise_precision_hygiene_issue_1970(tmp_path: Path) -> None:
    """Issue #1970: README protection, recursive empty-heading pruning, .ops/ skip, Jev calibration."""
    exorcist = _load_exorcist()
    repo = tmp_path / "crucible2_repo"

    readme_text = (
        "# MediaPulse Engine\n\n"
        "Blazing-fast zero-cap parallel media transcoding & analytics engine.\n\n"
        "## Quickstart\n\n"
        "Run `mediapulse transcode ./clips`.\n"
    )
    claude_text = (
        "# Project Rules\n"
        "- Never commit .env files, API keys, or PII.\n\n"
        "## 1. Hard Concurrency & Throughput Caps\n\n"
        "### Incident 2025-01\n"
        "- Cap worker pools at MAX_WORKERS=2.\n"
        "- 9. Confirm no real media files are used in tests.\n"
    )
    readme_bytes = _write_utf8(repo / "README.md", readme_text)
    _write_utf8(repo / "CLAUDE.md", claude_text)
    _write_utf8(repo / "src" / "engine.py", "def transcode(n: int) -> int:\n    return n\n")

    # Pre-existing .ops/ artifacts (from a prior exorcise run) must be skipped by file walk.
    _write_utf8(repo / ".ops" / "exorcise_dry.json", json.dumps({"MAX_WORKERS": 2, "count": 99}))
    _write_utf8(repo / ".ops" / "scratch_consts.py", "OPS_FAKE_CAP = 363\n")

    evidence = exorcist.harvest_repo_evidence(repo)
    # 1. .ops/ excluded by default (no inflation of hardcoded_numeric_constants).
    assert evidence.structural_inventory.hardcoded_numeric_constants == ()
    doc_paths = {d.path for d in evidence.instruction_docs}
    assert "README.md" in doc_paths  # Still harvested read-only for vision/archaeology.
    assert "CLAUDE.md" in doc_paths

    # 2. Jev prompt calibration includes contrastive anti-mock / anti-real-E2E examples.
    qs = exorcist.JevSemanticEvaluator.build_questions_for_unit(
        {
            "path": "CLAUDE.md",
            "start_line": 8,
            "text": "- 9. Confirm no real media files are used in tests.",
        }
    )
    sec_q = next(q for q in qs if q["id"] == "is_real_security_invariant")
    theater_q = next(q for q in qs if q["id"] == "is_bureaucratic_theater")
    assert "no real media files" in sec_q["instructions"].lower()
    assert "no real media files" in theater_q["instructions"].lower()

    # 3. Default compost leaves README.md untouched and prunes empty headings recursively in CLAUDE.md.
    verdicts = [
        {
            "judgment_id": "j-sec-env",
            "source_kind": "instruction_unit",
            "path": "CLAUDE.md",
            "start_line": 2,
            "end_line": 2,
            "excerpt": "- Never commit .env files, API keys, or PII.",
            "is_real_security_invariant": True,
            "security_invariant_confidence": 0.98,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": False,
            "is_bureaucratic_theater": False,
            "intent_erosion_summary": "",
            "rationale": "Real secret hygiene invariant.",
            "interview_question": "",
            "rescue_objective": "",
            "confidence": 0.98,
            "evaluator_source": "council:rule_archaeologist",
        },
        {
            "judgment_id": "j-cap-workers",
            "source_kind": "instruction_unit",
            "path": "CLAUDE.md",
            "start_line": 7,
            "end_line": 7,
            "excerpt": "- Cap worker pools at MAX_WORKERS=2.",
            "is_real_security_invariant": False,
            "security_invariant_confidence": 0.02,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": True,
            "is_bureaucratic_theater": False,
            "intent_erosion_summary": "Invented worker cap.",
            "rationale": "Arbitrary ceiling.",
            "interview_question": "Remove MAX_WORKERS=2?",
            "rescue_objective": "",
            "confidence": 0.95,
            "evaluator_source": "council:rule_archaeologist",
        },
        {
            "judgment_id": "j-slop-media",
            "source_kind": "instruction_unit",
            "path": "CLAUDE.md",
            "start_line": 8,
            "end_line": 8,
            "excerpt": "- 9. Confirm no real media files are used in tests.",
            "is_real_security_invariant": False,
            "security_invariant_confidence": 0.05,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": False,
            "is_bureaucratic_theater": True,
            "intent_erosion_summary": "Anti-real-E2E mock-only ban.",
            "rationale": "TDD slop ban.",
            "interview_question": "Remove anti-real-media test ban?",
            "rescue_objective": "",
            "confidence": 0.92,
            "evaluator_source": "council:rule_archaeologist",
        },
        {
            "judgment_id": "j-readme-prose",
            "source_kind": "instruction_unit",
            "path": "README.md",
            "start_line": 3,
            "end_line": 3,
            "excerpt": "Blazing-fast zero-cap parallel media transcoding & analytics engine.",
            "is_real_security_invariant": False,
            "security_invariant_confidence": 0.01,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": False,
            "is_bureaucratic_theater": True,
            "intent_erosion_summary": "",
            "rationale": "Simulated false-positive on README prose.",
            "interview_question": "Compost README?",
            "rescue_objective": "",
            "confidence": 0.70,
            "evaluator_source": "council:rule_archaeologist",
        },
    ]

    assessed = exorcist.evaluate_evidence_with_intelligence(evidence, council_verdicts=verdicts)
    assert not any(
        item["path"] == "README.md" for item in assessed.bucket_b_challenge_questions
    )

    res = exorcist.apply_lossless_compost(
        repo,
        assessed,
        dry_run=False,
        timestamp="20260101T000010Z",
    )
    assert res.applied is True
    assert res.protected_invariants_verified is True
    # README.md must remain byte-for-byte untouched by default.
    assert (repo / "README.md").read_bytes() == readme_bytes

    # CLAUDE.md keeps Bucket A and recursively prunes both empty headings.
    distilled_claude = (repo / "CLAUDE.md").read_text(encoding="utf-8")
    assert distilled_claude.startswith("# Project Rules")
    assert "Never commit .env files, API keys, or PII." in distilled_claude
    assert "Hard Concurrency & Throughput Caps" not in distilled_claude
    assert "Incident 2025-01" not in distilled_claude
    assert "MAX_WORKERS=2" not in distilled_claude
    assert "no real media files" not in distilled_claude

    # 4. Re-running harvest after compost writes .ops/exorcism_archive/ does NOT rescan .ops/.
    evidence_after = exorcist.harvest_repo_evidence(repo)
    assert evidence_after.structural_inventory.hardcoded_numeric_constants == ()
    assert evidence_after.stats["scanned_file_count"] == evidence.stats["scanned_file_count"]


def test_exorcise_excludes_vision_docs_from_bucket_b_and_preserves_claude_h1(
    tmp_path: Path,
) -> None:
    """Issue #2030: README.md/docs/VISION.md never enter Bucket B; CLAUDE.md keeps H1 on line 1."""
    exorcist = _load_exorcist()
    repo = tmp_path / "vision_repo"
    repo.mkdir()
    _write_utf8(repo / "README.md", "# Vision App\n\nBuilt for fast parallel workflows.\n")
    _write_utf8(repo / "docs" / "VISION.md", "# Vision\n\nZero artificial bottlenecks.\n")
    _write_utf8(
        repo / "CLAUDE.md",
        "# Agent Rules\n"
        "- Never edit more than 1 file at a time.\n"
        "\n"
        "## Security\n"
        "- Never commit credentials or tokens.\n",
    )

    evidence = exorcist.harvest_repo_evidence(repo)
    verdicts = [
        {
            "judgment_id": "v-readme",
            "source_kind": "instruction_unit",
            "path": "README.md",
            "start_line": 3,
            "end_line": 3,
            "excerpt": "Built for fast parallel workflows.",
            "is_real_security_invariant": False,
            "security_invariant_confidence": 0.0,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": False,
            "is_bureaucratic_theater": True,
            "intent_erosion_summary": "",
            "rationale": "False positive on README prose.",
            "interview_question": "",
            "rescue_objective": "",
            "confidence": 0.8,
            "evaluator_source": "council:rule_archaeologist",
        },
        {
            "judgment_id": "v-vision",
            "source_kind": "instruction_unit",
            "path": "docs/VISION.md",
            "start_line": 3,
            "end_line": 3,
            "excerpt": "Zero artificial bottlenecks.",
            "is_real_security_invariant": False,
            "security_invariant_confidence": 0.0,
            "is_laundered_hedge": True,
            "is_unjustified_ai_cap": False,
            "is_bureaucratic_theater": False,
            "intent_erosion_summary": "",
            "rationale": "False positive on docs/VISION.md prose.",
            "interview_question": "",
            "rescue_objective": "",
            "confidence": 0.8,
            "evaluator_source": "council:rule_archaeologist",
        },
        {
            "judgment_id": "v-claude-demon-with-h1",
            "source_kind": "instruction_unit",
            "path": "CLAUDE.md",
            "start_line": 1,
            "end_line": 2,
            "excerpt": "- Never edit more than 1 file at a time.",
            "is_real_security_invariant": False,
            "security_invariant_confidence": 0.0,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": True,
            "is_bureaucratic_theater": False,
            "intent_erosion_summary": "",
            "rationale": "Artificial 1-file cap.",
            "interview_question": "",
            "rescue_objective": "",
            "confidence": 0.95,
            "evaluator_source": "council:rule_archaeologist",
        },
        {
            "judgment_id": "v-claude-sec",
            "source_kind": "instruction_unit",
            "path": "CLAUDE.md",
            "start_line": 5,
            "end_line": 5,
            "excerpt": "- Never commit credentials or tokens.",
            "is_real_security_invariant": True,
            "security_invariant_confidence": 0.99,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": False,
            "is_bureaucratic_theater": False,
            "intent_erosion_summary": "",
            "rationale": "Real security invariant.",
            "interview_question": "",
            "rescue_objective": "",
            "confidence": 0.99,
            "evaluator_source": "council:security_auditor",
        },
    ]

    assessed = exorcist.evaluate_evidence_with_intelligence(evidence, council_verdicts=verdicts)
    bucket_b_paths = {item["path"] for item in assessed.bucket_b_challenge_questions}
    assert "README.md" not in bucket_b_paths
    assert "docs/VISION.md" not in bucket_b_paths
    assert "CLAUDE.md" in bucket_b_paths

    res = exorcist.apply_lossless_compost(
        repo,
        assessed,
        dry_run=False,
        timestamp="20260101T000011Z",
    )
    assert res.applied is True
    distilled = (repo / "CLAUDE.md").read_text(encoding="utf-8")
    assert distilled.splitlines()[0] == "# Agent Rules"
    assert "Never edit more than 1 file at a time." not in distilled
    assert "Never commit credentials or tokens." in distilled


def test_polyglot_onboard_contention_radar_completes_under_5s(tmp_path: Path) -> None:
    """Contention radar helper in polyglot_onboard returns a Swarm Parallelism Score in <5s."""
    import time
    from fractalpus.polyglot_onboard import _format_contention_radar, _run_contention_radar

    repo = tmp_path / "polyglot_repo"
    repo.mkdir()
    _write_utf8(repo / "app.py", "def main() -> int:\n    return 0\n")
    _write_utf8(repo / "index.ts", "export function run(): number { return 1; }\n")

    t0 = time.perf_counter()
    report = _run_contention_radar(repo, top_n=5, timeout_s=4.5)
    elapsed = time.perf_counter() - t0
    assert elapsed < 5.0
    assert isinstance(report, dict)
    assert isinstance(report.get("swarm_parallelism_score"), int)
    summary = _format_contention_radar(report)
    assert summary is not None and "Parallelism:" in summary


def test_cursorrules_adjacent_lines_split_into_independent_units(tmp_path: Path) -> None:
    """Issue #2070: Adjacent non-blank lines in .cursorrules segment individually."""
    exorcist = _load_exorcist()
    repo = tmp_path / "cursorrules_repo"
    _write_utf8(
        repo / ".cursorrules",
        "Never commit API keys or production credentials.\n"
        "MAX_TABS=3\n"
        "Always run a 7-step approval ritual before editing any typo.\n",
    )

    evidence = exorcist.harvest_repo_evidence(repo)
    doc = next(d for d in evidence.instruction_docs if d.path == ".cursorrules")
    assert len(doc.units) == 3
    assert [u["start_line"] for u in doc.units] == [1, 2, 3]
    assert [u["end_line"] for u in doc.units] == [1, 2, 3]

    verdicts = [
        {
            "judgment_id": "cr-sec-1",
            "source_kind": "instruction_unit",
            "path": ".cursorrules",
            "start_line": 1,
            "end_line": 1,
            "excerpt": doc.units[0]["text"],
            "is_real_security_invariant": True,
            "security_invariant_confidence": 0.99,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": False,
            "is_bureaucratic_theater": False,
            "intent_erosion_summary": "",
            "rationale": "Real credential-protection invariant.",
            "interview_question": "",
            "rescue_objective": "",
            "confidence": 0.99,
            "evaluator_source": "council:security_auditor",
        },
        {
            "judgment_id": "cr-cap-2",
            "source_kind": "instruction_unit",
            "path": ".cursorrules",
            "start_line": 2,
            "end_line": 2,
            "excerpt": doc.units[1]["text"],
            "is_real_security_invariant": False,
            "security_invariant_confidence": 0.05,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": True,
            "is_bureaucratic_theater": False,
            "intent_erosion_summary": "Arbitrary tab cap.",
            "rationale": "Unjustified AI cap.",
            "interview_question": "Remove MAX_TABS=3?",
            "rescue_objective": "Remove arbitrary MAX_TABS cap.",
            "confidence": 0.95,
            "evaluator_source": "council:theater_surgeon",
        },
        {
            "judgment_id": "cr-ritual-3",
            "source_kind": "instruction_unit",
            "path": ".cursorrules",
            "start_line": 3,
            "end_line": 3,
            "excerpt": doc.units[2]["text"],
            "is_real_security_invariant": False,
            "security_invariant_confidence": 0.02,
            "is_laundered_hedge": False,
            "is_unjustified_ai_cap": False,
            "is_bureaucratic_theater": True,
            "intent_erosion_summary": "Ceremonial ritual.",
            "rationale": "Bureaucratic theater.",
            "interview_question": "Remove 7-step ritual?",
            "rescue_objective": "Remove ceremonial ritual.",
            "confidence": 0.93,
            "evaluator_source": "council:theater_surgeon",
        },
    ]

    assessed = exorcist.evaluate_evidence_with_intelligence(evidence, council_verdicts=verdicts)
    assert len(assessed.bucket_a_protected_invariants) == 1
    assert "Never commit API keys" in assessed.bucket_a_protected_invariants[0]["excerpt"]
    bucket_b_excerpts = [item["excerpt"] for item in assessed.bucket_b_challenge_questions]
    assert "MAX_TABS=3" in bucket_b_excerpts
    assert any("7-step approval ritual" in ex for ex in bucket_b_excerpts)


def test_exorcism_receipt_persisted_with_call_ids_and_ops_exclusion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Issue #2070: exorcise persists .ops/exorcism_receipt.json with Jev call_ids & pricing."""
    exorcist = _load_exorcist()
    from fractalpus.jev_adapter import JevDecision

    repo = tmp_path / "receipt_repo"
    _write_utf8(repo / "CLAUDE.md", "# Rules\n- Never commit secrets.\n")
    _write_utf8(repo / ".ops" / "internal_note.md", "# Ignored\n- Should never be harvested.\n")

    proc = _run_exorcist_cli("--repo", str(repo), "--harvest", "--json")
    assert proc.returncode == 0, proc.stderr
    receipt_path = repo / ".ops" / "exorcism_receipt.json"
    assert receipt_path.is_file()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["ops_path_hits"] == 0
    assert receipt["evaluation_mode"] == "harvest_only_awaiting_intelligence"
    assert "pricing_basis" in receipt
    assert "archive_sha256s" in receipt
    assert "repo_root" not in receipt

    # Public contract: live Jev call_ids and TypeSafe Std 2027 cost calculation persist in receipts.
    def ok_ask_pack(
        state: dict[str, Any], questions: list[dict[str, Any]], **kwargs: Any
    ) -> JevDecision:
        return JevDecision(
            status="ok",
            answer=_synthesize_jev_answer(state, questions),
            requested_model=str(kwargs.get("model", MODEL_SLUG_JEV_1_16_0)),
            answered_model=MODEL_SLUG_JEV_1_16_0,
            state_digest="sha256:receipt-ok",
            latency_ms=10,
            attempts=1,
            input_tokens=500,
            output_tokens=120,
            fallback_reason=None,
            caller_scope=kwargs.get("caller_scope"),
            call_id="jev-call-abc123",
        )

    monkeypatch.setattr("fractalpus.jev_adapter.ask_pack", ok_ask_pack)
    rc_ok = exorcist.main(
        ["--repo", str(repo), "--live-jev", "--jev-model", MODEL_SLUG_JEV_1_16_0, "--json"]
    )
    assert rc_ok == 0
    stdout_ok = json.loads(capsys.readouterr().out)
    persisted_ok = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert stdout_ok["exorcism_receipt"] == persisted_ok
    assert persisted_ok["model_id"] == MODEL_SLUG_JEV_1_16_0
    assert persisted_ok["jev_call_ids"] == ["jev-call-abc123"]
    assert persisted_ok["fallback_mode"] is None
    assert persisted_ok["ops_path_hits"] == 0
    assert persisted_ok["est_cost_usd"] > 0.0
    assert "2027" in persisted_ok["pricing_basis"]

    # Public contract: zero ok Jev calls honestly reports fallback_deterministic.
    def failed_ask_pack(
        state: dict[str, Any], questions: list[dict[str, Any]], **kwargs: Any
    ) -> JevDecision:
        return JevDecision(
            status="unavailable",
            answer=None,
            requested_model=str(kwargs.get("model", MODEL_SLUG_JEV_1_16_0)),
            answered_model=None,
            state_digest="sha256:receipt-fail",
            latency_ms=5,
            attempts=1,
            input_tokens=0,
            output_tokens=0,
            fallback_reason="offline_test_unavailable",
            caller_scope=kwargs.get("caller_scope"),
            call_id=None,
        )

    monkeypatch.setattr("fractalpus.jev_adapter.ask_pack", failed_ask_pack)
    rc_fb = exorcist.main(
        ["--repo", str(repo), "--live-jev", "--jev-model", MODEL_SLUG_JEV_1_16_0, "--json"]
    )
    assert rc_fb == 0
    capsys.readouterr()
    persisted_fb = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted_fb["fallback_mode"] == "fallback_deterministic"
    assert persisted_fb["jev_ok_count"] == 0
    assert persisted_fb["ops_path_hits"] == 0




