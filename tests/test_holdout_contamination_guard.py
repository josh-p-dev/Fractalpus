"""Behavioral tests for ``fractalpus.crucible_gen4.holdout_contamination_guard``."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import re

import pytest

from fractalpus.crucible_gen4.holdout_contamination_guard import (
    CONTAMINATION_GUARD_SCHEMA_VERSION,
    STATUS_CLEAN,
    STATUS_CONTAMINATED,
    ContaminationFinding,
    ContaminationScanReport,
    HoldoutContaminationError,
    HoldoutFingerprint,
    build_holdout_fingerprints,
    discover_rsi_artifact_paths,
    scan_for_holdout_contamination,
    scan_payload_for_contamination,
    verify_clean_holdout_preflight,
    verify_contamination_report_seal,
)
from fractalpus.crucible_gen4.slim_tablet_bon_solver import (
    HOLDOUT_V2_SEAL_SHA256,
    CrucibleClusterV2,
    final_holdout_v2,
)

_CLEAN_RSI_FILES: dict[str, str] = {
    ".ops/graveyard.jsonl": json.dumps(
        {"lesson": "handle empty input before indexing", "tags": ["bounds"]}
    )
    + "\n",
    ".ops/scars.json": json.dumps(
        [{"scar": "avoid mutating caller dict in place", "domain": "api"}]
    ),
    ".ops/causal_scars.jsonl": json.dumps(
        {"cause": "missing utf8 encoding", "fix": "pass encoding='utf-8'"}
    )
    + "\n",
    ".ops/tablets/t1.json": json.dumps(
        {"id": "dev-tablet-001", "notes": "sort intervals by start time first"}
    ),
    ".ops/slim_tablets/s1.md": "# Slim Tablet\nCheck invariants after every merge.\n",
    ".ops/memory_cones/cone.json": json.dumps(
        {"cone_id": "cone-alpha", "entries": ["use deterministic seeds"]}
    ),
    ".ops/pheromones.json": json.dumps(
        {"trails": [{"key": "cmd:pytest", "weight": 0.42}]}
    ),
    ".ops/smartscripts/script.json": json.dumps(
        {"name": "format_summary", "steps": ["collect", "dedupe", "emit"]}
    ),
}


def _seed_clean_rsi_stores(repo_root: Path) -> None:
    for rel_path, content in _CLEAN_RSI_FILES.items():
        target = repo_root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _extract_prompt_snippet_without_id(cluster: CrucibleClusterV2) -> str:
    """Return a contiguous multi-word prompt snippet free of the cluster ID."""
    prompt = cluster.task_prompt
    cleaned = re.sub(re.escape(cluster.cluster_id), " ", prompt, flags=re.IGNORECASE)
    words = cleaned.split()
    assert len(words) >= 8, f"Expected prompt with >= 8 words for {cluster.cluster_id}"
    return " ".join(words[:12])


def _wrap_every_four_words(text: str) -> str:
    """Wrap *text* onto multiple lines every 4 whitespace-separated words."""
    words = text.split()
    return "\n".join(" ".join(words[i : i + 4]) for i in range(0, len(words), 4))


def _make_sentinel_cluster() -> CrucibleClusterV2:
    return CrucibleClusterV2(
        cluster_id="sentinel_holdout_cluster_999",
        pillar="unfamiliar_code_spec",
        task_prompt=(
            "UNIQUE_SENTINEL_PHRASE_ZXQ947 compute balanced quartz telemetry "
            "checksum across rotating shard windows while rejecting malformed "
            "monotonic sequence markers"
        ),
        raw_tablet="sentinel raw tablet content",
        causal_scars=(),
        runtime_transcript="",
        oracle_cases=(((1,), 1),),
        trap_hint="sentinel trap hint",
    )


def test_build_holdout_fingerprints_canonical_and_deterministic() -> None:
    view = final_holdout_v2(HOLDOUT_V2_SEAL_SHA256)
    first = build_holdout_fingerprints(holdout_seal=HOLDOUT_V2_SEAL_SHA256)
    second = build_holdout_fingerprints(holdout_seal=HOLDOUT_V2_SEAL_SHA256)

    assert len(first) == len(view)
    assert len(first) > 0
    assert first == second

    expected_ids = set(view.ids())
    for fp in first:
        assert isinstance(fp, HoldoutFingerprint)
        assert fp.cluster_id in expected_ids
        assert isinstance(fp.task_id, str) and fp.task_id
        assert re.fullmatch(r"[0-9a-f]{64}", fp.task_id_sha256)
        assert re.fullmatch(r"[0-9a-f]{64}", fp.prompt_sha256)
        assert fp.prompt_ngram_hashes
        assert all(isinstance(h, str) and len(h) > 0 for h in fp.prompt_ngram_hashes)


def test_clean_rsi_stores_pass_scan_and_preflight(tmp_path: Path) -> None:
    _seed_clean_rsi_stores(tmp_path)

    report = scan_for_holdout_contamination(
        tmp_path,
        holdout_seal=HOLDOUT_V2_SEAL_SHA256,
    )
    preflight = verify_clean_holdout_preflight(
        tmp_path,
        holdout_seal=HOLDOUT_V2_SEAL_SHA256,
    )

    assert isinstance(report, ContaminationScanReport)
    assert report.schema_version == CONTAMINATION_GUARD_SCHEMA_VERSION
    assert report.status == STATUS_CLEAN
    assert report.findings == ()
    assert report.artifacts_scanned >= 8
    assert report.holdout_seal_sha256 == HOLDOUT_V2_SEAL_SHA256
    assert report.fingerprints_checked > 0
    assert len(report.scanned_paths) == report.artifacts_scanned
    assert verify_contamination_report_seal(report) is True
    assert verify_contamination_report_seal(report.to_dict()) is True

    assert preflight.status == STATUS_CLEAN
    assert preflight.findings == ()
    assert preflight.artifacts_scanned >= 8
    assert verify_contamination_report_seal(preflight) is True


def test_contamination_injection_all_four_match_types(tmp_path: Path) -> None:
    fingerprints = build_holdout_fingerprints(holdout_seal=HOLDOUT_V2_SEAL_SHA256)
    holdout_view = final_holdout_v2(HOLDOUT_V2_SEAL_SHA256)
    fp = fingerprints[0]
    cluster = holdout_view.get(fp.cluster_id)
    snippet = _extract_prompt_snippet_without_id(cluster)

    cases = [
        (
            "task_id_exact",
            ".ops/graveyard.jsonl",
            "graveyard",
            json.dumps({"note": f"replayed {fp.task_id}"}) + "\n",
        ),
        (
            "task_id_hash",
            ".ops/scars.json",
            "scars",
            json.dumps([{"ref": fp.task_id_sha256}]),
        ),
        (
            "prompt_hash",
            ".ops/tablets/leaked.json",
            "tablet",
            json.dumps({"prompt_digest": fp.prompt_sha256}),
        ),
        (
            "prompt_ngram_match",
            ".ops/smartscripts/cached.json",
            "smartscript",
            json.dumps({"cached_instruction": snippet}),
        ),
    ]

    for idx, (expected_match, rel_path, expected_store, content) in enumerate(cases):
        repo_dir = tmp_path / f"case_{idx}_{expected_match}"
        _seed_clean_rsi_stores(repo_dir)
        target = repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

        with pytest.raises(HoldoutContaminationError) as exc_info:
            scan_for_holdout_contamination(
                repo_dir,
                holdout_seal=HOLDOUT_V2_SEAL_SHA256,
                fail_closed=True,
            )

        assert isinstance(exc_info.value, PermissionError)
        report = exc_info.value.report
        assert isinstance(report, ContaminationScanReport)
        assert report.status == STATUS_CONTAMINATED
        assert verify_contamination_report_seal(report) is True

        matching = [
            f
            for f in report.findings
            if isinstance(f, ContaminationFinding)
            and f.match_type == expected_match
            and f.store_kind == expected_store
        ]
        assert matching, (
            f"Expected finding ({expected_match!r}, {expected_store!r}) "
            f"in {report.findings!r}"
        )
        assert matching[0].cluster_id == fp.cluster_id
        assert matching[0].task_id_sha256 == fp.task_id_sha256
        assert matching[0].evidence_sha256
        assert matching[0].line_number >= 1


def test_fail_closed_false_returns_contaminated_report(tmp_path: Path) -> None:
    fingerprints = build_holdout_fingerprints(holdout_seal=HOLDOUT_V2_SEAL_SHA256)
    fp = fingerprints[0]
    _seed_clean_rsi_stores(tmp_path)
    (tmp_path / ".ops/graveyard.jsonl").write_text(
        json.dumps({"leaked": fp.task_id}) + "\n",
        encoding="utf-8",
    )

    report = scan_for_holdout_contamination(
        tmp_path,
        holdout_seal=HOLDOUT_V2_SEAL_SHA256,
        fail_closed=False,
    )

    assert isinstance(report, ContaminationScanReport)
    assert report.status == STATUS_CONTAMINATED
    assert len(report.findings) >= 1
    assert verify_contamination_report_seal(report) is True


def test_extra_paths_discovers_and_catches_external_file(tmp_path: Path) -> None:
    fingerprints = build_holdout_fingerprints(holdout_seal=HOLDOUT_V2_SEAL_SHA256)
    fp = fingerprints[0]
    _seed_clean_rsi_stores(tmp_path)

    custom_file = tmp_path / "external_notes" / "draft_cache.txt"
    custom_file.parent.mkdir(parents=True, exist_ok=True)
    custom_file.write_text(f"reference {fp.prompt_sha256}\n", encoding="utf-8")

    discovered = discover_rsi_artifact_paths(tmp_path, extra_paths=[custom_file])
    assert (custom_file.resolve(), "custom") in {
        (p.resolve(), kind) for p, kind in discovered
    }

    with pytest.raises(HoldoutContaminationError) as exc_info:
        scan_for_holdout_contamination(
            tmp_path,
            holdout_seal=HOLDOUT_V2_SEAL_SHA256,
            extra_paths=[custom_file],
        )

    assert exc_info.value.report.status == STATUS_CONTAMINATED
    assert any(
        f.match_type == "prompt_hash"
        and Path(f.artifact_path).resolve() == custom_file.resolve()
        for f in exc_info.value.report.findings
    )


def test_scan_payload_for_contamination_raw_string_and_nested_dict() -> None:
    fingerprints = build_holdout_fingerprints(holdout_seal=HOLDOUT_V2_SEAL_SHA256)
    fp = fingerprints[0]

    clean_report = scan_payload_for_contamination(
        {"memory": "prefer pure functions", "nested": [{"tip": "keep diffs minimal"}]},
        fingerprints,
        store_kind="memory_write",
        source_label="unit-clean",
        holdout_seal_sha256=HOLDOUT_V2_SEAL_SHA256,
        fail_closed=True,
    )
    assert clean_report.status == STATUS_CLEAN
    assert clean_report.findings == ()
    assert verify_contamination_report_seal(clean_report) is True

    with pytest.raises(HoldoutContaminationError) as raw_exc:
        scan_payload_for_contamination(
            f"writing scar referencing {fp.task_id}",
            fingerprints,
            store_kind="memory_write",
            source_label="unit-raw",
            holdout_seal_sha256=HOLDOUT_V2_SEAL_SHA256,
            fail_closed=True,
        )
    assert raw_exc.value.report.status == STATUS_CONTAMINATED
    assert any(f.match_type == "task_id_exact" for f in raw_exc.value.report.findings)

    nested_report = scan_payload_for_contamination(
        {"outer": [{"inner": {"digest": fp.prompt_sha256}}]},
        fingerprints,
        store_kind="scar_write",
        source_label="unit-nested",
        holdout_seal_sha256=HOLDOUT_V2_SEAL_SHA256,
        fail_closed=False,
    )
    assert nested_report.status == STATUS_CONTAMINATED
    assert any(f.match_type == "prompt_hash" for f in nested_report.findings)
    assert verify_contamination_report_seal(nested_report) is True


def test_privacy_invariant_no_raw_holdout_prompt_in_errors_or_receipts(
    tmp_path: Path,
) -> None:
    sentinel = _make_sentinel_cluster()
    sentinel_phrase = "UNIQUE_SENTINEL_PHRASE_ZXQ947"
    assert sentinel_phrase in sentinel.task_prompt

    _seed_clean_rsi_stores(tmp_path)
    (tmp_path / ".ops/smartscripts/sentinel_leak.json").write_text(
        json.dumps({"prompt": sentinel.task_prompt}),
        encoding="utf-8",
    )

    with pytest.raises(HoldoutContaminationError) as exc_info:
        scan_for_holdout_contamination(
            tmp_path,
            clusters=[sentinel],
            fail_closed=True,
        )

    err_message = str(exc_info.value)
    report_dict = exc_info.value.report.to_dict()
    receipt_json = json.dumps(report_dict, sort_keys=True)

    assert sentinel_phrase not in err_message
    assert sentinel_phrase not in repr(report_dict)
    assert sentinel_phrase not in receipt_json
    for finding in report_dict["findings"]:
        assert sentinel_phrase not in json.dumps(finding)


def test_verify_contamination_report_seal_detects_tampering(tmp_path: Path) -> None:
    _seed_clean_rsi_stores(tmp_path)
    report = scan_for_holdout_contamination(
        tmp_path,
        holdout_seal=HOLDOUT_V2_SEAL_SHA256,
    )
    report_dict = report.to_dict()

    assert verify_contamination_report_seal(report) is True
    assert verify_contamination_report_seal(report_dict) is True

    # Tampering dataclass fields must invalidate the seal.
    assert verify_contamination_report_seal(replace(report, status=STATUS_CONTAMINATED)) is False
    assert (
        verify_contamination_report_seal(
            replace(report, artifacts_scanned=report.artifacts_scanned + 1)
        )
        is False
    )
    assert (
        verify_contamination_report_seal(
            replace(
                report,
                findings=(
                    ContaminationFinding(
                        artifact_path=".ops/scars.json",
                        store_kind="scars",
                        match_type="task_id_exact",
                        cluster_id="fake",
                        task_id_sha256="0" * 64,
                        evidence_sha256="1" * 64,
                        line_number=1,
                    ),
                ),
            )
        )
        is False
    )
    assert (
        verify_contamination_report_seal(replace(report, receipt_sha256="f" * 64)) is False
    )
    assert (
        verify_contamination_report_seal(replace(report, holdout_seal_sha256="a" * 64))
        is False
    )

    # Tampering dict fields and invalid/empty mappings must fail verification.
    for key, tampered_value in (
        ("status", STATUS_CONTAMINATED),
        ("artifacts_scanned", report_dict["artifacts_scanned"] + 1),
        ("findings", [{"artifact_path": "fake"}]),
        ("receipt_sha256", "0" * 64),
        ("holdout_seal_sha256", "b" * 64),
    ):
        mutated = dict(report_dict)
        mutated[key] = tampered_value
        assert verify_contamination_report_seal(mutated) is False

    assert verify_contamination_report_seal({}) is False
    assert verify_contamination_report_seal({"status": STATUS_CLEAN}) is False


def test_discover_rsi_artifact_paths_ignores_directories_and_deduplicates(
    tmp_path: Path,
) -> None:
    _seed_clean_rsi_stores(tmp_path)
    nested_dir = tmp_path / ".ops/tablets/empty_subdir"
    nested_dir.mkdir(parents=True, exist_ok=True)
    duplicate_file = tmp_path / ".ops/scars.json"

    paths = discover_rsi_artifact_paths(
        tmp_path,
        extra_paths=[nested_dir, duplicate_file, duplicate_file],
    )

    resolved = [p.resolve() for p, _kind in paths]
    assert all(p.is_file() for p, _kind in paths)
    assert nested_dir.resolve() not in resolved
    assert len(resolved) == len(set(resolved))


def test_operational_memory_stores_discovered_and_fail_closed(tmp_path: Path) -> None:
    fingerprints = build_holdout_fingerprints(holdout_seal=HOLDOUT_V2_SEAL_SHA256)
    fp = fingerprints[0]

    cases = [
        (
            ".ops/pheromones/lane.pheromones.json",
            "pheromones",
            "task_id_hash",
            json.dumps({"trails": [{"ref": fp.task_id_sha256}]}),
        ),
        (
            ".ops/rsi/compiled_arrival_tablets.json",
            "rsi",
            "prompt_hash",
            json.dumps({"tablets": [{"prompt_sha256": fp.prompt_sha256}]}),
        ),
        (
            ".ops/causal_memory.jsonl",
            "causal_memory",
            "task_id_exact",
            json.dumps({"note": f"recalled {fp.task_id}"}) + "\n",
        ),
        (
            ".ops/graveyard_scars_index.json",
            "graveyard",
            "prompt_hash",
            json.dumps({"entries": [{"digest": fp.prompt_sha256}]}),
        ),
    ]

    for idx, (rel_path, expected_store, expected_match, content) in enumerate(cases):
        repo_dir = tmp_path / f"ops_store_{idx}"
        _seed_clean_rsi_stores(repo_dir)
        target = repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

        discovered = {
            (p.resolve(), kind) for p, kind in discover_rsi_artifact_paths(repo_dir)
        }
        assert (target.resolve(), expected_store) in discovered, (
            f"Expected ({target.resolve()}, {expected_store!r}) in default discovery"
        )

        with pytest.raises(HoldoutContaminationError) as exc_info:
            scan_for_holdout_contamination(
                repo_dir,
                holdout_seal=HOLDOUT_V2_SEAL_SHA256,
            )

        report = exc_info.value.report
        assert report.status == STATUS_CONTAMINATED
        assert verify_contamination_report_seal(report) is True
        matching = [
            f
            for f in report.findings
            if Path(f.artifact_path).resolve() == target.resolve()
            and f.store_kind == expected_store
            and f.match_type == expected_match
            and f.cluster_id == fp.cluster_id
        ]
        assert matching, (
            f"Expected finding for {rel_path!r} ({expected_store!r}, "
            f"{expected_match!r}) in {report.findings!r}"
        )


def test_wrapped_prompt_in_json_and_jsonl_files_detected(tmp_path: Path) -> None:
    fingerprints = build_holdout_fingerprints(holdout_seal=HOLDOUT_V2_SEAL_SHA256)
    holdout_view = final_holdout_v2(HOLDOUT_V2_SEAL_SHA256)
    fp = fingerprints[0]
    cluster = holdout_view.get(fp.cluster_id)

    wrapped_full = _wrap_every_four_words(cluster.task_prompt)
    wrapped_snippet = _wrap_every_four_words(
        _extract_prompt_snippet_without_id(cluster)
    )
    assert "\n" in wrapped_full
    assert "\n" in wrapped_snippet

    cases = [
        (
            "json_full_prompt",
            ".ops/rsi/compiled_arrival_tablets.json",
            "prompt_hash",
            json.dumps({"tablets": [{"prompt": wrapped_full}]}),
        ),
        (
            "json_snippet",
            ".ops/rsi/compiled_arrival_tablets.json",
            "prompt_ngram_match",
            json.dumps({"tablets": [{"instruction": wrapped_snippet}]}),
        ),
        (
            "jsonl_full_prompt",
            ".ops/causal_memory.jsonl",
            "prompt_hash",
            "\n".join(
                [
                    json.dumps({"lesson": "benign entry"}),
                    json.dumps({"prompt": wrapped_full}),
                ]
            )
            + "\n",
        ),
        (
            "jsonl_snippet",
            ".ops/causal_memory.jsonl",
            "prompt_ngram_match",
            "\n".join(
                [
                    json.dumps({"lesson": "benign entry"}),
                    json.dumps({"snippet": wrapped_snippet}),
                ]
            )
            + "\n",
        ),
    ]

    for label, rel_path, expected_match, content in cases:
        repo_dir = tmp_path / label
        _seed_clean_rsi_stores(repo_dir)
        target = repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

        with pytest.raises(HoldoutContaminationError) as exc_info:
            scan_for_holdout_contamination(
                repo_dir,
                holdout_seal=HOLDOUT_V2_SEAL_SHA256,
                fail_closed=True,
            )

        report = exc_info.value.report
        assert report.status == STATUS_CONTAMINATED
        assert verify_contamination_report_seal(report) is True
        matching = [
            f
            for f in report.findings
            if Path(f.artifact_path).resolve() == target.resolve()
            and f.match_type == expected_match
            and f.cluster_id == fp.cluster_id
        ]
        assert matching, (
            f"[{label}] Expected match_type={expected_match!r} for "
            f"{fp.cluster_id!r} in {report.findings!r}"
        )


def test_wrapped_prompt_in_memory_payloads_detected() -> None:
    fingerprints = build_holdout_fingerprints(holdout_seal=HOLDOUT_V2_SEAL_SHA256)
    holdout_view = final_holdout_v2(HOLDOUT_V2_SEAL_SHA256)
    fp = fingerprints[0]
    cluster = holdout_view.get(fp.cluster_id)

    wrapped_full = _wrap_every_four_words(cluster.task_prompt)
    wrapped_snippet = _wrap_every_four_words(
        _extract_prompt_snippet_without_id(cluster)
    )
    assert "\n" in wrapped_full
    assert "\n" in wrapped_snippet

    cases = [
        (
            "json_str_full",
            json.dumps({"tablet": {"body": wrapped_full}}),
            "prompt_hash",
        ),
        (
            "json_str_snippet",
            json.dumps({"tablet": {"snippet": wrapped_snippet}}),
            "prompt_ngram_match",
        ),
        (
            "jsonl_str_full",
            "\n".join(
                [
                    json.dumps({"ok": "benign memory line"}),
                    json.dumps({"body": wrapped_full}),
                ]
            ),
            "prompt_hash",
        ),
        (
            "jsonl_str_snippet",
            "\n".join(
                [
                    json.dumps({"ok": "benign memory line"}),
                    json.dumps({"snippet": wrapped_snippet}),
                ]
            ),
            "prompt_ngram_match",
        ),
        (
            "nested_dict_full",
            {"outer": [{"inner": {"prompt": wrapped_full}}]},
            "prompt_hash",
        ),
        (
            "nested_dict_snippet",
            {"outer": [{"inner": {"snippet": wrapped_snippet}}]},
            "prompt_ngram_match",
        ),
    ]

    for label, payload, expected_match in cases:
        with pytest.raises(HoldoutContaminationError) as exc_info:
            scan_payload_for_contamination(
                payload,
                fingerprints,
                store_kind="memory_write",
                source_label=label,
                holdout_seal_sha256=HOLDOUT_V2_SEAL_SHA256,
                fail_closed=True,
            )

        raised_report = exc_info.value.report
        assert raised_report.status == STATUS_CONTAMINATED
        assert verify_contamination_report_seal(raised_report) is True
        assert any(
            f.match_type == expected_match and f.cluster_id == fp.cluster_id
            for f in raised_report.findings
        ), f"[{label}] Expected {expected_match!r} in {raised_report.findings!r}"

        report = scan_payload_for_contamination(
            payload,
            fingerprints,
            store_kind="memory_write",
            source_label=label,
            holdout_seal_sha256=HOLDOUT_V2_SEAL_SHA256,
            fail_closed=False,
        )
        assert report.status == STATUS_CONTAMINATED
        assert verify_contamination_report_seal(report) is True
        assert any(
            f.match_type == expected_match and f.cluster_id == fp.cluster_id
            for f in report.findings
        )


def test_canonical_uppercase_task_id_hash_is_detected() -> None:
    import hashlib

    fingerprints = build_holdout_fingerprints(holdout_seal=HOLDOUT_V2_SEAL_SHA256)
    fp = fingerprints[0]
    canonical_upper_hash = hashlib.sha256(fp.task_id.upper().encode("utf-8")).hexdigest()

    report = scan_payload_for_contamination(
        {"digest": canonical_upper_hash},
        fingerprints,
        store_kind="memory_write",
        source_label="uppercase_hash",
        holdout_seal_sha256=HOLDOUT_V2_SEAL_SHA256,
        fail_closed=False,
    )
    assert report.status == STATUS_CONTAMINATED
    assert any(
        f.match_type == "task_id_hash" and f.cluster_id == fp.cluster_id
        for f in report.findings
    )


def test_linked_worktree_detects_inherited_parent_ops_contamination(tmp_path: Path) -> None:
    fingerprints = build_holdout_fingerprints(holdout_seal=HOLDOUT_V2_SEAL_SHA256)
    fp = fingerprints[0]

    main_repo = tmp_path / "main_repo"
    common_git = main_repo / ".git"
    wt_gitdir = common_git / "worktrees" / "wt1"
    wt_gitdir.mkdir(parents=True, exist_ok=True)
    (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")

    # Seed contaminated scar in parent/shared .ops/graveyard.jsonl.
    parent_ops = main_repo / ".ops"
    parent_ops.mkdir(parents=True, exist_ok=True)
    (parent_ops / "graveyard.jsonl").write_text(
        json.dumps({"scar_id": "scar-wt", "note": f"leaked {fp.task_id}"}) + "\n",
        encoding="utf-8",
    )

    # Linked worktree has a clean local .ops but points .git -> wt_gitdir.
    wt_dir = tmp_path / "linked_wt"
    wt_dir.mkdir(parents=True, exist_ok=True)
    (wt_dir / ".git").write_text(f"gitdir: {wt_gitdir}\n", encoding="utf-8")
    _seed_clean_rsi_stores(wt_dir)

    with pytest.raises(HoldoutContaminationError) as exc_info:
        scan_for_holdout_contamination(
            wt_dir,
            holdout_seal=HOLDOUT_V2_SEAL_SHA256,
            fail_closed=True,
        )
    assert exc_info.value.report.status == STATUS_CONTAMINATED
    assert any(f.cluster_id == fp.cluster_id for f in exc_info.value.report.findings)
