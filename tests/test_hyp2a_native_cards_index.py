"""Native Blood S0 cards_index_s0 contract tests (HYP-2A #9628)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "cards_index_s0"
LOCATOR = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"


def _find_blood_exe() -> str | None:
    if not LOCATOR.is_file():
        return None
    proc = subprocess.run(
        [sys.executable, "-B", str(LOCATOR), "--tool", "blood"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if proc.returncode != 0:
        return None
    candidate = proc.stdout.strip().splitlines()
    if not candidate:
        return None
    exe = Path(candidate[-1].strip())
    return str(exe) if exe.is_file() else None


def _find_release_binary() -> Path | None:
    for candidate in (
        CRATE_DIR / "cards_index_s0.exe",
        CRATE_DIR / "cards_index_s0",
        CRATE_DIR / "target" / "release" / "cards_index_s0.exe",
        CRATE_DIR / "target" / "release" / "cards_index_s0",
    ):
        if candidate.is_file():
            return candidate
    return None


def _run_cards_index(
    args: list[str],
    tmp_path: Path,
) -> subprocess.CompletedProcess[str]:
    release_bin = _find_release_binary()
    if release_bin is not None:
        return subprocess.run(
            [str(release_bin), *args],
            cwd=str(CRATE_DIR),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    blood_exe = _find_blood_exe()
    if blood_exe is None:
        pytest.skip("Blood toolchain not available")
    iso_db = tmp_path / "blood_iso_db"
    return subprocess.run(
        [blood_exe, "--db", str(iso_db), "run", "--", *args],
        cwd=str(CRATE_DIR),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _require_blood_or_binary() -> None:
    if _find_release_binary() is None and _find_blood_exe() is None:
        pytest.skip("Blood toolchain and release binary not available")


def _seed_shifts_dir(shifts_dir: Path) -> None:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    # Active card
    (shifts_dir / "cid-c.json").write_text(
        json.dumps({"conversation_id": "cid-c", "level": "L1", "status": "active"}),
        encoding="utf-8",
    )
    # Done but unretired (UTF-8 BOM)
    bom_payload = json.dumps(
        {"conversation_id": "cid-a", "level": "L3", "status": "active", "done_present": True}
    )
    (shifts_dir / "cid-a.json").write_bytes(b"\xef\xbb\xbf" + bom_payload.encode("utf-8"))
    # Stale unretired card
    (shifts_dir / "cid-b.json").write_text(
        json.dumps({"conversation_id": "cid-b", "level": "L2", "status": "STALE"}),
        encoding="utf-8",
    )
    # Retired card with done_present=True (must NOT appear in retire-index)
    (shifts_dir / "cid-d.json").write_text(
        json.dumps({"conversation_id": "cid-d", "level": "L3", "status": "retired", "done_present": True}),
        encoding="utf-8",
    )
    # Corrupt JSON (must increment corrupt and not crash)
    (shifts_dir / "cid-bad.json").write_text("{corrupt-json", encoding="utf-8")
    # Non-card sidecars (must be ignored)
    (shifts_dir / "notes.txt").write_text("not a card", encoding="utf-8")
    (shifts_dir / "index.json").write_text(json.dumps({"ignore": True}), encoding="utf-8")
    (shifts_dir / ".hidden.json").write_text(json.dumps({"ignore": True}), encoding="utf-8")
    (shifts_dir / "subdir").mkdir()


def test_cards_index_summary_and_sorted_entries(tmp_path: Path) -> None:
    _require_blood_or_binary()
    shifts_dir = tmp_path / "shifts"
    _seed_shifts_dir(shifts_dir)

    proc = _run_cards_index(["cards-index", "--dir", str(shifts_dir), "--json"], tmp_path)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is True
    assert payload["engine"] == "cards_index_s0"
    assert payload["total"] == 5
    summary = payload["summary"]
    assert summary["active"] == 1
    assert summary["retired"] == 1
    assert summary["stale"] == 1
    assert summary["corrupt"] == 1
    assert summary["done_unretired"] == 1
    entries = payload["entries"]
    assert [e["conversation_id"] for e in entries] == ["cid-a", "cid-b", "cid-c", "cid-d"]
    assert entries[0]["done_present"] is True
    assert entries[1]["status"] == "stale"
    assert entries[2]["status"] == "active"
    assert entries[3]["status"] == "retired"


def test_retire_index_only_unretired_candidates_sorted(tmp_path: Path) -> None:
    _require_blood_or_binary()
    shifts_dir = tmp_path / "shifts"
    _seed_shifts_dir(shifts_dir)

    proc = _run_cards_index(["retire-index", "--dir", str(shifts_dir), "--json"], tmp_path)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is True
    assert payload["engine"] == "cards_index_s0"
    assert payload["count"] == 2
    assert payload["candidates"] == ["cid-a", "cid-b"]


def test_cards_index_health_subcommand(tmp_path: Path) -> None:
    _require_blood_or_binary()
    proc = _run_cards_index(["health"], tmp_path)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is True
    assert payload["package"] == "cards_index_s0"
    assert payload["engine"] == "cards_index_s0"
    assert payload["unsafe_free"] is True
