"""Zero-to-First-Swarm onboarding wizard (pure Python 3.10+ stdlib).

Guides a user (or CI/headless runner via ``non_interactive=True``) from a fresh
or existing repository to a swarm-ready Fractalpus setup in under 60 seconds:
- Detects GitHub ``OWNER/REPO`` binding from ``origin`` (or accepts override).
- Checks API key environment variable presence without ever reading secret files
  or echoing any secret value, prefix, suffix, or length.
- Builds ``.ops/fractalpus.json`` via ``build_starter_config`` + autonomy
  profile presets via ``resolve_autonomy_selection`` / ``apply_autonomy_selection``.
- Discovers installed subsystems via ``discover_organs`` and
  ``evaluate_session_start_consent`` without touching the user's real config
  when an explicit ``user_config_path`` is supplied.
- Writes ``.ops/.gitignore`` (only if missing), updates/creates ``AGENTS.md``
  with a single idempotent managed block (preserving all user content), and
  generates ``.ops/LIVING_ARCHITECTURE.md`` via ``write_living_architecture_map``.
- Optionally runs Fractalpus doctor checks to verify repository readiness.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.commands.init_autonomy_picker import (
    AUTONOMY_PROFILES,
    apply_autonomy_selection,
    resolve_autonomy_selection,
)
from fractalpus.onboarding.consent_discovery import (
    default_user_config_path,
    discover_organs,
    evaluate_session_start_consent,
    record_consent_decisions,
)
from fractalpus.onboarding.living_arch_map import (
    DEFAULT_ARCH_MAP_REL,
    write_living_architecture_map,
)
from fractalpus.onboarding.starter_config import (
    build_starter_config,
    sanitize_github_repo_slug,
)
from fractalpus.onboarding.studio_profile_bootstrap import bootstrap_studio_profile
from fractalpus.onboarding_cells.profile_activation import has_explicit_user_opt_out
from fractalpus.stack_profiler.detector import profile_repo

API_KEY_ENV_VARS: tuple[str, ...] = (
    "OPENROUTER_API_KEY",
    "JEV_API_KEY",
    "GEMINI_API_KEY",
)

_MANAGED_START = "<!-- FRACTALPUS:MANAGED:START -->"
_MANAGED_END = "<!-- FRACTALPUS:MANAGED:END -->"
_MANAGED_BLOCK_RE = re.compile(
    re.escape(_MANAGED_START) + r".*?" + re.escape(_MANAGED_END),
    re.DOTALL,
)

_DEFAULT_OPS_GITIGNORE = """# Runtime captures, secrets, and ephemeral local state
*.key
.env
.env.*
secrets.json
captures/
*.gh-capture.*
*.log
*.lock
*.tmp
"""

_PROFILE_ORDER: tuple[str, ...] = tuple(AUTONOMY_PROFILES.keys())


@dataclass(frozen=True)
class QuickstartResult:
    """Structured result returned by ``run_zero_to_swarm_wizard``."""

    ok: bool
    repo_root: str
    profile: str
    github_repo: str
    non_interactive: bool
    elapsed_ms: float
    written_files: tuple[str, ...]
    api_keys: dict[str, dict[str, Any]]
    activated_organs: tuple[str, ...]
    arch_map_path: str
    arch_fingerprint: str
    doctor_ok: bool | None
    doctor_summary: str
    first_swarm_hint: str
    warnings: tuple[str, ...]
    studio_profile: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "repo_root": self.repo_root,
            "profile": self.profile,
            "github_repo": self.github_repo,
            "non_interactive": self.non_interactive,
            "elapsed_ms": self.elapsed_ms,
            "written_files": list(self.written_files),
            "api_keys": {k: dict(v) for k, v in self.api_keys.items()},
            "activated_organs": list(self.activated_organs),
            "arch_map_path": self.arch_map_path,
            "arch_fingerprint": self.arch_fingerprint,
            "doctor_ok": self.doctor_ok,
            "doctor_summary": self.doctor_summary,
            "first_swarm_hint": self.first_swarm_hint,
            "warnings": list(self.warnings),
        }
        if self.studio_profile is not None:
            payload["studio_profile"] = dict(self.studio_profile)
        return payload


def _parse_github_slug(raw: str) -> str:
    """Extract a validated ``OWNER/REPO`` slug from a GitHub URL or slug string."""
    return sanitize_github_repo_slug(raw)


def detect_github_repo(repo_root: Path | str, *, override: str | None = None) -> str:
    """Detect ``OWNER/REPO`` for ``repo_root`` via override or git remote ``origin``."""
    if override is not None and override.strip():
        return _parse_github_slug(override)

    root = Path(repo_root).expanduser()
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""

    if proc.returncode != 0:
        return ""
    url = (proc.stdout or "").strip()
    if not url:
        return ""
    return _parse_github_slug(url)


def check_api_key_presence(
    env: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Report presence/missing status for ``API_KEY_ENV_VARS`` without leaking values."""
    eff_env: Mapping[str, str] = os.environ if env is None else env
    result: dict[str, dict[str, Any]] = {}
    for name in API_KEY_ENV_VARS:
        raw = eff_env.get(name)
        is_present = isinstance(raw, str) and bool(raw.strip())
        result[name] = {
            "present": is_present,
            "status": "present" if is_present else "missing",
        }
    return result


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    rendered = json.dumps(dict(payload), indent=2) + "\n"
    _atomic_write_text(path, rendered)


