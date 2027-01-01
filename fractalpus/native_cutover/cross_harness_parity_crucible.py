"""5-Harness Live End-to-End Hook & MCP Contract Parity Crucible.

Verifies identical ``PreToolUse`` safety block, ``SessionStart`` digest, and
``MCP tools/list`` contract behavior across all 5 supported harness targets:

- ``antigravity`` (``hooks.json``)
- ``claude-code`` (``.claude/settings.json``)
- ``codex`` (``.codex/hooks.json``)
- ``cursor`` (``.cursor/hooks.json``)
- ``gemini-cli`` (``.gemini/settings.json``)
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.server import MCP_PROTOCOL_VERSION, MCPServer
from fractalpus.native_cutover.five_harness_capability_auditor import (
    FiveHarnessCapabilityAuditReport,
    audit_five_harness_capabilities,
    default_five_harness_capability_matrix,
)
from fractalpus.native_cutover.harness_hook_compiler import (
    _CANONICAL_EVENT_MAP,
    SUPPORTED_TARGETS,
    TARGET_RELATIVE_PATHS,
    CanonicalHookEntry,
    CanonicalHookSpec,
    default_canonical_spec,
    resolve_targets,
    sync_harnesses,
    validate_spec,
)
from fractalpus.native_cutover.native_benchmark_crucible import (
    NativeBenchmarkReceipt,
    run_native_benchmark_crucible,
)


@dataclass(frozen=True)
class HarnessParityResult:
    """Parity verification outcome for a single harness target."""

    target: str
    config_path: str
    passed: bool
    pre_tool_use_ok: bool
    session_start_ok: bool
    mcp_tools_ok: bool
    issues: tuple[str, ...]
    mcp_tool_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "config_path": self.config_path,
            "passed": self.passed,
            "pre_tool_use_ok": self.pre_tool_use_ok,
            "session_start_ok": self.session_start_ok,
            "mcp_tools_ok": self.mcp_tools_ok,
            "issues": list(self.issues),
            "mcp_tool_count": self.mcp_tool_count,
        }


@dataclass(frozen=True)
class CrossHarnessParityReport:
    """Aggregate parity report across all evaluated harness targets."""

    all_passed: bool
    divergent_harnesses: tuple[str, ...]
    targets: dict[str, HarnessParityResult]
    mcp_tool_count: int
    mcp_tools_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "all_passed": self.all_passed,
            "divergent_harnesses": list(self.divergent_harnesses),
            "targets": {name: result.to_dict() for name, result in self.targets.items()},
            "mcp_tool_count": self.mcp_tool_count,
            "mcp_tools_digest": self.mcp_tools_digest,
        }


def _find_canonical_entry(spec: CanonicalHookSpec, event_name: str) -> CanonicalHookEntry | None:
    target = event_name.lower()
    for entry in spec.hooks:
        if entry.enabled and entry.event.lower() == target:
            return entry
    return None


def _extract_event_entries(
    target: str,
    payload: Mapping[str, Any],
    canonical_event: str,
) -> tuple[str, list[tuple[str, str]]]:
    """Return ``(native_event_name, [(command, matcher), ...])`` for a target payload."""
    native_event = _CANONICAL_EVENT_MAP[target].get(canonical_event, canonical_event)
    hooks_section = payload.get("hooks")
    if not isinstance(hooks_section, Mapping):
        return native_event, []
    raw_list = hooks_section.get(native_event)
    if not isinstance(raw_list, list):
        return native_event, []

    extracted: list[tuple[str, str]] = []
    for item in raw_list:
        if not isinstance(item, Mapping):
            continue
        matcher = str(item.get("matcher", ""))
        nested = item.get("hooks")
        if isinstance(nested, list):
            for sub in nested:
                if isinstance(sub, Mapping) and isinstance(sub.get("command"), str):
                    extracted.append((sub["command"], matcher))
        elif isinstance(item.get("command"), str):
            extracted.append((item["command"], matcher))
    return native_event, extracted


def _compute_mcp_contract(repo_root: Path) -> tuple[list[str], str, list[str]]:
    """Invoke real MCPServer ``initialize`` + ``tools/list`` JSON-RPC requests."""
    server = MCPServer(repo_root=repo_root)
    init_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "parity-crucible", "version": "1.0"},
            },
        }
    )
    if not isinstance(init_resp, dict) or "result" not in init_resp:
        return [], "", ["MCP initialize failed"]

    list_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
            "params": {},
        }
    )
    if not isinstance(list_resp, dict) or "result" not in list_resp:
        return [], "", ["MCP tools/list failed"]

    raw_tools = list_resp["result"].get("tools")
    if not isinstance(raw_tools, list):
        return [], "", ["MCP tools/list returned non-list 'tools'"]

    canonical_tools: list[dict[str, Any]] = []
    names: list[str] = []
    issues: list[str] = []
    for idx, tool in enumerate(raw_tools):
        if not isinstance(tool, Mapping):
            issues.append(f"MCP tool at index {idx} is not a mapping")
            continue
        name = tool.get("name")
        schema = tool.get("inputSchema")
        if not isinstance(name, str) or not name.strip():
            issues.append(f"MCP tool at index {idx} missing non-empty name")
            continue
        if not isinstance(schema, Mapping):
            issues.append(f"MCP tool '{name}' missing mapping inputSchema")
            continue
        names.append(name)
        canonical_tools.append({"name": name, "inputSchema": dict(schema)})

    canonical_tools.sort(key=lambda item: item["name"])
    names.sort()
    digest_bytes = json.dumps(canonical_tools, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(digest_bytes).hexdigest()
    return names, digest, issues


def _evaluate_target_workspace(
    *,
    target: str,
    target_workspace: Path,
    config_path: Path,
    payload: Mapping[str, Any] | None,
    load_error: str | None,
    expected_pre_tool_use: CanonicalHookEntry | None,
    expected_session_start: CanonicalHookEntry | None,
    baseline_tool_names: list[str] | None,
    baseline_digest: str | None,
) -> tuple[HarnessParityResult, list[str], str]:
    issues: list[str] = []
    pre_ok = True
    session_ok = True
    mcp_ok = True

    if load_error is not None or payload is None:
        pre_ok = False
        session_ok = False
        issues.append(load_error or f"{target}: missing config payload")
    else:
        if expected_pre_tool_use is not None:
            native_event, entries = _extract_event_entries(target, payload, "pre_tool_use")
            if not entries:
                pre_ok = False
                issues.append(f"{target}: missing '{native_event}' hook entries")
            else:
                expected_pair = (expected_pre_tool_use.command, expected_pre_tool_use.matcher)
                if expected_pair not in entries:
                    pre_ok = False
                    issues.append(
                        f"{target}: '{native_event}' mismatch; expected {expected_pair!r}, got {entries!r}"
                    )

        if expected_session_start is not None:
            native_event, entries = _extract_event_entries(target, payload, "session_start")
            if not entries:
                session_ok = False
                issues.append(f"{target}: missing '{native_event}' hook entries")
            else:
                commands = [cmd for cmd, _ in entries]
                if expected_session_start.command not in commands:
                    session_ok = False
                    issues.append(
                        f"{target}: '{native_event}' command mismatch; "
                        f"expected {expected_session_start.command!r}, got {commands!r}"
                    )

    tool_names, tool_digest, mcp_issues = _compute_mcp_contract(target_workspace)
    if mcp_issues:
        mcp_ok = False
        issues.extend(f"{target}: {msg}" for msg in mcp_issues)
    elif (
        baseline_tool_names is not None
        and baseline_digest is not None
        and (tool_names != baseline_tool_names or tool_digest != baseline_digest)
    ):
        mcp_ok = False
        issues.append(
            f"{target}: MCP tools/list contract diverged from baseline "
            f"(digest={tool_digest[:12]} vs {baseline_digest[:12]})"
        )

    passed = pre_ok and session_ok and mcp_ok
    result = HarnessParityResult(
        target=target,
        config_path=str(config_path),
        passed=passed,
        pre_tool_use_ok=pre_ok,
        session_start_ok=session_ok,
        mcp_tools_ok=mcp_ok,
        issues=tuple(issues),
        mcp_tool_count=len(tool_names),
    )
    return result, tool_names, tool_digest


def run_cross_harness_parity_crucible(
    spec: CanonicalHookSpec | Mapping[str, Any] | None = None,
    *,
    workspace_dir: str | Path | None = None,
    targets: Sequence[str] | None = None,
    target_overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> CrossHarnessParityReport:
    """Run the 5-harness hook & MCP contract parity crucible."""
    normalized_spec = validate_spec(default_canonical_spec() if spec is None else spec)
    selected = resolve_targets(targets, all_targets=targets is None)
    expected_pre = _find_canonical_entry(normalized_spec, "pre_tool_use")
    expected_session = _find_canonical_entry(normalized_spec, "session_start")

    temp_ctx: tempfile.TemporaryDirectory[str] | None = None
    if workspace_dir is None:
        temp_ctx = tempfile.TemporaryDirectory(prefix="fractalpus-parity-crucible-")
        base_dir = Path(temp_ctx.name)
    else:
        base_dir = Path(workspace_dir)

    try:
        for target in selected:
            target_ws = base_dir / target
            cfg_path = target_ws / TARGET_RELATIVE_PATHS[target]
            if not cfg_path.exists():
                sync_harnesses(normalized_spec, target_ws, targets=(target,))

        results: dict[str, HarnessParityResult] = {}
        divergent: list[str] = []
        baseline_names: list[str] | None = None
        baseline_digest: str | None = None

        for target in selected:
            target_ws = base_dir / target
            cfg_path = target_ws / TARGET_RELATIVE_PATHS[target]
            load_error: str | None = None
            payload: Mapping[str, Any] | None = None

            if target_overrides is not None and target in target_overrides:
                payload = target_overrides[target]
            else:
                try:
                    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
                    if isinstance(raw, Mapping):
                        payload = raw
                    else:
                        load_error = f"{target}: config root is not a JSON object"
                except (OSError, json.JSONDecodeError) as exc:
                    load_error = f"{target}: failed to read config '{cfg_path}': {exc}"

            result, names, digest = _evaluate_target_workspace(
                target=target,
                target_workspace=target_ws,
                config_path=cfg_path,
                payload=payload,
                load_error=load_error,
                expected_pre_tool_use=expected_pre,
                expected_session_start=expected_session,
                baseline_tool_names=baseline_names,
                baseline_digest=baseline_digest,
            )
            if baseline_names is None and result.mcp_tools_ok:
                baseline_names = names
                baseline_digest = digest
            results[target] = result
            if not result.passed:
                divergent.append(target)

        return CrossHarnessParityReport(
            all_passed=len(divergent) == 0,
            divergent_harnesses=tuple(divergent),
            targets=results,
            mcp_tool_count=len(baseline_names) if baseline_names is not None else 0,
            mcp_tools_digest=baseline_digest or "",
        )
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def run_native_parity_benchmark(
    workload_name: str,
    native_runner: Any,
    python_runner: Any,
    *,
    iterations: int = 100,
    output_path: Path | None = None,
) -> NativeBenchmarkReceipt:
    """Delegate paired native-vs-Python parity benchmarking to the benchmark crucible."""
    return run_native_benchmark_crucible(
        workload_name,
        native_runner,
        python_runner,
        iterations=iterations,
        output_path=output_path,
    )


def run_five_harness_capability_audit(
    capability_matrix: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    required_hooks: Sequence[str] | None = None,
    required_mcp_capabilities: Sequence[str] | None = None,
) -> FiveHarnessCapabilityAuditReport:
    """Run the 5-harness capability matrix audit (defaults to the compliant matrix)."""
    matrix = default_five_harness_capability_matrix() if capability_matrix is None else capability_matrix
    return audit_five_harness_capabilities(
        matrix,
        required_hooks=required_hooks,
        required_mcp_capabilities=required_mcp_capabilities,
    )


__all__ = [
    "SUPPORTED_TARGETS",
    "CrossHarnessParityReport",
    "FiveHarnessCapabilityAuditReport",
    "HarnessParityResult",
    "audit_five_harness_capabilities",
    "default_five_harness_capability_matrix",
    "run_cross_harness_parity_crucible",
    "run_five_harness_capability_audit",
    "run_native_parity_benchmark",
]
