"""Behavioral and contract tests for WN4-05 Lossless Handoff Compressor.

Covers:
1. Lossless retention of Founder rulings & verbatim stop_condition (text + dict).
2. Active UUID conversation IDs retained; UUID hex segments not misclassified as SHAs.
3. Commit SHAs (7-40 hex in context) retained; ordinary words, dates, sha256 excluded.
4. PR/Issue # refs retained; #21 does not satisfy #210; CSS hex & HTML entities ignored.
5. POSIX and Windows file paths retained cleanly through JSON escaping.
6. Command exit codes retained across text & structured JSON formats.
7. Unresolved tensions, blockers, falsified paths, and explicit hedges preserved verbatim.
8. Fail-closed verification on deleted UUID (result + strict LosslessAnchorDroppedError).
9. Fail-closed verification on deleted Founder stop_condition (passed=False, digest_match=False).
10. Fail-closed verification when anchor is removed from capsule["anchors"] despite appearing in summary.
11. Fail-closed verification on plain-text / non-capsule inputs including #21 vs #210 boundary.
12. Fail-closed BudgetOverflowError when irreducible anchors exceed max_bytes (strict=True).
13. Budget overflow with strict=False retains 100% anchors, within_budget=False, passed=True.
14. <= 4096 byte budget on 256KB+ verbose shift transcript with exact UTF-8 byte_size().
15. <= 4096 byte budget on 300KB+ SHIFT_HANDOFF.json passed as dict, JSON string, and Path.
16. < 500ms latency SLA benchmark on 256KB+ inputs.
17. Determinism: repeated compression yields identical anchor_digest and anchors.
18. Empty / trivial input handling.
19. Auto-discovery of `handoff-compress` CommandSpec via fractalpus.commands registry.
20. CLI E2E `compress` with file input, --output, --json (<= 4096 bytes on disk).
21. CLI E2E `compress --input -` piped to `verify-lossless` (0 pass, 1 tamper, 2 IO error).
22. CLI E2E `benchmark --json` (0 normal SLA, 1 impossible --budget-ms 0.001).
23. DecisionContractV1 / DecisionEffectV1 ledger emission + dry_run emits zero events.
24. Invalid input validation: max_bytes <= 0 raises ValueError; CLI exits 2 on bad args.
25. Constants, schema metadata, and compute_anchor_digest invariance.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest

from fractalpus.commands import CommandSpec, get_command_spec
from fractalpus.consolidation.lossless_handoff_compressor import (
    ANCHOR_CATEGORIES,
    DEFAULT_MAX_BYTES,
    ORGAN_ID,
    SCHEMA_VERSION,
    BudgetOverflowError,
    CompressedHandoffCapsuleV1,
    LosslessAnchorDroppedError,
    LosslessCompressionError,
    LosslessVerificationResult,
    compress_handoff,
    compute_anchor_digest,
    extract_irreducible_anchors,
    generate_synthetic_handoff_payload,
    run_compression_benchmark,
    verify_claim_preservation,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_cli(
    *args: str,
    stdin_text: str | None = None,
    ops_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) if not existing_pp else f"{REPO_ROOT}{os.pathsep}{existing_pp}"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["FRACTALPUS_3GEAR_OFFLINE"] = "1"
    if ops_dir is not None:
        env["FRACTALPUS_OPS_DIR"] = str(ops_dir)
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        input=stdin_text,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _read_ledger_events(ops_dir: Path) -> list[dict[str, Any]]:
    ledger = ops_dir / "capability_ledger.jsonl"
    if not ledger.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in ledger.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            events.append(json.loads(line))
    return events


def _all_anchor_values(anchors: dict[str, list[str]]) -> set[str]:
    values: set[str] = set()
    for items in anchors.values():
        values.update(items)
    return values


def _build_verbose_transcript(*, target_kb: int = 260) -> str:
    """Build a realistic 256KB+ shift transcript packed with noise and critical anchors."""
    header = "\n".join(
        [
            "=== SHIFT HANDOFF TRANSCRIPT ===",
            "Founder ruling: Do NOT merge until live verification passes on clean main.",
            "stop_condition: Stop immediately if pytest shows any regression or byte budget exceeds 4096 bytes.",
            "Active conversation UUID: 550e8400-e29b-41d4-a716-446655440000",
            "Peer session: 123e4567-e89b-12d3-a456-426614174000",
            "Merged commit abcdef1234567890 and cherry-picked commit 13579bdf.",
            "Tracked PR #3009, Closes #2100, Part of #2093.",
            "Edited fractalpus/consolidation/lossless_handoff_compressor.py and D:\\Fractalpus\\tests\\test_wn4_05_lossless_handoff_compressor.py.",
            "Verification command finished with exit code 0; earlier dry run had rc=2.",
            "Unresolved tension: Team A prefers strict fail-closed rejection; Team B argues for warning-only mode on legacy handoffs.",
            "Blocker: Staging mirror occasionally times out under concurrent uploads; hedge: latency SLA may still fluctuate on cold Python imports.",
            "Falsified path: Naive regex word-boundary truncation dropped Windows backslashes and PR #210.",
            "",
        ]
    )
    filler_line = (
        "2026-12-27T21:00:00Z INFO coordinator heartbeat ok: worker pool idle, "
        "cascade defaced feedback buffer nominal, color=#123abc entity=&#123; "
        "no changes detected, waiting for next wave dispatch.\n"
    )
    target_bytes = target_kb * 1024
    parts = [header]
    current_bytes = len(header.encode("utf-8"))
    while current_bytes < target_bytes:
        parts.append(filler_line)
        current_bytes += len(filler_line.encode("utf-8"))
    return "".join(parts)


def _build_large_shift_handoff_dict(*, target_kb: int = 310) -> dict[str, Any]:
    """Build a realistic 300KB+ SHIFT_HANDOFF.json dict."""
    noise_chunk = (
        "Routine status heartbeat: polling queue empty, cache hit rate nominal, "
        "cascade feedback defaced ignored, date 20261227.\n"
    )
    filler_count = max(1, (target_kb * 1024) // len(noise_chunk.encode("utf-8")))
    return {
        "schema_version": "ShiftHandoffV1",
        "founder_ruling": "Founder ruling: Strict <= 4096 byte lossless capsule is mandatory.",
        "stop_condition": "Stop immediately if any irreducible anchor or hedge is dropped.",
        "active_conversation_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
        "head_commit": "0123456789abcdef01234567",
        "pr_ref": "PR #3009",
        "issue_ref": "Closes #2100",
        "parent_issue": "Part of #2093",
        "changed_files": [
            "fractalpus/commands/handoff_compress_cmd.py",
            r"D:\Fractalpus\fractalpus\consolidation\lossless_handoff_compressor.py",
        ],
        "exit_code": 0,
        "prior_failure_rc": 1,
        "unresolved_tensions": [
            "Competing view: strict overflow error vs soft warning fallback for legacy callers.",
        ],
        "blockers": [
            "Blocker: Windows backslash escaping must survive round-trip JSON serialization.",
        ],
        "hedges": [
            "Possibly sensitive to cold-start disk caching on CI runners.",
        ],
        "falsified_paths": [
            "Falsified: LLM summarization alone dropped exact UUIDs and exit codes.",
        ],
        "transcript_log": noise_chunk * filler_count,
    }


def test_public_constants_and_error_hierarchy() -> None:
    """Module exports canonical schema, organ id, budget, categories, and error types."""
    assert SCHEMA_VERSION == "CompressedHandoffCapsuleV1"
    assert ORGAN_ID == "fractalpus.consolidation.lossless_handoff_compressor"
    assert DEFAULT_MAX_BYTES == 4096
    assert ANCHOR_CATEGORIES == (
        "founder_rulings",
        "uuids",
        "commit_shas",
        "issue_pr_refs",
        "file_paths",
        "exit_codes",
        "tensions_and_hedges",
    )
    assert issubclass(LosslessAnchorDroppedError, LosslessCompressionError)
    assert issubclass(BudgetOverflowError, LosslessCompressionError)


def test_retains_founder_rulings_and_verbatim_stop_condition_text_and_dict() -> None:
    """Founder rulings and verbatim stop_condition survive compression for text and dict inputs."""
    ruling_text = "Founder ruling: Never silently drop unresolved tensions or blockers."
    stop_text = "Stop immediately if verify_claim_preservation reports missing anchors."
    source_text = f"{ruling_text}\nstop_condition: {stop_text}\nAll else is routine chatter.\n"

    capsule_text = compress_handoff(source_text, dry_run=True)
    text_rulings = " | ".join(capsule_text.anchors["founder_rulings"])
    assert "Never silently drop unresolved tensions" in text_rulings
    assert stop_text in text_rulings
    assert capsule_text.verification["passed"] is True

    source_dict = {
        "founder_ruling": ruling_text,
        "stop_condition": stop_text,
        "notes": "routine heartbeat " * 100,
    }
    capsule_dict = compress_handoff(source_dict, dry_run=True)
    dict_rulings = " | ".join(capsule_dict.anchors["founder_rulings"])
    assert "Never silently drop unresolved tensions" in dict_rulings
    assert stop_text in dict_rulings
    assert verify_claim_preservation(source_dict, capsule_dict).passed is True


def test_retains_uuids_and_excludes_uuid_segments_from_commit_shas() -> None:
    """Active UUID conversation IDs are preserved; their hex segments are NOT commit SHAs."""
    uuid_a = "550e8400-e29b-41d4-a716-446655440000"
    uuid_b = "123e4567-e89b-12d3-a456-426614174000"
    source = f"Active session UUID: {uuid_a}\nFollow-up conversation: {uuid_b}\n"

    anchors = extract_irreducible_anchors(source)
    assert uuid_a in anchors["uuids"]
    assert uuid_b in anchors["uuids"]

    uuid_segments = {seg.lower() for u in (uuid_a, uuid_b) for seg in u.split("-")}
    extracted_shas = {s.lower() for s in anchors["commit_shas"]}
    assert extracted_shas.isdisjoint(uuid_segments)

    capsule = compress_handoff(source, dry_run=True)
    assert uuid_a in capsule.anchors["uuids"]
    assert uuid_b in capsule.anchors["uuids"]
    assert verify_claim_preservation(source, capsule).passed is True


def test_commit_sha_extraction_precision_and_false_positive_rejection() -> None:
    """7-40 hex commit SHAs in context are kept; ordinary words, dates, and sha256 digests are excluded."""
    sha_short = "a1b2c3d"
    sha_full = "deadbeefcafebabe0123456789abcdef12345678"
    sha256_digest = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    source = (
        f"commit {sha_short} fixed parser; merged commit {sha_full}.\n"
        f"The cascade defaced feedback on date 20261227.\n"
        f"artifact sha256:{sha256_digest}\n"
    )

    anchors = extract_irreducible_anchors(source)
    shas_lower = {s.lower() for s in anchors["commit_shas"]}
    assert sha_short in shas_lower
    assert sha_full in shas_lower
    for false_pos in ("cascade", "defaced", "feedback", "20261227", sha256_digest):
        assert false_pos not in shas_lower

    capsule = compress_handoff(source, dry_run=True)
    assert verify_claim_preservation(source, capsule).passed is True


def test_issue_pr_refs_boundary_and_css_html_exclusion() -> None:
    """PR/Issue refs are kept verbatim; #21 does not satisfy #210; CSS hex and HTML entities ignored."""
    source = (
        "Opened PR #3009, Closes #2100, Part of #2093, depends on #210.\n"
        "Background style color: #123abc; entity: &#123;; border: #ff00aa;\n"
    )

    anchors = extract_irreducible_anchors(source)
    joined = " | ".join(anchors["issue_pr_refs"])
    assert "#3009" in joined
    assert "#2100" in joined
    assert "#2093" in joined
    assert "#210" in joined
    assert "#123abc" not in joined.lower()
    assert "&#123;" not in joined
    assert "#ff00aa" not in joined.lower()

    capsule = compress_handoff(source, dry_run=True)
    assert verify_claim_preservation(source, capsule).passed is True

    # Boundary check: replacing #210 with #21 must fail closed.
    tampered = copy.deepcopy(capsule.to_dict())
    tampered["anchors"]["issue_pr_refs"] = [
        ref.replace("#210", "#21") if ref.endswith("#210") or ref == "#210" else ref
        for ref in tampered["anchors"]["issue_pr_refs"]
    ]
    res = verify_claim_preservation(source, tampered)
    assert res.passed is False
    assert any("#210" in m for m in res.missing_anchors.get("issue_pr_refs", []))


