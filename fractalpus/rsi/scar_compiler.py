"""Compile Astra failures into scoped rules. No finding is executed as code."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import textwrap
import time
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from fractalpus.memory_cone_injector import CANONICAL_UNVERIFIED_TRUST_TIER

SCHEMA_VERSION = "1.0"
DEFAULT_EXPIRES_AFTER_WAVES = 5
DEFAULT_TABLET_EXPIRY_DAYS = 90
COMPILED_RULES_RELPATH = Path(".ops/rsi/compiled_scar_rules.json")
COMPILED_TABLETS_RELPATH = Path(".ops/rsi/compiled_arrival_tablets.json")
GRAVEYARD_RELPATH = Path(".ops/graveyard.jsonl")
_WIN32_NO_WINDOW = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
)

_ORGAN_ID = "fractalpus.rsi.scar_compiler"
_CONSUMER_ID = "hooks.pre_commit_and_session_start_consumer"
_SURFACE = "post_tool_use"


def _emit_rsi_decision_effect(
    *,
    event: str,
    surface: str = _SURFACE,
    consumer_id: str = _CONSUMER_ID,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    dry_run: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed

        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops: Path | str | None = (
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    eff_prov = "dry_run" if dry_run else "live_execution"
    eff = False if dry_run else bool(effective)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "surface": surface,
        "event": event,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if eff else "INVOKED",
        "provenance": eff_prov,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(eff),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            _ORGAN_ID,
            phase=f"rsi:{surface}:{event}",
            invoked=True,
            effective=bool(eff),
            provenance=eff_prov,
            decision_contract=contract,
            decision_effect=effect,
            detail=detail,
            ops_dir=eff_ops,
        )
    except Exception:
        return None

_EXTENSIONS = {
    "python": ("py", "pyw", "pyi"),
    "rust": ("rs",),
    "typescript": ("ts", "tsx", "mts", "cts"),
    "javascript": ("js", "jsx", "mjs", "cjs"),
    "blood": ("blood", "bld"),
    "shell": ("sh", "bash", "zsh", "ps1", "cmd", "bat"),
}
_LANGUAGES = {
    ext: lang for lang, extensions in _EXTENSIONS.items() for ext in extensions
}
_LANGUAGES.update({"bash": "shell", "sh": "shell", "powershell": "shell"})


def _language(path: str) -> str:
    return _LANGUAGES.get(path.rsplit(".", 1)[-1].lower(), "generic")


@dataclass(frozen=True)
class CompiledScarRule:
    rule_id: str
    language: str
    kind: str
    pattern_or_ast_predicate: str
    severity: str
    counterexample: str
    source_pr: str
    reason: str
    expires_after_waves: int = DEFAULT_EXPIRES_AFTER_WAVES
    wave_id: str = ""
    affected_globs: list[str] = field(default_factory=list)
    title: str = ""
    created_wave_index: int = 0
    created_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CompiledScarRule:
        return cls(**{f.name: data[f.name] for f in fields(cls) if f.name in data})


def resolve_wave_id(repo_root: Path | None = None, explicit: str = "") -> str:
    wave = explicit.strip() or os.environ.get("FRACTALPUS_WAVE_ID", "").strip()
    if wave:
        return wave
    try:
        mission = (Path(repo_root or ".") / ".ops/MISSION.json").read_text(
            encoding="utf-8-sig"
        )
        wave = json.loads(mission)["active_wave"]["wave"]
        if isinstance(wave, (str, int)) and str(wave).strip():
            return str(wave).strip()
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return "rev57"


_FENCE = re.compile(
    r"^[ \t]*(?:~~~|```)([\w+-]*)[^\n]*\n(.*?)^[ \t]*(?:~~~|```)[ \t]*$",
    re.MULTILINE | re.DOTALL,
)
_INLINE = re.compile(r"`([^`\n]+)`")
_LINE_COL = re.compile(r"[:#]L?\d+(?:[-:]\d+)?(?:,\d+(?:[-:]\d+)?)*$")
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[/\\]")
_WAVE_INDEX_RE = re.compile(r"(?:rev|wave)[_-]?(\d+)", re.I)
_PATH = re.compile(
    r"(?<![\w.:/\\*?\[\]-])(?:[A-Za-z]:)?[/\\]*(?:[\w.*?\[\]!-]+[/\\]+)*"
    r"(?:[\w.*?\[\]!-]+\.(?:" + "|".join(_LANGUAGES) + r"|md|jsonl?|ya?ml|toml|txt|sql|go|cpp|c|h)\b"
    r"|(?<=[/\\])[\w.*?\[\]!-]*[*?][\w.*?\[\]!-]*)",
    re.I,
)
_SCOPE_LABEL = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?\*{0,2}(?:scope|affected[ _](?:paths?|globs?|files?))\*{0,2}\s*[:=]"
)
_VERDICT = re.compile(
    r"^(?:#{1,6}\s*)?(?:[-*>]\s*)?(?:\[[^]\n]+\]\s*)?"
    r"(?:(?:overall\s+)?verdict\s*[:=-]?\s*)?\[?(FAIL|PASS)\b(?![- ]?1\b)",
    re.I,
)
_ITEM = re.compile(
    r"^(?:#{1,6}\s+)?(?:[-+*]\s+|\d+[.)]\s*)?\[?(P\d+)\b\]?\s*[:—–-]?\s*(.*)", re.I
)
_SECTION = re.compile(
    r"^##\s+\[?(P\d+)\b\]?(?:\s*[:—–-]?\s*(?:findings?|issues?|blockers?))?\s*$", re.I
)
_SUBITEM = re.compile(r"^(?:###\s+(?:\d+[.)]\s*)?|\d+[.)]\s+)(.+)")
_CALL = re.compile(r"\b([a-zA-Z_]\w*(?:\.\w+)*!?)\s*\(")
_CODE = re.compile(
    r"\b(?:from\s+\w|import\s+\w|except\b|assert\s+False|rm\s+-[rf]+|shell\s*=\s*True)"
)
_REMEDIATION_CLAUSE_RE = re.compile(
    r"(?im)(?:"
    r"\*{1,2}(?:fix|remediation|recommendation|resolution|expected behavior)\s*:?\*{1,2}"
    r"|(?:^[ \t]*|[.!?]\s+)(?:[-*]\s*)?(?:#{1,6}\s*)?(?:fix|remediation|recommendation|resolution|expected behavior)\s*:"
    r"|\b(?:instead,\s*use|replace\s+with)\b"
    r")[^\n]*(?:\n(?![ \t]*(?:[-*]\s*)?\*{0,2}(?:scope|files?|paths?|affected[ _](?:paths?|globs?|files?)|counterexample|evidence|verdict|title|reason)\*{0,2}\s*[:=])[^\n]*)*"
)


def _split_remediation_clauses(text: str) -> tuple[str, str]:
    """Return (kept_text, removed_remediation_text) while keeping fenced and inline code opaque."""
    stashed: list[str] = []

    def _stash(match: re.Match[str]) -> str:
        stashed.append(match[0])
        return f"\x01{len(stashed) - 1}\x01"

    def _restore(val: str) -> str:
        return re.sub(r"\x01(\d+)\x01", lambda m: stashed[int(m[1])], val)

    masked = _FENCE.sub(_stash, text)
    masked = _INLINE.sub(_stash, masked)
    removed_parts: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        removed_parts.append(match[0])
        return ""

    stripped = _REMEDIATION_CLAUSE_RE.sub(_collect, masked).rstrip()
    return _restore(stripped), _restore("\n".join(removed_parts))


def _strip_remediation_clauses(text: str) -> str:
    """Truncate fix/remediation sections while keeping fenced and inline code opaque."""
    return _split_remediation_clauses(text)[0]


def _has_self_package_import_inversion(
    pattern: str, affected_globs: Sequence[str]
) -> bool:
    """Return True if an ast:import:<pkg> rule targets files inside <pkg>/."""
    if not pattern.startswith("ast:import:"):
        return False
    pkg = pattern.removeprefix("ast:import:").split(":", 1)[0].strip()
    if not pkg:
        return False
    if not affected_globs:
        return pkg == "fractalpus"
    for glob in affected_globs:
        norm = str(glob).replace("\\", "/").lstrip("./")
        parts = norm.split("/")
        if (
            norm == pkg
            or norm.startswith(pkg + "/")
            or f"/{pkg}/" in norm
            or norm.endswith("/" + pkg)
            or norm == "**"
            or norm.startswith("**/")
            or (len(parts) >= 2 and fnmatchcase(pkg, parts[0]))
        ):
            return True
    return False


def _verdict(text: str) -> str:
    for line in _FENCE.sub("", text).splitlines():
        match = _VERDICT.match(line.strip().replace("**", "").replace("`", ""))
        if match:
            return match[1].upper()
    return "UNKNOWN"


def _paths(text: str) -> list[str]:
    return list(
        dict.fromkeys(
            m[0].replace("\\", "/").removeprefix("./") for m in _PATH.finditer(text)
        )
    )


def _example(text: str) -> tuple[str, str]:
    """Prefer a complete fenced example to inline API names and file references."""
    fence = _FENCE.search(text)
    if fence:
        tag = fence[1].lower()
        return textwrap.dedent(fence[2]).strip(), _LANGUAGES.get(tag, tag)
    inline = _INLINE.findall(text)
    for snippet in inline:
        if _CALL.search(snippet) or _CODE.search(snippet):
            return snippet.strip(), ""
    for snippet in inline:
        if not _PATH.fullmatch(_LINE_COL.sub("", snippet)) and re.search(
            r"\w+\.\w+|[=:!<>]=", snippet
        ):
            return snippet.strip(), ""
    return "", ""


def parse_astra_findings(
    report_text: str, *, source_pr: str = "#0"
) -> list[dict[str, Any]]:
    """Split Markdown on finding boundaries, keeping code opaque to the splitter."""
    text = report_text.replace("\r\n", "\n").lstrip("\ufeff")
    verdict = _verdict(text)
    fences: list[str] = []

    def stash(match: re.Match[str]) -> str:
        fences.append(match[0])
        return f"\x00{len(fences) - 1}\x00"

    findings = []
    section = severity = title = ""
    body: list[str] = []

    def flush() -> None:
        if severity not in ("P0", "P1") or not title:
            return
        raw = "\n".join([title, *body])
        scope_lines = [ln for ln in raw.splitlines() if _SCOPE_LABEL.match(ln)]
        raw = _strip_remediation_clauses(raw)
        paths = _paths("\n".join([raw, *scope_lines]))
        full = re.sub(r"\x00(\d+)\x00", lambda m: fences[int(m[1])], raw)
        example, language = _example(full)
        reason_text = (
            "\n".join([full.strip(), *scope_lines]).strip()
            if scope_lines and not paths
            else full.strip()
        )
        item = dict(
            source_pr=source_pr,
            verdict=verdict,
            severity=severity,
            title=title,
            reason=reason_text,
            counterexample=example,
            affected_paths=paths,
        )
        if language in _EXTENSIONS:
            item["language"] = language
        findings.append(item)

    for line in _FENCE.sub(stash, text).splitlines():
        # A recursive path component is not Markdown emphasis.
        clean = re.sub(r"(?<![/\\])\*\*(?![/\\])", "", line.strip())
        group = _SECTION.match(clean)
        item = _ITEM.match(clean)
        sub = _SUBITEM.match(clean) if section else None
        if clean.startswith("|"):
            flush()
            severity = title = ""
            body = []
            cells = [c.strip() for c in clean.strip("|").split("|")]
            if len(cells) >= 3:
                severity, title = cells[0].strip("[]").upper(), cells[2]
                body = [cells[1], *cells[3:]]
        elif group or item or sub or clean.startswith("#"):
            flush()
            body = []
            severity = title = ""
            if clean.startswith("## ") or clean.startswith("# "):
                section = ""
            if group:
                section = group[1].upper()
            elif item:
                severity, title = item[1].upper(), item[2]
            elif sub:
                severity, title = section, sub[1]
        elif severity:
            body.append(line)
    flush()
    return findings


_PREDICATE = re.compile(
    r"ast:(?:call:[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?::(?:missing_kwarg|kwarg_true):[A-Za-z_]\w*)?"
    r"|import:[A-Za-z_]\w*|bare_except|except_pass|assert_false)"
)


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_name(node.value)}.{node.attr}"
    return ""


def _eager_imports(node: ast.AST) -> Iterator[tuple[str, int]]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return
    if isinstance(node, ast.Import):
        for alias in node.names:
            yield alias.name.split(".")[0], node.lineno
    elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
        yield node.module.split(".")[0], node.lineno
    elif isinstance(node, ast.If) and _name(node.test) in (
        "TYPE_CHECKING",
        "typing.TYPE_CHECKING",
    ):
        for child in node.orelse:
            yield from _eager_imports(child)
    elif isinstance(node, ast.Try) and any(
        handler.type
        and any(
            _name(t) in ("ImportError", "builtins.ImportError", "ModuleNotFoundError")
            for t in ast.walk(handler.type)
        )
        for handler in node.handlers
    ):
        for child in [*node.handlers, *node.orelse, *node.finalbody]:
            yield from _eager_imports(child)
    else:
        for child in ast.iter_child_nodes(node):
            yield from _eager_imports(child)


class _PythonSource:
    """Parse once per file, even if many predicates apply."""

    def __init__(self, code: str):
        self.calls: dict[str, list[ast.Call]] = {}
        self.lines: dict[str, list[int]] = {}
        try:
            tree = ast.parse(code)
        except (ValueError, SyntaxError, RecursionError):
            return
        for module, line in _eager_imports(tree):
            self.lines.setdefault("ast:import:" + module, []).append(line)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                self.calls.setdefault(_name(node.func), []).append(node)
            elif isinstance(node, ast.ExceptHandler):
                if node.type is None:
                    self.lines.setdefault("ast:bare_except", []).append(node.lineno)
                if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                    self.lines.setdefault("ast:except_pass", []).append(node.lineno)
            elif (
                isinstance(node, ast.Assert)
                and isinstance(node.test, ast.Constant)
                and node.test.value is False
            ):
                self.lines.setdefault("ast:assert_false", []).append(node.lineno)

    def matches(self, predicate: str) -> Iterator[int]:
        if not predicate.startswith("ast:call:"):
            yield from self.lines.get(predicate, ())
            return
        _, _, name, *condition = predicate.split(":")
        for call in self.calls.get(name, ()):
            if not condition:
                yield call.lineno
                continue
            op, key = condition
            kwargs = {kw.arg: kw.value for kw in call.keywords}
            value = kwargs.get(key)
            if op == "missing_kwarg" and key not in kwargs and None not in kwargs:
                yield call.lineno
            elif (
                op == "kwarg_true"
                and isinstance(value, ast.Constant)
                and value.value is True
            ):
                yield call.lineno


def _matches(
    rule: CompiledScarRule, text: str, source: _PythonSource | None = None
) -> Iterator[int]:
    pattern = rule.pattern_or_ast_predicate
    if rule.kind == "ast_predicate":
        yield from (source or _PythonSource(text)).matches(pattern)
    else:
        offset, line = 0, 1
        for hit in re.finditer(pattern, text, re.MULTILINE):
            line += text.count("\n", offset, hit.start())
            offset = hit.start()
            yield line


_SUBPROCESS = (
    "subprocess.run",
    "subprocess.Popen",
    "subprocess.call",
    "subprocess.check_call",
    "subprocess.check_output",
)
_BANNED = ("os.system", "eval", "exec", "pickle.loads")
_WORKTREE = r"""\brm\s+-(?:rf|fr)\s+(?:--\s+)?[^\n;&|]*?worktrees?\b"""
_FORBIDDEN_TOKEN = re.compile(r"FORBIDDEN_[A-Z0-9_]{3,}")


def _infer_pattern(code: str, context: str, language: str) -> str:
    if re.search(_WORKTREE, code, re.I):
        return "(?i)" + _WORKTREE
    if language in ("generic", "python"):
        source = _PythonSource(code)
        predicates = [f"ast:call:{name}:kwarg_true:shell" for name in _SUBPROCESS]
        predicates += [
            "ast:bare_except",
            "ast:except_pass",
            "ast:assert_false",
            "ast:call:yaml.load:missing_kwarg:Loader",
        ]
        predicates += [f"ast:call:{name}" for name in _BANNED]
        if re.search(r"hooks?|eager|module.level|top.level", context, re.I):
            predicates.append("ast:import:fractalpus")
        if re.search(
            r"creationflags|create_no_window|no.window|console|window flash",
            context,
            re.I,
        ):
            predicates.extend(
                f"ast:call:{name}:missing_kwarg:creationflags" for name in _SUBPROCESS
            )
        for predicate in predicates:
            if next(source.matches(predicate), None):
                return predicate
        # Don't turn a guarded call or corrected example into a literal ban.
        if any(name in source.calls for name in (*_SUBPROCESS, *_BANNED, "yaml.load")):
            return ""
    if _FORBIDDEN_TOKEN.fullmatch(code.strip()):
        return r"(?<!\w)" + re.escape(code.strip()) + r"(?!\w)"
    return ""


# Keep in sync with the standalone, stdlib-only pre-PR hook.
def _parse_wave_index_value(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str):
        if value.strip().isdecimal():
            return int(value)
        match = _WAVE_INDEX_RE.search(value.strip())
        if match:
            return int(match.group(1))
    return None


def _resolve_current_wave_index(repo_root: Path) -> int | None:
    mission_path = repo_root / ".ops" / "MISSION.json"
    try:
        data = json.loads(mission_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    active_wave = data.get("active_wave")
    active = active_wave if isinstance(active_wave, dict) else {}
    for key in ("wave_index", "revision", "wave"):
        for source in (active, data):
            idx = _parse_wave_index_value(source.get(key))
            if idx is not None:
                return idx
    return None


def _derive_wave_index(wave_id: str, explicit: int, repo_root: Path | None) -> int:
    if explicit:
        return int(explicit)
    idx = _parse_wave_index_value(wave_id)
    if idx is None and repo_root is not None:
        idx = _resolve_current_wave_index(repo_root)
    return idx or 0


def _collapse_posix_parts(rest: str) -> list[str] | None:
    parts: list[str] = []
    for seg in rest.lstrip("/").split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(seg)
    return parts


def _normalize_single_glob(raw: Any, repo_root: Path | None = None) -> str | None:
    """Return a normalized repo-relative POSIX path/glob, or None if unresolved."""
    cleaned = _LINE_COL.sub(
        "",
        str(raw).strip().strip("`'\"").replace("\\", "/"),
    )
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or ".." in cleaned.split("/"):
        return None
    is_win_abs = bool(_WIN_ABS_RE.match(cleaned))
    is_posix_abs = cleaned.startswith("/")
    if is_win_abs or is_posix_abs:
        if repo_root is None or any(char in cleaned for char in "*?["):
            return None
        root_resolved = Path(repo_root).resolve(strict=False)
        root_posix = root_resolved.as_posix().rstrip("/")
        if is_win_abs and _WIN_ABS_RE.match(root_posix):
            if cleaned[:2].lower() != root_posix[:2].lower():
                return None
            parts = _collapse_posix_parts(cleaned[2:])
            root_parts = _collapse_posix_parts(root_posix[2:])
            if parts is None or root_parts is None or len(parts) < len(root_parts):
                return None
            if [p.lower() for p in parts[: len(root_parts)]] != [
                r.lower() for r in root_parts
            ]:
                return None
            rel_parts = parts[len(root_parts) :]
            return "/".join(rel_parts) if rel_parts else None
        if is_posix_abs and root_posix.startswith("/"):
            parts = _collapse_posix_parts(cleaned)
            root_parts = _collapse_posix_parts(root_posix)
            if (
                parts is None
                or root_parts is None
                or len(parts) < len(root_parts)
                or parts[: len(root_parts)] != root_parts
            ):
                return None
            rel_parts = parts[len(root_parts) :]
            return "/".join(rel_parts) if rel_parts else None
        try:
            rel = Path(cleaned).resolve(strict=False).relative_to(root_resolved)
        except ValueError:
            return None
        rel_str = rel.as_posix().lstrip("/")
        if not rel_str or rel_str == "." or ".." in rel_str.split("/"):
            return None
        return rel_str
    if ":" in cleaned:
        return None
    return cleaned


def _globs_with_status(
    finding: Mapping[str, Any], repo_root: Path | None = None
) -> tuple[list[str], bool]:
    paths = finding.get("affected_globs") or finding.get("affected_paths") or []
    if isinstance(paths, str):
        paths = [paths]
    result: list[str] = []
    unresolved = False
    for path in paths:
        rel = _normalize_single_glob(path, repo_root=repo_root)
        if rel is None:
            unresolved = True
            continue
        if rel not in result:
            result.append(rel)
    return sorted(result), not unresolved


def _globs(finding: Mapping[str, Any], repo_root: Path | None = None) -> list[str]:
    paths, _ = _globs_with_status(finding, repo_root=repo_root)
    return paths


def _resolve_finding_scope(
    finding: Mapping[str, Any], repo_root: Path | None = None
) -> tuple[list[str], bool]:
    title = str(finding.get("title") or "")
    reason = str(finding.get("reason") or finding.get("description") or "")
    # The harvester redacts out-of-repository paths before persisting findings.
    if any("<REDACTED_PATH>" in value for value in (title, reason, str(finding.get("counterexample")))):
        return [], False
    if finding.get("affected_globs") or finding.get("affected_paths"):
        return _globs_with_status(finding, repo_root=repo_root)
    context = _FENCE.sub("", f"{title}\n{reason}")
    inferred = _paths(context)
    if inferred:
        return _globs_with_status({"affected_paths": inferred}, repo_root=repo_root)
    # Unrecognized scope must never become an unrestricted rule.
    if _SCOPE_LABEL.search(context) or any(
        "/" in token or "\\" in token for token in _INLINE.findall(context) if not _CALL.search(token)
    ):
        return [], False
    return [], True


def _digest(*values: Any) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def synthesize_candidate_rule(
    finding: Mapping[str, Any],
    *,
    wave_id: str,
    source_pr: str = "#0",
    expires_after_waves: int = DEFAULT_EXPIRES_AFTER_WAVES,
    created_wave_index: int = 0,
    repo_root: Path | None = None,
) -> CompiledScarRule | None:
    """Translate concrete evidence only. The caller must still run the promotion gate."""
    severity = str(finding.get("severity", "")).upper()
    if (
        severity not in ("P0", "P1")
        or str(finding.get("verdict", "FAIL")).upper() != "FAIL"
    ):
        return None
    title = str(finding.get("title") or "")
    reason = str(finding.get("reason") or finding.get("description") or title)
    code = str(finding.get("counterexample") or finding.get("snippet") or "")
    paths, scope_resolved = _resolve_finding_scope(finding, repo_root=repo_root)
    if not scope_resolved:
        return None
    language = str(
        finding.get("language") or (_language(paths[0]) if paths else "generic")
    ).lower()
    language = _LANGUAGES.get(language, language)
    source_pr = str(finding.get("source_pr") or source_pr)
    explicit = next(
        (
            key
            for key in ("ast_predicate", "regex", "pattern", "pattern_or_ast_predicate")
            if key in finding
        ),
        None,
    )
    if explicit:
        pattern = str(finding[explicit] or "")
    else:
        stripped_title, removed_title = _split_remediation_clauses(title)
        stripped_reason, removed_reason = _split_remediation_clauses(reason)
        remediation_tail = f"{removed_title}\n{removed_reason}"
        code_clean = code
        if (
            code_clean.strip()
            and remediation_tail.strip()
            and code_clean.strip() in remediation_tail
            and code_clean.strip() not in stripped_reason
            and code_clean.strip() not in stripped_title
        ):
            code_clean = ""
        context = "\n".join([stripped_title, stripped_reason, code_clean, *paths])
        snippet, tag = _example(code_clean)
        if not snippet and not code_clean:
            snippet, tag = _example(context)
        code = textwrap.dedent(snippet or code_clean).strip()
        if tag in _EXTENSIONS:
            language = tag
        if code.startswith("except") and ":" in code:
            code = "try:\n    ...\n" + code
        pattern = _infer_pattern(code, context, language)
        if not pattern:
            return None
    kind = finding.get("kind") or (
        "ast_predicate"
        if explicit == "ast_predicate" or pattern.startswith("ast:")
        else "regex"
    )
    if kind == "ast_predicate" and language == "generic":
        language = "python"
    if (
        not paths
        and pattern == "ast:import:fractalpus"
        and "hook" in (title + reason).lower()
    ):
        paths = ["hooks/**"]
    if _has_self_package_import_inversion(pattern, paths):
        return None
    raw_wave_idx = finding.get("created_wave_index")
    effective_wave_index = (
        int(raw_wave_idx) if raw_wave_idx else _derive_wave_index(wave_id, created_wave_index, repo_root)
    )
    identity = _digest(language, kind, pattern, severity, paths, source_pr)
    return CompiledScarRule(
        rule_id="scar-rule-" + identity[:16],
        language=language,
        kind=kind,
        pattern_or_ast_predicate=pattern,
        severity=severity,
        counterexample=code,
        source_pr=source_pr,
        reason=reason or pattern,
        wave_id=wave_id,
        affected_globs=paths,
        expires_after_waves=int(
            finding.get("expires_after_waves", expires_after_waves)
        ),
        title=title,
        created_wave_index=effective_wave_index,
        created_at_utc=str(finding.get("created_at_utc") or ""),
    )


_CLEAN = (
    (
        "hooks/check.py",
        """import subprocess
