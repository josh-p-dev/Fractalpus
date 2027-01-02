"""Doctor cell & $0 remediation engine: private-repo cloud CI billing shield.

Pure Python 3.10+ stdlib (``python -I`` safe, zero external dependencies,
zero network calls by default).

Detects private repositories whose ``.github/workflows/*.yml`` / ``*.yaml``
files run billable GitHub-hosted runners (``ubuntu-*``, ``windows-*``,
``macos-*``) on ``push`` / ``pull_request`` / ``pull_request_target`` triggers,
and generates idempotent ``$0`` remediation artifacts (``workflow_dispatch``
gating, ``self-hosted`` runner conversion, and ``ci-local`` pre-push hooks).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ._common import _make_check, _read_json

CHECK_ID = "ci.private_cloud_billing_shield"
PRIVATE_CLOUD_CI_BILLING_RISK = "PRIVATE_CLOUD_CI_BILLING_RISK"

BILLABLE_TRIGGER_EVENTS: frozenset[str] = frozenset(
    {"push", "pull_request", "pull_request_target"}
)
_HOSTED_RUNNER_PREFIXES: tuple[str, ...] = ("ubuntu-", "windows-", "macos-")
_VALID_MODES: tuple[str, ...] = ("workflow-dispatch", "self-hosted")
_HOOK_START_MARKER = "# >>> fractalpus:ci-local >>>"
_HOOK_END_MARKER = "# <<< fractalpus:ci-local <<<"
_VISIBILITY_ENV_VARS: tuple[str, ...] = (
    "FRACTALPUS_REPO_VISIBILITY",
    "GITHUB_REPOSITORY_VISIBILITY",
)
_CONFIG_CANDIDATES: tuple[str, ...] = (
    ".ops/fractalpus.local.json",
    ".ops/fractalpus.json",
    "fractalpus.config.json",
)
_MATRIX_EXPR_RE = re.compile(r"\$\{\{\s*matrix\.([A-Za-z0-9_.-]+)\s*\}\}")
_INLINE_LIST_RE = re.compile(r"^\[(.*)\]$")


def _strip_yaml_comment(line: str) -> str:
    """Strip unquoted ``#`` YAML comments while preserving ``#`` inside quotes."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx].rstrip()
    return line.rstrip()


def _unquote(value: str) -> str:
    val = value.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1].strip()
    return val


def _parse_inline_list(raw: str) -> list[str]:
    match = _INLINE_LIST_RE.match(raw.strip())
    if not match:
        return []
    inner = match.group(1).strip()
    if not inner:
        return []
    items: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    for ch in inner:
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
        elif ch == "," and not in_single and not in_double:
            tok = _unquote("".join(buf))
            if tok:
                items.append(tok)
            buf = []
        else:
            buf.append(ch)
    tail = _unquote("".join(buf))
    if tail:
        items.append(tail)
    return items