def test_retains_posix_and_windows_file_paths_through_json_roundtrip() -> None:
    """Both POSIX and Windows file paths survive JSON serialization with backslashes intact."""
    posix_path = "fractalpus/consolidation/lossless_handoff_compressor.py"
    win_path = r"D:\Fractalpus-wt-wn4-05\tests\test_wn4_05_lossless_handoff_compressor.py"
    source = f"Modified {posix_path} and verified {win_path}.\n"

    capsule = compress_handoff(source, dry_run=True)
    raw_json = capsule.to_json()
    reloaded = json.loads(raw_json)
    paths = reloaded["anchors"]["file_paths"]

    assert any(posix_path in p for p in paths)
    assert any(win_path in p for p in paths)
    assert verify_claim_preservation(source, reloaded).passed is True


def test_retains_command_exit_codes_text_and_structured_json() -> None:
    """Exit codes in prose (exit code, exit_code=, rc=, return code) and JSON survive losslessly."""
    source_text = (
        "Unit test suite finished with exit code 0.\n"
        "Lint failed with exit_code=1, canary had rc=2, OOM killer returned return code 137.\n"
    )
    capsule = compress_handoff(source_text, dry_run=True)
    codes_str = " | ".join(capsule.anchors["exit_codes"])
    for expected in ("0", "1", "2", "137"):
        assert expected in codes_str
    assert verify_claim_preservation(source_text, capsule).passed is True

    source_json = {"command": "pytest", "exit_code": 137, "previous_rc": 2}
    capsule_json = compress_handoff(source_json, dry_run=True)
    json_codes = " | ".join(capsule_json.anchors["exit_codes"])
    assert "137" in json_codes
    assert verify_claim_preservation(source_json, capsule_json).passed is True