from pathlib import Path

def run(argv):
    from fractalpus import cli
    return subprocess.run(argv, shell=False, creationflags=flags, check=True)

process = subprocess.Popen(args, creationflags=flags)
try:
    from fractalpus.optional import probe
except ImportError:
    probe = None
if probe:
    assert probe() is not False
""",
    ),
    (
        "src/config.py",
        """import yaml
from ast import literal_eval
class Config:
    pass

data = yaml.load(stream, Loader=yaml.SafeLoader)
try:
    value = literal_eval(text)
except ValueError:
    raise
""",
    ),
    ("src/lib.rs", 'pub fn label() -> String { String::from("ready") }'),
    (
        "src/view.ts",
        "export function ready(value: string): boolean { return value.length > 0; }",
    ),
    ("README.md", "# Usage\n\nRun the tests before merging a change.\n"),
)


def _invalid_pattern(rule: CompiledScarRule) -> str:
    pattern = rule.pattern_or_ast_predicate
    if not pattern.strip():
        return "empty pattern"
    if rule.language not in (*_EXTENSIONS, "generic") or rule.severity not in (
        "P0",
        "P1",
    ):
        return "invalid language or severity"
    if rule.kind == "ast_predicate":
        if rule.language != "python" or not _PREDICATE.fullmatch(pattern):
            return "invalid Python AST predicate"
        if _has_self_package_import_inversion(pattern, rule.affected_globs):
            return "self-package ast:import inversion"
        return ""
    if rule.kind != "regex":
        return "unsupported rule kind"
    try:
        regex = re.compile(pattern, re.MULTILINE)
    except (re.error, OverflowError, RecursionError) as exc:
        return f"invalid regex: {exc}"
    # Ignore flags, classes, escapes and repeat counts when counting literal evidence.
    stripped = re.sub(r"\(\?[aiLmsux-]+\)|\\.|(?:\[[^]]*\])|\{\d+,?\d*\}", "", pattern)
    for branch in stripped.split("|"):
        literal = "".join(re.findall(r"\w+", branch))
        if len(literal) < 4 or literal.lower() in {
            "import",
            "return",
            "pass",
            "class",
            "else",
            "true",
            "false",
        }:
            return "overly broad regex"
    if regex.search("") or re.search(r"\([^()]*[+*][^()]*\)[+*]", pattern):
        return "empty match or nested repetition"
    return ""


def self_test_scar_rule(
    rule: CompiledScarRule | Mapping[str, Any],
    *,
    clean_corpus: Sequence[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Exercise the same matcher used pre-PR. Globs cannot hide clean-corpus hits."""
    if not isinstance(rule, CompiledScarRule):
        rule = synthesize_candidate_rule(rule, wave_id=str(rule.get("wave_id", "")))
    reason = _invalid_pattern(rule) if rule else "not a compilable candidate"
    caught = False
    samples = []
    if rule and not reason:
        caught = (
            bool(rule.counterexample.strip())
            and next(_matches(rule, rule.counterexample), None) is not None
        )
        for path, text in (*_CLEAN, *(clean_corpus or ())):
            if rule.kind == "ast_predicate" and _language(str(path)) != "python":
                continue
            if next(_matches(rule, text), None) is not None:
                samples.append(str(path))
        if samples:
            reason = "false positives in clean corpus"
        elif not caught:
            reason = "counterexample not caught"
    return {
        "passed": caught and not samples,
        "caught_counterexample": caught,
        "false_positive_count": len(samples),
        "false_positive_samples": samples[:10],
        "rejection_reason": reason,
    }


