"""Zero-trust policy gate for co-swarm contributions.

Pure-stdlib Python 3.10+ API and CLI that reuses ``fractalpus.oss_shield``
via ``scripts._sibling_loader`` and enforces:
1. OSS Shield scanning (diff, paths, optional metadata) and verdict aggregation
2. Forbidden path access checks (secrets, keys, credentials, env files)
3. Unapproved dependency and workflow/hook escalation checks
4. Runtime import-path mutation checks on added unified-diff lines
5. Disjoint file ownership checks against active lanes
"""

from __future__ import annotations

import argparse
import fnmatch
import importlib.util
import json
import re
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping


def _load_sibling_loader() -> Any:
    try:
        from . import _sibling_loader as loader  # type: ignore[no-redef]

        return loader
    except ImportError:
        pass

    loader_path = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
    key = "scripts._sibling_loader"
    existing = sys.modules.get(key)
    if existing is not None:
        return existing

    spec = importlib.util.spec_from_file_location(key, loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load _sibling_loader from {loader_path}")

    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(key, None)
        raise
    return module


_SIBLING_LOADER = _load_sibling_loader()
_OSS_SHIELD = _SIBLING_LOADER.load_sibling_module(
    "oss_shield",
    base_dir=Path(__file__).resolve().parent.parent / "fractalpus",
    cache_name="fractalpus.oss_shield",
)

ShieldFinding = _OSS_SHIELD.ShieldFinding
VERDICT_ALLOW = _OSS_SHIELD.VERDICT_ALLOW
VERDICT_BLOCK = _OSS_SHIELD.VERDICT_BLOCK
VERDICT_REVIEW_REQUIRED = _OSS_SHIELD.VERDICT_REVIEW_REQUIRED
evaluate_verdict = _OSS_SHIELD.evaluate_verdict
scan_diff = _OSS_SHIELD.scan_diff
scan_metadata = _OSS_SHIELD.scan_metadata
scan_paths = _OSS_SHIELD.scan_paths

_FORBIDDEN_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519*",
    "credentials*",
    "secrets*",
    "*.p12",
    "*.pfx",
)

_DEPENDENCY_PATTERNS: tuple[str, ...] = (
    "pyproject.toml",
    "requirements*.txt",
    "package.json",
    "package-lock.json",
    "poetry.lock",
    "uv.lock",
    "Pipfile*",
)

_WORKFLOW_PATTERNS: tuple[str, ...] = (
    ".github/workflows/*",
    ".github/workflows/**",
    "hooks/*",
    "hooks/**",
)

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

# Built at runtime to avoid triggering self-scans for literal mutation patterns.
_PATH_MUTATION_RE = re.compile(
    r"\b"
    + "sys"
    + r"\."
    + "path"
    + r"(?:\s*\.\s*(?:"
    + "insert"
    + r"|"
    + "append"
    + r")\s*\(|\s*\[\s*0\s*\]\s*=(?!=))"
)


def _normalize_posix_path(raw: str) -> str:
    """Normalize a repository-relative path to POSIX form."""
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        return ""
    return PurePosixPath(cleaned).as_posix()


def _make_finding(
    *,
    code: str,
    severity: str,
    path: str,
    message: str,
    source: str,
    line: int | None = None,
) -> dict[str, Any]:
    return {
        "code": code,
        "severity": severity,
        "path": path,
        "message": message,
        "source": source,
        "line": line,
    }


def _map_shield_severity(severity: str) -> str:
    upper = severity.upper()
    if upper == "BLOCK":
        return "block"
    if upper in ("HIGH", "MEDIUM"):
        return "warn"
    return "info"


def _map_shield_verdict(verdict: str) -> str:
    if verdict == VERDICT_BLOCK:
        return "block"
    if verdict == VERDICT_REVIEW_REQUIRED:
        return "warn"
    return "allow"


def _combine_verdicts(verdicts: Iterable[str]) -> str:
    rank = {"allow": 0, "warn": 1, "block": 2}
    best = "allow"
    for v in verdicts:
        if rank.get(v, 0) > rank[best]:
            best = v
    return best