def test_retains_tensions_blockers_falsified_paths_and_hedges_verbatim() -> None:
    """Unresolved tensions, disagreements, blockers, falsified paths, and hedges are not smoothed away."""
    source = (
        "Unresolved tension: Worker A recommends strict rejection while Worker B wants soft warnings.\n"
        "Disagreement: Should budget overflow abort CI or emit a warning artifact?\n"
        "Blocker: Upstream API rate-limit spikes intermittently during wave fan-out.\n"
        "Falsified path: Regex truncation dropped trailing backslashes and failed round-trip.\n"
        "Hedge: Possibly caused by cold import overhead; unclear whether RAM cache resolves it.\n"
    )

    capsule = compress_handoff(source, dry_run=True)
    preserved = " | ".join(capsule.anchors["tensions_and_hedges"]).lower()
    assert "worker a" in preserved and "worker b" in preserved
    assert "blocker" in preserved
    assert "falsified" in preserved
    assert "possibly" in preserved or "unclear" in preserved
    assert verify_claim_preservation(source, capsule).passed is True


def test_fail_closed_when_uuid_deleted_from_capsule() -> None:
    """Deleting a UUID returns passed=False with exact missing UUID; strict=True raises."""
    uuid_val = "550e8400-e29b-41d4-a716-446655440000"
    source = f"Active conversation UUID: {uuid_val}\n"
    capsule = compress_handoff(source, dry_run=True)

    tampered = copy.deepcopy(capsule.to_dict())
    tampered["anchors"]["uuids"] = [u for u in tampered["anchors"]["uuids"] if u != uuid_val]

    res = verify_claim_preservation(source, tampered)
    assert isinstance(res, LosslessVerificationResult)
    assert res.passed is False
    assert uuid_val in res.missing_anchors.get("uuids", [])
    assert res.digest_match is False

    with pytest.raises(LosslessAnchorDroppedError) as exc_info:
        verify_claim_preservation(source, tampered, strict=True)
    assert uuid_val in exc_info.value.missing_anchors.get("uuids", [])
    assert exc_info.value.result.passed is False


