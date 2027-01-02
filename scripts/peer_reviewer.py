"""Unified Peer Reviewer Abstraction for Fractalpus.

Provides cross-family programmatic peer review consultation (Claude Code / Codex Astra)
at high-leverage architectural, PR review, security/concurrency, and root-cause forensics
boundaries. Core helper cells live in ``fractalpus/peer_review_cells.py``.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util as _importlib_util
import json
import os
import shutil
import sys
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.peer_review_cells import (
    DEFAULT_BANNED_MODEL_SUBSTRINGS as _DEFAULT_BANNED_MODEL_SUBSTRINGS,  # noqa: F401
)
from fractalpus.peer_review_cells import DEFAULT_CONFIG as _DEFAULT_CONFIG
from fractalpus.peer_review_cells import DOC_ONLY_SUFFIXES as _DOC_ONLY_SUFFIXES  # noqa: F401
from fractalpus.peer_review_cells import DOCS_DIR_SUFFIXES as _DOCS_DIR_SUFFIXES  # noqa: F401
from fractalpus.peer_review_cells import (
    HIGH_BLAST_RADIUS_EXACT as _HIGH_BLAST_RADIUS_EXACT,  # noqa: F401
)
from fractalpus.peer_review_cells import (
    HIGH_BLAST_RADIUS_KEYWORDS as _HIGH_BLAST_RADIUS_KEYWORDS,  # noqa: F401
)
from fractalpus.peer_review_cells import (
    HIGH_BLAST_RADIUS_PREFIXES as _HIGH_BLAST_RADIUS_PREFIXES,  # noqa: F401
)
from fractalpus.peer_review_cells import (
    SUPPORTED_PROVIDERS,  # noqa: F401
    VALID_PROVIDER_INPUTS,
    atomic_write_config,
    build_default_review_prompt,
    can_discover_claude,
    can_discover_codex,
    classify_diff_blast_radius,
    dispatch_claude_review,
    dispatch_codex_review,
    empty_token_telemetry,
    estimate_char_tokens,
    normalize_provider,
    sanitize_peer_reviewers,
)
from fractalpus.peer_review_cells import append_ledger as _append_ledger
from fractalpus.peer_review_cells import collect_git_diff as _collect_git_diff
from fractalpus.peer_review_cells import count_prior_passes as _count_prior_passes
from fractalpus.peer_review_cells import filter_diff_text as _filter_diff_text  # noqa: F401
from fractalpus.peer_review_cells import is_clean_lgtm as _is_clean_lgtm
from fractalpus.peer_review_cells import is_excluded_diff_path as _is_excluded_diff_path  # noqa: F401
from fractalpus.peer_review_cells import (
    latest_prior_pass_record as _latest_prior_pass_record,
)
from fractalpus.peer_review_cells import (
    maybe_ingest_astra_scars as _maybe_ingest_astra_scars,
)
from fractalpus.peer_review_cells import normalize_diff_path as _normalize_diff_path  # noqa: F401
from fractalpus.peer_review_cells import read_json_dict as _read_json_dict
from fractalpus.peer_review_cells import (
    sanitize_peer_reviewers_fallback as _sanitize_peer_reviewers_fallback,  # noqa: F401
)

_THIS_DIR = Path(__file__).resolve().parent


def _load_sibling(name: str) -> Any | None:
    """Safely load a sibling module by name without bare ``from scripts`` imports or ``sys.path`` mutations."""
    try:
        sl_mod = importlib.import_module("scripts._sibling_loader")
        loader_fn = getattr(sl_mod, "load_sibling_module", None)
        if callable(loader_fn):
            return loader_fn(name)
    except (ImportError, OSError, AttributeError):
        loader_fn = None
    for mod_name in (f"scripts.{name}", name):
        try:
            return importlib.import_module(mod_name)
        except ImportError:
            pass
    file_path = _THIS_DIR / f"{name}.py"
    if file_path.is_file():
        spec = _importlib_util.spec_from_file_location(name, file_path)
        if spec and spec.loader:
            mod = _importlib_util.module_from_spec(spec)
            sys.modules.setdefault(name, mod)
            spec.loader.exec_module(mod)
            return mod
    return None


def _sanitize_peer_reviewers(result: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    return sanitize_peer_reviewers(result, repo_root)


def _get_config_loader() -> Any | None:
    return _load_sibling("config_loader")


def _get_claude_portable() -> Any | None:
    return _load_sibling("invoke_claude_portable")


def _get_astra_portable() -> Any | None:
    return _load_sibling("invoke_astra_portable")


def _can_discover_codex() -> bool:
    return can_discover_codex()


def _can_discover_claude() -> bool:
    return can_discover_claude(_get_claude_portable())


def _resolve_ssot_default_model(provider_key: str, *, cwd: Path | None = None) -> str | None:
    """Resolve SSOT default model slug from config_loader without duplicating literals."""
    cfg_loader = _get_config_loader()
    if cfg_loader is None:
        return None
    if provider_key == "codex" and hasattr(cfg_loader, "load_config"):
        try:
            loaded = cfg_loader.load_config(cwd or Path.cwd())
            if isinstance(loaded, dict):
                models_cfg = loaded.get("models")
                if isinstance(models_cfg, dict):
                    peer_sniper = models_cfg.get("peer_sniper")
                    if isinstance(peer_sniper, str) and peer_sniper.strip():
                        return peer_sniper.strip()
        except (OSError, ValueError, TypeError, AttributeError):
            loaded = None
    attr_name = (
        "MODEL_SLUG_CLAUDE_OPUS_4_6"
        if provider_key == "claude_code"
        else "MODEL_SLUG_GPT_5_3_CODEX"
        if provider_key == "codex"
        else None
    )
    if attr_name:
        val = getattr(cfg_loader, attr_name, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    fallback_defaults = getattr(cfg_loader, "_FALLBACK_DEFAULTS", None)
    if isinstance(fallback_defaults, dict):
        pr_cfg = fallback_defaults.get("peer_reviewers")
        if isinstance(pr_cfg, dict):
            prov = pr_cfg.get(provider_key)
            if isinstance(prov, dict):
                val = prov.get("default_model")
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return None


def detect_peer_reviewers(cwd: Path | None = None) -> dict[str, Any]:
    """Detect configured peer review providers, binary availability, and caps."""
    eff_cwd = (cwd or Path.cwd()).resolve()
    cfg: dict[str, Any] = {}
    cfg_loader = _get_config_loader()
    if cfg_loader and hasattr(cfg_loader, "resolve_peer_reviewers_config"):
        try:
            cfg = cfg_loader.resolve_peer_reviewers_config(eff_cwd)
        except (OSError, ValueError, TypeError, AttributeError):
            cfg = {}

    max_passes = int(cfg.get("max_passes_per_pr", _DEFAULT_CONFIG["max_passes_per_pr"]))
    auto_leverage = bool(cfg.get("auto_leverage_when_enabled", _DEFAULT_CONFIG["auto_leverage_when_enabled"]))
    codex_cfg = cfg.get("codex") if isinstance(cfg.get("codex"), dict) else {}
    claude_cfg = cfg.get("claude_code") if isinstance(cfg.get("claude_code"), dict) else {}

    codex_enabled = bool(codex_cfg.get("enabled", _DEFAULT_CONFIG["codex"]["enabled"]))
    codex_cli = str(codex_cfg.get("cli", _DEFAULT_CONFIG["codex"]["cli"]))
    codex_direct = bool(shutil.which(codex_cli)) or (Path(codex_cli).is_file() and os.access(codex_cli, os.X_OK))
    codex_available = codex_direct or _can_discover_codex()
    codex_model = codex_cfg.get("default_model") or _resolve_ssot_default_model("codex", cwd=eff_cwd)
    codex_effort = str(codex_cfg.get("effort", _DEFAULT_CONFIG["codex"]["effort"]))

    claude_enabled = bool(claude_cfg.get("enabled", _DEFAULT_CONFIG["claude_code"]["enabled"]))
    claude_cli = str(claude_cfg.get("cli", _DEFAULT_CONFIG["claude_code"]["cli"]))
    claude_binary_path: str | None = None
    claude_mod = _get_claude_portable()
    if claude_mod is not None and hasattr(claude_mod, "discover_claude_cli"):
        try:
            claude_binary_path = claude_mod.discover_claude_cli()
        except (OSError, ValueError, TypeError, AttributeError):
            claude_binary_path = None
    if not claude_binary_path:
        claude_binary_path = shutil.which(claude_cli) or (
            claude_cli if Path(claude_cli).is_file() and os.access(claude_cli, os.X_OK) else None
        )
    claude_direct = bool(shutil.which(claude_cli)) or (Path(claude_cli).is_file() and os.access(claude_cli, os.X_OK))
    claude_available = bool(claude_binary_path) or claude_direct or _can_discover_claude()
    raw_repo_cfg = _read_json_dict(eff_cwd / ".ops" / "fractalpus.json")
    raw_peer_rev = raw_repo_cfg.get("peer_reviewers") if isinstance(raw_repo_cfg.get("peer_reviewers"), dict) else {}
    raw_repo_claude = raw_peer_rev.get("claude_code") if isinstance(raw_peer_rev.get("claude_code"), dict) else {}
    raw_claude_model = raw_repo_claude.get("default_model")
    claude_model = raw_claude_model.strip() if isinstance(raw_claude_model, str) and raw_claude_model.strip() else None
    claude_effort = str(claude_cfg.get("effort", _DEFAULT_CONFIG["claude_code"]["effort"]))

    providers = {
        "codex": {
            "enabled": codex_enabled,
            "cli": codex_cli,
            "cli_available": codex_available,
            "available": codex_available,
            "default_model": codex_model,
            "effort": codex_effort,
        },
        "claude_code": {
            "enabled": claude_enabled,
            "cli": claude_cli,
            "cli_available": claude_available,
            "available": claude_available,
            "binary_path": claude_binary_path,
            "consent_status": "granted" if claude_enabled else "unasked",
            "next_step": "already enabled" if claude_enabled else "fractalpus peer-review enable claude-code",
            "default_model": claude_model,
            "effort": claude_effort,
        },
    }

    any_enabled = any(p["enabled"] for p in providers.values())
    any_available = any(p["available"] for p in providers.values())
    preferred_provider: str | None = None
    if providers["claude_code"]["enabled"] and providers["claude_code"]["available"]:
        preferred_provider = "claude-code"
    elif providers["codex"]["enabled"] and providers["codex"]["available"]:
        preferred_provider = "codex"

    if preferred_provider:
        invoke_hint = f"fractalpus peer-review run --provider {preferred_provider}"
    elif any_available:
        avail_names = [k for k, v in providers.items() if v["available"]]
        hint_prov = "claude-code" if "claude_code" in avail_names else "codex"
        invoke_hint = f"fractalpus peer-review enable {hint_prov}"
    else:
        invoke_hint = "Install 'claude' or 'codex' CLI, then run: fractalpus peer-review enable claude-code"

    result = {
        "max_passes_per_pr": max_passes,
        "auto_leverage_when_enabled": auto_leverage,
        "providers": providers,
        "any_enabled": any_enabled,
        "any_available": any_available,
        "preferred_provider": preferred_provider,
        "invoke_hint": invoke_hint,
        "codex": providers["codex"],
        "claude_code": providers["claude_code"],
        "ok": True,
    }
    return _sanitize_peer_reviewers(result, eff_cwd)


def set_peer_reviewer_enabled(
    cwd: Path,
    provider: str,
    enabled: bool,
    model: str | None = None,
    effort: str | None = None,
) -> dict[str, Any]:
    """Update <cwd>/.ops/fractalpus.json with enabled state and optional model/effort."""
    eff_cwd = Path(cwd).resolve()
    norm = normalize_provider(provider)
    if norm == "auto":
        raise ValueError("Cannot set enabled status for provider 'auto'. Must be 'claude-code' or 'codex'.")
    provider_key = "claude_code" if norm == "claude-code" else "codex"
    config_path = eff_cwd / ".ops" / "fractalpus.json"
    data: dict[str, Any] = {}
    if config_path.is_file():
        try:
            parsed = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except OSError:
            raise
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Refusing to overwrite unreadable or malformed config {config_path}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError(
                f"Refusing to overwrite non-object config {config_path}: expected JSON object, got {type(parsed).__name__}"
            )
        data = parsed

    peer_rev = data.setdefault("peer_reviewers", {})
    if not isinstance(peer_rev, dict):
        peer_rev = {}
        data["peer_reviewers"] = peer_rev
    prov_cfg = peer_rev.setdefault(provider_key, {})
    if not isinstance(prov_cfg, dict):
        prov_cfg = {}
        peer_rev[provider_key] = prov_cfg

    prov_cfg["enabled"] = bool(enabled)
    if model and model.strip():
        prov_cfg["default_model"] = model.strip()
    elif enabled and not str(prov_cfg.get("default_model") or "").strip():
        inherited_model = _resolve_ssot_default_model(provider_key, cwd=eff_cwd)
        if inherited_model:
            prov_cfg["default_model"] = inherited_model
    if effort and effort.strip():
        prov_cfg["effort"] = effort.strip()

    atomic_write_config(config_path, data)
    det = detect_peer_reviewers(eff_cwd)
    det.update({"ok": True, "provider": norm, "provider_key": provider_key, "enabled": bool(enabled)})
    return det


def run_peer_review(
    cwd: Path,
    *,
    provider: str = "auto",
    model: str | None = None,
    effort: str = "auto",
    scope: str = "pr",
    prompt: str | None = None,
    pr: str | None = None,
    base: str | None = None,
    diff_files: Sequence[str] | None = None,
    diff_hash: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    timeout: int = 300,
) -> dict[str, Any]:
    """Execute peer review against target scope with anti-slop caps and graceful fallback."""
    eff_cwd = Path(cwd).resolve()
    det = detect_peer_reviewers(eff_cwd)
    max_passes = int(det.get("max_passes_per_pr", 1))
    norm_provider = normalize_provider(provider)
    chosen_provider: str | None = None
    if norm_provider == "auto":
        if det.get("preferred_provider"):
            chosen_provider = det["preferred_provider"]
        elif force:
            if det["providers"]["claude_code"]["available"]:
                chosen_provider = "claude-code"
            elif det["providers"]["codex"]["available"]:
                chosen_provider = "codex"
    else:
        chosen_provider = norm_provider

    if chosen_provider is None:
        return {"ok": True, "status": "unavailable_fallback_same_harness", "exit_code": 0, "skipped": True,
                "reason": "No enabled and available peer reviewer provider found.", "provider": None, "dry_run": dry_run}
    provider_key = "claude_code" if chosen_provider == "claude-code" else "codex"
    prov_info = det["providers"].get(provider_key, {})
    if not force and not prov_info.get("enabled"):
        return {"ok": True, "status": "unavailable_fallback_same_harness", "exit_code": 0, "skipped": True,
                "reason": f"Provider '{chosen_provider}' is not enabled in configuration.", "provider": chosen_provider, "dry_run": dry_run}
    if not dry_run and not prov_info.get("available"):
        return {"ok": True, "status": "unavailable_fallback_same_harness", "exit_code": 0, "skipped": True,
                "reason": f"Provider '{chosen_provider}' CLI executable is not available on PATH.", "provider": chosen_provider, "dry_run": dry_run}

    files: list[str] = list(diff_files) if diff_files is not None else []
    diff_text = ""
    if diff_files is None:
        files, diff_text = _collect_git_diff(eff_cwd, base=base)
    eff_diff_hash = diff_hash
    if eff_diff_hash is None:
        if diff_text:
            eff_diff_hash = hashlib.sha256(diff_text.encode("utf-8")).hexdigest()[:16]
        elif files:
            eff_diff_hash = hashlib.sha256(" ".join(sorted(files)).encode("utf-8")).hexdigest()[:16]
        else:
            eff_diff_hash = "empty_diff"

    blast_radius = classify_diff_blast_radius(files)
    if not force and not blast_radius["is_high_blast_radius"] and blast_radius["is_doc_only"]:
        return {"ok": True, "status": "skipped_trivial_diff", "skipped": True, "exit_code": 0,
                "reason": "Diff contains only documentation files (.md, .txt, .rst)",
                "files": files, "diff_hash": eff_diff_hash, "blast_radius": blast_radius,
                "provider": chosen_provider, "dry_run": dry_run}

    ledger_path = eff_cwd / ".ops" / "peer_review_ledger.jsonl"
    prior_passes = _count_prior_passes(ledger_path, pr=pr, diff_hash=eff_diff_hash)
    if not force and prior_passes >= max_passes:
        return {"ok": True, "status": "skipped_max_passes_reached", "skipped": True, "exit_code": 0,
                "reason": f"Max peer review passes ({max_passes}) already reached for target (found {prior_passes}).",
                "passes_recorded": prior_passes, "max_passes_per_pr": max_passes,
                "pr": pr, "diff_hash": eff_diff_hash, "provider": chosen_provider, "dry_run": dry_run}
    if not force and prior_passes >= 1 and max_passes >= 2:
        latest_pass = _latest_prior_pass_record(ledger_path, pr=pr, diff_hash=eff_diff_hash)
        if isinstance(latest_pass, dict) and (
            bool(latest_pass.get("clean_lgtm")) or str(latest_pass.get("verdict") or "").upper() == "LGTM"
        ):
            return {"ok": True, "status": "skipped_clean_lgtm", "skipped": True, "exit_code": 0,
                    "reason": "Prior pass returned clean LGTM; skipping unnecessary follow-up pass.",
                    "passes_recorded": prior_passes, "max_passes_per_pr": max_passes,
                    "pr": pr, "diff_hash": eff_diff_hash, "provider": chosen_provider, "dry_run": dry_run}

    eff_model = (model if model is not None else prov_info.get("default_model")) if chosen_provider == "claude-code" else (
        model or prov_info.get("default_model") or _resolve_ssot_default_model(provider_key)
    )
    eff_effort = effort or prov_info.get("effort") or "auto"
    eff_prompt = prompt.strip() if prompt and prompt.strip() else build_default_review_prompt(pr=pr, scope=scope, base=base)
    if dry_run:
        return {"ok": True, "status": "dry_run", "exit_code": 0, "skipped": False, "dry_run": True,
                "provider": chosen_provider, "model": eff_model, "effort": eff_effort, "prompt": eff_prompt,
                "files": files, "diff_hash": eff_diff_hash,
                "summary": f"[DRY RUN] Peer review via {chosen_provider} ({eff_model}, effort={eff_effort}) for {len(files)} file(s)."}

    t0 = time.monotonic()
    token_telemetry = empty_token_telemetry()
    if chosen_provider == "claude-code":
        claude_mod = _get_claude_portable()
        if claude_mod is None or not hasattr(claude_mod, "run_claude"):
            return {"ok": False, "status": "error", "exit_code": 1, "skipped": False,
                    "error": "invoke_claude_portable dispatcher is not available", "provider": chosen_provider, "dry_run": False}
        disp = dispatch_claude_review(claude_mod, prompt=eff_prompt, cwd=eff_cwd, model=eff_model,
                                      effort=eff_effort, timeout=timeout, token_telemetry=token_telemetry)
    elif chosen_provider == "codex":
        astra_mod = _get_astra_portable()
        if astra_mod is None or not hasattr(astra_mod, "main"):
            return {"ok": False, "status": "error", "exit_code": 1, "skipped": False,
                    "error": "invoke_astra_portable dispatcher is not available", "provider": chosen_provider, "dry_run": False}
        disp = dispatch_codex_review(astra_mod, prompt=eff_prompt, cwd=eff_cwd, model=eff_model, effort=eff_effort,
                                     pass_index=prior_passes + 1, timeout=timeout, base=base, token_telemetry=token_telemetry)
    else:
        return {"ok": False, "status": "error", "exit_code": 1, "skipped": False,
                "error": f"Unsupported provider: {chosen_provider}", "provider": chosen_provider}

    elapsed_s = round(time.monotonic() - t0, 3)
    exit_code, output_text, summary_text, error_msg = disp["exit_code"], disp["output_text"], disp["summary_text"], disp["error_msg"]
    if exit_code == 0 and disp["dispatcher_skipped"]:
        skipped_result: dict[str, Any] = {
            "ok": True, "status": disp["dispatcher_status"] or "skipped", "exit_code": 0, "skipped": True,
            "provider": chosen_provider, "model": eff_model, "effort": eff_effort, "elapsed_s": elapsed_s,
            "summary": summary_text, "output": output_text, "error": error_msg, "pr": pr,
            "diff_hash": eff_diff_hash, "files": files, "dry_run": False,
        }
        if disp["dispatcher_reason"] is not None:
            skipped_result["reason"] = disp["dispatcher_reason"]
        return skipped_result

    astra_scars: dict[str, Any] | None = None
    clean_lgtm = _is_clean_lgtm(output_text) if exit_code == 0 else False
    verdict = ("LGTM" if clean_lgtm else "FINDINGS") if exit_code == 0 else "ERROR"
    if exit_code == 0 and token_telemetry.get("token_source") is None:
        estimated = estimate_char_tokens(eff_prompt, output_text)
        if estimated is not None:
            token_telemetry = estimated
    if exit_code == 0:
        astra_scars = _maybe_ingest_astra_scars(output_text, chosen_provider=chosen_provider, repo_root=eff_cwd)
        ledger_record: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(), "provider": chosen_provider, "model": eff_model,
            "effort": eff_effort, "pr": pr, "diff_hash": eff_diff_hash, "scope": scope, "pass_index": prior_passes + 1,
            "max_passes_per_pr": max_passes, "clean_lgtm": clean_lgtm, "verdict": verdict, "files_count": len(files),
            "files": files, "exit_code": 0, "status": "success", "elapsed_s": elapsed_s,
            **{k: token_telemetry.get(k) for k in (
                "input_tokens", "cached_input_tokens", "cache_read_input_tokens", "output_tokens",
                "reasoning_tokens", "total_cost_usd", "session_id", "duration_ms", "token_source",
            )},
        }
        if astra_scars and (astra_scars["accepted_count"] > 0 or astra_scars["rejected_count"] > 0):
            ledger_record["astra_scars"] = astra_scars
        _append_ledger(ledger_path, ledger_record)

    result_payload: dict[str, Any] = {
        "ok": exit_code == 0, "status": "success" if exit_code == 0 else "failed", "exit_code": exit_code,
        "skipped": False, "provider": chosen_provider, "model": eff_model, "effort": eff_effort,
        "pass_index": prior_passes + 1, "max_passes_per_pr": max_passes, "clean_lgtm": clean_lgtm, "verdict": verdict,
        "elapsed_s": elapsed_s, "summary": summary_text, "output": output_text, "error": error_msg, "pr": pr,
        "diff_hash": eff_diff_hash, "files": files, "dry_run": False,
        **{k: token_telemetry.get(k) for k in (
            "input_tokens", "cached_input_tokens", "cache_read_input_tokens", "output_tokens",
            "reasoning_tokens", "total_cost_usd", "session_id", "duration_ms", "token_source",
        )},
    }
    if astra_scars is not None:
        result_payload["astra_scars"] = astra_scars
    return result_payload


def main(argv_in: Sequence[str] | None = None) -> int:
    """CLI entrypoint for scripts.peer_reviewer."""
    parser = argparse.ArgumentParser(description="Unified Peer Reviewer Abstraction")
    parser.add_argument("--status", action="store_true", help="Display peer reviewer detection status.")
    parser.add_argument("--provider", default="auto", choices=VALID_PROVIDER_INPUTS, help="Target peer review provider.")
    parser.add_argument("--model", default=None, help="Override default expert model.")
    parser.add_argument("--effort", default="auto", help="Reasoning effort level (e.g. low, medium, high, auto).")
    parser.add_argument("--scope", default="pr", help="Review scope (e.g. pr, architecture, commit).")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview invocation without executing.")
    parser.add_argument("--json", action="store_true", help="Output result as JSON.")
    parser.add_argument("--force", action="store_true", help="Bypass enabled check and anti-slop skip caps.")
    parser.add_argument("--pr", default=None, help="PR identifier/number for ledger tracking.")
    parser.add_argument("--base", default=None, help="Base branch/ref for diff computation.")
    parser.add_argument("--prompt", default=None, help="Custom peer review instruction prompt.")
    parser.add_argument("--cwd", type=Path, default=None, help="Target working directory.")
    args = parser.parse_args(argv_in)
    cwd = (args.cwd or Path.cwd()).resolve()

    if args.status:
        result = detect_peer_reviewers(cwd=cwd)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Peer Reviewers Status ({cwd}):")
            for name, info in (result.get("providers") or {}).items():
                if isinstance(info, dict):
                    print(f"  {name:12s} enabled={bool(info.get('enabled'))} available={bool(info.get('available'))} "
                          f"model={info.get('default_model')} effort={info.get('effort')}")
            print(f"Preferred Provider : {result.get('preferred_provider')}")
            print(f"Invoke Hint        : {result.get('invoke_hint')}")
        return 0

    res = run_peer_review(cwd=cwd, provider=args.provider, model=args.model, effort=args.effort, scope=args.scope,
                          prompt=args.prompt, pr=args.pr, base=args.base, force=bool(args.force), dry_run=bool(args.dry_run))
    if args.json:
        print(json.dumps(res, indent=2))
    elif res.get("skipped"):
        print(f"Peer review skipped: {res.get('reason')} (status: {res.get('status')})")
    elif res.get("ok"):
        print(f"Peer review succeeded ({res.get('provider')}) in {res.get('elapsed_s')}s.")
        if res.get("summary"):
            print("\n" + str(res["summary"]))
    else:
        print(f"Peer review failed ({res.get('provider')}): {res.get('error')}", file=sys.stderr)
    return res.get("exit_code", 0) if res.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
