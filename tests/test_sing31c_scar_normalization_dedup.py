"""Behavioral and adversarial tests for SING-31C (#9835) scar normalization, categorization, and recall dedup."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.graveyard_cells.recall import (
    bi_temporal_scar_recall,
    deduplicate_scars,
    query_graveyard_recall,
    scar_normalized_signature,
)
from fractalpus.graveyard_cells.scar_store import (
    classify_scar_category,
    compute_scar_fingerprint,
    normalize_scar_text,
    record_graveyard_scar,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
_FAKE_SHA256 = "sha256:" + ("b" * 64)


def _synth_win_wt(name: str) -> str:
    drive = "Z" + ":" + "\\"
    return f"{drive}Workspace-wt-{name}"


def _synth_posix_wt(name: str) -> str:
    return "/tmp" + f"/repo-wt-{name}"


def test_ingest_normalizes_ephemeral_worktree_boilerplate_and_categorizes(tmp_path: Path) -> None:
    gy_path = tmp_path / ".ops" / "graveyard.jsonl"
    cases = [
        (
            (
                f"Set-Location -LiteralPath '{_synth_win_wt('sniper-a')}' -ErrorAction Stop "
                "$env:PYTHONPATH = (Get-Location).Path; pytest -q tests/test_alpha.py"
            ),
            "pytest",
            "pytest -q tests/test_alpha.py",
        ),
        (
            (
                f"Set-Location -LiteralPath '{_synth_win_wt('sniper-b')}' -ErrorAction Stop; "
                "$env:PYTHONPATH = (Get-Location).Path ruff check fractalpus/core.py"
            ),
            "ruff",
            "ruff check fractalpus/core.py",
        ),
        (
            (
                f"Set-Location -LiteralPath '{_synth_win_wt('sniper-c')}' -ErrorAction Stop "
                "gh pr view 1234 --json state"
            ),
            "gh",
            "gh pr view 1234 --json state",
        ),
        (
            (
                f"Set-Location -LiteralPath '{_synth_posix_wt('sniper-d')}'; "
                "git push origin HEAD:main non-fast-forward"
            ),
            "git",
            "git push origin HEAD:main non-fast-forward",
        ),
        (
            (
                f"Set-Location -LiteralPath '{_synth_win_wt('sniper-e')}' -ErrorAction Stop "
                "SyntaxError: invalid syntax in parser.py"
            ),
            "compile",
            "SyntaxError: invalid syntax in parser.py",
        ),
    ]

    for idx, (raw_summary, expected_cat, expected_signal) in enumerate(cases):
        rec = record_graveyard_scar(
            tmp_path,
            summary=raw_summary,
            trust_tier="receipt_verified",
            falsifying_receipt=_FAKE_SHA256,
            category="unknown" if idx % 2 == 0 else "",
            graveyard_path=gy_path,
        )
        assert rec["category"] == expected_cat
        assert rec["category"] != "unknown"
        assert "Set-Location" not in rec["summary"]
        assert "-ErrorAction Stop" not in rec["summary"]
        assert "$env:PYTHONPATH" not in rec["summary"]
        assert "-wt-sniper-" not in rec["summary"]
        assert expected_signal in rec["summary"]
        assert rec["summary"] == rec["symptom_pattern"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("pytest -q tests/test_mod.py FAILED", "pytest"),
        ("ruff check src/app.py", "ruff"),
        ("gh issue comment 9835 --body ok", "gh"),
        ("fatal: not a git repository", "git"),
        ("SyntaxError: unexpected EOF", "compile"),
        ("ModuleNotFoundError: No module named 'foo'", "import"),
        ("RuntimeError: event loop is closed", "runtime"),
        ("mysterious unclassifiable blurb", "unknown"),
    ],
)
def test_classify_scar_category_covers_all_categories(text: str, expected: str) -> None:
    assert classify_scar_category(text) == expected
    assert classify_scar_category(text, existing_category="unknown") == expected
    assert classify_scar_category(text, existing_category="custom_cat") == "custom_cat"


def test_normalize_scar_text_replaces_inline_worktree_paths_with_token() -> None:
    inline = f"FAILED reading {_synth_win_wt('alpha-99')}/fractalpus/mod.py"
    norm = normalize_scar_text(inline)
    assert "<worktree>" in norm
    assert "-wt-alpha-99" not in norm
    assert "mod.py" in norm

    pure_boilerplate = f"Set-Location -LiteralPath '{_synth_win_wt('only-wt')}' -ErrorAction Stop"
    assert normalize_scar_text(pure_boilerplate) == "<worktree>"

    fp_a = compute_scar_fingerprint(
        "manual",
        f"Set-Location -LiteralPath '{_synth_win_wt('one')}' -ErrorAction Stop; "
        "$env:PYTHONPATH = (Get-Location).Path pytest -q tests/test_same.py",
    )
    fp_b = compute_scar_fingerprint(
        "manual",
        f"Set-Location -LiteralPath '{_synth_posix_wt('two')}'; "
        "pytest -q tests/test_same.py",
    )
    assert fp_a == fp_b


def test_recall_deduplicates_legacy_and_fresh_scars_preserving_metadata(tmp_path: Path) -> None:
    gy_path = tmp_path / ".ops" / "graveyard.jsonl"
    gy_path.parent.mkdir(parents=True, exist_ok=True)

    # Seed legacy unnormalized raw scars written directly to JSONL with distinct IDs/timestamps/severities.
    legacy_records = [
        {
            "scar_id": "scar-legacy-1",
            "id": "scar-legacy-1",
            "source": "manual",
            "category": "unknown",
            "severity": "P2",
            "antibody_state": "active",
            "status": "active",
            "trust_tier": "receipt_verified",
            "receipt_verified": True,
            "falsifying_receipt": _FAKE_SHA256,
            "summary": (
                f"Set-Location -LiteralPath '{_synth_win_wt('old-a')}' -ErrorAction Stop "
                "$env:PYTHONPATH = (Get-Location).Path pytest -q tests/test_dup.py"
            ),
            "symptom_pattern": (
                f"Set-Location -LiteralPath '{_synth_win_wt('old-a')}' -ErrorAction Stop "
                "$env:PYTHONPATH = (Get-Location).Path pytest -q tests/test_dup.py"
            ),
            "hit_count": 2,
            "created_utc": "2026-01-10T00:00:00Z",
            "last_seen_utc": "2026-01-11T00:00:00Z",
        },
        {
            "scar_id": "scar-legacy-2",
            "id": "scar-legacy-2",
            "source": "manual",
            "category": "unknown",
            "severity": "P0",
            "antibody_state": "active",
            "status": "active",
            "trust_tier": "receipt_verified",
            "receipt_verified": True,
            "falsifying_receipt": _FAKE_SHA256,
            "summary": (
                f"Set-Location -LiteralPath '{_synth_posix_wt('old-b')}'; "
                "pytest -q tests/test_dup.py"
            ),
            "symptom_pattern": (
                f"Set-Location -LiteralPath '{_synth_posix_wt('old-b')}'; "
                "pytest -q tests/test_dup.py"
            ),
            "hit_count": 1,
            "created_utc": "2026-02-05T00:00:00Z",
            "last_seen_utc": "2026-02-06T00:00:00Z",
        },
        {
            "scar_id": "scar-legacy-3",
            "id": "scar-legacy-3",
            "source": "manual",
            "category": "unknown",
            "severity": "P1",
            "antibody_state": "active",
            "status": "active",
            "trust_tier": "receipt_verified",
            "receipt_verified": True,
            "falsifying_receipt": _FAKE_SHA256,
            "summary": "ModuleNotFoundError: No module named 'missing_dep'",
            "symptom_pattern": "ModuleNotFoundError: No module named 'missing_dep'",
            "hit_count": 1,
            "created_utc": "2026-03-01T00:00:00Z",
            "last_seen_utc": "2026-03-01T00:00:00Z",
        },
    ]
    with gy_path.open("w", encoding="utf-8") as fh:
        for item in legacy_records:
            fh.write(json.dumps(item) + "\n")

    # Add a fresh ingested scar matching the legacy pytest scar.
    fresh_rec = record_graveyard_scar(
        tmp_path,
        summary=(
            f"Set-Location -LiteralPath '{_synth_win_wt('fresh-c')}' -ErrorAction Stop "
            "$env:PYTHONPATH = (Get-Location).Path; pytest -q tests/test_dup.py"
        ),
        severity="P2",
        trust_tier="receipt_verified",
        falsifying_receipt=_FAKE_SHA256,
        timestamp_utc="2026-04-01T12:00:00Z",
        last_seen_utc="2026-04-01T12:00:00Z",
        graveyard_path=gy_path,
    )

    result = query_graveyard_recall(tmp_path, graveyard_path=gy_path)
    verified = result["verified_dead_ends"]
    assert len(verified) == 2

    by_cat = {item["category"]: item for item in verified}
    assert set(by_cat) == {"pytest", "import"}

    pytest_scar = by_cat["pytest"]
    assert pytest_scar["summary"] == "pytest -q tests/test_dup.py"
    assert "-wt-" not in pytest_scar["summary"]
    assert pytest_scar["severity"] == "P0"
    assert pytest_scar["occurrence_count"] == 4  # legacy 2 + legacy 1 + fresh 1
    assert pytest_scar["last_seen_utc"] == max(
        "2026-01-11T00:00:00Z",
        "2026-02-06T00:00:00Z",
        fresh_rec["last_seen_utc"],
        fresh_rec["created_utc"],
    )
    assert len(pytest_scar.get("duplicate_ids") or []) == 2

    # bi_temporal_scar_recall also deduplicates cleanly.
    bt = bi_temporal_scar_recall(tmp_path, graveyard_path=gy_path, include_rollup=False, limit=10)
    assert len(bt["verified_dead_ends"]) == 2
    assert len(bt["active_index_scars"]) <= 2

    # Direct helper signature parity.
    assert scar_normalized_signature(legacy_records[0]) == scar_normalized_signature(legacy_records[1])
    assert len(deduplicate_scars(legacy_records[:2])) == 1


def test_cold_isolated_import_has_no_circular_imports() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import fractalpus.graveyard_cells.scar_store, fractalpus.graveyard_cells.recall",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
