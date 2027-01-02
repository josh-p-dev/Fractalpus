"""Behavioral tests for BH-4A (#9464): Cross-Family Adversarial Arena Engine."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.arena import cross_family_challenger as arena
from fractalpus.commands import arena_cmd
from fractalpus.rsi.scar_compiler import (
    COMPILED_GUARDS_RELPATH,
    compile_arena_consensus_guards,
)

_SAMPLE_P0_REPORT = """\
Verdict: FAIL

1. [P0] Missing creationflags on subprocess.run in `fractalpus/example.py`
Counterexample:
```python
subprocess.run(["git", "status"])
```

2. [P2] Minor naming suggestion in `fractalpus/example.py`
"""

_SAMPLE_P0_REPORT_CORROBORATED = """\
Verdict: FAIL

1. [P0] Missing creationflags on subprocess.run in `fractalpus/example.py`
Counterexample:
```python
subprocess.run(["git", "status"])
```

2. [P3] Style note about comment formatting
"""

_SAMPLE_P1_UNIQUE = """\
Verdict: FAIL

1. [P1] Unchecked shell invocation in `fractalpus/helper.py`
Counterexample:
```python
subprocess.run(cmd, shell=True)
```
"""


def _fake_completed(
    cmd: list[str],
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
    text: bool = True,
) -> subprocess.CompletedProcess[Any]:
    out: str | bytes = stdout if text else stdout.encode("utf-8")
    err: str | bytes = stderr if text else stderr.encode("utf-8")
    return subprocess.CompletedProcess(
        args=cmd,
        returncode=returncode,
        stdout=out,
        stderr=err,
    )


_FAKE_PROVIDER_PATHS: frozenset[str] = frozenset({"/bin/claude", "/bin/codex"})


def test_parallel_fanout_corroborates_consensus_and_records_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    barrier = threading.Barrier(2, timeout=5.0)
    calls: list[dict[str, Any]] = []
    lock = threading.Lock()

    monkeypatch.setattr(
        arena.shutil,
        "which",
        lambda name: f"/bin/{name}" if name in {"claude", "codex"} else None,
    )

    real_run = subprocess.run

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if not cmd or str(cmd[0]) not in _FAKE_PROVIDER_PATHS:
            return real_run(cmd, **kwargs)
        with lock:
            calls.append({"cmd": list(cmd), "kwargs": dict(kwargs)})
        barrier.wait()
        stdout = (
            _SAMPLE_P0_REPORT
            if "claude" in cmd[0]
            else _SAMPLE_P0_REPORT_CORROBORATED
        )
        return _fake_completed(
            cmd,
            returncode=0,
            stdout=stdout,
            stderr="ok-stderr",
            text=bool(kwargs.get("text")),
        )

    monkeypatch.setattr(arena.subprocess, "run", fake_run)

    result = arena.run_cross_family_arena(
        "Review this diff carefully",
        repo_root=tmp_path,
        compile_scars=True,
        source_pr="#9464",
        wave_id="bh4a-test",
    )

    assert result["ok"] is True
    assert result["degraded"] is False
    assert result["degraded_reasons"] == []
    assert result["providers_attempted"] == ["claude", "codex"]
    assert result["providers_succeeded"] == ["claude", "codex"]
    assert result["consensus_mode"] == "multi_provider"

    assert len(calls) == 2
    for call in calls:
        assert call["kwargs"]["shell"] is False
        assert call["kwargs"]["input"] == "Review this diff carefully"
        assert "Review this diff carefully" not in " ".join(call["cmd"])

    by_provider = {r["provider"]: r for r in result["provider_results"]}
    assert by_provider["claude"]["pool"] == "claude-pool"
    assert by_provider["codex"]["pool"] == "astra-pool"
    for name, expected_stdout in (
        ("claude", _SAMPLE_P0_REPORT),
        ("codex", _SAMPLE_P0_REPORT_CORROBORATED),
    ):
        rec = by_provider[name]
        assert rec["available"] is True
        assert rec["exit_code"] == 0
        assert isinstance(rec["duration_ms"], float)
        assert rec["duration_ms"] >= 0.0
        assert rec["stdout_sha256"] == hashlib.sha256(expected_stdout.encode("utf-8")).hexdigest()
        assert rec["stderr_sha256"] == hashlib.sha256(b"ok-stderr").hexdigest()
        assert "Missing creationflags" in rec["stdout_preview"]
        assert rec["stderr_preview"] == "ok-stderr"
        assert rec["error"] is None
        assert rec["timed_out"] is False

    # P2/P3 must be filtered out completely.
    assert len(result["consensus_findings"]) == 1
    cf = result["consensus_findings"][0]
    assert cf["severity"] == "P0"
    assert cf["consensus"] is True
    assert cf["consensus_mode"] == "multi_provider_corroborated"
    assert cf["providers"] == ["claude", "codex"]

    guards_file = tmp_path / COMPILED_GUARDS_RELPATH
    assert guards_file.is_file()
    guards_doc = json.loads(guards_file.read_text(encoding="utf-8"))
    assert len(guards_doc["guards"]) == 1
    assert guards_doc["guards"][0]["active"] is True


def test_empty_prompt_uses_stdin_devnull(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []
    real_run = subprocess.run
    monkeypatch.setattr(
        arena.shutil,
        "which",
        lambda name: f"/bin/{name}" if name in {"claude", "codex"} else None,
    )

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if not cmd or str(cmd[0]) not in _FAKE_PROVIDER_PATHS:
            return real_run(cmd, **kwargs)
        seen.append(dict(kwargs))
        return _fake_completed(
            cmd,
            returncode=0,
            stdout="Verdict: PASS\n",
            text=bool(kwargs.get("text")),
        )

    monkeypatch.setattr(arena.subprocess, "run", fake_run)

    result = arena.run_cross_family_arena(
        "",
        repo_root=tmp_path,
        providers=["claude"],
        compile_scars=False,
    )
    assert result["ok"] is True
    assert len(seen) == 1
    assert seen[0]["stdin"] is subprocess.DEVNULL
    assert "input" not in seen[0]


@pytest.mark.parametrize("failure_mode", ["missing", "timeout", "nonzero"])
def test_graceful_single_provider_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    real_run = subprocess.run

    def fake_which(name: str) -> str | None:
        if name not in {"claude", "codex"}:
            return None
        if failure_mode == "missing" and name == "codex":
            return None
        return f"/bin/{name}"

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if not cmd or str(cmd[0]) not in _FAKE_PROVIDER_PATHS:
            return real_run(cmd, **kwargs)
        text_mode = bool(kwargs.get("text"))
        if "codex" in cmd[0]:
            if failure_mode == "timeout":
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])
            if failure_mode == "nonzero":
                return _fake_completed(
                    cmd, returncode=2, stdout="", stderr="boom", text=text_mode
                )
        return _fake_completed(
            cmd, returncode=0, stdout=_SAMPLE_P1_UNIQUE, stderr="", text=text_mode
        )

    monkeypatch.setattr(arena.shutil, "which", fake_which)
    monkeypatch.setattr(arena.subprocess, "run", fake_run)

    result = arena.run_cross_family_arena(
        "diff payload",
        repo_root=tmp_path,
        compile_scars=False,
        timeout_seconds=1.5,
    )

    assert result["ok"] is True
    assert result["degraded"] is True
    assert result["providers_attempted"] == ["claude", "codex"]
    assert result["providers_succeeded"] == ["claude"]
    assert any(r.startswith("codex:") for r in result["degraded_reasons"])
    assert result["consensus_mode"] == "degraded_single_provider"

    by_provider = {r["provider"]: r for r in result["provider_results"]}
    if failure_mode == "missing":
        assert by_provider["codex"]["available"] is False
        assert by_provider["codex"]["exit_code"] is None
    elif failure_mode == "timeout":
        assert by_provider["codex"]["timed_out"] is True
    else:
        assert by_provider["codex"]["exit_code"] == 2
        assert by_provider["codex"]["stderr_preview"] == "boom"

    assert len(result["consensus_findings"]) == 1
    finding = result["consensus_findings"][0]
    assert finding["severity"] == "P1"
    assert finding["consensus"] is True
    assert finding["consensus_mode"] == "degraded_single_provider"


def test_jev_scoring_unavailable_and_custom_scorer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("TYPESCRIPT_JEV_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_URL", raising=False)

    unavail = arena.score_findings_with_jev([{"severity": "P0", "title": "bug"}])
    assert unavail["status"] == "unavailable"
    assert unavail["scored_count"] == 0

    skipped = arena.score_findings_with_jev([{"severity": "P0", "title": "bug"}], offline=True)
    assert skipped["status"] == "skipped"

    scored = arena.score_findings_with_jev(
        [{"severity": "P0", "title": "bug"}],
        jev_scorer=lambda items: {
            "status": "scored",
            "scored_count": len(items),
            "scores": [{"title": items[0]["title"], "p_yes": 0.92}],
        },
    )
    assert scored["status"] == "scored"
    assert scored["scored_count"] == 1
    assert scored["scores"][0]["p_yes"] == 0.92


def test_compile_arena_consensus_guards_dry_run_and_write(tmp_path: Path) -> None:
    mixed_findings = [
        {
            "severity": "P0",
            "title": "Missing creationflags on subprocess.run",
            "reason": "Missing creationflags on subprocess.run in fractalpus/example.py",
            "counterexample": 'subprocess.run(["git", "status"])',
            "affected_paths": ["fractalpus/example.py"],
        },
        {
            "severity": "P2",
            "title": "Non-severe cleanup note",
            "reason": "Minor style preference",
            "affected_paths": ["fractalpus/example.py"],
        },
        {
            "severity": "INFO",
            "title": "Informational note",
            "reason": "Just info",
            "affected_paths": ["fractalpus/example.py"],
        },
    ]

    guards_path = tmp_path / COMPILED_GUARDS_RELPATH
    dry = compile_arena_consensus_guards(
        mixed_findings,
        repo_root=tmp_path,
        source_pr="#9464",
        wave_id="bh4a-dry",
        dry_run=True,
    )
    assert dry["dry_run"] is True
    assert dry["severe_input_count"] == 1
    assert dry["skipped_non_severe_count"] == 2
    assert dry["compiled_count"] == 1
    assert dry["persisted_count"] == 0
    assert not guards_path.exists()

    written = compile_arena_consensus_guards(
        mixed_findings,
        repo_root=tmp_path,
        source_pr="#9464",
        wave_id="bh4a-live",
        dry_run=False,
    )
    assert written["dry_run"] is False
    assert written["severe_input_count"] == 1
    assert written["skipped_non_severe_count"] == 2
    assert written["persisted_count"] == 1
    assert guards_path.is_file()
    persisted = json.loads(guards_path.read_text(encoding="utf-8"))
    assert len(persisted["guards"]) == 1
    assert persisted["guards"][0]["severity"] == "P0"


def test_arena_command_spec_and_cli_json_dry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert arena_cmd.COMMAND_SPEC.name == "arena"
    assert arena_cmd.COMMAND_SPEC.handler is arena_cmd.cmd_arena

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    arena_cmd.register_parser(sub)

    real_run = subprocess.run

    monkeypatch.setattr(
        arena.shutil,
        "which",
        lambda name: f"/bin/{name}" if name in {"claude", "codex"} else None,
    )
    monkeypatch.setattr(
        arena.subprocess,
        "run",
        lambda cmd, **kwargs: (
            _fake_completed(
                cmd,
                returncode=0,
                stdout=_SAMPLE_P0_REPORT,
                text=bool(kwargs.get("text")),
            )
            if cmd and str(cmd[0]) in _FAKE_PROVIDER_PATHS
            else real_run(cmd, **kwargs)
        ),
    )

    args = parser.parse_args(
        [
            "arena",
            "--prompt",
            "Check this patch",
            "--repo-root",
            str(tmp_path),
            "--providers",
            "claude,codex",
            "--dry-run",
            "--json",
            "--offline",
        ]
    )
    rc = args.func(args)
    out = capsys.readouterr().out
    payload = json.loads(out)

    assert rc == 0
    assert payload["dry_run"] is True
    assert payload["ok"] is True
    assert payload["jev_scoring"]["status"] == "skipped"
    assert payload["consensus_mode"] == "multi_provider"
    assert not (tmp_path / COMPILED_GUARDS_RELPATH).exists()
    assert isinstance(time.monotonic(), float)