def _prompt_with_default(
    label: str,
    default: str,
    *,
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], Any],
) -> str:
    prompt = f"{label} [{default}]: " if default else f"{label}: "
    try:
        answer = input_fn(prompt)
    except (EOFError, KeyboardInterrupt):
        output_fn("")
        return default
    cleaned = str(answer or "").strip()
    return cleaned if cleaned else default


def _parse_profile_choice(raw: str, default: str) -> str:
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        return default
    if cleaned in AUTONOMY_PROFILES:
        return cleaned
    if cleaned.isdigit():
        idx = int(cleaned) - 1
        if 0 <= idx < len(_PROFILE_ORDER):
            return _PROFILE_ORDER[idx]
    return default


def _build_managed_agents_block(
    *,
    org_name: str,
    profile: str,
    github_repo: str,
    models: Mapping[str, Any],
) -> str:
    tier_lines: list[str] = []
    for tier in ("l0", "l1", "l2", "l3", "worker"):
        val = models.get(tier)
        if val:
            tier_lines.append(f"- **{tier.upper()}:** `{val}`")
    if not tier_lines:
        tier_lines.append("- *(configured in `.ops/fractalpus.json`)*")

    clean_gh = sanitize_github_repo_slug(github_repo)
    gh_line = f"`{clean_gh}`" if clean_gh else "*(not bound yet)*"
    body_lines = [
        _MANAGED_START,
        f"> **Org OS:** `{org_name}` powered by **Fractalpus** (profile: `{profile}`)",
        "> **Config:** `.ops/fractalpus.json` · **Architecture Map:** `.ops/LIVING_ARCHITECTURE.md`",
        f"> **GitHub Board:** {gh_line}",
        "",
        "### Model Tiers (from `.ops/fractalpus.json`)",
        *tier_lines,
        "",
        "### Core Operating Principles",
        "- Keep parallel workers on strictly disjoint files.",
        "- Verify claims with real commands and receipts.",
        "- Never commit API keys, tokens, `.env` files, or private local captures.",
        "- Keep `.ops/LIVING_ARCHITECTURE.md` fresh with `fractalpus arch-map --check`.",
        _MANAGED_END,
    ]
    return "\n".join(body_lines)


