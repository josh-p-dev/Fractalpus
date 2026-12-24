#!/usr/bin/env python3
"""Zero-friction repository onboarding for Fractalpus (v1.0 / v2.0)."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VALID_SCHEMAS = ("1.0", "2.0")

HELIUM_ECO_MODELS: dict[str, str] = {
    "l0": "gemini-helium-medium",
    "l1": "gemini-helium-medium",
    "l2": "gemini-helium-medium",
    "l3": "gemini-helium-low",
    "worker": "gemini-helium-low",
    "subagent": "gemini-helium-low",
    "l3_subagent": "gemini-helium-low",
}

LOCAL_PATH_PATTERNS = (
    re.compile(r"[A-Za-z]:\\Users\\"),
    re.compile(r"[A-Za-z]:/Users/"),
    re.compile(r"/Users/[^/\s]+"),
    re.compile(r"/home/[^/\s]+"),
)

SECRET_PATTERNS = (
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
)


def _templates_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "templates"


def _render_template(template_name: str, replacements: dict[str, str], fallback: str) -> str:
    tmpl_path = _templates_dir() / template_name
    content = tmpl_path.read_text(encoding="utf-8") if tmpl_path.is_file() else fallback
    for key, value in replacements.items():
        content = content.replace(f"{{{{{key}}}}}", value)
    return content


def _build_fractalpus_config(*, airgap: bool, target_schema: str) -> dict[str, Any]:
    config: dict[str, Any] = {
        "schema_version": target_schema,
        "preset": "eco",
        "models": dict(HELIUM_ECO_MODELS),
    }
    if airgap:
        config["privacy"] = {"airgap_mode": True}
    if target_schema == "2.0":
        config["v2_api"] = {"enabled": True, "schema_version": "2.0"}
        config["release_train"] = {"enabled": True, "channel": "stable"}
        config["contributor_economy"] = {"enabled": True, "mode": "standard"}
    return config


def _default_mission_json(replacements: dict[str, str], target_schema: str) -> str:
    payload = {
        "schema_version": target_schema,
        "project": replacements["PROJECT_NAME"],
        "repo": replacements["REPO_SLUG"],
        "status": "active",
        "revision": 1,
        "scope_repo": replacements["SCOPE_REPO"],
        "superseded_by": None,
        "authorized_by": "repo-owner",
        "mission": replacements["MISSION_TEXT"],
        "created_at": replacements["CREATED_AT"],
        "updated_at": replacements["CREATED_AT"],
        "updated_utc": replacements["CREATED_AT"],
        "org": {
            "l0": replacements["MODEL_L0"],
            "l1": replacements["MODEL_L1"],
            "l2": replacements["MODEL_L2"],
            "worker": replacements["MODEL_WORKER"],
        },
        "active_fronts": [],
        "constraints": [
            "Respect model bans and tier routing in .ops/fractalpus.json",
            "Keep PRs small, tested, and independently reviewed before merge",
            "Never commit secrets or machine-local paths",
        ],
    }
    return json.dumps(payload, indent=2) + "\n"


def _default_current_md(replacements: dict[str, str]) -> str:
    return (
        f"# Current State — {replacements['PROJECT_NAME']}\n\n"
        f"> Updated: {replacements['CREATED_AT']}\n"
        "> Config: `.ops/fractalpus.json` | Mission: `.ops/MISSION.json`\n\n"
        "## Active Objective\n"
        f"{replacements['MISSION_TEXT']}\n\n"
        "## Model Tiers (Single Source of Truth: `.ops/fractalpus.json`)\n"
        "| Tier | Model |\n"
        "|------|-------|\n"
        f"| L0 | `{replacements['MODEL_L0']}` |\n"
        f"| L1 | `{replacements['MODEL_L1']}` |\n"
        f"| L2 | `{replacements['MODEL_L2']}` |\n"
        f"| Worker | `{replacements['MODEL_WORKER']}` |\n"
    )


def _default_agents_md(replacements: dict[str, str]) -> str:
    return (
        f"# {replacements['PROJECT_NAME']} — Project Cartridge (`AGENTS.md`)\n\n"
        "> **Layer 1 Org OS:** Powered by **Fractalpus** (`fractalpus.config.json` + `.ops/fractalpus.json`).\n"
        "> **Live State:** Read `.ops/CURRENT.md` and `.ops/MISSION.json` at session start.\n\n"
        "## 1. Model Tiers & Org Routing\n"
        f"- **L0 (`{replacements['MODEL_L0']}`)**\n"
        f"- **L1 (`{replacements['MODEL_L1']}`)**\n"
        f"- **L2 (`{replacements['MODEL_L2']}`)**\n"
        f"- **Workers (`{replacements['MODEL_WORKER']}`)**\n"
    )


def _scan_text_for_leaks(rel_path: str, text: str) -> list[str]:
    issues: list[str] = []
    for pattern in LOCAL_PATH_PATTERNS:
        if pattern.search(text):
            issues.append(f"{rel_path}: contains machine-local path pattern ({pattern.pattern})")
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            issues.append(f"{rel_path}: contains potential secret pattern ({pattern.pattern})")
    return issues


def _run_doctor(
    repo_root: Path,
    planned_contents: dict[str, str],
    *,
    dry_run: bool,
) -> tuple[bool, list[str]]:
    warnings: list[str] = []
    managed_rel_paths = (
        ".ops/fractalpus.json",
        ".ops/MISSION.json",
        ".ops/CURRENT.md",
        "AGENTS.md",
    )

    for rel_path in managed_rel_paths:
        target = repo_root / rel_path
        if dry_run:
            text = target.read_text(encoding="utf-8") if target.is_file() else planned_contents[rel_path]
        else:
            if not target.is_file():
                warnings.append(f"Missing required file: {rel_path}")
                continue
            text = target.read_text(encoding="utf-8")

        warnings.extend(_scan_text_for_leaks(rel_path, text))

        if rel_path in (".ops/fractalpus.json", ".ops/MISSION.json"):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                warnings.append(f"{rel_path}: invalid JSON ({exc})")
                continue
            if rel_path == ".ops/fractalpus.json":
                schema_ver = parsed.get("schema_version")
                if schema_ver not in VALID_SCHEMAS:
                    warnings.append(
                        f"{rel_path}: invalid schema_version {schema_ver!r}; expected one of {VALID_SCHEMAS}"
                    )

    return len(warnings) == 0, warnings


def quick_onboard_repo(
    repo_dir: str | Path,
    *,
    airgap: bool = False,
    target_schema: str = "2.0",
    dry_run: bool = False,
    init_git: bool = False,
    bootstrap_main: bool = False,
) -> dict[str, Any]:
    """Onboard a repository to Fractalpus idempotently using pure Python stdlib."""
    if target_schema not in VALID_SCHEMAS:
        raise ValueError(f"Unsupported target_schema {target_schema!r}; expected one of {VALID_SCHEMAS}")

    started = time.perf_counter()
    repo_root = Path(repo_dir).resolve()
    project_name = repo_root.name or "fractalpus-repo"
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    replacements = {
        "PROJECT_NAME": project_name,
        "REPO_SLUG": project_name,
        "SCOPE_REPO": project_name,
        "MISSION_TEXT": "Initialize Fractalpus org orchestration and engineering guardrails.",
        "CREATED_AT": created_at,
        "MODEL_L0": HELIUM_ECO_MODELS["l0"],
        "MODEL_L1": HELIUM_ECO_MODELS["l1"],
        "MODEL_L2": HELIUM_ECO_MODELS["l2"],
        "MODEL_WORKER": HELIUM_ECO_MODELS["worker"],
    }

    fractalpus_cfg = _build_fractalpus_config(airgap=airgap, target_schema=target_schema)
    planned_contents: dict[str, str] = {
        ".ops/fractalpus.json": json.dumps(fractalpus_cfg, indent=2) + "\n",
        ".ops/MISSION.json": _render_template(
            "MISSION.json.tmpl",
            replacements,
            _default_mission_json(replacements, target_schema),
        ),
        ".ops/CURRENT.md": _render_template(
            "CURRENT.md.tmpl",
            replacements,
            _default_current_md(replacements),
        ),
        "AGENTS.md": _render_template(
            "AGENTS.project.md.tmpl",
            replacements,
            _default_agents_md(replacements),
        ),
    }

    created_files: list[str] = []
    warnings: list[str] = []

    if not dry_run:
        repo_root.mkdir(parents=True, exist_ok=True)
        (repo_root / ".ops").mkdir(parents=True, exist_ok=True)

    for rel_path, content in planned_contents.items():
        target = repo_root / rel_path
        if not target.exists():
            created_files.append(rel_path)
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

    if init_git and not dry_run and not (repo_root / ".git").exists():
        proc = subprocess.run(
            ["git", "init"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            warnings.append(f"git init failed (exit {proc.returncode}): {proc.stderr.strip()}")

    head_unborn = False
    bootstrapped_main = False
    if (repo_root / ".git").exists():
        head_proc = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if head_proc.returncode != 0:
            head_unborn = True
            if bootstrap_main and not dry_run:
                commit_proc = subprocess.run(
                    ["git", "commit", "--allow-empty", "-m", "chore: initial baseline"],
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if commit_proc.returncode == 0:
                    bootstrapped_main = True
                    head_unborn = False
                else:
                    warnings.append(
                        f"git commit --allow-empty failed (exit {commit_proc.returncode}): {commit_proc.stderr.strip()}"
                    )
            else:
                warnings.append(
                    'WARN: unborn HEAD (0 commits); run: git commit --allow-empty -m "chore: initial baseline"'
                )

    doctor_ok, doctor_warnings = _run_doctor(repo_root, planned_contents, dry_run=dry_run)
    warnings.extend(doctor_warnings)

    effective_schema = target_schema
    cfg_path = repo_root / ".ops" / "fractalpus.json"
    if cfg_path.is_file():
        try:
            existing_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(existing_cfg.get("schema_version"), str):
                effective_schema = existing_cfg["schema_version"]
        except json.JSONDecodeError:
            pass

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return {
        "ok": doctor_ok and not any(w.startswith("git init failed") for w in warnings),
        "elapsed_ms": elapsed_ms,
        "airgap": airgap,
        "schema_version": effective_schema,
        "created_files": created_files,
        "doctor_ok": doctor_ok,
        "head_unborn": head_unborn,
        "bootstrapped_main": bootstrapped_main,
        "warnings": warnings,
        "dry_run": dry_run,
        "repo_root": str(repo_root),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Quickly onboard a repository to Fractalpus.")
    parser.add_argument("--repo", default=".", help="Target repository directory (default: .)")
    parser.add_argument("--airgap", action="store_true", help="Enable airgap privacy mode")
    parser.add_argument(
        "--target-schema",
        choices=list(VALID_SCHEMAS),
        default="2.0",
        help="Target Fractalpus schema version (default: 2.0)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Plan onboarding without writing files")
    parser.add_argument("--init-git", action="store_true", help="Run git init if .git is absent")
    parser.add_argument(
        "--bootstrap-main",
        action="store_true",
        help="Create an initial empty baseline commit if HEAD is unborn",
    )
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    parser.add_argument("--summary", action="store_true", help="Output compact single-line summary")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    result = quick_onboard_repo(
        args.repo,
        airgap=args.airgap,
        target_schema=args.target_schema,
        dry_run=args.dry_run,
        init_git=args.init_git,
        bootstrap_main=args.bootstrap_main,
    )
    if args.summary:
        summary_payload = {
            "ok": result["ok"],
            "schema_version": result["schema_version"],
            "created_count": len(result["created_files"]),
            "warnings_count": len(result["warnings"]),
            "doctor_ok": result["doctor_ok"],
            "dry_run": result["dry_run"],
            "airgap": result["airgap"],
            "elapsed_ms": result["elapsed_ms"],
        }
        if args.json:
            print(json.dumps(summary_payload, separators=(",", ":"), sort_keys=True))
        else:
            status = "OK" if result["ok"] else "WARN"
            print(
                f"[quick_onboard] status={status} schema={result['schema_version']} "
                f"created={len(result['created_files'])} warnings={len(result['warnings'])} "
                f"doctor_ok={result['doctor_ok']} dry_run={result['dry_run']} "
                f"airgap={result['airgap']} elapsed_ms={result['elapsed_ms']}"
            )
    elif args.json:
        print(json.dumps(result, indent=2))
    else:
        status = "OK" if result["ok"] else "WARN"
        print(
            f"[{status}] onboarded {result['repo_root']} "
            f"(schema={result['schema_version']}, created={len(result['created_files'])}, "
            f"elapsed={result['elapsed_ms']}ms)"
        )
        for warning in result["warnings"]:
            print(f"  warning: {warning}", file=sys.stderr)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
