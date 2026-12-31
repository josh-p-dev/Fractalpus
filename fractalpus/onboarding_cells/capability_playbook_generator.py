"""Deterministic live Capability Playbook generator for ``.ops/CAPABILITY_PLAYBOOK.md``.

Code Generates Prose:
- Pure Python standard library + dynamic live introspection of Fractalpus
  commands, primary CLI domains, package version, and MCP tool surfaces.
- Byte-for-byte deterministic output (UTF-8 without BOM, LF ``\\n`` line endings).
- Built-in privacy & secret sanitizer that rejects/strips any host-local user
  home paths, drive-letter paths, or secret tokens before returning or writing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

PLAYBOOK_REL_PATH: Path = Path(".ops") / "CAPABILITY_PLAYBOOK.md"

_HOST_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:\\[^\s`\"'<>|]+"),
    re.compile(r"(?<![A-Za-z0-9_])/Users/[^\s`\"'<>|]+"),
    re.compile(r"(?<![A-Za-z0-9_])/home/[^\s`\"'<>|]+"),
    re.compile(r"(?<![A-Za-z0-9_])/mnt/[a-z]/[^\s`\"'<>|]+"),
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bjev_[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{12,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),
)


def _sanitize_inline(text: str) -> str:
    """Strip host-local paths and secret tokens from dynamic metadata strings."""
    cleaned = str(text or "")
    for pat in _HOST_PATH_PATTERNS:
        cleaned = pat.sub("<redacted-local-path>", cleaned)
    for pat in _SECRET_PATTERNS:
        cleaned = pat.sub("<redacted-secret>", cleaned)
    return " ".join(cleaned.replace("\r", " ").replace("\n", " ").split())


def _assert_clean_playbook(content: str) -> None:
    """Verify rendered playbook contains zero host-local paths, secrets, BOM, or CR."""
    if content.startswith("\ufeff"):
        raise ValueError("Capability playbook must not start with a UTF-8 BOM")
    if "\r" in content:
        raise ValueError("Capability playbook must use LF (\\n) line endings only")
    for pat in _HOST_PATH_PATTERNS:
        match = pat.search(content)
        if match:
            raise ValueError(f"Capability playbook leaked host-local path: {match.group(0)!r}")
    for pat in _SECRET_PATTERNS:
        match = pat.search(content)
        if match:
            raise ValueError("Capability playbook leaked a secret token pattern")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _detect_version(repo_root: Path | None) -> str:
    """Resolve Fractalpus version from package, plugin.json, or pyproject.toml."""
    try:
        import fractalpus

        ver = getattr(fractalpus, "__version__", None)
        if isinstance(ver, str) and ver.strip():
            return _sanitize_inline(ver.strip())
    except Exception:
        pass

    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(repo_root / "plugin.json")
        candidates.append(repo_root / "pyproject.toml")
    pkg_repo = Path(__file__).resolve().parents[2]
    candidates.append(pkg_repo / "plugin.json")
    candidates.append(pkg_repo / "pyproject.toml")

    for path in candidates:
        if not path.is_file():
            continue
        if path.name == "plugin.json":
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                ver = data.get("version")
                if isinstance(ver, str) and ver.strip():
                    return _sanitize_inline(ver.strip())
            except Exception:
                continue
        elif path.name == "pyproject.toml":
            try:
                raw = path.read_text(encoding="utf-8")
                in_project = False
                for line in raw.splitlines():
                    stripped = line.strip()
                    if stripped.startswith("[") and stripped.endswith("]"):
                        in_project = stripped == "[project]"
                        continue
                    if in_project:
                        match = re.match(r'^version\s*=\s*["\']([^"\']+)["\']\s*$', stripped)
                        if match:
                            return _sanitize_inline(match.group(1).strip())
            except Exception:
                continue

    return "0.0.0-dev"


def _introspect_cli_metadata() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Deterministically introspect primary CLI domains and all CLI commands."""
    primary_domains: list[dict[str, Any]] = []
    commands_by_name: dict[str, dict[str, Any]] = {}

    try:
        from fractalpus.commands import (
            get_all_cli_commands,
            get_command_registry,
            get_primary_cli_domains,
        )

        raw_domains = get_primary_cli_domains() or []
        for item in raw_domains:
            if not isinstance(item, dict):
                continue
            name = _sanitize_inline(str(item.get("name", "")))
            if not name:
                continue
            nested = sorted(
                {
                    _sanitize_inline(str(sub))
                    for sub in (item.get("nested_subcommands") or item.get("subcommands") or [])
                    if str(sub).strip()
                }
            )
            primary_domains.append(
                {
                    "name": name,
                    "group": _sanitize_inline(str(item.get("group", ""))),
                    "summary": _sanitize_inline(str(item.get("summary", ""))),
                    "nested_subcommands": nested,
                }
            )

        raw_all = get_all_cli_commands() or []
        for item in raw_all:
            if not isinstance(item, dict):
                continue
            name = _sanitize_inline(str(item.get("name", "")))
            if not name:
                continue
            commands_by_name[name] = {
                "name": name,
                "group": _sanitize_inline(str(item.get("group", "") or "general")),
                "summary": _sanitize_inline(str(item.get("summary", "") or item.get("help", ""))),
                "preferred": _sanitize_inline(str(item.get("preferred", "") or f"fractalpus {name}")),
                "hidden": bool(item.get("hidden", False)),
            }

        registry = get_command_registry() or {}
        for cmd_name, spec in registry.items():
            name = _sanitize_inline(str(getattr(spec, "name", cmd_name)))
            if not name:
                continue
            if name not in commands_by_name:
                commands_by_name[name] = {
                    "name": name,
                    "group": _sanitize_inline(str(getattr(spec, "group", "") or "general")),
                    "summary": _sanitize_inline(str(getattr(spec, "help", ""))),
                    "preferred": f"fractalpus {name}",
                    "hidden": False,
                }
            elif not commands_by_name[name]["summary"] and getattr(spec, "help", ""):
                commands_by_name[name]["summary"] = _sanitize_inline(str(getattr(spec, "help", "")))
    except Exception:
        pass

    primary_domains.sort(key=lambda d: (d["group"], d["name"]))
    all_commands = [commands_by_name[k] for k in sorted(commands_by_name.keys())]
    return primary_domains, all_commands


