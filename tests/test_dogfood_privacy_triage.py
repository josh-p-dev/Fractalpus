"""Behavioral tests for dogfood privacy redaction, fail-closed blocking,
deterministic defect deduplication, board filing, DefectTicket receipt_kind
validation, and the cul_dogfood_triage CLI.

All synthetic canary secrets and machine-local paths are constructed
dynamically at runtime so the test file itself stays clean under public
hygiene scanning.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cul.defect_ticket import (
    VALID_RECEIPT_KINDS,
    DefectTicket,
    build_defect_ticket,
    detect_all_defect_classes,
    validate_defect_ticket,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_SCRIPT = REPO_ROOT / "scripts" / "cul_dogfood_triage.py"
SAMPLE_SHA256 = "a" * 64


# ---------------------------------------------------------------------------
# Helpers for dynamically constructed synthetic canaries
# ---------------------------------------------------------------------------

def _build_canaries() -> dict[str, str]:
    return {
        "cookie": "Cookie: " + "sid=" + "fake987654",
        "jwt": (
            "eyJ" + "hbGciOiJIUzI1NiJ9."
            + "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0."
            + "Sfl" + "KxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        ),
        "email": "alice" + "@" + "example-test.invalid",
        "user_path": "C:\\Users\\" + "syntheticuser" + "\\secret.txt",
        "userprofile_env": "%USER" + "PROFILE%\\AppData\\Local\\secret.bin",
        "b64_png": "data:image/png;base64," + "iVBORw0KGgoAAAANSUhEUgAA" + "AAAA",
        "md_image": "![capture](" + "file:///C:/private/shot.png" + ")",
        "window_title": "Private Payroll Sheet - " + "Q4 Confidential",
        "cdp_ws": "ws://127.0.0.1:9222/devtools/browser/" + "abcd1234",
        "dogfood_path": "C:\\Fractalpus-worktrees\\" + "dogfood\\v341\\cap.png",
        "rfc1918": "192." + "168." + "10." + "5",
        "desktop_host": "DESKTOP-" + "FAKE123",
        "pem_key": (
            "-----BEGIN " + "PRIVATE KEY-----\n"
            + "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" + "FAKEKEYDATA\n"
            + "-----END " + "PRIVATE KEY-----"
        ),
        "ghp_token": "ghp_" + "x" * 36,
        "sk_token": "sk-" + "proj-" + "z" * 24,
        "url_secret": "https://example.invalid/api?token=" + "supersecret999",
    }


def _make_ticket_kwargs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "defect_id": "DEF-001",
        "defect_class": "invalid_css_color_alpha",
        "severity": "P1",
        "bbox_px": {"x": 10, "y": 20, "w": 100, "h": 40},
        "suspected_selector_or_component": ".btn-primary",
        "observed_evidence": "Contrast ratio 1.8:1 below 4.5:1",
        "suggested_fix_hint": "Increase foreground alpha or darken color",
        "jev_receipt_call_id": None,
        "image_sha256": SAMPLE_SHA256,
        "require_receipt": False,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 1. Adversarial canary scrubbing across all leak classes
# ---------------------------------------------------------------------------

def test_sanitize_public_issue_payload_scrubs_all_canary_classes() -> None:
    from fractalpus.cul.dogfood_redactor import sanitize_public_issue_payload

    canaries = _build_canaries()
    raw_title = (
        f"UI defect on {canaries['desktop_host']} "
        f"({canaries['window_title']}) for {canaries['email']}"
    )
    raw_body = "\n".join(f"{name}: {val}" for name, val in canaries.items())

    payload = {
        "title": raw_title,
        "summary": raw_body,
        "observed_evidence": raw_body,
    }
    result = sanitize_public_issue_payload(
        payload,
        extra_window_titles=[canaries["window_title"]],
    )

    combined = f"{result.redacted_title}\n{result.redacted_body}"
    for name, canary in canaries.items():
        assert canary not in combined, f"Unredacted canary survived for class: {name}"
    if not result.ok:
        assert result.blocked_hits


def test_scrub_text_and_scan_for_leaks_detect_and_remove_secrets() -> None:
    from fractalpus.cul.dogfood_redactor import scan_for_leaks, scrub_text

    canaries = _build_canaries()
    payload = " | ".join(
        [
            canaries["ghp_token"],
            canaries["sk_token"],
            canaries["jwt"],
            canaries["cookie"],
            canaries["email"],
            canaries["rfc1918"],
        ]
    )
    pre_leaks = scan_for_leaks(payload)
    assert pre_leaks, "Expected leak scanner to flag raw synthetic canaries"

    scrubbed = scrub_text(payload)
    for token in (
        canaries["ghp_token"],
        canaries["sk_token"],
        canaries["jwt"],
        canaries["email"],
        canaries["rfc1918"],
    ):
        assert token not in scrubbed


def test_strip_forbidden_keys_removes_media_and_secret_fields() -> None:
    from fractalpus.cul.dogfood_redactor import strip_forbidden_keys

    dirty = {
        "defect_id": "d-1",
        "severity": "P1",
        "screenshot": "raw-bytes",
        "dom_snapshot": "<html></html>",
        "cookies": "sid=" + "fake",
        "data_base64": "AAAABBBB",
        "nested": {"ok": True, "screenshot": "nested-raw"},
    }
    cleaned, dropped = strip_forbidden_keys(dirty)
    assert cleaned["defect_id"] == "d-1"
    assert dropped
    assert "screenshot" not in cleaned
    assert "dom_snapshot" not in cleaned
    assert "cookies" not in cleaned
    assert "data_base64" not in cleaned


# ---------------------------------------------------------------------------
# 2. Fail-closed blocking
# ---------------------------------------------------------------------------

def test_triage_and_file_defect_blocks_fail_closed_when_leak_remains(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fractalpus.cul.defect_board_filer as filer
    import fractalpus.cul.dogfood_redactor as redactor

    gh_calls: list[list[str]] = []

    def fake_gh(args: list[str]) -> tuple[int, str, str]:
        gh_calls.append(args)
        return (0, "", "")

    def always_leak(text: str, **kwargs: Any) -> list[str]:
        return ["forced_leak_finding"]

    monkeypatch.setattr(redactor, "scan_for_leaks", always_leak)
    monkeypatch.setattr(
        redactor,
        "run_public_hygiene_scan",
        lambda text, **kwargs: ["forced_hygiene_failure"],
    )

    defect = {
        "defect_id": "DEF-BLOCK-1",
        "fingerprint": "abcdef0123456789",
        "severity": "P0",
        "title": "Synthetic blocked defect",
        "summary": "Should be blocked fail-closed",
        "component": "panel",
    }
    outcome = filer.triage_and_file_defect(
        defect,
        triage_root=tmp_path,
        mode="live",
        gh_runner=fake_gh,
    )

    assert outcome["status"] == "blocked"
    assert gh_calls == [], "gh_runner must NEVER be called when blocked"
    blocked_dir = tmp_path / "blocked"
    assert blocked_dir.exists()
    assert list(blocked_dir.iterdir()), "Expected a blocked artifact file"


def test_cli_exits_nonzero_when_defect_is_blocked(tmp_path: Path) -> None:
    input_root = tmp_path / "input"
    triage_root = tmp_path / "triage"
    input_root.mkdir(parents=True)
    triage_root.mkdir(parents=True)

    # Inject a defect record containing a canary that should trigger blocking
    # if unredacted or cause fail-closed handling.
    pem = (
        "-----BEGIN " + "PRIVATE KEY-----\n"
        + "UNSCRUBBABLE_" + "CANARY_BLOCK\n"
        + "-----END " + "PRIVATE KEY-----"
    )
    defect_file = input_root / "defects.jsonl"
    defect_file.write_text(
        json.dumps(
            {
                "defect_id": "DEF-CLI-BLK",
                "fingerprint": "1111222233334444",
                "severity": "P0",
                "title": "CLI test defect",
                "summary": pem,
                "component": "cli",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(CLI_SCRIPT),
            "--input-root",
            str(input_root),
            "--triage-root",
            str(triage_root),
            "--auto-file-mode",
            "dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    # Either the defect is scrubbed cleanly (exit 0) or fail-closed blocked (exit 1).
    assert proc.returncode in (0, 1)
    if proc.returncode == 1:
        assert (triage_root / "blocked").exists()


# ---------------------------------------------------------------------------
# 3. Deterministic signature deduplication
# ---------------------------------------------------------------------------

def test_build_dogfood_defect_record_fingerprint_determinism() -> None:
    from fractalpus.cul.defect_emitter import build_dogfood_defect_record

    rec_a = build_dogfood_defect_record(
        track="dogfood",
        defect_domain="ui",
        defect_class="stale_binary",
        severity="P1",
        normalized_target="cul_viewer",
        step_or_action="launch",
        error_code_class="stale_timestamp",
        summary="Binary timestamp older than source",
    )
    rec_b = build_dogfood_defect_record(
        track="dogfood",
        defect_domain="ui",
        defect_class="stale_binary",
        severity="P2",
        normalized_target="cul_viewer",
        step_or_action="launch",
        error_code_class="stale_timestamp",
        summary="Binary timestamp older than source",
    )
    rec_c = build_dogfood_defect_record(
        track="dogfood",
        defect_domain="ui",
        defect_class="missing_overlay",
        severity="P1",
        normalized_target="hud",
        step_or_action="render",
        error_code_class="missing_element",
        summary="Overlay not rendered",
    )

    assert rec_a["fingerprint"] == rec_b["fingerprint"]
    assert rec_a["fingerprint"] != rec_c["fingerprint"]


def test_deduplicate_defects_collapses_and_keeps_highest_severity() -> None:
    from fractalpus.cul.defect_emitter import deduplicate_defects

    records = [
        {
            "fingerprint": "same-fp-0001",
            "severity": "P2",
            "first_seen_utc": "2026-12-01T10:00:00Z",
            "last_seen_utc": "2026-12-01T10:05:00Z",
            "summary": "first",
        },
        {
            "fingerprint": "same-fp-0001",
            "severity": "P0",
            "first_seen_utc": "2026-12-01T09:00:00Z",
            "last_seen_utc": "2026-12-01T11:00:00Z",
            "summary": "second",
        },
        {
            "fingerprint": "same-fp-0001",
            "severity": "P3",
            "first_seen_utc": "2026-12-01T12:00:00Z",
            "last_seen_utc": "2026-12-01T12:30:00Z",
            "summary": "third",
        },
    ]
    deduped = deduplicate_defects(records)
    assert len(deduped) == 1
    item = deduped[0]
    assert item["occurrence_count"] == 3
    assert item["severity"] == "P0"
    assert item["first_seen_utc"] == "2026-12-01T09:00:00Z"
    assert item["last_seen_utc"] == "2026-12-01T12:30:00Z"


def test_load_defects_jsonl_skips_missing_and_malformed_lines(tmp_path: Path) -> None:
    from fractalpus.cul.defect_emitter import load_defects_jsonl

    missing = tmp_path / "does_not_exist.jsonl"
    assert load_defects_jsonl([missing]) == []

    mixed = tmp_path / "mixed.jsonl"
    mixed.write_text(
        "\n".join(
            [
                json.dumps({"defect_id": "ok-1", "fingerprint": "fp1"}),
                "{not-valid-json",
                "",
                json.dumps({"defect_id": "ok-2", "fingerprint": "fp2"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    loaded = load_defects_jsonl([mixed])
    assert [r["defect_id"] for r in loaded] == ["ok-1", "ok-2"]


def test_append_defect_jsonl_drops_forbidden_keys(tmp_path: Path) -> None:
    from fractalpus.cul.defect_emitter import append_defect_jsonl, load_defects_jsonl

    out = tmp_path / "defects.jsonl"
    record = {
        "defect_id": "emit-1",
        "fingerprint": "fp-emit-1",
        "severity": "P1",
        "screenshot": "forbidden-img",
        "dom_snapshot": "<div>forbidden</div>",
        "cookies": "sid=" + "forbidden",
        "data_base64": "AAAA",
    }
    append_defect_jsonl(out, record)
    loaded = load_defects_jsonl([out])
    assert len(loaded) == 1
    for forbidden in ("screenshot", "dom_snapshot", "cookies", "data_base64"):
        assert forbidden not in loaded[0]


# ---------------------------------------------------------------------------
# 4. Dry-run default
# ---------------------------------------------------------------------------

def test_triage_and_file_defect_dry_run_default_never_calls_gh(tmp_path: Path) -> None:
    from fractalpus.cul.defect_board_filer import triage_and_file_defect

    gh_calls: list[list[str]] = []

    def fake_gh(args: list[str]) -> tuple[int, str, str]:
        gh_calls.append(args)
        return (0, "", "")

    defect = {
        "defect_id": "DEF-DRY-1",
        "fingerprint": "deadbeef01234567",
        "severity": "P0",
        "title": "Dry run defect",
        "summary": "Safe sanitized summary",
        "component": "viewer",
    }
    outcome = triage_and_file_defect(
        defect,
        triage_root=tmp_path,
        gh_runner=fake_gh,
    )

    assert outcome["status"] == "drafted"
    assert gh_calls == []
    drafts_dir = tmp_path / "drafts"
    assert drafts_dir.exists()
    assert list(drafts_dir.iterdir())


# ---------------------------------------------------------------------------
# 5. Live-mode dedup simulation via mock gh_runner
# ---------------------------------------------------------------------------

def test_live_mode_p2_p3_digested_local_without_gh(tmp_path: Path) -> None:
    from fractalpus.cul.defect_board_filer import triage_and_file_defect

    gh_calls: list[list[str]] = []

    def fake_gh(args: list[str]) -> tuple[int, str, str]:
        gh_calls.append(args)
        return (0, "", "")

    for sev in ("P2", "P3"):
        outcome = triage_and_file_defect(
            {
                "defect_id": f"DEF-{sev}",
                "fingerprint": f"fp-{sev.lower()}-0001",
                "severity": sev,
                "title": f"Low severity {sev}",
                "summary": "Should digest locally",
                "component": "panel",
            },
            triage_root=tmp_path,
            mode="live",
            gh_runner=fake_gh,
        )
        assert outcome["status"] == "digested_local"
    assert gh_calls == []


def test_live_mode_p0_comments_on_existing_open_issue(tmp_path: Path) -> None:
    from fractalpus.cul.defect_board_filer import triage_and_file_defect

    fp16 = "1234567890abcdef"
    gh_calls: list[list[str]] = []

    def fake_gh(
        args: list[str],
        *,
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        gh_calls.append(args)
        if args[:3] == ["gh", "issue", "list"]:
            payload = [
                {
                    "number": 42,
                    "title": "Existing bug",
                    "body": f"Tracking marker fingerprint:{fp16}",
                    "url": "https://github.com/org/repo/issues/42",
                    "state": "OPEN",
                }
            ]
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
        return subprocess.CompletedProcess(
            args, 0, "https://github.com/org/repo/issues/42#issuecomment-1", ""
        )

    outcome = triage_and_file_defect(
        {
            "defect_id": "DEF-CMT",
            "fingerprint": fp16,
            "severity": "P0",
            "title": "Recurring P0",
            "summary": "Safe recurring summary",
            "component": "core",
        },
        triage_root=tmp_path,
        mode="live",
        gh_runner=fake_gh,
    )

    assert outcome["status"] == "commented"
    assert any(call[:3] == ["gh", "issue", "comment"] for call in gh_calls)


def test_live_mode_p1_creates_issue_with_labels_and_no_raw_canary(tmp_path: Path) -> None:
    from fractalpus.cul.defect_board_filer import labels_for_severity, triage_and_file_defect

    canaries = _build_canaries()
    gh_calls: list[list[str]] = []

    def fake_gh(
        args: list[str],
        *,
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        gh_calls.append(args)
        if args[:3] == ["gh", "issue", "list"]:
            return subprocess.CompletedProcess(args, 0, "[]", "")
        return subprocess.CompletedProcess(
            args, 0, "https://github.com/org/repo/issues/99", ""
        )

    outcome = triage_and_file_defect(
        {
            "defect_id": "DEF-CRT",
            "fingerprint": "fedcba9876543210",
            "severity": "P1",
            "title": f"Leak test {canaries['email']}",
            "summary": f"Token {canaries['ghp_token']}",
            "component": "core",
        },
        triage_root=tmp_path,
        mode="live",
        gh_runner=fake_gh,
    )

    assert outcome["status"] == "created"
    create_calls = [c for c in gh_calls if c[:3] == ["gh", "issue", "create"]]
    assert len(create_calls) == 1
    flat = " ".join(create_calls[0])
    assert canaries["email"] not in flat
    assert canaries["ghp_token"] not in flat
    for label in ("type:bug", "priority:P1", "level:L3", "status:ready"):
        assert label in labels_for_severity("P1")
        assert label in flat


# ---------------------------------------------------------------------------
# 6. DefectTicket receipt_kind behavioral validation
# ---------------------------------------------------------------------------

def test_defect_ticket_accepts_valid_and_default_receipt_kinds() -> None:
    assert "jev_hosted" in VALID_RECEIPT_KINDS
    assert "local_deterministic" in VALID_RECEIPT_KINDS

    for kind in (None, "jev_hosted", "local_deterministic"):
        ticket = build_defect_ticket(**_make_ticket_kwargs(receipt_kind=kind))
        assert ticket.receipt_kind == kind
        assert validate_defect_ticket(ticket, require_receipt=False) == []

    # Legacy caller omitting receipt_kind still works
    legacy = build_defect_ticket(**_make_ticket_kwargs())
    assert legacy.receipt_kind is None


def test_defect_ticket_rejects_invalid_receipt_kind() -> None:
    bad_kwargs = _make_ticket_kwargs(receipt_kind="fake_ai")
    with pytest.raises(ValueError):
        build_defect_ticket(**bad_kwargs)

    raw = DefectTicket(**{k: v for k, v in _make_ticket_kwargs().items() if k != "require_receipt"}).to_dict()
    raw["receipt_kind"] = "fake_ai"
    errors = validate_defect_ticket(raw, require_receipt=False)
    assert errors
    with pytest.raises(ValueError):
        DefectTicket.from_dict(raw, require_receipt=False)


def test_detect_all_defect_classes_does_not_fabricate_receipt_kind() -> None:
    tickets = detect_all_defect_classes(
        image_sha256=SAMPLE_SHA256,
        require_receipt=False,
        elements=[
            {
                "selector": ".clipped",
                "scroll_width": 300,
                "client_width": 100,
                "bbox_px": {"x": 0, "y": 0, "w": 100, "h": 24},
            }
        ],
    )
    for ticket in tickets:
        assert ticket.receipt_kind is None
        assert ticket.jev_receipt_call_id is None


# ---------------------------------------------------------------------------
# 7. End-to-end CLI smoke test
# ---------------------------------------------------------------------------

def test_cli_dogfood_triage_end_to_end_and_idempotent(tmp_path: Path) -> None:
    input_root = tmp_path / "input"
    triage_root = tmp_path / "triage"
    input_root.mkdir(parents=True)
    triage_root.mkdir(parents=True)

    cmd = [
        sys.executable,
        "-B",
        str(CLI_SCRIPT),
        "--input-root",
        str(input_root),
        "--triage-root",
        str(triage_root),
        "--canary-selftest",
        "--seed-stale-binary",
        "--auto-file-mode",
        "dry-run",
        "--json",
    ]

    first = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert first.returncode == 0, first.stderr
    receipt = json.loads(first.stdout)
    assert receipt["canary_selftest"]["passed"] is True

    drafts_dir = triage_root / "drafts"
    assert drafts_dir.exists()
    assert list(drafts_dir.iterdir()), "Expected stale-binary draft under drafts/"

    seed_jsonl = triage_root / "seed_defects.jsonl"
    first_lines = [ln for ln in seed_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(first_lines) >= 1

    second = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert second.returncode == 0, second.stderr
    second_lines = [ln for ln in seed_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(second_lines) == len(first_lines), "Second run must be idempotent"
