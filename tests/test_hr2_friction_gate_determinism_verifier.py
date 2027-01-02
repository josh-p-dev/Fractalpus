"""Unit and integration tests for RSI friction-gate determinism verifier (HR-2)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.rsi.friction_gate_determinism_verifier import (
    DeterminismVerificationReport,
    canonicalize_gate_spec,
    compute_gate_specs_digest,
    validate_reason_and_expiry,
    verify_gate_outputs_determinism,
    verify_gate_synthesis_determinism,
    verify_scar_compilation_determinism,
)
from fractalpus.rsi.friction_gate_synthesizer import PreMergeGateSpec


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> Path:
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")
    return path


def _make_gate(**overrides: object) -> PreMergeGateSpec:
    defaults: dict[str, object] = {
        "gate_id": "gate-wheel_import_drift-abc123def456",
        "family": "wheel_import_drift",
        "reason": "Prevent recurring wheel import drift.",
        "created_at_utc": "2026-12-01T00:00:00Z",
        "expires_at_utc": "2026-12-20T00:00:00Z",
        "expires_after_waves": 5,
        "created_wave": 1,
        "status": "active",
        "superseded_by": None,
        "evidence_count": 2,
        "mast_tags": ("FM-1.1", "FM-2.1"),
        "target_globs": ("fractalpus/**/*.py", "tests/**/*.py"),
        "check_kind": "wheel_import_drift",
        "check_config": {},
    }
    defaults.update(overrides)
    return PreMergeGateSpec(**defaults)  # type: ignore[arg-type]


def test_synthesis_determinism_repeated_single_run(tmp_path: Path) -> None:
    events = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "message": "from scripts.old_tool import run failed in wheel build",
                "mast_tag": "FM-1.1",
                "timestamp_utc": "2026-12-10T01:00:00Z",
            },
            {
                "message": "from scripts.old_tool import run failed in wheel build",
                "mast_tag": "FM-1.1",
                "timestamp_utc": "2026-12-10T02:00:00Z",
            },
        ],
    )
    report = verify_gate_synthesis_determinism(
        [[events]],
        now_utc="2026-12-12T00:00:00Z",
        min_occurrences=2,
        expiry_days=14,
        expiry_waves=5,
        current_wave=1,
    )
    assert isinstance(report, DeterminismVerificationReport)
    assert report.passed
    assert report.determinism_matches
    assert report.reason_expiry_valid
    assert len(report.run_digests) == 2
    assert report.run_digests[0] == report.run_digests[1] == report.digest
    assert report.gate_count >= 1


def test_synthesis_determinism_permuted_sources_and_dict_key_orders(tmp_path: Path) -> None:
    row_a = {
        "message": "stale lock contention on .ops/run.lock",
        "mast_tag": "FM-1.4",
        "timestamp_utc": "2026-12-10T01:00:00Z",
        "target_globs": ["**/*.lock"],
    }
    row_b = {
        "target_globs": ["**/*.json"],
        "timestamp_utc": "2026-12-10T02:00:00Z",
        "mast_tag": "FM-2.3",
        "message": "nul byte corruption \\x00 in state.json",
    }
    f1 = _write_jsonl(tmp_path / "a.jsonl", [row_a, row_b])
    f2 = _write_jsonl(tmp_path / "b.jsonl", [row_b, row_a])

    report = verify_gate_synthesis_determinism(
        [[f1, f2], [f2, f1]],
        now_utc="2026-12-12T00:00:00Z",
        min_occurrences=2,
        current_wave=2,
    )
    assert report.passed
    assert report.determinism_matches
    assert report.reason_expiry_valid
    assert report.run_digests[0] == report.run_digests[1]


def test_scar_compilation_determinism_permuted_and_reordered_keys() -> None:
    scar_1 = {
        "scar_id": "scar-001",
        "claim": "from scripts.helper import x caused wheel import drift",
        "file_scope": ["fractalpus/a.py", "fractalpus/b.py"],
        "recurrence_count": 3,
        "metadata": {"mast_tag": "FM-1.1"},
    }
    scar_2 = {
        "metadata": {"mast_tag": "FM-1.4"},
        "recurrence_count": 2,
        "file_scope": ["**/*.lock"],
        "claim": "stale lock contention on dispatch.lock",
        "scar_id": "scar-002",
    }
    report = verify_scar_compilation_determinism(
        [[scar_1, scar_2], [scar_2, scar_1]],
        now_utc="2026-12-12T00:00:00Z",
        min_recurrence=2,
        expiry_days=14,
        expiry_waves=5,
        current_wave=1,
    )
    assert report.passed
    assert report.determinism_matches
    assert report.reason_expiry_valid
    assert report.gate_count == 2


def test_canonicalize_and_digest_ignore_volatile_and_order() -> None:
    g1 = {
        "gate_id": "g-1",
        "family": "nul_corruption",
        "reason": "Guard NUL corruption.",
        "expires_at_utc": "2026-12-30T00:00:00Z",
        "expires_after_waves": 5,
        "mast_tags": ["FM-2.1", "FM-1.1"],
        "target_globs": ["b.json", "a.json"],
        "elapsed_ms": 1.25,
    }
    g2 = {
        "target_globs": ["a.json", "b.json"],
        "mast_tags": ["FM-1.1", "FM-2.1"],
        "elapsed_ms": 99.75,
        "expires_after_waves": 5,
        "expires_at_utc": "2026-12-30T00:00:00+00:00",
        "reason": "Guard NUL corruption.",
        "family": "nul_corruption",
        "gate_id": "g-1",
    }
    c1 = canonicalize_gate_spec(g1)
    c2 = canonicalize_gate_spec(g2)
    assert "elapsed_ms" not in c1
    assert c1 == c2
    assert compute_gate_specs_digest([g1]) == compute_gate_specs_digest([g2])


@pytest.mark.parametrize(
    "field_name,drift_value",
    [
        ("gate_id", "gate-wheel_import_drift-different"),
        ("reason", "Drifted reason text."),
        ("target_globs", ("other/**/*.py",)),
        ("evidence_count", 99),
        ("expires_at_utc", "2026-12-25T00:00:00Z"),
    ],
)
def test_non_deterministic_drift_detected(field_name: str, drift_value: object) -> None:
    base = _make_gate()
    drifted = _make_gate(**{field_name: drift_value})
    report = verify_gate_outputs_determinism(
        [[base], [drifted]],
        now_utc="2026-12-10T00:00:00Z",
        current_wave=1,
    )
    assert not report.passed
    assert not report.determinism_matches
    assert any(f.code == "non_deterministic_output" for f in report.findings)


def test_validate_reason_and_expiry_cases() -> None:
    now = "2026-12-10T00:00:00Z"

    # Valid PreMergeGateSpec and valid mapping using expires_at alias.
    ok_res = validate_reason_and_expiry(
        [
            _make_gate(),
            {
                "gate_id": "g-alias",
                "reason": "Valid reason via expires_at alias.",
                "expires_at": "2026-12-20T00:00:00Z",
            },
        ],
        now_utc=now,
        current_wave=2,
    )
    assert ok_res.valid
    assert ok_res.invalid_gates == 0

    # Missing reason and blank reason.
    missing_reason = validate_reason_and_expiry(
        [{"gate_id": "g-no-reason", "expires_at_utc": "2026-12-20T00:00:00Z"}],
        now_utc=now,
    )
    assert not missing_reason.valid
    assert any(f.code == "missing_reason" for f in missing_reason.findings)

    blank_reason = validate_reason_and_expiry(
        [{"gate_id": "g-blank", "reason": "   \t  ", "expires_at_utc": "2026-12-20T00:00:00Z"}],
        now_utc=now,
    )
    assert not blank_reason.valid
    assert any(f.code == "blank_reason" for f in blank_reason.findings)

    # Missing both expiry fields.
    no_exp = validate_reason_and_expiry(
        [{"gate_id": "g-no-exp", "reason": "Has reason but no expiry."}],
        now_utc=now,
    )
    assert not no_exp.valid
    assert any(f.code == "missing_expiry" for f in no_exp.findings)

    # Malformed timestamp.
    bad_ts = validate_reason_and_expiry(
        [{"gate_id": "g-bad-ts", "reason": "Valid reason.", "expires_at_utc": "not-a-date"}],
        now_utc=now,
    )
    assert not bad_ts.valid
    assert any(f.code == "malformed_expiry" for f in bad_ts.findings)

    # Expired timestamp (<= now_utc).
    exp_ts = validate_reason_and_expiry(
        [{"gate_id": "g-exp-ts", "reason": "Valid reason.", "expires_at_utc": now}],
        now_utc=now,
    )
    assert not exp_ts.valid
    assert any(f.code == "expired_gate" for f in exp_ts.findings)

    # Expired wave budget.
    exp_wave = validate_reason_and_expiry(
        [
            {
                "gate_id": "g-exp-wave",
                "reason": "Valid reason.",
                "created_wave": 1,
                "expires_after_waves": 3,
            }
        ],
        now_utc=now,
        current_wave=4,
    )
    assert not exp_wave.valid
    assert any(f.code == "expired_gate" for f in exp_wave.findings)

    # Invalid / unbounded expires_after_waves.
    for bad_waves, expected_code in [
        (0, "unbounded_expiry"),
        (-1, "unbounded_expiry"),
        (True, "invalid_waves"),
        ("5", "invalid_waves"),
    ]:
        res = validate_reason_and_expiry(
            [
                {
                    "gate_id": "g-bad-waves",
                    "reason": "Valid reason.",
                    "expires_after_waves": bad_waves,
                }
            ],
            now_utc=now,
        )
        assert not res.valid
        assert any(f.code == expected_code for f in res.findings)

    # require_timestamp catches wave-only gate.
    wave_only = validate_reason_and_expiry(
        [{"gate_id": "g-wave-only", "reason": "Valid reason.", "expires_after_waves": 5}],
        now_utc=now,
        require_timestamp=True,
    )
    assert not wave_only.valid
    assert any(f.code == "missing_expiry" for f in wave_only.findings)

    # Non-mapping entry handled gracefully.
    invalid_entry = validate_reason_and_expiry(["not-a-gate"], now_utc=now)  # type: ignore[list-item]
    assert not invalid_entry.valid
    assert invalid_entry.invalid_gates == 1
    assert any(f.code == "invalid_gate_spec" for f in invalid_entry.findings)


def test_public_hygiene_unsanitized_text_detected() -> None:
    fake_token = "gh" + "p_" + "x" * 20
    local_path = "C:" + "\\Users\\" + "alice" + "\\secret.txt"
    res = validate_reason_and_expiry(
        [
            {
                "gate_id": f"gate-{fake_token}",
                "reason": f"Leak at {local_path}",
                "expires_at_utc": "2026-12-20T00:00:00Z",
            }
        ],
        now_utc="2026-12-10T00:00:00Z",
        check_public_hygiene=True,
    )
    assert not res.valid
    assert sum(1 for f in res.findings if f.code == "unsanitized_text") == 2
    for finding in res.findings:
        assert fake_token not in finding.gate_id
        assert fake_token not in finding.message
        assert "alice" not in finding.message


def test_report_serialization_and_format_text() -> None:
    report = verify_gate_outputs_determinism(
        [[_make_gate()]],
        now_utc="2026-12-10T00:00:00Z",
        current_wave=1,
    )
    data = report.to_dict()
    assert data["passed"] is True
    assert data["determinism_matches"] is True
    assert data["reason_expiry_valid"] is True
    assert data["gate_count"] == 1
    assert isinstance(data["digest"], str) and len(data["digest"]) == 64

    text = report.format_text()
    assert "Gate Determinism Verification: PASS" in text
    assert report.digest in text
    assert "ETA" not in text


def test_cli_verify_determinism_live_entrypoint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fractalpus.commands import rsi_gate_synth_cmd

    events = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "message": "from scripts.old_tool import run failed in wheel build",
                "mast_tag": "FM-1.1",
                "timestamp_utc": "2026-12-10T01:00:00Z",
            },
            {
                "message": "from scripts.old_tool import run failed in wheel build",
                "mast_tag": "FM-1.1",
                "timestamp_utc": "2026-12-10T02:00:00Z",
            },
        ],
    )
    rc = rsi_gate_synth_cmd.main(
        [
            "verify-determinism",
            "--source",
            str(events),
            "--now-utc",
            "2026-12-12T00:00:00Z",
            "--strict",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["determinism_matches"] is True
    assert payload["reason_expiry_valid"] is True
    assert payload["gate_count"] >= 1
    assert len(payload["digest"]) == 64

    bad_gates = tmp_path / "bad_gates.json"
    bad_gates.write_text(
        json.dumps(
            {
                "gates": [
                    {
                        "gate_id": "gate-expired",
                        "family": "wheel_import_drift",
                        "reason": "Expired test gate.",
                        "created_at_utc": "2026-11-01T00:00:00Z",
                        "expires_at_utc": "2026-12-01T00:00:00Z",
                        "expires_after_waves": 5,
                        "created_wave": 0,
                        "status": "active",
                        "evidence_count": 2,
                        "mast_tags": ["FM-1.1"],
                        "target_globs": ["**/*.py"],
                        "check_kind": "wheel_import_drift",
                        "check_config": {},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    rc_bad = rsi_gate_synth_cmd.main(
        [
            "verify-determinism",
            "--gates-file",
            str(bad_gates),
            "--now-utc",
            "2026-12-12T00:00:00Z",
            "--strict",
            "--json",
        ]
    )
    assert rc_bad == 1
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["passed"] is False
    assert bad_payload["reason_expiry_valid"] is False
    assert any(f["code"] == "expired_gate" for f in bad_payload["findings"])


def test_close_wave_runtime_seam_verifies_synthesized_gates(tmp_path: Path) -> None:
    import argparse

    from fractalpus.bus.close_wave import _verify_synthesized_gates_determinism

    ops_dir = tmp_path / ".ops"
    rsi_dir = ops_dir / "rsi"
    rsi_dir.mkdir(parents=True)
    gates_file = rsi_dir / "synthesized_gates.json"
    gates_file.write_text(
        json.dumps(
            {
                "gates": [
                    {
                        "gate_id": "gate-active",
                        "family": "wheel_import_drift",
                        "reason": "Active wave closeout gate.",
                        "created_at_utc": "2026-12-01T00:00:00Z",
                        "expires_at_utc": "2099-01-01T00:00:00Z",
                        "expires_after_waves": 5,
                        "created_wave": 0,
                        "status": "active",
                        "evidence_count": 2,
                        "mast_tags": ["FM-1.1"],
                        "target_globs": ["**/*.py"],
                        "check_kind": "wheel_import_drift",
                        "check_config": {},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    args = argparse.Namespace(wave="wave-test", repo_root=str(tmp_path), ops_dir=str(ops_dir), dry_run=True)
    res = _verify_synthesized_gates_determinism(args)
    assert res["ok"] is True
    assert res["passed"] is True
    assert res["gate_count"] == 1
    assert len(res["digest"]) == 64