def _upsert_agents_md(
    agents_path: Path,
    *,
    org_name: str,
    profile: str,
    github_repo: str,
    models: Mapping[str, Any],
) -> None:
    block = _build_managed_agents_block(
        org_name=org_name,
        profile=profile,
        github_repo=github_repo,
        models=models,
    )
    if agents_path.is_file():
        existing = agents_path.read_text(encoding="utf-8")
        if _MANAGED_BLOCK_RE.search(existing):
            updated = _MANAGED_BLOCK_RE.sub(block, existing, count=1)
        else:
            sep = "" if not existing or existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n")
            updated = f"{existing}{sep}{block}\n"
    else:
        updated = f"# {org_name} — Agent Instructions\n\n{block}\n"
    _atomic_write_text(agents_path, updated)


def _is_path_inside(child: Path, parent: Path) -> bool:
    try:
        child.expanduser().resolve().relative_to(parent.expanduser().resolve())
        return True
    except ValueError:
        return False


def _run_optional_doctor(repo_root: Path) -> tuple[bool | None, str, list[str]]:
    warnings: list[str] = []
    try:
        from fractalpus.commands.cli_cells._install_helpers import (
            _default_plugins_parent_dir,
        )
        from fractalpus.commands.cli_cells.doctor_checks_cell import _run_doctor_checks

        plugins_dir = _default_plugins_parent_dir()
    except (ImportError, OSError, AttributeError):
        try:
            from fractalpus.commands.cli_cells.doctor_checks_cell import (
                _run_doctor_checks,
            )

            plugins_dir = Path.home() / ".gemini" / "config" / "plugins"
        except (ImportError, OSError, AttributeError) as exc:
            warnings.append(f"doctor checks unavailable: {exc}")
            return None, f"skipped ({exc})", warnings

    try:
        report = _run_doctor_checks(repo_dir=repo_root, plugins_dir=plugins_dir)
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        warnings.append(f"doctor check failed: {exc}")
        return False, f"error: {exc}", warnings

    checks = report.get("checks") or []
    passed = sum(1 for c in checks if isinstance(c, dict) and c.get("status") == "PASS")
    warned = sum(1 for c in checks if isinstance(c, dict) and c.get("status") == "WARN")
    failed_items = [
        str(c.get("name") or "unknown")
        for c in checks
        if isinstance(c, dict) and c.get("status") == "FAIL"
    ]
    doctor_ok = bool(report.get("ok", not failed_items))
    summary = f"{passed} pass, {warned} warn, {len(failed_items)} fail"
    if failed_items:
        summary += f" (failed: {', '.join(failed_items)})"
    return doctor_ok, summary, warnings


def _build_first_swarm_hint(repo_root: Path, profile: str) -> str:
    return (
        f'fractalpus arch-map --check --repo-root "{repo_root}" '
        f"&& fractalpus doctor --repo \"{repo_root}\" "
        f"(profile={profile} ready for your first swarm)"
    )


