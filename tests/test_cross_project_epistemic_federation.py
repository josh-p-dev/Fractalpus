"""End-to-end tests for Cross-Project Epistemic Memory Federation (Issue #4493).

Covers the Bucket-A airlock:
1. Two-repo E2E roundtrip across scar, lesson, tablet, and smartscript.
2. Publish-side Bucket-A sanitizer gate across all leak categories.
3. Defense-in-depth pull-side Bucket-A sanitizer gate.
4. Content-hash integrity check on pull.
5. Fail-closed airgap_mode across all 4 configuration sources.
6. Fail-closed opt-in consent requirement.
7. TTL / expiry exclusion and hub status pruning.
8. Real CLI E2E subprocess invocation (including --airgap exit code 2).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.federation_v2 import (
    AIRGAP_ENV,
    HUB_DIR_ENV,
    AirgapBlockedError,
    BucketAViolationError,
    ConsentRequiredError,
    compute_content_hash,
    hub_status,
    opt_in_federation,
    publish_item,
    pull_items,
    query_local_memory,
)

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    repo_a = tmp_path / "alpha_proj_991"
    repo_b = tmp_path / "beta_proj_992"
    hub_dir = tmp_path / "fed_hub_zone"
    repo_a.mkdir(parents=True, exist_ok=True)
    repo_b.mkdir(parents=True, exist_ok=True)
    return repo_a, repo_b, hub_dir


def _clean_item(
    kind: str = "lesson",
    title: str = "Prefer atomic temp-file writes",
    payload: dict[str, Any] | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "title": title,
        "payload": payload
        if payload is not None
        else {
            "summary": "Write to a sibling temp file and replace atomically to avoid torn JSON.",
            "pattern": "atomic_replace",
        },
        "verified_receipt": {
            "receipt_id": f"rcpt-verify-{kind}-001",
            "verified": True,
            "check": "unit_tests_passed",
        },
        "tags": tags if tags is not None else [kind, "reliability"],
    }


def _secret_cases() -> list[tuple[str, str]]:
    """Build synthetic leak payloads dynamically so secret scanners never flag this file."""
    return [
        ("win_users_path", "C:\\" + "Users\\alice\\proj"),
        ("win_drive_path", "D:\\" + "secret\\file.py"),
        ("posix_users_path", "/" + "Users/alice/proj"),
        ("posix_home_path", "/" + "home/bob/work"),
        ("posix_mnt_path", "/" + "mnt/data/private"),
        ("unc_path", "\\\\" + "corp-server\\share\\doc"),
        ("tok_sk", "sk" + "-" + "proj" + "TEST" + "1234567890abcdef123456"),
        ("tok_ghp", "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"),
        ("tok_gh_pat", "github" + "_pat_" + "11ABCDEFG0123456789_abcdefghijklmnop"),
        ("tok_akia", "AK" + "IA" + "IOSFODNN7EXAMPLE"),
        ("tok_aiza", "AI" + "za" + "Sy" + "DummyKeyValue1234567890abcdefGHIJKL"),
        ("tok_xoxb", "xo" + "xb-" + "123456789012-123456789012-ABCDEFGHIJKLMNOP"),
        ("tok_bearer", "Bea" + "rer " + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.test.sig"),
        ("tok_pem", "-----BEGIN " + "RSA PRIVATE KEY-----"),
        ("assign_api_key", "api_" + "key=" + "super_secret_val_9988"),
        ("assign_password", "pass" + "word=" + "hunter2_test_value"),
        ("pii_email", "alice.dev" + "@" + "example-corp.org"),
        ("pii_ssn", "123" + "-" + "45" + "-" + "6789"),
        ("pii_phone", "+1-" + "555" + "-" + "234" + "-" + "5678"),
    ]


def _read_hub_item_files(hub_dir: Path) -> list[Path]:
    items_dir = hub_dir / "items"
    if not items_dir.exists():
        return []
    return sorted(items_dir.glob("*.json"))


# ---------------------------------------------------------------------------
# 1. Two-repo E2E roundtrip
# ---------------------------------------------------------------------------


def test_two_repo_e2e_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(AIRGAP_ENV, raising=False)
    repo_a, repo_b, hub_dir = _make_workspace(tmp_path)

    opt_in_federation(repo_a, enabled=True)
    opt_in_federation(repo_b, enabled=True)

    items = [
        _clean_item(
            kind="scar",
            title="Guard against torn JSON writes under crash",
            payload={"symptom": "partial JSON parse failure", "fix": "temp file + fsync + replace"},
            tags=["scar", "io"],
        ),
        _clean_item(
            kind="lesson",
            title="Sort canonical JSON keys before hashing",
            payload={"summary": "Canonical serialization ensures cross-platform sha256 stability."},
            tags=["lesson", "hashing"],
        ),
        _clean_item(
            kind="tablet",
            title="Epistemic airlock invariant tablet",
            payload={"rule": "All federated payloads pass sanitizer before hub persistence."},
            tags=["tablet", "security"],
        ),
        _clean_item(
            kind="smartscript",
            title="Idempotent retry helper pattern",
            payload={"steps": ["compute backoff", "cap attempts", "log structured outcome"]},
            tags=["smartscript", "resilience"],
        ),
    ]

    receipts = []
    for item in items:
        rcpt = publish_item(repo_a, item, hub_dir=hub_dir)
        receipts.append(rcpt)
        assert rcpt.ok is True
        assert HEX64_RE.match(rcpt.content_hash), f"Invalid content_hash: {rcpt.content_hash}"
        assert HEX64_RE.match(rcpt.source_repo_hash), f"Invalid source_repo_hash: {rcpt.source_repo_hash}"
        assert rcpt.kind == item["kind"]

    # Ensure raw repo_a path and basename never appear anywhere in the hub files.
    hub_files = [p for p in hub_dir.rglob("*") if p.is_file()]
    assert len(hub_files) >= 4
    raw_repo_path = str(repo_a)
    raw_repo_name = repo_a.name
    for fpath in hub_files:
        text = fpath.read_text(encoding="utf-8")
        assert raw_repo_path not in text, f"Raw repo path leaked in {fpath}"
        assert raw_repo_name not in text, f"Raw repo name leaked in {fpath}"

    # First pull into repo_b imports all 4 items.
    pull_1 = pull_items(repo_b, hub_dir=hub_dir)
    assert pull_1.ok is True
    assert len(pull_1.imported) == 4
    assert len(pull_1.skipped_duplicate) == 0
    assert len(pull_1.rejected_violations) == 0
    assert len(pull_1.rejected_integrity) == 0

    # Local memory query in repo_b surfaces the imported scar and lesson cleanly.
    scar_hits = query_local_memory(repo_b, "torn JSON", kind="scar")
    assert len(scar_hits) == 1
    assert "torn JSON" in scar_hits[0]["title"]

    lesson_hits = query_local_memory(repo_b, "canonical JSON", kind="lesson")
    assert len(lesson_hits) == 1
    assert "canonical JSON" in lesson_hits[0]["title"]

    # Pulling a second time skips all 4 duplicates cleanly.
    pull_2 = pull_items(repo_b, hub_dir=hub_dir)
    assert pull_2.ok is True
    assert len(pull_2.imported) == 0
    assert len(pull_2.skipped_duplicate) == 4


# ---------------------------------------------------------------------------
# 2. Bucket-A publish-side sanitizer gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("case_name", "leak_value"), _secret_cases())
def test_publish_sanitizer_blocks_leaks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    leak_value: str,
) -> None:
    monkeypatch.delenv(AIRGAP_ENV, raising=False)
    repo_a, _repo_b, hub_dir = _make_workspace(tmp_path)
    opt_in_federation(repo_a, enabled=True)

    dirty_item = _clean_item(
        kind="lesson",
        title=f"Leak test {case_name}",
        payload={"note": f"Accidentally captured {leak_value} in summary"},
    )

    with pytest.raises(BucketAViolationError) as exc_info:
        publish_item(repo_a, dirty_item, hub_dir=hub_dir)

    err = exc_info.value
    assert len(err.violations) >= 1, f"Expected violations for {case_name}"
    assert leak_value not in str(err), f"Raw leak value appeared in exception message for {case_name}"
    assert not hub_dir.exists() or len(list(hub_dir.rglob("*"))) == 0


@pytest.mark.parametrize(
    "identifier",
    [
        "acme-private-billing",
        "org-secret-9482",
        "internal-db-node.local",
    ],
)
def test_publish_sanitizer_blocks_explicit_forbidden_identifiers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    identifier: str,
) -> None:
    monkeypatch.delenv(AIRGAP_ENV, raising=False)
    repo_a, _repo_b, hub_dir = _make_workspace(tmp_path)
    opt_in_federation(repo_a, enabled=True)

    dirty_item = _clean_item(
        kind="scar",
        title="Deployment rollback note",
        payload={"context": f"Observed while migrating {identifier} service"},
    )

    with pytest.raises(BucketAViolationError) as exc_info:
        publish_item(repo_a, dirty_item, hub_dir=hub_dir, forbidden_identifiers=[identifier])

    err = exc_info.value
    assert len(err.violations) >= 1
    assert identifier not in str(err)
    assert not hub_dir.exists() or len(list(hub_dir.rglob("*"))) == 0


def test_publish_sanitizer_blocks_auto_detected_repo_basename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(AIRGAP_ENV, raising=False)
    repo_a, _repo_b, hub_dir = _make_workspace(tmp_path)
    opt_in_federation(repo_a, enabled=True)

    dirty_item = _clean_item(
        kind="lesson",
        title="Note mentioning source repo",
        payload={"detail": f"First discovered inside {repo_a.name} during refactor."},
    )

    with pytest.raises(BucketAViolationError) as exc_info:
        publish_item(repo_a, dirty_item, hub_dir=hub_dir)

    err = exc_info.value
    assert len(err.violations) >= 1
    assert repo_a.name not in str(err)
    assert not hub_dir.exists() or len(list(hub_dir.rglob("*"))) == 0


# ---------------------------------------------------------------------------
# 3. Defense-in-depth pull-side Bucket-A gate
# ---------------------------------------------------------------------------


def test_pull_defense_in_depth_rejects_tampered_secret_with_valid_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(AIRGAP_ENV, raising=False)
    repo_a, repo_b, hub_dir = _make_workspace(tmp_path)
    opt_in_federation(repo_a, enabled=True)
    opt_in_federation(repo_b, enabled=True)

    rcpt = publish_item(repo_a, _clean_item(kind="lesson", title="Safe lesson"), hub_dir=hub_dir)
    old_path = hub_dir / "items" / f"{rcpt.content_hash}.json"
    data = json.loads(old_path.read_text(encoding="utf-8"))

    # Inject a secret and email and recompute content_hash so ONLY the pull sanitizer can catch it.
    injected_token = "sk" + "-tampered" + "SECRET" + "0123456789abcdef"
    data["payload"]["note"] = f"leaked {injected_token} contact bob.leak@example-corp.org"
    unsigned = {k: v for k, v in data.items() if k != "content_hash"}
    new_hash = compute_content_hash(unsigned)
    data["content_hash"] = new_hash

    new_path = hub_dir / "items" / f"{new_hash}.json"
    old_path.unlink()
    new_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    report = pull_items(repo_b, hub_dir=hub_dir)
    assert len(report.imported) == 0
    assert len(report.rejected_violations) == 1
    assert len(report.rejected_integrity) == 0
    assert query_local_memory(repo_b, "Safe lesson") == []


# ---------------------------------------------------------------------------
# 4. Content-hash integrity check on pull
# ---------------------------------------------------------------------------


def test_pull_rejects_tampered_payload_without_hash_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(AIRGAP_ENV, raising=False)
    repo_a, repo_b, hub_dir = _make_workspace(tmp_path)
    opt_in_federation(repo_a, enabled=True)
    opt_in_federation(repo_b, enabled=True)

    rcpt = publish_item(repo_a, _clean_item(kind="tablet", title="Integrity tablet"), hub_dir=hub_dir)
    item_path = hub_dir / "items" / f"{rcpt.content_hash}.json"
    data = json.loads(item_path.read_text(encoding="utf-8"))
    data["title"] = "Tampered integrity tablet"
    item_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    report = pull_items(repo_b, hub_dir=hub_dir)
    assert len(report.imported) == 0
    assert len(report.rejected_integrity) == 1
    assert query_local_memory(repo_b, "Integrity tablet") == []


# ---------------------------------------------------------------------------
# 5. Fail-closed airgap_mode: true (all 4 sources)
# ---------------------------------------------------------------------------


def test_airgap_cli_flag_blocks_without_creating_hub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(AIRGAP_ENV, raising=False)
    repo_a, _repo_b, hub_dir = _make_workspace(tmp_path)
    opt_in_federation(repo_a, enabled=True)

    with pytest.raises(AirgapBlockedError):
        publish_item(repo_a, _clean_item(), hub_dir=hub_dir, airgap=True)
    assert not hub_dir.exists()

    with pytest.raises(AirgapBlockedError):
        pull_items(repo_a, hub_dir=hub_dir, airgap=True)
    assert not hub_dir.exists()


def test_airgap_env_var_blocks_without_creating_hub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_a, _repo_b, hub_dir = _make_workspace(tmp_path)
    opt_in_federation(repo_a, enabled=True)
    monkeypatch.setenv(AIRGAP_ENV, "true")

    with pytest.raises(AirgapBlockedError):
        publish_item(repo_a, _clean_item(), hub_dir=hub_dir)
    assert not hub_dir.exists()

    with pytest.raises(AirgapBlockedError):
        pull_items(repo_a, hub_dir=hub_dir)
    assert not hub_dir.exists()


def test_airgap_repo_config_blocks_without_creating_hub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(AIRGAP_ENV, raising=False)
    repo_a, _repo_b, hub_dir = _make_workspace(tmp_path)
    opt_in_federation(repo_a, enabled=True)
    cfg_path = repo_a / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps({"airgap_mode": True}), encoding="utf-8")

    with pytest.raises(AirgapBlockedError):
        publish_item(repo_a, _clean_item(), hub_dir=hub_dir)
    assert not hub_dir.exists()

    with pytest.raises(AirgapBlockedError):
        pull_items(repo_a, hub_dir=hub_dir)
    assert not hub_dir.exists()


def test_airgap_hub_config_blocks_publish_and_pull(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(AIRGAP_ENV, raising=False)
    repo_a, _repo_b, hub_dir = _make_workspace(tmp_path)
    opt_in_federation(repo_a, enabled=True)
    hub_dir.mkdir(parents=True, exist_ok=True)
    (hub_dir / "config.json").write_text(json.dumps({"airgap_mode": True}), encoding="utf-8")

    with pytest.raises(AirgapBlockedError):
        publish_item(repo_a, _clean_item(), hub_dir=hub_dir)
    assert _read_hub_item_files(hub_dir) == []

    with pytest.raises(AirgapBlockedError):
        pull_items(repo_a, hub_dir=hub_dir)


# ---------------------------------------------------------------------------
# 6. Opt-in consent fail-closed
# ---------------------------------------------------------------------------


def test_unconsented_repo_raises_consent_required(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(AIRGAP_ENV, raising=False)
    repo_a, repo_b, hub_dir = _make_workspace(tmp_path)

    with pytest.raises(ConsentRequiredError):
        publish_item(repo_a, _clean_item(), hub_dir=hub_dir)
    assert not hub_dir.exists()

    with pytest.raises(ConsentRequiredError):
        pull_items(repo_b, hub_dir=hub_dir)


# ---------------------------------------------------------------------------
# 7. TTL / Expiry handling
# ---------------------------------------------------------------------------


def test_ttl_expiry_excluded_and_pruned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(AIRGAP_ENV, raising=False)
    repo_a, repo_b, hub_dir = _make_workspace(tmp_path)
    opt_in_federation(repo_a, enabled=True)
    opt_in_federation(repo_b, enabled=True)

    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    future = now + timedelta(days=2)

    publish_item(
        repo_a,
        _clean_item(kind="lesson", title="Short-lived lesson"),
        hub_dir=hub_dir,
        ttl_days=1,
        now_utc=now,
    )

    pull_report = pull_items(repo_b, hub_dir=hub_dir, now_utc=future)
    assert len(pull_report.imported) == 0
    assert len(pull_report.excluded_expired) == 1
    assert query_local_memory(repo_b, "Short-lived lesson", now_utc=future) == []

    status_before = hub_status(hub_dir=hub_dir, now_utc=future)
    assert status_before.expired_items == 1
    assert status_before.active_items == 0
    assert status_before.pruned_expired == 0

    status_after = hub_status(hub_dir=hub_dir, prune_expired=True, now_utc=future)
    assert status_after.pruned_expired == 1
    assert _read_hub_item_files(hub_dir) == []

    status_final = hub_status(hub_dir=hub_dir, now_utc=future)
    assert status_final.total_items == 0
    assert status_final.expired_items == 0
    assert status_final.active_items == 0


# ---------------------------------------------------------------------------
# 8. Real CLI E2E test
# ---------------------------------------------------------------------------


def _run_cli(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    merged_env.pop(AIRGAP_ENV, None)
    merged_env.pop(HUB_DIR_ENV, None)
    merged_env["PYTHONPATH"] = str(REPO_ROOT)
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        check=False,
        cwd=str(REPO_ROOT),
        env=merged_env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_cli_federate_publish_pull_status_and_airgap(tmp_path: Path) -> None:
    repo_a, repo_b, hub_dir = _make_workspace(tmp_path)
    payload_file = tmp_path / "item.json"
    payload_file.write_text(
        json.dumps(_clean_item(kind="lesson", title="CLI roundtrip lesson")),
        encoding="utf-8",
    )

    # Publish via CLI with --opt-in and --json
    pub_proc = _run_cli(
        [
            "federate",
            "publish",
            "--hub-dir",
            str(hub_dir),
            "--repo",
            str(repo_a),
            "--input",
            str(payload_file),
            "--opt-in",
            "--json",
        ]
    )
    assert pub_proc.returncode == 0, f"stderr={pub_proc.stderr}\nstdout={pub_proc.stdout}"
    pub_data = json.loads(pub_proc.stdout)
    assert pub_data.get("ok") is True
    assert HEX64_RE.match(pub_data["content_hash"])
    assert HEX64_RE.match(pub_data["source_repo_hash"])

    # Pull via CLI into repo_b
    pull_proc = _run_cli(
        [
            "federate",
            "pull",
            "--hub-dir",
            str(hub_dir),
            "--repo",
            str(repo_b),
            "--opt-in",
            "--json",
        ]
    )
    assert pull_proc.returncode == 0, f"stderr={pull_proc.stderr}\nstdout={pull_proc.stdout}"
    pull_data = json.loads(pull_proc.stdout)
    assert pull_data.get("ok") is True
    assert len(pull_data["imported"]) == 1

    # Status via CLI
    status_proc = _run_cli(
        [
            "federate",
            "status",
            "--hub-dir",
            str(hub_dir),
            "--repo",
            str(repo_b),
            "--json",
        ]
    )
    assert status_proc.returncode == 0, f"stderr={status_proc.stderr}\nstdout={status_proc.stdout}"
    status_data = json.loads(status_proc.stdout)
    assert status_data.get("ok") is True
    assert status_data["total_items"] == 1
    assert status_data["active_items"] == 1

    # Airgap via CLI returns exit code 2 with structured JSON error
    airgap_hub = tmp_path / "untouched_airgap_hub"
    airgap_proc = _run_cli(
        [
            "federate",
            "publish",
            "--hub-dir",
            str(airgap_hub),
            "--repo",
            str(repo_a),
            "--input",
            str(payload_file),
            "--airgap",
            "--json",
        ]
    )
    assert airgap_proc.returncode == 2, f"stderr={airgap_proc.stderr}\nstdout={airgap_proc.stdout}"
    airgap_data = json.loads(airgap_proc.stdout)
    assert airgap_data.get("ok") is False
    assert not airgap_hub.exists()


def test_commands_entrypoint_dispatches_federate_cell(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.commands import get_all_cli_commands
    from fractalpus.commands.cli_cells import dispatch_cli_cells_passthrough

    repo_a, _repo_b, hub_dir = _make_workspace(tmp_path)
    payload_file = tmp_path / "item.json"
    payload_file.write_text(
        json.dumps(_clean_item(kind="lesson", title="Command registry dispatch lesson")),
        encoding="utf-8",
    )

    all_cmds = get_all_cli_commands()
    assert isinstance(all_cmds, list) and len(all_cmds) > 0

    rc_status = dispatch_cli_cells_passthrough(
        [
            "federate",
            "status",
            "--hub-dir",
            str(hub_dir),
            "--repo",
            str(repo_a),
            "--json",
        ]
    )
    assert rc_status == 0
    status_data = json.loads(capsys.readouterr().out)
    assert status_data.get("ok") is True
    assert status_data["total_items"] == 0
    assert status_data["active_items"] == 0

    airgap_hub = tmp_path / "untouched_cmd_airgap_hub"
    rc_airgap = dispatch_cli_cells_passthrough(
        [
            "federate",
            "publish",
            "--hub-dir",
            str(airgap_hub),
            "--repo",
            str(repo_a),
            "--input",
            str(payload_file),
            "--airgap",
            "--json",
        ]
    )
    assert rc_airgap == 2
    airgap_data = json.loads(capsys.readouterr().out)
    assert airgap_data.get("ok") is False
    assert not airgap_hub.exists()

