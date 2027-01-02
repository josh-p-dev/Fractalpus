"""CI anti-drift gate blocking app-specific overfitting in Ghost Hands and Docker.

Rules enforced with zero allowlist exceptions:
1. ``forbidden_app_name``: Forbidden app-specific names in relative paths/names
   or text file contents under ``fractalpus/ghost_hands/`` and ``docker/``.
2. ``hardcoded_click_coords``: Hardcoded static integer ``(x, y)`` click
   coordinate tables/maps in Python files under ``fractalpus/ghost_hands/``.
3. ``disallowed_dockerfile``: Any Dockerfile under ``docker/`` other than the
   generic ``docker/ghost_seat/Dockerfile``.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

try:
    from scripts import _quality_gate_cli
except ImportError:
    import _quality_gate_cli  # type: ignore[no-redef]

SKIP_DIRS = frozenset({"__pycache__", ".git"})

FORBIDDEN_APP_NAMES = (
    "blender",
    "lmms",
    "reaper",
    "polyhaven",
    "photoshop",
    "audacity",
    "gimp",
    "davinci",
    "premiere",
    "ableton",
    "flstudio",
    "cubase",
    "maya",
    "houdini",
    "zbrush",
)

FORBIDDEN_APP_RE = re.compile(
    r"(?<![a-z0-9])(" + "|".join(FORBIDDEN_APP_NAMES) + r")(?![a-z0-9])",
    re.IGNORECASE,
)

CLICK_NAME_TOKENS = (
    "click",
    "coord",
    "point",
    "pos",
    "button",
    "target",
    "ui",
    "widget",
    "menu",
    "toolbar",
    "slot",
    "region",
    "hitbox",
    "anchor",
    "hotspot",
    "tab",
    "icon",
    "dialog",
    "panel",
)

CLICK_LIST_NAME_TOKENS = (
    "click",
    "coord",
    "point",
    "pos",
    "button",
    "target",
    "ui",
    "widget",
    "menu",
    "toolbar",
    "slot",
    "region",
    "hitbox",
    "anchor",
    "hotspot",
)

SAFE_NAME_TOKENS = (
    "resolution",
    "size",
    "dim",
    "aspect",
    "ratio",
    "color",
    "rgb",
    "version",
    "range",
    "bounds",
    "dpi",
)

ALLOWED_DOCKERFILE = "docker/ghost_seat/Dockerfile"


def _make_violation(rel_path: str, line: int, rule: str, detail: str) -> dict[str, Any]:
    return {
        "file": rel_path,
        "line": line,
        "rule": rule,
        "detail": detail,
    }


def _iter_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        files.append(path)
    return files


def _read_text_if_nonbinary(path: Path) -> str | None:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _is_dockerfile(path: Path) -> bool:
    name_lower = path.name.lower()
    return name_lower.startswith("dockerfile") or name_lower.endswith(".dockerfile")


def _is_int_literal(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
        return True
    return (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, (ast.UAdd, ast.USub))
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, int)
        and not isinstance(node.operand.value, bool)
    )


def _is_two_int_pair(node: ast.AST) -> bool:
    return (
        isinstance(node, (ast.Tuple, ast.List))
        and len(node.elts) == 2
        and _is_int_literal(node.elts[0])
        and _is_int_literal(node.elts[1])
    )


def _has_token(text: str, tokens: tuple[str, ...]) -> bool:
    lower = text.lower()
    return any(tok in lower for tok in tokens)


def _is_safe_name(name: str) -> bool:
    return _has_token(name, SAFE_NAME_TOKENS)


def _target_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _check_click_coords_value(
    rel_path: str,
    target: str,
    value: ast.AST,
    lineno: int,
    violations: list[dict[str, Any]],
) -> None:
    if _is_safe_name(target):
        return

    if isinstance(value, ast.Dict):
        target_is_click = _has_token(target, CLICK_NAME_TOKENS)
        for key, val in zip(value.keys, value.values, strict=False):
            if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                continue
            if not _is_two_int_pair(val):
                continue
            key_str = key.value
            if _is_safe_name(key_str):
                continue
            if target_is_click or _has_token(key_str, CLICK_NAME_TOKENS):
                violations.append(
                    _make_violation(
                        rel_path,
                        getattr(val, "lineno", lineno),
                        "hardcoded_click_coords",
                        f"hardcoded coordinate mapping '{target}[{key_str!r}]'",
                    )
                )
        return

    if isinstance(value, (ast.List, ast.Tuple)):
        if not _has_token(target, CLICK_LIST_NAME_TOKENS):
            return
        pair_count = sum(1 for elt in value.elts if _is_two_int_pair(elt))
        if pair_count >= 2:
            violations.append(
                _make_violation(
                    rel_path,
                    getattr(value, "lineno", lineno),
                    "hardcoded_click_coords",
                    f"hardcoded coordinate sequence '{target}' with {pair_count} (x, y) pairs",
                )
            )


def _scan_click_coords(rel_path: str, text: str, violations: list[dict[str, Any]]) -> None:
    try:
        tree = ast.parse(text, filename=rel_path)
    except SyntaxError:
        return

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and node.value is not None:
            for tgt in node.targets:
                name = _target_name(tgt)
                if name:
                    _check_click_coords_value(rel_path, name, node.value, node.lineno, violations)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            name = _target_name(node.target)
            if name:
                _check_click_coords_value(rel_path, name, node.value, node.lineno, violations)


def _flatten_changed_files(raw_groups: list[list[str]] | None) -> list[str]:
    if not raw_groups:
        return []
    result: list[str] = []
    for group in raw_groups:
        for item in group:
            for part in item.split(","):
                stripped = part.strip()
                if stripped:
                    result.append(stripped)
    return result


def _git_diff_files(repo_root: Path, base: str) -> list[str]:
    """Return changed file paths (relative to ``repo_root``) via ``git diff``."""
    candidates = [base]
    if base == "origin/main":
        candidates.append("HEAD")
    for ref in candidates:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "diff", "--name-only", "--diff-filter=ACMR", ref],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return []


def _resolve_target_files(
    repo_root: Path,
    changed_files: list[str],
    scan_prefixes: tuple[str, ...],
) -> list[Path]:
    """Resolve and filter explicit/diff file paths against ``scan_prefixes``."""
    root_resolved = repo_root.resolve()
    seen: set[Path] = set()
    resolved: list[Path] = []
    for raw in changed_files:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = root_resolved / candidate
        try:
            file_path = candidate.resolve()
            rel_path = file_path.relative_to(root_resolved).as_posix()
        except (OSError, ValueError):
            continue
        if any(part in SKIP_DIRS for part in Path(rel_path).parts):
            continue
        if not any(rel_path.startswith(prefix) for prefix in scan_prefixes):
            continue
        if not file_path.is_file() or file_path in seen:
            continue
        seen.add(file_path)
        resolved.append(file_path)
    return sorted(resolved)


def _scan_file(repo_root: Path, file_path: Path, violations: list[dict[str, Any]]) -> None:
    rel_path = file_path.relative_to(repo_root).as_posix()

    # Rule 1a: Forbidden app-specific names in relative file paths/names
    path_match = FORBIDDEN_APP_RE.search(rel_path)
    if path_match:
        violations.append(
            _make_violation(
                rel_path,
                0,
                "forbidden_app_name",
                f"forbidden app name '{path_match.group(0)}' in path",
            )
        )

    # Rule 3: App-specific Dockerfiles under docker/
    if rel_path.startswith("docker/") and _is_dockerfile(file_path) and rel_path != ALLOWED_DOCKERFILE:
        violations.append(
            _make_violation(
                rel_path,
                0,
                "disallowed_dockerfile",
                f"only '{ALLOWED_DOCKERFILE}' is allowed under docker/",
            )
        )

    text = _read_text_if_nonbinary(file_path)
    if text is None:
        return

    # Rule 1b: Forbidden app-specific names in file contents
    for lineno, line in enumerate(text.splitlines(), start=1):
        match = FORBIDDEN_APP_RE.search(line)
        if match:
            violations.append(
                _make_violation(
                    rel_path,
                    lineno,
                    "forbidden_app_name",
                    f"forbidden app name '{match.group(0)}' in content",
                )
            )

    # Rule 2: Hardcoded (x, y) click coordinate tables under fractalpus/ghost_hands/
    if rel_path.startswith("fractalpus/ghost_hands/") and file_path.suffix == ".py":
        _scan_click_coords(rel_path, text, violations)


def scan_repo(repo_root: Path, changed_files: list[str] | None = None) -> list[dict[str, Any]]:
    """Scan ``fractalpus/ghost_hands/`` and ``docker/`` under ``repo_root``.

    When ``changed_files`` is not ``None``, scan only those files (still
    restricted to the gate's scan roots and preserving all rules).
    """
    violations: list[dict[str, Any]] = []
    if changed_files is not None:
        scan_prefixes = ("fractalpus/ghost_hands/", "docker/")
        for file_path in _resolve_target_files(repo_root, changed_files, scan_prefixes):
            _scan_file(repo_root, file_path, violations)
        return violations

    scan_roots = (
        repo_root / "fractalpus" / "ghost_hands",
        repo_root / "docker",
    )

    for scan_root in scan_roots:
        for file_path in _iter_files(scan_root):
            _scan_file(repo_root, file_path, violations)

    return violations


def _build_report(repo_root: Path, violations: list[dict[str, Any]]) -> dict[str, Any]:
    by_rule: dict[str, int] = {}
    for v in violations:
        rule = v["rule"]
        by_rule[rule] = by_rule.get(rule, 0) + 1
    return {
        "ok": len(violations) == 0,
        "repo_root": str(repo_root),
        "counts": {
            "total": len(violations),
            "by_rule": by_rule,
        },
        "violations": violations,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Anti-app-overfitting CI gate.")
    _quality_gate_cli.add_common_gate_args(
        parser,
        default_repo_root=Path(__file__).resolve().parent.parent,
        repo_root_type=Path,
        json_dest="as_json",
        changed_files_action="append",
    )
    parser.add_argument(
        "--git-diff",
        "--changed-only",
        dest="git_diff",
        action="store_true",
        help="Scan only files changed according to git diff against --base / --base-ref.",
    )
    parser.add_argument(
        "--base",
        "--base-ref",
        dest="base",
        default="origin/main",
        help="Git base ref for --git-diff / --changed-only (defaults to origin/main, falling back to HEAD).",
    )
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    changed_files: list[str] | None = None
    base_explicitly_set = any(
        arg in {"--base", "--base-ref"} or arg.startswith(("--base=", "--base-ref="))
        for arg in (argv if argv is not None else sys.argv[1:])
    )
    if args.changed_files is not None or args.git_diff or base_explicitly_set:
        changed_files = _flatten_changed_files(args.changed_files)
        if args.git_diff or base_explicitly_set:
            changed_files.extend(_git_diff_files(repo_root, args.base))
    violations = scan_repo(repo_root, changed_files=changed_files)

    if args.as_json:
        print(json.dumps(_build_report(repo_root, violations), indent=2))
    elif violations:
        for v in violations:
            print(f"{v['file']}:{v['line']}: {v['rule']}: {v['detail']}")
    else:
        print("OK: anti_app_overfit_gate passed")

    return 0 if not violations else 1


if __name__ == "__main__":
    sys.exit(main())