def extract_diff_paths(diff_text: str) -> list[str]:
    """Extract sorted unique normalized file paths touched by a unified diff."""
    paths: set[str] = set()
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                for raw_part, prefix in ((parts[2], "a/"), (parts[3], "b/")):
                    if raw_part == "/dev/null":
                        continue
                    candidate = raw_part[2:] if raw_part.startswith(prefix) else raw_part
                    norm = _normalize_posix_path(candidate)
                    if norm:
                        paths.add(norm)
        elif line.startswith("--- "):
            source = line[4:].strip()
            if source != "/dev/null":
                if source.startswith("a/"):
                    source = source[2:]
                norm = _normalize_posix_path(source)
                if norm:
                    paths.add(norm)
        elif line.startswith("+++ "):
            target = line[4:].strip()
            if target != "/dev/null":
                if target.startswith("b/"):
                    target = target[2:]
                norm = _normalize_posix_path(target)
                if norm:
                    paths.add(norm)
    return sorted(paths)


def _scan_diff_for_path_mutations(diff_text: str) -> list[dict[str, Any]]:
    """Scan added lines in a unified diff for runtime import-path mutations."""
    findings: list[dict[str, Any]] = []
    current_path = "diff"
    new_line_no = 0

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                b_path = parts[3]
                if b_path.startswith("b/"):
                    b_path = b_path[2:]
                current_path = _normalize_posix_path(b_path) or "diff"
            continue
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target != "/dev/null":
                if target.startswith("b/"):
                    target = target[2:]
                current_path = _normalize_posix_path(target) or current_path
            continue
        match = _HUNK_RE.match(line)
        if match:
            new_line_no = int(match.group(1))
            continue
        if line.startswith("+") and not line.startswith("+++"):
            added_text = line[1:]
            if _PATH_MUTATION_RE.search(added_text):
                findings.append(
                    _make_finding(
                        code="SYS_PATH_MUTATION",
                        severity="block",
                        path=current_path,
                        message="Added line mutates module search path at runtime.",
                        source="diff",
                        line=new_line_no if new_line_no > 0 else None,
                    )
                )
            new_line_no += 1
        elif line.startswith(" "):
            new_line_no += 1

    return findings


def _matches_any(path: str, patterns: tuple[str, ...], *, check_basename: bool = False) -> bool:
    basename = PurePosixPath(path).name
    for pat in patterns:
        if fnmatch.fnmatch(path, pat):
            return True
        if check_basename and fnmatch.fnmatch(basename, pat):
            return True
    return False


def _collect_reason_codes(findings: Iterable[Mapping[str, Any]]) -> list[str]:
    codes: set[str] = set()
    for item in findings:
        if item.get("severity") in ("block", "warn"):
            code = str(item.get("code", "")).strip()
            if code:
                codes.add(code)
    return sorted(codes)