def _leading_spaces(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _split_top_level_key(line: str) -> tuple[str, str] | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("-") or ":" not in stripped:
        return None
    if _leading_spaces(line) != 0:
        return None
    key_raw, rest = stripped.split(":", 1)
    key = _unquote(key_raw)
    return key, rest.strip()


def _split_key_value(stripped: str) -> tuple[str, str] | None:
    if not stripped or stripped.startswith("-") or ":" not in stripped:
        return None
    # Handle quoted keys like "on": or 'runs-on':
    if stripped[0] in ('"', "'"):
        quote = stripped[0]
        end = stripped.find(quote, 1)
        if end == -1 or end + 1 >= len(stripped):
            return None
        after = stripped[end + 1 :].lstrip()
        if not after.startswith(":"):
            return None
        return stripped[1:end], after[1:].strip()
    key_raw, rest = stripped.split(":", 1)
    return key_raw.strip(), rest.strip()


def _extract_workflow_triggers(lines: list[str]) -> list[str]:
    """Extract top-level ``on:`` event names from a GitHub Actions workflow."""
    triggers: list[str] = []
    in_on = False
    on_indent = 0
    child_indent: int | None = None

    for raw in lines:
        cleaned = _strip_yaml_comment(raw)
        if not cleaned.strip():
            continue
        indent = _leading_spaces(cleaned)
        stripped = cleaned.strip()

        if not in_on:
            if indent == 0:
                kv = _split_key_value(stripped)
                if kv and kv[0] == "on":
                    val = kv[1]
                    if val.startswith("["):
                        triggers.extend(_parse_inline_list(val))
                        return _dedupe_preserve(triggers)
                    if val:
                        triggers.append(_unquote(val))
                        return _dedupe_preserve(triggers)
                    in_on = True
                    on_indent = indent
            continue

        if indent <= on_indent:
            break

        if stripped.startswith("- "):
            item = _unquote(stripped[2:])
            if item:
                triggers.append(item)
            continue

        if child_indent is None:
            child_indent = indent
        if indent == child_indent:
            kv = _split_key_value(stripped)
            if kv and kv[0]:
                triggers.append(_unquote(kv[0]))

    return _dedupe_preserve(triggers)


def _dedupe_preserve(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        norm = item.strip()
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _is_billable_hosted_label(label: str) -> bool:
    norm = label.strip().lower()
    if not norm or norm == "self-hosted":
        return False
    return norm.startswith(_HOSTED_RUNNER_PREFIXES)


def _extract_matrix_values(job_lines: list[str]) -> dict[str, list[str]]:
    """Extract ``strategy.matrix.<key>`` scalar/list values inside a job block."""
    matrix: dict[str, list[str]] = {}
    in_strategy = False
    strategy_indent = 0
    in_matrix = False
    matrix_indent = 0
    active_key: str | None = None
    active_key_indent = 0
    in_include = False
    include_indent = 0

    for raw in job_lines:
        cleaned = _strip_yaml_comment(raw)
        if not cleaned.strip():
            continue
        indent = _leading_spaces(cleaned)
        stripped = cleaned.strip()

        if not in_strategy:
            kv = _split_key_value(stripped)
            if kv and kv[0] == "strategy":
                in_strategy = True
                strategy_indent = indent
            continue

        if indent <= strategy_indent:
            in_strategy = False
            in_matrix = False
            active_key = None
            in_include = False
            kv = _split_key_value(stripped)
            if kv and kv[0] == "strategy":
                in_strategy = True
                strategy_indent = indent
            continue

        if not in_matrix:
            kv = _split_key_value(stripped)
            if kv and kv[0] == "matrix":
                in_matrix = True
                matrix_indent = indent
            continue

        if indent <= matrix_indent:
            in_matrix = False
            active_key = None
            in_include = False
            continue

        if in_include:
            if indent <= include_indent and not stripped.startswith("- "):
                in_include = False
            else:
                item_text = stripped[2:].strip() if stripped.startswith("- ") else stripped
                kv = _split_key_value(item_text)
                if kv and kv[1] and not kv[1].startswith("["):
                    matrix.setdefault(kv[0], []).append(_unquote(kv[1]))
                continue

        if active_key is not None:
            if indent > active_key_indent and stripped.startswith("- "):
                item = _unquote(stripped[2:])
                if item:
                    matrix.setdefault(active_key, []).append(item)
                continue
            active_key = None

        kv = _split_key_value(stripped)
        if not kv:
            continue
        key, val = kv
        if key in ("include", "exclude"):
            if key == "include":
                in_include = True
                include_indent = indent
            continue
        if val.startswith("["):
            matrix.setdefault(key, []).extend(_parse_inline_list(val))
        elif val:
            matrix.setdefault(key, []).append(_unquote(val))
        else:
            active_key = key
            active_key_indent = indent

    return matrix


def _resolve_runner_labels(raw_labels: list[str], matrix: dict[str, list[str]]) -> list[str]:
    """Expand ``${{ matrix.<key> }}`` expressions against extracted matrix values."""
    resolved: list[str] = []
    for label in raw_labels:
        match = _MATRIX_EXPR_RE.search(label)
        if not match:
            resolved.append(label)
            continue
        key = match.group(1).split(".", 1)[0]
        values = matrix.get(key, [])
        if values:
            resolved.extend(values)
        else:
            resolved.append(label)
    return _dedupe_preserve(resolved)


def _extract_jobs_runs_on(lines: list[str]) -> list[tuple[str, list[str]]]:
    """Return ``[(job_id, resolved_runner_labels), ...]`` for all jobs in a workflow."""
    in_jobs = False
    jobs_indent = 0
    job_indent: int | None = None
    current_job: str | None = None
    current_lines: list[str] = []
    jobs: list[tuple[str, list[str]]] = []

    def _flush() -> None:
        if current_job is None:
            return
        matrix = _extract_matrix_values(current_lines)
        raw_labels: list[str] = []
        collecting_list = False
        runs_on_indent = 0
        for raw in current_lines:
            cleaned = _strip_yaml_comment(raw)
            if not cleaned.strip():
                continue
            indent = _leading_spaces(cleaned)
            stripped = cleaned.strip()
            if collecting_list:
                if indent > runs_on_indent and stripped.startswith("- "):
                    raw_labels.append(_unquote(stripped[2:]))
                    continue
                collecting_list = False
            kv = _split_key_value(stripped)
            if kv and kv[0] == "runs-on":
                val = kv[1]
                if val.startswith("["):
                    raw_labels.extend(_parse_inline_list(val))
                elif val:
                    raw_labels.append(_unquote(val))
                else:
                    collecting_list = True
                    runs_on_indent = indent
        jobs.append((current_job, _resolve_runner_labels(raw_labels, matrix)))

    for raw in lines:
        cleaned = _strip_yaml_comment(raw)
        if not cleaned.strip():
            if current_job is not None:
                current_lines.append(raw)
            continue
        indent = _leading_spaces(cleaned)
        stripped = cleaned.strip()

        if not in_jobs:
            if indent == 0:
                kv = _split_key_value(stripped)
                if kv and kv[0] == "jobs":
                    in_jobs = True
                    jobs_indent = indent
            continue

        if indent <= jobs_indent:
            _flush()
            current_job = None
            current_lines = []
            break

        if job_indent is None:
            job_indent = indent

        if indent == job_indent:
            kv = _split_key_value(stripped)
            if kv and kv[0]:
                _flush()
                current_job = _unquote(kv[0])
                current_lines = []
                continue

        if current_job is not None:
            current_lines.append(raw)

    _flush()
    return jobs


def _is_job_billable(labels: list[str]) -> tuple[bool, list[str]]:
    lowered = {lbl.strip().lower() for lbl in labels}
    if "self-hosted" in lowered:
        return False, []
    billable = [lbl for lbl in labels if _is_billable_hosted_label(lbl)]
    return bool(billable), billable


def _coerce_visibility(raw: Any) -> str | None:
    if isinstance(raw, bool):
        return "private" if raw else "public"
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm in ("private", "public"):
            return norm
        if norm == "internal":
            return "private"
    return None


def resolve_repo_visibility(
    repo_root: Path,
    *,
    explicit: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve repository visibility (``"private"``, ``"public"``, or ``"unknown"``)."""
    if explicit is not None and explicit.strip().lower() not in ("", "auto"):
        coerced = _coerce_visibility(explicit)
        if coerced is not None:
            return coerced

    source_env = os.environ if env is None else env
    for key in _VISIBILITY_ENV_VARS:
        coerced = _coerce_visibility(source_env.get(key))
        if coerced is not None:
            return coerced

    for rel in _CONFIG_CANDIDATES:
        cfg_path = repo_root / rel
        if not cfg_path.is_file():
            continue
        data, err = _read_json(cfg_path)
        if err or not isinstance(data, dict):
            continue
        for key in ("repo_visibility", "visibility"):
            coerced = _coerce_visibility(data.get(key))
            if coerced is not None:
                return coerced
        gh = data.get("github")
        if isinstance(gh, dict):
            for key in ("visibility", "private"):
                coerced = _coerce_visibility(gh.get(key))
                if coerced is not None:
                    return coerced
        if "private" in data:
            coerced = _coerce_visibility(data.get("private"))
            if coerced is not None:
                return coerced

    return "unknown"


def _iter_workflow_files(repo_root: Path) -> list[Path]:
    wf_dir = repo_root / ".github" / "workflows"
    if not wf_dir.is_dir():
        return []
    files = [
        p
        for p in wf_dir.iterdir()
        if p.is_file() and p.suffix.lower() in (".yml", ".yaml")
    ]
    return sorted(files, key=lambda p: p.name.lower())


def _build_remediation_message(mode: str = "workflow-dispatch") -> str:
    return (
        "Switch private-repo CI to $0 local execution: run "
        f"`fractalpus ci setup-local-runner --mode {mode}` "
        "(or `--mode self-hosted` to use a self-hosted runner) and verify with "
        "`fractalpus doctor`."
    )


def scan_private_cloud_ci_billing_risk(
    repo_root: Path,
    *,
    visibility: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Scan ``.github/workflows/*.{yml,yaml}`` for billable private-repo cloud CI."""
    resolved_root = Path(repo_root).resolve()
    repo_vis = resolve_repo_visibility(resolved_root, explicit=visibility, env=env)
    workflows = _iter_workflow_files(resolved_root)

    findings: list[dict[str, Any]] = []
    if repo_vis == "private":
        for wf_path in workflows:
            try:
                text = wf_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lines = text.splitlines()
            triggers = _extract_workflow_triggers(lines)
            billable_triggers = [t for t in triggers if t in BILLABLE_TRIGGER_EVENTS]
            if not billable_triggers:
                continue
            for job_id, labels in _extract_jobs_runs_on(lines):
                is_billable, billable_runners = _is_job_billable(labels)
                if not is_billable:
                    continue
                findings.append(
                    {
                        "workflow": wf_path.relative_to(resolved_root).as_posix(),
                        "job": job_id,
                        "triggers": billable_triggers,
                        "billable_runners": billable_runners,
                        "reason": (
                            f"Private repo workflow runs billable hosted runner(s) "
                            f"{', '.join(billable_runners)} on {', '.join(billable_triggers)}."
                        ),
                    }
                )

    has_risk = bool(findings)
    return {
        "ok": not has_risk,
        "code": PRIVATE_CLOUD_CI_BILLING_RISK if has_risk else None,
        "visibility": repo_vis,
        "workflows_scanned": len(workflows),
        "findings": findings,
        "remediation": _build_remediation_message() if has_risk else "",
        "verification_tier": "static_config",
    }


def check_private_cloud_ci_billing(
    repo_root: Path,
    ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Doctor cell check emitting ``PRIVATE_CLOUD_CI_BILLING_RISK`` for private repos."""
    visibility = None
    if isinstance(ctx, dict):
        raw_vis = ctx.get("repo_visibility")
        if isinstance(raw_vis, str):
            visibility = raw_vis
    result = scan_private_cloud_ci_billing_risk(repo_root, visibility=visibility)
    if not result["ok"]:
        count = len(result["findings"])
        return _make_check(
            CHECK_ID,
            severity="WARN",
            status="warn",
            fixable=True,
            symptom=(
                f"{PRIVATE_CLOUD_CI_BILLING_RISK}: {count} billable GitHub-hosted job(s) "
                f"triggered on push/pull_request in a private repo."
            ),
            root_cause=(
                "Private repository runs GitHub-hosted runners on automatic push/PR events, "
                "which consumes billable Actions minutes."
            ),
            evidence=result,
            remediation=result["remediation"],
        )

    vis = result["visibility"]
    scanned = result["workflows_scanned"]
    return _make_check(
        CHECK_ID,
        severity="WARN",
        status="ok",
        symptom=(
            f"No private-repo cloud CI billing risk detected "
            f"(visibility={vis}, workflows_scanned={scanned})."
        ),
        evidence=result,
    )


def generate_workflow_dispatch_yaml(workflow_text: str) -> str:
    """Idempotently replace automatic ``on:`` triggers with ``workflow_dispatch:``."""
    lines = workflow_text.splitlines()
    out: list[str] = []
    idx = 0
    replaced = False

    while idx < len(lines):
        raw = lines[idx]
        cleaned = _strip_yaml_comment(raw)
        kv = _split_top_level_key(cleaned) if cleaned.strip() else None
        if kv and kv[0] == "on" and not replaced:
            replaced = True
            # Check whether this `on:` block has billable triggers before rewriting.
            end_idx = idx + 1
            block_lines = [raw]
            if not kv[1]:
                while end_idx < len(lines):
                    nxt = lines[end_idx]
                    nxt_clean = _strip_yaml_comment(nxt)
                    if nxt_clean.strip() and _leading_spaces(nxt_clean) == 0:
                        break
                    block_lines.append(nxt)
                    end_idx += 1
            triggers = _extract_workflow_triggers(block_lines)
            if any(t in BILLABLE_TRIGGER_EVENTS for t in triggers):
                out.append("on:")
                out.append("  workflow_dispatch:")
            else:
                out.extend(block_lines)
            idx = end_idx
            continue
        out.append(raw)
        idx += 1

    return "\n".join(out) + ("\n" if workflow_text.endswith("\n") or out else "")


def generate_self_hosted_workflow_yaml(workflow_text: str) -> str:
    """Idempotently convert billable GitHub-hosted ``runs-on:`` entries to ``self-hosted``."""
    lines = workflow_text.splitlines()
    out: list[str] = []
    idx = 0

    while idx < len(lines):
        raw = lines[idx]
        cleaned = _strip_yaml_comment(raw)
        stripped = cleaned.strip()
        kv = _split_key_value(stripped) if stripped else None
        if kv and kv[0] == "runs-on":
            indent_str = " " * _leading_spaces(raw)
            val = kv[1]
            if val.startswith("["):
                labels = _parse_inline_list(val)
                if any(_is_billable_hosted_label(lbl) for lbl in labels) and "self-hosted" not in {
                    lbl.lower() for lbl in labels
                }:
                    out.append(f"{indent_str}runs-on: self-hosted")
                    idx += 1
                    continue
            elif val:
                unq = _unquote(val)
                if _is_billable_hosted_label(unq) or _MATRIX_EXPR_RE.search(unq):
                    out.append(f"{indent_str}runs-on: self-hosted")
                    idx += 1
                    continue
            else:
                # Block list under `runs-on:`
                block_indent = _leading_spaces(raw)
                end_idx = idx + 1
                items: list[str] = []
                while end_idx < len(lines):
                    nxt = lines[end_idx]
                    nxt_clean = _strip_yaml_comment(nxt)
                    if not nxt_clean.strip():
                        end_idx += 1
                        continue
                    if _leading_spaces(nxt_clean) <= block_indent:
                        break
                    nxt_stripped = nxt_clean.strip()
                    if nxt_stripped.startswith("- "):
                        items.append(_unquote(nxt_stripped[2:]))
                    end_idx += 1
                if items and any(_is_billable_hosted_label(lbl) for lbl in items) and "self-hosted" not in {
                    lbl.lower() for lbl in items
                }:
                    out.append(f"{indent_str}runs-on: self-hosted")
                    idx = end_idx
                    continue
        out.append(raw)
        idx += 1

    return "\n".join(out) + ("\n" if workflow_text.endswith("\n") or out else "")


def build_pre_push_hook_block() -> str:
    """Return the idempotent managed shell block for ``ci-local`` pre-push gating."""
    return (
        f"{_HOOK_START_MARKER}\n"
        "if command -v fractalpus >/dev/null 2>&1; then\n"
        "  fractalpus ci-local --pre-pr\n"
        "else\n"
        "  python -m fractalpus.cli ci-local --pre-pr\n"
        "fi\n"
        f"{_HOOK_END_MARKER}"
    )


def _merge_hook_content(existing: str, block: str) -> str:
    if _HOOK_START_MARKER in existing and _HOOK_END_MARKER in existing:
        start = existing.index(_HOOK_START_MARKER)
        end = existing.index(_HOOK_END_MARKER) + len(_HOOK_END_MARKER)
        merged = existing[:start] + block + existing[end:]
        return merged if merged.endswith("\n") else merged + "\n"
    if not existing.strip():
        return "#!/usr/bin/env sh\nset -e\n\n" + block + "\n"
    base = existing if existing.endswith("\n") else existing + "\n"
    return base + "\n" + block + "\n"


def build_self_hosted_runner_instructions(repo_root: Path, mode: str) -> str:
    """Generate concise ``$0`` local-runner / ``workflow_dispatch`` setup instructions."""
    lines = [
        "# $0 Private-Repo CI Setup",
        "",
        f"- Mode: `{mode}`",
        f"- Repo: `{repo_root.name}`",
        "",
    ]
    if mode == "self-hosted":
        lines.extend(
            [
                "## Self-Hosted Runner Setup ($0 GitHub Actions Minutes)",
                "1. Open repository **Settings -> Actions -> Runners -> New self-hosted runner**.",
                "2. Download and configure the runner on your local machine or build box.",
                "3. Install as a service (`./svc.sh install && ./svc.sh start` on Linux/macOS,",
                "   or run `./config.cmd --runasservice` on Windows).",
                "4. Workflows now target `runs-on: self-hosted` and consume $0 hosted minutes.",
                "",
            ]
        )
    else:
        lines.extend(
            [
                "## Workflow-Dispatch + Local CI Setup ($0 GitHub Actions Minutes)",
                "1. Automatic `push` / `pull_request` cloud triggers are gated to `workflow_dispatch`.",
                "2. Run local checks automatically before push via the installed `ci-local` pre-push hook.",
                "3. Trigger cloud CI manually only when explicitly desired from the Actions tab.",
                "",
            ]
        )
    lines.extend(
        [
            "## Verify",
            "```sh",
            "fractalpus ci billing-check --strict",
            "fractalpus doctor",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def setup_local_runner(
    repo_root: Path,
    *,
    mode: str = "workflow-dispatch",
    dry_run: bool = False,
    force: bool = False,
    visibility: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Configure ``$0`` local CI or self-hosted runners idempotently for a repo."""
    if mode not in _VALID_MODES:
        raise ValueError(f"Unsupported mode {mode!r}; expected one of {_VALID_MODES}.")

    resolved_root = Path(repo_root).resolve()
    repo_vis = resolve_repo_visibility(resolved_root, explicit=visibility, env=env)
    instructions = build_self_hosted_runner_instructions(resolved_root, mode)

    if repo_vis == "public" and not force:
        return {
            "ok": True,
            "skipped": True,
            "reason": "public_repo_protected",
            "mode": mode,
            "dry_run": dry_run,
            "visibility": repo_vis,
            "modified_workflows": [],
            "unchanged_workflows": [],
            "generated_files": [],
            "instructions": instructions,
        }

    workflows = _iter_workflow_files(resolved_root)
    modified_workflows: list[str] = []
    unchanged_workflows: list[str] = []
    transformer = (
        generate_self_hosted_workflow_yaml
        if mode == "self-hosted"
        else generate_workflow_dispatch_yaml
    )

    for wf_path in workflows:
        rel = wf_path.relative_to(resolved_root).as_posix()
        original = wf_path.read_text(encoding="utf-8", errors="replace")
        updated = transformer(original)
        if updated != original:
            modified_workflows.append(rel)
            if not dry_run:
                wf_path.write_text(updated, encoding="utf-8", newline="\n")
        else:
            unchanged_workflows.append(rel)

    runner_dir = resolved_root / ".ops" / "ci-local-runner"
    hook_path = resolved_root / ".githooks" / "pre-push"
    setup_md_path = runner_dir / "SETUP.md"
    hook_block = build_pre_push_hook_block()
    existing_hook = (
        hook_path.read_text(encoding="utf-8", errors="replace")
        if hook_path.is_file()
        else ""
    )
    merged_hook = _merge_hook_content(existing_hook, hook_block)
    generated_files = [
        setup_md_path.relative_to(resolved_root).as_posix(),
        hook_path.relative_to(resolved_root).as_posix(),
    ]

    if not dry_run:
        runner_dir.mkdir(parents=True, exist_ok=True)
        setup_md_path.write_text(instructions, encoding="utf-8", newline="\n")
        hook_path.parent.mkdir(parents=True, exist_ok=True)
        hook_path.write_text(merged_hook, encoding="utf-8", newline="\n")

    return {
        "ok": True,
        "skipped": False,
        "reason": None,
        "mode": mode,
        "dry_run": dry_run,
        "visibility": repo_vis,
        "modified_workflows": modified_workflows,
        "unchanged_workflows": unchanged_workflows,
        "generated_files": generated_files,
        "instructions": instructions,
    }


CELL_CHECKS = {
    CHECK_ID: check_private_cloud_ci_billing,
}
