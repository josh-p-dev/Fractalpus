"""Cohesive Strangler-Fig helper cells for ``scripts/peer_reviewer.py``.

Pure Python 3.10+ stdlib helpers covering:
  - Diff normalization, filtering, git collection, and blast-radius classification
  - Provider name normalization, config sanitization, and binary discovery helpers
  - Ledger pass counting, LGTM verdict detection, and best-effort Astra scar ingestion
  - Provider dispatch helpers (Claude Code and Codex Astra) and token estimation
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# Fallback defaults if config_loader is unavailable
DEFAULT_CONFIG: dict[str, Any] = {
    "max_passes_per_pr": 1,
    "auto_leverage_when_enabled": True,
    "codex": {
        "enabled": False,
        "cli": "codex",
        "default_model": None,
        "effort": "auto",
    },
    "claude_code": {
        "enabled": False,
        "cli": "claude",
        "default_model": None,
        "effort": "auto",
    },
}

DOC_ONLY_SUFFIXES: frozenset[str] = frozenset({".md", ".txt", ".rst"})
DOCS_DIR_SUFFIXES: frozenset[str] = frozenset({".md", ".txt", ".rst", ".adoc"})

HIGH_BLAST_RADIUS_PREFIXES: tuple[str, ...] = (
    "hooks/",
    "fractalpus/hooks/",
    "fractalpus-native/hooks/",
    "fractalpus-native/",
    "fractalpus/bus/",
    ".github/workflows/",
    "fractalpus/",
    "scripts/",
)
HIGH_BLAST_RADIUS_EXACT: frozenset[str] = frozenset({"scripts/org_bus.py"})
HIGH_BLAST_RADIUS_KEYWORDS: tuple[str, ...] = (
    "safety",
    "guard",
    "secret",
    "auth",
    "sandbox",
    "redaction",
    "kill_switch",
)

SUPPORTED_PROVIDERS: tuple[str, ...] = ("claude-code", "codex")
VALID_PROVIDER_INPUTS: tuple[str, ...] = ("auto", "claude-code", "claude_code", "claude", "codex")

DEFAULT_BANNED_MODEL_SUBSTRINGS: tuple[str, ...] = (
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "flash_lite",
    "flash-lite",
    "hydrogen",
)


def normalize_diff_path(path: str) -> str:
    norm = str(path).strip().replace("\\", "/").lower()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def is_excluded_diff_path(path: str) -> bool:
    """Return True if path is an internal ops/git/lock artifact excluded from peer review."""
    norm = normalize_diff_path(path)
    if not norm:
        return False
    return (
        norm in {".ops", ".git"}
        or norm.startswith((".ops/", ".git/"))
        or norm.endswith(".lock")
    )


def filter_diff_text(diff_text: str) -> str:
    """Strip unified diff sections belonging to excluded paths (.ops/, .git/, *.lock)."""
    if not diff_text:
        return ""
    kept_sections: list[str] = []
    current_lines: list[str] = []
    skip_current = False
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if current_lines and not skip_current:
                kept_sections.append("".join(current_lines))
            current_lines = [line]
            skip_current = False
            parts = line.strip().split()
            if len(parts) >= 4:
                a_path = parts[2].removeprefix("a/")
                b_path = parts[3].removeprefix("b/")
                if is_excluded_diff_path(a_path) or is_excluded_diff_path(b_path):
                    skip_current = True
        else:
            current_lines.append(line)
    if current_lines and not skip_current:
        kept_sections.append("".join(current_lines))
    return "".join(kept_sections)


def classify_diff_blast_radius(files: Sequence[str]) -> dict[str, Any]:
    """Classify changed files as doc-only and/or high-blast-radius.

    Returns {"is_doc_only": bool, "is_high_blast_radius": bool, "matched_reasons": list[str]}.
    """
    normalized = [normalize_diff_path(f) for f in files if str(f).strip()]
    if not normalized:
        return {
            "is_doc_only": False,
            "is_high_blast_radius": False,
            "matched_reasons": [],
        }

    matched_reasons: list[str] = []
    seen_reasons: set[str] = set()

    def _add_reason(reason: str) -> None:
        if reason not in seen_reasons:
            seen_reasons.add(reason)
            matched_reasons.append(reason)

    for p in normalized:
        if p in HIGH_BLAST_RADIUS_EXACT:
            _add_reason(f"exact:{p}")
        for prefix in HIGH_BLAST_RADIUS_PREFIXES:
            if p.startswith(prefix):
                _add_reason(f"prefix:{prefix}")
                break
        for kw in HIGH_BLAST_RADIUS_KEYWORDS:
            if kw in p:
                _add_reason(f"keyword:{kw}")

    is_high_blast_radius = bool(matched_reasons)
    is_doc_only = False if is_high_blast_radius else all(
        Path(p).suffix in DOC_ONLY_SUFFIXES
        or (p.startswith("docs/") and Path(p).suffix in DOCS_DIR_SUFFIXES)
        for p in normalized
    )

    return {
        "is_doc_only": is_doc_only,
        "is_high_blast_radius": is_high_blast_radius,
        "matched_reasons": matched_reasons,
    }


def read_json_dict(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def sanitize_peer_reviewers_fallback(
    peer_reviewers: dict[str, Any],
    repo_root: Path,
    *,
    plugin_root: Path | None = None,
) -> dict[str, Any]:
    """Pure-stdlib fallback matching ``fractalpus.capability_discovery.sanitize_peer_reviewers_metadata``."""
    out = copy.deepcopy(peer_reviewers)
    subs: list[str] | None = None
    global_allow: set[str] = set()
    provider_allow: dict[str, set[str]] = {}
    root_cfg_dir = plugin_root if plugin_root is not None else Path(__file__).resolve().parent.parent

    def _norm_list(raw: Any) -> list[str]:
        if not isinstance(raw, (list, tuple, set)):
            return []
        return [s.strip().lower() for s in raw if isinstance(s, str) and s.strip()]

    for cfg_path in (
        root_cfg_dir / "fractalpus.config.json",
        repo_root / "fractalpus.config.json",
        repo_root / ".ops" / "fractalpus.json",
    ):
        cfg = read_json_dict(cfg_path)
        if "banned_models" not in cfg:
            continue
        bm = cfg.get("banned_models")
        if bm is None:
            continue
        if isinstance(bm, (list, tuple)):
            base = list(DEFAULT_BANNED_MODEL_SUBSTRINGS) if subs is None else list(subs)
            for item in _norm_list(bm):
                if item not in base:
                    base.append(item)
            subs = base
            continue
        if not isinstance(bm, dict):
            continue
        mode = str(bm.get("mode") or "merge").strip().lower()
        if mode == "replace":
            subs = _norm_list(bm.get("universal_substrings"))
            global_allow.clear()
            provider_allow.clear()
        elif isinstance(bm.get("universal_substrings"), (list, tuple, set)):
            base = list(DEFAULT_BANNED_MODEL_SUBSTRINGS) if subs is None else list(subs)
            if cfg_path == root_cfg_dir / "fractalpus.config.json" and subs is None:
                base = []
            for item in _norm_list(bm.get("universal_substrings")):
                if item not in base:
                    base.append(item)
            subs = base
        raw_allow = bm.get("allow_overrides")
        if isinstance(raw_allow, (list, tuple, set)):
            global_allow.update(_norm_list(raw_allow))
        elif isinstance(raw_allow, dict):
            for k, v in raw_allow.items():
                key = str(k).strip().lower()
                if key == "*":
                    global_allow.update(_norm_list(v))
                elif key:
                    provider_allow.setdefault(key, set()).update(_norm_list(v))
        unban = set(_norm_list(bm.get("unban_substrings")))
        if unban:
            base = list(DEFAULT_BANNED_MODEL_SUBSTRINGS) if subs is None else subs
            subs = [item for item in base if item not in unban]

    banned_subs = tuple(subs) if subs is not None else DEFAULT_BANNED_MODEL_SUBSTRINGS
    if not banned_subs:
        return out

    def _scrub(name: str, entry: dict[str, Any]) -> None:
        if bool(entry.get("enabled")):
            return
        raw_model = entry.get("default_model")
        if not isinstance(raw_model, str):
            return
        model_low = raw_model.strip().lower()
        if not model_low or model_low in global_allow:
            return
        nk = name.strip().lower()
        for alias in (nk, nk.replace("-", "_"), nk.replace("_", "-")):
            if model_low in provider_allow.get(alias, set()):
                return
        if any(sub in model_low for sub in banned_subs):
            entry["default_model"] = None
            entry["default_model_scrubbed"] = True

    providers_map = out.get("providers")
    if isinstance(providers_map, dict):
        for p_name, p_info in providers_map.items():
            if isinstance(p_info, dict):
                _scrub(str(p_name), p_info)
    for k, v in out.items():
        if k != "providers" and isinstance(v, dict) and ("enabled" in v or "default_model" in v):
            _scrub(str(k), v)
    return out


def sanitize_peer_reviewers(result: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    try:
        from fractalpus.capability_discovery import sanitize_peer_reviewers_metadata

        return sanitize_peer_reviewers_metadata(result, repo_root=repo_root)
    except (ImportError, OSError, ValueError, TypeError, AttributeError):
        return sanitize_peer_reviewers_fallback(result, repo_root)


def normalize_provider(name: str) -> str:
    """Normalize provider name string to canonical 'auto', 'claude-code', or 'codex'.

    Normalizes 'claude_code' and 'claude' to 'claude-code'.
    Raises ValueError for unknown providers.
    """
    cleaned = (name or "").strip().lower()
    if cleaned in ("claude_code", "claude-code", "claude"):
        return "claude-code"
    if cleaned == "codex":
        return "codex"
    if cleaned == "auto":
        return "auto"
    raise ValueError(
        f"Unknown peer review provider: {name!r}. Expected 'auto', 'claude-code', or 'codex'."
    )


def can_discover_codex() -> bool:
    """Check if codex CLI is discoverable via env var, PATH, or local app data."""
    env_p = os.environ.get("CODEX_CLI_PATH", "").strip()
    if env_p and Path(env_p).is_file():
        return True
    if shutil.which("codex"):
        return True
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        codex_bin_dir = Path(local_app_data) / "OpenAI" / "Codex" / "bin"
        if codex_bin_dir.is_dir():
            for p in codex_bin_dir.glob("*/codex.exe"):
                if p.is_file():
                    return True
    return False


def can_discover_claude(claude_mod: Any | None = None) -> bool:
    """Check if claude CLI is discoverable via invoke_claude_portable or fallback."""
    if claude_mod is not None and hasattr(claude_mod, "discover_claude_cli"):
        try:
            if claude_mod.discover_claude_cli():
                return True
        except (OSError, ValueError, TypeError, AttributeError):
            return False
    env_p = os.environ.get("CLAUDE_CLI_PATH", "").strip()
    if env_p and Path(env_p).is_file():
        return True
    return bool(shutil.which("claude"))


def atomic_write_config(config_path: Path, data: dict[str, Any]) -> None:
    """Write peer reviewer config JSON atomically."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        from fractalpus.bus_io import atomic_write_json

        atomic_write_json(config_path, data, indent=2)
    except ImportError:
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(config_path.parent),
                prefix=f".{config_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                tmp.write(json.dumps(data, indent=2) + "\n")
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, config_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