def run_policy_check(
    *,
    diff_text: str = "",
    files: Iterable[str] | None = None,
    metadata: Mapping[str, Any] | None = None,
    active_lanes: Mapping[str, Iterable[str]] | None = None,
    allow_dep_escalation: bool = False,
    allow_workflow_escalation: bool = False,
    escalation_mode: str = "block",
    allowed_escalations: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Run all zero-trust policy checks and return a structured verdict dict."""
    if escalation_mode not in ("block", "warn"):
        raise ValueError(f"Invalid escalation_mode: {escalation_mode!r}")

    checked_set: set[str] = set()
    if files:
        for raw in files:
            norm = _normalize_posix_path(str(raw))
            if norm:
                checked_set.add(norm)
    if diff_text:
        for path in extract_diff_paths(diff_text):
            checked_set.add(path)
    checked_files = sorted(checked_set)

    # 1. OSS Shield reuse
    shield_findings: list[ShieldFinding] = []
    sensitive_paths: list[str] = []

    if diff_text:
        df, ds = scan_diff(diff_text)
        shield_findings.extend(df)
        sensitive_paths.extend(ds)
    if checked_files:
        pf, ps = scan_paths(checked_files)
        shield_findings.extend(pf)
        sensitive_paths.extend(ps)
    if metadata is not None:
        mf, ms = scan_metadata(metadata)
        shield_findings.extend(mf)
        sensitive_paths.extend(ms)

    risk_verdict = evaluate_verdict(shield_findings, sensitive_paths)
    oss_verdict_str = str(risk_verdict.verdict)

    findings: list[dict[str, Any]] = []
    for sf in risk_verdict.findings:
        findings.append(
            _make_finding(
                code=f"OSS_SHIELD_{sf.rule_id}",
                severity=_map_shield_severity(sf.severity),
                path=sf.source,
                message=sf.message,
                source="oss_shield",
                line=sf.line,
            )
        )

    # Escalation allowances
    allowed_set = {str(item).strip().lower() for item in (allowed_escalations or ())}
    dep_allowed = allow_dep_escalation or bool(allowed_set & {"dep", "dependency"})
    workflow_allowed = allow_workflow_escalation or bool(allowed_set & {"workflow", "hooks"})

    # 2. Forbidden paths & 3. Unapproved escalations
    for path in checked_files:
        if _matches_any(path, _FORBIDDEN_PATTERNS, check_basename=True):
            findings.append(
                _make_finding(
                    code="FORBIDDEN_PATH",
                    severity="block",
                    path=path,
                    message=f"Access to forbidden sensitive path is not allowed: {path}",
                    source="policy",
                    line=None,
                )
            )
        if not dep_allowed and _matches_any(path, _DEPENDENCY_PATTERNS, check_basename=True):
            findings.append(
                _make_finding(
                    code="DEPENDENCY_ESCALATION",
                    severity=escalation_mode,
                    path=path,
                    message=f"Unapproved dependency file modification: {path}",
                    source="policy",
                    line=None,
                )
            )
        if not workflow_allowed and _matches_any(path, _WORKFLOW_PATTERNS, check_basename=False):
            findings.append(
                _make_finding(
                    code="WORKFLOW_ESCALATION",
                    severity=escalation_mode,
                    path=path,
                    message=f"Unapproved workflow or hook modification: {path}",
                    source="policy",
                    line=None,
                )
            )

    # 4. Runtime import-path mutations in added diff lines
    if diff_text:
        findings.extend(_scan_diff_for_path_mutations(diff_text))

    # 5. Disjoint file ownership vs active lanes
    if active_lanes:
        materialized_lanes = {
            lane_name: tuple(patterns) for lane_name, patterns in active_lanes.items()
        }
        for path in checked_files:
            for lane_name, patterns in materialized_lanes.items():
                for raw_pat in patterns:
                    norm_pat = _normalize_posix_path(str(raw_pat))
                    if norm_pat and fnmatch.fnmatch(path, norm_pat):
                        findings.append(
                            _make_finding(
                                code="LANE_OWNERSHIP_OVERLAP",
                                severity="block",
                                path=path,
                                message=(
                                    f"File '{path}' overlaps active lane '{lane_name}' "
                                    f"(pattern '{norm_pat}')."
                                ),
                                source="ownership",
                                line=None,
                            )
                        )

    verdict_candidates = [_map_shield_verdict(oss_verdict_str)]
    for item in findings:
        sev = item.get("severity")
        if sev == "block":
            verdict_candidates.append("block")
        elif sev == "warn":
            verdict_candidates.append("warn")

    final_verdict = _combine_verdicts(verdict_candidates)
    reason_codes = _collect_reason_codes(findings)

    return {
        "verdict": final_verdict,
        "reason_codes": reason_codes,
        "findings": findings,
        "checked_files": checked_files,
        "oss_shield_verdict": oss_verdict_str,
    }


def _load_json_file(path_str: str, label: str) -> Any:
    path = Path(path_str)
    if not path.is_file():
        raise ValueError(f"{label} not found: {path_str}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Failed to read valid JSON from {label} ({path_str}): {exc}") from exc


def _build_error_result(message: str) -> dict[str, Any]:
    return {
        "verdict": "block",
        "reason_codes": ["INPUT_ERROR"],
        "findings": [
            _make_finding(
                code="INPUT_ERROR",
                severity="block",
                path="",
                message=message,
                source="cli",
                line=None,
            )
        ],
        "checked_files": [],
        "oss_shield_verdict": "ERROR",
    }


def _emit_result(result: Mapping[str, Any], output_json: str | None = None) -> None:
    rendered = json.dumps(result, indent=2)
    if output_json:
        out_path = Path(output_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Zero-trust policy gate for co-swarm contributions."
    )
    parser.add_argument("--diff-file", help="Path to unified diff file, or '-' for stdin.")
    parser.add_argument("--files-json", help="Path to JSON file listing changed file paths.")
    parser.add_argument(
        "--files",
        nargs="+",
        help="Changed file paths (space- or comma-separated).",
    )
    parser.add_argument("--metadata-json", help="Path to JSON file with PR/commit metadata.")
    parser.add_argument(
        "--active-lanes-json",
        help="Path to JSON mapping lane_name -> list of owned file paths/globs.",
    )
    parser.add_argument(
        "--allow-dep-escalation",
        action="store_true",
        help="Allow modifications to dependency manifest/lock files.",
    )
    parser.add_argument(
        "--allow-workflow-escalation",
        action="store_true",
        help="Allow modifications to .github/workflows/** and hooks/**.",
    )
    parser.add_argument(
        "--escalation-mode",
        choices=("block", "warn"),
        default="block",
        help="Severity for unapproved dependency/workflow escalations (default: block).",
    )
    parser.add_argument(
        "--fail-on-warn",
        action="store_true",
        help="Exit 1 instead of 0 when the verdict is 'warn'.",
    )
    parser.add_argument(
        "--manifest-json",
        help="Path to JSON manifest with optional allowed_escalations and active_lanes.",
    )
    parser.add_argument(
        "--output-json",
        help="Optional path to write the JSON verdict output in addition to stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        diff_text = ""
        if args.diff_file:
            if args.diff_file == "-":
                diff_text = sys.stdin.read()
            else:
                diff_path = Path(args.diff_file)
                if not diff_path.is_file():
                    raise ValueError(f"Diff file not found: {args.diff_file}")
                diff_text = diff_path.read_text(encoding="utf-8", errors="replace")

        files: list[str] = []
        if args.files_json:
            loaded_files = _load_json_file(args.files_json, "files-json")
            if not isinstance(loaded_files, list) or not all(isinstance(x, str) for x in loaded_files):
                raise ValueError("files-json must be a JSON array of strings.")
            files.extend(loaded_files)

        if args.files:
            for item in args.files:
                files.extend(part.strip() for part in item.split(",") if part.strip())

        metadata: Mapping[str, Any] | None = None
        if args.metadata_json:
            loaded_meta = _load_json_file(args.metadata_json, "metadata-json")
            if not isinstance(loaded_meta, dict):
                raise ValueError("metadata-json must be a JSON object.")
            metadata = loaded_meta

        allowed_escalations: list[str] = []
        active_lanes: dict[str, list[str]] = {}

        if args.manifest_json:
            manifest = _load_json_file(args.manifest_json, "manifest-json")
            if not isinstance(manifest, dict):
                raise ValueError("manifest-json must be a JSON object.")
            raw_allowed = manifest.get("allowed_escalations")
            if raw_allowed is not None:
                if not isinstance(raw_allowed, list) or not all(isinstance(x, str) for x in raw_allowed):
                    raise ValueError("manifest allowed_escalations must be a list of strings.")
                allowed_escalations.extend(raw_allowed)
            raw_lanes = manifest.get("active_lanes")
            if raw_lanes is not None:
                if not isinstance(raw_lanes, dict):
                    raise ValueError("manifest active_lanes must be a JSON object.")
                for k, v in raw_lanes.items():
                    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                        raise ValueError(f"manifest active_lanes[{k!r}] must be a list of strings.")
                    active_lanes[str(k)] = list(v)

        if args.active_lanes_json:
            loaded_lanes = _load_json_file(args.active_lanes_json, "active-lanes-json")
            if not isinstance(loaded_lanes, dict):
                raise ValueError("active-lanes-json must be a JSON object.")
            for k, v in loaded_lanes.items():
                if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                    raise ValueError(f"active-lanes-json[{k!r}] must be a list of strings.")
                active_lanes[str(k)] = list(v)

        if not (args.diff_file or args.files_json or args.files or args.metadata_json):
            raise ValueError(
                "No contribution inputs supplied; provide --diff-file, --files, --files-json, or --metadata-json."
            )

        result = run_policy_check(
            diff_text=diff_text,
            files=files,
            metadata=metadata,
            active_lanes=active_lanes or None,
            allow_dep_escalation=args.allow_dep_escalation,
            allow_workflow_escalation=args.allow_workflow_escalation,
            escalation_mode=args.escalation_mode,
            allowed_escalations=allowed_escalations,
        )
    except Exception as exc:
        err_result = _build_error_result(str(exc))
        _emit_result(err_result, args.output_json)
        return 2

    _emit_result(result, args.output_json)

    verdict = result["verdict"]
    if verdict == "block":
        return 2
    if verdict == "warn" and args.fail_on_warn:
        return 1
    return 0


__all__ = [
    "extract_diff_paths",
    "main",
    "run_policy_check",
]


if __name__ == "__main__":
    raise SystemExit(main())