def test_fail_closed_when_founder_stop_condition_deleted() -> None:
    """Deleting a Founder stop_condition yields passed=False and digest_match=False."""
    stop_cond = "stop_condition: Abort release train if any canary returns rc=1."
    source = f"Founder ruling: Keep fail-closed gates active.\n{stop_cond}\n"
    capsule = compress_handoff(source, dry_run=True)

    tampered = copy.deepcopy(capsule.to_dict())
    tampered["anchors"]["founder_rulings"] = []

    res = verify_claim_preservation(source, tampered)
    assert res.passed is False
    assert res.digest_match is False
    assert len(res.missing_anchors) >= 1


def test_fail_closed_when_anchor_removed_from_anchors_even_if_in_summary() -> None:
    """Removing an anchor from capsule['anchors'] fails closed even if distilled_summary still contains it."""
    uuid_val = "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d"
    source = f"Conversation ID: {uuid_val}\n"
    capsule = compress_handoff(source, dry_run=True)

    tampered = copy.deepcopy(capsule.to_dict())
    tampered["anchors"]["uuids"] = []
    tampered["distilled_summary"] = f"{tampered.get('distilled_summary', '')} {uuid_val}"

    res = verify_claim_preservation(source, tampered)
    assert res.passed is False
    assert uuid_val in res.missing_anchors.get("uuids", [])
    assert res.digest_match is False


