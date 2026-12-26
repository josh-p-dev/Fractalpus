"""Behavioral tests for Rev47-10 Wave 1C consent-gated federation & cone memory federation.

All tests run against isolated ``tmp_path`` directories with real file I/O and
no mocks. Synthetic secrets, tokens, and local paths are assembled dynamically
to satisfy public hygiene scanning.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
from typing import Any

import pytest

from fractalpus.federation_consent.capsule_guard import (
    CapsuleScanReport,
    build_federation_capsule,
    scan_federation_capsule,
    verify_federation_capsule,
)
from fractalpus.federation_consent.consent_store import (
    CONSENT_SCOPES,
    CONSENT_STATES,
    DEFAULT_FEDERATION_DIR_REL,
    DEFAULT_GLOBAL_CONSENT_REL,
    ConsentRecord,
    load_consent_record,
    mark_onboarding_prompted,
    record_consent_decision,
    should_emit_onboarding_prompt,
)
from fractalpus.federation_consent.federation_gate import (
    ConsentGatedFederation,
    FederationImportResult,
    FederationTransferReceipt,
)
from fractalpus.federation_consent.onboarding import (
    CONSENT_CHOICES,
    ONBOARDING_TAG,
    OnboardingDirective,
    evaluate_onboarding_prompt,
)

WORKTREE_ROOT = Path(__file__).resolve().parents[1]


def _clean_capsule(
    *,
    kind: str = "proof_carrying_capsule",
    producer_repo_slug: str = "acme/repo-alpha",
    title: str = "Deterministic retry recipe",
    payload: dict[str, Any] | None = None,
    tags: tuple[str, ...] = ("smartscript", "verified"),
    created_utc: str = "2026-12-26T00:00:00Z",
) -> dict[str, Any]:
    return build_federation_capsule(
        kind=kind,
        producer_repo_slug=producer_repo_slug,
        title=title,
        payload=payload
        if payload is not None
        else {
            "summary": "Reusable verified SmartScript pattern for flaky build recovery",
            "scar_class": "transient_io",
            "steps": ["snapshot", "retry", "verify"],
            "latency_budget_ms": 9.0,
        },
        tags=tags,
        created_utc=created_utc,
    )


def _write_repo_config(repo_root: Path, data: dict[str, Any]) -> Path:
    cfg_path = repo_root / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return cfg_path


def _write_global_consent(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _capsule_digest_or_stem(receipt: FederationTransferReceipt, federation_dir: Path) -> Path:
    capsules_dir = federation_dir / "capsules"
    files = sorted(capsules_dir.glob("*.json"))
    assert len(files) == 1, f"expected 1 capsule file in {capsules_dir}, found {files}"
    return files[0]


def _leak_vectors() -> list[tuple[str, dict[str, Any]]]:
    api_key_val = "sk" + "-proj-abcdefghijklmnopqrstuvwx"
    gh_token_val = "gh" + "p_" + ("A" * 24)
    win_path_val = "C:" + "\\Us" + "ers\\" + "alice\\secret.txt"
    posix_path_val = "/ho" + "me/" + "bob/notes.md"
    cul_capture_val = "debug" + ".cul-capture.png"
    ops_capture_val = ".ops" + "/captures/frame.mp4"
    b64_png_val = "data:image/" + "png;base64," + "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
    return [
        ("openai_api_key", {"note": f"leaked {api_key_val}"}),
        ("github_token", {"note": f"leaked {gh_token_val}"}),
        ("windows_user_path", {"note": f"opened {win_path_val}"}),
        ("posix_home_path", {"note": f"opened {posix_path_val}"}),
        ("cul_capture_png", {"artifact": cul_capture_val}),
        ("ops_captures_mp4", {"artifact": ops_capture_val}),
        ("base64_png", {"preview": b64_png_val}),
        ("sensitive_key_name", {"api_key": "nonempty-value"}),
        ("nested_sensitive_leak", {"outer": {"inner": {"token": gh_token_val}}}),
    ]


def _run_cli(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(WORKTREE_ROOT) if not existing_py else f"{WORKTREE_ROOT}{os.pathsep}{existing_py}"
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.federation_consent", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_public_contract_constants_present() -> None:
    assert "unasked" in CONSENT_STATES
    assert "granted" in CONSENT_STATES
    assert "declined" in CONSENT_STATES
    assert "none" in CONSENT_SCOPES
    assert "all_local_repos" in CONSENT_SCOPES
    assert "selected_peer_repos" in CONSENT_SCOPES
    assert isinstance(DEFAULT_GLOBAL_CONSENT_REL, Path) and str(DEFAULT_GLOBAL_CONSENT_REL)
    assert isinstance(DEFAULT_FEDERATION_DIR_REL, Path) and str(DEFAULT_FEDERATION_DIR_REL)
    assert ONBOARDING_TAG == "[FEDERATION_CONSENT_ONBOARDING]"
    assert len(CONSENT_CHOICES) == 3


def test_scenario_1_unasked_fail_closed_blocks_export_and_import(tmp_path: Path) -> None:
    repo = tmp_path / "repo_unasked"
    repo.mkdir()
    global_consent = tmp_path / "missing_parent" / "global_consent.json"
    federation_dir = tmp_path / "federation_out"

    record = load_consent_record(repo, global_consent_path=global_consent)
    assert isinstance(record, ConsentRecord)
    assert record.consent_state == "unasked"
    assert record.enabled is False
    assert not global_consent.exists()
    assert not global_consent.parent.exists()

    capsule = _clean_capsule()
    gate = ConsentGatedFederation()
    export_receipt = gate.export_capsule(
        repo,
        capsule,
        federation_dir=federation_dir,
        global_consent_path=global_consent,
    )
    assert isinstance(export_receipt, FederationTransferReceipt)
    assert export_receipt.status == "BLOCKED"
    assert export_receipt.bytes_written == 0
    assert not federation_dir.exists()

    # Pre-populate a valid capsule on disk and confirm import is still fail-closed.
    capsules_dir = federation_dir / "capsules"
    capsules_dir.mkdir(parents=True, exist_ok=True)
    digest = capsule["capsule_id"].split(":", 1)[1]
    (capsules_dir / f"{digest}.json").write_text(json.dumps(capsule), encoding="utf-8")

    import_result = gate.import_capsules(
        repo,
        federation_dir=federation_dir,
        global_consent_path=global_consent,
    )
    assert isinstance(import_result, FederationImportResult)
    assert import_result.status == "BLOCKED"
    assert len(import_result.capsules) == 0
    assert import_result.bytes_read == 0


def test_scenario_2_declined_blocks_and_repo_declined_beats_global_granted(tmp_path: Path) -> None:
    repo = tmp_path / "repo_declined"
    repo.mkdir()
    global_consent = tmp_path / "global" / "consent.json"
    federation_dir = tmp_path / "fed"

    decided = record_consent_decision(
        repo,
        consent_state="declined",
        global_consent_path=global_consent,
        persist_global=True,
        actor="human",
    )
    assert decided.consent_state == "declined"
    assert decided.enabled is False
    assert decided.scope == "none"
    assert tuple(decided.allowed_peer_repos) == ()

    capsule = _clean_capsule()
    gate = ConsentGatedFederation()
    exp = gate.export_capsule(
        repo,
        capsule,
        federation_dir=federation_dir,
        global_consent_path=global_consent,
    )
    assert exp.status == "BLOCKED"
    assert exp.bytes_written == 0
    assert not federation_dir.exists()

    # Overwrite global consent with granted/all_local_repos: repo-level declined MUST still win.
    _write_global_consent(
        global_consent,
        {
            "consent_state": "granted",
            "enabled": True,
            "scope": "all_local_repos",
            "allowed_peer_repos": [],
        },
    )

    loaded = load_consent_record(repo, global_consent_path=global_consent)
    assert loaded.consent_state == "declined"
    assert loaded.enabled is False

    exp2 = gate.export_capsule(
        repo,
        capsule,
        federation_dir=federation_dir,
        global_consent_path=global_consent,
    )
    assert exp2.status == "BLOCKED"
    assert exp2.bytes_written == 0

    capsules_dir = federation_dir / "capsules"
    capsules_dir.mkdir(parents=True, exist_ok=True)
    (capsules_dir / "valid_capsule.json").write_text(json.dumps(capsule), encoding="utf-8")

    imp = gate.import_capsules(
        repo,
        federation_dir=federation_dir,
        global_consent_path=global_consent,
    )
    assert imp.status == "BLOCKED"
    assert len(imp.capsules) == 0
    assert imp.bytes_read == 0


@pytest.mark.parametrize(
    ("label", "raw_content"),
    [
        ("malformed_json", "{not valid json"),
        ("forged_unasked_enabled_true", json.dumps({"federation": {"consent_state": "unasked", "enabled": True}})),
        ("forged_declined_enabled_true", json.dumps({"federation": {"consent_state": "declined", "enabled": True}})),
        ("unknown_consent_state", json.dumps({"federation": {"consent_state": "always", "enabled": True}})),
    ],
)
def test_scenario_3_corrupt_or_forged_config_fails_closed(
    tmp_path: Path, label: str, raw_content: str
) -> None:
    repo = tmp_path / f"repo_{label}"
    cfg = repo / ".ops" / "fractalpus.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(raw_content, encoding="utf-8")

    global_consent = tmp_path / f"global_{label}.json"
    federation_dir = tmp_path / f"fed_{label}"

    record = load_consent_record(repo, global_consent_path=global_consent)
    assert record.enabled is False

    gate = ConsentGatedFederation()
    exp = gate.export_capsule(
        repo,
        _clean_capsule(),
        federation_dir=federation_dir,
        global_consent_path=global_consent,
    )
    assert exp.status == "BLOCKED"
    assert exp.bytes_written == 0

    imp = gate.import_capsules(
        repo,
        federation_dir=federation_dir,
        global_consent_path=global_consent,
    )
    assert imp.status == "BLOCKED"
    assert len(imp.capsules) == 0
    assert imp.bytes_read == 0


def test_scenario_3_record_consent_preserves_unrelated_keys(tmp_path: Path) -> None:
    repo = tmp_path / "repo_preserve"
    cfg_path = _write_repo_config(
        repo,
        {
            "org_name": "Fractalpus Test Org",
            "models": {"l0": "example-l0", "worker": "example-worker"},
            "custom_flag": 42,
        },
    )
    global_consent = tmp_path / "global_preserve.json"

    record_consent_decision(
        repo,
        consent_state="granted",
        scope="all_local_repos",
        global_consent_path=global_consent,
        persist_global=True,
    )

    updated = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert updated["org_name"] == "Fractalpus Test Org"
    assert updated["models"] == {"l0": "example-l0", "worker": "example-worker"}
    assert updated["custom_flag"] == 42
    assert updated["federation"]["consent_state"] == "granted"
    assert updated["federation"]["enabled"] is True


def test_scenario_4_airgap_mode_overrides_granted(tmp_path: Path) -> None:
    repo = tmp_path / "repo_airgap"
    _write_repo_config(
        repo,
        {
            "privacy": {"airgap_mode": True},
            "federation": {
                "consent_state": "granted",
                "enabled": True,
                "scope": "all_local_repos",
            },
        },
    )
    global_consent = tmp_path / "global_airgap.json"
    _write_global_consent(
        global_consent,
        {
            "consent_state": "granted",
            "enabled": True,
            "scope": "all_local_repos",
        },
    )
    federation_dir = tmp_path / "fed_airgap"

    record = load_consent_record(repo, global_consent_path=global_consent)
    assert record.enabled is False
    assert record.source == "airgap_override"
    assert should_emit_onboarding_prompt(repo, global_consent_path=global_consent) is False

    capsule = _clean_capsule()
    gate = ConsentGatedFederation()
    exp = gate.export_capsule(
        repo,
        capsule,
        federation_dir=federation_dir,
        global_consent_path=global_consent,
    )
    assert exp.status == "BLOCKED"
    assert exp.reason == "airgap_blocked"
    assert exp.bytes_written == 0
    assert not federation_dir.exists()

    capsules_dir = federation_dir / "capsules"
    capsules_dir.mkdir(parents=True, exist_ok=True)
    (capsules_dir / "cap.json").write_text(json.dumps(capsule), encoding="utf-8")

    imp = gate.import_capsules(
        repo,
        federation_dir=federation_dir,
        global_consent_path=global_consent,
    )
    assert imp.status == "BLOCKED"
    assert imp.reason == "airgap_blocked"
    assert len(imp.capsules) == 0
    assert imp.bytes_read == 0


def test_scenario_5_one_time_onboarding_prompt_never_nags(tmp_path: Path) -> None:
    repo = tmp_path / "repo_onboard"
    repo.mkdir()
    global_consent = tmp_path / "outside_dir" / "global_consent.json"

    assert should_emit_onboarding_prompt(repo, global_consent_path=global_consent) is True

    first = evaluate_onboarding_prompt(
        repo,
        trigger="SessionStart",
        global_consent_path=global_consent,
        mark_prompted=True,
    )
    assert isinstance(first, OnboardingDirective)
    assert first.should_prompt is True
    assert ONBOARDING_TAG in first.directive_text
    for expected_term in ("ProofCarryingCapsule", "<9ms", "SmartScript", "scar"):
        assert expected_term.lower() in first.directive_text.lower(), (
            f"missing {expected_term!r} in directive_text"
        )
    assert "secret" in first.directive_text.lower()
    assert "capture" in first.directive_text.lower()

    assert first.ask_question_payload is not None
    options = first.ask_question_payload["options"]
    assert len(options) == len(CONSENT_CHOICES)
    for choice in CONSENT_CHOICES:
        choice_text = choice if isinstance(choice, str) else json.dumps(choice)
        assert choice in options or any(choice_text in str(opt) for opt in options)
        if isinstance(choice, str):
            assert choice in first.directive_text

    # Zero bytes written outside repo_root.
    assert not global_consent.exists()
    assert not global_consent.parent.exists()
    assert (repo / ".ops").exists()

    # Second call while still unasked must NOT nag.
    assert should_emit_onboarding_prompt(repo, global_consent_path=global_consent) is False
    second = evaluate_onboarding_prompt(
        repo,
        trigger="SessionStart",
        global_consent_path=global_consent,
        mark_prompted=True,
    )
    assert second.should_prompt is False
    assert second.directive_text == ""
    assert second.ask_question_payload is None

    # Granting or declining always suppresses prompts even on fresh repos.
    for state, scope in (("granted", "all_local_repos"), ("declined", "none")):
        other = tmp_path / f"repo_{state}"
        other.mkdir()
        record_consent_decision(
            other,
            consent_state=state,
            scope=scope,
            global_consent_path=tmp_path / f"global_{state}.json",
            persist_global=False,
        )
        assert should_emit_onboarding_prompt(other, global_consent_path=tmp_path / f"global_{state}.json") is False

    # Direct mark_onboarding_prompted suppresses a fresh repo too.
    fresh_marked = tmp_path / "repo_marked"
    fresh_marked.mkdir()
    mark_onboarding_prompted(fresh_marked)
    assert should_emit_onboarding_prompt(fresh_marked, global_consent_path=global_consent) is False


def test_scenario_6_selected_peer_repos_allowlist(tmp_path: Path) -> None:
    repo = tmp_path / "repo_peers"
    repo.mkdir()
    global_consent = tmp_path / "global_peers.json"
    federation_dir = tmp_path / "fed_peers"

    with pytest.raises(ValueError):
        record_consent_decision(
            repo,
            consent_state="granted",
            scope="selected_peer_repos",
            allowed_peer_repos=(),
            global_consent_path=global_consent,
        )

    record_consent_decision(
        repo,
        consent_state="granted",
        scope="selected_peer_repos",
        allowed_peer_repos=("acme/peer-a",),
        global_consent_path=global_consent,
    )

    capsule = _clean_capsule(producer_repo_slug="acme/peer-a")
    gate = ConsentGatedFederation()

    # Non-allowlisted peer and None peer are both BLOCKED with 0 bytes written.
    for target in ("acme/peer-b", None):
        blocked = gate.export_capsule(
            repo,
            capsule,
            federation_dir=federation_dir,
            global_consent_path=global_consent,
            target_peer_repo=target,
        )
        assert blocked.status == "BLOCKED"
        assert blocked.reason == "peer_not_allowlisted"
        assert blocked.bytes_written == 0
        assert not federation_dir.exists()

    # Allowlisted peer succeeds.
    exported = gate.export_capsule(
        repo,
        capsule,
        federation_dir=federation_dir,
        global_consent_path=global_consent,
        target_peer_repo="acme/peer-a",
    )
    assert exported.status == "EXPORTED"
    assert exported.bytes_written > 0

    blocked_imp = gate.import_capsules(
        repo,
        federation_dir=federation_dir,
        global_consent_path=global_consent,
        source_peer_repo="acme/peer-b",
    )
    assert blocked_imp.status == "BLOCKED"
    assert blocked_imp.reason == "peer_not_allowlisted"
    assert len(blocked_imp.capsules) == 0

    allowed_imp = gate.import_capsules(
        repo,
        federation_dir=federation_dir,
        global_consent_path=global_consent,
        source_peer_repo="acme/peer-a",
    )
    assert allowed_imp.status == "OK"
    assert len(allowed_imp.capsules) == 1


@pytest.mark.parametrize(("vector_name", "bad_payload"), _leak_vectors())
def test_scenario_7_privacy_and_secret_scanner_rejects_leak_vectors(
    tmp_path: Path, vector_name: str, bad_payload: dict[str, Any]
) -> None:
    repo = tmp_path / f"repo_leak_{vector_name}"
    repo.mkdir()
    global_consent = tmp_path / f"global_leak_{vector_name}.json"
    federation_dir = tmp_path / f"fed_leak_{vector_name}"

    record_consent_decision(
        repo,
        consent_state="granted",
        scope="all_local_repos",
        global_consent_path=global_consent,
    )

    scan = scan_federation_capsule(bad_payload)
    assert isinstance(scan, CapsuleScanReport)
    assert scan.clean is False
    assert len(scan.violations) >= 1

    capsule = _clean_capsule(payload=bad_payload)
    gate = ConsentGatedFederation()
    receipt = gate.export_capsule(
        repo,
        capsule,
        federation_dir=federation_dir,
        global_consent_path=global_consent,
    )
    assert receipt.status == "REJECTED"
    assert receipt.bytes_written == 0
    assert len(receipt.violations) >= 1

    capsules_dir = federation_dir / "capsules"
    written_files = list(capsules_dir.rglob("*")) if capsules_dir.exists() else []
    assert written_files == []


def test_scenario_8_round_trip_latency_tamper_ledger_and_cli(tmp_path: Path) -> None:
    repo = tmp_path / "repo_roundtrip"
    repo.mkdir()
    global_consent = tmp_path / "global_roundtrip.json"
    federation_dir = tmp_path / "fed_roundtrip"

    record_consent_decision(
        repo,
        consent_state="granted",
        scope="all_local_repos",
        global_consent_path=global_consent,
    )

    capsule = _clean_capsule(kind="research_pack", title="Cone memory federation digest")
    gate = ConsentGatedFederation()

    # Export -> file exists in federation_dir/capsules/<sha256>.json.
    exported = gate.export_capsule(
        repo,
        capsule,
        federation_dir=federation_dir,
        global_consent_path=global_consent,
        record_ledger=True,
    )
    assert exported.status == "EXPORTED"
    assert exported.bytes_written > 0
    capsule_file = _capsule_digest_or_stem(exported, federation_dir)
    assert exported.capsule_id is not None and exported.capsule_id.startswith("sha256:")
    assert capsule_file.stem == exported.capsule_id.split(":", 1)[1]

    # Import -> 1 clean capsule, 0 rejected.
    imported = gate.import_capsules(
        repo,
        federation_dir=federation_dir,
        global_consent_path=global_consent,
        kind="research_pack",
        record_ledger=True,
    )
    assert imported.status == "OK"
    assert len(imported.capsules) == 1
    assert len(imported.rejected) == 0
    assert imported.bytes_read > 0

    # Verification latency median strictly < 9.0 ms across 25 runs.
    timings_ms: list[float] = []
    for _ in range(25):
        t0 = time.perf_counter()
        ok, reason, report = verify_federation_capsule(capsule)
        timings_ms.append((time.perf_counter() - t0) * 1000.0)
        assert ok is True, reason
        assert report.clean is True
    assert statistics.median(timings_ms) < 9.0, f"median latency {statistics.median(timings_ms):.3f}ms >= 9.0ms"

    # Capability ledger records both "invoked" and "effective" events.
    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    assert ledger_path.exists()
    events = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    serialized = json.dumps(events)
    assert '"invoked"' in serialized
    assert '"effective"' in serialized

    # Tamper 1 byte in the exported capsule JSON on disk -> rejected fail-closed.
    raw = bytearray(capsule_file.read_bytes())
    target_idx = raw.index(b"Cone")
    raw[target_idx] = ord("D")
    capsule_file.write_bytes(bytes(raw))

    tampered = gate.import_capsules(
        repo,
        federation_dir=federation_dir,
        global_consent_path=global_consent,
    )
    assert len(tampered.capsules) == 0
    assert len(tampered.rejected) == 1

    # CLI end-to-end tests.
    cli_repo = tmp_path / "repo_cli"
    cli_repo.mkdir()
    cli_global = tmp_path / "global_cli.json"

    r_status = _run_cli(
        ["--status", "--repo", str(cli_repo), "--global-consent", str(cli_global), "--json"],
        cwd=WORKTREE_ROOT,
    )
    assert r_status.returncode == 0, r_status.stderr
    assert json.loads(r_status.stdout)["consent_state"] == "unasked"

    r_grant_all = _run_cli(
        ["--grant-all", "--repo", str(cli_repo), "--global-consent", str(cli_global), "--json"],
        cwd=WORKTREE_ROOT,
    )
    assert r_grant_all.returncode == 0, r_grant_all.stderr
    grant_all_data = json.loads(r_grant_all.stdout)
    assert grant_all_data["consent_state"] == "granted"
    assert grant_all_data["scope"] == "all_local_repos"

    r_grant_peers = _run_cli(
        [
            "--grant-peers",
            "acme/peer-x",
            "acme/peer-y",
            "--repo",
            str(cli_repo),
            "--global-consent",
            str(cli_global),
            "--json",
        ],
        cwd=WORKTREE_ROOT,
    )
    assert r_grant_peers.returncode == 0, r_grant_peers.stderr
    grant_peers_data = json.loads(r_grant_peers.stdout)
    assert grant_peers_data["consent_state"] == "granted"
    assert grant_peers_data["scope"] == "selected_peer_repos"
    assert "acme/peer-x" in grant_peers_data["allowed_peer_repos"]
    assert "acme/peer-y" in grant_peers_data["allowed_peer_repos"]

    r_decline = _run_cli(
        ["--decline", "--repo", str(cli_repo), "--global-consent", str(cli_global), "--json"],
        cwd=WORKTREE_ROOT,
    )
    assert r_decline.returncode == 0, r_decline.stderr
    decline_data = json.loads(r_decline.stdout)
    assert decline_data["consent_state"] == "declined"
    assert decline_data["enabled"] is False
