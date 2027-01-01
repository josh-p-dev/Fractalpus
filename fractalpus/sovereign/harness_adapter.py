"""Portable L0/L1 Executive Harness Adapter (pure Python 3.10+ stdlib).

Decouples Fractalpus from any single IDE or agent harness so L0/L1 executive
seats can ride whichever frontier subscription wins that week (Antigravity,
Codex CLI, Claude Code, or Sovereign Standalone CLI) while SmartScripts, Blood
crates, and Ephemeral Squad Processes stay 100% harness-agnostic.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from fractalpus.sovereign.harness_lease_ledger import (
    HarnessLeaseLedger,
    evaluate_backpressure,
)
from fractalpus.sovereign.harness_telemetry import (
    HarnessTelemetryLogger,
    NormalizedHarnessTelemetryRecord,
    canonicalize_harness_id,
    normalize_harness_telemetry_payload,
)

DEFAULT_MISSION_REL_PATH = Path(".ops") / "MISSION.json"
DEFAULT_CURRENT_REL_PATH = Path(".ops") / "CURRENT.md"


@dataclass(frozen=True, slots=True)
class ExecutiveDispatchRequest:
    """Normalized L0/L1 executive dispatch payload independent of harness."""

    role: str
    prompt: str
    repo_root: str
    worktree_path: str | None = None
    model_hint: str | None = None
    goal_mode: bool = False
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ExecutiveDispatchReceipt:
    """Normalized dispatch plan produced by an ExecutiveHarnessAdapter."""

    harness_id: str
    transport: str
    argv: tuple[str, ...]
    env_overrides: Mapping[str, str]
    mission_handoff_path: str
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness_id": self.harness_id,
            "transport": self.transport,
            "argv": list(self.argv),
            "env_overrides": dict(self.env_overrides),
            "mission_handoff_path": self.mission_handoff_path,
            "notes": self.notes,
        }


@dataclass(frozen=True, slots=True)
class MissionHandoffPacket:
    """Normalized `.ops/MISSION.json` handoff state shared across all harnesses."""

    harness_id: str
    repo_root: str
    mission_path: str
    mission_exists: bool
    project: str
    revision: int | None
    goal_mode: bool
    stop_condition: str
    current_md_path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness_id": self.harness_id,
            "repo_root": self.repo_root,
            "mission_path": self.mission_path,
            "mission_exists": self.mission_exists,
            "project": self.project,
            "revision": self.revision,
            "goal_mode": self.goal_mode,
            "stop_condition": self.stop_condition,
            "current_md_path": self.current_md_path,
        }


@dataclass(frozen=True, slots=True)
class McpRegistrationSpec:
    """Normalized MCP server registration contract for a target harness."""

    harness_id: str
    config_path: str
    server_name: str
    command: str
    args: tuple[str, ...]
    transport: str = "stdio"

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness_id": self.harness_id,
            "config_path": self.config_path,
            "server_name": self.server_name,
            "command": self.command,
            "args": list(self.args),
            "transport": self.transport,
        }


@dataclass(frozen=True, slots=True)
class HookInstallSpec:
    """Normalized hook installation contract for a target harness."""

    harness_id: str
    config_path: str
    events: tuple[str, ...]
    entrypoint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness_id": self.harness_id,
            "config_path": self.config_path,
            "events": list(self.events),
            "entrypoint": self.entrypoint,
        }


@runtime_checkable
class ExecutiveHarnessAdapter(Protocol):
    """Protocol implemented by every portable L0/L1 executive harness adapter."""

    harness_id: str
    display_name: str

    def detect(
        self,
        env: Mapping[str, str] | None = None,
        repo_root: Path | None = None,
    ) -> bool:
        """Return True if this harness is active in the current environment."""
        ...

    def prepare_mission_handoff(
        self,
        repo_root: Path,
        *,
        mission_path: Path | None = None,
    ) -> MissionHandoffPacket:
        """Load `.ops/MISSION.json` into a harness-neutral handoff packet."""
        ...

    def build_dispatch(
        self,
        request: ExecutiveDispatchRequest,
    ) -> ExecutiveDispatchReceipt:
        """Translate a normalized L0/L1 dispatch request into harness invocation."""
        ...

    def mcp_registration_spec(self, repo_root: Path) -> McpRegistrationSpec:
        """Return the MCP registration contract for this harness."""
        ...

    def hook_install_spec(self, repo_root: Path) -> HookInstallSpec:
        """Return the hook installation contract for this harness."""
        ...


def _load_mission_handoff(
    harness_id: str,
    repo_root: Path,
    mission_path: Path | None = None,
) -> MissionHandoffPacket:
    root = Path(repo_root)
    m_path = Path(mission_path) if mission_path is not None else (root / DEFAULT_MISSION_REL_PATH)
    c_path = root / DEFAULT_CURRENT_REL_PATH
    if m_path.is_file():
        try:
            data = json.loads(m_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        raw_rev = data.get("revision")
        revision = (
            int(raw_rev)
            if isinstance(raw_rev, int) and not isinstance(raw_rev, bool)
            else None
        )
        raw_goal = data.get("goal_mode", False)
        if isinstance(raw_goal, bool):
            goal_mode = raw_goal
        elif isinstance(raw_goal, str):
            goal_mode = raw_goal.strip().lower() in {"true", "1", "yes"}
        else:
            goal_mode = False
        return MissionHandoffPacket(
            harness_id=harness_id,
            repo_root=str(root),
            mission_path=str(m_path),
            mission_exists=True,
            project=str(data.get("project") or root.name),
            revision=revision,
            goal_mode=goal_mode,
            stop_condition=str(data.get("stop_condition") or ""),
            current_md_path=str(c_path),
        )
    return MissionHandoffPacket(
        harness_id=harness_id,
        repo_root=str(root),
        mission_path=str(m_path),
        mission_exists=False,
        project=root.name,
        revision=None,
        goal_mode=False,
        stop_condition="",
        current_md_path=str(c_path),
    )


def _sealed_handoff_env(
    harness_id: str,
    request: ExecutiveDispatchRequest,
) -> dict[str, str]:
    """Build dispatch env overrides sealed with a verified MissionHandoff SHA-256."""
    from fractalpus.sovereign.mission_handoff import (
        build_checksummed_handoff,
        verify_handoff_checksum,
    )

    packet = build_checksummed_handoff(
        Path(request.repo_root),
        source_substrate=harness_id,
        target_substrate=harness_id,
    )
    ok, _reason = verify_handoff_checksum(packet)
    env_overrides: dict[str, str] = {
        "FRACTALPUS_EXECUTIVE_HARNESS": harness_id,
        "FRACTALPUS_GOAL_MODE": "1" if request.goal_mode else "0",
        "FRACTALPUS_HANDOFF_VERIFIED": "1" if ok else "0",
    }
    if ok and packet.sha256:
        env_overrides["FRACTALPUS_HANDOFF_SHA256"] = packet.sha256
    return env_overrides


class AntigravityHarnessAdapter:
    """Executive harness adapter for Antigravity IDE / native agent bus."""

    harness_id: str = "antigravity"
    display_name: str = "Antigravity"

    def detect(
        self,
        env: Mapping[str, str] | None = None,
        repo_root: Path | None = None,
    ) -> bool:
        e = env if env is not None else os.environ
        if any(
            e.get(k)
            for k in (
                "ANTIGRAVITY_CONVERSATION_ID",
                "ANTIGRAVITY_SESSION_ID",
                "AG_CONVERSATION_ID",
            )
        ):
            return True
        return bool(repo_root is not None and (Path(repo_root) / ".antigravity").is_dir())

    def prepare_mission_handoff(
        self,
        repo_root: Path,
        *,
        mission_path: Path | None = None,
    ) -> MissionHandoffPacket:
        return _load_mission_handoff(self.harness_id, repo_root, mission_path)

    def build_dispatch(
        self,
        request: ExecutiveDispatchRequest,
    ) -> ExecutiveDispatchReceipt:
        argv: list[str] = [
            "fractalpus",
            "bus",
            "launch",
            "--role",
            request.role,
            "--prompt",
            request.prompt,
        ]
        if request.worktree_path:
            argv.extend(["--worktree", request.worktree_path])
        if request.model_hint:
            argv.extend(["--model", request.model_hint])
        return ExecutiveDispatchReceipt(
            harness_id=self.harness_id,
            transport="antigravity_bus",
            argv=tuple(argv),
            env_overrides=_sealed_handoff_env(self.harness_id, request),
            mission_handoff_path=str(Path(request.repo_root) / DEFAULT_MISSION_REL_PATH),
            notes="Routes L0/L1 via Antigravity bus while sub-layers run standalone.",
        )

    def mcp_registration_spec(self, repo_root: Path) -> McpRegistrationSpec:
        return McpRegistrationSpec(
            harness_id=self.harness_id,
            config_path=str(Path(".gemini") / "antigravity" / "mcp_config.json"),
            server_name="fractalpus",
            command="fractalpus",
            args=("mcp", "serve", "--repo-root", str(repo_root)),
        )

    def hook_install_spec(self, repo_root: Path) -> HookInstallSpec:
        return HookInstallSpec(
            harness_id=self.harness_id,
            config_path=str(Path(repo_root) / "plugin.json"),
            events=("SessionStart", "PreToolUse", "PostToolUse", "Stop"),
            entrypoint="fractalpus-native hooks",
        )

    def normalize_telemetry(
        self,
        payload: Mapping[str, Any],
    ) -> NormalizedHarnessTelemetryRecord:
        return normalize_harness_telemetry_payload(
            payload,
            default_harness_id=self.harness_id,
        )


class CodexCliHarnessAdapter:
    """Executive harness adapter for OpenAI Codex CLI."""

    harness_id: str = "codex_cli"
    display_name: str = "Codex CLI"

    def detect(
        self,
        env: Mapping[str, str] | None = None,
        repo_root: Path | None = None,
    ) -> bool:
        e = env if env is not None else os.environ
        if any(e.get(k) for k in ("CODEX_SANDBOX", "CODEX_SESSION_ID", "OPENAI_CODEX_CLI")):
            return True
        return bool(repo_root is not None and (Path(repo_root) / ".codex").is_dir())

    def prepare_mission_handoff(
        self,
        repo_root: Path,
        *,
        mission_path: Path | None = None,
    ) -> MissionHandoffPacket:
        return _load_mission_handoff(self.harness_id, repo_root, mission_path)

    def build_dispatch(
        self,
        request: ExecutiveDispatchRequest,
    ) -> ExecutiveDispatchReceipt:
        argv: list[str] = ["codex", "exec"]
        if request.model_hint:
            argv.extend(["-m", request.model_hint])
        if request.worktree_path:
            argv.extend(["-C", request.worktree_path])
        argv.append(request.prompt)
        return ExecutiveDispatchReceipt(
            harness_id=self.harness_id,
            transport="codex_cli_exec",
            argv=tuple(argv),
            env_overrides=_sealed_handoff_env(self.harness_id, request),
            mission_handoff_path=str(Path(request.repo_root) / DEFAULT_MISSION_REL_PATH),
            notes="Dispatches L0/L1 executive turn via Codex CLI over shared .ops/ bus.",
        )

    def mcp_registration_spec(self, repo_root: Path) -> McpRegistrationSpec:
        return McpRegistrationSpec(
            harness_id=self.harness_id,
            config_path=str(Path(".codex") / "config.toml"),
            server_name="fractalpus",
            command="fractalpus",
            args=("mcp", "serve", "--repo-root", str(repo_root)),
        )

    def hook_install_spec(self, repo_root: Path) -> HookInstallSpec:
        return HookInstallSpec(
            harness_id=self.harness_id,
            config_path=str(Path(repo_root) / ".codex" / "hooks.json"),
            events=("SessionStart", "PreToolUse", "PostToolUse", "Stop"),
            entrypoint="fractalpus-native hooks",
        )

    def normalize_telemetry(
        self,
        payload: Mapping[str, Any],
    ) -> NormalizedHarnessTelemetryRecord:
        return normalize_harness_telemetry_payload(
            payload,
            default_harness_id=self.harness_id,
        )


class ClaudeCodeHarnessAdapter:
    """Executive harness adapter for Claude Code CLI."""

    harness_id: str = "claude_code"
    display_name: str = "Claude Code"

    def detect(
        self,
        env: Mapping[str, str] | None = None,
        repo_root: Path | None = None,
    ) -> bool:
        e = env if env is not None else os.environ
        if any(e.get(k) for k in ("CLAUDECODE", "CLAUDE_CODE", "CLAUDE_PROJECT_DIR")):
            return True
        return bool(repo_root is not None and (Path(repo_root) / ".claude").is_dir())

    def prepare_mission_handoff(
        self,
        repo_root: Path,
        *,
        mission_path: Path | None = None,
    ) -> MissionHandoffPacket:
        return _load_mission_handoff(self.harness_id, repo_root, mission_path)

    def build_dispatch(
        self,
        request: ExecutiveDispatchRequest,
    ) -> ExecutiveDispatchReceipt:
        argv: list[str] = ["claude", "-p", request.prompt]
        if request.model_hint:
            argv.extend(["--model", request.model_hint])
        return ExecutiveDispatchReceipt(
            harness_id=self.harness_id,
            transport="claude_code_cli",
            argv=tuple(argv),
            env_overrides=_sealed_handoff_env(self.harness_id, request),
            mission_handoff_path=str(Path(request.repo_root) / DEFAULT_MISSION_REL_PATH),
            notes="Dispatches L0/L1 executive turn via Claude Code over shared .ops/ bus.",
        )

    def mcp_registration_spec(self, repo_root: Path) -> McpRegistrationSpec:
        return McpRegistrationSpec(
            harness_id=self.harness_id,
            config_path=str(Path(repo_root) / ".mcp.json"),
            server_name="fractalpus",
            command="fractalpus",
            args=("mcp", "serve", "--repo-root", str(repo_root)),
        )

    def hook_install_spec(self, repo_root: Path) -> HookInstallSpec:
        return HookInstallSpec(
            harness_id=self.harness_id,
            config_path=str(Path(repo_root) / ".claude" / "settings.json"),
            events=("SessionStart", "PreToolUse", "PostToolUse", "Stop"),
            entrypoint="fractalpus-native hooks",
        )

    def normalize_telemetry(
        self,
        payload: Mapping[str, Any],
    ) -> NormalizedHarnessTelemetryRecord:
        return normalize_harness_telemetry_payload(
            payload,
            default_harness_id=self.harness_id,
        )


class SovereignStandaloneAdapter:
    """Zero-IDE sovereign standalone adapter (direct CLI + OpenRouter S2)."""

    harness_id: str = "sovereign_standalone"
    display_name: str = "Sovereign Standalone CLI"

    def detect(
        self,
        env: Mapping[str, str] | None = None,
        repo_root: Path | None = None,
    ) -> bool:
        return True

    def prepare_mission_handoff(
        self,
        repo_root: Path,
        *,
        mission_path: Path | None = None,
    ) -> MissionHandoffPacket:
        return _load_mission_handoff(self.harness_id, repo_root, mission_path)

    def build_dispatch(
        self,
        request: ExecutiveDispatchRequest,
    ) -> ExecutiveDispatchReceipt:
        argv: list[str] = [
            "fractalpus",
            "sovereign",
            "exec",
            "--role",
            request.role,
            "--prompt",
            request.prompt,
        ]
        if request.worktree_path:
            argv.extend(["--worktree", request.worktree_path])
        if request.model_hint:
            argv.extend(["--model", request.model_hint])
        return ExecutiveDispatchReceipt(
            harness_id=self.harness_id,
            transport="sovereign_standalone_cli",
            argv=tuple(argv),
            env_overrides=_sealed_handoff_env(self.harness_id, request),
            mission_handoff_path=str(Path(request.repo_root) / DEFAULT_MISSION_REL_PATH),
            notes="Runs completely outside any IDE harness via Sovereign CLI + OpenRouter S2.",
        )

    def mcp_registration_spec(self, repo_root: Path) -> McpRegistrationSpec:
        return McpRegistrationSpec(
            harness_id=self.harness_id,
            config_path=str(Path(repo_root) / ".ops" / "sovereign" / "mcp.json"),
            server_name="fractalpus",
            command="fractalpus",
            args=("mcp", "serve", "--repo-root", str(repo_root)),
        )

    def hook_install_spec(self, repo_root: Path) -> HookInstallSpec:
        return HookInstallSpec(
            harness_id=self.harness_id,
            config_path=str(Path(repo_root) / ".ops" / "sovereign" / "hooks.json"),
            events=("SessionStart", "PreToolUse", "PostToolUse", "Stop"),
            entrypoint="fractalpus-native hooks",
        )

    def normalize_telemetry(
        self,
        payload: Mapping[str, Any],
    ) -> NormalizedHarnessTelemetryRecord:
        return normalize_harness_telemetry_payload(
            payload,
            default_harness_id=self.harness_id,
        )


_ADAPTER_REGISTRY: tuple[ExecutiveHarnessAdapter, ...] = (
    AntigravityHarnessAdapter(),
    CodexCliHarnessAdapter(),
    ClaudeCodeHarnessAdapter(),
    SovereignStandaloneAdapter(),
)


def list_harness_adapters() -> tuple[ExecutiveHarnessAdapter, ...]:
    """Return all built-in L0/L1 executive harness adapters in detection priority order."""
    return _ADAPTER_REGISTRY


def get_harness_adapter(harness_id: str) -> ExecutiveHarnessAdapter:
    """Look up a built-in executive harness adapter by canonical harness_id."""
    normalized = harness_id.strip().lower()
    for adapter in _ADAPTER_REGISTRY:
        if adapter.harness_id == normalized:
            return adapter
    valid = ", ".join(a.harness_id for a in _ADAPTER_REGISTRY)
    raise ValueError(f"Unknown executive harness_id {harness_id!r}; expected one of: {valid}")


def detect_active_harness(
    env: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
) -> ExecutiveHarnessAdapter:
    """Detect the active L0/L1 executive harness, honoring explicit env override first."""
    e = env if env is not None else os.environ
    explicit = (e.get("FRACTALPUS_EXECUTIVE_HARNESS") or "").strip()
    if explicit:
        return get_harness_adapter(explicit)
    for adapter in _ADAPTER_REGISTRY:
        if adapter.harness_id == "sovereign_standalone":
            continue
        if adapter.detect(env=e, repo_root=repo_root):
            return adapter
    return _ADAPTER_REGISTRY[-1]


def dispatch_with_substrate_failover(
    request: ExecutiveDispatchRequest,
    *,
    preferred_order: tuple[str, ...] | None = None,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
    telemetry_path: Path | None = None,
    lease_ledger_path: Path | None = None,
    tier: str = "S2.5",
) -> dict[str, Any]:
    """Dispatch an executive request through SovereignExecutiveRuntime failover."""
    from fractalpus.sovereign.substrate_runtime import SovereignExecutiveRuntime

    repo_root = Path(request.repo_root)
    ledger = (
        HarnessLeaseLedger(lease_ledger_path)
        if lease_ledger_path is not None
        else HarnessLeaseLedger.for_repo(repo_root)
    )
    active_harness = preferred_order[0] if preferred_order else detect_active_harness(
        env=env, repo_root=repo_root
    ).harness_id
    backpressure = evaluate_backpressure(probe_os=True)
    lease = ledger.acquire(
        tier=tier,
        harness_id=active_harness,
        backpressure=backpressure,
        metadata={"role": request.role, "dry_run": dry_run},
    )
    fallback_reason: str | None = lease.fallback_reason
    try:
        runtime = SovereignExecutiveRuntime.default_runtime(
            repo_root=repo_root,
            telemetry_path=telemetry_path,
        )
        result = runtime.dispatch_with_failover(
            request,
            preferred_order=preferred_order,
            dry_run=dry_run,
            env=env,
        )
        payload = result.to_dict()
        selected = payload.get("selected_substrate") or payload.get("harness_id")
        if selected and selected != active_harness and not fallback_reason:
            fallback_reason = f"failover_to_{selected}"
    except Exception as exc:
        fallback_reason = f"dispatch_error:{type(exc).__name__}"
        raise
    finally:
        ledger.release(lease.lease_id, fallback_reason=fallback_reason)
    payload["lease_receipt"] = ledger.emit_receipt(lease.lease_id).to_dict()
    return payload


def _resolve_telemetry_adapter(
    payload: Mapping[str, Any],
    *,
    harness_id: str | None = None,
) -> ExecutiveHarnessAdapter:
    if harness_id is not None and harness_id.strip():
        return get_harness_adapter(canonicalize_harness_id(harness_id))
    known_ids = {adapter.harness_id for adapter in _ADAPTER_REGISTRY}
    for key in ("harness_id", "substrate_id", "harness", "provider", "client", "source"):
        raw = payload.get(key)
        if isinstance(raw, str) and raw.strip():
            canonical = canonicalize_harness_id(raw)
            if canonical in known_ids:
                return get_harness_adapter(canonical)
    return detect_active_harness()


def route_and_normalize_telemetry(
    payload: Mapping[str, Any],
    *,
    harness_id: str | None = None,
    logger: HarnessTelemetryLogger | None = None,
) -> NormalizedHarnessTelemetryRecord:
    """Resolve the target harness adapter, normalize telemetry, and optionally record it."""
    adapter = _resolve_telemetry_adapter(payload, harness_id=harness_id)
    normalize_fn = getattr(adapter, "normalize_telemetry", None)
    if callable(normalize_fn):
        normalized = normalize_fn(payload)
    else:
        normalized = normalize_harness_telemetry_payload(
            payload,
            default_harness_id=adapter.harness_id,
        )
    if logger is not None:
        logger.record(normalized.to_telemetry_event())
    return normalized


def record_parity_gate_telemetry(
    receipt: Any,
    *,
    harness_id: str | None = None,
    logger: HarnessTelemetryLogger | None = None,
) -> NormalizedHarnessTelemetryRecord:
    """Normalize and optionally record a Parity Gate receipt object or mapping."""
    if isinstance(receipt, Mapping):
        payload: Mapping[str, Any] = receipt
    elif hasattr(receipt, "to_dict") and callable(receipt.to_dict):
        payload = receipt.to_dict()
    else:
        raise TypeError(
            f"Expected a Mapping or object with .to_dict() for parity gate receipt, "
            f"got {type(receipt).__name__}"
        )
    return route_and_normalize_telemetry(
        payload,
        harness_id=harness_id,
        logger=logger,
    )
