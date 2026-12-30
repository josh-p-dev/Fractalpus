"""Deterministic $0 peer-review antibodies miner and pre-PR gate.

Compiles HOLD receipts from peer/astra reviews into structured antibody rules
and runs fast, AST- and diff-scoped checks with zero LLM cost before opening PRs.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_ANTIBODIES_REL_PATH = Path(".ops/review_antibodies.json")

RULE_DEAD_UNIMPORTED_MODULE = "ab-dead-unimported-module"
RULE_HOLLOW_MOCK_TESTS = "ab-hollow-mock-tests"
RULE_MISSING_ALLOWLIST_WIRING = "ab-missing-allowlist-wiring"

PATTERN_DEAD_UNIMPORTED_MODULE = "dead_unimported_module"
PATTERN_HOLLOW_MOCK_TESTS = "hollow_mock_tests"
PATTERN_MISSING_ALLOWLIST_WIRING = "missing_allowlist_wiring"

_DEFAULT_RECEIPT_DIRS = (
    Path(".ops/peer_reviews"),
    Path(".ops/astra_reviews"),
)

_ALLOWLIST_CANDIDATES = (
    Path("hooks/hook_dispatcher.py"),
    Path("fractalpus/allowlist.py"),
    Path("allowlist.json"),
    Path("fractalpus.config.json"),
)

_ALLOWLIST_VAR_NAMES = frozenset({"HOOK_NAME", "GUARD_NAME", "ALLOWLIST_KEY"})

_PATTERN_KEYWORDS: dict[str, tuple[str, ...]] = {
    PATTERN_DEAD_UNIMPORTED_MODULE: (
        "unimported",
        "dead module",
        "orphan module",
        "never imported",
        "not imported",
        "unused module",
        "unreachable module",
        "no caller",
        "unwired module",
    ),
    PATTERN_HOLLOW_MOCK_TESTS: (
        "hollow mock",
        "mock-only",
        "mock only",
        "tautological test",
        "assert_called",
        "magicmock",
        "mocks out the",
        "patches out",
        "fake test",
        "hollow test",
    ),
    PATTERN_MISSING_ALLOWLIST_WIRING: (
        "allowlist",
        "hook_dispatcher",
        "not registered",
        "missing registration",
        "missing wiring",
        "not wired",
        "unregistered hook",
        "guard_name",
        "hook_name",
    ),
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class AntibodyRule:
    """A compiled peer-review antibody rule."""

    rule_id: str
    pattern_kind: str
    title: str
    description: str
    severity: str
    occurrence_count: int
    provenance: list[dict[str, Any]]
    compiled_utc: str
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AntibodyFinding:
    """A single finding emitted by the pre-PR antibody gate."""

    rule_id: str
    pattern_kind: str
    file_path: str
    line: int | None
    message: str
    severity: str = "error"
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AntibodyGateResult:
    """Aggregate result returned by ``run_pre_pr_antibodies``."""

    ok: bool
    findings: list[AntibodyFinding]
    rules_evaluated: list[str]
    changed_files: list[str]
    elapsed_ms: float
    cost_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "findings": [f.to_dict() for f in self.findings],
            "rules_evaluated": list(self.rules_evaluated),
            "changed_files": list(self.changed_files),
            "elapsed_ms": self.elapsed_ms,
            "cost_usd": self.cost_usd,
        }


def _builtin_rules(compiled_utc: str | None = None) -> list[AntibodyRule]:
    ts = compiled_utc or _utc_now_iso()
    return [
        AntibodyRule(
            rule_id=RULE_DEAD_UNIMPORTED_MODULE,
            pattern_kind=PATTERN_DEAD_UNIMPORTED_MODULE,
            title="Dead / unimported production module",
            description=(
                "Flags newly added or changed Python modules under fractalpus/ or hooks/ "
                "that are never imported or referenced by any other production file."
            ),
            severity="error",
            occurrence_count=0,
            provenance=[],
            compiled_utc=ts,
            enabled=True,
        ),
        AntibodyRule(
            rule_id=RULE_HOLLOW_MOCK_TESTS,
            pattern_kind=PATTERN_HOLLOW_MOCK_TESTS,
            title="Hollow mock-only test",
            description=(
                "Flags test functions that rely solely on Mock/MagicMock/patch assertions "
                "without exercising real production code, or patch out their own target."
            ),
            severity="error",
            occurrence_count=0,
            provenance=[],
            compiled_utc=ts,
            enabled=True,
        ),
        AntibodyRule(
            rule_id=RULE_MISSING_ALLOWLIST_WIRING,
            pattern_kind=PATTERN_MISSING_ALLOWLIST_WIRING,
            title="Missing allowlist / dispatcher wiring",
            description=(
                "Flags HOOK_NAME, GUARD_NAME, or ALLOWLIST_KEY declarations that are not "
                "registered in the repository's allowlist or hook dispatcher files."
            ),
            severity="error",
            occurrence_count=0,
            provenance=[],
            compiled_utc=ts,
            enabled=True,
        ),
    ]


def _extract_receipt_text(receipt: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in (
        "verdict",
        "decision",
        "status",
        "summary",
        "reason",
        "notes",
        "body",
        "message",
    ):
        val = receipt.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    for list_key in ("findings", "reasons", "issues", "defects", "blockers"):
        val = receipt.get(list_key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict):
                    parts.append(json.dumps(item, ensure_ascii=False))
    if not parts:
        parts.append(json.dumps(receipt, ensure_ascii=False))
    return "\n".join(parts)


def _is_hold_receipt(receipt: dict[str, Any]) -> bool:
    for key in ("verdict", "decision", "status"):
        val = receipt.get(key)
        if isinstance(val, str) and val.strip().upper() == "HOLD":
            return True
    text = _extract_receipt_text(receipt)
    return bool(re.search(r"\bHOLD\b", text, flags=re.IGNORECASE))


def _classify_hold_text(text: str) -> list[str]:
    lowered = text.lower()
    matched: list[str] = []
    for pattern_kind, keywords in _PATTERN_KEYWORDS.items():
        if any(kw in lowered for kw in keywords):
            matched.append(pattern_kind)
    return matched


def _load_receipts_from_dir(directory: Path) -> list[tuple[str, dict[str, Any]]]:
    loaded: list[tuple[str, dict[str, Any]]] = []
    if not directory.is_dir():
        return loaded
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        try:
            if suffix == ".json":
                data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(data, dict):
                    loaded.append((str(path), data))
                elif isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict):
                            loaded.append((str(path), item))
            elif suffix == ".jsonl":
                for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    data = json.loads(line)
                    if isinstance(data, dict):
                        loaded.append((str(path), data))
            elif suffix in {".md", ".txt"}:
                text = path.read_text(encoding="utf-8", errors="replace")
                loaded.append((str(path), {"summary": text, "source": str(path)}))
        except (OSError, json.JSONDecodeError):
            continue
    return loaded


def mine_hold_receipts(
    repo_root: Path | str,
    *,
    receipts: list[dict[str, Any]] | None = None,
    receipt_dirs: list[Path | str] | None = None,
    output_path: Path | str | None = None,
    min_occurrences: int = 1,
) -> dict[str, Any]:
    """Mine HOLD receipts into compiled antibody rules and persist as JSON."""
    root = Path(repo_root)
    compiled_utc = _utc_now_iso()

    scan_dirs: list[Path] = [root / rel for rel in _DEFAULT_RECEIPT_DIRS]
    if receipt_dirs:
        for d in receipt_dirs:
            p = Path(d)
            scan_dirs.append(p if p.is_absolute() else root / p)

    all_items: list[tuple[str, dict[str, Any]]] = []
    for directory in scan_dirs:
        all_items.extend(_load_receipts_from_dir(directory))
    if receipts:
        for idx, rec in enumerate(receipts):
            if isinstance(rec, dict):
                source = str(rec.get("source") or f"inline:{idx}")
                all_items.append((source, rec))

    base_rules = {r.pattern_kind: r for r in _builtin_rules(compiled_utc)}
    hold_receipts_matched = 0

    for source, rec in all_items:
        if not _is_hold_receipt(rec):
            continue
        hold_receipts_matched += 1
        text = _extract_receipt_text(rec)
        excerpt = re.sub(r"\s+", " ", text).strip()[:240]
        review_id = rec.get("review_id") or rec.get("id") or rec.get("pr") or ""
        pr_val = rec.get("pr") or rec.get("pr_number")
        prov_entry: dict[str, Any] = {
            "source": source,
            "review_id": review_id,
            "pr": pr_val,
            "excerpt": excerpt,
        }
        for pattern_kind in _classify_hold_text(text):
            rule = base_rules[pattern_kind]
            rule.occurrence_count += 1
            rule.provenance.append(prov_entry)

    compiled_rules = [
        rule
        for rule in base_rules.values()
        if rule.occurrence_count >= max(1, min_occurrences)
    ]

    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "compiled_utc": compiled_utc,
        "cost_usd": 0.0,
        "receipts_scanned": len(all_items),
        "hold_receipts_matched": hold_receipts_matched,
        "rules": [r.to_dict() for r in compiled_rules],
    }

    target = Path(output_path) if output_path is not None else root / DEFAULT_ANTIBODIES_REL_PATH
    if not target.is_absolute():
        target = root / target
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return payload


def load_compiled_antibodies(
    repo_root: Path | str,
    *,
    rules_path: Path | str | None = None,
) -> list[AntibodyRule]:
    """Load compiled rules from JSON if present, merged with built-in default rules."""
    root = Path(repo_root)
    target = Path(rules_path) if rules_path is not None else root / DEFAULT_ANTIBODIES_REL_PATH
    if not target.is_absolute():
        target = root / target

    by_id: dict[str, AntibodyRule] = {r.rule_id: r for r in _builtin_rules()}
    if not target.is_file():
        return list(by_id.values())

    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return list(by_id.values())

    raw_rules = data.get("rules", []) if isinstance(data, dict) else []
    for raw in raw_rules:
        if not isinstance(raw, dict) or not raw.get("rule_id"):
            continue
        rule = AntibodyRule(
            rule_id=str(raw["rule_id"]),
            pattern_kind=str(raw.get("pattern_kind", "")),
            title=str(raw.get("title", "")),
            description=str(raw.get("description", "")),
            severity=str(raw.get("severity", "error")),
            occurrence_count=int(raw.get("occurrence_count", 0)),
            provenance=list(raw.get("provenance", [])),
            compiled_utc=str(raw.get("compiled_utc", _utc_now_iso())),
            enabled=bool(raw.get("enabled", True)),
        )
        by_id[rule.rule_id] = rule

    return list(by_id.values())


def _normalize_rel_path(path: str | Path) -> str:
    return str(path).replace("\\", "/").lstrip("./")


def _discover_changed_files(root: Path, base_ref: str | None = None) -> list[str]:
    files: set[str] = set()
    cmds: list[list[str]] = []
    if base_ref:
        cmds.append(["git", "diff", "--name-only", f"{base_ref}...HEAD"])
    else:
        cmds.append(["git", "diff", "--name-only"])
        cmds.append(["git", "diff", "--cached", "--name-only"])

    for cmd in cmds:
        try:
            proc = subprocess.run(
                cmd,
                cwd=root,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    cleaned = _normalize_rel_path(line.strip())
                    if cleaned:
                        files.add(cleaned)
        except (OSError, subprocess.SubprocessError):
            continue

    try:
        status_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if status_proc.returncode == 0:
            for line in status_proc.stdout.splitlines():
                if len(line) > 3:
                    entry = line[3:].strip()
                    if " -> " in entry:
                        entry = entry.split(" -> ", 1)[1].strip()
                    cleaned = _normalize_rel_path(entry)
                    if cleaned:
                        files.add(cleaned)
    except (OSError, subprocess.SubprocessError):
        pass

    return sorted(files)


def _is_production_module_candidate(rel_path: str) -> bool:
    norm = _normalize_rel_path(rel_path)
    if not norm.endswith(".py"):
        return False
    if not norm.startswith(("fractalpus/", "hooks/")):
        return False
    parts = norm.split("/")
    if "tests" in parts:
        return False
    filename = parts[-1]
    return not (filename == "__init__.py" or filename.endswith("_cmd.py"))


def _is_test_file(rel_path: str) -> bool:
    norm = _normalize_rel_path(rel_path)
    if not norm.endswith(".py"):
        return False
    name = norm.rsplit("/", 1)[-1]
    if name.endswith("_test.py"):
        return True
    return bool(name.startswith("test_") and "/tests/" in f"/{norm}")


_SKIP_DIRS = frozenset({
    ".git",
    ".ops",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "build",
    "dist",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "tests",
})


def _collect_production_py_files(root: Path) -> list[Path]:
    prod_files: list[Path] = []
    for top in ("fractalpus", "hooks"):
        base = root / top
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [
                d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")
            ]
            for filename in filenames:
                if filename.endswith(".py"):
                    prod_files.append(Path(dirpath) / filename)
    return prod_files


def _check_dead_unimported_modules(
    root: Path,
    changed_files: list[str],
    severity: str,
) -> list[AntibodyFinding]:
    candidates = [f for f in changed_files if _is_production_module_candidate(f)]
    if not candidates:
        return []

    prod_files = _collect_production_py_files(root)
    prod_texts: dict[Path, str] = {}
    for p in prod_files:
        try:
            prod_texts[p] = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

    findings: list[AntibodyFinding] = []
    for rel in candidates:
        full_path = root / rel
        if not full_path.is_file():
            continue
        stem = full_path.stem
        dotted = rel[:-3].replace("/", ".")
        word_re = re.compile(rf"\b{re.escape(stem)}\b")
        dotted_re = re.compile(rf"\b{re.escape(dotted)}\b")

        referenced = False
        for other_path, text in prod_texts.items():
            if other_path.resolve() == full_path.resolve():
                continue
            if dotted_re.search(text) or (
                word_re.search(text)
                and ("import " in text or "from " in text)
            ):
                referenced = True
                break

        if not referenced:
            findings.append(
                AntibodyFinding(
                    rule_id=RULE_DEAD_UNIMPORTED_MODULE,
                    pattern_kind=PATTERN_DEAD_UNIMPORTED_MODULE,
                    file_path=rel,
                    line=1,
                    message=(
                        f"Module '{rel}' is not imported or referenced by any other "
                        "production file under fractalpus/ or hooks/."
                    ),
                    severity=severity,
                    evidence=f"dotted={dotted}",
                )
            )
    return findings


def _get_call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _analyze_test_function(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    uses_mock = False
    mock_vars: set[str] = set()
    patched_targets: set[str] = set()
    assert_called_count = 0
    total_asserts = 0
    mock_only_asserts = 0
    non_mock_calls = 0

    for node in ast.walk(fn):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                ctx = item.context_expr
                if isinstance(ctx, ast.Call):
                    cname = _get_call_name(ctx.func)
                    if cname in {"patch", "object"} and ctx.args:
                        uses_mock = True
                        first_arg = ctx.args[0]
                        if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                            target_tail = first_arg.value.rsplit(".", 1)[-1]
                            patched_targets.add(target_tail)
                        if isinstance(item.optional_vars, ast.Name):
                            mock_vars.add(item.optional_vars.id)

        elif isinstance(node, ast.Assign):
            if isinstance(node.value, ast.Call):
                cname = _get_call_name(node.value.func)
                if cname in {"Mock", "MagicMock"}:
                    uses_mock = True
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            mock_vars.add(target.id)

        elif isinstance(node, ast.Call):
            cname = _get_call_name(node.func)
            if cname in {"Mock", "MagicMock", "patch"}:
                uses_mock = True
            elif cname.startswith("assert_called") or cname == "assert_not_called":
                uses_mock = True
                assert_called_count += 1
            elif cname and cname not in {
                "print",
                "len",
                "str",
                "int",
                "float",
                "bool",
                "list",
                "dict",
                "set",
                "tuple",
                "isinstance",
                "hasattr",
                "getattr",
                "setattr",
            }:
                if (
                    isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in mock_vars
                ):
                    continue
                if cname in patched_targets:
                    continue
                non_mock_calls += 1

        elif isinstance(node, ast.Assert):
            total_asserts += 1
            names_in_assert = {
                n.id for n in ast.walk(node.test) if isinstance(n, ast.Name)
            }
            if (
                (names_in_assert and names_in_assert.issubset(mock_vars))
                or "return_value" in ast.unparse(node.test)
            ):
                mock_only_asserts += 1

    if not uses_mock:
        return None

    if patched_targets:
        fn_tail = fn.name.removeprefix("test_")
        for target in patched_targets:
            if target and target in fn_tail:
                return f"patches out target '{target}' in {fn.name}"

    if (assert_called_count > 0 or mock_only_asserts > 0) and non_mock_calls == 0:
        return f"only asserts on mocks in {fn.name} without calling production code"

    if total_asserts > 0 and mock_only_asserts == total_asserts and non_mock_calls == 0:
        return f"all assertions in {fn.name} inspect mock objects"

    return None


def _check_hollow_mock_tests(
    root: Path,
    changed_files: list[str],
    severity: str,
) -> list[AntibodyFinding]:
    test_files = [f for f in changed_files if _is_test_file(f)]
    if not test_files:
        return []

    findings: list[AntibodyFinding] = []
    for rel in test_files:
        full_path = root / rel
        if not full_path.is_file():
            continue
        try:
            source = full_path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=rel)
        except (OSError, SyntaxError):
            continue

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                reason = _analyze_test_function(node)
                if reason:
                    findings.append(
                        AntibodyFinding(
                            rule_id=RULE_HOLLOW_MOCK_TESTS,
                            pattern_kind=PATTERN_HOLLOW_MOCK_TESTS,
                            file_path=rel,
                            line=node.lineno,
                            message=f"Hollow mock test detected: {reason}.",
                            severity=severity,
                            evidence=node.name,
                        )
                    )
    return findings


def _check_missing_allowlist_wiring(
    root: Path,
    changed_files: list[str],
    severity: str,
) -> list[AntibodyFinding]:
    allowlist_texts: list[str] = []
    for rel_allow in _ALLOWLIST_CANDIDATES:
        candidate = root / rel_allow
        if candidate.is_file():
            try:
                allowlist_texts.append(candidate.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue

    if not allowlist_texts:
        return []

    combined_allowlist = "\n".join(allowlist_texts)
    findings: list[AntibodyFinding] = []

    for rel in changed_files:
        norm = _normalize_rel_path(rel)
        if not norm.endswith(".py"):
            continue
        if not norm.startswith(("fractalpus/", "hooks/")):
            continue
        full_path = root / norm
        if not full_path.is_file():
            continue
        try:
            source = full_path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=norm)
        except (OSError, SyntaxError):
            continue

        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            if not isinstance(node.value, ast.Constant) or not isinstance(node.value.value, str):
                continue
            val = node.value.value.strip()
            if not val:
                continue
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id in _ALLOWLIST_VAR_NAMES
                    and val not in combined_allowlist
                ):
                        findings.append(
                            AntibodyFinding(
                                rule_id=RULE_MISSING_ALLOWLIST_WIRING,
                                pattern_kind=PATTERN_MISSING_ALLOWLIST_WIRING,
                                file_path=norm,
                                line=node.lineno,
                                message=(
                                    f"{target.id}='{val}' is not wired into any "
                                    "allowlist/dispatcher file."
                                ),
                                severity=severity,
                                evidence=f"{target.id} = {val!r}",
                            )
                        )
    return findings


def run_pre_pr_antibodies(
    repo_root: Path | str,
    *,
    changed_files: list[str] | None = None,
    diff_text: str | None = None,
    base_ref: str | None = None,
    rules_path: Path | str | None = None,
) -> AntibodyGateResult:
    """Run deterministic $0 pre-PR antibody detectors against changed files."""
    _ = diff_text  # Reserved for diff-scoped extensions; file list drives AST checks.
    start = time.perf_counter()
    root = Path(repo_root)

    resolved_files = (
        [_normalize_rel_path(f) for f in changed_files]
        if changed_files is not None
        else _discover_changed_files(root, base_ref=base_ref)
    )

    rules = load_compiled_antibodies(root, rules_path=rules_path)
    rule_map = {r.rule_id: r for r in rules}

    findings: list[AntibodyFinding] = []
    rules_evaluated: list[str] = []

    dead_rule = rule_map.get(RULE_DEAD_UNIMPORTED_MODULE)
    if dead_rule and dead_rule.enabled:
        rules_evaluated.append(RULE_DEAD_UNIMPORTED_MODULE)
        findings.extend(
            _check_dead_unimported_modules(root, resolved_files, dead_rule.severity)
        )

    mock_rule = rule_map.get(RULE_HOLLOW_MOCK_TESTS)
    if mock_rule and mock_rule.enabled:
        rules_evaluated.append(RULE_HOLLOW_MOCK_TESTS)
        findings.extend(
            _check_hollow_mock_tests(root, resolved_files, mock_rule.severity)
        )

    allow_rule = rule_map.get(RULE_MISSING_ALLOWLIST_WIRING)
    if allow_rule and allow_rule.enabled:
        rules_evaluated.append(RULE_MISSING_ALLOWLIST_WIRING)
        findings.extend(
            _check_missing_allowlist_wiring(root, resolved_files, allow_rule.severity)
        )

    elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
    return AntibodyGateResult(
        ok=len(findings) == 0,
        findings=findings,
        rules_evaluated=rules_evaluated,
        changed_files=resolved_files,
        elapsed_ms=elapsed_ms,
        cost_usd=0.0,
    )