def test_fail_closed_on_plain_text_non_capsule_including_issue_boundary() -> None:
    """Plain-text candidate without capsule structure fails closed, including #21 vs #210."""
    source = "Tracked issue #210 and UUID 550e8400-e29b-41d4-a716-446655440000.\n"

    res_boundary = verify_claim_preservation(source, "Tracked issue #21 only.")
    assert res_boundary.passed is False
    assert any("#210" in m for m in res_boundary.missing_anchors.get("issue_pr_refs", []))
    assert "550e8400-e29b-41d4-a716-446655440000" in res_boundary.missing_anchors.get("uuids", [])

    # Exit-code prefix collision: exit_code=1 must not falsely match exit_code=137.
    res_exit = verify_claim_preservation("exit_code=1\n", "exit_code=137\n")
    assert res_exit.passed is False
    assert res_exit.missing_anchors.get("exit_codes")

    # Adversarial whitespace ReDoS guard: 256KB+ whitespace after "exit code" stays well under 500ms.
    adversarial = "exit code" + (" " * 20000) + "abc\n"
    adversarial_256k = adversarial + ("routine log line nominal.\n" * 9500)
    t0 = time.perf_counter()
    extract_irreducible_anchors(adversarial_256k)
    verify_claim_preservation("exit_code=1\n", adversarial)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 500.0, f"adversarial whitespace took {elapsed_ms:.1f}ms (>= 500ms)"


def test_budget_overflow_strict_raises_without_dropping_anchors() -> None:
    """When irreducible anchors exceed max_bytes, strict=True raises BudgetOverflowError."""
    uuids = [f"550e8400-e29b-41d4-a716-44665544{i:04d}" for i in range(40)]
    source = "\n".join(f"Active session UUID: {u}" for u in uuids)

    with pytest.raises(BudgetOverflowError) as exc_info:
        compress_handoff(source, max_bytes=256, strict=True, dry_run=True)

    assert exc_info.value.budget_bytes == 256
    assert exc_info.value.required_bytes > 256


