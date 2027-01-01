"""Universal <3s single-pass repository detector and health profiler.

Uses a single-pass ``os.walk`` with vendor/build directory pruning (zero
invented concurrency/file hard caps), runs all self-registered cellular stack
adapters against the shared ``RepoSnapshot``, computes lightweight Amdahl
monolith hotspots, onboarding readiness hints, and brownfield rule signals.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.stack_profiler.adapters import (
    RepoSnapshot,
    StackDetection,
    detect_registered_stacks,
    register_stack_adapter,
)

MCP_SERVER_HINT: str = "fractalpus mcp serve"

_JEV_ROI_NOTE: str = (
    "Hosted jev-1.16.0 (~134ms, ~$0.00003/call, ~30k calls/$1) unlocks live "
    "Automatic Transmission routing & audits; falls back gracefully to "
    "deterministic multi-signal gear shifting when unkeyed."
)

DEFAULT_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "env",
        "target",
        "dist",
        "build",
        "Library",
        "Temp",
        "Logs",
        "obj",
        "__pycache__",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".eggs",
        ".ops",
        ".godot",
        ".worktrees",
        "worktrees",
    }
)

_SOURCE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".rs",
        ".go",
        ".cpp",
        ".hpp",
        ".cc",
        ".cxx",
        ".c",
        ".h",
        ".cs",
        ".java",
        ".kt",
        ".scala",
        ".swift",
        ".rb",
        ".php",
        ".dart",
        ".zig",
        ".blood",
        ".ex",
        ".exs",
        ".gd",
    }
)


@register_stack_adapter("godot", display_name="Godot 4", priority=42)
def _detect_godot(snapshot: RepoSnapshot) -> StackDetection | None:
    project_godots = snapshot.find_files_named("project.godot")
    gd_files = snapshot.files_matching_ext(".gd")
    gd_count = snapshot.ext_counts.get(".gd", 0)
    if not project_godots and gd_count == 0 and not gd_files:
        return None

    evidence = list(dict.fromkeys(project_godots[:3] + gd_files[:3]))
    confidence = 0.98 if project_godots else (0.75 if gd_count >= 2 else 0.6)
    return StackDetection(
        stack_id="godot",
        display_name="Godot 4",
        confidence=confidence,
        evidence_files=evidence,
        build_commands=["godot --headless --path . --quit"],
        test_commands=["godot --headless --path . --script res://tests/run_tests.gd"],
        verify_commands=["godot --headless --path . --check-only --quit"],
        lint_commands=["gdlint ."],
        risk_globs=[
            "project.godot",
            "**/project.godot",
            "export_presets.cfg",
            "**/*.tscn",
            "**/*.tres",
        ],
        owned_globs=["**/*.gd", "src/**/*.gd", "scenes/**/*.tscn", "tests/**/*.gd"],
        domain_cartridges=["godot-game", "gdscript"],
        smartscripts=["godot-headless-check", "gdscript-lint"],
        recommended_specialists=["godot-gameplay-builder", "gdscript-verifier"],
    )

_BROWNFIELD_RULE_FILES: frozenset[str] = frozenset(
    {
        ".cursorrules",
        "claude.md",
        ".github/copilot-instructions.md",
        ".windsurfrules",
        ".clinerules",
        "gemini.md",
    }
)

_BROWNFIELD_LINE_THRESHOLD = 200
_BROWNFIELD_BYTE_THRESHOLD = 12_288


def _build_onboarding_readiness(
    *,
    brownfield_signals: list[dict[str, Any]],
    discovered_rule_files: list[str],
) -> dict[str, Any]:
    """Assemble zero-ceremony onboarding readiness hints (never logs secrets)."""
    jev_configured = bool(os.environ.get("JEV_API_KEY"))
    oversized_paths = [str(b.get("path", "")) for b in brownfield_signals if b.get("path")]
    suggest_exorcise = bool(brownfield_signals or discovered_rule_files)

    exorcise_hint: str | None = None
    if suggest_exorcise:
        context_files = ", ".join(discovered_rule_files or oversized_paths)
        exorcise_hint = (
            "Advisory: run `/exorcise` (`python -B -m fractalpus.exorcist`) to "
            "compost inherited rule bloat and recover original UX invariants"
            + (f" (discovered rule context: {context_files})." if context_files else ".")
        )

    return {
        "ghost_hands": {
            "enabled": True,
            "tier_a_autonomous": True,
            "tier_b_require_human_confirm": True,
            "hard_privacy_rail": True,
        },
        "automatic_transmission": {
            "enabled": True,
            "jev_api_key_configured": jev_configured,
            "fallback": "deterministic_multi_signal_gear_shifting",
            "roi_note": _JEV_ROI_NOTE,
        },
        "mcp_server": {
            "command": MCP_SERVER_HINT,
            "tools": ["status", "doctor", "vitals", "memory_query"],
            "hint": (
                f"Run '{MCP_SERVER_HINT}' for living-organism stdio JSON-RPC tools "
                "(status, doctor, vitals, memory_query)."
            ),
        },
        "exorcise": {
            "suggested": suggest_exorcise,
            "discovered_rule_files": list(discovered_rule_files),
            "oversized_rule_files": oversized_paths,
            "hint": exorcise_hint,
        },
        "proof_carrying_verification": {
            "enabled": True,
            "latency_budget_ms": 50.0,
            "zero_trust_gate": "fractalpus.federated_tablets.verify_downstream_activation_gate",
            "cartridge_verifier": "python -B -m fractalpus.cartridges verify",
            "dual_mode_native_blood_sha256": True,
            "hard_privacy_rail": True,
        },
    }


@dataclass
class StackProfileReport:
    """Complete init-ready profile of a repository."""

    repo_root: str
    elapsed_ms: float
    total_files_scanned: int
    stacks: list[StackDetection] = field(default_factory=list)
    hotspots: list[dict[str, Any]] = field(default_factory=list)
    brownfield_signals: list[dict[str, Any]] = field(default_factory=list)
    discovered_rule_files: list[str] = field(default_factory=list)
    recommended_commands: dict[str, list[str]] = field(default_factory=dict)
    disjoint_risk_globs: list[str] = field(default_factory=list)
    suggested_owned_globs: list[str] = field(default_factory=list)
    domain_cartridges: list[str] = field(default_factory=list)
    smartscripts: list[str] = field(default_factory=list)
    recommended_specialists: list[str] = field(default_factory=list)
    onboarding_readiness: dict[str, Any] = field(default_factory=dict)
    detection_receipt: dict[str, Any] = field(default_factory=dict)
    runtime_capabilities: dict[str, Any] = field(default_factory=dict)

    def onboarding_hints(self) -> dict[str, Any]:
        """Return zero-ceremony Ghost Hands, Automatic Transmission, MCP, and /exorcise hints."""
        if self.onboarding_readiness:
            return self.onboarding_readiness
        return _build_onboarding_readiness(
            brownfield_signals=self.brownfield_signals,
            discovered_rule_files=self.discovered_rule_files,
        )

    def to_dict(self) -> dict[str, Any]:
        readiness = self.onboarding_hints()
        payload: dict[str, Any] = {
            "repo_root": self.repo_root,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "total_files_scanned": self.total_files_scanned,
            "stacks": [s.to_dict() for s in self.stacks],
            "hotspots": list(self.hotspots),
            "brownfield_signals": list(self.brownfield_signals),
            "discovered_rule_files": list(self.discovered_rule_files),
            "recommended_commands": {k: list(v) for k, v in self.recommended_commands.items()},
            "disjoint_risk_globs": list(self.disjoint_risk_globs),
            "suggested_owned_globs": list(self.suggested_owned_globs),
            "domain_cartridges": list(self.domain_cartridges),
            "smartscripts": list(self.smartscripts),
            "recommended_specialists": list(self.recommended_specialists),
            "mcp_hint": MCP_SERVER_HINT,
            "onboarding_readiness": readiness,
            "detection_receipt": dict(self.detection_receipt),
        }
        if self.runtime_capabilities:
            payload["runtime_capabilities"] = dict(self.runtime_capabilities)
        return payload

    def to_init_overlay(self) -> dict[str, Any]:
        """Return a ready-to-merge ``.ops/fractalpus.json`` stack/commands/risk overlay."""
        readiness = self.onboarding_hints()
        return {
            "stack_profile": {
                "detected_stacks": [s.stack_id for s in self.stacks],
                "elapsed_ms": round(self.elapsed_ms, 2),
                "commands": {k: list(v) for k, v in self.recommended_commands.items()},
                "risk_globs": list(self.disjoint_risk_globs),
                "suggested_owned_globs": list(self.suggested_owned_globs),
                "domain_cartridges": list(self.domain_cartridges),
                "smartscripts": list(self.smartscripts),
                "recommended_specialists": list(self.recommended_specialists),
                "hotspots": list(self.hotspots),
                "suggest_exorcise": bool(self.brownfield_signals or self.discovered_rule_files),
                "discovered_rule_files": list(self.discovered_rule_files),
                "mcp_hint": MCP_SERVER_HINT,
                "onboarding_readiness": readiness,
                "detection_receipt": dict(self.detection_receipt),
            }
        }

    def to_markdown(self) -> str:
        readiness = self.onboarding_hints()
        lines: list[str] = [
            f"# Stack Profile: `{self.repo_root}`",
            "",
            f"- **Scan time:** `{self.elapsed_ms:.1f} ms` ({self.total_files_scanned} files)",
            f"- **Detected stacks:** {', '.join(s.display_name for s in self.stacks) or 'None'}",
            "",
        ]
        if self.stacks:
            lines.append("## Detected Stacks")
            for s in self.stacks:
                ev = ", ".join(f"`{e}`" for e in s.evidence_files[:3])
                lines.append(f"- **{s.display_name}** (`{s.stack_id}`, confidence `{s.confidence:.2f}`): {ev}")
            lines.append("")
        if self.recommended_commands:
            cmd_lines = [
                f"- **{kind}:** " + " ; ".join(f"`{c}`" for c in self.recommended_commands.get(kind, []))
                for kind in ("build", "test", "verify", "lint")
                if self.recommended_commands.get(kind)
            ]
            if cmd_lines:
                lines.append("## Recommended Commands")
                lines.extend(cmd_lines)
                lines.append("")
        if self.recommended_specialists or self.domain_cartridges or self.smartscripts:
            lines.append("## Recommended Specialists, Cartridges & SmartScripts")
            if self.recommended_specialists:
                lines.append(
                    "- **Specialists:** " + ", ".join(f"`{s}`" for s in self.recommended_specialists)
                )
            if self.domain_cartridges:
                lines.append(
                    "- **Domain Cartridges:** " + ", ".join(f"`{c}`" for c in self.domain_cartridges)
                )
            if self.smartscripts:
                lines.append(
                    "- **SmartScripts:** " + ", ".join(f"`{s}`" for s in self.smartscripts)
                )
            lines.append("")
        if self.hotspots:
            lines.append("## Amdahl Monolith Hotspots")
            for h in self.hotspots:
                lines.append(f"- `{h['path']}` ({h['loc']} LOC) — {h['risk_reason']}")
            lines.append("")
        if self.brownfield_signals:
            lines.append("## Brownfield Rule-Bloat Signals")
            for b in self.brownfield_signals:
                lines.append(
                    f"- `{b['path']}` ({b['lines']} lines, {b['bytes']} bytes) — {b['recommendation']}"
                )
            lines.append("")
        lines.append("## Onboarding Readiness")
        gh = readiness["ghost_hands"]
        at = readiness["automatic_transmission"]
        mcp = readiness["mcp_server"]
        exo = readiness["exorcise"]
        lines.append(
            f"- **Ghost Hands:** enabled={gh['enabled']} "
            f"(Tier A autonomous={gh['tier_a_autonomous']}, "
            f"Tier B confirm={gh['tier_b_require_human_confirm']}, "
            f"hard privacy rail={gh['hard_privacy_rail']})"
        )
        lines.append(
            f"- **Automatic Transmission:** JEV_API_KEY configured={at['jev_api_key_configured']} "
            f"(fallback: `{at['fallback']}`) — {at['roi_note']}"
        )
        lines.append(f"- **MCP Server:** `{mcp['command']}` — {mcp['hint']}")
        pcv = readiness.get("proof_carrying_verification")
        if isinstance(pcv, dict):
            lines.append(
                f"- **Proof-Carrying Verification:** enabled={pcv['enabled']} "
                f"(<{pcv['latency_budget_ms']:.0f}ms zero-trust gate `{pcv['zero_trust_gate']}`, "
                f"dual-mode native Blood SHA-256={pcv['dual_mode_native_blood_sha256']}, "
                f"cartridge verifier=`{pcv['cartridge_verifier']}`)"
            )
        if exo.get("suggested") and exo.get("hint"):
            lines.append(f"- **Brownfield `/exorcise`:** {exo['hint']}")
        lines.append("")
        return "\n".join(lines).rstrip() + "\n"


def build_repo_snapshot(
    repo_root: str | Path,
    *,
    skip_dirs: frozenset[str] = DEFAULT_SKIP_DIRS,
) -> tuple[RepoSnapshot, list[tuple[str, int]]]:
    """Single-pass filesystem walk returning a ``RepoSnapshot`` and source-file size tuples."""
    root = Path(repo_root).resolve()
    if not root.exists():
        raise FileNotFoundError(f"Repository root does not exist: {root}")
    if not root.is_dir():
        raise NotADirectoryError(f"Repository root is not a directory: {root}")
    rel_files: list[str] = []
    top_dirs: list[str] = []
    ext_counts: dict[str, int] = {}
    source_sizes: list[tuple[str, int]] = []

    def _on_walk_error(exc: OSError) -> None:
        if exc.filename is not None and Path(exc.filename).resolve() == root:
            raise exc

    for dirpath, dirnames, filenames in os.walk(root, onerror=_on_walk_error):
        rel_dir = os.path.relpath(dirpath, root)
        is_top = rel_dir == "."

        rel_parts = () if is_top else tuple(rel_dir.replace("\\", "/").split("/"))

        # Prune heavy vendor/build directories in-place
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in skip_dirs
            and not d.endswith(".egg-info")
            and not (d == "worktrees" and rel_parts and rel_parts[-1] == ".ops")
        )
        if is_top:
            top_dirs = list(dirnames)

        prefix = "" if is_top else rel_dir.replace("\\", "/") + "/"
        for fname in sorted(filenames):
            rel_path = f"{prefix}{fname}"
            rel_files.append(rel_path)

            _, ext = os.path.splitext(fname)
            ext_lower = ext.lower()
            if ext_lower:
                ext_counts[ext_lower] = ext_counts.get(ext_lower, 0) + 1
                if ext_lower in _SOURCE_EXTENSIONS:
                    try:
                        size = os.path.getsize(os.path.join(dirpath, fname))
                        source_sizes.append((rel_path, size))
                    except OSError:
                        pass

    snapshot = RepoSnapshot(
        repo_root=root,
        rel_files=tuple(rel_files),
        top_dirs=tuple(top_dirs),
        ext_counts=ext_counts,
    )
    return snapshot, source_sizes


def _compute_hotspots(
    repo_root: Path,
    source_sizes: list[tuple[str, int]],
    top_n: int = 5,
) -> list[dict[str, Any]]:
    """Identify largest source files by LOC using fast byte-newline counting on top candidates."""
    if not source_sizes or top_n <= 0:
        return []
    # Only read the largest source files by byte size to keep profiling <3s
    candidates = sorted(source_sizes, key=lambda item: (-item[1], item[0]))[: top_n * 2]
    scored: list[dict[str, Any]] = []
    for rel_path, size_bytes in candidates:
        full = repo_root / rel_path
        try:
            data = full.read_bytes()
            loc = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        except OSError:
            continue
        if loc >= 300:
            scored.append(
                {
                    "path": rel_path,
                    "loc": loc,
                    "bytes": size_bytes,
                    "risk_reason": "monolith_god_file" if loc >= 800 else "high_contention_surface",
                }
            )
    scored.sort(key=lambda item: (-item["loc"], item["path"]))
    return scored[:top_n]


def _detect_brownfield_signals(snapshot: RepoSnapshot) -> tuple[list[dict[str, Any]], list[str]]:
    """Detect oversized AI/editor rule files AND all discovered agent rule context files."""
    signals: list[dict[str, Any]] = []
    discovered_rule_files: list[str] = []
    for rel_path in snapshot.rel_files:
        norm = rel_path.lower()
        basename = norm.rsplit("/", 1)[-1]
        if norm in _BROWNFIELD_RULE_FILES or basename in _BROWNFIELD_RULE_FILES:
            discovered_rule_files.append(rel_path)
            full = snapshot.repo_root / rel_path
            try:
                data = full.read_bytes()
            except OSError:
                continue
            byte_len = len(data)
            line_count = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
            if line_count >= _BROWNFIELD_LINE_THRESHOLD or byte_len >= _BROWNFIELD_BYTE_THRESHOLD:
                signals.append(
                    {
                        "path": rel_path,
                        "lines": line_count,
                        "bytes": byte_len,
                        "signal": "rule_bloat",
                        "recommendation": "Run /exorcise to compost oversized rule bloat into lean invariants.",
                    }
                )
    return signals, discovered_rule_files


def _dedupe_preserve(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _has_recorded_stack_profile_commands(
    ops_dir: Path, selected_commands: dict[str, list[str]],
) -> bool:
    """Return True if *ops_dir* already logged these exact selected stack commands."""
    ledger = ops_dir / "capability_ledger.jsonl"
    if not ledger.is_file():
        return False
    import json

    try:
        for raw_line in ledger.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                continue
            if row.get("capability_id") != __name__:
                continue
            detail = row.get("detail")
            if not isinstance(detail, dict):
                continue
            if detail.get("event") != "stack_profile_commands_selected":
                continue
            effect = detail.get("decision_effect")
            if isinstance(effect, dict):
                delta = effect.get("behavioral_delta")
                if isinstance(delta, dict) and delta.get("after") == selected_commands:
                    return True
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return False


def profile_repo(
    repo_root: str | Path,
    *,
    skip_dirs: frozenset[str] = DEFAULT_SKIP_DIRS,
    ops_dir: str | Path | None = None,
    emit_ledger: bool = True,
    include_runtime_capabilities: bool = False,
) -> StackProfileReport:
    """Profile once. Init creates .ops before dispatch, while fresh previews stay read-only."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()

    snapshot, source_sizes = build_repo_snapshot(root, skip_dirs=skip_dirs)

    session_ops = Path(ops_dir) if ops_dir is not None else root / ".ops"
    record_session = emit_ledger and (ops_dir is not None or session_ops.is_dir())
    detection_receipt: dict[str, Any] = {}
    detections = detect_registered_stacks(
        snapshot,
        ops_dir=session_ops if record_session else None,
        receipt_out=detection_receipt,
    )

    hotspots = _compute_hotspots(root, source_sizes)
    brownfield_signals, discovered_rule_files = _detect_brownfield_signals(snapshot)

    build_cmds: list[str] = []
    test_cmds: list[str] = []
    verify_cmds: list[str] = []
    lint_cmds: list[str] = []
    risk_globs: list[str] = []
    owned_globs: list[str] = []
    cartridges: list[str] = []
    smartscripts: list[str] = []
    specialists: list[str] = []

    for det in detections:
        build_cmds.extend(det.build_commands)
        test_cmds.extend(det.test_commands)
        verify_cmds.extend(det.verify_commands)
        lint_cmds.extend(det.lint_commands)
        risk_globs.extend(det.risk_globs)
        owned_globs.extend(det.owned_globs)
        cartridges.extend(det.domain_cartridges)
        smartscripts.extend(det.smartscripts)
        specialists.extend(det.recommended_specialists)

    readiness = _build_onboarding_readiness(
        brownfield_signals=brownfield_signals,
        discovered_rule_files=discovered_rule_files,
    )
    runtime_caps: dict[str, Any] = {}
    if include_runtime_capabilities:
        from fractalpus.stack_profiler.runtime_capability_probe import (
            probe_runtime_capabilities,
        )

        runtime_caps = probe_runtime_capabilities().to_dict()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    report = StackProfileReport(
        repo_root=str(root),
        elapsed_ms=elapsed_ms,
        total_files_scanned=len(snapshot.rel_files),
        stacks=detections,
        hotspots=hotspots,
        brownfield_signals=brownfield_signals,
        discovered_rule_files=discovered_rule_files,
        recommended_commands={
            "build": _dedupe_preserve(build_cmds),
            "test": _dedupe_preserve(test_cmds),
            "verify": _dedupe_preserve(verify_cmds),
            "lint": _dedupe_preserve(lint_cmds),
        },
        disjoint_risk_globs=_dedupe_preserve(risk_globs),
        suggested_owned_globs=_dedupe_preserve(owned_globs),
        domain_cartridges=_dedupe_preserve(cartridges),
        smartscripts=_dedupe_preserve(smartscripts),
        recommended_specialists=_dedupe_preserve(specialists),
        onboarding_readiness=readiness,
        detection_receipt=detection_receipt,
        runtime_capabilities=runtime_caps,
    )
    if record_session:
        selected_commands = {
            kind: commands
            for kind, commands in report.recommended_commands.items()
            if commands
        }
        if not _has_recorded_stack_profile_commands(session_ops, selected_commands):
            from fractalpus.autophagy.runtime import record_consumer_decision

            record_consumer_decision(
                session_ops,
                producer=__name__,
                consumer="fractalpus.stack_profiler.detector.StackProfileReport",
                phase="session_start",
                event="stack_profile_commands_selected",
                before={},
                after=selected_commands,
            )
    return report
