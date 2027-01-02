"""Action-time capability index builder and standalone CapabilityContextPacket assembly."""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


def action_index_manifest(
    root: Path,
    *,
    local_ops_dir: Path,
    primary_ops_dir: Path | None,
    smartscripts_dir: Path,
    ledger_path: Path,
    receipts_path: Path,
    resolved_cfg_path: Path,
    ops_roles_dir: Path,
    skip_untracked_ops_smartscripts: bool,
    has_task_context: bool,
    facade: Any,
) -> dict[str, Any]:
    """Collect the O(1) cache invalidation manifest for the action-time capability index."""
    files: list[Path] = [
        root / "fractalpus.config.json",
        resolved_cfg_path,
        local_ops_dir / "fractalpus.json",
        ledger_path,
        receipts_path,
    ]
    if primary_ops_dir is not None and primary_ops_dir != local_ops_dir:
        files.append(primary_ops_dir / "fractalpus.json")
    for ops_dir in (local_ops_dir, primary_ops_dir):
        if ops_dir is not None:
            files.append(ops_dir / "fractalpus.local.json")
            files.append(ops_dir / "ORG_CONFIG.json")

    nested_ss: tuple[Path, ...] = () if skip_untracked_ops_smartscripts else (smartscripts_dir,)
    nested_skills: tuple[Path, ...] = (root / ".agents" / "skills",) if has_task_context else ()
    dirs: tuple[Path, ...] = (
        (
            root / "pcp" / "roles",
            ops_roles_dir,
            root / "fractalpus" / "commands",
            root / "fractalpus-native",
            root / "compiler",
            root / "blood",
            local_ops_dir / "blood",
        )
        if has_task_context
        else ()
    )
    return facade.collect_capability_manifest(
        files=files,
        dirs=dirs,
        nested_skill_dirs=nested_skills,
        nested_smartscript_dirs=nested_ss,
        read_bytes_for_hash=False,
    )


def build_action_time_capability_index(
    repo_root: Path | str,
    task_context: str | dict[str, Any] | None = None,
    *,
    max_hints: int = 6,
    budget_ms: float = 50.0,
    facade: Any,
) -> dict[str, Any]:
    """Build a fast (<50ms), pure-stdlib action-time capability & SmartScript index."""
    t0 = time.perf_counter()
    root = facade._normalize_git_repo_root(Path(repo_root).expanduser().resolve())
    local_ops_dir = root / ".ops"
    primary_root = facade._resolve_primary_repo_root_safe(root)
    primary_ops_dir = (primary_root / ".ops") if primary_root is not None else None
    is_worktree_env = primary_root is not None or bool(os.environ.get("GIT_DIR")) or (root / ".git").is_file()

    def _ops_dir_for(filename: str) -> Path:
        if not is_worktree_env:
            return local_ops_dir
        return facade._resolve_ops_dir(root, filename=filename)

    smartscripts_dir = _ops_dir_for("smartscripts") / "smartscripts"
    is_sync_docs = facade._is_called_from_sync_living_docs()
    skip_untracked_ops_smartscripts = is_sync_docs and (
        facade._is_ops_gitignored(root)
        or (primary_ops_dir is not None and smartscripts_dir.parent == primary_ops_dir)
    )
    resolved_cfg_path = _ops_dir_for("fractalpus.json") / "fractalpus.json"
    ledger_path = _ops_dir_for("capability_ledger.jsonl") / "capability_ledger.jsonl"
    receipts_path = smartscripts_dir / "exec_receipts.jsonl"
    ops_roles_dir = _ops_dir_for("roles") / "roles"
    ctx_tokens_probe, _ = facade._extract_context_tokens(task_context)

    cache_key = facade._action_index_cache_key(
        root, task_context, max_hints, is_sync_docs=is_sync_docs
    )

    def _manifest_fn() -> dict[str, Any]:
        return facade._action_index_manifest(
            root,
            local_ops_dir=local_ops_dir,
            primary_ops_dir=primary_ops_dir,
            smartscripts_dir=smartscripts_dir,
            ledger_path=ledger_path,
            receipts_path=receipts_path,
            resolved_cfg_path=resolved_cfg_path,
            ops_roles_dir=ops_roles_dir,
            skip_untracked_ops_smartscripts=skip_untracked_ops_smartscripts,
            has_task_context=bool(ctx_tokens_probe),
        )

    def _build_fn() -> dict[str, Any]:
        return facade._build_action_time_capability_index_uncached(
            root=root,
            local_ops_dir=local_ops_dir,
            primary_ops_dir=primary_ops_dir,
            smartscripts_dir=smartscripts_dir,
            skip_untracked_ops_smartscripts=skip_untracked_ops_smartscripts,
            resolved_cfg_path=resolved_cfg_path,
            ledger_path=ledger_path,
            receipts_path=receipts_path,
            ops_roles_dir=ops_roles_dir,
            task_context=task_context,
            max_hints=max_hints,
            budget_ms=budget_ms,
            t0=t0,
        )

    result = facade.load_or_build_capability_index(
        cache_key,
        manifest_fn=_manifest_fn,
        build_fn=_build_fn,
        cache=facade._CAPABILITY_INDEX_CACHE,
        persist=False,
    )
    result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    return result