def test_budget_overflow_non_strict_retains_all_anchors_and_flags_overflow() -> None:
    """With strict=False, overflow retains 100% anchors, sets within_budget=False, verification passed=True."""
    uuids = [f"123e4567-e89b-12d3-a456-42661417{i:04d}" for i in range(40)]
    source = "\n".join(f"Active session UUID: {u}" for u in uuids)

    capsule = compress_handoff(source, max_bytes=256, strict=False, dry_run=True)
    assert capsule.within_budget is False
    assert capsule.byte_size() > 256
    assert capsule.verification["passed"] is True
    for u in uuids:
        assert u in capsule.anchors["uuids"]


def test_strict_4096_budget_on_large_verbose_shift_transcript() -> None:
    """256KB+ verbose shift transcript compresses losslessly to <= 4096 exact UTF-8 bytes."""
    transcript = _build_verbose_transcript(target_kb=260)
    assert len(transcript.encode("utf-8")) >= 256 * 1024

    capsule = compress_handoff(transcript, max_bytes=DEFAULT_MAX_BYTES, strict=True, dry_run=True)
    encoded_bytes = len(capsule.to_json().encode("utf-8"))

    assert isinstance(capsule, CompressedHandoffCapsuleV1)
    assert capsule.schema_version == SCHEMA_VERSION
    assert capsule.byte_size() == encoded_bytes
    assert encoded_bytes <= DEFAULT_MAX_BYTES
    assert capsule.within_budget is True
    assert 0.0 < capsule.compression_ratio < 0.05
    assert capsule.source_bytes / capsule.compressed_bytes > 50.0
    assert capsule.verification["passed"] is True
    assert verify_claim_preservation(transcript, capsule).passed is True


def test_strict_4096_budget_on_large_shift_handoff_dict_json_and_path(tmp_path: Path) -> None:
    """300KB+ SHIFT_HANDOFF.json compresses to <= 4096 bytes whether passed as dict, JSON string, or Path."""
    handoff_dict = _build_large_shift_handoff_dict(target_kb=310)
    handoff_json = json.dumps(handoff_dict)
    assert len(handoff_json.encode("utf-8")) >= 300 * 1024

    handoff_path = tmp_path / "SHIFT_HANDOFF.json"
    handoff_path.write_text(handoff_json, encoding="utf-8")

    c_dict = compress_handoff(handoff_dict, max_bytes=DEFAULT_MAX_BYTES, dry_run=True)
    c_str = compress_handoff(handoff_json, max_bytes=DEFAULT_MAX_BYTES, dry_run=True)
    c_path = compress_handoff(handoff_path, max_bytes=DEFAULT_MAX_BYTES, dry_run=True)

    for cap in (c_dict, c_str, c_path):
        assert cap.byte_size() == len(cap.to_json().encode("utf-8")) <= DEFAULT_MAX_BYTES
        assert cap.within_budget is True
        assert cap.verification["passed"] is True

    assert verify_claim_preservation(handoff_dict, c_dict).passed is True
    assert verify_claim_preservation(handoff_json, c_str).passed is True
    assert verify_claim_preservation(handoff_path, c_path).passed is True


def test_latency_sla_benchmark_under_500ms_on_256kb_payload() -> None:
    """Benchmark confirms < 500ms latency SLA, <= 4096 bytes, and 100% lossless retention on 256KB+."""
    payload_text, _meta = generate_synthetic_handoff_payload(size_kb=256, seed=42)
    assert len(payload_text.encode("utf-8")) >= 256 * 1024

    iterations = 5
    report = run_compression_benchmark(
        size_kb=256,
        iterations=iterations,
        max_bytes=DEFAULT_MAX_BYTES,
        budget_ms=500.0,
        dry_run=True,
    )
    assert report["passed"] is True
    assert report["all_under_sla"] is True
    assert report["all_lossless"] is True
    assert report["all_within_budget"] is True
    assert report["transcript"]["all_under_sla"] is True
    assert report["shift_handoff_json"]["all_under_sla"] is True

    samples = report.get("iterations_detail") or report.get("samples") or report.get("results") or []
    if samples:
        assert len(samples) == iterations
        for sample in samples:
            assert sample["elapsed_ms"] < 500.0
    if "max_elapsed_ms" in report:
        assert report["max_elapsed_ms"] < 500.0
    if "p95_ms" in report:
        assert report["p95_ms"] < 500.0


