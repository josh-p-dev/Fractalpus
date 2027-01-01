"""Behavioral tests for [ZM-3] #7820 rollback-safe SHA-256 sealed hot-swap cutover receipts."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.smartscripts.cutover_receipts import (
    compute_bundle_sha256,
    compute_manifest_sha256,
    execute_atomic_cutover,
    load_cutover_receipts,
    persist_cutover_receipt,
    verify_cutover_seal,
)
from fractalpus.smartscripts.graduation_pipeline import (
    LiveTrajectory,
    compute_trajectory_sha256,
    crystallize_live_trajectories,
    normalize_trajectory_steps,
)


def _write_bundle(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
    return root


def test_bundle_sha256_deterministic_and_ignores_transient_cache(tmp_path: Path) -> None:
    bundle_a = _write_bundle(
        tmp_path / "a",
        {"v1.py": "print('hello')\n", "v1.manifest.json": '{"v":1}\n'},
    )
    bundle_b = _write_bundle(
        tmp_path / "b",
        {"v1.manifest.json": '{"v":1}\n', "v1.py": "print('hello')\n"},
    )
    sha_a = compute_bundle_sha256(bundle_a)
    sha_b = compute_bundle_sha256(bundle_b)
    assert len(sha_a) == 64
    assert sha_a == sha_b

    # Bytecode cache and temp files do not alter bundle seal.
    (bundle_a / "__pycache__").mkdir()
    (bundle_a / "__pycache__" / "v1.cpython-312.pyc").write_bytes(b"bytecode")
    (bundle_a / "scratch.tmp").write_text("temp", encoding="utf-8")
    assert compute_bundle_sha256(bundle_a) == sha_a

    # Single-byte content edit changes digest.
    (bundle_b / "v1.py").write_text("print('hell0')\n", encoding="utf-8", newline="\n")
    assert compute_bundle_sha256(bundle_b) != sha_a

    # Canonical manifest digest is key-order invariant.
    assert compute_manifest_sha256({"b": 2, "a": 1}) == compute_manifest_sha256({"a": 1, "b": 2})


def test_cutover_seal_verification_and_persistence(tmp_path: Path) -> None:
    staging = _write_bundle(
        tmp_path / "staging",
        {"v1.py": "VALUE = 1\n", "active.json": '{"active_version":1}\n'},
    )
    target = tmp_path / "store" / "skill-a"
    json_log = tmp_path / "receipts" / "latest.json"
    jsonl_log = tmp_path / "receipts" / "history.jsonl"

    receipt = execute_atomic_cutover(
        "skill-a",
        staging_dir=staging,
        target_dir=target,
        receipt_path=jsonl_log,
        post_swap_check=lambda d: (d / "v1.py").is_file(),
    )
    persist_cutover_receipt(receipt, json_log)

    ok, reason = verify_cutover_seal(receipt, bundle_dir=target)
    assert ok is True, reason

    # Round-trip both JSON and JSONL.
    loaded_json = load_cutover_receipts(json_log)
    loaded_jsonl = load_cutover_receipts(jsonl_log)
    assert len(loaded_json) == 1
    assert len(loaded_jsonl) == 1
    assert verify_cutover_seal(loaded_json[0], bundle_dir=target) == (True, "ok")
    assert verify_cutover_seal(loaded_jsonl[0], bundle_dir=target) == (True, "ok")

    # Tampered receipt field fails seal check.
    tampered = receipt.to_dict()
    tampered["reason"] = "forged"
    ok_t, reason_t = verify_cutover_seal(tampered)
    assert ok_t is False
    assert "seal_mismatch" in reason_t

    # Missing seal fails closed.
    missing = receipt.to_dict()
    missing["seal_sha256"] = ""
    ok_m, reason_m = verify_cutover_seal(missing)
    assert ok_m is False
    assert "missing_seal_sha256" in reason_m

    # Tampered live bundle fails seal check.
    (target / "v1.py").write_text("VALUE = 999\n", encoding="utf-8", newline="\n")
    ok_b, reason_b = verify_cutover_seal(receipt, bundle_dir=target)
    assert ok_b is False
    assert "bundle_sha256_mismatch" in reason_b


def test_clean_cutover_emits_sealed_receipt(tmp_path: Path) -> None:
    prev = _write_bundle(
        tmp_path / "store" / "demo-skill",
        {"v1.py": "print('old')\n", "active.json": '{"active_version":1}\n'},
    )
    prev_sha = compute_bundle_sha256(prev)

    staging = _write_bundle(
        tmp_path / "staging",
        {"v2.py": "print('new')\n", "active.json": '{"active_version":2}\n'},
    )
    new_sha = compute_bundle_sha256(staging)
    receipt_log = tmp_path / "store" / "cutover_receipts.jsonl"

    checked_paths: list[Path] = []

    def _healthy_check(bundle_path: Path) -> tuple[bool, str]:
        checked_paths.append(bundle_path)
        return (bundle_path / "v2.py").is_file(), "smoke passed"

    receipt = execute_atomic_cutover(
        "demo-skill",
        staging_dir=staging,
        target_dir=prev,
        receipt_path=receipt_log,
        post_swap_check=_healthy_check,
        metadata={"release": "v2"},
    )

    assert receipt.status == "cutover_succeeded"
    assert receipt.rolled_back is False
    assert receipt.previous_existed is True
    assert receipt.previous_sha256 == prev_sha
    assert receipt.new_sha256 == new_sha
    assert receipt.post_swap_checked is True
    assert receipt.post_swap_passed is True
    assert checked_paths == [prev]
    assert (prev / "v2.py").read_text(encoding="utf-8") == "print('new')\n"
    assert not (prev / "v1.py").exists()
    assert compute_bundle_sha256(prev) == new_sha
    assert verify_cutover_seal(receipt, bundle_dir=prev) == (True, "ok")


def test_atomic_rollback_on_post_swap_failure_and_exception(tmp_path: Path) -> None:
    target = _write_bundle(
        tmp_path / "store" / "rb-skill",
        {
            "v1.py": "print('stable-v1')\n",
            "sentinel.txt": "must-survive\n",
            "active.json": '{"active_version":1}\n',
        },
    )
    prev_sha = compute_bundle_sha256(target)

    staging = _write_bundle(
        tmp_path / "staging",
        {"v2.py": "print('bad-v2')\n", "active.json": '{"active_version":2}\n'},
    )
    new_sha = compute_bundle_sha256(staging)
    receipt_log = tmp_path / "store" / "cutover_receipts.jsonl"

    # Case 1: callback returns (False, reason)
    rb_receipt = execute_atomic_cutover(
        "rb-skill",
        staging_dir=staging,
        target_dir=target,
        receipt_path=receipt_log,
        post_swap_check=lambda _p: (False, "injected regression"),
    )
    assert rb_receipt.status == "rolled_back"
    assert rb_receipt.rolled_back is True
    assert rb_receipt.post_swap_checked is True
    assert rb_receipt.post_swap_passed is False
    assert rb_receipt.previous_sha256 == prev_sha
    assert rb_receipt.new_sha256 == new_sha
    assert "injected regression" in rb_receipt.reason
    assert compute_bundle_sha256(target) == prev_sha
    assert (target / "sentinel.txt").read_text(encoding="utf-8") == "must-survive\n"
    assert not (target / "v2.py").exists()
    assert verify_cutover_seal(rb_receipt, bundle_dir=target) == (True, "ok")

    # Case 2: callback raises exception
    def _boom(_p: Path) -> bool:
        raise RuntimeError("boom during health check")

    exc_receipt = execute_atomic_cutover(
        "rb-skill",
        staging_dir=staging,
        target_dir=target,
        receipt_path=receipt_log,
        post_swap_check=_boom,
    )
    assert exc_receipt.status == "rolled_back"
    assert exc_receipt.rolled_back is True
    assert "boom during health check" in exc_receipt.reason
    assert compute_bundle_sha256(target) == prev_sha
    assert verify_cutover_seal(exc_receipt, bundle_dir=target) == (True, "ok")

    # Case 3: first-time install rolls back to absent target directory.
    fresh_target = tmp_path / "store" / "fresh-skill"
    fresh_receipt = execute_atomic_cutover(
        "fresh-skill",
        staging_dir=staging,
        target_dir=fresh_target,
        receipt_path=receipt_log,
        post_swap_check=lambda _p: False,
    )
    assert fresh_receipt.status == "rolled_back"
    assert fresh_receipt.rolled_back is True
    assert fresh_receipt.previous_existed is False
    assert not fresh_target.exists()
    assert verify_cutover_seal(fresh_receipt, bundle_dir=fresh_target) == (True, "ok")


def test_graduation_pipeline_cutover_and_rollback_integration(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    cutover_log = tmp_path / "store" / "cutover_receipts.jsonl"

    steps = (
        'python -c "print(1)"',
        'python -c "print(42)"',
    )
    trajectories = [
        LiveTrajectory(trajectory_id="t1", session_id="s1", steps=steps, verified=True, exit_codes=(0, 0)),
        LiveTrajectory(trajectory_id="t2", session_id="s2", steps=steps, verified=True, exit_codes=(0, 0)),
    ]

    # Clean graduation emits a sealed cutover_succeeded receipt.
    report = crystallize_live_trajectories(
        trajectories,
        store_dir=store_dir,
        repo_root=repo_root,
        min_occurrences=2,
        min_steps=2,
        cutover_receipts_path=cutover_log,
        post_swap_check=lambda d: (d / "v1.py").is_file(),
    )
    assert report.graduated_count == 1
    assert report.rejected_count == 0
    grad_receipt = report.receipts[0]
    assert grad_receipt.status == "graduated"
    target_dir = store_dir / grad_receipt.skill_id
    assert target_dir.is_dir()

    cutover_entries = load_cutover_receipts(cutover_log)
    assert len(cutover_entries) == 1
    assert cutover_entries[0].status == "cutover_succeeded"
    assert cutover_entries[0].rolled_back is False
    # health.json is written after cutover, so verify receipt seal cryptographically.
    assert verify_cutover_seal(cutover_entries[0]) == (True, "ok")
    assert json.loads((target_dir / "health.json").read_text(encoding="utf-8"))["state"] == "healthy"

    # Rollback path: replace live bundle with an older/degraded bundle so graduation re-runs cutover.
    rb_store = tmp_path / "rb_store"
    rb_log = rb_store / "cutover_receipts.jsonl"
    norm_steps, _scrub = normalize_trajectory_steps(steps, repo_root=repo_root)
    traj_sha = compute_trajectory_sha256(norm_steps)
    skill_id = f"cryst-{traj_sha[:12]}"
    existing = _write_bundle(
        rb_store / skill_id,
        {
            "active.json": json.dumps({"skill_id": skill_id, "active_version": 1}),
            "health.json": json.dumps({"state": "degraded"}),
            "v1.py": "# previous-bundle-bytes\n",
            "sentinel.txt": "keep-me\n",
        },
    )
    prev_sha = compute_bundle_sha256(existing)

    rb_report = crystallize_live_trajectories(
        trajectories,
        store_dir=rb_store,
        repo_root=repo_root,
        min_occurrences=2,
        min_steps=2,
        cutover_receipts_path=rb_log,
        post_swap_check=lambda _d: (False, "post-swap regression in pipeline"),
    )
    assert rb_report.graduated_count == 0
    assert rb_report.rejected_count == 1
    assert rb_report.receipts[0].status == "rolled_back"
    assert "post-swap regression in pipeline" in rb_report.receipts[0].reason
    assert compute_bundle_sha256(existing) == prev_sha
    assert (existing / "sentinel.txt").read_text(encoding="utf-8") == "keep-me\n"

    rb_entries = load_cutover_receipts(rb_log)
    assert len(rb_entries) == 1
    assert rb_entries[0].status == "rolled_back"
    assert rb_entries[0].rolled_back is True
    assert rb_entries[0].previous_sha256 == prev_sha
    assert verify_cutover_seal(rb_entries[0], bundle_dir=existing) == (True, "ok")
