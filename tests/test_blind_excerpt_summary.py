"""Standalone tests for scripts/blind_excerpt.py --summary compact output flag."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.blind_excerpt import (
    create_blind_excerpt,
    finalize_review,
    purge_expired,
    redact_excerpt,
)

SCRIPT_PATH = REPO_ROOT / "scripts" / "blind_excerpt.py"


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_summary_text_mode_create(tmp_path: Path) -> None:
    """--summary emits a single compact line without excerpt or sha256 verbosity."""
    queue = tmp_path / "queue.json"
    proc = _run_cli(
        "create",
        "--text",
        "hello alice@example.com sk-1234567890",
        "--queue",
        str(queue),
        "--review-id",
        "br_test01",
        "--summary",
    )
    assert proc.returncode == 0, proc.stderr
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1
    line = lines[0]
    assert "[blind_excerpt] action=create" in line
    assert "status=pending" in line
    assert "review_id=br_test01" in line
    assert "excerpt_purged=False" in line
    assert "redacted_len=" in line
    assert "excerpt_sha256" not in line
    assert "alice@example.com" not in line
    assert "sk-1234567890" not in line


def test_summary_json_mode_create_and_finalize(tmp_path: Path) -> None:
    """--summary --json emits compact single-line JSON with exact subset of keys."""
    queue = tmp_path / "queue.json"
    proc_create = _run_cli(
        "create",
        "--text",
        "sample excerpt",
        "--queue",
        str(queue),
        "--review-id",
        "br_test02",
        "--summary",
        "--json",
    )
    assert proc_create.returncode == 0, proc_create.stderr
    lines = [line for line in proc_create.stdout.splitlines() if line.strip()]
    assert len(lines) == 1
    raw = lines[0]
    data = json.loads(raw)
    assert set(data.keys()) == {
        "action",
        "status",
        "review_id",
        "excerpt_purged",
        "redacted_len",
    }
    assert data["action"] == "create"
    assert data["status"] == "pending"
    assert data["review_id"] == "br_test02"
    assert "excerpt" not in data
    assert "excerpt_sha256" not in data

    proc_fin = _run_cli(
        "finalize",
        "--review-id",
        "br_test02",
        "--queue",
        str(queue),
        "--verdict",
        "approved",
        "--summary",
        "--json",
    )
    assert proc_fin.returncode == 0, proc_fin.stderr
    fin_lines = [line for line in proc_fin.stdout.splitlines() if line.strip()]
    assert len(fin_lines) == 1
    fin_data = json.loads(fin_lines[0])
    assert fin_data["action"] == "finalize"
    assert fin_data["status"] == "finalized"
    assert fin_data["verdict"] == "approved"
    assert fin_data["excerpt_purged"] is True


def test_default_output_includes_full_fields(tmp_path: Path) -> None:
    """Without --summary, full fields (excerpt, excerpt_sha256) remain emitted."""
    queue = tmp_path / "queue.json"
    proc = _run_cli(
        "create",
        "--text",
        "hello world",
        "--queue",
        str(queue),
        "--review-id",
        "br_full01",
        "--json",
    )
    assert proc.returncode == 0, proc.stderr
    assert "\n" in proc.stdout.strip()
    data = json.loads(proc.stdout)
    assert data["review_id"] == "br_full01"
    assert data["excerpt"] == "hello world"
    assert "excerpt_sha256" in data
    assert "metadata" in data


def test_library_api_backward_compatible(tmp_path: Path) -> None:
    """Public library API remains 100% backward compatible."""
    queue = tmp_path / "queue.json"
    redacted = redact_excerpt("contact bob@example.com")
    assert "[REDACTED_EMAIL]" in redacted
    entry = create_blind_excerpt(
        "secret sk-abcdef123456",
        queue_path=queue,
        review_id="br_lib01",
        now=1000.0,
    )
    assert entry["status"] == "pending"
    assert "[REDACTED_SECRET]" in entry["excerpt"]
    finalized = finalize_review("br_lib01", queue_path=queue, now=1001.0)
    assert finalized["status"] == "finalized"
    assert finalized["excerpt_purged"] is True
    assert purge_expired(queue_path=queue, now=5000.0) == 0