def test_determinism_identical_digest_and_anchors() -> None:
    """Compressing the same input twice produces identical anchor_digest and anchors."""
    transcript = _build_verbose_transcript(target_kb=64)
    c1 = compress_handoff(transcript, dry_run=True)
    c2 = compress_handoff(transcript, dry_run=True)

    assert c1.anchor_digest == c2.anchor_digest
    assert c1.anchors == c2.anchors
    assert c1.anchor_digest == compute_anchor_digest(c1.anchors)


def test_empty_and_trivial_input_handling() -> None:
    """Empty and trivial inputs yield valid, within-budget, verified capsules."""
    for source in ("", "   \n\t  ", "Routine heartbeat ok."):
        cap = compress_handoff(source, dry_run=True)
        assert cap.schema_version == SCHEMA_VERSION
        assert cap.within_budget is True
        assert cap.byte_size() <= DEFAULT_MAX_BYTES
        assert cap.verification["passed"] is True
        assert verify_claim_preservation(source, cap).passed is True


def test_cli_command_auto_discovered_via_registry() -> None:
    """`handoff-compress` is auto-discovered as a CommandSpec in fractalpus.commands."""
    spec = get_command_spec("handoff-compress")
    assert spec is not None
    assert isinstance(spec, CommandSpec)
    assert spec.name == "handoff-compress"


