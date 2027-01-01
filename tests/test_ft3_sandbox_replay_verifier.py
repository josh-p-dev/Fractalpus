"""Real temp-dir filesystem tests for FT-3 sandbox replay verifier."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fractalpus.smartscripts import fleet_dispatch_cell
from fractalpus.smartscripts.sandbox_replay_verifier import (
    REASON_DETERMINISTIC,
    REASON_NON_DETERMINISTIC,
    REPLAY_RECEIPT_SCHEMA_VERSION,
    ArtifactDigestEntry,
    SandboxRunResult,
    compute_combined_replay_sha384,
    hash_artifact_tree,
    normalize_line_endings_bytes,
    normalize_line_endings_text,
    verify_sandbox_replay,
    write_replay_verdict_receipt,
)

_SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")


def _assert_sha384_hex(value: str) -> None:
    assert isinstance(value, str)
    assert _SHA384_HEX_RE.match(value), f"Expected 96-char lowercase hex SHA-384, got {value!r}"


def _write_artifacts(target_dir: Path, files: dict[str, bytes]) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    for rel_path, content in files.items():
        full_path = target_dir / rel_path
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_bytes(content)
    return target_dir


def test_normalize_line_endings_text_and_bytes() -> None:
    assert normalize_line_endings_text("a\r\nb\rc\nd\n") == "a\nb\nc\nd\n"
    assert normalize_line_endings_text("line1\r\n\r\nline2\r") == "line1\n\nline2\n"
    assert normalize_line_endings_text("already\nnormalized") == "already\nnormalized"

    assert normalize_line_endings_bytes(b"a\r\nb\rc\nd\n") == b"a\nb\nc\nd\n"
    assert normalize_line_endings_bytes(b"line1\r\n\r\nline2\r") == b"line1\n\nline2\n"
    assert normalize_line_endings_bytes(b"already\nnormalized") == b"already\nnormalized"


def test_hash_artifact_tree_and_combined_sha384(tmp_path: Path) -> None:
    lf_dir = _write_artifacts(
        tmp_path / "lf",
        {
            "nested/report.txt": b"alpha\nbeta\n",
            "summary.json": b'{"ok": true}\n',
        },
    )
    crlf_dir = _write_artifacts(
        tmp_path / "crlf",
        {
            "nested/report.txt": b"alpha\r\nbeta\r\n",
            "summary.json": b'{"ok": true}\r\n',
        },
    )

    lf_digest, lf_entries = hash_artifact_tree(lf_dir, normalize_line_endings=True)
    crlf_digest, crlf_entries = hash_artifact_tree(crlf_dir, normalize_line_endings=True)

    _assert_sha384_hex(lf_digest)
    _assert_sha384_hex(crlf_digest)
    assert lf_digest == crlf_digest
    assert lf_entries == crlf_entries
    assert all(isinstance(entry, ArtifactDigestEntry) for entry in lf_entries)
    assert [entry.rel_posix_path for entry in lf_entries] == [
        "nested/report.txt",
        "summary.json",
    ]
    for entry in lf_entries:
        _assert_sha384_hex(entry.sha384)
        assert entry.size_bytes > 0

    raw_lf_digest, _ = hash_artifact_tree(lf_dir, normalize_line_endings=False)
    raw_crlf_digest, _ = hash_artifact_tree(crlf_dir, normalize_line_endings=False)
    _assert_sha384_hex(raw_lf_digest)
    _assert_sha384_hex(raw_crlf_digest)
    assert raw_lf_digest != raw_crlf_digest

    combined_a = compute_combined_replay_sha384(
        exit_code=0,
        stdout_sha384=lf_digest,
        artifact_tree_sha384=lf_digest,
    )
    combined_b = compute_combined_replay_sha384(
        exit_code=0,
        stdout_sha384=crlf_digest,
        artifact_tree_sha384=crlf_digest,
    )
    _assert_sha384_hex(combined_a)
    assert combined_a == combined_b

    combined_diff = compute_combined_replay_sha384(
        exit_code=1,
        stdout_sha384=lf_digest,
        artifact_tree_sha384=lf_digest,
    )
    _assert_sha384_hex(combined_diff)
    assert combined_diff != combined_a


def test_deterministic_replay_across_crlf_and_lf_profiles(tmp_path: Path) -> None:
    def _runner(sandbox_dir: Path, profile: dict[str, object]) -> SandboxRunResult:
        newline = str(profile.get("line_ending", "\n"))
        art_dir = _write_artifacts(
            sandbox_dir / "artifacts",
            {
                "output.txt": f"row1{newline}row2{newline}".encode(),
                "sub/meta.json": f'{{"status": "ok"}}{newline}'.encode(),
            },
        )
        return SandboxRunResult(
            exit_code=0,
            stdout=f"line-one{newline}line-two{newline}",
            artifacts_dir=art_dir,
        )

    receipt = verify_sandbox_replay(
        "demo-skill",
        _runner,
        baseline_profile={"name": "posix_lf", "line_ending": "\n"},
        replay_profile={"name": "win_crlf", "line_ending": "\r\n"},
        normalize_line_endings=True,
        work_root=tmp_path,
    )

    assert receipt.deterministic is True
    assert receipt.reason_code == REASON_DETERMINISTIC
    assert receipt.drift_details == ()
    assert receipt.schema_version == REPLAY_RECEIPT_SCHEMA_VERSION
    assert receipt.skill_id == "demo-skill"

    _assert_sha384_hex(receipt.baseline.stdout_sha384)
    _assert_sha384_hex(receipt.baseline.artifact_tree_sha384)
    _assert_sha384_hex(receipt.baseline.combined_sha384)
    _assert_sha384_hex(receipt.replay.stdout_sha384)
    _assert_sha384_hex(receipt.replay.artifact_tree_sha384)
    _assert_sha384_hex(receipt.replay.combined_sha384)

    assert receipt.baseline.stdout_sha384 == receipt.replay.stdout_sha384
    assert receipt.baseline.artifact_tree_sha384 == receipt.replay.artifact_tree_sha384
    assert receipt.baseline.combined_sha384 == receipt.replay.combined_sha384


def test_raw_mode_fails_closed_on_crlf_vs_lf(tmp_path: Path) -> None:
    def _runner(sandbox_dir: Path, profile: dict[str, object]) -> SandboxRunResult:
        newline = str(profile.get("line_ending", "\n"))
        art_dir = _write_artifacts(
            sandbox_dir / "artifacts",
            {"output.txt": f"row1{newline}row2{newline}".encode()},
        )
        return SandboxRunResult(
            exit_code=0,
            stdout=f"hello{newline}world{newline}",
            artifacts_dir=art_dir,
        )

    receipt = verify_sandbox_replay(
        "raw-mode-skill",
        _runner,
        baseline_profile={"name": "posix_lf", "line_ending": "\n"},
        replay_profile={"name": "win_crlf", "line_ending": "\r\n"},
        normalize_line_endings=False,
        work_root=tmp_path,
    )

    assert receipt.deterministic is False
    assert receipt.reason_code == REASON_NON_DETERMINISTIC
    assert len(receipt.drift_details) > 0


def test_adversarial_one_byte_stdout_drift(tmp_path: Path) -> None:
    calls = 0

    def _runner(sandbox_dir: Path, profile: dict[str, object]) -> SandboxRunResult:
        nonlocal calls
        calls += 1
        art_dir = _write_artifacts(sandbox_dir / "artifacts", {"data.txt": b"same\n"})
        stdout = "deterministic-output-A\n" if calls == 1 else "deterministic-output-B\n"
        return SandboxRunResult(exit_code=0, stdout=stdout, artifacts_dir=art_dir)

    receipt = verify_sandbox_replay("stdout-drift", _runner, work_root=tmp_path)

    assert receipt.deterministic is False
    assert receipt.reason_code == REASON_NON_DETERMINISTIC
    assert any("stdout" in detail.lower() for detail in receipt.drift_details)


def test_adversarial_one_byte_artifact_content_drift(tmp_path: Path) -> None:
    calls = 0

    def _runner(sandbox_dir: Path, profile: dict[str, object]) -> SandboxRunResult:
        nonlocal calls
        calls += 1
        content = b"payload-1\n" if calls == 1 else b"payload-2\n"
        art_dir = _write_artifacts(sandbox_dir / "artifacts", {"nested/payload.txt": content})
        return SandboxRunResult(exit_code=0, stdout="ok\n", artifacts_dir=art_dir)

    receipt = verify_sandbox_replay("artifact-drift", _runner, work_root=tmp_path)

    assert receipt.deterministic is False
    assert receipt.reason_code == REASON_NON_DETERMINISTIC
    assert any("nested/payload.txt" in detail for detail in receipt.drift_details)


def test_adversarial_extra_artifact_in_replay(tmp_path: Path) -> None:
    calls = 0

    def _runner(sandbox_dir: Path, profile: dict[str, object]) -> SandboxRunResult:
        nonlocal calls
        calls += 1
        files = {"base.txt": b"content\n"}
        if calls == 2:
            files["sneaky.tmp"] = b"extra\n"
        art_dir = _write_artifacts(sandbox_dir / "artifacts", files)
        return SandboxRunResult(exit_code=0, stdout="ok\n", artifacts_dir=art_dir)

    receipt = verify_sandbox_replay("extra-artifact-skill", _runner, work_root=tmp_path)

    assert receipt.deterministic is False
    assert receipt.reason_code == REASON_NON_DETERMINISTIC
    assert any("extra_artifact" in detail for detail in receipt.drift_details)


def test_adversarial_missing_artifact_in_replay(tmp_path: Path) -> None:
    calls = 0

    def _runner(sandbox_dir: Path, profile: dict[str, object]) -> SandboxRunResult:
        nonlocal calls
        calls += 1
        files = {"base.txt": b"content\n"}
        if calls == 1:
            files["required.txt"] = b"needed\n"
        art_dir = _write_artifacts(sandbox_dir / "artifacts", files)
        return SandboxRunResult(exit_code=0, stdout="ok\n", artifacts_dir=art_dir)

    receipt = verify_sandbox_replay("missing-artifact-skill", _runner, work_root=tmp_path)

    assert receipt.deterministic is False
    assert receipt.reason_code == REASON_NON_DETERMINISTIC
    assert any("missing_artifact" in detail for detail in receipt.drift_details)


def test_exit_code_mismatch_fails_closed(tmp_path: Path) -> None:
    calls = 0

    def _runner(sandbox_dir: Path, profile: dict[str, object]) -> SandboxRunResult:
        nonlocal calls
        calls += 1
        art_dir = _write_artifacts(sandbox_dir / "artifacts", {"base.txt": b"content\n"})
        code = 0 if calls == 1 else 2
        return SandboxRunResult(exit_code=code, stdout="ok\n", artifacts_dir=art_dir)

    receipt = verify_sandbox_replay("exit-mismatch-skill", _runner, work_root=tmp_path)

    assert receipt.deterministic is False
    assert receipt.reason_code == REASON_NON_DETERMINISTIC
    assert any("exit_code_mismatch" in detail for detail in receipt.drift_details)


def test_write_replay_verdict_receipt_utf8_no_bom_roundtrip(tmp_path: Path) -> None:
    def _runner(sandbox_dir: Path, profile: dict[str, object]) -> SandboxRunResult:
        art_dir = _write_artifacts(sandbox_dir / "artifacts", {"out.txt": b"hello\n"})
        return SandboxRunResult(exit_code=0, stdout="done\n", artifacts_dir=art_dir)

    receipt = verify_sandbox_replay("receipt-skill", _runner, work_root=tmp_path)
    out_path = tmp_path / "receipts" / "verdict.json"
    written_path = write_replay_verdict_receipt(receipt, out_path)

    assert written_path == out_path
    raw_bytes = out_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")

    payload = json.loads(raw_bytes.decode("utf-8"))
    assert payload["schema_version"] == REPLAY_RECEIPT_SCHEMA_VERSION
    assert payload["skill_id"] == "receipt-skill"
    assert payload["deterministic"] is True
    assert payload["reason_code"] == REASON_DETERMINISTIC
    assert payload["drift_details"] == []
    _assert_sha384_hex(payload["baseline"]["combined_sha384"])
    _assert_sha384_hex(payload["replay"]["combined_sha384"])
    assert payload["baseline"]["combined_sha384"] == payload["replay"]["combined_sha384"]


def test_fleet_dispatch_cell_verify_fleet_script_replay_wiring(tmp_path: Path) -> None:
    def _deterministic_runner(sandbox_dir: Path, profile: dict[str, object]) -> SandboxRunResult:
        newline = str(profile.get("line_ending", "\n"))
        art_dir = _write_artifacts(
            sandbox_dir / "artifacts",
            {"result.txt": f"ok{newline}".encode()},
        )
        return SandboxRunResult(exit_code=0, stdout=f"run{newline}", artifacts_dir=art_dir)

    ok_receipt = fleet_dispatch_cell.verify_fleet_script_replay(
        "fleet-demo-ok",
        _deterministic_runner,
        baseline_profile={"name": "lf", "line_ending": "\n"},
        replay_profile={"name": "crlf", "line_ending": "\r\n"},
        normalize_line_endings=True,
        work_root=tmp_path / "ok",
    )
    assert ok_receipt.deterministic is True
    assert ok_receipt.reason_code == REASON_DETERMINISTIC
    assert ok_receipt.drift_details == ()

    calls = 0

    def _drifted_runner(sandbox_dir: Path, profile: dict[str, object]) -> SandboxRunResult:
        nonlocal calls
        calls += 1
        art_dir = _write_artifacts(
            sandbox_dir / "artifacts",
            {"result.txt": b"v1\n" if calls == 1 else b"v2\n"},
        )
        return SandboxRunResult(exit_code=0, stdout="run\n", artifacts_dir=art_dir)

    drift_receipt = fleet_dispatch_cell.verify_fleet_script_replay(
        "fleet-demo-drift",
        _drifted_runner,
        work_root=tmp_path / "drift",
    )
    assert drift_receipt.deterministic is False
    assert drift_receipt.reason_code == REASON_NON_DETERMINISTIC
    assert any("result.txt" in detail for detail in drift_receipt.drift_details)