def build_action_time_capability_index_uncached(
    *,
    root: Path,
    local_ops_dir: Path,
    primary_ops_dir: Path | None,
    smartscripts_dir: Path,
    skip_untracked_ops_smartscripts: bool,
    resolved_cfg_path: Path,
    ledger_path: Path,
    receipts_path: Path,
    ops_roles_dir: Path,
    task_context: str | dict[str, Any] | None,
    max_hints: int,
    budget_ms: float,
    t0: float,
    facade: Any,
) -> dict[str, Any]:
    """Uncached builder backing ``build_action_time_capability_index``."""
    read_json_safe = facade._read_json_safe
    read_head_text = facade._read_head_text
    score_capability = facade._score_capability

    # 1. Scan .ops/smartscripts/ (worktree-local overrides primary)
    smartscripts: list[dict[str, Any]] = []
    smartscripts_meta: dict[str, str] = {}
    if not skip_untracked_ops_smartscripts and smartscripts_dir.is_dir():
        for entry in sorted(smartscripts_dir.iterdir(), key=lambda p: p.name):
            if entry.name == "capability_index.json":
                continue
            if entry.is_file() and entry.suffix == ".json" and not entry.name.startswith("."):
                doc = read_json_safe(entry)
                if not doc:
                    continue
                skill_id = str(doc.get("slug") or entry.stem)
                if any(s["skill_id"] == skill_id for s in smartscripts):
                    continue
                status = str(doc.get("status") or "enabled").strip().lower()
                enabled = status not in {"disabled", "degraded", "quarantined", "retired"}
                smartscripts.append(
                    {
                        "skill_id": skill_id,
                        "active_version": doc.get("schema_version", "1.0"),
                        "enabled": enabled,
                        "degraded": status == "degraded",
                        "status": "enabled" if enabled else status,
                    }
                )
                smartscripts_meta[skill_id] = " ".join(
                    str(x) for x in (doc.get("pattern", ""), doc.get("command", ""), doc.get("description", "")) if x
                )
                continue
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            skill_id = entry.name
            active = read_json_safe(entry / "active.json")
            health = read_json_safe(entry / "health.json")
            active_version = active.get("active_version", active.get("version"))
            manifest: dict[str, Any] = {}
            if active_version is not None:
                ver_num = str(active_version).lstrip("v")
                manifest = read_json_safe(entry / f"v{ver_num}.manifest.json")

            has_active = bool(active)
            rollback_disabled = bool(
                active.get("rollback_disabled")
                or manifest.get("rollback_disabled")
                or health.get("rollback_disabled")
            )
            health_state = str(
                health.get("health_state")
                or active.get("health_state")
                or manifest.get("health_state")
                or ""
            ).strip().lower()
            degraded = bool(
                active.get("degraded")
                or manifest.get("degraded")
                or health.get("degraded")
                or active.get("status") == "degraded"
                or manifest.get("status") == "degraded"
                or health_state in {"degraded", "quarantined", "retired"}
            )
            enabled = bool(active.get("enabled", manifest.get("enabled", has_active)))
            if rollback_disabled:
                enabled = False
                status = "rollback_disabled"
            elif health_state in {"quarantined", "retired", "cooling"}:
                enabled = False
                status = health_state
            else:
                status = "degraded" if degraded else ("enabled" if enabled else "disabled")
            smartscripts.append(
                {
                    "skill_id": skill_id,
                    "active_version": active_version,
                    "enabled": enabled,
                    "degraded": degraded,
                    "rollback_disabled": rollback_disabled,
                    "health_state": health_state or status,
                    "status": status,
                }
            )
            smartscripts_meta[skill_id] = " ".join(
                str(x)
                for x in (
                    manifest.get("workflow_name", ""),
                    manifest.get("description", ""),
                    active.get("description", ""),
                )
                if x
            )

    # 2. Scan config (fractalpus.config.json + primary .ops/fractalpus.json + local .ops/fractalpus.json)
    capabilities: dict[str, bool] = {}
    loaded_cfgs: list[dict[str, Any]] = []
    cfg_paths: list[Path] = [root / "fractalpus.config.json"]
    if primary_ops_dir is not None and primary_ops_dir != local_ops_dir:
        cfg_paths.append(primary_ops_dir / "fractalpus.json")
    if resolved_cfg_path not in cfg_paths:
        cfg_paths.append(resolved_cfg_path)
    local_cfg_path = local_ops_dir / "fractalpus.json"
    if local_cfg_path not in cfg_paths:
        cfg_paths.append(local_cfg_path)
    for cfg_path in cfg_paths:
        cfg = read_json_safe(cfg_path)
        if not cfg:
            continue
        loaded_cfgs.append(cfg)
        for section_key in ("capabilities", "features"):
            section = cfg.get(section_key)
            if isinstance(section, dict):
                for k, v in section.items():
                    if isinstance(v, bool):
                        capabilities[str(k)] = v
        for k, v in cfg.items():
            if isinstance(v, bool):
                capabilities[str(k)] = v

    # 3. Summarize .ops/capability_ledger.jsonl (via ledger_bridge, fail-soft to fast tail summary)
    savings_summary: dict[str, Any] = {
        "tokens_saved": 0,
        "ms_saved": 0.0,
        "usd_saved": 0.0,
    }
    try:
        from fractalpus.smartscripts import ledger_bridge  # type: ignore[import-not-found]

        bridge_summary = ledger_bridge.summarize_capability_ledger(
            root,
            smartscripts=smartscripts,
            ledger_path=ledger_path,
            receipts_path=receipts_path,
        )
        ledger_summary = dict(bridge_summary["counts"])
        savings_summary = dict(bridge_summary["savings"])
    except Exception:  # noqa: BLE001
        ledger_summary = facade._read_ledger_summary_fast(ledger_path)

    # 3b. Resolve peer_reviewers config & availability (opt-in auto-leverage)
    peer_cfg: dict[str, Any] = {}
    override_ops_dirs = [local_ops_dir]
    if primary_ops_dir is not None and primary_ops_dir != local_ops_dir:
        override_ops_dirs.append(primary_ops_dir)
    has_external_cfg_override = bool(
        os.environ.get("FRACTALPUS_CONFIG")
        or os.environ.get("FRACTALPUS_USER_CONFIG")
        or any(
            (d / fname).is_file()
            for d in override_ops_dirs
            for fname in ("fractalpus.local.json", "ORG_CONFIG.json")
        )
    )
    resolve_peer_cfg = facade.resolve_peer_reviewers_config
    if has_external_cfg_override and callable(resolve_peer_cfg):
        try:
            res = resolve_peer_cfg(cwd=root)
            if isinstance(res, dict):
                peer_cfg = res
        except Exception:  # noqa: BLE001
            peer_cfg = {}
    else:
        for cfg in loaded_cfgs:
            pr = cfg.get("peer_reviewers")
            if isinstance(pr, dict):
                for k, v in pr.items():
                    if isinstance(v, dict) and isinstance(peer_cfg.get(k), dict):
                        merged = dict(peer_cfg[k])
                        merged.update(v)
                        peer_cfg[k] = merged
                    else:
                        peer_cfg[k] = v

    if peer_cfg:
        peer_cfg = facade.sanitize_peer_reviewers_metadata(peer_cfg, repo_root=root)

    any_peer_enabled = bool(
        peer_cfg.get("auto_leverage_when_enabled", False)
        and any(
            isinstance(peer_cfg.get(provider), dict) and bool(peer_cfg[provider].get("enabled"))
            for provider in ("claude_code", "codex")
        )
    )
    peer_detected: dict[str, Any] = {}
    detect_peers = facade.detect_peer_reviewers
    if any_peer_enabled and callable(detect_peers):
        try:
            det = detect_peers(cwd=root)
            if isinstance(det, dict):
                peer_detected = facade.sanitize_peer_reviewers_metadata(det, repo_root=root)
        except Exception:  # noqa: BLE001
            peer_detected = {}

    active_peer_reviewers: list[str] = []
    if peer_cfg.get("auto_leverage_when_enabled", False):
        for provider in ("claude_code", "codex"):
            p_cfg = peer_cfg.get(provider)
            p_det = peer_detected.get(provider)
            is_enabled = isinstance(p_cfg, dict) and bool(p_cfg.get("enabled"))
            is_available = isinstance(p_det, dict) and bool(
                p_det.get("available") or p_det.get("binary_available")
            )
            if is_enabled and is_available:
                active_peer_reviewers.append(provider)

    ledger_events_emitted = 0
    if active_peer_reviewers:
        exec_id = f"capidx_{uuid.uuid4().hex[:12]}"
        for provider in active_peer_reviewers:
            try:
                evt = facade.record_capability_event(
                    root,
                    stage="discovered",
                    capability_id=f"peer_reviewer:{provider}",
                    execution_id=exec_id,
                    provenance=facade.PROVENANCE_LIVE,
                    detail={
                        "provider": provider,
                        "auto_leverage_when_enabled": True,
                        "source": "build_action_time_capability_index",
                    },
                )
                if evt.get("emitted"):
                    ledger_events_emitted += 1
            except OSError:
                pass

    # 4. Situational relevance ranking when task_context is provided
    ranked_capabilities: list[dict[str, Any]] = []
    ctx_tokens, ctx_blob = facade._extract_context_tokens(task_context)
    if ctx_tokens:
        candidates: list[dict[str, Any]] = []
        for s in smartscripts:
            sid = s["skill_id"]
            candidates.append(
                score_capability(
                    sid, "smartscript", s["status"], smartscripts_meta.get(sid, ""), ctx_tokens, ctx_blob
                )
            )
        for cap_name, cap_val in capabilities.items():
            candidates.append(
                score_capability(
                    cap_name,
                    "tool",
                    "enabled" if cap_val else "disabled",
                    cap_name,
                    ctx_tokens,
                    ctx_blob,
                )
            )
        skills_dir = root / ".agents" / "skills"
        if skills_dir.is_dir():
            for entry in skills_dir.iterdir():
                if (time.perf_counter() - t0) * 1000.0 > budget_ms * 0.8:
                    break
                if entry.is_dir() and not entry.name.startswith("."):
                    head = read_head_text(entry / "SKILL.md")
                    candidates.append(
                        score_capability(entry.name, "skill", "available", head, ctx_tokens, ctx_blob)
                    )
        for roles_dir in (root / "pcp" / "roles", ops_roles_dir):
            if roles_dir.is_dir():
                for entry in roles_dir.iterdir():
                    if entry.is_file() and entry.suffix in {".md", ".json", ".yaml", ".yml"}:
                        head = read_head_text(entry)
                        candidates.append(
                            score_capability(entry.stem, "role", "available", head, ctx_tokens, ctx_blob)
                        )
        # Native Blood crates / binaries / kernels
        seen_blood: set[str] = set()
        for blood_root in (root / "fractalpus-native", root / "compiler", root / "blood", local_ops_dir / "blood"):
            if not blood_root.is_dir():
                continue
            for entry in sorted(blood_root.iterdir(), key=lambda p: p.name):
                if entry.name.startswith("."):
                    continue
                if entry.is_dir() and any(
                    (entry / m).is_file() for m in ("package.blood", "blood.toml", "main.blood")
                ):
                    bid = f"blood:{entry.name}"
                    if bid not in seen_blood:
                        seen_blood.add(bid)
                        candidates.append(
                            score_capability(bid, "blood", "available", f"blood native {entry.name}", ctx_tokens, ctx_blob)
                        )
                elif entry.is_file() and entry.suffix in {".blood", ".exe", ""}:
                    if entry.suffix == "" and not os.access(entry, os.X_OK):
                        continue
                    bid = f"blood:{entry.stem}"
                    if bid not in seen_blood:
                        seen_blood.add(bid)
                        candidates.append(
                            score_capability(bid, "blood", "available", f"blood native {entry.name}", ctx_tokens, ctx_blob)
                        )
        # Living MCP tools (fail-open)
        try:
            from fractalpus.mcp_server.tools import list_tools as _list_mcp_tools

            for tool_def in _list_mcp_tools():
                tname = str(tool_def.get("name") or "").strip()
                if not tname:
                    continue
                tdesc = str(tool_def.get("description") or "")
                candidates.append(
                    score_capability(tname, "mcp_tool", "enabled", tdesc, ctx_tokens, ctx_blob)
                )
        except Exception:  # noqa: BLE001, S110
            pass
        # CLI organs (fractalpus/commands/*.py)
        commands_dir = root / "fractalpus" / "commands"
        if commands_dir.is_dir():
            for entry in sorted(commands_dir.iterdir(), key=lambda p: p.name):
                if not entry.is_file() or entry.suffix != ".py" or entry.name.startswith("_"):
                    continue
                head = read_head_text(entry)
                cmd_id = entry.stem.removesuffix("_cmd").removesuffix("_cell")
                candidates.append(
                    score_capability(cmd_id, "cli", "available", f"{entry.stem} {head}", ctx_tokens, ctx_blob)
                )
        ranked_capabilities = sorted(
            (item for item in candidates if item["match_reasons"]),
            key=lambda item: (-item["relevance_score"], item["capability_id"]),
        )

    # 5. Build structured hints (capped at max_hints) & compact prompt_block (<= 600 chars)
    hints: list[dict[str, Any]] = []
    for provider in active_peer_reviewers:
        if len(hints) >= max_hints:
            break
        hints.append(
            {
                "id": f"peer_reviewer:{provider}",
                "kind": "peer_reviewer",
                "title": f"Peer Reviewer ({provider})",
                "invoke_hint": f"peer_reviewer:{provider} (arch/PR/security/forensics)",
                "relevance": 10.0,
                "status": "enabled",
            }
        )
    if ctx_blob.strip():
        for item in ranked_capabilities[: max(0, max_hints - len(hints))]:
            kind = item["kind"]
            cid = item["capability_id"]
            invoke_hint = (
                f"smartscript:{cid}"
                if kind == "smartscript"
                else (f"skill:{cid}" if kind == "skill" else cid)
            )
            hints.append(
                {
                    "id": cid,
                    "kind": kind,
                    "title": cid,
                    "invoke_hint": invoke_hint,
                    "relevance": float(item["relevance_score"]),
                    "status": "enabled" if item["status"] == "enabled" else "available",
                }
            )
    else:
        for s in smartscripts:
            if len(hints) >= max_hints:
                break
            if s["enabled"] and not s["degraded"]:
                hints.append(
                    {
                        "id": s["skill_id"],
                        "kind": "smartscript",
                        "title": s["skill_id"],
                        "invoke_hint": f"smartscript:{s['skill_id']}",
                        "relevance": 1.0,
                        "status": "enabled",
                    }
                )
        for cap_name in sorted(k for k, v in capabilities.items() if v):
            if len(hints) >= max_hints:
                break
            hints.append(
                {
                    "id": cap_name,
                    "kind": "tool",
                    "title": cap_name,
                    "invoke_hint": cap_name,
                    "relevance": 0.5,
                    "status": "enabled",
                }
            )

    if hints:
        lines = ["[Capabilities]"]
        for h in hints:
            lines.append(f"- {h['kind']}:{h['id']} ({h['status']}) -> {h['invoke_hint']}")
        prompt_block = "\n".join(lines)[:600]
    else:
        prompt_block = ""

    # 6. Build compact decision-boundary hints
    decision_hints: list[str] = []
    enabled_scripts = [s["skill_id"] for s in smartscripts if s["enabled"] and not s["degraded"]]
    degraded_scripts = [s["skill_id"] for s in smartscripts if s["degraded"]]
    if enabled_scripts:
        decision_hints.append(
            f"SmartScripts active ({len(enabled_scripts)}): {', '.join(enabled_scripts)}"
        )
    if degraded_scripts:
        decision_hints.append(
            f"Degraded SmartScripts ({len(degraded_scripts)}): {', '.join(degraded_scripts)}"
        )
    enabled_caps = sorted(k for k, v in capabilities.items() if v)
    if enabled_caps:
        decision_hints.append(f"Enabled capabilities: {', '.join(enabled_caps[:6])}")
    if any(ledger_summary.values()):
        ledger_hint = (
            "Capability ledger: "
            f"available={ledger_summary['available']}, "
            f"enabled={ledger_summary['enabled']}, "
            f"invoked={ledger_summary['invoked']}, "
            f"effective={ledger_summary['effective']}"
        )
        savings_basis = str(savings_summary.get("savings_basis") or "").strip().lower()
        if ledger_summary["effective"] > 0 and savings_basis == "measured_baseline" and (
            savings_summary.get("tokens_saved", 0) > 0
            or savings_summary.get("ms_saved", 0.0) > 0.0
        ):
            ledger_hint += (
                f" (measured saved: {savings_summary['tokens_saved']} tok / "
                f"{savings_summary['ms_saved']:.0f}ms / "
                f"${savings_summary['usd_saved']:.4f})"
            )
        elif ledger_summary["effective"] > 0 and savings_basis in ("estimated", "mixed") and (
            savings_summary.get("tokens_saved", 0) > 0
            or savings_summary.get("ms_saved", 0.0) > 0.0
        ):
            ledger_hint += (
                f" (est. ~{savings_summary['tokens_saved']} tok / "
                f"{savings_summary['ms_saved']:.0f}ms / "
                f"${savings_summary['usd_saved']:.4f}; unverified baseline)"
            )
        else:
            ledger_hint += " (savings: unmeasured)"
        decision_hints.append(ledger_hint)
    if active_peer_reviewers:
        decision_hints.append(
            f"Peer reviewers ({', '.join(active_peer_reviewers)}) enabled & available: "
            "leverage at architectural planning, PR review, security/concurrency verification, "
            "and root-cause forensics decision boundaries."
        )

    context_packet = facade._assemble_capability_context_packet(
        smartscripts=smartscripts,
        capabilities=capabilities,
        ranked_capabilities=ranked_capabilities,
        active_peer_reviewers=active_peer_reviewers,
        has_task_context=bool(ctx_tokens),
        max_items=max_hints,
        max_chars=facade.CAPABILITY_CONTEXT_PACKET_MAX_CHARS,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "schema_version": "1.0",
        "elapsed_ms": elapsed_ms,
        "hints": hints,
        "prompt_block": prompt_block,
        "context_packet": context_packet,
        "ledger_events_emitted": ledger_events_emitted,
        "smartscripts": smartscripts,
        "capabilities": capabilities,
        "decision_hints": decision_hints,
        "ledger_summary": ledger_summary,
        "savings_summary": savings_summary,
        "ranked_capabilities": ranked_capabilities,
        "relevant_capabilities": ranked_capabilities,
    }