def test_cli_compress_file_output_and_json_contract(tmp_path: Path) -> None:
    """CLI `compress` writes a valid <= 4096-byte CompressedHandoffCapsuleV1 JSON file."""
    src_file = tmp_path / "handoff_input.txt"
    out_file = tmp_path / "capsule.json"
    ops_dir = tmp_path / ".ops"
    src_file.write_text(_build_verbose_transcript(target_kb=260), encoding="utf-8")

    proc = _run_cli(
        "handoff-compress",
        "compress",
        "--input",
        str(src_file),
        "--output",
        str(out_file),
        "--max-bytes",
        "4096",
        "--ops-dir",
        str(ops_dir),
        "--json",
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert out_file.exists()

    raw_bytes = out_file.read_bytes()
    assert len(raw_bytes) <= DEFAULT_MAX_BYTES
    capsule = json.loads(raw_bytes.decode("utf-8"))
    assert capsule["schema_version"] == SCHEMA_VERSION
    assert capsule["within_budget"] is True
    assert capsule["verification"]["passed"] is True


def test_cli_stdin_pipe_to_verify_lossless_tamper_and_errors(tmp_path: Path) -> None:
    """CLI stdin `compress` pipes into `verify-lossless` (0 pass, 1 tamper, 2 missing file)."""
    source = (
        "Founder ruling: Fail closed on any dropped anchor.\n"
        "Active UUID: 550e8400-e29b-41d4-a716-446655440000\n"
        "Part of #2093 Closes #2100\n"
        "exit code 0\n"
    )
    ops_dir = tmp_path / ".ops"
    capsule_file = tmp_path / "capsule.json"
    tampered_file = tmp_path / "tampered.json"

    comp = _run_cli(
        "handoff-compress",
        "compress",
        "--input",
        "-",
        "--output",
        str(capsule_file),
        "--ops-dir",
        str(ops_dir),
        "--json",
        stdin_text=source,
    )
    assert comp.returncode == 0, f"stderr={comp.stderr}"

    ok = _run_cli(
        "handoff-compress",
        "verify-lossless",
        "--source",
        "-",
        "--capsule",
        str(capsule_file),
        "--ops-dir",
        str(ops_dir),
        "--json",
        stdin_text=source,
    )
    assert ok.returncode == 0, f"stderr={ok.stderr}\nstdout={ok.stdout}"
    ok_payload = json.loads(ok.stdout)
    assert ok_payload["passed"] is True

    # Tamper capsule by removing UUID.
    tampered = json.loads(capsule_file.read_text(encoding="utf-8"))
    tampered["anchors"]["uuids"] = []
    tampered_file.write_text(json.dumps(tampered), encoding="utf-8")

    bad = _run_cli(
        "handoff-compress",
        "verify-lossless",
        "--source",
        "-",
        "--capsule",
        str(tampered_file),
        "--ops-dir",
        str(ops_dir),
        "--json",
        stdin_text=source,
    )
    assert bad.returncode == 1, f"stderr={bad.stderr}\nstdout={bad.stdout}"

    missing = _run_cli(
        "handoff-compress",
        "verify-lossless",
        "--source",
        str(tmp_path / "does_not_exist.txt"),
        "--capsule",
        str(capsule_file),
        "--ops-dir",
        str(ops_dir),
    )
    assert missing.returncode == 2


def test_cli_benchmark_normal_and_impossible_sla(tmp_path: Path) -> None:
    """CLI `benchmark --json` exits 0 on normal SLA and 1 on impossible --budget-ms 0.001."""
    ops_dir = tmp_path / ".ops"

    ok = _run_cli(
        "handoff-compress",
        "benchmark",
        "--size-kb",
        "256",
        "--iterations",
        "3",
        "--max-bytes",
        "4096",
        "--budget-ms",
        "500",
        "--ops-dir",
        str(ops_dir),
        "--json",
    )
    assert ok.returncode == 0, f"stderr={ok.stderr}\nstdout={ok.stdout}"
    ok_payload = json.loads(ok.stdout)
    assert ok_payload["passed"] is True
    assert ok_payload["all_under_sla"] is True

    breach = _run_cli(
        "handoff-compress",
        "benchmark",
        "--size-kb",
        "256",
        "--iterations",
        "2",
        "--max-bytes",
        "4096",
        "--budget-ms",
        "0.001",
        "--ops-dir",
        str(ops_dir),
        "--json",
    )
    assert breach.returncode == 1, f"stderr={breach.stderr}\nstdout={breach.stdout}"


def test_ledger_emission_and_dry_run_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-dry-run emits DecisionContractV1/DecisionEffectV1 to capability_ledger.jsonl; dry_run emits zero."""
    ops_dir = tmp_path / ".ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    source = _build_verbose_transcript(target_kb=64)

    # dry_run=True emits zero ledger events.
    compress_handoff(source, ops_dir=ops_dir, dry_run=True, explicit_ops_dir=True)
    assert _read_ledger_events(ops_dir) == []

    # Normal run emits DecisionContractV1 and DecisionEffectV1 tied to ORGAN_ID.
    compress_handoff(source, ops_dir=ops_dir, dry_run=False, explicit_ops_dir=True)
    events = _read_ledger_events(ops_dir)
    assert len(events) >= 1

    serialized = json.dumps(events)
    assert ORGAN_ID in serialized
    assert "DecisionContractV1" in serialized
    assert "DecisionEffectV1" in serialized
    assert any(
        ev.get("event_type") == "effective"
        and isinstance(ev.get("detail"), dict)
        and ev["detail"].get("decision_effect_state") == "EFFECTIVE"
        and isinstance(ev["detail"].get("decision_effect"), dict)
        and ev["detail"]["decision_effect"].get("claimed_state") == "EFFECTIVE"
        and ev["detail"].get("operational_credit") == 1.0
        for ev in events
    )


def test_invalid_input_validation_api_and_cli(tmp_path: Path) -> None:
    """max_bytes <= 0 raises ValueError; CLI --max-bytes 0 and unknown subcommand exit 2."""
    with pytest.raises(ValueError):
        compress_handoff("hello", max_bytes=0, dry_run=True)

    with pytest.raises(ValueError):
        compress_handoff("hello", max_bytes=-128, dry_run=True)

    bad_budget = _run_cli(
        "handoff-compress",
        "compress",
        "--input",
        "-",
        "--max-bytes",
        "0",
        "--ops-dir",
        str(tmp_path / ".ops"),
        stdin_text="hello",
    )
    assert bad_budget.returncode == 2

    unknown_sub = _run_cli("handoff-compress", "nonexistent-subcommand")
    assert unknown_sub.returncode == 2
