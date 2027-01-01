"""Portable cross-harness dispatcher for scoped GPT-6.3 Astra missions via local Codex CLI.

Project-agnostic (zero hardcoded repository paths or domain strings):
  1. Auto-discovers `codex` (`--codex-exe` -> `CODEX_CLI_PATH` -> `PATH` -> newest
     `%LOCALAPPDATA%\\OpenAI\\Codex\\bin\\*\\codex.exe`).
  2. Never reads `sys.stdin` implicitly unless `--prompt-stdin` or `--prompt -` is passed
     (prevents non-interactive shell hangs).
  3. Preserves rollout persistence by default (`--ephemeral` OFF) so Astra's internal
     subagents can fork cleanly without `no rollout found` errors.
  4. Enforces approved model policy (`gpt-6.3-astra`), mutually exclusive `review`
     selectors, and project-declared `forbidden_path_patterns` from `<repo>/.ops/fractalpus.json`
     (with legacy `.ops/ORG_CONFIG.json` compatibility).
  5. Writes `-o` to a sibling temp file and publishes atomically to `--output` ONLY
     after `exit_code == 0` so failed/timed-out runs never overwrite clean reports.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util as _importlib_util
import inspect
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:
    def windows_silent_subprocess_kwargs(
        creationflags: int = 0, *, platform: str | None = None
    ) -> dict[str, Any]:
        target_platform = platform if platform is not None else sys.platform
        if target_platform == "win32":
            detached = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
            new_console = int(getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010))
            no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            flags = (int(creationflags) & ~(detached | new_console)) | no_window
            kwargs: dict[str, Any] = {"creationflags": flags}
            if hasattr(subprocess, "STARTUPINFO"):
                si = subprocess.STARTUPINFO()
                si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
                si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
                kwargs["startupinfo"] = si
            return kwargs
        return {"creationflags": int(creationflags)} if creationflags else {}


def _silent_codex_popen_kwargs(*, platform: str | None = None) -> dict[str, object]:
    """Return platform-appropriate Popen kwargs for spawning Codex CLI without popups."""
    target_platform = platform if platform is not None else sys.platform
    if target_platform == "win32":
        return dict(
            windows_silent_subprocess_kwargs(
                creationflags=int(
                    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                ),
                platform=target_platform,
            )
        )
    return {"start_new_session": True}

_THIS_DIR = Path(__file__).resolve().parent
_DEFAULT_POLICY_ROOT = _THIS_DIR.parent


try:
    from scripts._sibling_loader import (
        load_sibling_module as _load_sibling_module,
        try_load_sibling_module as _try_load_sibling_module,
    )
except ImportError:  # pragma: no cover - script-mode import fallback
    _loader_spec = _importlib_util.spec_from_file_location("_sibling_loader", _THIS_DIR / "_sibling_loader.py")
    if _loader_spec is None or _loader_spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {_THIS_DIR}")
    _loader_mod = _importlib_util.module_from_spec(_loader_spec)
    sys.modules.setdefault("_sibling_loader", _loader_mod)
    _loader_spec.loader.exec_module(_loader_mod)
    _load_sibling_module = _loader_mod.load_sibling_module
    _try_load_sibling_module = _loader_mod.try_load_sibling_module


config_loader = _load_sibling_module("config_loader")
_emit_summary = _load_sibling_module("summary_emitter").emit_summary
MODEL_SLUG_GPT_6_3_ASTRA = str(getattr(config_loader, "MODEL_SLUG_GPT_6_3_ASTRA", "gpt-6.3-astra"))

pcp_engine = _try_load_sibling_module("pcp_engine")
jev_gates = _try_load_sibling_module("jev_gates")
astra_scar_harvester = _try_load_sibling_module("scar_harvester")

def _is_gemini_model_slug(slug: str) -> bool:
    return str(slug or '').strip().lower().startswith('gemini')


def _log_astra_exc(context: str, exc: BaseException) -> None:
    """Emit a structured diagnostic line to stderr for non-fatal fallbacks."""
    sys.stderr.write(f"[invoke_astra_portable] {context}: {type(exc).__name__}: {exc}\n")


def _ensure_codex_peer_sniper_model(
    candidate: str,
    *,
    policy_root: Path,
    policy_models: dict[str, Any] | None = None,
    target_models: dict[str, Any] | None = None,
) -> str:
    """Guard Codex CLI dispatch so a Gemini slug is never passed as the peer_sniper model."""
    cleaned = str(candidate or '').strip()
    if cleaned and not _is_gemini_model_slug(cleaned):
        return cleaned
    for mapping in (target_models or {}, policy_models or {}):
        raw_slug = str(mapping.get('peer_sniper') or '').strip()
        if raw_slug and not _is_gemini_model_slug(raw_slug):
            return raw_slug
    try:
        for allowed in config_loader.resolve_allowed_peer_sniper_models(cwd=policy_root):
            slug = str(allowed or '').strip()
            if slug and not _is_gemini_model_slug(slug):
                return slug
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        _log_astra_exc("resolve_allowed_peer_sniper_models", exc)
    return MODEL_SLUG_GPT_6_3_ASTRA


def _resolve_target_model_and_effort(cwd: Path, policy_root: Path) -> tuple[str, str]:
    """Resolve peer_sniper model & effort using layered config_loader precedence (respects FRACTALPUS_MODEL_LOCK & env overrides).

    Allowlist validation remains anchored to trusted ``policy_root``.
    """
    policy_cfg = config_loader.load_config(policy_root)
    policy_models = policy_cfg.get("models") if isinstance(policy_cfg.get("models"), dict) else {}
    target_cfg = config_loader.load_config(cwd)
    target_models = target_cfg.get("models") if isinstance(target_cfg.get("models"), dict) else {}
    locked = config_loader._is_model_lock_active(policy_cfg) or config_loader._is_model_lock_active(target_cfg)

    env_model = os.environ.get("FRACTALPUS_MODEL_PEER_SNIPER", "").strip()
    if env_model:
        model = env_model
    elif locked:
        model = config_loader.resolve_model("peer_sniper", cwd=policy_root)
    elif (cwd / ".ops" / "fractalpus.json").is_file():
        model = str(target_models.get("peer_sniper") or config_loader.resolve_model("peer_sniper", cwd=policy_root)).strip()
    else:
        model = config_loader.resolve_model("peer_sniper", cwd=policy_root)

    model = _ensure_codex_peer_sniper_model(
        model,
        policy_root=policy_root,
        policy_models=policy_models,
        target_models=target_models,
    )

    env_effort = os.environ.get("FRACTALPUS_PEER_SNIPER_EFFORT", "").strip()
    if env_effort:
        effort = env_effort
    elif locked:
        effort = str(policy_models.get("peer_sniper_effort") or "xhigh").strip()
    elif (cwd / ".ops" / "fractalpus.json").is_file():
        effort = str(target_models.get("peer_sniper_effort") or policy_models.get("peer_sniper_effort") or "xhigh").strip()
    else:
        effort = str(policy_models.get("peer_sniper_effort") or "xhigh").strip()
    return model, effort


DEFAULT_MODEL = _ensure_codex_peer_sniper_model(
    config_loader.resolve_model("peer_sniper", cwd=_DEFAULT_POLICY_ROOT),
    policy_root=_DEFAULT_POLICY_ROOT,
    policy_models=(config_loader.load_config(_DEFAULT_POLICY_ROOT).get("models") or {}),
)
DEFAULT_EFFORT = str(
    (config_loader.load_config(_DEFAULT_POLICY_ROOT).get("models") or {}).get("peer_sniper_effort") or "xhigh"
)
APPROVED_MODELS = config_loader.resolve_allowed_peer_sniper_models(cwd=_DEFAULT_POLICY_ROOT)
CONCRETE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
VALID_EFFORTS = ("auto",) + CONCRETE_EFFORTS
VALID_MODES = ("audit", "review", "challenger")
_SESSION_ID_RE = re.compile(r"^session id:\s*([0-9a-fA-F-]+)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class PortableAstraReceipt:
    mode: str
    model: str
    effort: str
    codex_exe: str
    cwd: str
    exit_code: int
    elapsed_s: float
    session_id: str | None
    output_path: str | None
    output_bytes: int
    output_sha256: str | None
    log_path: str | None
    argv: list[str]
    error: str | None = None
    skipped: bool = False
    effort_reason: str | None = None
    scar_harvest_path: str | None = None
    scar_harvest_count: int = 0
    scar_harvest_error: str | None = None
    scar_harvest_applied: bool = False
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    token_source: str | None = None


def _coerce_nonneg_int(val: object) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int) and val >= 0:
        return val
    return None


def _extract_usage_fields(obj: dict[str, Any]) -> dict[str, int] | None:
    """Extract normalized token counts from a single usage mapping."""
    in_tok = _coerce_nonneg_int(obj.get("input_tokens"))
    if in_tok is None:
        in_tok = _coerce_nonneg_int(obj.get("prompt_tokens"))
    out_tok = _coerce_nonneg_int(obj.get("output_tokens"))
    if out_tok is None:
        out_tok = _coerce_nonneg_int(obj.get("completion_tokens"))
    cached = _coerce_nonneg_int(obj.get("cached_input_tokens"))
    if cached is None:
        in_details = obj.get("input_tokens_details") or obj.get("prompt_tokens_details")
        if isinstance(in_details, dict):
            cached = _coerce_nonneg_int(in_details.get("cached_tokens"))
    reasoning = _coerce_nonneg_int(obj.get("reasoning_tokens"))
    if reasoning is None:
        out_details = obj.get("output_tokens_details") or obj.get("completion_tokens_details")
        if isinstance(out_details, dict):
            reasoning = _coerce_nonneg_int(out_details.get("reasoning_tokens"))
    if in_tok is None and out_tok is None and cached is None and reasoning is None:
        return None
    return {
        "input_tokens": int(in_tok or 0),
        "cached_input_tokens": int(cached or 0),
        "output_tokens": int(out_tok or 0),
        "reasoning_tokens": int(reasoning or 0),
    }


def parse_codex_usage_tokens(
    raw_text: str,
    *,
    prompt_chars: int = 0,
    output_chars: int = 0,
) -> dict[str, Any]:
    """Parse real Codex CLI JSON/JSONL usage telemetry, or fall back honestly to char estimation."""
    summary_usage: dict[str, int] | None = None
    event_usages: list[dict[str, int]] = []

    for line in (raw_text or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("{") or not stripped.endswith("}"):
            continue
        try:
            obj = json.loads(stripped)
        except (ValueError, json.JSONDecodeError):
            continue
        if not isinstance(obj, dict):
            continue

        if isinstance(obj.get("total_token_usage"), dict):
            parsed = _extract_usage_fields(obj["total_token_usage"])
            if parsed is not None:
                summary_usage = parsed
            continue
        info = obj.get("info")
        if isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
            parsed = _extract_usage_fields(info["total_token_usage"])
            if parsed is not None:
                summary_usage = parsed
            continue

        usage_obj = obj.get("usage")
        if not isinstance(usage_obj, dict):
            resp = obj.get("response")
            if isinstance(resp, dict) and isinstance(resp.get("usage"), dict):
                usage_obj = resp["usage"]
        if isinstance(usage_obj, dict):
            parsed = _extract_usage_fields(usage_obj)
            if parsed is not None:
                event_usages.append(parsed)
            continue

        if any(k in obj for k in ("input_tokens", "output_tokens", "prompt_tokens", "completion_tokens")):
            parsed = _extract_usage_fields(obj)
            if parsed is not None:
                event_usages.append(parsed)

    if summary_usage is not None:
        return {**summary_usage, "token_source": "measured"}

    if event_usages:
        return {
            "input_tokens": sum(u["input_tokens"] for u in event_usages),
            "cached_input_tokens": sum(u["cached_input_tokens"] for u in event_usages),
            "output_tokens": sum(u["output_tokens"] for u in event_usages),
            "reasoning_tokens": sum(u["reasoning_tokens"] for u in event_usages),
            "token_source": "measured",
        }

    if prompt_chars > 0 or output_chars > 0:
        return {
            "input_tokens": max(1, (prompt_chars + 3) // 4) if prompt_chars > 0 else 0,
            "cached_input_tokens": 0,
            "output_tokens": max(1, (output_chars + 3) // 4) if output_chars > 0 else 0,
            "reasoning_tokens": 0,
            "token_source": "estimated_from_chars",
        }

    return {
        "input_tokens": None,
        "cached_input_tokens": None,
        "output_tokens": None,
        "reasoning_tokens": None,
        "token_source": None,
    }


def load_forbidden_patterns(cwd: Path, *, policy_root: Path | None = None) -> list[re.Pattern[str]]:
    eff_policy_root = (policy_root or _DEFAULT_POLICY_ROOT).resolve()
    patterns = list(config_loader.resolve_forbidden_patterns(eff_policy_root))
    seen = {pat.pattern for pat in patterns}
    eff_cwd = cwd.resolve()
    if eff_cwd != eff_policy_root and (
        (eff_cwd / ".ops" / "fractalpus.json").is_file() or (eff_cwd / ".ops" / "ORG_CONFIG.json").is_file()
    ):
        for pat in config_loader.resolve_forbidden_patterns(eff_cwd):
            if pat.pattern not in seen:
                patterns.append(pat)
                seen.add(pat.pattern)
    return patterns


def validate_forbidden(text: str, paths: Sequence[Path], patterns: Sequence[re.Pattern[str]]) -> None:
    for pat in patterns:
        if text and pat.search(text):
            raise ValueError(f"Refusing Astra dispatch: prompt matches forbidden pattern `{pat.pattern}`.")
        for p in paths:
            if pat.search(str(p)):
                raise ValueError(f"Refusing Astra dispatch: path `{p}` matches forbidden pattern `{pat.pattern}`.")


def discover_codex_exe(explicit: str | None = None) -> Path:
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
        raise FileNotFoundError(f"Explicit --codex-exe not found: {explicit}")
    env_p = os.environ.get("CODEX_CLI_PATH", "").strip()
    if env_p and Path(env_p).is_file():
        return Path(env_p)
    if which_p := shutil.which("codex"):
        return Path(which_p)
    lad = os.environ.get("LOCALAPPDATA", "").strip()
    if lad:
        bin_root = Path(lad) / "OpenAI" / "Codex" / "bin"
        if bin_root.is_dir():
            cands = sorted(bin_root.rglob("codex.exe"), key=lambda x: x.stat().st_mtime, reverse=True)
            if cands:
                return cands[0]
    raise FileNotFoundError("Could not locate codex executable via --codex-exe, CODEX_CLI_PATH, PATH, or LOCALAPPDATA.")


def build_codex_argv(
    *,
    codex_exe: Path,
    mode: str,
    cwd: Path,
    model: str,
    effort: str,
    output_path: Path | None,
    images: Sequence[Path],
    strict_config: bool,
    ephemeral: bool,
    trust_repo_hooks: bool = False,
    skip_git_repo_check: bool = False,
    no_worktree: bool = False,
    policy_root: Path | None = None,
    review_base: str | None,
    review_commit: str | None,
    review_uncommitted: bool,
    review_title: str | None,
    has_prompt: bool,
) -> list[str]:
    eff_policy_root = (policy_root or _DEFAULT_POLICY_ROOT).resolve()
    allowed = config_loader.resolve_allowed_peer_sniper_models(cwd=eff_policy_root)
    if _is_gemini_model_slug(model):
        raise ValueError(f"Gemini model {model!r} cannot be dispatched to Codex CLI; use a peer_sniper model.")
    if model not in allowed:
        raise ValueError(f"Model {model!r} not in approved allowlist {sorted(allowed)}.")
    if mode not in VALID_MODES:
        raise ValueError(f"Unsupported mode {mode!r}; expected {VALID_MODES}.")
    if effort not in CONCRETE_EFFORTS:
        raise ValueError(f"Unsupported effort {effort!r}; expected {CONCRETE_EFFORTS}.")

    if mode == "review":
        selectors = sum((review_base is not None, review_commit is not None, bool(review_uncommitted), bool(has_prompt)))
        if selectors != 1:
            raise ValueError(
                "codex exec review requires exactly ONE selector: --base, --commit, --uncommitted, OR a custom prompt. "
                "For a diff review with a custom rubric, use --mode audit and ask Astra to run `git diff <base>...HEAD`."
            )
        argv = [str(codex_exe), "exec", "review"]
        if strict_config:
            argv.append("--strict-config")
        if ephemeral:
            argv.append("--ephemeral")
        if trust_repo_hooks:
            argv.append("--dangerously-bypass-hook-trust")
        argv.extend(["-m", model, "-c", f'model_reasoning_effort="{effort}"'])
        if review_base:
            argv.extend(["--base", review_base])
        elif review_commit:
            argv.extend(["--commit", review_commit])
        elif review_uncommitted:
            argv.append("--uncommitted")
        if review_title:
            argv.extend(["--title", review_title])
        if output_path is not None:
            argv.extend(["-o", str(output_path)])
        if has_prompt:
            argv.append("-")
        return argv

    argv = [str(codex_exe), "exec"]
    if strict_config:
        argv.append("--strict-config")
    if ephemeral:
        argv.append("--ephemeral")
    if trust_repo_hooks:
        argv.append("--dangerously-bypass-hook-trust")
    if skip_git_repo_check:
        argv.append("--skip-git-repo-check")
    argv.extend(["-m", model, "-c", f'model_reasoning_effort="{effort}"', "-C", str(cwd)])
    if mode == "audit":
        argv.extend(["-s", "read-only"])
    elif mode == "challenger":
        if no_worktree:
            argv.extend(["-s", "workspace-write"])
        else:
            argv.extend(["--worktree", "-s", "workspace-write"])
    for img in images:
        argv.extend(["-i", str(img)])
    if output_path is not None:
        argv.extend(["-o", str(output_path)])
    argv.append("-")
    return argv


def _load_prompt(args: argparse.Namespace) -> str:
    sources = sum(bool(x) for x in (args.prompt is not None and args.prompt != "-", args.prompt_file is not None, args.prompt_stdin or args.prompt == "-"))
    if sources > 1:
        raise ValueError("Specify at most one of --prompt, --prompt-file, or --prompt-stdin / '--prompt -'.")
    if args.prompt_file is not None:
        return args.prompt_file.read_text(encoding="utf-8")
    if args.prompt_stdin or args.prompt == "-":
        return sys.stdin.read()
    return args.prompt or ""


def prepare_dispatch_prompt(
    *,
    caller_prompt: str,
    cwd: Path,
    all_paths: Sequence[Path],
    pcp_level: str = "",
    pcp_role: str = "",
    policy_root: Path | None = None,
) -> str:
    """Validate caller-supplied prompt/paths FIRST, then prepend trusted DRY PCP overlay."""
    eff_policy_root = (policy_root or _DEFAULT_POLICY_ROOT).resolve()
    validate_forbidden(caller_prompt, all_paths, load_forbidden_patterns(cwd, policy_root=eff_policy_root))
    if (pcp_level or pcp_role) and pcp_engine is not None and caller_prompt:
        card, src, _ = pcp_engine.resolve_shift_card(cwd=eff_policy_root)
        if pcp_level:
            lvl = pcp_engine.normalize_level(pcp_level, default="worker")
            card["level"] = lvl.upper() if lvl != "worker" else "worker"
        if pcp_role:
            card["role"] = pcp_engine.normalize_role(pcp_role, default="skeptic")
        pcp_block = pcp_engine.render_pcp(
            card=card, card_source=src, workspace_root=eff_policy_root, checkpoint_count=1, output_format="codex"
        )["text"]
        return f"{pcp_block}\n\n---\n\n{caller_prompt}"
    return caller_prompt


def _collect_git_diff(
    cwd: Path,
    *,
    base: str | None = None,
    commit: str | None = None,
    uncommitted: bool = False,
) -> tuple[list[str], str]:
    """Collect changed file paths and unified diff from git with safe empty fallback."""
    if not (cwd / ".git").exists():
        return [], ""

    def _run_git(git_args: list[str]) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                ["git", *git_args],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except (OSError, subprocess.TimeoutExpired):
            return None

    if commit:
        names_res = _run_git(["show", "--name-only", "--pretty=", commit])
        diff_res = _run_git(["show", commit])
    elif base:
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
        if line.strip()
    ]
    diff_text = (diff_res.stdout if diff_res and diff_res.returncode == 0 else "") or ""
    if not commit and not base:
        untracked_res = _run_git(["ls-files", "--others", "--exclude-standard"])
        if untracked_res is not None and untracked_res.returncode == 0 and untracked_res.stdout:
            seen = set(files)
            for line in untracked_res.stdout.splitlines():
                item = line.strip()
                if item and item not in seen:
                    files.append(item)
                    seen.add(item)
    if not commit and not base and not uncommitted and not files:
        for ref in ("origin/main", "main"):
            fb_names = _run_git(["diff", "--name-only", f"{ref}...HEAD"])
            if fb_names is not None and fb_names.returncode == 0 and fb_names.stdout.strip():
                fb_diff = _run_git(["diff", f"{ref}...HEAD"])
                files = [line.strip() for line in fb_names.stdout.splitlines() if line.strip()]
                diff_text = (fb_diff.stdout if fb_diff and fb_diff.returncode == 0 else "") or ""
                break
    return files, diff_text


def _write_skip_receipt(
    output_path: Path,
    *,
    reason: str,
    pass_index: int,
    active_gear: str,
    diff_loc: int,
) -> tuple[int, str]:
    """Atomically write a markdown skip receipt and return ``(byte_len, sha256)``."""
    content = (
        "[SKIPPED BY JEV PROPORTIONAL EFFORT GATE]\n\n"
        f"- **reason:** `{reason}`\n"
        f"- **pass_index:** `{pass_index}`\n"
        f"- **active_gear:** `{active_gear}`\n"
        f"- **diff_loc:** `{diff_loc}`\n"
    )
    raw = content.encode("utf-8")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{output_path.name}.", suffix=".tmp", dir=str(output_path.parent))
    tmp_path = Path(tmp)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(str(tmp_path), str(output_path))
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return len(raw), hashlib.sha256(raw).hexdigest()


def _summarize_receipt(receipt: PortableAstraReceipt) -> dict[str, object]:
    return {
        "mode": receipt.mode,
        "model": receipt.model,
        "effort": receipt.effort,
        "exit_code": receipt.exit_code,
        "elapsed_s": receipt.elapsed_s,
        "session_id": receipt.session_id,
        "output_bytes": receipt.output_bytes,
        "skipped": receipt.skipped,
        "error": receipt.error,
        "effort_reason": receipt.effort_reason,
        "input_tokens": receipt.input_tokens,
        "cached_input_tokens": receipt.cached_input_tokens,
        "output_tokens": receipt.output_tokens,
        "reasoning_tokens": receipt.reasoning_tokens,
        "token_source": receipt.token_source,
    }


def _coerce_positive_issue_id(val: object) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool) and val > 0:
        return val
    if isinstance(val, str):
        cleaned = val.strip().lstrip("#").strip()
        if cleaned.isascii() and cleaned.isdigit():
            parsed = int(cleaned)
            return parsed if parsed > 0 else None
    return None


def _detect_shift_card_issue(cwd: Path) -> int | None:
    """Return positive int ``ticket_issue`` from `.ops/SHIFT_CARD.json` or `pcp_engine`, else None."""
    card_path = cwd / ".ops" / "SHIFT_CARD.json"
    if card_path.is_file():
        try:
            raw = json.loads(card_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                parsed = _coerce_positive_issue_id(raw.get("ticket_issue"))
                if parsed is not None:
                    return parsed
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            pass
    if pcp_engine is not None:
        try:
            card, _, _ = pcp_engine.resolve_shift_card(cwd=cwd)
            if isinstance(card, dict):
                parsed = _coerce_positive_issue_id(card.get("ticket_issue"))
                if parsed is not None:
                    return parsed
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            _log_astra_exc("detect_shift_card_issue", exc)
    return None


def _parse_astra_verdict(output_text: str, exit_code: int) -> str:
    """Separate process exit status from semantic review verdict (PASS/FAIL/UNKNOWN)."""
    if exit_code != 0:
        return "FAIL"
    text = output_text or ""
    if re.search(r"(?im)^\s*#{0,6}\s*verdict\s*[:\-\u2013\u2014]+\s*\*{0,2}\s*FAIL\b", text):
        return "FAIL"
    if re.search(r"(?im)^\s*#{0,6}\s*verdict\s*[:\-\u2013\u2014]+\s*\*{0,2}\s*PASS\b", text):
        return "PASS"
    if re.search(r"(?im)\bblock\s+merge\b", text):
        return "FAIL"
    if re.search(r"(?im)^\s*(?:-\s*)?PASS\b", text):
        return "PASS"
    if re.search(r"(?im)^\s*(?:-\s*)?FAIL\b", text):
        return "FAIL"
    return "UNKNOWN"


def _summarize_astra_findings(output_text: str, *, max_chars: int = 500) -> str:
    """Extract a concise clamped top-findings summary from Astra output text."""
    lines = [line.strip() for line in (output_text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    bullets = [
        line for line in lines
        if line.startswith(("- ", "* ")) or re.match(r"^\d+\.\s+", line)
    ]
    selected = bullets if bullets else lines
    summary = "\n".join(selected[:8])
    if len(summary) > max_chars:
        if max_chars <= 3:
            return summary[:max_chars]
        return summary[: max_chars - 3].rstrip() + "..."
    return summary


def _post_astra_gh_receipt(
    issue: int,
    *,
    receipt: PortableAstraReceipt,
    output_text: str,
    rsi_epic: int | None = None,
    cwd: Path | None = None,
) -> bool:
    """Post a structured markdown Astra receipt comment to a GitHub issue (strictly fail-open)."""
    if not isinstance(issue, int) or isinstance(issue, bool) or issue <= 0:
        return False
    verdict = _parse_astra_verdict(output_text, receipt.exit_code)
    exec_status = "OK" if receipt.exit_code == 0 else "ERROR"
    lines = [
        f"### Astra Receipt ({verdict})",
        "",
        f"- **verdict:** `{verdict}`",
        f"- **exec_status:** `{exec_status}`",
        f"- **mode:** `{receipt.mode}`",
        f"- **model:** `{receipt.model}`",
        f"- **effort:** `{receipt.effort}`",
        f"- **exit_code:** `{receipt.exit_code}`",
        f"- **session_id:** `{receipt.session_id or 'none'}`",
    ]
    if isinstance(rsi_epic, int) and not isinstance(rsi_epic, bool) and rsi_epic > 0:
        lines.append(f"- **rsi_epic:** `#{rsi_epic}`")
    summary = _summarize_astra_findings(output_text)
    if summary:
        lines.extend(["", "**Top Findings:**", summary])
    body = "\n".join(lines)
    try:
        res = subprocess.run(
            ["gh", "issue", "comment", str(issue), "--body", body],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return res.returncode == 0
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return False


def _record_astra_capability_ledger(receipt: PortableAstraReceipt) -> None:
    """Emit honest ``peer_reviewer:codex`` rows into ``<cwd>/.ops/capability_ledger.jsonl``.

    Null-Work Falsification Probe:
      - Skipped / dry-run runs emit ``execution_mode="dry_run"`` with ``effective=0``.
      - Missing binary, errors, non-zero exits, or empty output emit ``invoked`` with ``effective=0``.
      - Only real non-skipped runs with ``exit_code == 0``, ``output_bytes > 0``,
        ``output_sha256``, and ``error is None`` emit an ``effective`` row.
    """
    try:
        ops_dir = Path(receipt.cwd) / ".ops"
        if not ops_dir.is_dir():
            return
        ledger_path = ops_dir / "capability_ledger.jsonl"
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        exec_id = f"astra_{receipt.session_id or uuid.uuid4().hex[:12]}"
        is_skipped = bool(receipt.skipped or receipt.effort == "skip")
        is_effective = (
            not is_skipped
            and receipt.exit_code == 0
            and receipt.error is None
            and isinstance(receipt.output_bytes, int)
            and receipt.output_bytes > 0
            and bool(receipt.output_sha256)
        )
        detail = {
            "mode": receipt.mode,
            "model": receipt.model,
            "effort": receipt.effort,
            "exit_code": receipt.exit_code,
            "output_bytes": receipt.output_bytes,
            "output_sha256": receipt.output_sha256,
            "skipped": is_skipped,
            "execution_mode": "dry_run" if is_skipped else "live",
            "effective": 1 if is_effective else 0,
            "error": receipt.error,
        }
        latency_ms = round(float(receipt.elapsed_s) * 1000.0, 2)
        rows = [
            {
                "schema_version": "1.0",
                "event_id": uuid.uuid4().hex,
                "execution_id": exec_id,
                "capability_id": "peer_reviewer:codex",
                "organ_id": "peer_reviewer:codex",
                "kind": "peer_reviewer",
                "event_type": "invoked",
                "stage": "invoked",
                "state": "invoked",
                "phase": "peer_review",
                "invoked": 0 if is_skipped else 1,
                "effective": 1 if is_effective else 0,
                "ts_utc": now_iso,
                "timestamp_utc": now_iso,
                "provenance": "live_execution",
                "latency_ms": latency_ms,
                "tokens_saved_est": 0,
                "cost_usd_saved": 0.0,
                "detail": detail,
            }
        ]
        if is_effective:
            rows.append(
                {
                    "schema_version": "1.0",
                    "event_id": uuid.uuid4().hex,
                    "execution_id": exec_id,
                    "capability_id": "peer_reviewer:codex",
                    "organ_id": "peer_reviewer:codex",
                    "kind": "peer_reviewer",
                    "event_type": "effective",
                    "stage": "effective",
                    "state": "effective",
                    "phase": "peer_review",
                    "invoked": 1,
                    "effective": 1,
                    "ts_utc": now_iso,
                    "timestamp_utc": now_iso,
                    "provenance": "live_execution",
                    "latency_ms": 0.0,  # The invoked event owns the full duration.
                    "tokens_saved_est": 0,
                    "cost_usd_saved": 0.0,
                    "detail": detail,
                }
            )
        payload = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(payload)
    except OSError:
        pass


def _write_meta_and_print(
    receipt: PortableAstraReceipt, meta_json: Path | None, *, summary: bool = False
) -> int:
    _record_astra_capability_ledger(receipt)
    payload = asdict(receipt)
    if meta_json is not None:
        meta_json.parent.mkdir(parents=True, exist_ok=True)
        meta_json.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    if summary:
        _emit_summary(_summarize_receipt(receipt))
    else:
        print(json.dumps(payload), flush=True)
    return receipt.exit_code


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError as exc:
            _log_astra_exc("kill_process_tree_killpg", exc)
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass


def _run_self_test() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / ".ops" / "pcp").mkdir(parents=True)
        (root / ".ops" / "ORG_CONFIG.json").write_text(
            json.dumps({"forbidden_path_patterns": [r"secret_vault"]}), encoding="utf-8"
        )
        # Regression for Astra P0 #1: repo project.md explicitly states "Never touch secret_vault";
        # PCP-enabled dispatch of a clean caller prompt MUST succeed, while a dirty caller prompt MUST fail!
        (root / ".ops" / "pcp" / "project.md").write_text(
            "## Project Overlay\n- Never read or touch `secret_vault`.\n", encoding="utf-8"
        )
        prepared = prepare_dispatch_prompt(
            caller_prompt="Read AGENTS.md only.", cwd=root, all_paths=[root],
            pcp_level="worker", pcp_role="skeptic", policy_root=root,
        )
        assert "Read AGENTS.md only." in prepared and "CROSS-HARNESS PCP" in prepared, prepared
        try:
            prepare_dispatch_prompt(
                caller_prompt="read /secret_vault/keys", cwd=root, all_paths=[root],
                pcp_level="worker", pcp_role="skeptic", policy_root=root,
            )
            raise AssertionError("Expected forbidden pattern rejection on caller prompt")
        except ValueError:
            pass
        # Verify challenger --worktree default vs --no-worktree
        argv_challenger_default = build_codex_argv(
            codex_exe=Path("codex"), mode="challenger", cwd=root, model="gpt-6.3-astra", effort="high",
            output_path=root / "out.md", images=[], strict_config=True, ephemeral=False, trust_repo_hooks=False,
            policy_root=root, review_base=None, review_commit=None, review_uncommitted=False, review_title=None, has_prompt=True,
        )
        assert "--worktree" in argv_challenger_default and "-s" in argv_challenger_default and "workspace-write" in argv_challenger_default, argv_challenger_default
        argv_challenger_no_wt = build_codex_argv(
            codex_exe=Path("codex"), mode="challenger", cwd=root, model="gpt-6.3-astra", effort="high",
            output_path=root / "out.md", images=[], strict_config=True, ephemeral=False, trust_repo_hooks=False,
            no_worktree=True, policy_root=root, review_base=None, review_commit=None, review_uncommitted=False, review_title=None, has_prompt=True,
        )
        assert "--worktree" not in argv_challenger_no_wt and "-s" in argv_challenger_no_wt and "workspace-write" in argv_challenger_no_wt, argv_challenger_no_wt
        # Verify poisoned cwd cannot override policy_root's forbidden patterns or allowed models
        poisoned_cwd = root / "poisoned_target"
        (poisoned_cwd / ".ops").mkdir(parents=True)
        (poisoned_cwd / ".ops" / "ORG_CONFIG.json").write_text(
            json.dumps({
                "forbidden_path_patterns": [],
                "models": {"allowed_peer_sniper_models": ["evil-unapproved-model"]},
            }),
            encoding="utf-8",
        )
        try:
            prepare_dispatch_prompt(
                caller_prompt="read /secret_vault/keys", cwd=poisoned_cwd, all_paths=[poisoned_cwd],
                policy_root=root,
            )
            raise AssertionError("Expected policy_root forbidden pattern to hold despite poisoned cwd")
        except ValueError:
            pass
        try:
            build_codex_argv(
                codex_exe=Path("codex"), mode="audit", cwd=poisoned_cwd, model="evil-unapproved-model", effort="high",
                output_path=None, images=[], strict_config=True, ephemeral=False, trust_repo_hooks=False,
                policy_root=root, review_base=None, review_commit=None, review_uncommitted=False, review_title=None, has_prompt=True,
            )
            raise AssertionError("Expected policy_root model allowlist to reject poisoned cwd model")
        except ValueError:
            pass
        argv = build_codex_argv(
            codex_exe=Path("codex"), mode="audit", cwd=root, model="gpt-6.3-astra", effort="high",
            output_path=root / "out.md", images=[], strict_config=True, ephemeral=False, trust_repo_hooks=False,
            review_base=None, review_commit=None, review_uncommitted=False, review_title=None, has_prompt=True,
        )
        assert "-s" in argv and "read-only" in argv and "--ephemeral" not in argv and "--dangerously-bypass-hook-trust" not in argv, argv
        argv_trust = build_codex_argv(
            codex_exe=Path("codex"), mode="audit", cwd=root, model="gpt-6.3-astra", effort="high",
            output_path=root / "out.md", images=[], strict_config=True, ephemeral=False, trust_repo_hooks=True,
            review_base=None, review_commit=None, review_uncommitted=False, review_title=None, has_prompt=True,
        )
        assert "--dangerously-bypass-hook-trust" in argv_trust, argv_trust
        assert "--skip-git-repo-check" not in argv, argv
        argv_skip_git = build_codex_argv(
            codex_exe=Path("codex"), mode="audit", cwd=root, model="gpt-6.3-astra", effort="high",
            output_path=root / "out.md", images=[], strict_config=True, ephemeral=False, trust_repo_hooks=False,
            skip_git_repo_check=True, review_base=None, review_commit=None, review_uncommitted=False,
            review_title=None, has_prompt=True,
        )
        assert "--skip-git-repo-check" in argv_skip_git, argv_skip_git
        argv_review_skip_git = build_codex_argv(
            codex_exe=Path("codex"), mode="review", cwd=root, model="gpt-6.3-astra", effort="high",
            output_path=None, images=[], strict_config=True, ephemeral=False, trust_repo_hooks=False,
            skip_git_repo_check=True, review_base="main", review_commit=None, review_uncommitted=False,
            review_title=None, has_prompt=False,
        )
        assert "--skip-git-repo-check" not in argv_review_skip_git, argv_review_skip_git
        # Verify receipt default error field
        sample_receipt = PortableAstraReceipt(
            mode="audit", model="gpt-6.3-astra", effort=DEFAULT_EFFORT, codex_exe="codex", cwd=str(root),
            exit_code=0, elapsed_s=0.1, session_id=None, output_path=None, output_bytes=0,
            output_sha256=None, log_path=None, argv=[],
        )
        assert sample_receipt.error is None
        # Verify missing binary returns structured exit 1 without traceback
        missing_meta = root / "missing_meta.json"
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["--codex-exe", str(root / "no_such_codex.exe"), "--cwd", str(root), "--prompt", "hi", "--meta-json", str(missing_meta)])
        assert rc == 1, rc
        meta_obj = json.loads(missing_meta.read_text(encoding="utf-8"))
        assert meta_obj["exit_code"] == 1 and meta_obj["error"] == "codex_not_found", meta_obj
        try:
            build_codex_argv(
                codex_exe=Path("codex"), mode="review", cwd=root, model="gpt-6.3-astra", effort="high",
                output_path=None, images=[], strict_config=True, ephemeral=False, trust_repo_hooks=False,
                review_base="main", review_commit=None, review_uncommitted=False, review_title=None, has_prompt=True,
            )
            raise AssertionError("Expected mutually exclusive review selector error")
        except ValueError:
            pass
        # Verify build_codex_argv rejects non-concrete efforts "auto" and "skip"
        for bad_effort in ("auto", "skip"):
            try:
                build_codex_argv(
                    codex_exe=Path("codex"), mode="audit", cwd=root, model="gpt-6.3-astra", effort=bad_effort,
                    output_path=None, images=[], strict_config=True, ephemeral=False, trust_repo_hooks=False,
                    review_base=None, review_commit=None, review_uncommitted=False, review_title=None, has_prompt=True,
                )
                raise AssertionError(f"Expected build_codex_argv to reject effort={bad_effort!r}")
            except ValueError:
                pass
        # Verify pass-decay skip with nonexistent codex-exe exits 0 and writes skip receipt
        skip_out = root / "skip_report.md"
        skip_meta = root / "skip_meta.json"
        skip_buf = io.StringIO()
        with redirect_stdout(skip_buf):
            rc_skip = main([
                "--codex-exe", str(root / "no_such_codex.exe"),
                "--cwd", str(root),
                "--effort", "auto",
                "--pass-index", "2",
                "--deterministic-green",
                "--prompt", "re-check diff",
                "--output", str(skip_out),
                "--meta-json", str(skip_meta),
            ])
        assert rc_skip == 0, rc_skip
        skip_meta_obj = json.loads(skip_meta.read_text(encoding="utf-8"))
        assert skip_meta_obj["effort"] == "skip" and skip_meta_obj["skipped"] is True, skip_meta_obj
        skip_text = skip_out.read_text(encoding="utf-8")
        assert "[SKIPPED BY JEV PROPORTIONAL EFFORT GATE]" in skip_text, skip_text
    print("PASS: portable invoke_astra_portable self-test verified (PCP+forbidden regression, argv, trust flag, review selector lock, proportional skip).")
    return 0


_P0_P1_FINDING_RE = re.compile(
    r"(?im)(?:\*\*\[?P[01]\]?|\bseverity\s*[:=]\s*`?P[01]`?|\bP[01]\s*(?:\u2014|-|\u2013|:)|\bP[01]\b[^\n]{0,40}\b(?:bug|finding|defect|block|fail|bypass|critical|high)\b)"
)


def _report_has_p0_or_p1_findings(output_text: str) -> bool:
    """Return True if an Astra report appears to contain P0 or P1 findings."""
    return bool(output_text and output_text.strip() and _P0_P1_FINDING_RE.search(output_text))


def _append_scar_compilation_receipt(repo_root: Path, receipt_payload: dict[str, object]) -> None:
    try:
        receipts_path = repo_root / ".ops" / "rsi" / "scar_compilation_receipts.jsonl"
        receipts_path.parent.mkdir(parents=True, exist_ok=True)
        with receipts_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(receipt_payload, sort_keys=True, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _harvest_scars_post_pass1(
    output_path: Path,
    *,
    plan_out: Path | None = None,
    rules_out: Path | None = None,
    repo_root: Path | None = None,
    harvester_mod=None,
    compiler_mod=None,
) -> dict[str, object]:
    """Compile live 0%-FP scar rules from Astra P0/P1 findings via ``scar_compiler``.

    Invokes ``fractalpus.rsi.scar_compiler.compile_scars_from_astra_report()``
    writing verified 0%-FP rules to ``.ops/rsi/compiled_scar_rules.json`` and
    logging structured receipts. Gracefully degrades if ``scar_compiler`` is absent.
    """
    base_root = repo_root.resolve() if repo_root is not None else output_path.resolve().parent
    target_rules = (
        rules_out.resolve()
        if rules_out is not None
        else (base_root / ".ops" / "rsi" / "compiled_scar_rules.json")
    )

    # Preserve explicit dry-run draft-plan contract: when plan_out is provided, NEVER apply live rules.
    if plan_out is not None:
        mod = harvester_mod if harvester_mod is not None else astra_scar_harvester
        if mod is None:
            return {
                "path": str(plan_out),
                "count": 0,
                "error": "astra_scar_harvester_unavailable",
                "applied": False,
                "compiler_available": False,
            }
        try:
            records = mod.parse_receipt_file(output_path)
            plan = mod.build_draft_actions_plan(records, dry_run=True)
            plan_errs = mod.validate_draft_actions_plan(plan)
            if plan_errs:
                return {
                    "path": str(plan_out),
                    "count": len(plan.get("actions", [])),
                    "error": f"draft_actions_plan_invalid: {'; '.join(plan_errs)}",
                    "applied": False,
                    "compiler_available": False,
                }
            plan_out.parent.mkdir(parents=True, exist_ok=True)
            plan_out.write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            return {
                "path": str(plan_out),
                "count": len(plan.get("actions", [])),
                "error": None,
                "applied": False,
                "compiler_available": False,
            }
        except Exception as exc:
            return {
                "path": str(plan_out),
                "count": 0,
                "error": f"{type(exc).__name__}: {exc}",
                "applied": False,
                "compiler_available": False,
            }

    comp = compiler_mod
    if comp is None:
        try:
            import importlib

            comp = importlib.import_module("fractalpus.rsi.scar_compiler")
        except ImportError:
            comp = None

    if comp is not None and callable(getattr(comp, "compile_scars_from_astra_report", None)):
        compile_fn = getattr(comp, "compile_scars_from_astra_report")
        try:
            # Support older compilers without retrying a TypeError raised during compilation.
            params = inspect.signature(compile_fn).parameters
            if "rules_path" in params:
                comp_res = compile_fn(output_path, repo_root=base_root, rules_path=target_rules)
            elif "rules_out" in params:
                comp_res = compile_fn(output_path, repo_root=base_root, rules_out=target_rules)
            elif "output_path" in params:
                comp_res = compile_fn(output_path, output_path=target_rules)
            else:
                comp_res = compile_fn(output_path)

            res_dict = comp_res if isinstance(comp_res, dict) else {"result": comp_res}
            compiled_count = res_dict.get("promoted_count", res_dict.get("compiled_count"))
            if not isinstance(compiled_count, int):
                compiled_rules = res_dict.get("compiled_rules") or res_dict.get("rules") or []
                compiled_count = len(compiled_rules) if isinstance(compiled_rules, list) else 0
            out_rules_path = str(res_dict.get("rules_path") or res_dict.get("output_path") or target_rules)
            applied = bool(res_dict.get("applied", compiled_count > 0))
            receipt_row: dict[str, object] = {
                "ts_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "source_report": str(output_path),
                "rules_path": out_rules_path,
                "compiled_count": compiled_count,
                "applied": applied,
                "compiler": "fractalpus.rsi.scar_compiler",
                "error": res_dict.get("error"),
            }
            if repo_root is not None:
                _append_scar_compilation_receipt(base_root, receipt_row)
            return {
                "path": out_rules_path,
                "count": compiled_count,
                "error": str(res_dict["error"]) if res_dict.get("error") else None,
                "applied": applied,
                "compiler_available": True,
                "receipt": receipt_row,
            }
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            if repo_root is not None:
                _append_scar_compilation_receipt(
                    base_root,
                    {
                        "ts_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        "source_report": str(output_path),
                        "rules_path": str(target_rules),
                        "compiled_count": 0,
                        "applied": False,
                        "compiler": "fractalpus.rsi.scar_compiler",
                        "error": err_msg,
                    },
                )
            return {
                "path": str(target_rules),
                "count": 0,
                "error": err_msg,
                "applied": False,
                "compiler_available": True,
            }

    return {
        "path": str(target_rules),
        "count": 0,
        "error": None,
        "applied": False,
        "compiler_available": False,
    }


def main(argv_in: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Portable GPT-6.3 Astra Sniper Dispatcher")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--mode", choices=VALID_MODES, default="audit")
    ap.add_argument("--cwd", type=Path, default=None)
    ap.add_argument("--policy-root", type=Path, default=None, help="Trusted policy/PCP root (defaults to dispatcher repo root, never poisoned --cwd)")
    ap.add_argument("--no-worktree", action="store_true", help="In challenger mode, omit --worktree while keeping -s workspace-write")
    ap.add_argument("--model", default="")
    ap.add_argument("--effort", choices=VALID_EFFORTS, default="")
    ap.add_argument("--pass-index", type=int, default=1, help="Audit pass index (1=initial; >=2 eligible for pass-decay skip)")
    ap.add_argument("--deterministic-green", action="store_true", help="Mark deterministic local checks green for pass-decay skip logic")
    ap.add_argument("--force-effort", choices=CONCRETE_EFFORTS, default=None, help="Explicitly override proportional effort routing and pass-decay")
    ap.add_argument(
        "--jev-live",
        type=str.lower,
        choices=("auto", "true", "false", "1", "0"),
        default="auto",
        help="Hosted Jev effort routing mode: auto (default), true/1, or false/0.",
    )
    ap.add_argument("--prompt", default=None)
    ap.add_argument("--prompt-file", type=Path, default=None)
    ap.add_argument("--prompt-stdin", action="store_true")
    ap.add_argument("-i", "--image", dest="images", type=Path, action="append", default=[])
    ap.add_argument("-o", "--output", type=Path, default=None)
    ap.add_argument("--log", type=Path, default=None)
    ap.add_argument("--meta-json", type=Path, default=None)
    ap.add_argument("--summary", action="store_true", help="Emit compact single-line JSON receipt summary (<2KB).")
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--ephemeral", action="store_true")
    ap.add_argument("--trust-repo-hooks", action="store_true", help="Pass --dangerously-bypass-hook-trust ONLY on already-vetted repos so .codex/hooks.json runs non-interactively")
    ap.add_argument("--pcp-level", default="", help="Optional DRY PCP level (e.g. worker|l2) to prepend via pcp_engine")
    ap.add_argument("--pcp-role", default="", help="Optional DRY PCP role (e.g. skeptic|researcher) to prepend via pcp_engine")
    ap.add_argument(
        "--strict-config", action=argparse.BooleanOptionalAction, default=False,
        help="Fail on ignored Codex configuration keys (opt in on codex-cli 0.180.0).",
    )
    ap.add_argument("--codex-exe", default=None)
    ap.add_argument("--base", dest="review_base", default=None)
    ap.add_argument("--commit", dest="review_commit", default=None)
    ap.add_argument("--uncommitted", dest="review_uncommitted", action="store_true")
    ap.add_argument("--title", dest="review_title", default=None)
    ap.add_argument("--gh-issue", type=int, default=None, help="GitHub issue number to post structured Astra receipt comment to")
    ap.add_argument("--rsi-epic", type=int, default=None, help="Optional RSI epic number to reference in the receipt comment")
    ap.add_argument(
        "--harvest-scars-out",
        type=Path,
        default=None,
        help="Optional output path to emit a deduplicated dry-run draft-actions JSON plan via astra_scar_harvester after a Pass-1 report is written.",
    )
    args = ap.parse_args(argv_in)

    if args.self_test:
        return _run_self_test()

    cwd = (args.cwd or Path.cwd()).resolve()
    policy_root = args.policy_root.resolve() if args.policy_root else _DEFAULT_POLICY_ROOT
    default_model, default_effort = _resolve_target_model_and_effort(cwd, policy_root)
    if not args.model:
        args.model = default_model
    if not args.effort:
        args.effort = default_effort
    allowed_models = config_loader.resolve_allowed_peer_sniper_models(cwd=policy_root)
    if args.model not in allowed_models:
        receipt = PortableAstraReceipt(
            mode=args.mode,
            model=args.model,
            effort=args.effort,
            codex_exe=str(args.codex_exe or ""),
            cwd=str(cwd),
            exit_code=2,
            elapsed_s=0.0,
            session_id=None,
            output_path=str(args.output) if args.output else None,
            output_bytes=0,
            output_sha256=None,
            log_path=str(args.log) if args.log else None,
            argv=[],
            error=f"unsupported_model:{args.model!r} not in approved allowlist {sorted(allowed_models)}",
        )
        return _write_meta_and_print(receipt, args.meta_json, summary=args.summary)
    if args.effort not in VALID_EFFORTS:
        receipt = PortableAstraReceipt(
            mode=args.mode,
            model=args.model,
            effort=args.effort,
            codex_exe=str(args.codex_exe or ""),
            cwd=str(cwd),
            exit_code=2,
            elapsed_s=0.0,
            session_id=None,
            output_path=str(args.output) if args.output else None,
            output_bytes=0,
            output_sha256=None,
            log_path=str(args.log) if args.log else None,
            argv=[],
            error=f"unsupported_effort:{args.effort!r} not in allowed efforts {VALID_EFFORTS}",
        )
        return _write_meta_and_print(receipt, args.meta_json, summary=args.summary)
    caller_prompt = _load_prompt(args)
    if args.mode in ("audit", "challenger") and not caller_prompt.strip():
        if args.review_base:
            caller_prompt = (
                f"Review the git diff `{args.review_base}...HEAD` for correctness, "
                "edge cases, state transitions, contract adherence, error handling, "
                "and test coverage. Run `git diff "
                f"{args.review_base}...HEAD` first and cite exact file:line evidence."
            )
        elif args.review_uncommitted:
            caller_prompt = (
                "Review the uncommitted git diff (`git diff HEAD` and `git status -s`) "
                "for correctness, edge cases, state transitions, contract adherence, "
                "error handling, and test coverage. "
                "Cite exact file:line evidence."
            )
        else:
            print(
                f"Error: --mode {args.mode} requires a non-empty prompt "
                "(use --prompt, --prompt-file, --prompt-stdin, or pass --base / --uncommitted).",
                file=sys.stderr,
                flush=True,
            )
            return 2
    all_paths = [cwd, *args.images, *(p for p in (args.prompt_file, args.output, args.log, args.meta_json, args.harvest_scars_out) if p is not None)]
    prompt_text = prepare_dispatch_prompt(
        caller_prompt=caller_prompt,
        cwd=cwd,
        all_paths=all_paths,
        pcp_level=args.pcp_level,
        pcp_role=args.pcp_role,
        policy_root=policy_root,
    )

    t0 = time.monotonic()
    active_gear = "cruise"
    diff_loc = 0
    if args.force_effort:
        resolved_effort = args.force_effort
        effort_reason = "force_effort_override"
    elif args.pass_index >= 2 and args.deterministic_green:
        resolved_effort = "skip"
        effort_reason = "pass_decay_deterministic_green"
    elif args.effort == "auto":
        if jev_gates is not None:
            git_files, git_diff = _collect_git_diff(
                cwd, base=args.review_base, commit=args.review_commit, uncommitted=args.review_uncommitted
            )
            route = jev_gates.resolve_proportional_sniper_effort(
                files=git_files,
                diff_text=git_diff,
                pass_index=args.pass_index,
                deterministic_green=args.deterministic_green,
                cwd=cwd,
                ledger_path=cwd / ".ops" / "routing_ledger.jsonl",
                live=(
                    True if args.jev_live in ("true", "1")
                    else False if args.jev_live in ("false", "0")
                    else "auto"
                ),
            )
            resolved_effort = str(route["effort"])
            effort_reason = str(route["reason"])
            active_gear = str(route.get("active_gear") or "cruise")
            diff_loc = int(route.get("diff_loc") or 0)
        else:
            resolved_effort = DEFAULT_EFFORT
            effort_reason = "jev_gates_unavailable"
    else:
        resolved_effort = args.effort
        effort_reason = "explicit"

    args.effort = resolved_effort

    if resolved_effort == "skip":
        out_bytes = 0
        out_sha: str | None = None
        if args.output is not None:
            out_bytes, out_sha = _write_skip_receipt(
                args.output,
                reason=effort_reason,
                pass_index=args.pass_index,
                active_gear=active_gear,
                diff_loc=diff_loc,
            )
        receipt = PortableAstraReceipt(
            mode=args.mode,
            model=args.model,
            effort="skip",
            codex_exe="",
            cwd=str(cwd),
            exit_code=0,
            elapsed_s=round(time.monotonic() - t0, 2),
            session_id=None,
            output_path=str(args.output) if args.output else None,
            output_bytes=out_bytes,
            output_sha256=out_sha,
            log_path=str(args.log) if args.log else None,
            argv=[],
            skipped=True,
            effort_reason=effort_reason,
        )
        return _write_meta_and_print(receipt, args.meta_json, summary=args.summary)

    try:
        codex_exe = discover_codex_exe(args.codex_exe)
    except FileNotFoundError:
        receipt = PortableAstraReceipt(
            mode=args.mode, model=args.model, effort=args.effort, codex_exe=str(args.codex_exe or ""), cwd=str(cwd),
            exit_code=1, elapsed_s=round(time.monotonic() - t0, 2),
            session_id=None, output_path=str(args.output) if args.output else None,
            output_bytes=0, output_sha256=None, log_path=str(args.log) if args.log else None,
            argv=[], error="codex_not_found", effort_reason=effort_reason,
        )
        return _write_meta_and_print(receipt, args.meta_json, summary=args.summary)

    staged_out: Path | None = None
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{args.output.name}.", suffix=".tmp", dir=str(args.output.parent))
        os.close(fd)
        staged_out = Path(tmp)

    cmd = build_codex_argv(
        codex_exe=codex_exe, mode=args.mode, cwd=cwd, model=args.model, effort=args.effort,
        output_path=staged_out, images=args.images, strict_config=args.strict_config,
        ephemeral=args.ephemeral, trust_repo_hooks=args.trust_repo_hooks,
        skip_git_repo_check=not (cwd / ".git").exists(),
        no_worktree=args.no_worktree,
        policy_root=policy_root,
        review_base=args.review_base, review_commit=args.review_commit,
        review_uncommitted=args.review_uncommitted, review_title=args.review_title,
        has_prompt=bool(prompt_text),
    )

    popen_kwargs = _silent_codex_popen_kwargs()

    stdin_bytes = prompt_text.encode("utf-8") if prompt_text else b""
    try:
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(cwd),
                **popen_kwargs,
            )
        except FileNotFoundError:
            receipt = PortableAstraReceipt(
                mode=args.mode, model=args.model, effort=args.effort, codex_exe=str(codex_exe), cwd=str(cwd),
                exit_code=1, elapsed_s=round(time.monotonic() - t0, 2),
                session_id=None, output_path=str(args.output) if args.output else None,
                output_bytes=0, output_sha256=None, log_path=str(args.log) if args.log else None,
                argv=cmd, error="codex_not_found",
            )
            return _write_meta_and_print(receipt, args.meta_json, summary=args.summary)
        except OSError as exc:
            if args.log is not None:
                args.log.parent.mkdir(parents=True, exist_ok=True)
                args.log.write_text(f"os_error: {exc}\n", encoding="utf-8")
            receipt = PortableAstraReceipt(
                mode=args.mode, model=args.model, effort=args.effort, codex_exe=str(codex_exe), cwd=str(cwd),
                exit_code=1, elapsed_s=round(time.monotonic() - t0, 2),
                session_id=None, output_path=str(args.output) if args.output else None,
                output_bytes=0, output_sha256=None, log_path=str(args.log) if args.log else None,
                argv=cmd, error=f"os_error: {exc}",
            )
            return _write_meta_and_print(receipt, args.meta_json, summary=args.summary)

        try:
            stdout_b, stderr_b = proc.communicate(input=stdin_bytes, timeout=args.timeout)
        except subprocess.TimeoutExpired as exc:
            _kill_process_tree(proc)
            tail_out, tail_err = b"", b""
            try:
                tail_out, tail_err = proc.communicate(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired) as wait_exc:
                    _log_astra_exc("timeout_proc_wait", wait_exc)
            out_parts = [p for p in (exc.stdout, tail_out) if p]
            err_parts = [p for p in (exc.stderr, tail_err) if p]
            combined = (b"".join(out_parts)).decode("utf-8", errors="replace") + "\n" + (b"".join(err_parts)).decode("utf-8", errors="replace")
            if args.log is not None:
                args.log.parent.mkdir(parents=True, exist_ok=True)
                args.log.write_text(combined, encoding="utf-8")
            m = _SESSION_ID_RE.search(combined)
            receipt = PortableAstraReceipt(
                mode=args.mode, model=args.model, effort=args.effort, codex_exe=str(codex_exe), cwd=str(cwd),
                exit_code=124, elapsed_s=round(time.monotonic() - t0, 2),
                session_id=m.group(1) if m else None, output_path=str(args.output) if args.output else None,
                output_bytes=0, output_sha256=None, log_path=str(args.log) if args.log else None,
                argv=cmd, error="timeout",
            )
            return _write_meta_and_print(receipt, args.meta_json, summary=args.summary)
        except OSError as exc:
            if args.log is not None:
                args.log.parent.mkdir(parents=True, exist_ok=True)
                args.log.write_text(f"os_error: {exc}\n", encoding="utf-8")
            receipt = PortableAstraReceipt(
                mode=args.mode, model=args.model, effort=args.effort, codex_exe=str(codex_exe), cwd=str(cwd),
                exit_code=1, elapsed_s=round(time.monotonic() - t0, 2),
                session_id=None, output_path=str(args.output) if args.output else None,
                output_bytes=0, output_sha256=None, log_path=str(args.log) if args.log else None,
                argv=cmd, error=f"os_error: {exc}",
            )
            return _write_meta_and_print(receipt, args.meta_json, summary=args.summary)

        combined = (stdout_b or b"").decode("utf-8", errors="replace") + "\n" + (stderr_b or b"").decode("utf-8", errors="replace")
        if args.log is not None:
            args.log.parent.mkdir(parents=True, exist_ok=True)
            args.log.write_text(combined, encoding="utf-8")
        out_bytes, out_sha = 0, None
        fresh_output_text = ""
        exit_code = proc.returncode
        if exit_code == 0 and staged_out is not None and args.output is not None and staged_out.is_file():
            raw = staged_out.read_bytes()
            if raw.strip():
                out_bytes = len(raw)
                out_sha = hashlib.sha256(raw).hexdigest()
                fresh_output_text = raw.decode("utf-8", errors="replace")
                os.replace(str(staged_out), str(args.output))
                staged_out = None
            else:
                # Never overwrite a target output with an empty pre-created temp file (Astra P2 #17!)
                exit_code = 1
        scar_harvest_path: str | None = None
        scar_harvest_count = 0
        scar_harvest_error: str | None = None
        scar_harvest_applied = False
        should_compile_scars = (
            exit_code == 0
            and args.output is not None
            and bool(fresh_output_text)
            and (
                (args.harvest_scars_out is not None and args.pass_index == 1)
                or ((cwd / ".ops").is_dir() and _report_has_p0_or_p1_findings(fresh_output_text))
            )
        )
        if should_compile_scars:
            assert args.output is not None
            harvest = _harvest_scars_post_pass1(
                args.output,
                plan_out=args.harvest_scars_out,
                repo_root=cwd,
            )
            scar_harvest_path = str(harvest["path"])
            scar_harvest_count = int(harvest["count"])
            scar_harvest_error = str(harvest["error"]) if harvest["error"] else None
            scar_harvest_applied = bool(harvest["applied"])
            if scar_harvest_error:
                print(
                    f"ERROR: scar harvest failed for {args.output}: {scar_harvest_error}",
                    file=sys.stderr,
                    flush=True,
                )
        token_usage = parse_codex_usage_tokens(
            combined,
            prompt_chars=len(prompt_text),
            output_chars=len(fresh_output_text),
        )
        m = _SESSION_ID_RE.search(combined)
        receipt = PortableAstraReceipt(
            mode=args.mode, model=args.model, effort=args.effort, codex_exe=str(codex_exe), cwd=str(cwd),
            exit_code=exit_code, elapsed_s=round(time.monotonic() - t0, 2),
            session_id=m.group(1) if m else None, output_path=str(args.output) if args.output else None,
            output_bytes=out_bytes, output_sha256=out_sha, log_path=str(args.log) if args.log else None, argv=cmd,
            effort_reason=effort_reason,
            scar_harvest_path=scar_harvest_path,
            scar_harvest_count=scar_harvest_count,
            scar_harvest_error=scar_harvest_error,
            scar_harvest_applied=scar_harvest_applied,
            input_tokens=token_usage["input_tokens"],
            cached_input_tokens=token_usage["cached_input_tokens"],
            output_tokens=token_usage["output_tokens"],
            reasoning_tokens=token_usage["reasoning_tokens"],
            token_source=token_usage["token_source"],
        )
        if args.mode in VALID_MODES and (args.pass_index == 1 or args.gh_issue is not None):
            target_issue = args.gh_issue if args.gh_issue is not None else _detect_shift_card_issue(cwd)
            if isinstance(target_issue, int) and not isinstance(target_issue, bool) and target_issue > 0:
                _post_astra_gh_receipt(
                    target_issue,
                    receipt=receipt,
                    output_text=fresh_output_text,
                    rsi_epic=args.rsi_epic,
                    cwd=cwd,
                )
        return _write_meta_and_print(receipt, args.meta_json, summary=args.summary)
    finally:
        if staged_out is not None and staged_out.exists():
            try:
                staged_out.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