def _read_rules(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return []
    if not text.strip():
        return []
    data = json.loads(text)
    return data if isinstance(data, list) else data.get("rules", [])


def _merge_rules(
    path: Path, promoted: list[dict[str, Any]], now: str
) -> list[dict[str, Any]]:
    from fractalpus.rsi._io import atomic_write_json, file_lock

    with file_lock(path):
        existing = {row["rule_id"]: row for row in _read_rules(path)}
        added = []
        for row in promoted:
            old = existing.get(row["rule_id"])
            if old and old.get("wave_id") == row["wave_id"]:
                continue
            existing[row["rule_id"]] = row
            added.append(row)
        if added:
            atomic_write_json(
                path,
                {
                    "schema_version": SCHEMA_VERSION,
                    "updated_utc": now,
                    "rules": [existing[k] for k in sorted(existing)],
                },
            )
    return added


def _graveyard_event(
    finding: Mapping[str, Any],
    rejection: str,
    wave: str,
    pr: str,
    expires: int,
    now: str,
    *,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    paths, _ = _resolve_finding_scope(finding, repo_root=repo_root)
    title = str(finding.get("title") or finding.get("reason") or "Astra finding")
    code = str(finding.get("counterexample") or "")
    severity = finding["severity"].upper()
    fingerprint = _digest(pr, severity, title, code, paths)
    sid = "scar-" + fingerprint[:12]
    return {
        "schema_version": "2.0",
        "event": "scar",
        "scar_id": sid,
        "id": sid,
        "fingerprint": "sha256:" + fingerprint,
        "created_utc": now,
        "severity": severity,
        "source": "astra",
        "source_pr": pr,
        "wave_id": wave,
        "expires_after_waves": expires,
        "title": title,
        "symptom_pattern": title,
        "reason": finding.get("reason") or title,
        "rejection_reason": rejection,
        "counterexample": code,
        "owned_globs": paths,
        "trigger_matcher": {
            "file_globs": paths,
            "tools": [],
            "symbols": [],
            "command_regex": "",
        },
        "antibody_state": "active",
        "trust_tier": CANONICAL_UNVERIFIED_TRUST_TIER,
        "receipt_verified": False,
    }


def _append_scars(path: Path, events: list[dict[str, Any]]) -> None:
    from fractalpus.rsi._io import file_lock

    # Match graveyard_cells.file_lock's hidden sibling lock, including for custom paths.
    with file_lock(path.with_name("." + path.name)), path.open("ab") as stream:
        for event in events:
            stream.write((json.dumps(event, sort_keys=True) + "\n").encode())
        stream.flush()
        os.fsync(stream.fileno())


def _read_tablets(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return []
    if not text.strip():
        raise ValueError(f"Compiled tablets store {path.name} is empty")
    data = json.loads(text)
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("tablets"), list):
        return data["tablets"]
    raise ValueError("Expected a list or {'tablets': [...]} object")


def compile_rule_to_arrival_tablet(
    rule: CompiledScarRule | Mapping[str, Any],
    *,
    expiry_days: int = DEFAULT_TABLET_EXPIRY_DAYS,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Compile a verified 0%-FP scar rule into a <4KB executable ArrivalTablet spec."""
    from fractalpus.epistemic.arrival_tablets import serialize_compiled_tablet

    obj = rule if isinstance(rule, CompiledScarRule) else CompiledScarRule.from_dict(rule)
    ref = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    expiry_utc = (ref + timedelta(days=max(1, int(expiry_days)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    suffix = obj.rule_id.removeprefix("scar-rule-").upper()
    summary = (obj.title or obj.reason.splitlines()[0] if obj.reason else obj.pattern_or_ast_predicate).strip()
    raw_spec = {
        "tablet_id": f"T-ASTRA-{suffix}",
        "title": f"Astra {obj.severity} guard: {summary}",
        "severity": "BLOCKED_P0" if obj.severity == "P0" else "FALSIFIED",
        "falsifies_assumption": f"Future diffs avoid {obj.source_pr} {obj.severity} catch: {summary}",
        "expiry_utc": expiry_utc,
        "language": obj.language,
        "kind": obj.kind,
        "pattern_or_ast_predicate": obj.pattern_or_ast_predicate,
        "affected_globs": list(obj.affected_globs),
        "source_pr": obj.source_pr,
        "rule_id": obj.rule_id,
        "wave_id": obj.wave_id,
        "created_wave_index": obj.created_wave_index,
        "expires_after_waves": obj.expires_after_waves,
        "active": True,
    }
    return serialize_compiled_tablet(raw_spec)


def _merge_compiled_tablets(
    path: Path, tablets: list[dict[str, Any]], now: str
) -> list[dict[str, Any]]:
    from fractalpus.rsi._io import atomic_write_json, file_lock

    with file_lock(path):
        existing = {row["tablet_id"]: row for row in _read_tablets(path) if isinstance(row, dict) and row.get("tablet_id")}
        added = []
        for row in tablets:
            old = existing.get(row["tablet_id"])
            if old and old.get("wave_id") == row.get("wave_id"):
                continue
            existing[row["tablet_id"]] = row
            added.append(row)
        if added:
            atomic_write_json(
                path,
                {
                    "schema_version": SCHEMA_VERSION,
                    "updated_utc": now,
                    "tablets": [existing[k] for k in sorted(existing)],
                },
            )
    return added


def compile_scars_from_findings(
    findings: Sequence[Mapping[str, Any]],
    *,
    repo_root: str | Path,
    source_pr: str = "#0",
    wave_id: str = "",
    clean_corpus: Sequence[tuple[str, str]] | None = None,
    expires_after_waves: int = DEFAULT_EXPIRES_AFTER_WAVES,
    created_wave_index: int = 0,
    rules_path: Path | None = None,
    graveyard_path: Path | None = None,
    tablets_path: Path | None = None,
    emit_tablets: bool = True,
    tablet_expiry_days: int = DEFAULT_TABLET_EXPIRY_DAYS,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Compile structured failures. An omitted verdict denotes a caller-supplied failure."""
    root = Path(repo_root)
    wave = resolve_wave_id(root, wave_id)
    target = Path(rules_path) if rules_path else root / COMPILED_RULES_RELPATH
    graveyard = Path(graveyard_path) if graveyard_path else root / GRAVEYARD_RELPATH
    tablet_target = Path(tablets_path) if tablets_path else root / COMPILED_TABLETS_RELPATH
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    promoted, entries, rejected, compiled_tablets = [], [], [], []
    for finding in findings:
        if isinstance(finding, CompiledScarRule):
            finding = finding.to_dict()
        if str(finding.get("verdict", "FAIL")).upper() != "FAIL" or str(
            finding.get("severity")
        ).upper() not in ("P0", "P1"):
            continue
        _, scope_resolved = _resolve_finding_scope(finding, repo_root=root)
        candidate = synthesize_candidate_rule(
            finding,
            wave_id=wave,
            source_pr=source_pr,
            expires_after_waves=expires_after_waves,
            created_wave_index=created_wave_index,
            repo_root=root,
        )
        rejection = "unresolved scope" if not scope_resolved else "no deterministic rule"
        if candidate:
            test = self_test_scar_rule(candidate, clean_corpus=clean_corpus)
            if test["passed"]:
                row = {
                    **candidate.to_dict(),
                    "created_at_utc": candidate.created_at_utc or now,
                }
                promoted.append(row)
                if emit_tablets:
                    try:
                        compiled_tablets.append(
                            compile_rule_to_arrival_tablet(
                                candidate, expiry_days=tablet_expiry_days, now_utc=now_dt
                            )
                        )
                    except (ImportError, ValueError) as exc:
                        tablet_err = f"tablet_compile_failed: {exc}"
                        rejected.append(
                            {
                                "rule_id": candidate.rule_id,
                                "passed": False,
                                "rejection_reason": tablet_err,
                            }
                        )
                continue
            rejection = test["rejection_reason"]
            rejected.append({"rule_id": candidate.rule_id, **test})
        entries.append(
            _graveyard_event(
                finding,
                rejection,
                wave,
                str(finding.get("source_pr") or source_pr),
                int(finding.get("expires_after_waves", expires_after_waves)),
                now,
                repo_root=root,
            )
        )
    tablet_errors: list[str] = []
    if promoted:
        promoted = _merge_rules(target, promoted, now)
    if entries:
        _append_scars(graveyard, entries)
    if compiled_tablets:
        try:
            compiled_tablets = _merge_compiled_tablets(tablet_target, compiled_tablets, now)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            tablet_errors.append(f"tablet_persist_failed: {exc}")
            compiled_tablets = []
    counts = {
        "wave_id": wave,
        "source_pr": source_pr,
        "promoted_count": len(promoted),
        "compiled_tablets_count": len(compiled_tablets),
        "graveyard_count": len(entries),
        "rejected_count": len(rejected),
    }
    if emit_ledger:
        try:
            from fractalpus.smartscripts.recorder import emit_capability_ledger_event
        except ImportError:
            pass
        else:
            emit_capability_ledger_event(
                root / ".ops/capability_ledger.jsonl",
                capability_id="rsi.scar_compiler",
                kind="organ",
                state="effective" if promoted or entries or compiled_tablets else "terminal_run",
                detail=counts,
            )
        _emit_rsi_decision_effect(
            event="rsi.scar_compiler.scars_compiled",
            activation_mechanism="fractalpus/rsi/scar_compiler.py:compile_scars_from_findings",
            before=f"findings={len(findings)}",
            after=f"promoted={len(promoted)}:tablets={len(compiled_tablets)}:graveyard={len(entries)}",
            receipt_id=f"scar_compile:{wave}:{source_pr}:{len(promoted)}:{len(compiled_tablets)}:{len(entries)}",
            effective=bool(promoted or entries or compiled_tablets),
            ops_dir=root / ".ops",
            detail=counts,
        )
    return {
        **counts,
        "promoted_rules": promoted,
        "compiled_tablets": compiled_tablets,
        "compiled_tablet_ids": [t["tablet_id"] for t in compiled_tablets],
        "tablet_errors": tablet_errors,
        "graveyard_entries": entries,
        "rejected_rules": rejected,
        "rules_path": str(target),
        "tablets_path": str(tablet_target),
        "graveyard_path": str(graveyard),
    }


def compile_scars_from_astra_report(
    report_text_or_path: str | Path,
    *,
    repo_root: str | Path,
    source_pr: str = "#0",
    wave_id: str = "",
    clean_corpus: Sequence[tuple[str, str]] | None = None,
    expires_after_waves: int = DEFAULT_EXPIRES_AFTER_WAVES,
    created_wave_index: int = 0,
    rules_path: Path | None = None,
    graveyard_path: Path | None = None,
    tablets_path: Path | None = None,
    emit_tablets: bool = True,
    tablet_expiry_days: int = DEFAULT_TABLET_EXPIRY_DAYS,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    text = report_text_or_path
    if isinstance(text, Path):
        text = text.read_text(encoding="utf-8-sig")
    elif (
        "\n" not in text
        and len(text) < 1024
        and "\0" not in text
        and Path(text).is_file()
    ):
        text = Path(text).read_text(encoding="utf-8-sig")
    findings = parse_astra_findings(text, source_pr=source_pr)
    result = compile_scars_from_findings(
        findings,
        repo_root=repo_root,
        source_pr=source_pr,
        wave_id=wave_id,
        clean_corpus=clean_corpus,
        expires_after_waves=expires_after_waves,
        created_wave_index=created_wave_index,
        rules_path=rules_path,
        graveyard_path=graveyard_path,
        tablets_path=tablets_path,
        emit_tablets=emit_tablets,
        tablet_expiry_days=tablet_expiry_days,
        emit_ledger=emit_ledger,
    )
    return {**result, "verdict": _verdict(text), "findings_count": len(findings)}


@lru_cache(maxsize=4096)
def _glob_match(path: str, glob: str) -> bool:
    """Match path segments from the repository root. ** may span zero segments."""
    head, _, rest = glob.partition("/")
    name, _, tail = path.partition("/")
    if head == "**":
        return (
            not rest
            or _glob_match(path, rest)
            or bool(tail and _glob_match(tail, glob))
        )
    return fnmatchcase(name, head) and (
        not rest and not tail or bool(rest and tail and _glob_match(tail, rest))
    )


def evaluate_compiled_scar_rules(
    diff_files: Sequence[str | Path],
    base_ref: str = "origin/main",
    repo_root: str | Path = ".",
    *,
    rules_path: Path | None = None,
    current_wave_index: int | None = None,
    diff_texts: Mapping[str, str] | None = None,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Check current changed-file contents, preserving multiline AST context and line numbers.

    The caller supplies the file set relative to base_ref. No git process is required.
    """
    start = time.perf_counter()
    root = Path(repo_root)
    rules = []
    for row in _read_rules(
        Path(rules_path) if rules_path else root / COMPILED_RULES_RELPATH
    ):
        rule = CompiledScarRule.from_dict(row)
        if (
            current_wave_index is not None
            and current_wave_index - rule.created_wave_index >= rule.expires_after_waves
        ):
            continue
        rules.append(rule)
    violations = []
    checked = 0
    seen = set()
    for raw in diff_files if rules else ():
        path = Path(raw)
        if path.is_absolute():
            try:
                path = path.relative_to(root.absolute())
            except ValueError:
                continue
        rel = path.as_posix().replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        if rel == ".ops" or rel.startswith(".ops/"):
            continue
        if rel in seen or ".." in rel.split("/") or rel.startswith("/") or ":" in rel:
            continue
        seen.add(rel)
        language = _language(rel)
        applicable = [
            r
            for r in rules
            if r.language in ("generic", language)
            and (
                not r.affected_globs
                or any(_glob_match(rel, g) for g in r.affected_globs)
            )
        ]
        if not applicable:
            continue
        text = diff_texts.get(rel) if diff_texts is not None else None
        if text is None:
            try:
                text = (root / rel).read_text(encoding="utf-8-sig", errors="replace")
            except (FileNotFoundError, IsADirectoryError):
                continue
        checked += 1
        source = (
            _PythonSource(text)
            if any(r.kind == "ast_predicate" for r in applicable)
            else None
        )
        for rule in applicable:
            for line in sorted(set(_matches(rule, text, source))):
                violations.append(
                    {
                        "rule_id": rule.rule_id,
                        "severity": rule.severity,
                        "path": rel,
                        "line": line,
                        "reason": rule.reason,
                        "pattern_or_ast_predicate": rule.pattern_or_ast_predicate,
                        "source_pr": rule.source_pr,
                    }
                )
    if emit_ledger:
        _emit_rsi_decision_effect(
            event="rsi.scar_compiler.rules_evaluated",
            activation_mechanism="fractalpus/rsi/scar_compiler.py:evaluate_compiled_scar_rules",
            before=f"rules={len(rules)}:diff_files={len(diff_files)}",
            after=f"checked={checked}:violations={len(violations)}:passed={not violations}",
            receipt_id=f"scar_eval:{checked}:{len(violations)}:{len(rules)}",
            effective=bool(checked > 0 or violations),
            ops_dir=root / ".ops",
            detail={
                "rules_evaluated": len(rules),
                "files_checked": checked,
                "violations_caught": len(violations),
                "passed": not violations,
            },
        )
    return {
        "passed": not violations,
        "violations": violations,
        "rules_evaluated": len(rules),
        "files_checked": checked,
        "elapsed_ms": (time.perf_counter() - start) * 1000,
    }