def collect_git_diff(
    cwd: Path,
    *,
    base: str | None = None,
) -> tuple[list[str], str]:
    """Collect changed files and unified diff from git safely with empty fallback."""
    if not (cwd / ".git").exists():
        return [], ""

    def _run_git(git_args: list[str]) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                ["git", *git_args],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None

    if base:
        names_res = _run_git(["diff", "--name-only", f"{base}...HEAD"])
        diff_res = _run_git(["diff", f"{base}...HEAD"])
    else:
        names_res = _run_git(["diff", "--name-only", "HEAD"])
        diff_res = _run_git(["diff", "HEAD"])
        if names_res is None or names_res.returncode != 0:
            names_res = _run_git(["diff", "--name-only"])
            diff_res = _run_git(["diff"])

    files = [
        line.strip()
        for line in ((names_res.stdout if names_res and names_res.returncode == 0 else "") or "").splitlines()
        if line.strip() and not is_excluded_diff_path(line.strip())
    ]
    diff_text = filter_diff_text((diff_res.stdout if diff_res and diff_res.returncode == 0 else "") or "")

    if not base:
        untracked_res = _run_git(["ls-files", "--others", "--exclude-standard"])
        if untracked_res is not None and untracked_res.returncode == 0 and untracked_res.stdout:
            seen = set(files)
            for line in untracked_res.stdout.splitlines():
                item = line.strip()
                if item and item not in seen and not is_excluded_diff_path(item):
                    files.append(item)
                    seen.add(item)

    if not base and not files:
        for ref in ("origin/main", "main"):
            fb_names = _run_git(["diff", "--name-only", f"{ref}...HEAD"])
            if fb_names is not None and fb_names.returncode == 0 and fb_names.stdout.strip():
                fb_diff = _run_git(["diff", f"{ref}...HEAD"])
                files = [
                    line.strip()
                    for line in fb_names.stdout.splitlines()
                    if line.strip() and not is_excluded_diff_path(line.strip())
                ]
                diff_text = filter_diff_text((fb_diff.stdout if fb_diff and fb_diff.returncode == 0 else "") or "")
                break

    return files, diff_text


