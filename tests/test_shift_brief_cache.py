"""CLI tests for scripts/shift_brief_cache.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "shift_brief_cache.py"


def _run_cli(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        cwd=cwd,
    )


def _write_sample_files(tmp_path: Path) -> tuple[Path, Path]:
    a = tmp_path / "alpha.md"
    b = tmp_path / "beta.md"
    a.write_text("alpha content\n", encoding="utf-8")
    b.write_text("beta content\n", encoding="utf-8")
    return a, b


def test_compute_digest_deterministic_order_and_duplicates(tmp_path: Path) -> None:
    a, b = _write_sample_files(tmp_path)

    r1 = _run_cli(["compute", str(a), str(b)], cwd=tmp_path)
    r2 = _run_cli(["compute", str(a), str(b)], cwd=tmp_path)
    r_rev = _run_cli(["compute", str(b), str(a)], cwd=tmp_path)
    r_dup = _run_cli(["compute", str(b), str(a), str(a)], cwd=tmp_path)

    assert r1.returncode == 0, r1.stderr
    assert r2.returncode == 0, r2.stderr
    assert r_rev.returncode == 0, r_rev.stderr
    assert r_dup.returncode == 0, r_dup.stderr

    p1 = json.loads(r1.stdout)
    p2 = json.loads(r2.stdout)
    p_rev = json.loads(r_rev.stdout)
    p_dup = json.loads(r_dup.stdout)

    assert p1["digest"] == p2["digest"]
    assert p1["digest"] == p_rev["digest"]
    assert p1["digest"] == p_dup["digest"]
    assert p1["files"] == p_rev["files"] == p_dup["files"]


def test_compute_out_writes_valid_schema_and_sorted_files(tmp_path: Path) -> None:
    a, b = _write_sample_files(tmp_path)
    cache_path = tmp_path / "cache.json"

    res = _run_cli(["compute", "--out", str(cache_path), str(b), str(a)], cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    assert cache_path.is_file()

    data = json.loads(cache_path.read_text(encoding="utf-8"))
    assert data["schema"] == "shift_brief_cache/v1"
    assert isinstance(data["digest"], str) and data["digest"]
    files = data["files"]
    assert isinstance(files, list) and len(files) == 2

    paths = [entry["path"] for entry in files]
    assert paths == sorted(paths)
    for entry in files:
        assert set(entry.keys()) >= {"path", "sha256", "bytes"}
        assert isinstance(entry["sha256"], str) and len(entry["sha256"]) == 64
        assert isinstance(entry["bytes"], int) and entry["bytes"] > 0


def test_check_hit_when_unchanged(tmp_path: Path) -> None:
    a, b = _write_sample_files(tmp_path)
    cache_path = tmp_path / "cache.json"

    comp = _run_cli(["compute", "--out", str(cache_path), str(a), str(b)], cwd=tmp_path)
    assert comp.returncode == 0, comp.stderr

    chk = _run_cli(["check", "--cache", str(cache_path), str(a), str(b)], cwd=tmp_path)
    assert chk.returncode == 0, chk.stderr
    payload = json.loads(chk.stdout)
    assert payload["status"] == "hit"


def test_check_miss_when_file_content_changes(tmp_path: Path) -> None:
    a, b = _write_sample_files(tmp_path)
    cache_path = tmp_path / "cache.json"

    comp = _run_cli(["compute", "--out", str(cache_path), str(a), str(b)], cwd=tmp_path)
    assert comp.returncode == 0, comp.stderr

    a.write_text("alpha content modified\n", encoding="utf-8")

    chk = _run_cli(["check", "--cache", str(cache_path), str(a), str(b)], cwd=tmp_path)
    assert chk.returncode == 1
    payload = json.loads(chk.stdout)
    assert payload["status"] == "miss"
    assert "changed" in payload and len(payload["changed"]) >= 1


def test_check_miss_when_file_added_to_inputs(tmp_path: Path) -> None:
    a, b = _write_sample_files(tmp_path)
    c = tmp_path / "gamma.md"
    c.write_text("gamma content\n", encoding="utf-8")
    cache_path = tmp_path / "cache.json"

    comp = _run_cli(["compute", "--out", str(cache_path), str(a), str(b)], cwd=tmp_path)
    assert comp.returncode == 0, comp.stderr

    chk = _run_cli(
        ["check", "--cache", str(cache_path), str(a), str(b), str(c)],
        cwd=tmp_path,
    )
    assert chk.returncode == 1
    payload = json.loads(chk.stdout)
    assert payload["status"] == "miss"
    assert "changed" in payload and len(payload["changed"]) >= 1


def test_check_miss_when_file_removed_from_inputs(tmp_path: Path) -> None:
    a, b = _write_sample_files(tmp_path)
    cache_path = tmp_path / "cache.json"

    comp = _run_cli(["compute", "--out", str(cache_path), str(a), str(b)], cwd=tmp_path)
    assert comp.returncode == 0, comp.stderr

    chk = _run_cli(["check", "--cache", str(cache_path), str(a)], cwd=tmp_path)
    assert chk.returncode == 1
    payload = json.loads(chk.stdout)
    assert payload["status"] == "miss"
    assert "changed" in payload and len(payload["changed"]) >= 1


def test_check_miss_when_input_file_missing_on_disk(tmp_path: Path) -> None:
    a, b = _write_sample_files(tmp_path)
    cache_path = tmp_path / "cache.json"

    comp = _run_cli(["compute", "--out", str(cache_path), str(a), str(b)], cwd=tmp_path)
    assert comp.returncode == 0, comp.stderr

    b.unlink()

    chk = _run_cli(["check", "--cache", str(cache_path), str(a), str(b)], cwd=tmp_path)
    assert chk.returncode == 1
    payload = json.loads(chk.stdout)
    assert payload["status"] == "miss"
    assert "changed" in payload and len(payload["changed"]) >= 1


def test_check_miss_when_cache_file_missing(tmp_path: Path) -> None:
    a, b = _write_sample_files(tmp_path)
    cache_path = tmp_path / "does_not_exist.json"

    chk = _run_cli(["check", "--cache", str(cache_path), str(a), str(b)], cwd=tmp_path)
    assert chk.returncode == 1
    payload = json.loads(chk.stdout)
    assert payload["status"] == "miss"
    assert "changed" in payload


def test_check_miss_when_cache_file_corrupt_json(tmp_path: Path) -> None:
    a, b = _write_sample_files(tmp_path)
    cache_path = tmp_path / "cache.json"
    cache_path.write_text("{not valid json!!!", encoding="utf-8")

    chk = _run_cli(["check", "--cache", str(cache_path), str(a), str(b)], cwd=tmp_path)
    assert chk.returncode == 1
    payload = json.loads(chk.stdout)
    assert payload["status"] == "miss"
    assert "changed" in payload


def test_compute_missing_input_exits_1_without_traceback(tmp_path: Path) -> None:
    missing = tmp_path / "missing.md"

    res = _run_cli(["compute", str(missing)], cwd=tmp_path)
    assert res.returncode == 1
    assert "Traceback" not in res.stderr
    assert "Traceback" not in res.stdout