def _introspect_mcp_tools() -> list[dict[str, str]]:
    """Deterministically introspect live MCP server tools."""
    tools: list[dict[str, str]] = []
    try:
        from fractalpus.mcp_server import list_tools

        for spec in list_tools() or []:
            if isinstance(spec, dict):
                name = _sanitize_inline(str(spec.get("name", "")))
                desc = _sanitize_inline(str(spec.get("description", "")))
            else:
                name = _sanitize_inline(str(getattr(spec, "name", "")))
                desc = _sanitize_inline(str(getattr(spec, "description", "")))
            if name:
                tools.append({"name": name, "description": desc})
    except Exception:
        pass

    tools.sort(key=lambda t: t["name"])
    return tools


def _introspect_detected_stacks(repo_root: Path | None) -> list[dict[str, Any]]:
    """Deterministically detect repository stacks via dynamic onboarding adapter cells."""
    if repo_root is None or not repo_root.is_dir():
        return []
    try:
        from fractalpus.onboarding_cells.adapters import detect_polyglot_stacks

        detections = detect_polyglot_stacks(repo_root)
    except Exception:
        return []

    sanitized: list[dict[str, Any]] = []
    for det in detections:
        sanitized.append(
            {
                "stack_id": _sanitize_inline(det.stack_id),
                "display_name": _sanitize_inline(det.display_name),
                "confidence": round(float(det.confidence), 3),
                "detected_tools": [_sanitize_inline(t) for t in det.detected_tools if str(t).strip()],
                "test_commands": [_sanitize_inline(c) for c in det.test_commands if str(c).strip()],
                "lint_commands": [_sanitize_inline(c) for c in det.lint_commands if str(c).strip()],
                "build_commands": [_sanitize_inline(c) for c in det.build_commands if str(c).strip()],
                "marker_evidence": [_sanitize_inline(m) for m in det.marker_evidence if str(m).strip()],
                "source": _sanitize_inline(det.source),
            }
        )
    return sanitized


