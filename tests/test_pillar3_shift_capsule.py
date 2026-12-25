"""Tests for fractalpus.shift_capsule (Pillar 3: Shift Capsule v1)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus import shift_capsule, storage_io
from fractalpus.shift_capsule import (
    MAX_CAPSULE_CHARS,
    SCHEMA_VERSION,
    ShiftCapsuleV1,
    _combined_digest,
    _hash_file,
    build_shift_capsule,
    load_shift_capsule,
    render_capsule_injection,
    save_shift_capsule,
    verify_shift_capsule,
)


def _fixed_now() -> datetime:
    return datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _write_two_files(tmp_path: Path) -> tuple[Path, Path]:
    sub = tmp_path / "pkg"
    sub.mkdir(parents=True, exist_ok=True)
    f_a = sub / "alpha.py"
    f_b = sub / "beta.py"
    f_a.write_text("ALPHA = 1\n", encoding="utf-8")
    f_b.write_text("BETA = 2\n", encoding="utf-8")
    return f_a, f_b


def test_build_and_verify_fresh_capsule(tmp_path: Path) -> None:
    f_a, f_b = _write_two_files(tmp_path)
    now = _fixed_now()

    cap = build_shift_capsule(
        scope_id="scope-1",
        wave_id="wave-1",
        git_head_sha="abc123def456",
        covered_files=[f_a, f_b],
        base_dir=tmp_path,
        verified_receipts=[
            {"cmd": "pytest tests/a.py", "exit_code": 0, "depends_on": [f_a]},
            {"cmd": "pytest tests/b.py", "exit_code": 0, "depends_on": [f_b]},
        ],
        invariants=[
            {"text": "ALPHA stays 1", "depends_on": [f_a]},
            {"text": "BETA stays 2", "depends_on": [f_b]},
        ],
        blackboard_pointers=["board#10", "board#11"],
        ttl_seconds=3600,
        now=now,
    )

    assert cap.schema_version == SCHEMA_VERSION
    assert cap.freshness_status == "fresh"
    assert cap.stale_files == []
    assert list(cap.covered_files_sha256.keys()) == ["pkg/alpha.py", "pkg/beta.py"]
    assert cap.combined_digest == _combined_digest(cap.covered_files_sha256)

    digest_a, size_a = _hash_file(f_a)
    assert digest_a == storage_io.sha256_file(f_a)
    assert size_a == f_a.stat().st_size

    verified = verify_shift_capsule(cap, base_dir=tmp_path, now=now + timedelta(seconds=10))
    assert verified.freshness_status == "fresh"
    assert verified.stale_files == []
    assert all(not r["stale"] for r in verified.verified_receipts)
    assert all(not i["stale"] for i in verified.invariants)


def test_combined_digest_matches_manifest_format_and_list_or_dict(tmp_path: Path) -> None:
    f_a, f_b = _write_two_files(tmp_path)
    sha_a, _ = _hash_file(f_a)
    sha_b, _ = _hash_file(f_b)

    from_dict = _combined_digest({"pkg/beta.py": sha_b, "pkg/alpha.py": sha_a})
    from_list = _combined_digest(
        [
            {"path": r"pkg\beta.py", "sha256": sha_b},
            {"path": "pkg/alpha.py", "sha256": sha_a},
        ]
    )
    assert from_dict == from_list
    assert len(from_dict) == 64


def test_posix_path_normalization_across_backslashes(tmp_path: Path) -> None:
    f_a, f_b = _write_two_files(tmp_path)
    now = _fixed_now()

    cap = build_shift_capsule(
        scope_id="scope-win",
        wave_id="wave-win",
        git_head_sha="deadbeef",
        covered_files=[r"pkg\alpha.py", r"pkg\beta.py"],
        base_dir=tmp_path,
        verified_receipts=[
            {"cmd": "pytest alpha", "exit_code": 0, "depends_on": [r"pkg\alpha.py"]},
        ],
        invariants=[
            {"text": "inv alpha", "depends_on": [r"pkg\alpha.py"]},
        ],
        now=now,
    )

    assert "pkg/alpha.py" in cap.covered_files_sha256
    assert "pkg/beta.py" in cap.covered_files_sha256
    assert all("\\" not in k for k in cap.covered_files_sha256)
    assert cap.verified_receipts[0]["depends_on"] == ["pkg/alpha.py"]
    assert cap.invariants[0]["depends_on"] == ["pkg/alpha.py"]

    f_a.write_text("ALPHA = 999\n", encoding="utf-8")
    verified = verify_shift_capsule(cap, base_dir=tmp_path, now=now)
    assert verified.freshness_status == "partial_stale"
    assert verified.stale_files == ["pkg/alpha.py"]
    assert verified.verified_receipts[0]["stale"] is True
    assert verified.invariants[0]["stale"] is True


def test_gate1_tampered_schema_and_missing_required_fields(tmp_path: Path) -> None:
    f_a, _ = _write_two_files(tmp_path)
    now = _fixed_now()
    cap = build_shift_capsule(
        scope_id="s",
        wave_id="w",
        git_head_sha="h",
        covered_files=[f_a],
        base_dir=tmp_path,
        now=now,
    )

    bad_schema = cap.to_dict()
    bad_schema["schema_version"] = "wrong/v99"
    assert verify_shift_capsule(bad_schema, base_dir=tmp_path, now=now).freshness_status == "tampered"

    missing_field = cap.to_dict()
    del missing_field["git_head_sha"]
    assert verify_shift_capsule(missing_field, base_dir=tmp_path, now=now).freshness_status == "tampered"

    malformed = cap.to_dict()
    malformed["max_chars"] = "not-an-int"
    assert verify_shift_capsule(malformed, base_dir=tmp_path, now=now).freshness_status == "tampered"


def test_gate2_tampered_body_field_detected(tmp_path: Path) -> None:
    f_a, _ = _write_two_files(tmp_path)
    now = _fixed_now()
    cap = build_shift_capsule(
        scope_id="s",
        wave_id="w",
        git_head_sha="h",
        covered_files=[f_a],
        base_dir=tmp_path,
        invariants=[{"text": "safe invariant", "depends_on": [f_a]}],
        now=now,
    )

    tampered = cap.to_dict()
    tampered["invariants"][0]["text"] = "injected invariant"
    res = verify_shift_capsule(tampered, base_dir=tmp_path, now=now)
    assert res.freshness_status == "tampered"

    tampered_scope = cap.to_dict()
    tampered_scope["scope_id"] = "evil-scope"
    assert verify_shift_capsule(tampered_scope, base_dir=tmp_path, now=now).freshness_status == "tampered"


def test_gate3_expired_capsule_detected(tmp_path: Path) -> None:
    f_a, _ = _write_two_files(tmp_path)
    now = _fixed_now()
    cap = build_shift_capsule(
        scope_id="s",
        wave_id="w",
        git_head_sha="h",
        covered_files=[f_a],
        base_dir=tmp_path,
        ttl_seconds=60,
        now=now,
    )

    still_valid = verify_shift_capsule(cap, base_dir=tmp_path, now=now + timedelta(seconds=60))
    assert still_valid.freshness_status == "fresh"

    expired = verify_shift_capsule(cap, base_dir=tmp_path, now=now + timedelta(seconds=61))
    assert expired.freshness_status == "expired"


def test_gate4_combined_digest_mismatch_detected(tmp_path: Path) -> None:
    f_a, _ = _write_two_files(tmp_path)
    now = _fixed_now()
    cap = build_shift_capsule(
        scope_id="s",
        wave_id="w",
        git_head_sha="h",
        covered_files=[f_a],
        base_dir=tmp_path,
        now=now,
    )

    data = cap.to_dict()
    data["combined_digest"] = "0" * 64
    # Recompute capsule_id so Gate 2 passes and Gate 4 specifically catches combined_digest mismatch.
    body = shift_capsule._capsule_body_from_mapping(data)
    data["capsule_id"] = storage_io.sha256_canonical(body)

    res = verify_shift_capsule(data, base_dir=tmp_path, now=now)
    assert res.freshness_status == "tampered"


def test_gate5_partial_stale_flips_only_dependent_entries(tmp_path: Path) -> None:
    f_a, f_b = _write_two_files(tmp_path)
    now = _fixed_now()

    cap = build_shift_capsule(
        scope_id="s",
        wave_id="w",
        git_head_sha="h",
        covered_files=[f_a, f_b],
        base_dir=tmp_path,
        verified_receipts=[
            {"cmd": "pytest a", "exit_code": 0, "depends_on": [f_a]},
            {"cmd": "pytest b", "exit_code": 0, "depends_on": [f_b]},
            {"cmd": "pytest both", "exit_code": 0, "depends_on": [f_a, f_b]},
        ],
        invariants=[
            {"text": "inv a", "depends_on": [f_a]},
            {"text": "inv b", "depends_on": [f_b]},
        ],
        now=now,
    )

    # Modify ONLY alpha.py.
    f_a.write_text("ALPHA = 42\n", encoding="utf-8")

    verified = verify_shift_capsule(cap, base_dir=tmp_path, now=now)
    assert verified.freshness_status == "partial_stale"
    assert verified.stale_files == ["pkg/alpha.py"]

    by_cmd = {r["cmd"]: r["stale"] for r in verified.verified_receipts}
    assert by_cmd == {"pytest a": True, "pytest b": False, "pytest both": True}

    by_inv = {i["text"]: i["stale"] for i in verified.invariants}
    assert by_inv == {"inv a": True, "inv b": False}

    # Re-verifying the already partial_stale capsule must still pass Gate 2 (mutable stale flags excluded from body).
    reverified = verify_shift_capsule(verified, base_dir=tmp_path, now=now)
    assert reverified.freshness_status == "partial_stale"
    assert reverified.stale_files == ["pkg/alpha.py"]


def test_missing_covered_file_marks_stale(tmp_path: Path) -> None:
    f_a, f_b = _write_two_files(tmp_path)
    now = _fixed_now()

    cap = build_shift_capsule(
        scope_id="s",
        wave_id="w",
        git_head_sha="h",
        covered_files=[f_a, f_b],
        base_dir=tmp_path,
        verified_receipts=[
            {"cmd": "pytest a", "exit_code": 0, "depends_on": [f_a]},
            {"cmd": "pytest b", "exit_code": 0, "depends_on": [f_b]},
        ],
        invariants=[
            {"text": "inv a", "depends_on": [f_a]},
            {"text": "inv b", "depends_on": [f_b]},
        ],
        now=now,
    )

    f_b.unlink()

    verified = verify_shift_capsule(cap, base_dir=tmp_path, now=now)
    assert verified.freshness_status == "partial_stale"
    assert verified.stale_files == ["pkg/beta.py"]
    assert verified.verified_receipts[0]["stale"] is False
    assert verified.verified_receipts[1]["stale"] is True
    assert verified.invariants[0]["stale"] is False
    assert verified.invariants[1]["stale"] is True


def test_save_and_load_roundtrip(tmp_path: Path) -> None:
    f_a, f_b = _write_two_files(tmp_path)
    now = _fixed_now()
    cap = build_shift_capsule(
        scope_id="roundtrip",
        wave_id="w7",
        git_head_sha="1234567890abcdef",
        covered_files=[f_a, f_b],
        base_dir=tmp_path,
        verified_receipts=[{"cmd": "pytest", "exit_code": 0, "depends_on": [f_a]}],
        invariants=[{"text": "atomically persisted", "depends_on": [f_b]}],
        blackboard_pointers=["board#42"],
        now=now,
    )

    out_path = tmp_path / "capsule.json"
    save_shift_capsule(out_path, cap)
    assert out_path.is_file()

    loaded = load_shift_capsule(out_path)
    assert isinstance(loaded, ShiftCapsuleV1)
    assert loaded == cap
    assert verify_shift_capsule(loaded, base_dir=tmp_path, now=now).freshness_status == "fresh"


def test_render_capsule_injection_hard_cap_enforced(tmp_path: Path) -> None:
    f_a, f_b = _write_two_files(tmp_path)
    now = _fixed_now()

    huge_invariants = [
        {"text": f"invariant-{idx}: " + ("X" * 200), "depends_on": [f_a]}
        for idx in range(25)
    ]
    huge_receipts = [
        {"cmd": f"cmd-{idx} " + ("Y" * 180), "exit_code": 0, "depends_on": [f_b]}
        for idx in range(25)
    ]
    huge_pointers = [f"board#{idx}-" + ("Z" * 120) for idx in range(25)]

    cap = build_shift_capsule(
        scope_id="huge-scope",
        wave_id="wave-99",
        git_head_sha="abcdef1234567890",
        covered_files=[f_a, f_b],
        base_dir=tmp_path,
        verified_receipts=huge_receipts,
        invariants=huge_invariants,
        blackboard_pointers=huge_pointers,
        max_chars=MAX_CAPSULE_CHARS,
        now=now,
    )

    rendered_default = render_capsule_injection(cap)
    assert len(rendered_default) <= MAX_CAPSULE_CHARS
    assert "status=fresh" in rendered_default
    assert "huge-scope" in rendered_default

    rendered_tight = render_capsule_injection(cap, max_chars=250)
    assert len(rendered_tight) <= 250

    cap_small = build_shift_capsule(
        scope_id="small",
        wave_id="w1",
        git_head_sha="abc",
        covered_files=[f_a],
        base_dir=tmp_path,
        invariants=huge_invariants,
        max_chars=180,
        now=now,
    )
    rendered_cap_bound = render_capsule_injection(cap_small, max_chars=MAX_CAPSULE_CHARS)
    assert len(rendered_cap_bound) <= 180

    assert render_capsule_injection(cap, max_chars=0) == ""


def test_oversized_first_invariant_does_not_starve_subsequent_or_receipts(tmp_path: Path) -> None:
    f_a, _ = _write_two_files(tmp_path)
    now = _fixed_now()

    cap = build_shift_capsule(
        scope_id="starve-check",
        wave_id="w2",
        git_head_sha="abcdef123456",
        covered_files=[f_a],
        base_dir=tmp_path,
        verified_receipts=[{"cmd": "pytest tests/ok.py", "exit_code": 0, "depends_on": [f_a]}],
        invariants=[
            {"text": "A" * 10000, "depends_on": [f_a]},
            {"text": "MUST_NOT_DROP", "depends_on": [f_a]},
        ],
        now=now,
    )

    assert len(cap.invariants[0]["text"]) < 10000
    assert len(cap.invariants[0]["text"]) <= shift_capsule._MAX_ITEM_CHARS

    rendered = render_capsule_injection(cap)
    assert len(rendered) <= MAX_CAPSULE_CHARS
    assert "MUST_NOT_DROP" in rendered
    assert "receipts:" in rendered
    assert "pytest tests/ok.py" in rendered


def test_max_chars_clamped_to_max_capsule_chars_everywhere(tmp_path: Path) -> None:
    f_a, _ = _write_two_files(tmp_path)
    now = _fixed_now()

    cap = build_shift_capsule(
        scope_id="clamp-check",
        wave_id="w3",
        git_head_sha="123456abcdef",
        covered_files=[f_a],
        base_dir=tmp_path,
        verified_receipts=[{"cmd": "pytest " + ("R" * 100), "exit_code": 0, "depends_on": [f_a]}],
        invariants=[{"text": f"inv-{i} " + ("X" * 200), "depends_on": [f_a]} for i in range(25)],
        blackboard_pointers=["P" * 10000],
        max_chars=10000,
        now=now,
    )

    assert cap.max_chars == MAX_CAPSULE_CHARS
    assert len(cap.blackboard_pointers[0]) <= shift_capsule._MAX_ITEM_CHARS

    rendered = render_capsule_injection(cap, max_chars=10000)
    assert len(rendered) <= MAX_CAPSULE_CHARS


def test_from_dict_missing_freshness_status_is_not_fresh() -> None:
    empty = ShiftCapsuleV1.from_dict({})
    assert empty.freshness_status != "fresh"
    assert empty.freshness_status == "tampered"

    invalid = ShiftCapsuleV1.from_dict({"freshness_status": "unknown"})
    assert invalid.freshness_status == "tampered"
