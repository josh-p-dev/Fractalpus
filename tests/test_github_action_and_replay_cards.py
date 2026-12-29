"""Behavioral and adversarial tests for the Fractalpus GitHub Action and Swarm Replay Cards."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

try:
    import yaml
except ImportError:
    yaml = None  # type: ignore[assignment]

from fractalpus.replay_cards import (
    PrivacyLeakError,
    ReplayCardSummary,
    assert_no_privacy_leaks,
    generate_replay_card,
    load_replay_metrics,
    render_replay_card,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ACTION_DIR = REPO_ROOT / "actions" / "fractalpus-action"
ACTION_YML = ACTION_DIR / "action.yml"
RUN_GATES_PY = ACTION_DIR / "run_gates.py"

CANARY_PROMPT = "CANARY_PRIVATE_PROMPT_9911"

# Construct synthetic tokens dynamically to satisfy secret-scanners in source control.
TOK_GHP = "ghp" + "_" + "1234567890abcdefghijklmnopqrstuvwxyz"
TOK_GHO = "gho" + "_" + "1234567890abcdefghijklmnopqrstuvwxyz"
TOK_GH_PAT = "github_pat" + "_" + "11ABCDEFG_0123456789abcdefghij"
TOK_SK = "sk" + "-" + "1234567890abcdefghijklmnop"
TOK_SK_OR = "sk-or-v1" + "-" + "1234567890abcdef1234567890abcdef"
TOK_AIZA = "AIza" + "SyDaGmWKa4JsXZ-HjGw7ISLn_3namBGqeQe"
TOK_AKIA = "AKIA" + "IOSFODNN7EXAMPLE"
TOK_XOXB = "xoxb" + "-" + "1234567890-abcdef"
TOK_JWT = "eyJhbGciOiJIUzI1NiJ9" + ".secret.sig"
TOK_API_VAL = "supersecret" + "123"
TOK_TOKEN_VAL = "mysecret" + "val"
TOK_PASS_VAL = "hunter" + "2!"

ADVERSARIAL_SECRETS = [
    TOK_GHP,
    TOK_GHO,
    TOK_GH_PAT,
    TOK_SK,
    TOK_SK_OR,
    TOK_AIZA,
    TOK_AKIA,
    TOK_XOXB,
    TOK_JWT,
    TOK_API_VAL,
    TOK_TOKEN_VAL,
    TOK_PASS_VAL,
]

ADVERSARIAL_PATHS = [
    "C:" + "\\Users\\" + "alice\\secret\\repo\\file.py",
    r"D:\Private\work\run.json",
    "/" + "Users/" + "alice/dev/app.py",
    "/" + "home/" + "bob/.ssh/id_rsa",
    "/root/secret.txt",
    "/tmp/leak.log",
    "file://" + "/" + "Users/" + "alice/notes.md",
]

ADVERSARIAL_EMAIL = "alice@corp.example.com"


def _strip_yaml_quotes(value: str) -> Any:
    val = value.strip()
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        return val[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if val == "true":
        return True
    if val == "false":
        return False
    return val


def _parse_simple_yaml_stdlib(text: str) -> dict[str, Any]:
    """Minimal stdlib-only parser for GitHub Action YAML files when PyYAML is absent."""
    lines = text.splitlines()
    n = len(lines)

    def _skip_empty(idx: int) -> int:
        while idx < n:
            stripped = lines[idx].strip()
            if stripped and not stripped.startswith("#"):
                break
            idx += 1
        return idx

    def _indent(line: str) -> int:
        return len(line) - len(line.lstrip(" "))

    def _parse_block_scalar(idx: int, min_indent: int) -> tuple[str, int]:
        block_lines: list[str] = []
        base_indent: int | None = None
        while idx < n:
            raw = lines[idx]
            if not raw.strip():
                block_lines.append("")
                idx += 1
                continue
            ind = _indent(raw)
            if ind < min_indent:
                break
            if base_indent is None:
                base_indent = ind
            block_lines.append(raw[base_indent:])
            idx += 1
        while block_lines and block_lines[-1] == "":
            block_lines.pop()
        return ("\n".join(block_lines) + "\n") if block_lines else "", idx

    def _parse_mapping(idx: int, min_indent: int) -> tuple[dict[str, Any], int]:
        result: dict[str, Any] = {}
        while idx < n:
            idx = _skip_empty(idx)
            if idx >= n:
                break
            raw = lines[idx]
            ind = _indent(raw)
            if ind < min_indent:
                break
            content = raw[ind:]
            if content.startswith("- ") or ":" not in content:
                break
            key, rest = content.split(":", 1)
            key = key.strip()
            val_str = rest.strip()
            idx += 1
            if val_str == "|":
                val, idx = _parse_block_scalar(idx, ind + 1)
                result[key] = val
            elif val_str == "":
                next_idx = _skip_empty(idx)
                if next_idx < n and _indent(lines[next_idx]) > ind:
                    next_ind = _indent(lines[next_idx])
                    if lines[next_idx][next_ind:].startswith("- "):
                        val, idx = _parse_list(next_idx, next_ind)
                    else:
                        val, idx = _parse_mapping(next_idx, next_ind)
                    result[key] = val
                else:
                    result[key] = None
            else:
                result[key] = _strip_yaml_quotes(val_str)
        return result, idx

    def _parse_list(idx: int, list_indent: int) -> tuple[list[Any], int]:
        items: list[Any] = []
        while idx < n:
            idx = _skip_empty(idx)
            if idx >= n:
                break
            raw = lines[idx]
            ind = _indent(raw)
            if ind < list_indent:
                break
            content = raw[ind:]
            if ind != list_indent or not content.startswith("- "):
                break
            item_rest = content[2:].strip()
            item_key_indent = ind + 2
            idx += 1
            if ":" in item_rest:
                key, rest = item_rest.split(":", 1)
                item: dict[str, Any] = {}
                key = key.strip()
                val_str = rest.strip()
                if val_str == "|":
                    item[key], idx = _parse_block_scalar(idx, item_key_indent + 1)
                elif val_str == "":
                    next_idx = _skip_empty(idx)
                    if next_idx < n and _indent(lines[next_idx]) > ind:
                        item[key], idx = _parse_mapping(next_idx, _indent(lines[next_idx]))
                    else:
                        item[key] = None
                else:
                    item[key] = _strip_yaml_quotes(val_str)
                next_idx = _skip_empty(idx)
                if next_idx < n and _indent(lines[next_idx]) >= item_key_indent:
                    extra, idx = _parse_mapping(next_idx, item_key_indent)
                    item.update(extra)
                items.append(item)
            else:
                items.append(_strip_yaml_quotes(item_rest))
        return items, idx

    parsed, _ = _parse_mapping(0, 0)
    return parsed


def _load_action_yaml(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if yaml is not None:
        data = yaml.safe_load(text)
    else:
        data = _parse_simple_yaml_stdlib(text)
    assert isinstance(data, dict)
    return data


def _load_run_gates_module():
    spec = importlib.util.spec_from_file_location("fractalpus_action_run_gates", RUN_GATES_PY)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _init_temp_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "ci@example.invalid"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "CI Bot"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# temp repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo_dir, check=True, capture_output=True)


def _parse_github_output(output_path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in output_path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, val = line.split("=", 1)
            result[key.strip()] = val.strip()
    return result


def _worktree_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    root_str = str(REPO_ROOT)
    env["PYTHONPATH"] = f"{root_str}{os.pathsep}{existing}" if existing else root_str
    return env


def _make_adversarial_payload() -> dict[str, Any]:
    joined_paths = " | ".join(ADVERSARIAL_PATHS)
    joined_tokens = (
        f"{TOK_GHP} {TOK_GHO} {TOK_GH_PAT} {TOK_SK} {TOK_SK_OR} "
        f"{TOK_AIZA} {TOK_AKIA} {TOK_XOXB} Bearer {TOK_JWT} "
        f"api_key={TOK_API_VAL} token={TOK_TOKEN_VAL} password={TOK_PASS_VAL}"
    )
    return {
        "title": f"Wave Run {joined_paths} {ADVERSARIAL_EMAIL} {joined_tokens}",
        "wave_topology": {"levels": 3, "lanes": 2, "workers": 4},
        "prs_merged": 2,
        "prs": [
            {
                "number": 101,
                "title": f"Fix by alice and bob via {ADVERSARIAL_PATHS[0]} {ADVERSARIAL_EMAIL}",
            },
            {
                "number": 102,
                "title": f"Rotate {joined_tokens} from {ADVERSARIAL_PATHS[3]}",
            },
        ],
        "ci_latency_seconds": 42.5,
        "test_delta": {"passed": 120, "added": 14, "failed": 0},
        "cost_arbitrage": {"estimated_usd": 1.25, "baseline_usd": 5.0},
        "generated_at": "2026-12-29T12:00:00Z",
        "prompt": f"Private: {CANARY_PROMPT}",
        "raw_prompt": f"Raw: {CANARY_PROMPT}",
        "user_prompt": f"User: {CANARY_PROMPT}",
        "system_prompt": f"System: {CANARY_PROMPT}",
        "brief": f"Brief: {CANARY_PROMPT}",
        "messages": [{"role": "user", "content": f"Msg: {CANARY_PROMPT}"}],
        "prompt_text": f"Text: {CANARY_PROMPT}",
    }


def _assert_no_adversarial_material(text: str) -> None:
    for secret in ADVERSARIAL_SECRETS:
        assert secret not in text, f"Secret leaked: {secret[:6]}..."
    for path in ADVERSARIAL_PATHS:
        assert path not in text, "Absolute path leaked"
    assert ADVERSARIAL_EMAIL not in text, "Email leaked"
    assert CANARY_PROMPT not in text, "Private prompt canary leaked"
    assert not re.search(r"\balice\b", text, re.IGNORECASE), "Extracted username 'alice' leaked"
    assert not re.search(r"\bbob\b", text, re.IGNORECASE), "Extracted username 'bob' leaked"


# ---------------------------------------------------------------------------
# 1. Composite GitHub Action
# ---------------------------------------------------------------------------


class TestCompositeGitHubAction:
    def test_action_yaml_structure_inputs_and_outputs(self) -> None:
        data = _load_action_yaml(ACTION_YML)
        assert isinstance(data, dict)
        assert data["runs"]["using"] == "composite"

        inputs = data["inputs"]
        assert inputs["gates"]["default"] == "oss-shield,tdd-slop-guard,smartscripts-ci"
        assert inputs["python-version"]["default"] == "3.11"
        assert inputs["fail-on"]["default"] == "block"
        assert inputs["comment-pr"]["default"] == "false"

        outputs = data["outputs"]
        for key in ("summary", "status", "findings-count"):
            assert key in outputs
            assert outputs[key].get("value")

    def test_no_expression_interpolation_in_run_steps(self) -> None:
        data = _load_action_yaml(ACTION_YML)
        for step in data["runs"]["steps"]:
            if "run" in step:
                assert "${{" not in step["run"], (
                    f"Unsafe GitHub expression interpolation found in run step: {step.get('name')}"
                )

    def test_no_hardcoded_repo_in_action_execution_paths(self) -> None:
        assert "josh-p-dev/Fractalpus" not in ACTION_YML.read_text(encoding="utf-8")
        assert "josh-p-dev/Fractalpus" not in RUN_GATES_PY.read_text(encoding="utf-8")

    def test_run_gates_subprocess_smartscripts_ci_in_temp_repo(self, tmp_path: Path) -> None:
        temp_repo = tmp_path / "repo"
        _init_temp_git_repo(temp_repo)
        summary_file = tmp_path / "step_summary.md"
        output_file = tmp_path / "github_output.txt"
        comment_file = tmp_path / "comment.md"

        env = os.environ.copy()
        env.update(
            {
                "INPUT_GATES": "smartscripts-ci",
                "INPUT_FAIL_ON": "block",
                "ACTION_PATH": str(ACTION_DIR),
                "EVENT_NAME": "pull_request",
                "HEAD_SHA": "abcdef1234567890",
                "GITHUB_STEP_SUMMARY": str(summary_file),
                "GITHUB_OUTPUT": str(output_file),
                "COMMENT_FILE": str(comment_file),
            }
        )

        proc = subprocess.run(
            [sys.executable, str(RUN_GATES_PY)],
            cwd=temp_repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

        summary_md = summary_file.read_text(encoding="utf-8")
        assert "| Gate | Status | Findings | Duration | Details |" in summary_md
        assert "`smartscripts-ci`" in summary_md
        assert "`skipped`" in summary_md
        assert comment_file.read_text(encoding="utf-8") + "\n" == summary_md

        gh_out = _parse_github_output(output_file)
        assert gh_out["status"] == "pass"
        assert gh_out["findings-count"] == "0"
        assert "status=pass" in gh_out["summary"]
        assert "gates=1" in gh_out["summary"]

    def test_run_gates_rejects_unknown_gate(self, tmp_path: Path) -> None:
        temp_repo = tmp_path / "repo"
        _init_temp_git_repo(temp_repo)

        env = os.environ.copy()
        env.update(
            {
                "INPUT_GATES": "nonexistent-gate",
                "ACTION_PATH": str(ACTION_DIR),
            }
        )
        proc = subprocess.run(
            [sys.executable, str(RUN_GATES_PY)],
            cwd=temp_repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 1
        assert "unknown gate" in proc.stderr.lower()

    @pytest.mark.parametrize(
        ("gate_status", "fail_on", "expected_exit"),
        [
            ("pass", "block", 0),
            ("pass", "review", 0),
            ("review", "block", 0),
            ("review", "review", 1),
            ("block", "block", 1),
            ("block", "review", 1),
        ],
    )
    def test_fail_on_exit_code_semantics(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        gate_status: str,
        fail_on: str,
        expected_exit: int,
    ) -> None:
        mod = _load_run_gates_module()
        summary_file = tmp_path / "summary.md"
        output_file = tmp_path / "output.txt"

        findings = 0 if gate_status == "pass" else 2

        def _fake_runner(_root: Path, _base: str, _head: str, _fail_on: str):
            return mod.GateResult(
                name="oss-shield",
                status=gate_status,
                findings=findings,
                duration_s=0.12,
                details=f"verdict={gate_status.upper()}",
            )

        monkeypatch.setitem(mod.GATE_RUNNERS, "oss-shield", _fake_runner)
        monkeypatch.setenv("INPUT_GATES", "oss-shield")
        monkeypatch.setenv("INPUT_FAIL_ON", fail_on)
        monkeypatch.setenv("ACTION_PATH", str(ACTION_DIR))
        monkeypatch.setenv("EVENT_NAME", "push")
        monkeypatch.setenv("HEAD_SHA", "deadbeefcafebabe")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
        monkeypatch.setenv("GITHUB_OUTPUT", str(output_file))
        monkeypatch.delenv("COMMENT_FILE", raising=False)
        monkeypatch.setattr(mod, "resolve_diff_base", lambda _b, _h: "HEAD~1")

        rc = mod.main()
        assert rc == expected_exit

        gh_out = _parse_github_output(output_file)
        assert gh_out["status"] == gate_status
        assert gh_out["findings-count"] == str(findings)

        md = summary_file.read_text(encoding="utf-8")
        assert f"`{gate_status}`" in md
        assert "0.12s" in md


# ---------------------------------------------------------------------------
# 2. Sanitized Shareable Swarm Replay Cards
# ---------------------------------------------------------------------------


class TestSwarmReplayCards:
    @pytest.mark.parametrize("fmt", ["svg", "html", "md"])
    def test_python_api_renders_self_contained_dark_mode_cards(self, tmp_path: Path, fmt: str) -> None:
        metrics_path = tmp_path / "metrics.json"
        metrics_path.write_text(
            json.dumps(
                {
                    "title": "Nightly Wave 7",
                    "wave_topology": {"levels": 4, "lanes": 3, "workers": 6},
                    "prs_merged": 5,
                    "prs": [{"number": 42, "title": "Add replay cards"}],
                    "ci_latency_seconds": 38.0,
                    "test_delta": {"passed": 250, "added": 18, "failed": 0},
                    "cost_arbitrage": {"estimated_usd": 2.0, "baseline_usd": 10.0},
                    "generated_at": "2026-12-29T10:00:00Z",
                }
            ),
            encoding="utf-8",
        )

        summary = load_replay_metrics(input_path=metrics_path)
        assert summary.prs_merged == 5
        assert summary.wave_topology["topology_label"] == "4L / 3 lanes / 6 workers"
        assert summary.cost_arbitrage["savings_pct"] == 80.0

        rendered = render_replay_card(summary, fmt=fmt)
        assert "Nightly Wave 7" in rendered
        assert "4L / 3 lanes / 6 workers" in rendered
        assert "80.0%" in rendered
        # Zero external CDN or font URLs.
        assert "https://" not in rendered
        if fmt == "svg":
            assert rendered.lstrip().startswith("<svg")
            assert "#0b1020" in rendered
            assert "http://" not in rendered.replace("http://www.w3.org/2000/svg", "")
        elif fmt == "html":
            assert "color-scheme: dark" in rendered
            assert "#0b1020" in rendered
            assert "http://" not in rendered
        else:
            assert "# Nightly Wave 7" in rendered
            assert "http://" not in rendered

    @pytest.mark.parametrize(
        ("filename", "explicit_fmt", "expected_fmt", "marker"),
        [
            ("card.svg", None, "svg", "<svg"),
            ("card.html", None, "html", "<!DOCTYPE html>"),
            ("card.md", None, "md", "| Wave Topology |"),
            ("card.out", None, "svg", "<svg"),
            ("card.txt", "md", "md", "| PRs Merged |"),
        ],
    )
    def test_cli_format_inference_and_json_receipt(
        self,
        tmp_path: Path,
        filename: str,
        explicit_fmt: str | None,
        expected_fmt: str,
        marker: str,
    ) -> None:
        out_path = tmp_path / filename
        cmd = [
            sys.executable,
            "-m",
            "fractalpus",
            "replay-card",
            "generate",
            "--out",
            str(out_path),
            "--json",
        ]
        if explicit_fmt is not None:
            cmd.extend(["--format", explicit_fmt])

        proc = subprocess.run(
            cmd,
            cwd=tmp_path,  # Empty dir: verifies graceful fallback without .ops/
            env=_worktree_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        receipt = json.loads(proc.stdout)
        assert receipt["ok"] is True
        assert receipt["format"] == expected_fmt
        assert out_path.is_file()
        assert marker in out_path.read_text(encoding="utf-8")

    def test_graceful_fallback_on_empty_temp_repo(self, tmp_path: Path) -> None:
        summary = load_replay_metrics(repo_root=tmp_path)
        assert summary.sources_count == 0
        assert summary.prs_merged == 0
        assert summary.ci_latency_label == "n/a"
        rendered = render_replay_card(summary, fmt="svg")
        assert "<svg" in rendered

    def test_adversarial_redaction_across_all_formats_and_cli_json(self, tmp_path: Path) -> None:
        metrics_path = tmp_path / "dirty_metrics.json"
        metrics_path.write_text(json.dumps(_make_adversarial_payload()), encoding="utf-8")

        for fmt in ("svg", "html", "md"):
            out_path = tmp_path / f"sanitized.{fmt}"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "fractalpus",
                    "replay-card",
                    "generate",
                    "--input",
                    str(metrics_path),
                    "--out",
                    str(out_path),
                    "--format",
                    fmt,
                    "--json",
                ],
                cwd=tmp_path,
                env=_worktree_env(),
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            _assert_no_adversarial_material(proc.stdout)
            _assert_no_adversarial_material(out_path.read_text(encoding="utf-8"))

    @pytest.mark.parametrize(
        ("sample", "expected_category"),
        [
            ("C:" + "\\Users\\" + "alice\\secret\\repo\\file.py", "windows_path"),
            ("/" + "Users/" + "alice/dev/app.py", "posix_sensitive_path"),
            ("/" + "home/" + "bob/.ssh/id_rsa", "posix_sensitive_path"),
            ("/root/secret.txt", "posix_sensitive_path"),
            ("/tmp/leak.log", "posix_sensitive_path"),
            ("file://" + "/" + "Users/" + "alice/notes.md", "file_uri"),
            ("alice@corp.example.com", "email_address"),
            (TOK_GHP, "token_prefix"),
            (TOK_GHO, "token_prefix"),
            (TOK_GH_PAT, "token_prefix"),
            (TOK_SK, "token_prefix"),
            (TOK_SK_OR, "token_prefix"),
            (TOK_AIZA, "token_prefix"),
            (TOK_AKIA, "token_prefix"),
            (TOK_XOXB, "token_prefix"),
            (f"Bearer {TOK_JWT}", "bearer_token"),
            (f"api_key={TOK_API_VAL}", "kv_secret"),
            (f"token={TOK_TOKEN_VAL}", "kv_secret"),
            (f"password={TOK_PASS_VAL}", "kv_secret"),
            (f"system_prompt={CANARY_PROMPT}", "prompt_marker"),
            (f"<USER_REQUEST>{CANARY_PROMPT}</USER_REQUEST>", "prompt_marker"),
        ],
    )
    def test_assert_no_privacy_leaks_raises_without_echoing_secret(
        self,
        sample: str,
        expected_category: str,
    ) -> None:
        with pytest.raises(PrivacyLeakError) as exc_info:
            assert_no_privacy_leaks(sample, extra_usernames=("alice", "bob"))
        msg = str(exc_info.value)
        assert expected_category in msg
        assert sample not in msg
        assert CANARY_PROMPT not in msg
        assert ADVERSARIAL_EMAIL not in msg

    def test_generate_replay_card_fail_closed_never_writes_out(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import fractalpus.replay_cards as rc_mod

        def _leaky_svg(_summary: ReplayCardSummary) -> str:
            return f"<svg>{TOK_GHP}</svg>"

        monkeypatch.setattr(rc_mod, "_render_svg", _leaky_svg)
        out_path = tmp_path / "should_not_exist.svg"

        with pytest.raises(PrivacyLeakError) as exc_info:
            generate_replay_card(out_path=out_path, fmt="svg", repo_root=tmp_path)

        assert "token_prefix" in str(exc_info.value)
        assert TOK_GHP not in str(exc_info.value)
        assert not out_path.exists()
