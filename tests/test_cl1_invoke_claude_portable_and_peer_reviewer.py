"""Tests for CL-1 (#9297): invoke_claude_portable.py and peer_reviewer.py integration."""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts import invoke_claude_portable as icp
from scripts import peer_reviewer as pr


def _make_fake_exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    return path


def _claude_json_stdout(
    result: str,
    *,
    input_tokens: int = 1200,
    cache_read_input_tokens: int = 450,
    output_tokens: int = 320,
    total_cost_usd: float = 0.0142,
    session_id: str = "sess-cl1-001",
    duration_ms: int = 2345,
    is_error: bool = False,
) -> str:
    return json.dumps(
        {
            "result": result,
            "usage": {
                "input_tokens": input_tokens,
                "cache_read_input_tokens": cache_read_input_tokens,
                "output_tokens": output_tokens,
            },
            "total_cost_usd": total_cost_usd,
            "session_id": session_id,
            "duration_ms": duration_ms,
            "is_error": is_error,
        }
    )


# ---------------------------------------------------------------------------
# 1. Cross-OS discover_claude_cli()
# ---------------------------------------------------------------------------


class TestDiscoverClaudeCli:
    def test_explicit_file_path_takes_precedence(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        explicit_exe = _make_fake_exe(tmp_path / "custom" / "claude-bin")
        env_exe = _make_fake_exe(tmp_path / "env" / "claude-env")
        monkeypatch.setattr(icp.shutil, "which", lambda *_a, **_kw: None)

        found = icp.discover_claude_cli(
            explicit=str(explicit_exe),
            env={"CLAUDE_CLI_PATH": str(env_exe), "PATH": ""},
            home=tmp_path / "home",
        )
        assert found == str(explicit_exe)

    def test_claude_cli_path_env_var(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        env_exe = _make_fake_exe(tmp_path / "envbin" / "claude")
        monkeypatch.setattr(icp.shutil, "which", lambda *_a, **_kw: None)

        found = icp.discover_claude_cli(
            explicit=None,
            env={"CLAUDE_CLI_PATH": str(env_exe), "PATH": ""},
            home=tmp_path / "home",
        )
        assert found == str(env_exe)

    def test_path_lookup_via_which(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path_exe = str(tmp_path / "pathbin" / "claude")
        monkeypatch.setattr(
            icp.shutil,
            "which",
            lambda cmd, path=None: path_exe if cmd == "claude" else None,
        )

        found = icp.discover_claude_cli(
            explicit=None,
            env={"PATH": str(tmp_path / "pathbin")},
            home=tmp_path / "home",
        )
        assert found == path_exe

    def test_local_bin_claude_exe(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_home = tmp_path / "home"
        local_exe = _make_fake_exe(fake_home / ".local" / "bin" / "claude.exe")
        monkeypatch.setattr(icp.shutil, "which", lambda *_a, **_kw: None)
        monkeypatch.setattr(icp.sys, "platform", "win32")

        found = icp.discover_claude_cli(explicit=None, env={"PATH": ""}, home=fake_home)
        assert found == str(local_exe)

    def test_appdata_npm_claude_cmd(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_appdata = tmp_path / "roaming"
        npm_cmd = _make_fake_exe(fake_appdata / "npm" / "claude.cmd")
        monkeypatch.setattr(icp.shutil, "which", lambda *_a, **_kw: None)

        found = icp.discover_claude_cli(
            explicit=None,
            env={"PATH": "", "APPDATA": str(fake_appdata)},
            home=tmp_path / "home",
        )
        assert found == str(npm_cmd)

    def test_claude_local_dir_fallback(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_home = tmp_path / "home"
        claude_local = _make_fake_exe(fake_home / ".claude" / "local" / "claude")
        monkeypatch.setattr(icp.shutil, "which", lambda *_a, **_kw: None)
        monkeypatch.setattr(icp.sys, "platform", "linux")

        found = icp.discover_claude_cli(explicit=None, env={"PATH": ""}, home=fake_home)
        assert found == str(claude_local)

    @pytest.mark.parametrize(
        "unix_target",
        [
            Path("/opt/homebrew/bin/claude"),
            Path("/usr/local/bin/claude"),
        ],
    )
    def test_unix_standard_paths(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        unix_target: Path,
    ) -> None:
        monkeypatch.setattr(icp.shutil, "which", lambda *_a, **_kw: None)
        monkeypatch.setattr(icp, "_is_usable_exe", lambda p: p == unix_target)

        found = icp.discover_claude_cli(
            explicit=None,
            env={"PATH": ""},
            home=tmp_path / "empty_home",
        )
        assert found == str(unix_target)

    def test_returns_none_when_not_found(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(icp.shutil, "which", lambda *_a, **_kw: None)
        monkeypatch.setattr(icp, "_is_usable_exe", lambda _p: False)

        found = icp.discover_claude_cli(
            explicit=None,
            env={"PATH": ""},
            home=tmp_path / "empty_home",
        )
        assert found is None


# ---------------------------------------------------------------------------
# 2. >16KB prompt piped via stdin (never passed in argv)
# ---------------------------------------------------------------------------


def test_large_prompt_over_16kb_piped_via_stdin_not_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_exe = _make_fake_exe(tmp_path / "bin" / "claude")
    large_prompt = "AUDIT_PAYLOAD_HEADER\n" + ("A" * 20_480) + "\nAUDIT_PAYLOAD_FOOTER"
    assert len(large_prompt.encode("utf-8")) > 16_384

    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = list(cmd)
        captured["input"] = kwargs.get("input")
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=_claude_json_stdout("VERDICT: PASS"),
            stderr="",
        )

    monkeypatch.setattr(icp, "_check_banned_model", lambda *_a, **_kw: (False, None))
    monkeypatch.setattr(icp.subprocess, "run", fake_run)

    receipt = icp.run_claude(
        large_prompt,
        cwd=tmp_path,
        mode="audit",
        claude_exe=str(fake_exe),
    )

    assert receipt.exit_code == 0
    assert captured["input"] == large_prompt
    for arg in captured["cmd"]:
        assert "AUDIT_PAYLOAD_HEADER" not in arg
        assert "AUDIT_PAYLOAD_FOOTER" not in arg
        assert len(arg) < 1024


# ---------------------------------------------------------------------------
# 3. Fail-closed read-only flags in audit/review vs scoped challenger flags
# ---------------------------------------------------------------------------


class TestFailClosedModeFlags:
    @pytest.mark.parametrize("mode", ["audit", "review"])
    def test_audit_and_review_enforce_fail_closed_readonly_flags(self, mode: str) -> None:
        argv = icp.build_claude_argv("claude", mode=mode)

        assert "--no-session-persistence" in argv
        pm_idx = argv.index("--permission-mode")
        assert argv[pm_idx + 1] == "plan"

        dt_idx = argv.index("--disallowedTools")
        assert argv[dt_idx + 1] == "Edit,Write,NotebookEdit"

        pp_idx = argv.index("--permission-prompts")
        assert argv[pp_idx + 1] == "none"

        assert "--allowedTools" not in argv

    def test_audit_merges_extra_disallowed_tools_without_dropping_defaults(self) -> None:
        argv = icp.build_claude_argv("claude", mode="audit", disallowed_tools=["Bash", "Write"])
        dt_idx = argv.index("--disallowedTools")
        assert argv[dt_idx + 1] == "Edit,Write,NotebookEdit,Bash"

    def test_challenger_mode_uses_scoped_accept_edits_and_allowed_tools(self) -> None:
        argv = icp.build_claude_argv(
            "claude",
            mode="challenger",
            allowed_tools=["Read", "Edit", "Bash(pytest:*)"],
            disallowed_tools=["WebFetch"],
        )

        assert "--no-session-persistence" in argv
        pm_idx = argv.index("--permission-mode")
        assert argv[pm_idx + 1] == "acceptEdits"

        at_idx = argv.index("--allowedTools")
        assert argv[at_idx + 1] == "Read,Edit,Bash(pytest:*)"

        dt_idx = argv.index("--disallowedTools")
        assert argv[dt_idx + 1] == "WebFetch"

        pp_idx = argv.index("--permission-prompts")
        assert argv[pp_idx + 1] == "none"

    def test_resolve_effort_auto_and_invalid(self) -> None:
        assert icp.resolve_effort("auto", prompt="short", mode="audit") == "high"
        assert icp.resolve_effort("auto", prompt="short", mode="review") == "high"
        assert icp.resolve_effort("auto", prompt="short", mode="challenger") == "medium"
        assert icp.resolve_effort("auto", prompt="x" * 4000, mode="challenger") == "high"
        with pytest.raises(ValueError, match="Invalid effort"):
            icp.resolve_effort("ultra", prompt="short", mode="audit")


# ---------------------------------------------------------------------------
# 4. Zero -o write on non-zero exit [scar-1b7282b02121] & atomic SHA-384 on 0
# ---------------------------------------------------------------------------


class TestAtomicOutputAndScarContract:
    def test_nonzero_exit_writes_no_output_and_leaves_existing_untouched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_exe = _make_fake_exe(tmp_path / "bin" / "claude")
        out_new = tmp_path / "out_new.md"
        meta_new = Path(f"{out_new}.meta.json")

        out_existing = tmp_path / "out_existing.md"
        meta_existing = Path(f"{out_existing}.meta.json")
        sentinel = "ORIGINAL_GOOD_ARTIFACT_DO_NOT_CORRUPT\n"
        out_existing.write_text(sentinel, encoding="utf-8")

        def fake_fail(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=2,
                stdout=_claude_json_stdout("partial failure text"),
                stderr="claude execution failed",
            )

        monkeypatch.setattr(icp, "_check_banned_model", lambda *_a, **_kw: (False, None))
        monkeypatch.setattr(icp.subprocess, "run", fake_fail)

        r1 = icp.run_claude(
            "audit prompt",
            cwd=tmp_path,
            output_path=out_new,
            claude_exe=str(fake_exe),
        )
        assert r1.exit_code == 2
        assert r1.status == "failed"
        assert r1.output_path is None
        assert r1.meta_path is None
        assert r1.sha384 is None
        assert not out_new.exists()
        assert not meta_new.exists()

        r2 = icp.run_claude(
            "audit prompt",
            cwd=tmp_path,
            output_path=out_existing,
            claude_exe=str(fake_exe),
        )
        assert r2.exit_code == 2
        assert out_existing.read_text(encoding="utf-8") == sentinel
        assert not meta_existing.exists()

    def test_zero_exit_writes_atomic_output_and_sha384_meta_json(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_exe = _make_fake_exe(tmp_path / "bin" / "claude")
        out_file = tmp_path / "reports" / "review.md"
        meta_file = Path(f"{out_file}.meta.json")
        review_body = "VERDICT: PASS\n[P1] Missing timeout guard in worker loop\n"
        expected_sha384 = hashlib.sha384(review_body.encode("utf-8")).hexdigest()

        def fake_ok(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=_claude_json_stdout(
                    review_body,
                    input_tokens=2100,
                    cache_read_input_tokens=900,
                    output_tokens=410,
                    total_cost_usd=0.0285,
                    session_id="sess-atomic-42",
                    duration_ms=1875,
                ),
                stderr="",
            )

        monkeypatch.setattr(icp, "_check_banned_model", lambda *_a, **_kw: (False, None))
        monkeypatch.setattr(icp.subprocess, "run", fake_ok)

        receipt = icp.run_claude(
            "review prompt",
            cwd=tmp_path,
            mode="review",
            output_path=out_file,
            claude_exe=str(fake_exe),
        )

        assert receipt.exit_code == 0
        assert receipt.status == "completed"
        assert receipt.sha384 == expected_sha384
        assert out_file.is_file()
        assert out_file.read_text(encoding="utf-8") == review_body

        assert meta_file.is_file()
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        assert meta["sha384"] == expected_sha384
        assert meta["input_tokens"] == 2100
        assert meta["cache_read_input_tokens"] == 900
        assert meta["output_tokens"] == 410
        assert meta["total_cost_usd"] == pytest.approx(0.0285)
        assert meta["session_id"] == "sess-atomic-42"
        assert meta["duration_ms"] == 1875
        assert meta["completed_utc"]
        assert len(meta["scars"]) == 1
        assert meta["scars"][0]["severity"] == "P1"


# ---------------------------------------------------------------------------
# 5. Auto-Scar extraction, banned_models isolation, and peer_reviewer.py
# ---------------------------------------------------------------------------


def test_auto_scar_extraction_p0_p1_p2_and_dedup() -> None:
    text = (
        "- [P0] Unbounded recursion in dispatcher\n"
        "* **[P1]**: Missing atomic replace on receipt write\n"
        "[P2] - Redundant stat call in discovery loop\n"
        "- [P0] Unbounded recursion in dispatcher\n"
        "Regular commentary line without severity tag"
    )
    scars = icp.extract_auto_scars(text)
    assert len(scars) == 3
    assert [s["severity"] for s in scars] == ["P0", "P1", "P2"]
    assert scars[0]["summary"] == "Unbounded recursion in dispatcher"
    assert scars[1]["summary"] == "Missing atomic replace on receipt write"
    assert scars[2]["summary"] == "Redundant stat call in discovery loop"
    assert all(s["source"] == "claude-code" for s in scars)


def test_banned_models_rejected_before_spawning_claude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_exe = _make_fake_exe(tmp_path / "bin" / "claude")
    spawned = False

    def fail_if_spawned(*_a: Any, **_kw: Any) -> Any:
        nonlocal spawned
        spawned = True
        raise AssertionError("subprocess.run must not be called for a banned model")

    class _FakeConfigLoader:
        @staticmethod
        def load_config(_root: Path) -> dict[str, Any]:
            return {"banned_models": {"universal_substrings": ["forbidden-model"]}}

        @staticmethod
        def is_model_banned(model: str, **_kw: Any) -> tuple[bool, str | None]:
            if "forbidden-model" in model.lower():
                return True, "forbidden-model"
            return False, None

    monkeypatch.setattr(icp, "_try_load_config_loader", lambda: _FakeConfigLoader)
    monkeypatch.setattr(icp.subprocess, "run", fail_if_spawned)

    r_primary = icp.run_claude(
        "audit prompt",
        cwd=tmp_path,
        model="forbidden-model-v1",
        claude_exe=str(fake_exe),
    )
    assert r_primary.exit_code == 1
    assert r_primary.status == "blocked_banned_model"
    assert r_primary.reason == "banned_models:forbidden-model"
    assert spawned is False

    r_fallback = icp.run_claude(
        "audit prompt",
        cwd=tmp_path,
        model="allowed-model",
        fallback_model="forbidden-model-v2",
        claude_exe=str(fake_exe),
    )
    assert r_fallback.exit_code == 1
    assert r_fallback.status == "blocked_banned_model"
    assert spawned is False


def test_peer_reviewer_can_discover_claude_delegates_to_portable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FoundPortable:
        @staticmethod
        def discover_claude_cli() -> str:
            return "/synthetic/bin/claude"

    monkeypatch.setattr(pr, "_get_claude_portable", lambda: _FoundPortable)
    assert pr._can_discover_claude() is True

    class _MissingPortable:
        @staticmethod
        def discover_claude_cli() -> None:
            return None

    monkeypatch.setattr(pr, "_get_claude_portable", lambda: _MissingPortable)
    monkeypatch.delenv("CLAUDE_CLI_PATH", raising=False)
    monkeypatch.setattr(pr.shutil, "which", lambda *_a, **_kw: None)
    assert pr._can_discover_claude() is False


def test_peer_reviewer_run_with_claude_code_captures_full_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "peer_reviewers": {
                    "claude_code": {
                        "enabled": True,
                        "cli": "claude",
                        "default_model": "claude-opus-4-6",
                        "effort": "high",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    fake_receipt = icp.ClaudeRunReceipt(
        exit_code=0,
        result_text="VERDICT: PASS\n[P2] Minor cleanup suggestion",
        status="completed",
        input_tokens=3400,
        cache_read_input_tokens=1200,
        output_tokens=512,
        total_cost_usd=0.0415,
        session_id="sess-pr-9297",
        duration_ms=4120,
        model="claude-opus-4-6",
        effort="high",
        mode="review",
        scars=[
            {
                "severity": "P2",
                "summary": "Minor cleanup suggestion",
                "raw_line": "[P2] Minor cleanup suggestion",
                "source": "claude-code",
            }
        ],
    )

    class _StubClaudePortable:
        @staticmethod
        def discover_claude_cli() -> str:
            return "/synthetic/bin/claude"

        @staticmethod
        def run_claude(**_kw: Any) -> icp.ClaudeRunReceipt:
            return fake_receipt

    monkeypatch.setattr(pr, "_get_claude_portable", lambda: _StubClaudePortable)
    monkeypatch.setattr(pr, "_maybe_ingest_astra_scars", lambda *_a, **_kw: None)

    res = pr.run_peer_review(
        tmp_path,
        provider="claude-code",
        pr="9297",
        diff_files=["scripts/invoke_claude_portable.py"],
        diff_hash="abc123def456",
    )

    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert res["provider"] == "claude-code"
    assert res["token_source"] == "claude_json"
    assert res["input_tokens"] == 3400
    assert res["cache_read_input_tokens"] == 1200
    assert res["cached_input_tokens"] == 1200
    assert res["output_tokens"] == 512
    assert res["total_cost_usd"] == pytest.approx(0.0415)
    assert res["session_id"] == "sess-pr-9297"
    assert res["duration_ms"] == 4120

    ledger_path = ops_dir / "peer_review_ledger.jsonl"
    assert ledger_path.is_file()
    records = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(records) == 1
    rec = records[0]
    assert rec["provider"] == "claude-code"
    assert rec["input_tokens"] == 3400
    assert rec["cache_read_input_tokens"] == 1200
    assert rec["output_tokens"] == 512
    assert rec["total_cost_usd"] == pytest.approx(0.0415)
    assert rec["session_id"] == "sess-pr-9297"
    assert rec["duration_ms"] == 4120
