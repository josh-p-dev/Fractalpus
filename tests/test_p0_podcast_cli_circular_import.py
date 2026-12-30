"""Regression tests for circular import between podcast.pipeline and humanizer (#5495)."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def test_podcast_probe_tts_cli_exits_zero_and_emits_valid_json() -> None:
    """Fresh subprocess `python -B -m fractalpus.cli podcast probe-tts --json` must succeed."""
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "podcast", "probe-tts", "--json"],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.stderr == "", f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)
    assert "providers" in payload
    expected_rc = 0 if payload.get("available") else 1
    assert proc.returncode == expected_rc, f"rc={proc.returncode} payload={payload!r}"


@pytest.mark.parametrize(
    "import_stmt",
    [
        "import fractalpus.podcast.pipeline; import fractalpus.humanizer",
        "import fractalpus.humanizer; import fractalpus.podcast.pipeline",
    ],
)
def test_podcast_pipeline_and_humanizer_import_in_either_order(import_stmt: str) -> None:
    """Both import orders must succeed in a fresh interpreter with zero ImportError."""
    proc = subprocess.run(
        [sys.executable, "-B", "-c", import_stmt],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"stmt={import_stmt!r}\nstderr={proc.stderr!r}"
