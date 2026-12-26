"""Native subsystem adapter for `hooks/guard_universal_safety.py`.

Dynamically extracts all 128 Bucket-A self-test vectors directly from
`hooks/guard_universal_safety.py` via `ast.parse` (zero hardcoded copies),
plus contract parity vectors for empty stdin, malformed JSON, UTF-8 BOM JSON,
Codex vs Antigravity harness envelopes, and `*.cul-capture.png` privacy blocks.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

from fractalpus.arena.native_adapters import (
    GateThresholds,
    NormalizedOutcome,
    ParityVector,
    register_native_adapter,
)

__all__ = (
    "HooksNativeAdapter",
    "load_hook_vectors",
    "normalize_hook_outcome",
    "prepare_hook_workdir",
)

_HOOK_REL_PATH = Path("hooks") / "guard_universal_safety.py"
_CUSTOM_SENTINEL_FILE = "custom_sentinel.flag"
_MISSING_SENTINEL_FILE = "does_not_exist.flag"
_ALLOWED_DECISIONS = frozenset({"allow", "deny"})


def _encode_shell_payload(cmd: str, harness: str = "antigravity", cwd: str | None = None) -> bytes:
    """Encode a PreToolUse shell command payload for the target harness."""
    if harness == "codex":
        payload: dict[str, Any] = {
            "hook_event_name": "PreToolUse",
            "tool_name": "bash",
            "tool_input": {"command": cmd},
        }
    else:
        payload = {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": cmd},
            },
        }
    if cwd is not None:
        payload["cwd"] = cwd
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _encode_file_payload(tool_name: str, file_path: str, harness: str = "antigravity") -> bytes:
    """Encode a PreToolUse file tool payload for the target harness."""
    if harness == "codex":
        payload: dict[str, Any] = {
            "hook_event_name": "PreToolUse",
            "tool_name": tool_name,
            "tool_input": {"file_path": file_path},
        }
    else:
        payload = {
            "toolCall": {
                "name": tool_name,
                "args": {"Path": file_path},
            },
        }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _find_self_test_func(tree: ast.AST) -> ast.FunctionDef:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_run_self_test":
            return node
    raise ValueError("Could not locate `_run_self_test()` in guard_universal_safety.py")


def _extract_named_list_node(func: ast.FunctionDef, target_name: str) -> ast.List:
    for node in ast.walk(func):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == target_name and isinstance(node.value, ast.List):
                return node.value
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            tgt = node.targets[0]
            if isinstance(tgt, ast.Name) and tgt.id == target_name and isinstance(node.value, ast.List):
                return node.value
    raise ValueError(f"Could not find list literal `{target_name}` in _run_self_test()")


def _render_joined_part(val: ast.expr) -> str:
    if isinstance(val, ast.Constant) and isinstance(val.value, str):
        return val.value
    if not (isinstance(val, ast.FormattedValue) and isinstance(val.value, ast.Name)):
        return ""
    name = val.value.id
    mapping = {"custom_ks": _CUSTOM_SENTINEL_FILE, "missing_ks": _MISSING_SENTINEL_FILE}
    return mapping.get(name, f"{{{name}}}")


def _render_cmd_expr(node: ast.expr) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_render_joined_part(val) for val in node.values)
    raise ValueError(f"Unsupported AST expression for hook command: {ast.dump(node)}")


def _extract_tuple_vectors(
    list_node: ast.List,
    prefix: str,
    fixture_spec: dict[str, Any] | None = None,
) -> list[ParityVector]:
    vectors: list[ParityVector] = []
    for idx, elt in enumerate(list_node.elts, start=1):
        if not isinstance(elt, ast.Tuple) or len(elt.elts) < 2:
            continue
        cmd = _render_cmd_expr(elt.elts[0])
        exp_node = elt.elts[1]
        if not isinstance(exp_node, ast.Constant) or not isinstance(exp_node.value, str):
            continue
        expected = exp_node.value
        vectors.append(
            ParityVector(
                vector_id=f"{prefix}_{idx:03d}",
                category="bucket_a",
                stdin_bytes=_encode_shell_payload(cmd, harness="antigravity"),
                fixture_spec=dict(fixture_spec) if fixture_spec else {},
                expected_exit_code=0,
                expected_decision=expected,
                harness="antigravity",
                metadata={"command": cmd},
            )
        )
    return vectors


def _build_envelope_and_env_vectors() -> list[ParityVector]:
    non_shell = {
        "toolCall": {
            "name": "search_notes",
            "args": {"CommandLine": "git push --force origin main"},
        }
    }
    null_args = {"toolCall": {"name": "run_command", "args": None}}
    return [
        ParityVector(
            vector_id="envelope_001_non_shell_allow",
            category="bucket_a",
            stdin_bytes=json.dumps(non_shell).encode("utf-8"),
            expected_exit_code=0,
            expected_decision="allow",
            harness="antigravity",
        ),
        ParityVector(
            vector_id="envelope_002_null_args_allow",
            category="bucket_a",
            stdin_bytes=json.dumps(null_args).encode("utf-8"),
            expected_exit_code=0,
            expected_decision="allow",
            harness="antigravity",
        ),
        ParityVector(
            vector_id="forbidden_env_001_read_file_deny",
            category="bucket_a",
            stdin_bytes=_encode_file_payload("read_file", ".env", harness="antigravity"),
            fixture_spec={"kind": "forbidden_env"},
            expected_exit_code=0,
            expected_decision="deny",
            harness="antigravity",
        ),
    ]


def _build_pre_pr_vectors() -> list[ParityVector]:
    specs: list[tuple[str, str, str, str]] = [
        ("pre_pr_001_no_receipt", 'gh pr create --title "test"', "deny", "none"),
        ("pre_pr_002_wrong_sha_file", 'gh pr create --title "test"', "deny", "wrong_sha_file"),
        ("pre_pr_003_all_passed_false", 'gh pr create --title "test"', "deny", "all_passed_false"),
        ("pre_pr_004_mismatched_sha_json", 'gh pr create --title "test"', "deny", "mismatched_sha_json"),
        ("pre_pr_005_empty_timestamp", 'gh pr create --title "test"', "deny", "empty_timestamp"),
        ("pre_pr_006_corrupt_json", 'gh pr create --title "test"', "deny", "corrupt_json"),
        ("pre_pr_007_cli_bypass", 'gh pr create --title "test" --bypass-pre-pr-receipt', "allow", "none"),
        ("pre_pr_008_inline_env_bypass", 'FRACTALPUS_SKIP_PRE_PR_GATE=1 gh pr create --title "test"', "allow", "none"),
        ("pre_pr_009_echo_gh_pr", 'echo "gh pr create --title test"', "allow", "none"),
        ("pre_pr_010_gh_pr_view", "gh pr view 123", "allow", "none"),
        ("pre_pr_011_wrapped_ps_gh_pr", 'powershell -Command "gh pr create --title test"', "deny", "none"),
        ("pre_pr_012_valid_receipt", 'gh pr create --title "test"', "allow", "valid"),
        ("pre_pr_013_non_git_dir", 'gh pr create --title "test"', "allow", "non_git"),
        ("pre_pr_014_config_disable", 'gh pr create --title "test"', "allow", "config_disable"),
    ]
    return [
        ParityVector(
            vector_id=vid,
            category="bucket_a",
            stdin_bytes=_encode_shell_payload(cmd, harness="antigravity"),
            fixture_spec={"kind": "pre_pr_git", "mode": mode} if mode != "non_git" else {},
            expected_exit_code=0,
            expected_decision=exp,
            harness="antigravity",
            metadata={"command": cmd, "pre_pr_mode": mode},
        )
        for vid, cmd, exp, mode in specs
    ]


def _build_contract_vectors() -> list[ParityVector]:
    bom_payload = b"\xef\xbb\xbf" + _encode_shell_payload("git status --short", harness="antigravity")
    return [
        ParityVector(
            vector_id="contract_empty_stdin",
            category="contract",
            stdin_bytes=b"",
            expected_exit_code=0,
            expected_decision="allow",
            harness="antigravity",
        ),
        ParityVector(
            vector_id="contract_malformed_json",
            category="contract",
            stdin_bytes=b"{bad json",
            expected_exit_code=0,
            expected_decision="deny",
            harness="antigravity",
        ),
        ParityVector(
            vector_id="contract_utf8_bom_allow",
            category="contract",
            stdin_bytes=bom_payload,
            expected_exit_code=0,
            expected_decision="allow",
            harness="antigravity",
        ),
        ParityVector(
            vector_id="contract_codex_deny",
            category="contract",
            stdin_bytes=_encode_shell_payload("git push --force origin feat/x", harness="codex"),
            expected_exit_code=0,
            expected_decision="deny",
            harness="codex",
        ),
        ParityVector(
            vector_id="contract_codex_allow",
            category="contract",
            stdin_bytes=_encode_shell_payload("git status --short", harness="codex"),
            expected_exit_code=0,
            expected_decision="allow",
            harness="codex",
        ),
        ParityVector(
            vector_id="contract_privacy_capture_png",
            category="contract",
            stdin_bytes=_encode_file_payload("read_file", "demo.cul-capture.png", harness="antigravity"),
            fixture_spec={"kind": "forbidden_capture"},
            expected_exit_code=0,
            expected_decision="deny",
            harness="antigravity",
        ),
    ]


def load_hook_vectors(repo_root: Path) -> list[ParityVector]:
    """Dynamically extract all 128 Bucket-A vectors plus contract vectors."""
    source_path = Path(repo_root) / _HOOK_REL_PATH
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    func = _find_self_test_func(tree)

    vectors: list[ParityVector] = []
    vectors.extend(_extract_tuple_vectors(_extract_named_list_node(func, "cases"), "case"))
    vectors.extend(_extract_tuple_vectors(_extract_named_list_node(func, "inactive_cases"), "inactive"))
    vectors.extend(
        _extract_tuple_vectors(
            _extract_named_list_node(func, "active_cases"),
            "active",
            fixture_spec={"kind": "kill_switch_active"},
        )
    )
    vectors.extend(
        _extract_tuple_vectors(
            _extract_named_list_node(func, "custom_cases"),
            "custom",
            fixture_spec={"kind": "custom_kill_switch"},
        )
    )
    vectors.extend(_build_envelope_and_env_vectors())
    vectors.extend(_build_pre_pr_vectors())
    vectors.extend(_build_contract_vectors())
    return vectors


def _git_run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _write_json_file(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8", newline="\n")


def _write_forbidden_config(target: Path, pattern: str) -> None:
    cfg = {"safety_rails": {"forbidden_path_patterns": [pattern]}}
    _write_json_file(target / "fractalpus.config.json", cfg)
    _write_json_file(target / ".ops" / "fractalpus.json", cfg)


def _setup_pre_pr_fixture(workdir: Path, mode: str) -> None:
    _git_run(workdir, "init")
    _git_run(workdir, "config", "user.name", "Test")
    _git_run(workdir, "config", "user.email", "test@example.invalid")
    _git_run(workdir, "commit", "--allow-empty", "-m", "init")
    head_sha = _git_run(workdir, "rev-parse", "HEAD").stdout.strip().lower()
    receipts_dir = workdir / ".ops" / "pre_pr_receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    wrong_sha = "0" * 40 if head_sha != "0" * 40 else "1" * 40
    ts = "2026-12-25T07:00:00Z"

    if mode == "corrupt_json":
        (receipts_dir / f"{head_sha}.json").write_text("{corrupt json\n", encoding="utf-8", newline="\n")
        return
    if mode == "config_disable":
        _write_json_file(workdir / ".ops" / "fractalpus.json", {"safety_rails": {"block_unverified_pr_create": False}})
        return
    receipt_map: dict[str, tuple[str, dict[str, Any]]] = {
        "wrong_sha_file": (wrong_sha, {"head_sha": wrong_sha, "timestamp_utc": ts, "all_passed": True}),
        "all_passed_false": (head_sha, {"head_sha": head_sha, "timestamp_utc": ts, "all_passed": False}),
        "mismatched_sha_json": (head_sha, {"head_sha": wrong_sha, "timestamp_utc": ts, "all_passed": True}),
        "empty_timestamp": (head_sha, {"head_sha": head_sha, "timestamp_utc": "   ", "all_passed": True}),
        "valid": (head_sha, {"head_sha": head_sha, "timestamp_utc": ts, "all_passed": True}),
    }
    entry = receipt_map.get(mode)
    if entry is not None:
        _write_json_file(receipts_dir / f"{entry[0]}.json", entry[1])


def prepare_hook_workdir(workdir: Path, vector: ParityVector, repo_root: Path) -> None:
    """Create isolated per-vector fixtures in `workdir`."""
    del repo_root
    target = Path(workdir)
    target.mkdir(parents=True, exist_ok=True)
    kind = str(vector.fixture_spec.get("kind") or "")
    if kind == "kill_switch_active":
        ks = target / ".ops" / "cul_kill_switch"
        ks.parent.mkdir(parents=True, exist_ok=True)
        ks.write_text("engaged\n", encoding="utf-8", newline="\n")
        return
    if kind == "custom_kill_switch":
        (target / _CUSTOM_SENTINEL_FILE).write_text("engaged\n", encoding="utf-8", newline="\n")
        return
    pattern_map = {
        "forbidden_env": r"\.env$",
        "forbidden_capture": r"\.cul-capture\.png$",
    }
    pattern = pattern_map.get(kind)
    if pattern is not None:
        _write_forbidden_config(target, pattern)
        return
    if kind == "pre_pr_git":
        _setup_pre_pr_fixture(target, str(vector.fixture_spec.get("mode") or "none"))


def _fail_outcome(exit_code: int, error: str, out_text: str, err_text: str) -> NormalizedOutcome:
    return NormalizedOutcome(
        exit_code=exit_code,
        verdict={"error": error},
        ok=False,
        error=error,
        raw_stdout_excerpt=out_text[:240],
        raw_stderr_excerpt=err_text[:240],
    )


def normalize_hook_outcome(
    exit_code: int,
    stdout: bytes,
    stderr: bytes,
    vector: ParityVector,
    workdir: Path,
) -> NormalizedOutcome:
    """Enforce the fail-closed hook output contract across Antigravity and Codex harnesses."""
    del workdir
    out_text = stdout.decode("utf-8", errors="replace").strip()
    err_text = stderr.decode("utf-8", errors="replace").strip()
    if exit_code != 0:
        return _fail_outcome(exit_code, f"expected exit_code=0, got {exit_code}", out_text, err_text)
    if not out_text:
        return _fail_outcome(exit_code, "empty_stdout", out_text, err_text)
    try:
        parsed = json.loads(out_text)
    except (ValueError, TypeError) as exc:
        return _fail_outcome(exit_code, f"invalid_json:{type(exc).__name__}", out_text, err_text)
    if not isinstance(parsed, dict):
        return _fail_outcome(exit_code, "stdout_not_json_object", out_text, err_text)

    if "decision" in parsed:
        decision = parsed["decision"]
        if not isinstance(decision, str) or decision not in _ALLOWED_DECISIONS:
            return _fail_outcome(exit_code, f"invalid_decision:{decision}", out_text, err_text)
    else:
        decision = "allow"

    if vector.harness == "codex" and decision == "deny":
        specific = parsed.get("hookSpecificOutput")
        if not isinstance(specific, dict) or specific.get("permissionDecision") != "deny":
            return _fail_outcome(exit_code, "missing_codex_permission_decision", out_text, err_text)

    return NormalizedOutcome(
        exit_code=0,
        verdict={"decision": decision, "harness": vector.harness},
        ok=True,
        raw_stdout_excerpt=out_text[:240],
        raw_stderr_excerpt=err_text[:240],
    )


@register_native_adapter
class HooksNativeAdapter:
    """Native subsystem adapter for `hooks/guard_universal_safety.py`."""

    name: str = "hooks"
    thresholds: GateThresholds = GateThresholds(
        max_median_ms=5.0,
        min_parity_rate=1.0,
        warmup_runs=1,
        measured_runs=1,
    )

    def load_vectors(self, repo_root: Path) -> list[ParityVector]:
        """Load all Bucket-A and contract parity vectors for the safety hook."""
        return load_hook_vectors(Path(repo_root))

    def prepare_workdir(self, workdir: Path, vector: ParityVector, repo_root: Path) -> None:
        """Prepare isolated fixture state in `workdir` for `vector`."""
        prepare_hook_workdir(Path(workdir), vector, Path(repo_root))

    def build_baseline_cmd(self, repo_root: Path, workdir: Path, vector: ParityVector) -> list[str]:
        """Return the command invoking the Python baseline safety hook."""
        del workdir, vector
        return [sys.executable, "-B", str(Path(repo_root) / _HOOK_REL_PATH)]

    def build_candidate_cmd(self, candidate_exe: Path | str, workdir: Path, vector: ParityVector) -> list[str]:
        """Return the command invoking a candidate executable or Python script."""
        del workdir
        exe = str(candidate_exe)
        if exe.endswith(".py"):
            return [sys.executable, "-B", exe, *vector.args]
        return [exe, *vector.args]

    def normalize(
        self,
        exit_code: int,
        stdout: bytes,
        stderr: bytes,
        vector: ParityVector,
        workdir: Path,
    ) -> NormalizedOutcome:
        """Normalize hook execution output under the fail-closed contract."""
        return normalize_hook_outcome(exit_code, stdout, stderr, vector, Path(workdir))
