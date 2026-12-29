"""Pure-stdlib $0 deterministic Polyglot Stack & Infra Auditor SmartScripts packs.

Provides 5 declarative SmartScript pack handlers under the ``polyglot`` category:
- ``polyglot-go-verify``
- ``polyglot-docker-lint``
- ``polyglot-ci-workflow-audit``
- ``polyglot-sql-migration-check``
- ``polyglot-web-bundle-audit``
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

CATEGORY = "polyglot"
COST_TIER = "s0_deterministic"

SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "vendor",
        ".ops",
        "__pycache__",
        "dist",
        "build",
    }
)

_SECRET_KEY_RE = re.compile(
    r"(?:SECRET|PASSWORD|PASSWD|TOKEN|API[_-]?KEY|PRIVATE[_-]?KEY|ACCESS[_-]?KEY|AUTH[_-]?KEY|SERVICE[_-]?ROLE)",
    re.IGNORECASE,
)
_VAR_REF_RE = re.compile(r"^\s*\$[\{\w]")
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_GO_VERSION_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?$")
_PIPE_TO_SHELL_RE = re.compile(
    r"\b(?:curl|wget)\b[^|\n]*\|\s*(?:env\s+)?(?:ba|z|da|a)?sh\b",
    re.IGNORECASE,
)
_CHECKSUM_TOOL_RE = re.compile(
    r"\b(?:sha256sum|sha512sum|shasum|md5sum)\b",
    re.IGNORECASE,
)
_PUBLIC_ENV_SECRET_RE = re.compile(
    r"\b(?:NEXT_PUBLIC|VITE)_[A-Z0-9_]*(?:SECRET|PRIVATE|TOKEN|PASSWORD|API_KEY|SERVICE_ROLE|AUTH_KEY)[A-Z0-9_]*\b"
)

_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg", ".avif", ".tiff"}
)
_STATIC_ASSET_DIRS: frozenset[str] = frozenset({"public", "assets", "static"})
_WEB_SOURCE_EXTENSIONS: frozenset[str] = frozenset(
    {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"}
)
_LOCKFILE_NAMES: tuple[str, ...] = (
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lockb",
    "bun.lock",
)


def _rel_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return path.as_posix()


def _iter_files(root: Path, *, skip_dirs: frozenset[str] = SKIP_DIRS) -> list[Path]:
    results: list[Path] = []
    if not root.exists():
        return results
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
        for fname in sorted(filenames):
            results.append(Path(dirpath) / fname)
    return results


def _finding(
    *,
    severity: str,
    code: str,
    file: str,
    line: int,
    message: str,
    remediation: str,
) -> dict[str, Any]:
    return {
        "severity": severity,
        "code": code,
        "file": file,
        "line": int(line),
        "message": message,
        "remediation": remediation,
    }


def _render_markdown(
    *,
    pack_id: str,
    ok: bool,
    summary: str,
    findings: list[dict[str, Any]],
    metrics: dict[str, Any],
) -> str:
    status = "PASS" if ok else "FAIL"
    lines = [
        f"# {pack_id} ({status})",
        "",
        summary,
        "",
        "## Metrics",
    ]
    for key, value in metrics.items():
        lines.append(f"- **{key}**: `{value}`")
    lines.append("")
    lines.append(f"## Findings ({len(findings)})")
    if not findings:
        lines.append("- None")
    else:
        for item in findings:
            loc = f"{item['file']}:{item['line']}" if item.get("file") else "repo"
            lines.append(
                f"- [{item['severity'].upper()}] `{item['code']}` ({loc}): "
                f"{item['message']} — *{item['remediation']}*"
            )
    return "\n".join(lines) + "\n"


def _build_receipt(
    *,
    pack_id: str,
    repo_root: Path,
    findings: list[dict[str, Any]],
    metrics: dict[str, Any],
    summary: str,
    started: float,
    ok: bool | None = None,
) -> dict[str, Any]:
    elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
    computed_ok = (
        ok
        if ok is not None
        else not any(f.get("severity") == "error" for f in findings)
    )
    markdown = _render_markdown(
        pack_id=pack_id,
        ok=computed_ok,
        summary=summary,
        findings=findings,
        metrics=metrics,
    )
    return {
        "ok": computed_ok,
        "pack_id": pack_id,
        "category": CATEGORY,
        "cost_tier": COST_TIER,
        "repo_root": str(repo_root.resolve()),
        "summary": summary,
        "findings": findings,
        "metrics": metrics,
        "markdown": markdown,
        "elapsed_ms": elapsed_ms,
    }


# ---------------------------------------------------------------------------
# 1. polyglot-go-verify
# ---------------------------------------------------------------------------


def _validate_go_mod(path: Path, rel: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    has_module = False
    paren_depth = 0
    for idx, raw_line in enumerate(text.splitlines(), start=1):
        # Strip // comments outside quotes
        line = re.sub(r"//.*$", "", raw_line).strip()
        if not line:
            continue
        if line.startswith("module "):
            parts = line.split()
            if len(parts) >= 2 and parts[1]:
                has_module = True
            else:
                findings.append(
                    _finding(
                        severity="error",
                        code="invalid_go_mod_module",
                        file=rel,
                        line=idx,
                        message="Malformed `module` directive in go.mod.",
                        remediation="Specify a valid module path, e.g. `module example.com/app`.",
                    )
                )
        elif line.startswith("go "):
            parts = line.split()
            if len(parts) != 2 or not _GO_VERSION_RE.match(parts[1]):
                findings.append(
                    _finding(
                        severity="error",
                        code="invalid_go_mod_version",
                        file=rel,
                        line=idx,
                        message=f"Invalid Go version directive: `{line}`.",
                        remediation="Use a valid Go version such as `go 1.22` or `go 1.22.5`.",
                    )
                )
        for ch in line:
            if ch == "(":
                paren_depth += 1
            elif ch == ")":
                paren_depth -= 1
                if paren_depth < 0:
                    findings.append(
                        _finding(
                            severity="error",
                            code="unbalanced_go_mod_parens",
                            file=rel,
                            line=idx,
                            message="Unmatched closing `)` in go.mod.",
                            remediation="Balance all parenthesized blocks in go.mod.",
                        )
                    )
                    paren_depth = 0
    if not has_module:
        findings.append(
            _finding(
                severity="error",
                code="missing_go_mod_module",
                file=rel,
                line=1,
                message="Missing `module <path>` directive in go.mod.",
                remediation="Add a top-level `module <module-path>` directive.",
            )
        )
    if paren_depth != 0:
        findings.append(
            _finding(
                severity="error",
                code="unbalanced_go_mod_parens",
                file=rel,
                line=len(text.splitlines()) or 1,
                message="Unclosed `(` block in go.mod.",
                remediation="Close all parenthesized blocks in go.mod.",
            )
        )
    return findings


def run_polyglot_go_verify(
    repo_root: str | Path = ".",
    *,
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    """Detect Go modules, validate go.mod syntax, and run go vet/test if available."""
    started = time.perf_counter()
    root = Path(repo_root)
    findings: list[dict[str, Any]] = []

    go_mods = [p for p in _iter_files(root) if p.name == "go.mod"]
    for mod_path in go_mods:
        findings.extend(_validate_go_mod(mod_path, _rel_path(mod_path, root)))

    go_bin = shutil.which("go")
    toolchain_available = go_bin is not None
    vet_passed = 0
    test_passed = 0
    syntax_errors = sum(1 for f in findings if f["severity"] == "error")

    if not go_mods:
        metrics: dict[str, Any] = {
            "modules_found": 0,
            "toolchain_available": toolchain_available,
            "vet_passed": 0,
            "test_passed": 0,
            "status": "no_go_modules",
        }
        return _build_receipt(
            pack_id="polyglot-go-verify",
            repo_root=root,
            findings=findings,
            metrics=metrics,
            summary="No go.mod modules detected in repository.",
            started=started,
            ok=True,
        )

    if not toolchain_available:
        findings.append(
            _finding(
                severity="info",
                code="skipped_missing_toolchain",
                file=_rel_path(go_mods[0], root),
                line=1,
                message="Go toolchain (`go`) is not installed on PATH; skipped `go vet` and `go test`.",
                remediation="Install Go (https://go.dev/dl/) to enable live `go vet` and `go test` verification.",
            )
        )
        metrics = {
            "modules_found": len(go_mods),
            "toolchain_available": False,
            "vet_passed": 0,
            "test_passed": 0,
            "status": "skipped_missing_toolchain",
        }
        summary = (
            f"Validated {len(go_mods)} go.mod file(s); skipped go vet/test because `go` is not installed."
        )
        return _build_receipt(
            pack_id="polyglot-go-verify",
            repo_root=root,
            findings=findings,
            metrics=metrics,
            summary=summary,
            started=started,
            ok=syntax_errors == 0,
        )

    sub_kwargs = windows_silent_subprocess_kwargs()
    for mod_path in go_mods:
        rel = _rel_path(mod_path, root)
        mod_dir = mod_path.parent
        for cmd_name, args, code in (
            ("go vet", [go_bin, "vet", "./..."], "go_vet_failed"),
            ("go test", [go_bin, "test", "./..."], "go_test_failed"),
        ):
            try:
                proc = subprocess.run(
                    args,
                    cwd=str(mod_dir),
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                    check=False,
                    **sub_kwargs,
                )
            except subprocess.TimeoutExpired:
                findings.append(
                    _finding(
                        severity="error",
                        code=code,
                        file=rel,
                        line=1,
                        message=f"`{cmd_name} ./...` timed out after {timeout_seconds}s.",
                        remediation=f"Investigate hanging packages or increase timeout_seconds for `{cmd_name}`.",
                    )
                )
                continue
            if proc.returncode == 0:
                if cmd_name == "go vet":
                    vet_passed += 1
                else:
                    test_passed += 1
            else:
                detail = (proc.stderr or proc.stdout or "").strip().splitlines()
                snippet = detail[0] if detail else f"exit code {proc.returncode}"
                findings.append(
                    _finding(
                        severity="error",
                        code=code,
                        file=rel,
                        line=1,
                        message=f"`{cmd_name} ./...` failed (exit {proc.returncode}): {snippet}",
                        remediation=f"Run `{cmd_name} ./...` in `{mod_dir}` and resolve reported issues.",
                    )
                )

    has_errors = any(f["severity"] == "error" for f in findings)
    metrics = {
        "modules_found": len(go_mods),
        "toolchain_available": True,
        "vet_passed": vet_passed,
        "test_passed": test_passed,
        "status": "passed" if not has_errors else "failed",
    }
    summary = (
        f"Verified {len(go_mods)} Go module(s): {vet_passed}/{len(go_mods)} vet passed, "
        f"{test_passed}/{len(go_mods)} test passed."
    )
    return _build_receipt(
        pack_id="polyglot-go-verify",
        repo_root=root,
        findings=findings,
        metrics=metrics,
        summary=summary,
        started=started,
    )


# ---------------------------------------------------------------------------
# 2. polyglot-docker-lint
# ---------------------------------------------------------------------------


def _is_dockerfile(path: Path) -> bool:
    name = path.name
    return name == "Dockerfile" or name.startswith("Dockerfile.") or name.endswith(".Dockerfile")


def _is_compose_file(path: Path) -> bool:
    name = path.name.lower()
    if not name.endswith((".yml", ".yaml")):
        return False
    return name.startswith(("docker-compose", "compose"))


def _is_unpinned_image(image_ref: str, stage_aliases: set[str]) -> bool:
    ref = image_ref.strip().strip("\"'")
    if not ref or ref.lower() == "scratch":
        return False
    if ref.lower() in stage_aliases:
        return False
    if ref.startswith("$"):
        return False
    if "@sha256:" in ref:
        return False
    # Check tag after last slash (to ignore registry port like localhost:5000/app)
    last_segment = ref.rsplit("/", 1)[-1]
    if ":" not in last_segment:
        return True
    tag = last_segment.split(":", 1)[1].strip().lower()
    return tag == "latest" or tag == ""


def _logical_dockerfile_lines(text: str) -> list[tuple[int, str]]:
    """Collapse backslash line continuations while preserving starting line numbers."""
    result: list[tuple[int, str]] = []
    buf = ""
    start_line = 1
    for idx, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not buf:
            if not stripped or stripped.startswith("#"):
                continue
            start_line = idx
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
        else:
            buf += stripped
            result.append((start_line, buf.strip()))
            buf = ""
    if buf.strip():
        result.append((start_line, buf.strip()))
    return result


def _audit_dockerfile(path: Path, root: Path) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    rel = _rel_path(path, root)
    text = path.read_text(encoding="utf-8", errors="replace")
    logical = _logical_dockerfile_lines(text)

    stage_aliases: set[str] = set()
    final_stage_user: tuple[int, str] | None = None
    saw_from = False

    for line_no, stmt in logical:
        parts = stmt.split(None, 1)
        if not parts:
            continue
        instr = parts[0].upper()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if instr == "FROM":
            saw_from = True
            final_stage_user = None
            tokens = [t for t in rest.split() if not t.startswith("--")]
            if tokens:
                image = tokens[0]
                if _is_unpinned_image(image, stage_aliases):
                    findings.append(
                        _finding(
                            severity="warning",
                            code="unpinned_base_image",
                            file=rel,
                            line=line_no,
                            message=f"Unpinned base image `{image}` (uses `:latest` or omits explicit tag/digest).",
                            remediation="Pin the base image to an explicit version tag or `@sha256:` digest.",
                        )
                    )
                for i, tok in enumerate(tokens):
                    if tok.upper() == "AS" and i + 1 < len(tokens):
                        stage_aliases.add(tokens[i + 1].lower())

        elif instr == "USER":
            final_stage_user = (line_no, rest.strip())

        elif instr in {"ENV", "ARG"}:
            # Handle KEY=VAL or KEY VAL
            pairs = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^\s]+)", rest)
            if not pairs and instr == "ENV":
                env_parts = rest.split(None, 1)
                if len(env_parts) == 2:
                    pairs = [(env_parts[0], env_parts[1])]
            for key, val in pairs:
                cleaned_val = val.strip().strip("\"'")
                if not cleaned_val or _VAR_REF_RE.match(cleaned_val):
                    continue
                if _SECRET_KEY_RE.search(key):
                    findings.append(
                        _finding(
                            severity="error",
                            code="hardcoded_secret",
                            file=rel,
                            line=line_no,
                            message=f"Hardcoded secret-like `{instr}` variable `{key}` detected.",
                            remediation="Inject secrets at runtime or via BuildKit `--mount=type=secret`, never bake them into ENV/ARG.",
                        )
                    )

        elif instr == "RUN" and _PIPE_TO_SHELL_RE.search(rest) and not _CHECKSUM_TOOL_RE.search(rest):
            findings.append(
                _finding(
                    severity="error",
                    code="unverified_pipe_to_shell",
                    file=rel,
                    line=line_no,
                    message="Unverified `curl|sh` or `wget|sh` pipe in RUN without checksum verification.",
                    remediation="Download the script/binary, verify its `sha256sum`, and then execute it.",
                )
            )

    if saw_from:
        if final_stage_user is None:
            findings.append(
                _finding(
                    severity="warning",
                    code="missing_non_root_user",
                    file=rel,
                    line=1,
                    message="Final Dockerfile stage does not specify a non-root `USER`.",
                    remediation="Add a non-root `USER <uid|name>` directive before ENTRYPOINT/CMD.",
                )
            )
        else:
            u_line, u_val = final_stage_user
            u_primary = u_val.split(":", 1)[0].strip().lower()
            if u_primary in {"root", "0", ""}:
                findings.append(
                    _finding(
                        severity="warning",
                        code="missing_non_root_user",
                        file=rel,
                        line=u_line,
                        message=f"Final Dockerfile stage runs as root (`USER {u_val}`).",
                        remediation="Switch to a non-root `USER` in the final stage.",
                    )
                )

    has_dockerignore = (path.parent / ".dockerignore").is_file() or (
        root / ".dockerignore"
    ).is_file()
    if not has_dockerignore:
        findings.append(
            _finding(
                severity="warning",
                code="missing_dockerignore",
                file=rel,
                line=1,
                message="No `.dockerignore` found alongside Dockerfile or at repository root.",
                remediation="Add a `.dockerignore` file to exclude `.git`, secrets, and build artifacts from the build context.",
            )
        )
    return findings


def _audit_compose_file(path: Path, root: Path) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    rel = _rel_path(path, root)
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    in_env = False
    env_indent = -1

    for idx, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))

        if in_env and indent <= env_indent:
            in_env = False
            env_indent = -1

        img_match = re.match(r"^image\s*:\s*([^\s#]+)", stripped)
        if img_match:
            image = img_match.group(1)
            if _is_unpinned_image(image, set()):
                findings.append(
                    _finding(
                        severity="warning",
                        code="unpinned_base_image",
                        file=rel,
                        line=idx,
                        message=f"Unpinned compose service image `{image}`.",
                        remediation="Pin the service image to an explicit version tag or `@sha256:` digest.",
                    )
                )
            continue

        if re.match(r"^environment\s*:\s*$", stripped):
            in_env = True
            env_indent = indent
            continue

        if in_env:
            key = ""
            val = ""
            list_match = re.match(r"^-\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", stripped)
            map_match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$", stripped)
            if list_match:
                key, val = list_match.group(1), list_match.group(2)
            elif map_match:
                key, val = map_match.group(1), map_match.group(2)
            cleaned_val = val.split("#", 1)[0].strip().strip("\"'")
            if key and cleaned_val and not _VAR_REF_RE.match(cleaned_val) and _SECRET_KEY_RE.search(key):
                findings.append(
                    _finding(
                        severity="error",
                        code="hardcoded_secret",
                        file=rel,
                        line=idx,
                        message=f"Hardcoded secret-like compose environment variable `{key}`.",
                        remediation="Reference an environment variable (`${VAR}`) or Docker secret instead of hardcoding values.",
                    )
                )
    return findings


def run_polyglot_docker_lint(repo_root: str | Path = ".") -> dict[str, Any]:
    """Static auditor for Dockerfiles and Docker Compose files."""
    started = time.perf_counter()
    root = Path(repo_root)
    files = _iter_files(root)
    dockerfiles = [p for p in files if _is_dockerfile(p)]
    compose_files = [p for p in files if _is_compose_file(p)]

    findings: list[dict[str, Any]] = []
    for df in dockerfiles:
        findings.extend(_audit_dockerfile(df, root))
    for cf in compose_files:
        findings.extend(_audit_compose_file(cf, root))

    metrics = {
        "dockerfiles_scanned": len(dockerfiles),
        "compose_files_scanned": len(compose_files),
        "findings_count": len(findings),
    }
    summary = (
        f"Audited {len(dockerfiles)} Dockerfile(s) and {len(compose_files)} compose file(s); "
        f"found {len(findings)} issue(s)."
    )
    return _build_receipt(
        pack_id="polyglot-docker-lint",
        repo_root=root,
        findings=findings,
        metrics=metrics,
        summary=summary,
        started=started,
    )


# ---------------------------------------------------------------------------
# 3. polyglot-ci-workflow-audit
# ---------------------------------------------------------------------------


def _audit_workflow_file(path: Path, root: Path) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    rel = _rel_path(path, root)
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()

    has_top_level_permissions = False
    has_pr_target = bool(re.search(r"\bpull_request_target\b", text))
    pr_head_checkout_line: int | None = None

    # Track jobs and whether each job has timeout-minutes
    in_jobs = False
    current_job: str | None = None
    current_job_line = 1
    current_job_indent = -1
    current_job_has_timeout = False

    def _flush_job() -> None:
        if current_job is not None and not current_job_has_timeout:
            findings.append(
                _finding(
                    severity="warning",
                    code="missing_timeout_minutes",
                    file=rel,
                    line=current_job_line,
                    message=f"Job `{current_job}` is missing `timeout-minutes`.",
                    remediation="Set `timeout-minutes` on every job to prevent runaway CI runners.",
                )
            )

    for idx, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))

        # Top-level keys
        if indent == 0:
            if in_jobs:
                _flush_job()
                in_jobs = False
                current_job = None
            if re.match(r"^permissions\s*:", stripped):
                has_top_level_permissions = True
                if re.search(r"permissions\s*:\s*write-all\b", stripped):
                    findings.append(
                        _finding(
                            severity="error",
                            code="overly_broad_permissions",
                            file=rel,
                            line=idx,
                            message="Workflow grants overly broad `permissions: write-all`.",
                            remediation="Restrict top-level `permissions:` to minimal scopes (e.g. `contents: read`).",
                        )
                    )
            elif re.match(r"^jobs\s*:\s*$", stripped):
                in_jobs = True
                current_job = None
                current_job_indent = -1

        elif in_jobs:
            # Detect job name line (first indent level under jobs:)
            job_match = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*$", stripped)
            if job_match and (current_job_indent == -1 or indent == current_job_indent):
                _flush_job()
                current_job = job_match.group(1)
                current_job_line = idx
                current_job_indent = indent
                current_job_has_timeout = False
            elif current_job is not None and indent > current_job_indent and re.match(r"^timeout-minutes\s*:", stripped):
                current_job_has_timeout = True

        # Check uses: <action>@<ref>
        uses_match = re.match(r"^(?:-\s*)?uses\s*:\s*([^\s#]+)", stripped)
        if uses_match:
            action_spec = uses_match.group(1).strip("\"'")
            if not action_spec.startswith(("./", "docker://")) and "@" in action_spec:
                _, ref = action_spec.rsplit("@", 1)
                if ref in {"main", "master", "HEAD"}:
                    findings.append(
                        _finding(
                            severity="error",
                            code="unpinned_action_ref",
                            file=rel,
                            line=idx,
                            message=f"Action `{action_spec}` is pinned to mutable branch ref `@{ref}`.",
                            remediation="Pin third-party actions to a full 40-character commit SHA.",
                        )
                    )
                elif not _HEX40_RE.match(ref):
                    findings.append(
                        _finding(
                            severity="warning",
                            code="unpinned_action_ref",
                            file=rel,
                            line=idx,
                            message=f"Action `{action_spec}` uses mutable ref `@{ref}` instead of a 40-char commit SHA.",
                            remediation="Pin third-party actions to a full 40-character commit SHA.",
                        )
                    )

        # Check pull_request_target + PR head checkout
        if (
            has_pr_target
            and pr_head_checkout_line is None
            and re.search(
                r"github\.event\.pull_request\.head\.(?:sha|ref)|github\.head_ref",
                stripped,
            )
        ):
            pr_head_checkout_line = idx

        # Check secret echo hazards in run lines
        if re.search(r"\b(?:echo|printf)\b.*\$\{\{\s*secrets\.[A-Za-z0-9_]+\s*\}\}", stripped):
            findings.append(
                _finding(
                    severity="error",
                    code="secret_echo_hazard",
                    file=rel,
                    line=idx,
                    message="Workflow prints `${{ secrets.* }}` via `echo`/`printf`.",
                    remediation="Never echo secrets to stdout/logs; pass them via `env:` and avoid printing them.",
                )
            )

    if in_jobs:
        _flush_job()

    if not has_top_level_permissions:
        findings.append(
            _finding(
                severity="warning",
                code="missing_top_level_permissions",
                file=rel,
                line=1,
                message="Workflow is missing a top-level `permissions:` block.",
                remediation="Add a top-level `permissions:` block (e.g. `permissions: { contents: read }`) for least privilege.",
            )
        )

    if has_pr_target and pr_head_checkout_line is not None:
        findings.append(
            _finding(
                severity="error",
                code="pull_request_target_checkout",
                file=rel,
                line=pr_head_checkout_line,
                message="Workflow uses `pull_request_target` with checkout of untrusted PR head ref/SHA.",
                remediation="Use `pull_request` trigger or avoid checking out/executing untrusted PR head code under `pull_request_target`.",
            )
        )

    return findings


def run_polyglot_ci_workflow_audit(repo_root: str | Path = ".") -> dict[str, Any]:
    """Pure-Python auditor for .github/workflows/*.yml and *.yaml."""
    started = time.perf_counter()
    root = Path(repo_root)
    wf_dir = root / ".github" / "workflows"
    workflows: list[Path] = []
    if wf_dir.is_dir():
        workflows = sorted(
            p for p in wf_dir.iterdir() if p.is_file() and p.suffix.lower() in {".yml", ".yaml"}
        )

    findings: list[dict[str, Any]] = []
    for wf in workflows:
        findings.extend(_audit_workflow_file(wf, root))

    metrics = {
        "workflows_scanned": len(workflows),
        "findings_count": len(findings),
    }
    summary = f"Audited {len(workflows)} GitHub Actions workflow(s); found {len(findings)} issue(s)."
    return _build_receipt(
        pack_id="polyglot-ci-workflow-audit",
        repo_root=root,
        findings=findings,
        metrics=metrics,
        summary=summary,
        started=started,
    )


# ---------------------------------------------------------------------------
# 4. polyglot-sql-migration-check
# ---------------------------------------------------------------------------


def _strip_sql_comments_preserve_lines(sql: str) -> str:
    """Replace -- and /* */ SQL comments with spaces while preserving line numbers."""
    out: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if in_single:
            out.append(ch)
            if ch == "'" and nxt == "'":
                out.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            out.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
            i += 1
            continue
        if ch == "-" and nxt == "-":
            while i < n and sql[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "/" and nxt == "*":
            out.append("  ")
            i += 2
            while i < n:
                if sql[i] == "*" and (i + 1 < n and sql[i + 1] == "/"):
                    out.append("  ")
                    i += 2
                    break
                out.append("\n" if sql[i] == "\n" else " ")
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _line_for_offset(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _audit_sql_file(path: Path, root: Path) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    rel = _rel_path(path, root)
    raw = path.read_text(encoding="utf-8", errors="replace")
    cleaned = _strip_sql_comments_preserve_lines(raw)

    # Split into statements by semicolon while keeping character offsets
    stmt_start = 0
    has_ddl_or_dml = False
    has_begin = bool(re.search(r"\b(?:BEGIN(?:\s+TRANSACTION)?|START\s+TRANSACTION)\b", cleaned, re.IGNORECASE))
    has_commit = bool(re.search(r"\bCOMMIT\b", cleaned, re.IGNORECASE))

    for part in re.finditer(r"[^;]+;?", cleaned):
        stmt = part.group(0)
        stmt_offset = part.start()
        stripped = stmt.strip()
        if not stripped:
            continue

        if re.search(
            r"\b(?:CREATE|ALTER|DROP|INSERT|UPDATE|DELETE|TRUNCATE)\b",
            stripped,
            re.IGNORECASE,
        ):
            has_ddl_or_dml = True

        # DROP TABLE without IF EXISTS
        for m in re.finditer(r"\bDROP\s+TABLE\b(?!\s+IF\s+EXISTS\b)", stmt, re.IGNORECASE):
            findings.append(
                _finding(
                    severity="error",
                    code="unguarded_drop_table",
                    file=rel,
                    line=_line_for_offset(cleaned, stmt_offset + m.start()),
                    message="Unguarded `DROP TABLE` without `IF EXISTS`.",
                    remediation="Use `DROP TABLE IF EXISTS` and verify data backup before dropping tables.",
                )
            )

        # DROP DATABASE / DROP SCHEMA
        for m in re.finditer(r"\bDROP\s+(?:DATABASE|SCHEMA)\b", stmt, re.IGNORECASE):
            findings.append(
                _finding(
                    severity="error",
                    code="destructive_drop_database_or_schema",
                    file=rel,
                    line=_line_for_offset(cleaned, stmt_offset + m.start()),
                    message=f"Destructive `{m.group(0).upper()}` statement detected.",
                    remediation="Remove destructive database/schema drops from automated migrations.",
                )
            )

        # TRUNCATE
        for m in re.finditer(r"\bTRUNCATE\b", stmt, re.IGNORECASE):
            findings.append(
                _finding(
                    severity="error",
                    code="destructive_truncate",
                    file=rel,
                    line=_line_for_offset(cleaned, stmt_offset + m.start()),
                    message="Destructive `TRUNCATE` statement detected.",
                    remediation="Avoid `TRUNCATE` in migrations or gate it behind explicit archival/backup steps.",
                )
            )

        # DELETE FROM without WHERE
        del_match = re.search(r"\bDELETE\s+FROM\b", stmt, re.IGNORECASE)
        if del_match and not re.search(r"\bWHERE\b", stmt[del_match.end() :], re.IGNORECASE):
            findings.append(
                _finding(
                    severity="error",
                    code="delete_without_where",
                    file=rel,
                    line=_line_for_offset(cleaned, stmt_offset + del_match.start()),
                    message="`DELETE FROM` statement without a `WHERE` clause.",
                    remediation="Add an explicit `WHERE` predicate to prevent full-table deletion.",
                )
            )

        # UPDATE ... SET without WHERE
        upd_match = re.search(r"\bUPDATE\s+\S+\s+SET\b", stmt, re.IGNORECASE)
        if upd_match and not re.search(r"\bWHERE\b", stmt[upd_match.end() :], re.IGNORECASE):
            findings.append(
                _finding(
                    severity="error",
                    code="update_without_where",
                    file=rel,
                    line=_line_for_offset(cleaned, stmt_offset + upd_match.start()),
                    message="`UPDATE ... SET` statement without a `WHERE` clause.",
                    remediation="Add an explicit `WHERE` predicate to prevent unintended full-table updates.",
                )
            )

        # ALTER TABLE ... DROP COLUMN
        for m in re.finditer(
            r"\bALTER\s+TABLE\b[^;]*\bDROP\s+COLUMN\b", stmt, re.IGNORECASE | re.DOTALL
        ):
            findings.append(
                _finding(
                    severity="warning",
                    code="alter_table_drop_column",
                    file=rel,
                    line=_line_for_offset(cleaned, stmt_offset + m.start()),
                    message="Data-loss warning: `ALTER TABLE ... DROP COLUMN` detected.",
                    remediation="Ensure expand-and-contract rollout and verify no live readers depend on the dropped column.",
                )
            )
        stmt_start = part.end()

    _ = stmt_start
    if has_ddl_or_dml and not (has_begin and has_commit):
        findings.append(
            _finding(
                severity="warning",
                code="missing_transaction_wrapper",
                file=rel,
                line=1,
                message="SQL migration contains DDL/DML without explicit `BEGIN`/`START TRANSACTION` and `COMMIT` wrapper.",
                remediation="Wrap migration statements in `BEGIN; ... COMMIT;` for atomic rollback on failure.",
            )
        )

    return findings


def run_polyglot_sql_migration_check(repo_root: str | Path = ".") -> dict[str, Any]:
    """Static safety auditor for SQL files and migrations."""
    started = time.perf_counter()
    root = Path(repo_root)
    sql_files = [p for p in _iter_files(root) if p.suffix.lower() == ".sql"]

    findings: list[dict[str, Any]] = []
    for sql_path in sql_files:
        findings.extend(_audit_sql_file(sql_path, root))

    metrics = {
        "sql_files_scanned": len(sql_files),
        "findings_count": len(findings),
    }
    summary = f"Audited {len(sql_files)} SQL file(s); found {len(findings)} issue(s)."
    return _build_receipt(
        pack_id="polyglot-sql-migration-check",
        repo_root=root,
        findings=findings,
        metrics=metrics,
        summary=summary,
        started=started,
    )


# ---------------------------------------------------------------------------
# 5. polyglot-web-bundle-audit
# ---------------------------------------------------------------------------


def _parse_jsonc(text: str) -> Any:
    """Parse JSONC (with // and /* */ comments and trailing commas) using stdlib only."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i < n:
                if text[i] == "*" and (i + 1 < n and text[i + 1] == "/"):
                    i += 2
                    break
                i += 1
            continue
        out.append(ch)
        i += 1
    no_comments = "".join(out)
    # Remove trailing commas before } or ]
    no_trailing = re.sub(r",\s*([}\]])", r"\1", no_comments)
    return json.loads(no_trailing)


def run_polyglot_web_bundle_audit(
    repo_root: str | Path = ".",
    *,
    max_image_bytes: int = 1_048_576,
) -> dict[str, Any]:
    """Audit frontend JS/TS projects for oversized images, tsconfig strictness, public env secrets, and duplicate lockfiles."""
    started = time.perf_counter()
    root = Path(repo_root)
    files = _iter_files(root)
    findings: list[dict[str, Any]] = []

    images_scanned = 0
    tsconfigs_scanned = 0
    lockfile_dirs: dict[Path, list[str]] = {}

    for path in files:
        rel = _rel_path(path, root)
        parts_lower = {part.lower() for part in path.relative_to(root).parts[:-1]}

        # 1. Oversized static images in public/assets/static
        if path.suffix.lower() in _IMAGE_EXTENSIONS and (parts_lower & _STATIC_ASSET_DIRS):
            images_scanned += 1
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            if size > max_image_bytes:
                findings.append(
                    _finding(
                        severity="warning",
                        code="oversized_static_image",
                        file=rel,
                        line=1,
                        message=f"Static image `{rel}` is {size:,} bytes (limit: {max_image_bytes:,} bytes).",
                        remediation="Compress or convert the image to WebP/AVIF to keep bundle/asset payloads lean.",
                    )
                )

        # 2. tsconfig.json strict mode
        if path.name == "tsconfig.json":
            tsconfigs_scanned += 1
            try:
                data = _parse_jsonc(path.read_text(encoding="utf-8", errors="replace"))
            except (json.JSONDecodeError, OSError, ValueError) as exc:
                findings.append(
                    _finding(
                        severity="warning",
                        code="tsconfig_parse_error",
                        file=rel,
                        line=1,
                        message=f"Could not parse tsconfig.json: {exc}",
                        remediation="Fix JSON/JSONC syntax in tsconfig.json.",
                    )
                )
            else:
                compiler_opts = data.get("compilerOptions") if isinstance(data, dict) else None
                if not isinstance(compiler_opts, dict) or compiler_opts.get("strict") is not True:
                    findings.append(
                        _finding(
                            severity="warning",
                            code="tsconfig_missing_strict",
                            file=rel,
                            line=1,
                            message='`tsconfig.json` is missing `"strict": true` in `compilerOptions`.',
                            remediation='Enable `"strict": true` under `compilerOptions` in tsconfig.json.',
                        )
                    )

        # 3. Duplicate lockfiles tracking
        if path.name in _LOCKFILE_NAMES:
            lockfile_dirs.setdefault(path.parent, []).append(path.name)

        # 4. Secret-looking NEXT_PUBLIC_ / VITE_ env references
        if path.name.startswith(".env") or path.suffix.lower() in _WEB_SOURCE_EXTENSIONS:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for idx, line in enumerate(text.splitlines(), start=1):
                for m in _PUBLIC_ENV_SECRET_RE.finditer(line):
                    findings.append(
                        _finding(
                            severity="error",
                            code="public_env_secret_exposure",
                            file=rel,
                            line=idx,
                            message=f"Client-exposed env variable `{m.group(0)}` looks like a secret.",
                            remediation="Remove the `NEXT_PUBLIC_`/`VITE_` prefix and keep secrets server-side only.",
                        )
                    )

    for lock_dir, names in sorted(lockfile_dirs.items()):
        if len(names) >= 2:
            rel_dir = _rel_path(lock_dir, root)
            joined = ", ".join(sorted(names))
            findings.append(
                _finding(
                    severity="warning",
                    code="duplicate_lockfiles",
                    file=rel_dir,
                    line=1,
                    message=f"Multiple JS lockfiles found in `{rel_dir}`: {joined}.",
                    remediation="Standardize on a single package manager and remove duplicate lockfiles.",
                )
            )

    metrics = {
        "images_scanned": images_scanned,
        "tsconfigs_scanned": tsconfigs_scanned,
        "lockfile_dirs_checked": len(lockfile_dirs),
        "findings_count": len(findings),
    }
    summary = (
        f"Audited web bundle ({images_scanned} static image(s), {tsconfigs_scanned} tsconfig(s)); "
        f"found {len(findings)} issue(s)."
    )
    return _build_receipt(
        pack_id="polyglot-web-bundle-audit",
        repo_root=root,
        findings=findings,
        metrics=metrics,
        summary=summary,
        started=started,
    )


# ---------------------------------------------------------------------------
# Registry & CLI
# ---------------------------------------------------------------------------

PACK_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "polyglot-go-verify": run_polyglot_go_verify,
    "polyglot-docker-lint": run_polyglot_docker_lint,
    "polyglot-ci-workflow-audit": run_polyglot_ci_workflow_audit,
    "polyglot-sql-migration-check": run_polyglot_sql_migration_check,
    "polyglot-web-bundle-audit": run_polyglot_web_bundle_audit,
}