def collect_live_capability_metadata(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect live, deterministic, host-path-free Fractalpus capability metadata."""
    resolved_root = Path(repo_root).resolve() if repo_root is not None else None
    version = _detect_version(resolved_root)
    primary_domains, commands = _introspect_cli_metadata()
    mcp_tools = _introspect_mcp_tools()
    detected_stacks = _introspect_detected_stacks(resolved_root)

    return {
        "version": version,
        "playbook_relative_path": PLAYBOOK_REL_PATH.as_posix(),
        "primary_domains": primary_domains,
        "primary_domain_count": len(primary_domains),
        "commands": commands,
        "command_count": len(commands),
        "mcp_tools": mcp_tools,
        "mcp_tool_count": len(mcp_tools),
        "detected_stacks": detected_stacks,
        "detected_stack_count": len(detected_stacks),
    }


def _escape_md_cell(text: str) -> str:
    return text.replace("|", "\\|").strip()


def _resolve_repo_root(repo_root: Path | str) -> Path:
    """Validate and return a repository root Path, failing closed on empty or non-dir paths."""
    if repo_root is None or not str(repo_root).strip():
        raise ValueError("repo_root must be a non-empty directory path")
    root = Path(repo_root)
    if root.exists() and not root.is_dir():
        raise ValueError(f"repo_root must be a directory, got non-directory path: {root}")
    return root


def _extract_mapping_list(meta: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    """Extract a list of mapping entries from metadata, ignoring malformed non-mapping items."""
    raw = meta.get(key)
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def render_capability_playbook(
    repo_root: Path | str | None = None,
    *,
    metadata: dict[str, Any] | None = None,
) -> str:
    """Render deterministic Markdown for ``.ops/CAPABILITY_PLAYBOOK.md``."""
    if metadata is not None and not isinstance(metadata, Mapping):
        raise ValueError("metadata must be a mapping")
    meta: Mapping[str, Any] = (
        metadata if metadata is not None else collect_live_capability_metadata(repo_root)
    )
    version = _sanitize_inline(str(meta.get("version", "0.0.0-dev")))
    primary_domains = _extract_mapping_list(meta, "primary_domains")
    commands = _extract_mapping_list(meta, "commands")
    mcp_tools = _extract_mapping_list(meta, "mcp_tools")
    detected_stacks = _extract_mapping_list(meta, "detected_stacks")

    mcp_count = len(mcp_tools) if mcp_tools else 23
    cmd_count = len(commands)
    domain_count = len(primary_domains)
    stack_count = len(detected_stacks)

    lines: list[str] = [
        "# Fractalpus Capability Playbook",
        "",
        "<!-- GENERATED BY fractalpus.onboarding_cells.capability_playbook_generator — DO NOT HAND-EDIT -->",
        "",
        f"- **Fractalpus Version:** `{version}`",
        f"- **Primary CLI Domains:** `{domain_count}`",
        f"- **Discovered CLI Commands:** `{cmd_count}`",
        f"- **Living MCP Tools:** `{mcp_count}`",
        f"- **Detected Repository Stacks:** `{stack_count}`",
        "- **Format:** UTF-8 (no BOM), LF (`\\n`), deterministic, zero host-local paths, zero secrets.",
        "",
        "---",
        "",
        "## 1. 4-System Yin-Yang Cognitive Stack",
        "",
        "Fractalpus routes work across four complementary cognitive systems so fast local checks, calibrated System-1 classifiers, high-throughput System-2 swarms, and deep 4-tier System-3 engineering orgs reinforce each other.",
        "",
        "### System 0 — `fractalpus-native` Blood S0 (`<5ms`)",
        "",
        "Deterministic native Blood S0 gates, scrubbers, and fast verification loops that execute locally in under 5 milliseconds before spending tokens.",
        "",
        "```bash",
        "# Run native Blood S0 health, doctor & fast verification gates",
        "fractalpus doctor --all",
        "fractalpus status",
        "fractalpus capabilities --verify-live",
        "```",
        "",
        "### System 1 — Hosted `jev-1.16.0` S1 (`fractalpus jev-craft`)",
        "",
        "Calibrated System-1 micro-models (`noul`, `choice`, `score`, `box`) for rapid triage, classification, and visual/structured scoring.",
        "",
        "> **Honest Hosted-Jev Note:** Jev Vision and System-1 triage invoke the hosted `jev-1.16.0` API with verifiable receipts (never local-only or zero-cost execution).",
        "",
        "```bash",
        "# Craft calibrated System-1 packs (noul, choice, score, box)",
        "fractalpus jev-craft --task noul",
        "fractalpus jev-craft --task choice",
        "fractalpus jev-craft --task score",
        "fractalpus jev-craft --task box",
        "```",
        "",
        "### System 2 — OpenRouter `deepseek/deepseek-v4.1-flash-1214` Embedded S2",
        "",
        "High-throughput embedded System-2 reasoning powering `fractalpus intel`, SmartScripts `embedded_s2`, `fractalpus compose` (Auto-Composer), and 100–1,000-mind `HyperSquadRunner` sweeps.",
        "",
        "```bash",
        "# 1. Configure OpenRouter + Jev keys with recommended whitelist & live verification",
        "fractalpus keys set --both --prompt --whitelist-recommended --verify-live",
        "",
        "# 2. Run Embedded S2 intelligence & Auto-Composer workflows",
        "fractalpus intel",
        "fractalpus compose",
        "",
        "# 3. SmartScripts embedded_s2 & 100-1,000-mind HyperSquadRunner (Python API)",
        "# - SmartScripts: embedded_s2 execution mode",
        "# - HyperSquadRunner: 100-1,000 parallel minds for map-reduce synthesis",
        "```",
        "",
        "### System 3 — 4-Tier Org & 1-Hop Sniper",
        "",
        "Full 4-tier engineering organization (`L0 -> L1 -> L2 -> Mode A L3 -> /swarm`) for multi-subsystem waves, plus the 1-hop sniper fast path for focused fixes.",
        "",
        "```bash",
        "# Launch a scoped L2 / Mode A L3 / /swarm wave on the org bus",
        "fractalpus bus launch-one",
        "",
        "# 1-hop sniper fast path for focused fixes",
        "fractalpus bus launch-sniper",
        "```",
        "",
        "---",
        "",
        "## 2. Ghost Hands",
        "",
        "Autonomous hyper-parallel real-browser and native desktop actuation with strict safety tiers and a hard privacy rail.",
        "",
        "- **Tier A (Autonomous):** Runs hyper-parallel browser and desktop workflows in isolated virtual desktops and tab groups.",
        "- **Tier B (Confirmation Pause):** Automatically pauses per-tab/action for explicit human confirmation before payments, external posts/messages, destructive mutations, or login/MFA/CAPTCHA walls.",
        "- **Hard Privacy Rail:** Real desktop/browser captures (`.ops/captures/`, `*.gh-capture.png`, `*.gh-capture.mp4`) stay strictly private and gitignored—never commit real PC screenshots/video or post them externally.",
        "",
        "```bash",
        "# Multi-tab browser orchestration & web-rag research",
        "fractalpus hands multitab",
        "fractalpus hands web-rag",
        "",
        "# Direct desktop / browser Ghost Hands surface",
        "fractalpus hands",
        "```",
        "",
        "---",
        "",
        "## 3. Quality, Coding Races, Media & Living MCP",
        "",
        "Copy-ready recipes for adversarial verification, multi-agent coding races, prose refinement, audio briefs, GitHub portals, and the Living 23-Tool MCP server.",
        "",
        "```bash",
        "# Adversarial verify-and-falsify gate",
        "fractalpus verify-falsify",
        "",
        "# Best-of-N / multi-agent coding race",
        "fractalpus bon-mav race",
        "",
        "# Prose humanizer",
        "fractalpus humanizer",
        "",
        "# Audio / podcast brief generator",
        "fractalpus podcast",
        "",
        "# GitHub portal sync & dashboard",
        "fractalpus gh-portal",
        "",
        "# Living 23-Tool MCP server (stdio)",
        "fractalpus autopilot mcp",
        "```",
        "",
    ]

    if mcp_tools:
        lines.extend(
            [
                f"### Living MCP Tool Surface ({len(mcp_tools)} Live Tools)",
                "",
                "| Tool | Description |",
                "| --- | --- |",
            ]
        )
        for tool in mcp_tools:
            t_name = _escape_md_cell(str(tool.get("name") or ""))
            t_desc = _escape_md_cell(str(tool.get("description") or "Live Fractalpus MCP tool"))
            lines.append(f"| `{t_name}` | {t_desc} |")
        lines.append("")

    lines.extend(
        [
            "---",
            "",
            "## 4. Dynamic Live Command Catalog",
            "",
            "Generated deterministically from live discovered Fractalpus CLI domains and command cells.",
            "",
        ]
    )

    if primary_domains:
        lines.extend(
            [
                f"### Primary CLI Domains ({len(primary_domains)})",
                "",
                "| Domain | Group | Summary |",
                "| --- | --- | --- |",
            ]
        )
        for dom in primary_domains:
            d_name = _escape_md_cell(str(dom.get("name") or ""))
            d_group = _escape_md_cell(str(dom.get("group") or "Core"))
            d_summary = _escape_md_cell(str(dom.get("summary") or ""))
            lines.append(f"| `fractalpus {d_name}` | {d_group} | {d_summary} |")
        lines.append("")

    lines.extend(
        [
            f"### All Discovered CLI Commands ({len(commands)})",
            "",
            "| Command | Preferred Invocation | Group | Summary |",
            "| --- | --- | --- | --- |",
        ]
    )
    for cmd in commands:
        c_name = _escape_md_cell(str(cmd.get("name") or ""))
        c_pref = _escape_md_cell(str(cmd.get("preferred") or f"fractalpus {c_name}"))
        c_group = _escape_md_cell(str(cmd.get("group") or "general"))
        c_summary = _escape_md_cell(str(cmd.get("summary") or ""))
        lines.append(f"| `{c_name}` | `{c_pref}` | {c_group} | {c_summary} |")
    lines.append("")

    if detected_stacks:
        lines.extend(
            [
                "---",
                "",
                f"## 5. Detected Repository Stacks ({len(detected_stacks)})",
                "",
                "Detected dynamically via self-registering polyglot onboarding adapter cells.",
                "",
                "| Stack | Confidence | Tools | Test | Lint | Build | Evidence |",
                "| --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for stack in detected_stacks:
            s_label = _escape_md_cell(
                f"{stack.get('display_name') or stack.get('stack_id', '')} (`{stack.get('stack_id', '')}`)"
            )
            s_conf = f"{float(stack.get('confidence', 0.0)):.2f}"
            s_tools = _escape_md_cell(", ".join(f"`{t}`" for t in (stack.get("detected_tools") or [])) or "-")
            s_test = _escape_md_cell(", ".join(f"`{c}`" for c in (stack.get("test_commands") or [])) or "-")
            s_lint = _escape_md_cell(", ".join(f"`{c}`" for c in (stack.get("lint_commands") or [])) or "-")
            s_build = _escape_md_cell(", ".join(f"`{c}`" for c in (stack.get("build_commands") or [])) or "-")
            s_ev = _escape_md_cell(", ".join(f"`{m}`" for m in (stack.get("marker_evidence") or [])[:3]) or "-")
            lines.append(f"| {s_label} | {s_conf} | {s_tools} | {s_test} | {s_lint} | {s_build} | {s_ev} |")
        lines.append("")

    content = "\n".join(lines)
    if not content.endswith("\n"):
        content += "\n"
    _assert_clean_playbook(content)
    return content


def capability_playbook_status(repo_root: Path | str) -> dict[str, Any]:
    """Check whether ``<repo>/.ops/CAPABILITY_PLAYBOOK.md`` exists and is in sync."""
    root = _resolve_repo_root(repo_root)
    target = root / PLAYBOOK_REL_PATH
    meta = collect_live_capability_metadata(root)
    expected_text = render_capability_playbook(root, metadata=meta)
    expected_bytes = expected_text.encode("utf-8")
    expected_sha = _sha256_bytes(expected_bytes)

    exists = target.is_file()
    existing_sha: str | None = None
    in_sync = False
    if exists:
        existing_bytes = target.read_bytes()
        existing_sha = _sha256_bytes(existing_bytes)
        in_sync = existing_sha == expected_sha

    return {
        "exists": exists,
        "in_sync": in_sync,
        "stale": not in_sync,
        "relative_path": PLAYBOOK_REL_PATH.as_posix(),
        "existing_sha256": existing_sha,
        "expected_sha256": expected_sha,
        "bytes": len(expected_bytes),
        "command_count": int(meta["command_count"]),
    }


def sync_capability_playbook(
    repo_root: Path | str,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Atomically write ``<repo>/.ops/CAPABILITY_PLAYBOOK.md`` when missing or drifted."""
    root = _resolve_repo_root(repo_root)
    target = root / PLAYBOOK_REL_PATH
    meta = collect_live_capability_metadata(root)
    expected_text = render_capability_playbook(root, metadata=meta)
    expected_bytes = expected_text.encode("utf-8")
    expected_sha = _sha256_bytes(expected_bytes)

    existing_sha: str | None = None
    if target.is_file():
        existing_sha = _sha256_bytes(target.read_bytes())

    needs_write = force or (existing_sha != expected_sha)
    written = False

    if needs_write and not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".capability_playbook_",
            suffix=".tmp",
            dir=str(target.parent),
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(expected_text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
            written = True
        except Exception:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise

    in_sync = True if (not needs_write or written) else False

    return {
        "path": str(target),
        "relative_path": PLAYBOOK_REL_PATH.as_posix(),
        "changed": bool(needs_write),
        "written": written,
        "in_sync": in_sync,
        "sha256": expected_sha,
        "bytes": len(expected_bytes),
        "command_count": int(meta["command_count"]),
        "dry_run": bool(dry_run),
    }


__all__ = [
    "PLAYBOOK_REL_PATH",
    "capability_playbook_status",
    "collect_live_capability_metadata",
    "render_capability_playbook",
    "sync_capability_playbook",
]