def build_capability_context_packet(
    repo_root: str | Path,
    *,
    task_context: str | dict[str, Any] | None = None,
    decision_boundary: str = "",
    radar_pings: Sequence[Mapping[str, Any]] | None = None,
    max_items: int = 6,
    max_chars: int | None = None,
    facade: Any,
) -> dict[str, Any]:
    """Build a standalone <=800-char ``CapabilityContextPacket.v1`` for a decision boundary."""
    effective_max_chars = (
        facade.CAPABILITY_CONTEXT_PACKET_MAX_CHARS if max_chars is None else max_chars
    )
    idx = facade.build_action_time_capability_index(
        repo_root,
        task_context=task_context,
        max_hints=max(max_items * 2, 6),
    )
    active_peers = [
        str(h["id"]).split(":", 1)[1]
        for h in (idx.get("hints") or [])
        if isinstance(h, Mapping)
        and h.get("kind") == "peer_reviewer"
        and str(h.get("id") or "").startswith("peer_reviewer:")
    ]
    ctx_tokens, _ = facade._extract_context_tokens(task_context)
    return facade._assemble_capability_context_packet(
        smartscripts=idx.get("smartscripts") or (),
        capabilities=idx.get("capabilities") or {},
        ranked_capabilities=idx.get("ranked_capabilities") or (),
        active_peer_reviewers=active_peers,
        has_task_context=bool(ctx_tokens),
        decision_boundary=decision_boundary,
        radar_pings=radar_pings,
        max_items=max_items,
        max_chars=effective_max_chars,
    )