def run_pack(pack_id: str, repo_root: str | Path = ".", **kwargs: Any) -> dict[str, Any]:
    """Run a registered polyglot SmartScript pack by ID."""
    handler = PACK_HANDLERS.get(pack_id)
    if handler is None:
        raise KeyError(
            f"Unknown polyglot pack {pack_id!r}. Available: {', '.join(sorted(PACK_HANDLERS))}"
        )
    return handler(repo_root, **kwargs)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for running polyglot SmartScript packs."""
    parser = argparse.ArgumentParser(
        prog="polyglot_packs",
        description="Run deterministic $0 polyglot stack & infra auditor SmartScripts.",
    )
    parser.add_argument("--list", action="store_true", help="List available polyglot pack IDs.")
    parser.add_argument("--pack", type=str, help="Run a single pack by ID.")
    parser.add_argument("--all", action="store_true", help="Run all polyglot packs.")
    parser.add_argument("--repo-root", type=str, default=".", help="Target repository root.")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON receipts.")
    parser.add_argument("--markdown", action="store_true", help="Output Markdown reports.")
    args = parser.parse_args(argv)

    if args.list:
        for pid in sorted(PACK_HANDLERS):
            print(pid)
        return 0

    if args.pack:
        if args.pack not in PACK_HANDLERS:
            print(f"Unknown pack: {args.pack}", file=sys.stderr)
            return 2
        receipt = run_pack(args.pack, args.repo_root)
        if args.markdown and not args.as_json:
            print(receipt["markdown"])
        else:
            print(json.dumps(receipt, indent=2))
        return 0 if receipt["ok"] else 1

    if args.all:
        receipts = [run_pack(pid, args.repo_root) for pid in PACK_HANDLERS]
        if args.markdown and not args.as_json:
            print("\n---\n".join(r["markdown"] for r in receipts))
        else:
            print(json.dumps(receipts, indent=2))
        return 0 if all(r["ok"] for r in receipts) else 1

    parser.print_help()
    return 0


__all__ = [
    "CATEGORY",
    "COST_TIER",
    "PACK_HANDLERS",
    "main",
    "run_pack",
    "run_polyglot_ci_workflow_audit",
    "run_polyglot_docker_lint",
    "run_polyglot_go_verify",
    "run_polyglot_sql_migration_check",
    "run_polyglot_web_bundle_audit",
]


if __name__ == "__main__":
    raise SystemExit(main())