def format_quickstart_summary(result: QuickstartResult, *, verbose: bool = False) -> str:
    """Format a concise plain-English summary of ``QuickstartResult``."""
    status_label = "READY" if result.ok else "NEEDS ATTENTION"
    header = (
        f"Fractalpus Quickstart - {status_label} ({result.elapsed_ms:.1f} ms)"
        if verbose
        else f"Fractalpus Quickstart - {status_label}"
    )
    lines = [
        header,
        f"  Repository : {result.repo_root}",
        f"  Profile    : {result.profile}",
        f"  GitHub repo: {sanitize_github_repo_slug(result.github_repo) or '(not bound)'}",
    ]
    if verbose:
        lines.append(
            f"  Mode       : {'non-interactive' if result.non_interactive else 'interactive'}"
        )

    if verbose:
        key_parts = [f"{k}={v.get('status', 'missing')}" for k, v in result.api_keys.items()]
        lines.append(f"  API keys   : {', '.join(key_parts)}")
    else:
        key_parts = [
            f"{k}: {'set' if v.get('present') else 'not set'}"
            for k, v in result.api_keys.items()
        ]
        lines.append(f"  API keys   : {', '.join(key_parts)}")

    if verbose:
        organs_txt = (
            ", ".join(result.activated_organs) if result.activated_organs else "none configured yet"
        )
        lines.append(f"  Subsystems : {organs_txt}")
    else:
        count = len(result.activated_organs)
        if count == 0:
            lines.append("  Features   : none enabled yet")
        else:
            lines.append(f"  Features   : {count} enabled")

    if result.arch_map_path:
        if verbose:
            fp_short = result.arch_fingerprint[:12] if result.arch_fingerprint else "n/a"
            lines.append(f"  Arch map   : {result.arch_map_path} (fingerprint: {fp_short})")
        else:
            lines.append(f"  Arch map   : {result.arch_map_path}")

    if result.doctor_ok is not None:
        doc_label = "OK" if result.doctor_ok else "FAIL"
        lines.append(f"  Doctor     : {doc_label} ({result.doctor_summary})")
    elif result.doctor_summary:
        lines.append(f"  Doctor     : {result.doctor_summary}")

    if result.written_files:
        lines.append(f"  Files      : {', '.join(result.written_files)}")

    if result.warnings:
        lines.append("  Warnings:")
        for warn in result.warnings:
            lines.append(f"    - {warn}")

    lines.append(f"  Next step  : {result.first_swarm_hint}")
    return "\n".join(lines)


