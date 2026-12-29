"""Behavioral proof suite for #4117 (Resurrect #4084-B):
Consent-first Day-0 organ discovery, persistent standing consent store,
.git/info/exclude zero-pollution airgap, federation gate, and CLI exit codes.

All tests operate on real temporary ``git init`` repositories and linked
``git worktree`` checkouts with real filesystem I/O and real subprocesses.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.federation_consent import (
    CONSENT_STORE_SCHEMA_VERSION,
    ConsentGatedFederation,
    build_federation_capsule,
    check_standing_consent,
    ensure_consent_git_exclude,
    grant_standing_consent,
    list_standing_consents,
    record_consent_decision as record_federation_consent,
    resolve_git_common_dir,
    revoke_standing_consent,
    standing_consent_status,
    validate_proof_carrying_capsule,
    verify_federation_capsule,
)
from fractalpus.onboarding import (
    Day0ConsentReceiptV1,
    evaluate_session_start_consent,
    run_day0_consent_discovery,
)

WORKTREE_ROOT = Path(__file__).resolve().parents[1]


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("# test repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test User",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-q",
            "-m",
            "init",
        ],
        cwd=str(repo_dir),
        check=True,
    )


def _git_status_porcelain(repo_dir: Path) -> str:
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _python_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(WORKTREE_ROOT) if not existing else f"{WORKTREE_ROOT}{os.pathsep}{existing}"
    if extra:
        env.update(extra)
    return env


def _run_federation_cli(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.federation_consent", *args],
        cwd=str(cwd),
        env=_python_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def test_fresh_repo_fail_closed_and_non_tty_never_hangs(tmp_path: Path) -> None:
    repo = tmp_path / "fresh_repo"
    _init_git_repo(repo)
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"

    receipt = run_day0_consent_discovery(
        repo,
        harness="codex",
        user_config_path=user_cfg,
        env={"CI": "true"},
        non_interactive=True,
    )
    assert isinstance(receipt, Day0ConsentReceiptV1)
    assert receipt.non_interactive is True
    assert receipt.should_prompt is False
    assert receipt.activated_capabilities == ()
    assert "native_blood_hooks" in receipt.denied_capabilities
    assert "openrouter_s2_floor" in receipt.denied_capabilities
    assert "native_blood_hooks" in receipt.pending_capabilities
    assert receipt.prompt_text != ""
    assert receipt.fail_closed_reason is None
    assert _git_status_porcelain(repo) == ""

    # Subprocess proof with closed stdin (DEVNULL) and CI=true: must exit immediately without hanging.
    code = (
        "import json, sys; "
        "from fractalpus.onboarding import run_day0_consent_discovery; "
        "r = run_day0_consent_discovery(sys.argv[1], user_config_path=sys.argv[2], env={'CI': '1'}); "
        "print(json.dumps(r.to_dict()))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(repo), str(user_cfg)],
        cwd=str(WORKTREE_ROOT),
        env=_python_env({"CI": "true"}),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["non_interactive"] is True
    assert data["activated_capabilities"] == []
    assert "native_blood_hooks" in data["denied_capabilities"]
    assert _git_status_porcelain(repo) == ""


def test_standing_consent_lifecycle_persist_reload_revoke_expiry_and_schema_bump(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "lifecycle_repo"
    _init_git_repo(repo)
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"

    # 1. Grant standing consent for two capabilities (one with TTL, one permanent).
    g1 = grant_standing_consent(repo, "native_blood_hooks", scope="repo", actor="human")
    g2 = grant_standing_consent(
        repo,
        "openrouter_s2_floor",
        scope="repo",
        ttl_seconds=120,
        actor="human",
    )
    assert g1.state == "granted"
    assert g2.state == "granted"
    assert g2.expires_utc is not None
    assert _git_status_porcelain(repo) == ""

    # 2. Reload in a completely fresh Python process -> auto-honored without re-prompting.
    reload_code = (
        "import json, sys; "
        "from fractalpus.onboarding import run_day0_consent_discovery; "
        "r = run_day0_consent_discovery("
        "  sys.argv[1], "
        "  user_config_path=sys.argv[2], "
        "  capabilities=['native_blood_hooks', 'openrouter_s2_floor'], "
        "  non_interactive=False, "
        "  env={},"
        "); "
        "print(json.dumps(r.to_dict()))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", reload_code, str(repo), str(user_cfg)],
        cwd=str(WORKTREE_ROOT),
        env=_python_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    reloaded = json.loads(proc.stdout)
    assert reloaded["should_prompt"] is False
    assert set(reloaded["activated_capabilities"]) == {"native_blood_hooks", "openrouter_s2_floor"}
    assert reloaded["denied_capabilities"] == []
    assert reloaded["pending_capabilities"] == []

    # SessionStart discovery also recognizes standing consent without re-prompting for granted organs.
    ss_payload = evaluate_session_start_consent(repo, user_config_path=user_cfg, env={})
    pending_ids = {o.organ_id for o in ss_payload.pending_organs}
    assert "native_blood_hooks" not in pending_ids
    assert "openrouter_s2_floor" not in pending_ids
    assert "native_blood_hooks" in ss_payload.already_decided_organs

    # 3. Expiry enforcement: advance clock past TTL -> openrouter_s2_floor denied, permanent grant stays active.
    future = datetime.now(timezone.utc) + timedelta(seconds=300)
    exp_check = check_standing_consent(repo, "openrouter_s2_floor", now_utc=future)
    assert exp_check.allowed is False
    assert exp_check.expired is True
    assert exp_check.reason == "consent_expired"

    exp_receipt = run_day0_consent_discovery(
        repo,
        user_config_path=user_cfg,
        capabilities=("native_blood_hooks", "openrouter_s2_floor"),
        non_interactive=False,
        now_utc=future,
        env={},
    )
    assert exp_receipt.activated_capabilities == ("native_blood_hooks",)
    assert exp_receipt.expired_capabilities == ("openrouter_s2_floor",)
    assert "openrouter_s2_floor" in exp_receipt.denied_capabilities

    # 4. Revocation enforcement -> immediately denied again.
    rev = revoke_standing_consent(repo, "native_blood_hooks", reason="user_revoked")
    assert rev.state == "revoked"
    assert rev.revoked_utc is not None

    rev_check = check_standing_consent(repo, "native_blood_hooks")
    assert rev_check.allowed is False
    assert rev_check.state == "revoked"

    rev_receipt = run_day0_consent_discovery(
        repo,
        user_config_path=user_cfg,
        capabilities=("native_blood_hooks",),
        non_interactive=False,
        env={},
    )
    assert rev_receipt.activated_capabilities == ()
    assert rev_receipt.revoked_capabilities == ("native_blood_hooks",)
    assert rev_receipt.denied_capabilities == ("native_blood_hooks",)

    # 5. Schema version bump -> fail closed (requires re-consent).
    store_file = repo / ".ops" / "consent_state.json"
    raw = json.loads(store_file.read_text(encoding="utf-8"))
    assert raw["schema_version"] == CONSENT_STORE_SCHEMA_VERSION
    raw["schema_version"] = "99.0"
    store_file.write_text(json.dumps(raw), encoding="utf-8")

    bump_check = check_standing_consent(repo, "openrouter_s2_floor")
    assert bump_check.allowed is False
    assert bump_check.reason == "schema_version_mismatch"

    bump_receipt = run_day0_consent_discovery(
        repo,
        user_config_path=user_cfg,
        capabilities=("openrouter_s2_floor",),
        env={},
    )
    assert bump_receipt.activated_capabilities == ()
    assert bump_receipt.fail_closed_reason == "schema_version_mismatch"
    assert _git_status_porcelain(repo) == ""


@pytest.mark.parametrize(
    "bad_payload",
    [
        "{not-valid-json",
        "[]",
        json.dumps({"schema_version": "1.0", "grants": "not-a-dict"}),
        json.dumps(
            {
                "schema_version": "1.0",
                "grants": {
                    "native_blood_hooks": {
                        "state": "granted",
                        "scope": "repo",
                        "expires_utc": "not-a-timestamp",
                    }
                },
            }
        ),
        json.dumps(
            {
                "schema_version": "1.0",
                "grants": {
                    "native_blood_hooks": {
                        "state": "always_allow_forged",
                        "scope": "repo",
                    }
                },
            }
        ),
    ],
)
def test_corrupt_or_tampered_consent_store_fails_closed(
    tmp_path: Path,
    bad_payload: str,
) -> None:
    repo = tmp_path / "corrupt_repo"
    _init_git_repo(repo)
    ensure_consent_git_exclude(repo)
    store_file = repo / ".ops" / "consent_state.json"
    store_file.parent.mkdir(parents=True, exist_ok=True)
    store_file.write_text(bad_payload, encoding="utf-8")

    check = check_standing_consent(repo, "native_blood_hooks")
    assert check.allowed is False
    assert check.corrupt is True
    assert check.reason == "corrupt_consent_store"

    assert list_standing_consents(repo) == ()
    status = standing_consent_status(repo)
    assert status["corrupt"] is True
    assert status["active_capabilities"] == []

    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"
    receipt = run_day0_consent_discovery(
        repo,
        user_config_path=user_cfg,
        capabilities=("native_blood_hooks",),
        env={},
    )
    assert receipt.activated_capabilities == ()
    assert receipt.fail_closed_reason == "corrupt_consent_store"

    ss_payload = evaluate_session_start_consent(repo, user_config_path=user_cfg, env={})
    assert ss_payload.should_prompt is False

    # Refuses to silently overwrite corrupt store on mutation.
    with pytest.raises(ValueError, match="corrupt"):
        grant_standing_consent(repo, "native_blood_hooks")
    assert _git_status_porcelain(repo) == ""


def test_git_info_exclude_zero_pollution_standard_and_linked_worktree(tmp_path: Path) -> None:
    main_repo = tmp_path / "main_repo"
    _init_git_repo(main_repo)

    # Create a real linked git worktree where .git is a gitdir: file.
    wt_repo = tmp_path / "linked_worktree"
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "wt-branch", str(wt_repo)],
        cwd=str(main_repo),
        check=True,
    )
    assert (wt_repo / ".git").is_file()
    common_dir = resolve_git_common_dir(wt_repo)
    assert common_dir is not None
    assert common_dir == (main_repo / ".git").resolve()

    # Persist standing consent + federation consent + run Day-0 discovery inside linked worktree.
    grant_standing_consent(wt_repo, "native_blood_hooks", scope="repo")
    record_federation_consent(
        wt_repo,
        consent_state="granted",
        scope="all_local_repos",
        global_consent_path=tmp_path / "global_consent.json",
        persist_global=False,
    )
    receipt = run_day0_consent_discovery(
        wt_repo,
        user_config_path=tmp_path / "user_cfg.json",
        ensure_git_exclude=True,
        env={},
    )
    assert receipt.git_exclude_status is not None
    assert receipt.git_exclude_status["excluded"] is True
    assert "native_blood_hooks" in receipt.activated_capabilities

    # Both linked worktree and main repo remain 100% clean.
    assert _git_status_porcelain(wt_repo) == ""
    assert _git_status_porcelain(main_repo) == ""

    # Repeated runs are strictly idempotent (no duplicate .ops/ lines in .git/info/exclude).
    second_exc = ensure_consent_git_exclude(wt_repo)
    assert second_exc["already_present"] is True
    assert second_exc["added"] is False

    exclude_file = common_dir / "info" / "exclude"
    ops_lines = [
        line.strip()
        for line in exclude_file.read_text(encoding="utf-8").splitlines()
        if line.strip() == ".ops/"
    ]
    assert len(ops_lines) == 1


def test_federation_gate_capsule_guard_and_cli_exit_code_proofs(tmp_path: Path) -> None:
    repo = tmp_path / "cli_and_gate_repo"
    _init_git_repo(repo)
    fed_dir = tmp_path / "fed_dir"
    global_consent = tmp_path / "global_consent.json"

    # 1. Unconsented federation export is blocked fail-closed.
    clean_capsule = build_federation_capsule(
        kind="proof_carrying_capsule",
        producer_repo_slug="acme/demo-repo",
        title="Clean proof capsule",
        payload={"summary": "Verified recipe", "proof": {"sha256": "abc123", "verified": True}},
        tags=("verified",),
    )
    gate = ConsentGatedFederation()
    blocked = gate.export_proof_carrying_capsule(
        repo,
        clean_capsule,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
    )
    assert blocked.status == "BLOCKED"
    assert blocked.bytes_written == 0

    # 2. Grant federation consent -> clean capsule exports; tainted metadata is rejected fail-closed.
    record_federation_consent(
        repo,
        consent_state="granted",
        scope="all_local_repos",
        global_consent_path=global_consent,
        persist_global=False,
    )
    assert _git_status_porcelain(repo) == ""

    exported = gate.export_proof_carrying_capsule(
        repo,
        clean_capsule,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
        record_ledger=False,
    )
    assert exported.status == "EXPORTED"
    assert exported.bytes_written > 0

    # Tainted extra unhashed top-level metadata must be rejected by both verify & validate.
    tainted_meta = dict(clean_capsule)
    tainted_meta["unhashed_override"] = {"bypass": True}
    ok_v, reason_v, _ = verify_federation_capsule(tainted_meta)
    assert ok_v is False
    assert reason_v.startswith("unexpected_unhashed_fields:")

    ok_p, reason_p, _ = validate_proof_carrying_capsule(tainted_meta)
    assert ok_p is False
    assert reason_p.startswith("unexpected_unhashed_fields:")

    rejected = gate.export_proof_carrying_capsule(
        repo,
        tainted_meta,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
        record_ledger=False,
    )
    assert rejected.status == "REJECTED"
    assert rejected.bytes_written == 0

    # 3. CLI subprocess exit-code proofs (python -m fractalpus.federation_consent).
    r_denied = _run_federation_cli(
        ["--repo", str(repo), "--check-capability", "native_blood_hooks", "--json"],
        cwd=WORKTREE_ROOT,
    )
    assert r_denied.returncode == 2
    assert json.loads(r_denied.stdout)["allowed"] is False

    r_grant = _run_federation_cli(
        [
            "--repo",
            str(repo),
            "--grant-capability",
            "native_blood_hooks",
            "--ttl-seconds",
            "3600",
            "--json",
        ],
        cwd=WORKTREE_ROOT,
    )
    assert r_grant.returncode == 0, r_grant.stderr
    assert json.loads(r_grant.stdout)["state"] == "granted"
    assert _git_status_porcelain(repo) == ""

    r_allowed = _run_federation_cli(
        ["--repo", str(repo), "--check-capability", "native_blood_hooks", "--json"],
        cwd=WORKTREE_ROOT,
    )
    assert r_allowed.returncode == 0, r_allowed.stderr
    assert json.loads(r_allowed.stdout)["allowed"] is True

    r_list = _run_federation_cli(
        ["--repo", str(repo), "--list-consents", "--json"],
        cwd=WORKTREE_ROOT,
    )
    assert r_list.returncode == 0, r_list.stderr
    listed = json.loads(r_list.stdout)
    assert any(item["capability"] == "native_blood_hooks" for item in listed)

    r_status = _run_federation_cli(
        ["--repo", str(repo), "--standing-status", "--json"],
        cwd=WORKTREE_ROOT,
    )
    assert r_status.returncode == 0, r_status.stderr
    status_data = json.loads(r_status.stdout)
    assert status_data["git_excluded"] is True
    assert "native_blood_hooks" in status_data["active_capabilities"]

    r_revoke = _run_federation_cli(
        ["--repo", str(repo), "--revoke-capability", "native_blood_hooks", "--json"],
        cwd=WORKTREE_ROOT,
    )
    assert r_revoke.returncode == 0, r_revoke.stderr
    assert json.loads(r_revoke.stdout)["state"] == "revoked"

    r_after_revoke = _run_federation_cli(
        ["--repo", str(repo), "--check-capability", "native_blood_hooks", "--json"],
        cwd=WORKTREE_ROOT,
    )
    assert r_after_revoke.returncode == 2
    assert json.loads(r_after_revoke.stdout)["allowed"] is False

    # Corrupt store via CLI -> --standing-status exits 2, --grant-capability exits 1.
    (repo / ".ops" / "consent_state.json").write_text("{corrupt", encoding="utf-8")
    r_corrupt_status = _run_federation_cli(
        ["--repo", str(repo), "--standing-status", "--json"],
        cwd=WORKTREE_ROOT,
    )
    assert r_corrupt_status.returncode == 2
    assert json.loads(r_corrupt_status.stdout)["corrupt"] is True

    r_corrupt_write = _run_federation_cli(
        ["--repo", str(repo), "--grant-capability", "native_blood_hooks"],
        cwd=WORKTREE_ROOT,
    )
    assert r_corrupt_write.returncode == 1
    assert _git_status_porcelain(repo) == ""