def count_prior_passes(ledger_path: Path, *, pr: str | None, diff_hash: str | None) -> int:
    """Count prior completed passes for target pr or diff_hash in ledger."""
    if not ledger_path.is_file():
        return 0
    count = 0
    try:
        with open(ledger_path, encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get("exit_code") != 0 and record.get("status") not in ("success", "completed", "ok"):
                    continue
                if (pr and str(record.get("pr")) == str(pr)) or (
                    diff_hash and str(record.get("diff_hash")) == str(diff_hash)
                ):
                    count += 1
    except OSError:
        return 0
    return count


def latest_prior_pass_record(
    ledger_path: Path, *, pr: str | None, diff_hash: str | None
) -> dict[str, Any] | None:
    """Return the most recent completed pass record matching pr or diff_hash."""
    if not ledger_path.is_file():
        return None
    latest: dict[str, Any] | None = None
    try:
        with open(ledger_path, encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get("exit_code") != 0 and record.get("status") not in ("success", "completed", "ok"):
                    continue
                if (pr and str(record.get("pr")) == str(pr)) or (
                    diff_hash and str(record.get("diff_hash")) == str(diff_hash)
                ):
                    latest = record
    except OSError:
        return None
    return latest


def is_clean_lgtm(output_text: str | None) -> bool:
    """Return True when review output indicates a clean LGTM with no blocking findings."""
    if not output_text or not isinstance(output_text, str):
        return False
    low = output_text.lower()
    if any(tok in low for tok in ("[p0]", "[p1]", "verdict: fail", "verdict:fail", "block merge")):
        return False
    return any(
        tok in low
        for tok in ("verdict: pass", "verdict:pass", "lgtm", "no blocking findings", "no issues found")
    )


def append_ledger(ledger_path: Path, record: dict[str, Any]) -> None:
    """Safely append a completed pass record to .ops/peer_review_ledger.jsonl."""
    try:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with open(ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass


def maybe_ingest_astra_scars(
    output_text: str | None,
    *,
    chosen_provider: str,
    repo_root: Path,
) -> dict[str, Any] | None:
    """Best-effort ingestion of Astra [P0]/[P1]/[P2] findings into the scar ledger."""
    if not output_text or not isinstance(output_text, str):
        return None
    if chosen_provider != "codex" and not any(
        tag in output_text for tag in ("[P0]", "[P1]", "[P2]")
    ):
        return None
    try:
        from fractalpus.quality.astra_scar_ingestor import (
            extract_astra_findings_from_markdown,
            ingest_astra_scars,
        )

        findings = extract_astra_findings_from_markdown(
            output_text, source=chosen_provider
        )
        if not findings:
            return None
        scar_report = ingest_astra_scars(
            findings, strict=False, repo_root=repo_root
        )
        return {
            "accepted_count": len(scar_report.accepted),
            "verified_count": scar_report.verified_count,
            "unverified_count": scar_report.unverified_count,
            "deduplicated_count": scar_report.deduplicated_count,
            "rejected_count": len(scar_report.rejected),
            "verified_scar_ids": [
                r.scar_id for r in scar_report.accepted if r.receipt_verified
            ],
        }
    except Exception:  # noqa: BLE001
        return None


def build_default_review_prompt(*, pr: str | None, scope: str, base: str | None) -> str:
    """Build default cross-family peer review instruction prompt."""
    target_desc = f"PR #{pr}" if pr else f"scope '{scope}'"
    base_desc = f" against base '{base}'" if base else ""
    return (
        f"Perform an independent second-opinion cross-family peer review of {target_desc}{base_desc}. "
        "Focus strictly on high-leverage architectural correctness, edge cases, state transitions, "
        "security/concurrency hazards, error handling, contract adherence, and test coverage. "
        "Cite exact file:line evidence for any identified defects. Do not generate nitpick or cosmetic style comments."
    )


def empty_token_telemetry() -> dict[str, Any]:
    return {
        "input_tokens": None,
        "cached_input_tokens": None,
        "cache_read_input_tokens": None,
        "output_tokens": None,
        "reasoning_tokens": None,
        "total_cost_usd": None,
        "session_id": None,
        "duration_ms": None,
        "token_source": None,
    }


def estimate_char_tokens(prompt_text: str, output_text: str | None) -> dict[str, Any] | None:
    """Fallback character-based token estimate when provider telemetry is absent."""
    in_chars = len(prompt_text)
    out_chars = len(output_text or "")
    if in_chars <= 0 and out_chars <= 0:
        return None
    return {
        "input_tokens": max(1, (in_chars + 3) // 4) if in_chars > 0 else 0,
        "cached_input_tokens": 0,
        "output_tokens": max(1, (out_chars + 3) // 4) if out_chars > 0 else 0,
        "reasoning_tokens": 0,
        "token_source": "estimated_from_chars",
    }


def dispatch_claude_review(
    claude_mod: Any,
    *,
    prompt: str,
    cwd: Path,
    model: str | None,
    effort: str,
    timeout: int,
    token_telemetry: dict[str, Any],
) -> dict[str, Any]:
    """Dispatch review via invoke_claude_portable.run_claude."""
    try:
        receipt = claude_mod.run_claude(
            prompt=prompt,
            cwd=cwd,
            model=model,
            effort=effort,
            mode="review",
            timeout=timeout,
            dry_run=False,
            policy_root=cwd,
        )
        dispatcher_skipped = bool(getattr(receipt, "skipped", False))
        dispatcher_status = str(getattr(receipt, "status", None) or "skipped") if dispatcher_skipped else None
        dispatcher_reason = getattr(receipt, "reason", None) if dispatcher_skipped else None
        if getattr(receipt, "input_tokens", None) is not None:
            token_telemetry["input_tokens"] = receipt.input_tokens
            token_telemetry["token_source"] = "claude_json"
        if getattr(receipt, "cache_read_input_tokens", None) is not None:
            token_telemetry["cache_read_input_tokens"] = receipt.cache_read_input_tokens
            token_telemetry["cached_input_tokens"] = receipt.cache_read_input_tokens
        if getattr(receipt, "output_tokens", None) is not None:
            token_telemetry["output_tokens"] = receipt.output_tokens
            token_telemetry["token_source"] = "claude_json"
        if getattr(receipt, "total_cost_usd", None) is not None:
            token_telemetry["total_cost_usd"] = receipt.total_cost_usd
        if getattr(receipt, "session_id", None) is not None:
            token_telemetry["session_id"] = receipt.session_id
        if getattr(receipt, "duration_ms", None) is not None:
            token_telemetry["duration_ms"] = receipt.duration_ms
        return {
            "exit_code": receipt.exit_code,
            "output_text": receipt.result_text,
            "summary_text": receipt.result_text,
            "error_msg": receipt.error,
            "dispatcher_skipped": dispatcher_skipped,
            "dispatcher_status": dispatcher_status,
            "dispatcher_reason": dispatcher_reason,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "exit_code": 1,
            "output_text": None,
            "summary_text": None,
            "error_msg": f"Failed to dispatch Claude review: {exc}",
            "dispatcher_skipped": False,
            "dispatcher_status": None,
            "dispatcher_reason": None,
        }


def dispatch_codex_review(
    astra_mod: Any,
    *,
    prompt: str,
    cwd: Path,
    model: str | None,
    effort: str,
    pass_index: int,
    timeout: int,
    base: str | None,
    token_telemetry: dict[str, Any],
) -> dict[str, Any]:
    """Dispatch review via invoke_astra_portable.main."""
    exit_code = 1
    output_text: str | None = None
    summary_text: str | None = None
    error_msg: str | None = None
    dispatcher_skipped = False
    dispatcher_status: str | None = None
    dispatcher_reason: str | None = None

    with tempfile.TemporaryDirectory() as td:
        out_file = Path(td) / "review_output.md"
        meta_file = Path(td) / "review_meta.json"
        argv = [
            "--cwd", str(cwd),
            "--model", str(model),
            "--effort", effort,
            "--pass-index", str(pass_index),
            "--prompt", prompt,
            "--timeout", str(timeout),
            "-o", str(out_file),
            "--meta-json", str(meta_file),
        ]
        if base:
            argv.extend(["--base", base])

        try:
            exit_code = astra_mod.main(argv)
            if out_file.is_file():
                output_text = out_file.read_text(encoding="utf-8-sig")
                summary_text = output_text
            if meta_file.is_file():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8-sig"))
                    if isinstance(meta, dict):
                        if meta.get("error"):
                            error_msg = str(meta["error"])
                        if bool(meta.get("skipped")):
                            dispatcher_skipped = True
                            dispatcher_status = str(meta.get("status") or "skipped")
                            dispatcher_reason = meta.get("reason")
                        for tok_key in (
                            "input_tokens",
                            "cached_input_tokens",
                            "output_tokens",
                            "reasoning_tokens",
                            "token_source",
                        ):
                            if meta.get(tok_key) is not None:
                                token_telemetry[tok_key] = meta.get(tok_key)
                except (OSError, json.JSONDecodeError, ValueError, TypeError):
                    meta = {}
        except Exception as exc:  # noqa: BLE001
            exit_code = 1
            error_msg = f"Failed to dispatch Codex review: {exc}"

    return {
        "exit_code": exit_code,
        "output_text": output_text,
        "summary_text": summary_text,
        "error_msg": error_msg,
        "dispatcher_skipped": dispatcher_skipped,
        "dispatcher_status": dispatcher_status,
        "dispatcher_reason": dispatcher_reason,
    }