def _load_existing_repo_config(cfg_path: Path) -> dict[str, Any]:
    """Load an existing ``.ops/fractalpus.json`` dict, returning ``{}`` if absent or invalid."""
    if not cfg_path.is_file():
        return {}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def run_zero_to_swarm_wizard(
    repo_root: Path | str,
    *,
    non_interactive: bool = False,
    profile: str = "balanced",
    github_repo: str | None = None,
    user_config_path: Path | str | None = None,
    skip_doctor: bool = False,
    input_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], Any] | None = None,
    env: Mapping[str, str] | None = None,
    org_name: str | None = None,
    reset_config: bool = False,
    verbose: bool = False,
) -> QuickstartResult:
    """Run the <60s Zero-to-First-Swarm onboarding wizard on ``repo_root``."""
    t0 = time.perf_counter()
    root = Path(repo_root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    eff_env: Mapping[str, str] = os.environ if env is None else env
    eff_user_cfg = (
        Path(user_config_path).expanduser()
        if user_config_path is not None
        else default_user_config_path()
    )
    ask = input_fn or input
    emit = output_fn or print
    warnings: list[str] = []

    detected_github = detect_github_repo(root, override=github_repo)
    chosen_profile = str(profile or "balanced").strip().lower()
    if chosen_profile not in AUTONOMY_PROFILES:
        chosen_profile = "balanced"
    resolved_github = detected_github

    if not non_interactive:
        emit("Welcome to Fractalpus! Let's get your repository swarm-ready in under 60 seconds.")
        emit("\nChoose an autonomy profile:")
        for idx, name in enumerate(_PROFILE_ORDER, start=1):
            marker = " (default)" if name == chosen_profile else ""
            emit(f"  {idx}. {name}{marker} — {AUTONOMY_PROFILES[name]['description']}")
        raw_profile = _prompt_with_default(
            "Autonomy profile (1-4 or name)",
            chosen_profile,
            input_fn=ask,
            output_fn=emit,
        )
        chosen_profile = _parse_profile_choice(raw_profile, chosen_profile)

        raw_gh = _prompt_with_default(
            "GitHub repo binding (OWNER/REPO, leave blank for local-only)",
            detected_github,
            input_fn=ask,
            output_fn=emit,
        )
        gh_lower = raw_gh.strip().lower()
        if gh_lower in {"y", "yes"}:
            resolved_github = detected_github
        elif gh_lower in {"n", "no"}:
            resolved_github = ""
        else:
            resolved_github = _parse_github_slug(raw_gh) if raw_gh else ""

    resolved_org = str(org_name or root.name or "Fractalpus").strip() or "Fractalpus"
    api_keys = check_api_key_presence(env=eff_env)

    # 1. Load existing config (unless reset_config=True), merge starter defaults, and apply profile.
    cfg_path = root / ".ops" / "fractalpus.json"
    existing_cfg = {} if reset_config else _load_existing_repo_config(cfg_path)
    starter = build_starter_config(
        org_name=resolved_org,
        github_repo=resolved_github,
        enforce_issue_binding=bool(resolved_github),
    )
    if existing_cfg:
        cfg: dict[str, Any] = dict(existing_cfg)
        cfg.setdefault("schema_version", starter["schema_version"])
        if org_name is not None and str(org_name).strip():
            cfg["org_name"] = resolved_org
        else:
            cfg.setdefault("org_name", starter["org_name"])
        for sec_key in ("models", "topology"):
            merged_sec = dict(starter[sec_key])
            existing_sec = existing_cfg.get(sec_key)
            if isinstance(existing_sec, Mapping):
                merged_sec.update(existing_sec)
            cfg[sec_key] = merged_sec
        existing_gh = existing_cfg.get("github")
        github_sec = dict(existing_gh) if isinstance(existing_gh, Mapping) else {}
        if resolved_github:
            github_sec["repo"] = resolved_github
            github_sec["enforce_issue_binding"] = True
        else:
            github_sec["repo"] = sanitize_github_repo_slug(str(github_sec.get("repo") or ""))
            github_sec.setdefault("enforce_issue_binding", bool(github_sec["repo"]))
        cfg["github"] = github_sec
    else:
        cfg = starter

    selection = resolve_autonomy_selection(chosen_profile)
    cfg = apply_autonomy_selection(cfg, selection, user_config_path=eff_user_cfg)

    if existing_cfg:
        for opt_key in ("user_opt_outs", "consent_opt_outs"):
            if opt_key in existing_cfg:
                cfg[opt_key] = existing_cfg[opt_key]
        for cap in ("native_hooks", "auto_upgrade", "autopilot", "release_train", "ghost_hands"):
            if has_explicit_user_opt_out(cfg, cap, user_config_path=eff_user_cfg):
                cap_sec = cfg.get(cap)
                updated_cap = dict(cap_sec) if isinstance(cap_sec, Mapping) else {}
                updated_cap["enabled"] = False
                cfg[cap] = updated_cap
        if has_explicit_user_opt_out(cfg, "adhoc_interceptor", user_config_path=eff_user_cfg):
            existing_adhoc = existing_cfg.get("adhoc_interceptor")
            preserved_adhoc = (
                dict(existing_adhoc)
                if isinstance(existing_adhoc, Mapping)
                else {"mode": "off"}
            )
            cfg["adhoc_interceptor"] = preserved_adhoc
            ss_sec = cfg.get("smartscripts")
            updated_ss = dict(ss_sec) if isinstance(ss_sec, Mapping) else {}
            updated_ss["adhoc_interceptor"] = dict(preserved_adhoc)
            cfg["smartscripts"] = updated_ss

    # 2. Discover installed subsystems & consent state without touching global config when overridden.
    activated_organs: list[str] = []
    try:
        statuses = discover_organs(root, user_config_path=eff_user_cfg, env=eff_env)
        for status in statuses:
            if status.configured or status.consent_state == "granted":
                activated_organs.append(status.organ_id)
        # Keep SessionStart consent evaluation warm & verify zero-crash behavior.
        evaluate_session_start_consent(root, user_config_path=eff_user_cfg, env=eff_env)
        # Record zero new unconsented decisions; pass repo_root guard only when outside repo.
        if user_config_path is None or not _is_path_inside(eff_user_cfg, root):
            record_consent_decisions(
                {},
                user_config_path=eff_user_cfg,
                repo_root=root,
            )
    except (OSError, ValueError, RuntimeError, TypeError, TimeoutError) as exc:
        warnings.append(f"organ discovery warning: {exc}")

    # 2b. Profile repository stacks and merge detected test/lint/build commands into config.
    try:
        stack_report = profile_repo(root, emit_ledger=False)
        stack_overlay = stack_report.to_init_overlay()
        cfg["stack_profile"] = stack_overlay["stack_profile"]
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        warnings.append(f"stack profiling warning: {exc}")

    # 3. Write .ops/fractalpus.json, .ops/.gitignore (if missing), AGENTS.md, and living architecture map.
    written_files: list[str] = []
    ops_dir = root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    _atomic_write_json(cfg_path, cfg)
    written_files.append(".ops/fractalpus.json")

    ops_gitignore = ops_dir / ".gitignore"
    if not ops_gitignore.is_file():
        _atomic_write_text(ops_gitignore, _DEFAULT_OPS_GITIGNORE)
        written_files.append(".ops/.gitignore")

    agents_path = root / "AGENTS.md"
    models_map = cfg.get("models") if isinstance(cfg.get("models"), Mapping) else {}
    _upsert_agents_md(
        agents_path,
        org_name=resolved_org,
        profile=selection.profile,
        github_repo=resolved_github,
        models=models_map,
    )
    written_files.append("AGENTS.md")

    arch_map_path = DEFAULT_ARCH_MAP_REL
    arch_fingerprint = ""
    try:
        arch_result = write_living_architecture_map(root)
        arch_map_path = str(getattr(arch_result, "output_path", DEFAULT_ARCH_MAP_REL))
        arch_fingerprint = str(getattr(arch_result, "fingerprint", ""))
        written_files.append(DEFAULT_ARCH_MAP_REL)
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        warnings.append(f"living architecture map generation failed: {exc}")

    # 4. Studio profile readiness check (Canon Law 1 + Tier B + Bucket-A hygiene).
    studio_receipt_dict: dict[str, Any] | None = None
    try:
        studio_receipt = bootstrap_studio_profile(
            root,
            profile_name=selection.profile,
            write_profile=False,
        )
        studio_receipt_dict = studio_receipt.to_dict()
        warnings.extend(studio_receipt.warnings)
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        warnings.append(f"studio profile bootstrap warning: {exc}")

    # 5. Optional doctor verification.
    doctor_ok: bool | None
    doctor_summary: str
    if skip_doctor:
        doctor_ok = None
        doctor_summary = "skipped"
    else:
        doctor_ok, doctor_summary, doc_warnings = _run_optional_doctor(root)
        warnings.extend(doc_warnings)

    ok = True if skip_doctor else (doctor_ok is not False)
    first_swarm_hint = _build_first_swarm_hint(root, selection.profile)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    result = QuickstartResult(
        ok=ok,
        repo_root=str(root),
        profile=selection.profile,
        github_repo=resolved_github,
        non_interactive=bool(non_interactive),
        elapsed_ms=elapsed_ms,
        written_files=tuple(written_files),
        api_keys=api_keys,
        activated_organs=tuple(activated_organs),
        arch_map_path=arch_map_path,
        arch_fingerprint=arch_fingerprint,
        doctor_ok=doctor_ok,
        doctor_summary=doctor_summary,
        first_swarm_hint=first_swarm_hint,
        warnings=tuple(warnings),
        studio_profile=studio_receipt_dict,
    )

    if not non_interactive:
        emit("")
        emit(format_quickstart_summary(result, verbose=verbose))

    return result


__all__ = [
    "API_KEY_ENV_VARS",
    "QuickstartResult",
    "check_api_key_presence",
    "detect_github_repo",
    "format_quickstart_summary",
    "run_zero_to_swarm_wizard",
]
