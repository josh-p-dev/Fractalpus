"""Cellular CLI command: ``fractalpus doctrine``."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import inspect
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs

_DEFAULT_DOCTRINE_MD_RELPATH = Path("docs/DOCTRINE.md")


def _resolve_repo(repo_arg: str | None) -> tuple[Path | None, str | None]:
    try:
        raw = Path(repo_arg).expanduser() if repo_arg else Path.cwd()
        resolved = raw.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        return None, f"Invalid --repo path {repo_arg!r}: {exc}"
    if not resolved.exists():
        return None, f"Repository path does not exist: {resolved}"
    if not resolved.is_dir():
        return None, f"Repository path is not a directory: {resolved}"
    return resolved, None


def _emit_error(
    message: str,
    *,
    as_json: bool,
    status: str = "error",
    exit_code: int = 2,
) -> int:
    if as_json:
        print(json.dumps({"ok": False, "status": status, "error": message}, indent=2))
    else:
        print(f"[doctrine] error: {message}")
    return exit_code


def _to_mapping(obj: Any) -> dict[str, Any]:
    if isinstance(obj, Mapping):
        return dict(obj)
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        converted = to_dict()
        if isinstance(converted, Mapping):
            return dict(converted)
    return {"ok": True, "result": str(obj)}


def _atomic_write_text(target: Path, content: str) -> None:
    tmp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _resolve_output_path(repo_dir: Path, raw_path: str) -> Path:
    candidate = Path(raw_path).expanduser()
    if candidate.is_absolute():
        return candidate
    return repo_dir / candidate


def _format_principle_summary(principle: Mapping[str, Any]) -> str:
    doctrine_id = str(principle.get("doctrine_id") or "n/a")
    title = str(principle.get("title") or "Untitled")
    slug = str(principle.get("slug") or "")
    status = str(principle.get("status") or "n/a")
    rank = principle.get("repetition_rank")
    count = principle.get("repetition_count")
    header = f"  [{doctrine_id}] {title}"
    meta_parts = [f"status={status}"]
    if slug:
        meta_parts.append(f"slug={slug}")
    if rank is not None:
        meta_parts.append(f"rank={rank}")
    if count is not None:
        meta_parts.append(f"count={count}")
    lines = [header, f"    {', '.join(meta_parts)}"]
    text = str(principle.get("principle") or "").strip()
    if text:
        lines.append(f"    principle: {text}")
    anti = str(principle.get("anti_pattern") or "").strip()
    if anti:
        lines.append(f"    anti_pattern: {anti}")
    question = str(principle.get("audit_question") or "").strip()
    if question:
        lines.append(f"    audit_question: {question}")
    return "\n".join(lines)


def _format_capture_summary(receipt: Mapping[str, Any]) -> str:
    candidates = receipt.get("candidates")
    candidates_count = len(candidates) if isinstance(candidates, list) else 0
    lines = [
        "[doctrine capture]",
        f"  status: {receipt.get('status') or 'n/a'}",
        f"  new_prompts_count: {receipt.get('new_prompts_count', 'n/a')}",
        f"  candidates: {candidates_count}",
    ]
    reason = receipt.get("reason")
    if reason:
        lines.append(f"  reason: {reason}")
    error = receipt.get("error")
    if error:
        lines.append(f"  error: {error}")
    return "\n".join(lines)


def _format_audit_summary(result: Mapping[str, Any]) -> str:
    lines = [
        "[doctrine audit]",
        f"  status: {result.get('status') or result.get('verdict') or 'n/a'}",
    ]
    if "ok" in result:
        lines.append(f"  ok: {result.get('ok')}")
    summary = result.get("summary") or result.get("reason")
    if summary:
        lines.append(f"  summary: {summary}")
    findings = result.get("findings") or result.get("violations")
    if isinstance(findings, list):
        lines.append(f"  findings: {len(findings)}")
        for item in findings:
            if isinstance(item, Mapping):
                doc_id = item.get("doctrine_id") or item.get("id") or "n/a"
                verdict = item.get("verdict") or item.get("status") or "n/a"
                detail = item.get("reason") or item.get("message") or ""
                suffix = f" — {detail}" if detail else ""
                lines.append(f"    - {doc_id}: {verdict}{suffix}")
            else:
                lines.append(f"    - {item}")
    return "\n".join(lines)


def _read_git_diff(repo_dir: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "diff"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            **headless_subprocess_kwargs(),
        )
    except OSError:
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _read_git_log_oneline(repo_dir: Path, *, limit: int = 10) -> str:
    try:
        proc = subprocess.run(
            ["git", "log", "-n", str(limit), "--oneline"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            **headless_subprocess_kwargs(),
        )
    except OSError:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _synthesize_repo_subject_text(repo_dir: Path, target_dir: Path) -> str:
    lines: list[str] = [
        f"Target: {target_dir}",
        f"Repository Root: {repo_dir}",
    ]

    entries: list[str] = []
    scan_dir = target_dir if target_dir.is_dir() else repo_dir
    try:
        children = sorted(scan_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        children = []
    for child in children:
        if child.name in {".git", "__pycache__"}:
            continue
        suffix = "/" if child.is_dir() else ""
        entries.append(f"{child.name}{suffix}")
        if len(entries) >= 40:
            break
    if entries:
        lines.append("Top-level layout:")
        for entry in entries:
            lines.append(f"- {entry}")

    git_log = _read_git_log_oneline(repo_dir, limit=10)
    if git_log:
        lines.append("Recent commits:")
        lines.append(git_log)

    agents_md = repo_dir / "AGENTS.md"
    if agents_md.is_file():
        try:
            raw_agents = agents_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw_agents = ""
        if raw_agents.strip():
            summary_lines = raw_agents.splitlines()[:20]
            summary = "\n".join(summary_lines)[:1200].strip()
            if summary:
                lines.append("AGENTS.md summary:")
                lines.append(summary)

    return "\n".join(lines).strip() or f"Target: {target_dir}\nRepository Root: {repo_dir}"


def _invoke_gate(
    gate_fn: Any,
    *,
    repo_dir: Path,
    diff_text: str | None,
    plan_path: Path | None,
    plan_text: str | None,
    target_path: Path | None,
    target_text: str | None,
    subject_text: str | None = None,
    subject_kind: str | None = None,
    live: bool = True,
) -> Any:
    available: dict[str, Any] = {
        "repo_root": repo_dir,
        "repo_path": repo_dir,
        "repo": repo_dir,
        "live": live,
    }
    if subject_text is not None:
        available["subject_text"] = subject_text
    if subject_kind is not None:
        available["subject_kind"] = subject_kind
    if diff_text is not None:
        available["diff_text"] = diff_text
        available["diff"] = diff_text
    if plan_path is not None:
        available["plan_path"] = plan_path
    if plan_text is not None:
        available["plan_text"] = plan_text
        available["plan"] = plan_text
    if target_path is not None:
        available["target_path"] = target_path
    if target_text is not None:
        available["target_text"] = target_text
        available["target"] = target_text

    # Prefer a single primary text payload if the gate expects `text` or `content`.
    primary_text = next(
        (t for t in (subject_text, plan_text, diff_text, target_text) if t is not None),
        None,
    )
    if primary_text is not None:
        available["text"] = primary_text
        available["content"] = primary_text

    try:
        sig = inspect.signature(gate_fn)
    except (TypeError, ValueError):
        fallback_kwargs: dict[str, Any] = {
            "repo_root": repo_dir,
            "diff_text": diff_text,
            "plan_text": plan_text,
            "live": live,
        }
        if subject_text is not None:
            fallback_kwargs["subject_text"] = subject_text
        if subject_kind is not None:
            fallback_kwargs["subject_kind"] = subject_kind
        return gate_fn(**fallback_kwargs)

    params = sig.parameters
    has_var_keyword = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    kwargs: dict[str, Any] = {}
    if has_var_keyword:
        kwargs["repo_root"] = repo_dir
        kwargs["live"] = live
        if subject_text is not None:
            kwargs["subject_text"] = subject_text
        if subject_kind is not None:
            kwargs["subject_kind"] = subject_kind
        if diff_text is not None:
            kwargs["diff_text"] = diff_text
        if plan_path is not None:
            kwargs["plan_path"] = plan_path
        if plan_text is not None:
            kwargs["plan_text"] = plan_text
        if target_path is not None:
            kwargs["target_path"] = target_path
        if target_text is not None:
            kwargs["target_text"] = target_text
        return gate_fn(**kwargs)

    for name in params:
        if name in available:
            kwargs[name] = available[name]
    return gate_fn(**kwargs)


def _handle_show(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    repo_dir, repo_error = _resolve_repo(getattr(args, "repo", None))
    if repo_error is not None or repo_dir is None:
        return _emit_error(repo_error or "Invalid --repo path.", as_json=as_json)

    try:
        from fractalpus.doctrine.loader import load_doctrine_registry
    except ImportError as exc:
        return _emit_error(
            f"fractalpus.doctrine.loader is not available: {exc}",
            as_json=as_json,
            status="dependency_missing",
        )

    try:
        registry = load_doctrine_registry(repo_dir)
    except Exception as exc:
        return _emit_error(f"Failed to load doctrine registry: {exc}", as_json=as_json)

    reg_dict = _to_mapping(registry)
    raw_principles = reg_dict.get("principles")
    principles = (
        [_to_mapping(p) for p in raw_principles]
        if isinstance(raw_principles, list)
        else []
    )

    filter_id = getattr(args, "id", None)
    if filter_id:
        wanted = str(filter_id).strip()
        wanted_upper = wanted.upper()
        matched = [
            p
            for p in principles
            if str(p.get("doctrine_id") or "").strip() == wanted
            or str(p.get("doctrine_id") or "").strip().upper() == wanted_upper
        ]
        if not matched:
            return _emit_error(
                f"Doctrine principle not found: {wanted}",
                as_json=as_json,
                status="not_found",
                exit_code=2,
            )
        principles = matched
        reg_dict = dict(reg_dict)
        reg_dict["principles"] = principles

    if as_json:
        print(json.dumps(reg_dict, indent=2))
        return 0

    lines = [
        "[doctrine]",
        f"  repo: {reg_dict.get('repo') or repo_dir}",
        f"  schema_version: {reg_dict.get('schema_version') or 'n/a'}",
        f"  generated_utc: {reg_dict.get('generated_utc') or 'n/a'}",
        f"  principles: {len(principles)}",
    ]
    for principle in principles:
        lines.append(_format_principle_summary(principle))
    print("\n".join(lines))
    return 0


def _handle_render(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    repo_dir, repo_error = _resolve_repo(getattr(args, "repo", None))
    if repo_error is not None or repo_dir is None:
        return _emit_error(repo_error or "Invalid --repo path.", as_json=as_json)

    try:
        from fractalpus.doctrine.loader import load_doctrine_registry
        from fractalpus.doctrine.renderer import render_doctrine_markdown
    except ImportError as exc:
        return _emit_error(
            f"fractalpus.doctrine loader/renderer is not available: {exc}",
            as_json=as_json,
            status="dependency_missing",
        )

    try:
        registry = load_doctrine_registry(repo_dir)
        markdown = render_doctrine_markdown(registry)
    except Exception as exc:
        return _emit_error(f"Failed to render doctrine: {exc}", as_json=as_json)

    principles_attr = getattr(registry, "principles", None)
    principles_count = len(principles_attr) if principles_attr is not None else 0

    output_arg = getattr(args, "output", None)
    should_write = bool(getattr(args, "write", False)) or output_arg is not None
    if should_write:
        target = (
            _resolve_output_path(repo_dir, str(output_arg))
            if output_arg
            else repo_dir / _DEFAULT_DOCTRINE_MD_RELPATH
        )
        try:
            _atomic_write_text(target, markdown)
        except OSError as exc:
            return _emit_error(
                f"Failed to write rendered doctrine to {target}: {exc}",
                as_json=as_json,
                exit_code=1,
            )
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "path": str(target),
                        "principles_count": principles_count,
                        "bytes_written": len(markdown.encode("utf-8")),
                    },
                    indent=2,
                )
            )
        else:
            print(
                f"[doctrine render] wrote {principles_count} principles to {target}"
            )
        return 0

    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "markdown": markdown,
                    "principles_count": principles_count,
                },
                indent=2,
            )
        )
    else:
        print(markdown, end="" if markdown.endswith("\n") else "\n")
    return 0


def _handle_capture(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    repo_dir, repo_error = _resolve_repo(getattr(args, "repo", None))
    if repo_error is not None or repo_dir is None:
        return _emit_error(repo_error or "Invalid --repo path.", as_json=as_json)

    try:
        from fractalpus.doctrine.capture import run_doctrine_capture
    except ImportError as exc:
        return _emit_error(
            f"fractalpus.doctrine.capture is not available: {exc}",
            as_json=as_json,
            status="dependency_missing",
        )

    try:
        raw_receipt = run_doctrine_capture(
            repo_dir,
            sources=str(getattr(args, "sources", "auto") or "auto"),
            dry_run=bool(getattr(args, "dry_run", False)),
        )
    except Exception as exc:
        return _emit_error(
            f"Doctrine capture failed: {type(exc).__name__}: {exc}",
            as_json=as_json,
            exit_code=1,
        )

    receipt = _to_mapping(raw_receipt)
    if as_json:
        print(json.dumps(receipt, indent=2, default=str))
    else:
        print(_format_capture_summary(receipt))

    status = str(receipt.get("status") or "")
    if status in {"error", "airgap_blocked"}:
        return 1
    if receipt.get("ok") is False:
        return 1
    return 0


def _handle_audit(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    repo_dir, repo_error = _resolve_repo(getattr(args, "repo", None))
    if repo_error is not None or repo_dir is None:
        return _emit_error(repo_error or "Invalid --repo path.", as_json=as_json)

    try:
        from fractalpus.doctrine.gate import evaluate_plan_or_diff_against_doctrine
    except ImportError:
        payload = {
            "ok": False,
            "status": "gate_not_installed",
            "error": "fractalpus.doctrine.gate is not installed yet",
        }
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"[doctrine audit] {payload['status']}: {payload['error']}")
        return 2

    diff_text: str | None = None
    if bool(getattr(args, "diff", False)):
        diff_text = _read_git_diff(repo_dir)

    plan_path: Path | None = None
    plan_text: str | None = None
    plan_arg = getattr(args, "plan", None)
    if plan_arg:
        plan_path = _resolve_output_path(repo_dir, str(plan_arg))
        try:
            plan_text = plan_path.read_text(encoding="utf-8")
        except OSError as exc:
            return _emit_error(
                f"Failed to read --plan file {plan_path}: {exc}",
                as_json=as_json,
                exit_code=2,
            )

    target_path: Path | None = None
    target_text: str | None = None
    target_arg = getattr(args, "target", None)
    if target_arg:
        target_path = _resolve_output_path(repo_dir, str(target_arg))
        if target_path.is_file():
            try:
                target_text = target_path.read_text(encoding="utf-8")
            except OSError as exc:
                return _emit_error(
                    f"Failed to read --target file {target_path}: {exc}",
                    as_json=as_json,
                    exit_code=2,
                )

    if plan_text is not None:
        subject_kind = "plan"
        subject_text = plan_text
    elif diff_text is not None:
        subject_kind = "diff"
        subject_text = diff_text
    elif target_text is not None:
        subject_kind = "file"
        subject_text = target_text
    else:
        subject_kind = "repo"
        subject_text = _synthesize_repo_subject_text(repo_dir, target_path or repo_dir)

    live = bool(getattr(args, "live", True))

    try:
        raw_result = _invoke_gate(
            evaluate_plan_or_diff_against_doctrine,
            repo_dir=repo_dir,
            diff_text=diff_text,
            plan_path=plan_path,
            plan_text=plan_text,
            target_path=target_path,
            target_text=target_text,
            subject_text=subject_text,
            subject_kind=subject_kind,
            live=live,
        )
    except Exception as exc:
        return _emit_error(
            f"Doctrine audit failed: {type(exc).__name__}: {exc}",
            as_json=as_json,
            exit_code=1,
        )

    result = _to_mapping(raw_result)
    if as_json:
        print(json.dumps(result, indent=2, default=str))
    else:
        print(_format_audit_summary(result))

    status = str(result.get("status") or result.get("verdict") or "").upper()
    if result.get("ok") is False or status in {"ERROR", "VIOLATION", "BLOCKED"}:
        return 1
    return 0


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "doctrine",
        help="Inspect, render, capture, and audit living engineering doctrine.",
    )
    doctrine_sub = p.add_subparsers(dest="doctrine_command")

    p_show = doctrine_sub.add_parser(
        "show",
        help="Display principles from docs/DOCTRINE.json.",
    )
    p_show.add_argument(
        "--repo",
        "--repo-root",
        dest="repo",
        default=None,
        help="Target repository directory (defaults to current working directory).",
    )
    p_show.add_argument(
        "--id",
        default=None,
        help="Filter output to a single doctrine ID (e.g. DOC-001).",
    )
    p_show.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON output.",
    )
    p_show.set_defaults(func=cmd_doctrine)

    p_render = doctrine_sub.add_parser(
        "render",
        help="Render docs/DOCTRINE.json into Markdown.",
    )
    p_render.add_argument(
        "--repo",
        "--repo-root",
        dest="repo",
        default=None,
        help="Target repository directory (defaults to current working directory).",
    )
    p_render.add_argument(
        "--output",
        default=None,
        help="Output Markdown path (implies atomic write; defaults to docs/DOCTRINE.md with --write).",
    )
    p_render.add_argument(
        "--write",
        action="store_true",
        default=False,
        help="Atomically write rendered Markdown to docs/DOCTRINE.md (or --output).",
    )
    p_render.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON output.",
    )
    p_render.set_defaults(func=cmd_doctrine)

    p_capture = doctrine_sub.add_parser(
        "capture",
        help="Run incremental doctrine candidate capture from repo prompts.",
    )
    p_capture.add_argument(
        "--repo",
        "--repo-root",
        dest="repo",
        default=None,
        help="Target repository directory (defaults to current working directory).",
    )
    p_capture.add_argument(
        "--sources",
        default="auto",
        help="Prompt harvester source selector (default: auto).",
    )
    p_capture.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Run capture without writing candidates or updating the cursor.",
    )
    p_capture.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON output.",
    )
    p_capture.set_defaults(func=cmd_doctrine)

    p_audit = doctrine_sub.add_parser(
        "audit",
        help="Evaluate a plan, diff, or target against living doctrine.",
    )
    p_audit.add_argument(
        "--repo",
        "--repo-root",
        dest="repo",
        default=None,
        help="Target repository directory (defaults to current working directory).",
    )
    p_audit.add_argument(
        "--live",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable live Jev/S2 evaluation (use --no-live for offline mode).",
    )
    p_audit.add_argument(
        "--diff",
        action="store_true",
        default=False,
        help="Audit the repository's current git diff.",
    )
    p_audit.add_argument(
        "--plan",
        default=None,
        help="Path to a plan file to audit against doctrine.",
    )
    p_audit.add_argument(
        "--target",
        default=None,
        help="Path to a target file or directory to audit against doctrine.",
    )
    p_audit.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON output.",
    )
    p_audit.set_defaults(func=cmd_doctrine)

    p.set_defaults(func=cmd_doctrine)
    return p


def cmd_doctrine(args: argparse.Namespace) -> int:
    subcommand = getattr(args, "doctrine_command", None)
    if subcommand in (None, "show"):
        return _handle_show(args)
    if subcommand == "render":
        return _handle_render(args)
    if subcommand == "capture":
        return _handle_capture(args)
    if subcommand == "audit":
        return _handle_audit(args)
    return _emit_error(
        f"Unknown doctrine subcommand: {subcommand!r}",
        as_json=bool(getattr(args, "json", False)),
        exit_code=2,
    )


COMMAND_SPEC = CommandSpec(
    name="doctrine",
    help="Inspect, render, capture, and audit living engineering doctrine.",
    register_parser=register_parser,
    handler=cmd_doctrine,
    group="doctrine",
)

__all__ = [
    "COMMAND_SPEC",
    "cmd_doctrine",
    "register_parser",
]
