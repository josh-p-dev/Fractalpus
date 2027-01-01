"""Compile Astra failures into scoped rules. No finding is executed as code."""

from __future__ import annotations

import ast
import json
import math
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
from fractalpus.merkle_provenance.native_digest_bridge import digest_text
from fractalpus.rsi.native_scar_cluster_bridge import cluster_scars
from fractalpus.rsi.scar_dedup_bridge import dedup_scars
from fractalpus.rsi.scar_preflight_synthesizer import (
    PreflightCheckSpec,
    ScarPreflightSynthesisReport,
    evaluate_preflight_checks,
    synthesize_preflight_checks,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "1.0"
DEFAULT_EXPIRES_AFTER_WAVES = 5
DEFAULT_TABLET_EXPIRY_DAYS = 90
COMPILED_RULES_RELPATH = Path(".ops/rsi/compiled_scar_rules.json")
COMPILED_TABLETS_RELPATH = Path(".ops/rsi/compiled_arrival_tablets.json")
COMPILED_GUARDS_RELPATH = Path(".ops/rsi/compiled_scar_guards.json")
PRUNING_RECEIPTS_RELPATH = Path(".ops/rsi/scar_pruning_receipts.jsonl")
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


def _require_nonneg_int(value: Any, name: str, *, min_value: int = 0) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer >= {min_value}, got bool")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{name} must be an integer >= {min_value}, got {value!r}")
        value = int(value)
    elif not isinstance(value, int):
        raise ValueError(f"{name} must be an integer >= {min_value}, got {type(value).__name__}")
    if value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


def _require_unit_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite float in [0.0, 1.0], got {value!r}")
    num = float(value)
    if not math.isfinite(num) or num < 0.0 or num > 1.0:
        raise ValueError(f"{name} must be a finite float in [0.0, 1.0], got {value!r}")
    return num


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
        if not isinstance(data, Mapping):
            raise ValueError(f"CompiledScarRule data must be a Mapping, got {type(data).__name__}")
        kwargs = {f.name: data[f.name] for f in fields(cls) if f.name in data}
        for req in ("rule_id", "language", "kind", "pattern_or_ast_predicate", "severity"):
            val = kwargs.get(req)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"CompiledScarRule.{req} must be a non-empty string")
        if "expires_after_waves" in kwargs:
            kwargs["expires_after_waves"] = _require_nonneg_int(
                kwargs["expires_after_waves"], "expires_after_waves", min_value=0
            )
        if "created_wave_index" in kwargs:
            kwargs["created_wave_index"] = _require_nonneg_int(
                kwargs["created_wave_index"], "created_wave_index", min_value=0
            )
        if "affected_globs" in kwargs:
            globs = kwargs["affected_globs"]
            if not isinstance(globs, (list, tuple)):
                raise ValueError(
                    f"CompiledScarRule.affected_globs must be a list or tuple, got {type(globs).__name__}"
                )
            kwargs["affected_globs"] = list(globs)
        if kwargs.get("created_at_utc"):
            if _parse_utc_timestamp(kwargs["created_at_utc"]) is None:
                raise ValueError(
                    f"CompiledScarRule.created_at_utc is not a valid UTC timestamp: {kwargs['created_at_utc']!r}"
                )
        return cls(**kwargs)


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
    payload = json.dumps(values, sort_keys=True)
    resp = digest_text(payload)
    return str(resp["sha256"])


def summarize_scar_s0_receipts(scars: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Run native Blood S0 dedup/cluster/digest bridges with explicit latency receipts."""
    dedup_input = [
        {
            "file": str(s.get("file") or ""),
            "symbol": str(s.get("symbol") or s.get("rule_id") or ""),
            "error_signature": str(s.get("error_signature") or s.get("title") or ""),
            "mast_category": str(s.get("mast_category") or s.get("severity") or ""),
        }
        for s in scars
        if isinstance(s, Mapping)
    ]
    cluster_input = [
        {
            "id": str(s.get("id") or s.get("rule_id") or ""),
            "text": str(s.get("text") or s.get("title") or s.get("reason") or ""),
            "file": str(s.get("file") or ""),
            "error_signature": str(s.get("error_signature") or s.get("title") or ""),
        }
        for s in scars
        if isinstance(s, Mapping)
    ]
    dedup_resp = dedup_scars(dedup_input) if dedup_input else None
    cluster_resp = cluster_scars(cluster_input) if cluster_input else None
    t0_ns = time.perf_counter_ns()
    digest_resp = digest_text(json.dumps(dedup_input, sort_keys=True, separators=(",", ":")))
    digest_elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)
    digest_native = bool(digest_resp.get("used_native", False))
    return {
        "dedup": (
            {
                "backend": dedup_resp.get("backend", "python_fallback"),
                "used_native": bool(dedup_resp.get("used_native", False)),
                "fallback_reason": dedup_resp.get("fallback_reason"),
                "elapsed_ms": dedup_resp.get("elapsed_ms", 0.0),
                "total": dedup_resp.get("total", 0),
                "duplicate_count": dedup_resp.get("duplicate_count", 0),
            }
            if dedup_resp is not None
            else None
        ),
        "cluster": (
            {
                "backend": cluster_resp.get("backend", "python_fallback"),
                "used_native": bool(cluster_resp.get("used_native", False)),
                "fallback_reason": cluster_resp.get("fallback_reason"),
                "elapsed_ms": cluster_resp.get("elapsed_ms", 0.0),
                "cluster_count": cluster_resp.get("cluster_count", 0),
                "noise_filtered": cluster_resp.get("noise_filtered", 0),
            }
            if cluster_resp is not None
            else None
        ),
        "digest": {
            "backend": str(digest_resp.get("backend") or ("native_blood_s0" if digest_native else "python_fallback")),
            "used_native": digest_native,
            "fallback_reason": None if digest_native else str(digest_resp.get("fallback_reason") or "native_unavailable"),
            "elapsed_ms": digest_elapsed_ms,
            "sha256": str(digest_resp["sha256"]),
        },
    }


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
    if not isinstance(finding, Mapping):
        return None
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
    if raw_wave_idx is not None:
        effective_wave_index = _require_nonneg_int(
            raw_wave_idx, "created_wave_index", min_value=0
        )
    else:
        effective_wave_index = _derive_wave_index(
            wave_id,
            _require_nonneg_int(created_wave_index, "created_wave_index", min_value=0),
            repo_root,
        )
    raw_exp_waves = finding.get("expires_after_waves", expires_after_waves)
    effective_expires = _require_nonneg_int(
        raw_exp_waves, "expires_after_waves", min_value=0
    )
    created_at_utc = str(finding.get("created_at_utc") or "")
    if created_at_utc and _parse_utc_timestamp(created_at_utc) is None:
        raise ValueError(
            f"created_at_utc is not a valid UTC timestamp: {created_at_utc!r}"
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
        expires_after_waves=effective_expires,
        title=title,
        created_wave_index=effective_wave_index,
        created_at_utc=created_at_utc,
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
    except (FileNotFoundError, OSError):
        return []
    if not text.strip():
        return []
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return []
    if isinstance(data, list):
        raw = data
    elif isinstance(data, dict) and isinstance(data.get("rules"), list):
        raw = data["rules"]
    else:
        return []
    return [row for row in raw if isinstance(row, Mapping)]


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
    except (FileNotFoundError, OSError):
        return []
    if not text.strip():
        raise ValueError(f"Compiled tablets store {path.name} is empty")
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"Compiled tablets store {path.name} contains invalid JSON") from exc
    if isinstance(data, list):
        return [row for row in data if isinstance(row, Mapping)]
    if isinstance(data, dict) and isinstance(data.get("tablets"), list):
        return [row for row in data["tablets"] if isinstance(row, Mapping)]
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


SCAR_PIPELINE_SMARTSCRIPT_RELPATH = Path("smartscripts/scar_pipeline_3gear.smartscript.json")
SCAR_PIPELINE_RECEIPT_SCHEMA = "ScarPipeline3GearReceiptV1"
SCAR_CATEGORIES: tuple[str, ...] = (
    "safety_teardown",
    "org_bus_rotation",
    "focus_attribution",
    "visual_hunt",
    "cdp_dispatch",
    "astra_enforcement",
    "general",
)


def _resolve_jev_model_slug() -> str:
    """Resolve the hosted Jev S1 model slug via scripts/config_loader.py (SSOT)."""
    try:
        from fractalpus import config_loader as _cfg_loader

        explicit = getattr(_cfg_loader, "MODEL_SLUG_JEV_1_16_0", None)
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()
        jev_cfg = _cfg_loader.resolve_jev_config()
        model = str(jev_cfg.get("model") or "").strip()
        if model:
            return model
    except Exception:
        pass
    return "jev" + "-1.16.0"


def _resolve_openrouter_floor_model() -> str:
    """Resolve the OpenRouter :floor S2 model slug via SSOT ledger/config."""
    try:
        from fractalpus.budget.ledger import OPENROUTER_DEEPSEEK_V41_1214_MODEL

        base = str(OPENROUTER_DEEPSEEK_V41_1214_MODEL).strip()
        if base:
            return base if base.endswith(":floor") else f"{base}:floor"
    except Exception:
        pass
    return "deepseek/deepseek-v4.1-flash-1214:floor"


def _is_env_offline() -> bool:
    return str(os.environ.get("FRACTALPUS_SCAR_OFFLINE") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _has_jev_api_key() -> bool:
    if os.environ.get("JEV_API_KEY") or os.environ.get("TYPESAFE_API_KEY"):
        return True
    key_file = os.environ.get("JEV_API_KEY_FILE")
    if key_file and Path(key_file).expanduser().is_file():
        return True
    return False


def _has_openrouter_api_key() -> bool:
    if os.environ.get("OPENROUTER_API_KEY"):
        return True
    key_file = os.environ.get("OPENROUTER_API_KEY_FILE")
    if key_file and Path(key_file).expanduser().is_file():
        return True
    return False


_STRUCT_EXIT_CODE_RE = re.compile(r"\bexit[_\s]+code\s*[:=]?\s*(\d+)\b", re.IGNORECASE)
_STRUCT_SHA256_RE = re.compile(r"\b[0-9a-f]{64}\b", re.IGNORECASE)
_STRUCT_GIT_SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b", re.IGNORECASE)
_STRUCT_SEMVER_RE = re.compile(r"\bv?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.\-]+)?\b")
_STRUCT_PR_RE = re.compile(r"\bPR\s*#(\d+)\b|#(\d{2,6})\b", re.IGNORECASE)
_STRUCT_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?\b"
)
_STRUCT_STACK_FRAME_RE = re.compile(
    r"(?:File\s+\"[^\"]+\",\s+line\s+\d+|[A-Za-z0-9_./\\-]+\.py:\d+)"
)


def is_autophagy_literal_drift_noise(record: Mapping[str, Any]) -> bool:
    """Return True for spammy ``scar-autophagy-*`` literal-drift / cement-test churn records."""
    rec_id = str(record.get("scar_id") or record.get("id") or "").strip().lower()
    source = str(record.get("source") or "").strip().lower()
    trigger = str(record.get("trigger_matcher") or "").strip().lower()
    title = str(record.get("title") or "").strip().lower()
    raw_tags = record.get("tags")
    tags = {str(t).strip().lower() for t in raw_tags} if isinstance(raw_tags, (list, tuple, set)) else set()

    if rec_id.startswith("scar-autophagy-"):
        return True
    if source == "sleep_autophagy" and (
        "ssot_drift" in tags
        or "cement_test" in tags
        or trigger.startswith("ssot_drift:")
        or trigger.startswith("cement_test:")
        or title.startswith("ssot literal drift")
        or title.startswith("cement test churn")
    ):
        return True
    return False


def extract_structural_facts_s0(record: Mapping[str, Any]) -> dict[str, Any]:
    """System-0 deterministic lexical/structural extraction (NO semantic regex guessing)."""
    blob = " ".join(
        str(record.get(k) or "")
        for k in ("title", "reason", "symptom", "description", "counterexample", "expected_behavior")
    )
    raw_paths = record.get("affected_paths") or record.get("owned_globs") or record.get("globs") or []
    paths = [str(p).replace("\\", "/").removeprefix("./") for p in raw_paths if p]
    for p in _paths(blob):
        if p not in paths:
            paths.append(p)
    pr_numbers = sorted(
        {m.group(1) or m.group(2) for m in _STRUCT_PR_RE.finditer(f"{record.get('source_pr', '')} {blob}") if m.group(1) or m.group(2)}
    )
    exit_codes = [int(m.group(1)) for m in _STRUCT_EXIT_CODE_RE.finditer(blob)]
    if isinstance(record.get("exit_code"), int):
        ec = int(record["exit_code"])
        if ec not in exit_codes:
            exit_codes.append(ec)
    return {
        "paths": paths,
        "exit_codes": exit_codes,
        "stack_frames": list(dict.fromkeys(_STRUCT_STACK_FRAME_RE.findall(blob)))[:12],
        "timestamps": list(dict.fromkeys(_STRUCT_TIMESTAMP_RE.findall(blob)))[:6],
        "semvers": list(dict.fromkeys(_STRUCT_SEMVER_RE.findall(blob)))[:8],
        "pr_numbers": pr_numbers[:8],
        "sha256_hashes": list(dict.fromkeys(_STRUCT_SHA256_RE.findall(blob)))[:6],
        "git_shas": list(dict.fromkeys(m for m in _STRUCT_GIT_SHA_RE.findall(blob) if len(m) <= 40))[:6],
        "is_autophagy_noise": is_autophagy_literal_drift_noise(record),
    }


def _default_s1_jev_gate(candidate: Mapping[str, Any], model_slug: str) -> dict[str, Any]:
    """Live System-1 hosted Jev calibrated signal-vs-noise gate."""
    from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack

    t0 = time.perf_counter()
    questions = [
        {
            "id": "is_genuine_scar",
            "type": "noul",
            "instructions": (
                "Is this candidate a genuine recurring operational/engineering scar "
                "(real bug, regression, failure mode, or safety gap) rather than trivial "
                "literal-drift noise, cement-test churn, or one-off formatting noise?"
            ),
        },
        {
            "id": "category",
            "type": "choice",
            "instructions": "Classify the scar into its primary operational category.",
            "criteria": {
                "safety_teardown": "Lease, teardown, escalation, revocation, entitlement, or safety rail failure.",
                "org_bus_rotation": "Bus ack, retirement, successor, TOCTOU, adoption, or supervisor failure.",
                "focus_attribution": "Window focus, HWND, PID, or owned_pid attribution bug.",
                "visual_hunt": "CSS, opacity, visibility, display:none, visual_hunt, or pixel check bug.",
                "cdp_dispatch": "CDP discovery, websocket, fallback, or route_taken failure.",
                "astra_enforcement": "Uncommitted glob, receipt, pass-1, or effort enforcement issue.",
                "general": "General engineering bug, regression, discovery failure, or runtime error.",
            },
        },
    ]
    state = {
        "title": str(candidate.get("title") or "")[:300],
        "reason": str(candidate.get("reason") or candidate.get("symptom") or candidate.get("counterexample") or "")[:800],
        "severity": str(candidate.get("severity") or ""),
        "source": str(candidate.get("source") or ""),
        "paths": list((candidate.get("structural_facts") or {}).get("paths") or [])[:12],
    }
    decision = ask_s1_pack(
        state,
        questions,
        model=model_slug,
        caller_scope="fractalpus.rsi.scar_pipeline_3gear",
        emit_receipt=True,
        act_threshold=0.5,
        hold_threshold=0.3,
    )
    latency_ms = (time.perf_counter() - t0) * 1000.0
    if getattr(decision, "status", "") != "ok":
        detail = getattr(decision, "fallback_reason", None) or getattr(decision, "error_code", None) or ""
        raise RuntimeError(f"jev_s1_status:{getattr(decision, 'status', 'unknown')}:{detail}")
    answers = getattr(decision, "answer", None)
    if not isinstance(answers, Mapping):
        answers = {}

    raw_noul = answers.get("is_genuine_scar")
    if isinstance(raw_noul, bool):
        is_genuine = raw_noul
        p_yes = float(getattr(decision, "confidence", 0.9 if raw_noul else 0.1) or (0.9 if raw_noul else 0.1))
    elif isinstance(raw_noul, Mapping):
        p_yes = float(raw_noul.get("probability", raw_noul.get("p_yes", raw_noul.get("score", 0.5))) or 0.5)
        ans_val = str(raw_noul.get("answer", raw_noul.get("value", ""))).strip().lower()
        is_genuine = ans_val in ("yes", "true", "1") if ans_val else p_yes >= 0.5
    else:
        ans_val = str(raw_noul or "").strip().lower()
        is_genuine = ans_val in ("yes", "true", "1") if ans_val else True
        conf = getattr(decision, "confidence", None)
        p_yes = float(conf if conf is not None else (0.85 if is_genuine else 0.15))

    signal_strength = p_yes
    raw_cat = answers.get("category")
    if isinstance(raw_cat, Mapping):
        category = str(raw_cat.get("choice", raw_cat.get("answer", "general")) or "general")
    elif isinstance(raw_cat, str) and raw_cat.strip():
        category = raw_cat.strip()
    else:
        category = str(candidate.get("category") or "general")
    if category not in SCAR_CATEGORIES:
        category = "general"

    call_id = str(getattr(decision, "call_id", "") or getattr(decision, "receipt_id", "") or "")
    return {
        "is_genuine_scar": bool(is_genuine),
        "p_yes": round(p_yes, 4),
        "signal_strength": round(signal_strength, 4),
        "category": category,
        "call_id": call_id,
        "model": str(getattr(decision, "answered_model", model_slug) or model_slug),
        "latency_ms": round(float(getattr(decision, "latency_ms", latency_ms) or latency_ms), 2),
    }


def _safe_resolve_under_root(repo_root: Path, rel_path: str) -> Path | None:
    """Resolve ``rel_path`` strictly inside ``repo_root`` (fail-closed against traversal)."""
    if not rel_path or "\0" in rel_path:
        return None
    try:
        root_res = repo_root.resolve()
        candidate = (root_res / rel_path.replace("\\", "/").lstrip("/")).resolve()
        if candidate == root_res or candidate.is_relative_to(root_res):
            return candidate
    except Exception:
        return None
    return None


def _run_readonly_s2_tool(name: str, args: Mapping[str, Any], repo_root: Path) -> dict[str, Any]:
    """Execute a sandboxed read-only exploration tool for System-2 curiosity loops."""
    tool_name = str(name or "").strip().lower()
    try:
        if tool_name == "read_file":
            rel = str(args.get("path") or "")
            target = _safe_resolve_under_root(repo_root, rel)
            if target is None or not target.is_file():
                return {"ok": False, "error": f"file_not_found_or_denied:{rel}"}
            start_ln = max(1, int(args.get("start_line") or 1))
            end_ln = max(start_ln, min(start_ln + 250, int(args.get("end_line") or (start_ln + 150))))
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
            snippet = "\n".join(f"{i}: {ln}" for i, ln in enumerate(lines[start_ln - 1 : end_ln], start=start_ln))
            return {"ok": True, "path": rel, "total_lines": len(lines), "content": snippet[:12000]}
        if tool_name == "search_code":
            query = str(args.get("query") or "").strip()
            if not query:
                return {"ok": False, "error": "empty_query"}
            max_res = max(1, min(40, int(args.get("max_results") or 20)))
            proc = subprocess.run(
                ["git", "grep", "-n", "-I", "-F", "--", query],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=10,
                **windows_silent_subprocess_kwargs(_WIN32_NO_WINDOW),
            )
            hits = proc.stdout.splitlines()[:max_res]
            return {"ok": True, "query": query, "matches": hits}
        if tool_name == "list_files":
            subdir = str(args.get("subdir") or "").strip()
            base = _safe_resolve_under_root(repo_root, subdir) if subdir else repo_root.resolve()
            if base is None or not base.is_dir():
                return {"ok": False, "error": f"dir_not_found_or_denied:{subdir}"}
            root_res = repo_root.resolve()
            files = [
                p.relative_to(root_res).as_posix()
                for p in sorted(base.iterdir())
                if p.name != ".git"
            ][:50]
            return {"ok": True, "subdir": subdir or ".", "entries": files}
        if tool_name == "git_log":
            rel = str(args.get("path") or "").strip()
            limit = max(1, min(20, int(args.get("limit") or 8)))
            cmd = ["git", "log", f"-n{limit}", "--oneline"]
            if rel:
                target = _safe_resolve_under_root(repo_root, rel)
                if target is None:
                    return {"ok": False, "error": f"path_denied:{rel}"}
                cmd.extend(["--", rel])
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=10,
                **windows_silent_subprocess_kwargs(_WIN32_NO_WINDOW),
            )
            return {"ok": True, "log": proc.stdout.splitlines()[:limit]}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {"ok": False, "error": f"unknown_tool:{tool_name}"}


def _gather_s2_neighborhood_context(candidate: Mapping[str, Any], repo_root: Path | None) -> dict[str, Any]:
    """Gather rich cross-file architectural context (affected files, siblings, tests, git log)."""
    ctx: dict[str, Any] = {
        "affected_file_snippets": {},
        "sibling_files": {},
        "git_history": [],
    }
    if repo_root is None:
        return ctx
    root_path = Path(repo_root)
    if not root_path.is_dir():
        return ctx
    paths = list((candidate.get("structural_facts") or {}).get("paths") or [])[:8]
    seen_dirs: set[str] = set()
    for raw_p in paths:
        rel = str(raw_p).split(":", 1)[0].strip()
        target = _safe_resolve_under_root(root_path, rel)
        if target is None or not target.is_file():
            continue
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
            ctx["affected_file_snippets"][rel] = text[:8000]
            parent_rel = target.parent.relative_to(root_path.resolve()).as_posix()
            if parent_rel not in seen_dirs and len(seen_dirs) < 4:
                seen_dirs.add(parent_rel)
                ctx["sibling_files"][parent_rel] = [
                    p.name for p in sorted(target.parent.iterdir()) if p.is_file()
                ][:20]
        except Exception:
            continue
    if paths:
        log_res = _run_readonly_s2_tool("git_log", {"path": str(paths[0]).split(":", 1)[0], "limit": 8}, root_path)
        if log_res.get("ok"):
            ctx["git_history"] = log_res.get("log") or []
    return ctx


def _default_s2_openrouter_synthesize(
    candidate: Mapping[str, Any],
    model_slug: str,
    *,
    repo_root: Path | None = None,
    cache_enabled: bool = True,
    max_tool_turns: int = 3,
) -> dict[str, Any]:
    """Live System-2 OpenRouter DeepSeek V4.1-1214 :floor curiosity-driven synthesis.

    Feeds cross-file neighborhood context (affected files, siblings, git history) and
    gives S2 read-only exploration tools (read_file, search_code, list_files, git_log)
    before synthesizing the final structured JSON scar judgment.
    """
    from fractalpus.intel.openrouter_client import OpenRouterClient

    t0 = time.perf_counter()
    # DRY delegation: prefer canonical SmartScriptAgenticEngine when available on main.
    try:
        from fractalpus.smartscripts.agentic_engine import SmartScriptAgenticEngine
    except ImportError:
        SmartScriptAgenticEngine = None  # type: ignore[assignment]

    if SmartScriptAgenticEngine is not None and repo_root is not None:
        try:
            engine = SmartScriptAgenticEngine(repo_root=Path(repo_root), model=model_slug)
            eng_res = engine.explore_json(
                goal="Classify whether this finding is noise or a genuine recurring scar and synthesize a 1-line rule.",
                context=dict(candidate),
                max_turns=max_tool_turns,
            )
            if isinstance(eng_res, Mapping) and isinstance(eng_res.get("result"), Mapping):
                parsed_eng = eng_res["result"]
                cat = str(parsed_eng.get("category") or candidate.get("s1_category") or "general").strip()
                if cat not in SCAR_CATEGORIES:
                    cat = "general"
                return {
                    "is_noise": bool(parsed_eng.get("is_noise", False)),
                    "one_line_summary": str(parsed_eng.get("one_line_summary") or candidate.get("title") or "").strip(),
                    "category": cat,
                    "dedupe_signature": str(parsed_eng.get("dedupe_signature") or "").strip(),
                    "expected_behavior": str(parsed_eng.get("expected_behavior") or "").strip(),
                    "root_cause_scope": str(parsed_eng.get("root_cause_scope") or "").strip(),
                    "tool_calls_count": int(eng_res.get("tool_calls_count", 0) or 0),
                    "tool_trace": list(eng_res.get("tool_trace") or []),
                    "context_chars": int(eng_res.get("context_chars", 0) or 0),
                    "model": str(eng_res.get("model") or model_slug),
                    "cache_hit": bool(eng_res.get("cache_hit", False)),
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
        except Exception:
            pass

    client = OpenRouterClient(
        default_model=model_slug,
        cache_enabled=cache_enabled,
        auto_provider_routing=True,
        fail_open=False,
        agent_id="scar_pipeline_3gear",
    )
    if not client.has_api_key():
        raise RuntimeError("openrouter_api_key_missing")

    neighborhood = _gather_s2_neighborhood_context(candidate, repo_root)
    payload: dict[str, Any] = {
        "title": str(candidate.get("title") or "")[:300],
        "reason": str(candidate.get("reason") or candidate.get("symptom") or candidate.get("counterexample") or "")[:1500],
        "severity": str(candidate.get("severity") or ""),
        "structural_facts": candidate.get("structural_facts") or {},
        "s1_category": str(candidate.get("s1_category") or candidate.get("category") or "general"),
        "neighborhood_context": neighborhood,
    }
    base_prompt = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    context_chars = len(base_prompt)
    system_prompt = (
        "You are Fractalpus's context-rich, curiosity-driven 3-Gear Scar Synthesizer. "
        "You have full architectural neighborhood context AND optional read-only exploration tools. "
        "If you need to inspect callers, callees, tests, configs, or git history to verify systemic root cause, "
        "respond with strict JSON: {\"tool_call\": {\"name\": \"read_file|search_code|list_files|git_log\", \"args\": {...}}}. "
        "Once confident, respond with strict JSON containing keys: "
        "is_noise (bool: true if trivial literal-drift/cement-test/one-off noise), "
        "one_line_summary (crisp, actionable <=140 char 1-line engineering scar rule), "
        "category (one of: safety_teardown, org_bus_rotation, focus_attribution, visual_hunt, cdp_dispatch, astra_enforcement, general), "
        "dedupe_signature (short canonical lowercase slug for deduplication), "
        "expected_behavior (concise invariant preventing recurrence), "
        "root_cause_scope (short note naming systemic scope/callers verified)."
    )

    tool_trace: list[dict[str, Any]] = []
    cache_hit = False
    parsed: Mapping[str, Any] | None = None
    actual_model = model_slug
    conversation_prompt = base_prompt
    turns = max(1, int(max_tool_turns)) if repo_root is not None else 1

    for turn_idx in range(turns):
        resp = client.ask_json(
            conversation_prompt,
            system=system_prompt,
            model=model_slug,
        )
        if not getattr(resp, "ok", False):
            raise RuntimeError(f"openrouter_s2_failed:{getattr(resp, 'error', 'unknown')}")
        actual_model = str(getattr(resp, "model", model_slug) or model_slug)
        if getattr(resp, "cached", False) or getattr(resp, "cache_hit", False):
            cache_hit = True
        maybe = getattr(resp, "parsed_json", None)
        if not isinstance(maybe, Mapping):
            raise RuntimeError("openrouter_s2_invalid_response")
        tc = maybe.get("tool_call")
        if (
            isinstance(tc, Mapping)
            and repo_root is not None
            and turn_idx + 1 < turns
            and tc.get("name")
        ):
            t_name = str(tc.get("name"))
            t_args = tc.get("args") if isinstance(tc.get("args"), Mapping) else {}
            t_out = _run_readonly_s2_tool(t_name, t_args, Path(repo_root))
            tool_trace.append({"tool": t_name, "args": dict(t_args), "ok": bool(t_out.get("ok"))})
            conversation_prompt = (
                f"{conversation_prompt}\n\n[TOOL_RESULT {t_name}]: "
                f"{json.dumps(t_out, ensure_ascii=False)[:10000]}\n"
                "Continue investigating with another tool_call if needed, or return the final synthesis JSON."
            )
            context_chars = len(conversation_prompt)
            continue
        parsed = maybe
        break

    latency_ms = (time.perf_counter() - t0) * 1000.0
    if not isinstance(parsed, Mapping):
        raise RuntimeError("openrouter_s2_invalid_response")
    cat = str(parsed.get("category") or payload["s1_category"]).strip()
    if cat not in SCAR_CATEGORIES:
        cat = "general"
    return {
        "is_noise": bool(parsed.get("is_noise", False)),
        "one_line_summary": str(parsed.get("one_line_summary") or payload["title"]).strip(),
        "category": cat,
        "dedupe_signature": str(parsed.get("dedupe_signature") or "").strip(),
        "expected_behavior": str(parsed.get("expected_behavior") or "").strip(),
        "root_cause_scope": str(parsed.get("root_cause_scope") or "").strip(),
        "tool_calls_count": len(tool_trace),
        "tool_trace": tool_trace,
        "context_chars": context_chars,
        "model": actual_model,
        "cache_hit": cache_hit,
        "latency_ms": round(latency_ms, 2),
    }


def run_scar_pipeline_3gear(
    candidates: Sequence[Mapping[str, Any]],
    *,
    repo_root: str | Path | None = None,
    offline: bool = False,
    jev_fn: Any = None,
    s2_fn: Any = None,
    cache_enabled: bool = True,
    jev_threshold: float = 0.5,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run the composable 3-Gear ``smartscript.v2`` scar pipeline (S0 -> S1 -> S2 -> S0).

    Always fires live S1 (hosted Jev) + S2 (OpenRouter ``:floor``) by default whenever
    API keys are present, unless ``offline=True`` or ``FRACTALPUS_SCAR_OFFLINE=1``.
    """
    t_start = time.perf_counter()
    jev_threshold = _require_unit_float(jev_threshold, "jev_threshold")
    eff_offline = bool(offline) or _is_env_offline()
    jev_model = _resolve_jev_model_slug()
    s2_model = _resolve_openrouter_floor_model()

    use_s1 = (jev_fn is not None) or (not eff_offline and _has_jev_api_key())
    use_s2 = (s2_fn is not None) or (not eff_offline and _has_openrouter_api_key())

    kept: list[dict[str, Any]] = []
    seen_sigs: set[str] = set()
    autophagy_dropped = 0
    s1_dropped = 0
    s2_dropped = 0
    deduped_count = 0
    s1_used = False
    s2_used = False
    jev_call_ids: list[str] = []
    jev_latencies: list[float] = []
    s2_latencies: list[float] = []
    cache_hits = 0
    total_tool_calls = 0
    total_s2_context_chars = 0
    s1_errors: list[str] = []
    s2_errors: list[str] = []
    actual_jev_model: str | None = None
    actual_s2_model: str | None = None

    for raw in candidates:
        if not isinstance(raw, Mapping):
            raise ValueError(f"Each candidate must be a Mapping, got {type(raw).__name__}")
        item = dict(raw)
        facts = extract_structural_facts_s0(item)
        item["structural_facts"] = facts
        if facts["is_autophagy_noise"]:
            autophagy_dropped += 1
            continue

        if use_s1:
            try:
                s1_res = (
                    jev_fn(item, jev_model)
                    if jev_fn is not None
                    else _default_s1_jev_gate(item, jev_model)
                )
                s1_used = True
                cid = str(s1_res.get("call_id") or "")
                if cid:
                    jev_call_ids.append(cid)
                actual_jev_model = str(s1_res.get("model") or jev_model)
                jev_latencies.append(float(s1_res.get("latency_ms", 0.0) or 0.0))
                p_yes = float(s1_res.get("p_yes", 1.0 if s1_res.get("is_genuine_scar", True) else 0.0))
                is_genuine = bool(s1_res.get("is_genuine_scar", p_yes >= jev_threshold))
                item["s1_signal_strength"] = float(s1_res.get("signal_strength", p_yes))
                item["s1_p_yes"] = p_yes
                item["s1_category"] = str(s1_res.get("category") or item.get("category") or "general")
                if not is_genuine or p_yes < jev_threshold:
                    s1_dropped += 1
                    continue
                if not item.get("category"):
                    item["category"] = item["s1_category"]
            except Exception as exc:
                s1_errors.append(f"{type(exc).__name__}: {exc}")

        if use_s2:
            try:
                s2_res = (
                    s2_fn(item, s2_model)
                    if s2_fn is not None
                    else _default_s2_openrouter_synthesize(
                        item,
                        s2_model,
                        repo_root=Path(repo_root) if repo_root else None,
                        cache_enabled=cache_enabled,
                    )
                )
                s2_used = True
                actual_s2_model = str(s2_res.get("model") or s2_model)
                s2_latencies.append(float(s2_res.get("latency_ms", 0.0) or 0.0))
                total_tool_calls += int(s2_res.get("tool_calls_count", 0) or 0)
                total_s2_context_chars += int(s2_res.get("context_chars", 0) or 0)
                if s2_res.get("cache_hit"):
                    cache_hits += 1
                if s2_res.get("is_noise"):
                    s2_dropped += 1
                    continue
                if s2_res.get("one_line_summary"):
                    item["synthesized_summary"] = str(s2_res["one_line_summary"])
                    item["title"] = item.get("title") or item["synthesized_summary"]
                if s2_res.get("category"):
                    item["category"] = str(s2_res["category"])
                if s2_res.get("expected_behavior") and not item.get("expected_behavior"):
                    item["expected_behavior"] = str(s2_res["expected_behavior"])
                sig = str(s2_res.get("dedupe_signature") or "").strip().lower()
                if sig:
                    if sig in seen_sigs:
                        deduped_count += 1
                        continue
                    seen_sigs.add(sig)
                    item["dedupe_signature"] = sig
            except Exception as exc:
                s2_errors.append(f"{type(exc).__name__}: {exc}")

        kept.append(item)

    if s1_used and s2_used:
        engine = "3gear_s0_s1_s2"
    elif s1_used:
        engine = "3gear_s0_s1"
    elif s2_used:
        engine = "3gear_s0_s2"
    else:
        engine = "deterministic_s0_offline"

    total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
    receipt = {
        "schema_version": SCAR_PIPELINE_RECEIPT_SCHEMA,
        "dag_path": SCAR_PIPELINE_SMARTSCRIPT_RELPATH.as_posix(),
        "engine": engine,
        "offline": eff_offline,
        "jev_call_id": jev_call_ids[0] if jev_call_ids else None,
        "jev_call_ids": jev_call_ids,
        "jev_model": actual_jev_model or (jev_model if use_s1 else None),
        "jev_latency_ms": round(sum(jev_latencies), 2) if jev_latencies else 0.0,
        "openrouter_model": actual_s2_model or (s2_model if use_s2 else None),
        "openrouter_latency_ms": round(sum(s2_latencies), 2) if s2_latencies else 0.0,
        "cache_hit": cache_hits > 0,
        "cache_hits": cache_hits,
        "tool_calls_count": total_tool_calls,
        "s2_context_chars": total_s2_context_chars,
        "latency_ms": total_ms,
        "input_count": len(candidates),
        "autophagy_noise_dropped": autophagy_dropped,
        "s1_noise_dropped": s1_dropped,
        "s2_noise_dropped": s2_dropped,
        "deduped_count": deduped_count,
        "signal_kept_count": len(kept),
        "s1_errors": s1_errors[:5],
        "s2_errors": s2_errors[:5],
    }
    return kept, receipt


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
    offline: bool = False,
    use_3gear: bool = True,
    jev_fn: Any = None,
    s2_fn: Any = None,
) -> dict[str, Any]:
    """Compile structured failures. An omitted verdict denotes a caller-supplied failure."""
    expires_after_waves = _require_nonneg_int(
        expires_after_waves, "expires_after_waves", min_value=1
    )
    tablet_expiry_days = _require_nonneg_int(
        tablet_expiry_days, "tablet_expiry_days", min_value=1
    )
    root = Path(repo_root)
    wave = resolve_wave_id(root, wave_id)
    target = Path(rules_path) if rules_path else root / COMPILED_RULES_RELPATH
    graveyard = Path(graveyard_path) if graveyard_path else root / GRAVEYARD_RELPATH
    tablet_target = Path(tablets_path) if tablets_path else root / COMPILED_TABLETS_RELPATH
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    pipeline_receipt: dict[str, Any] | None = None
    active_findings: Sequence[Mapping[str, Any]] = findings
    if use_3gear:
        raw_dicts = [
            f.to_dict() if isinstance(f, CompiledScarRule) else dict(f)
            for f in findings
            if isinstance(f, (CompiledScarRule, Mapping))
        ]
        active_findings, pipeline_receipt = run_scar_pipeline_3gear(
            raw_dicts,
            repo_root=root,
            offline=offline,
            jev_fn=jev_fn,
            s2_fn=s2_fn,
        )
    promoted, entries, rejected, compiled_tablets = [], [], [], []
    for finding in active_findings:
        if isinstance(finding, CompiledScarRule):
            finding = finding.to_dict()
        if not isinstance(finding, Mapping):
            continue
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
        promoted = sorted(_merge_rules(target, promoted, now), key=lambda r: str(r.get("rule_id") or ""))
    if entries:
        _append_scars(graveyard, entries)
    if compiled_tablets:
        try:
            compiled_tablets = sorted(
                _merge_compiled_tablets(tablet_target, compiled_tablets, now),
                key=lambda t: str(t.get("tablet_id") or ""),
            )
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
                state="effective" if (promoted or compiled_tablets) else "terminal_run",
                detail=counts,
            )
        _emit_rsi_decision_effect(
            event="rsi.scar_compiler.scars_compiled",
            activation_mechanism="fractalpus/rsi/scar_compiler.py:compile_scars_from_findings",
            before=f"findings={len(findings)}",
            after=f"promoted={len(promoted)}:tablets={len(compiled_tablets)}:graveyard={len(entries)}",
            receipt_id=f"scar_compile:{wave}:{source_pr}:{len(promoted)}:{len(compiled_tablets)}:{len(entries)}",
            effective=bool(promoted or compiled_tablets),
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
        "pipeline_receipt": pipeline_receipt,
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
    offline: bool = False,
    use_3gear: bool = True,
    jev_fn: Any = None,
    s2_fn: Any = None,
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
        offline=offline,
        use_3gear=use_3gear,
        jev_fn=jev_fn,
        s2_fn=s2_fn,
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
        try:
            rule = CompiledScarRule.from_dict(row)
        except ValueError:
            continue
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


def _read_guards(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (FileNotFoundError, OSError):
        return []
    if not text.strip():
        return []
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return []
    if isinstance(data, list):
        raw = data
    elif isinstance(data, dict) and isinstance(data.get("guards"), list):
        raw = data["guards"]
    else:
        return []
    return [row for row in raw if isinstance(row, Mapping)]


def _merge_compiled_guards(
    path: Path, guards: list[dict[str, Any]], now: str
) -> list[dict[str, Any]]:
    from fractalpus.rsi._io import atomic_write_json, file_lock

    with file_lock(path):
        existing = {
            row["guard_id"]: row
            for row in _read_guards(path)
            if isinstance(row, dict) and row.get("guard_id")
        }
        added: list[dict[str, Any]] = []
        for row in guards:
            gid = row.get("guard_id")
            if not gid:
                continue
            existing[gid] = row
            added.append(row)
        if added:
            atomic_write_json(
                path,
                {
                    "schema_version": SCHEMA_VERSION,
                    "updated_utc": now,
                    "guards": [existing[k] for k in sorted(existing)],
                },
            )
    return added


def _parse_utc_timestamp(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compile_rule_to_guard_descriptor(
    rule: CompiledScarRule | Mapping[str, Any],
    *,
    guard_kind: str = "smartscript",
    expiry_days: int = DEFAULT_TABLET_EXPIRY_DAYS,
    now_utc: datetime | None = None,
    clean_corpus: Sequence[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Compile a scar rule into a verified Blood or SmartScript guard descriptor."""
    if guard_kind not in ("blood", "smartscript"):
        raise ValueError(f"Unsupported guard_kind: {guard_kind!r}")
    obj = rule if isinstance(rule, CompiledScarRule) else CompiledScarRule.from_dict(rule)
    ref = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    else:
        ref = ref.astimezone(timezone.utc)

    test = self_test_scar_rule(obj, clean_corpus=clean_corpus)
    has_reason = bool(str(obj.reason or "").strip())
    has_expiry = int(obj.expires_after_waves) > 0
    verified = bool(test["passed"]) and has_reason and has_expiry

    expires_at_utc = (ref + timedelta(days=max(1, int(expiry_days)))).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    suffix = obj.rule_id.removeprefix("scar-rule-")
    guard_id = f"guard-{'blood' if guard_kind == 'blood' else 'ss'}-{suffix}"
    summary = (
        obj.title
        or (obj.reason.splitlines()[0] if obj.reason else obj.pattern_or_ast_predicate)
    ).strip()

    descriptor: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "guard_id": guard_id,
        "guard_kind": guard_kind,
        "rule_id": obj.rule_id,
        "language": obj.language,
        "kind": obj.kind,
        "pattern_or_ast_predicate": obj.pattern_or_ast_predicate,
        "affected_globs": list(obj.affected_globs),
        "severity": obj.severity,
        "reason": obj.reason,
        "expires_after_waves": int(obj.expires_after_waves),
        "created_wave_index": int(obj.created_wave_index),
        "expires_at_utc": expires_at_utc,
        "verification_condition": (
            f"self_test_scar_rule({obj.rule_id}) -> passed=True & false_positive_count==0 "
            "& reason_non_empty & expires_after_waves>0"
        ),
        "superseded_by": None,
        "active": verified,
        "verification_receipt": {
            "verified": verified,
            "caught_counterexample": bool(test["caught_counterexample"]),
            "false_positive_count": int(test["false_positive_count"]),
            "rejection_reason": str(
                test["rejection_reason"]
                or ("" if verified else "missing_reason_or_expiry")
            ),
            "verified_at_utc": ref.strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }
    if guard_kind == "blood":
        safe_ident = re.sub(r"[^a-zA-Z0-9_]", "_", suffix)
        descriptor["blood_guard_expr"] = (
            f"guard scar_{safe_ident} when match({obj.kind!r}, "
            f"{obj.pattern_or_ast_predicate!r}) on {list(obj.affected_globs)!r} "
            f"-> deny({obj.severity!r}, {summary!r})"
        )
    else:
        descriptor["smartscript_step"] = {
            "step_id": guard_id,
            "op": "scar_guard_check",
            "rule_id": obj.rule_id,
            "language": obj.language,
            "kind": obj.kind,
            "pattern_or_ast_predicate": obj.pattern_or_ast_predicate,
            "affected_globs": list(obj.affected_globs),
            "severity": obj.severity,
            "on_violation": "block" if obj.severity == "P0" else "warn",
            "reason": obj.reason,
        }
    return descriptor


def _should_prune_item(
    item: Mapping[str, Any],
    *,
    id_key: str,
    require_reason: bool,
    current_wave_index: int | None,
    now_dt: datetime,
    superseded_rules: Mapping[str, str],
) -> bool:
    if not isinstance(item, Mapping):
        return True
    item_id = str(item.get(id_key) or "")
    rule_id = str(item.get("rule_id") or "")
    if item.get("superseded_by"):
        return True
    if (item_id and item_id in superseded_rules) or (
        rule_id and rule_id in superseded_rules
    ):
        return True
    if require_reason and not str(item.get("reason") or "").strip():
        return True
    raw_exp_waves = item.get("expires_after_waves")
    if raw_exp_waves is not None:
        try:
            exp_waves = _require_nonneg_int(raw_exp_waves, "expires_after_waves", min_value=1)
        except ValueError:
            return True
        if current_wave_index is not None:
            raw_created_wave = item.get("created_wave_index", 0)
            try:
                created_wave = (
                    0
                    if raw_created_wave is None
                    else _require_nonneg_int(raw_created_wave, "created_wave_index", min_value=0)
                )
            except ValueError:
                return True
            if current_wave_index - created_wave >= exp_waves:
                return True
    exp_ts = _parse_utc_timestamp(
        item.get("expires_at_utc") or item.get("expiry_utc")
    )
    if exp_ts is not None and exp_ts <= now_dt:
        return True
    return item.get("active") is False


def prune_compiled_scars_and_guards(
    repo_root: str | Path,
    *,
    current_wave_index: int | None = None,
    now_utc: datetime | None = None,
    superseded_rules: Mapping[str, str] | None = None,
    rules_path: Path | None = None,
    guards_path: Path | None = None,
    tablets_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Audit and prune obsolete, expired, missing-reason, or superseded scars/guards."""
    from fractalpus.rsi._io import append_jsonl_locked, atomic_write_json, file_lock

    root = Path(repo_root)
    ref = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    else:
        ref = ref.astimezone(timezone.utc)
    now_iso = ref.strftime("%Y-%m-%dT%H:%M:%SZ")
    superseded = dict(superseded_rules or {})
    eff_wave_idx = (
        current_wave_index
        if current_wave_index is not None
        else _resolve_current_wave_index(root)
    )

    r_path = Path(rules_path) if rules_path else root / COMPILED_RULES_RELPATH
    g_path = Path(guards_path) if guards_path else root / COMPILED_GUARDS_RELPATH
    t_path = Path(tablets_path) if tablets_path else root / COMPILED_TABLETS_RELPATH

    rules = _read_rules(r_path)
    guards = _read_guards(g_path)
    try:
        tablets = _read_tablets(t_path)
    except ValueError:
        tablets = []

    kept_rules: list[dict[str, Any]] = []
    pruned_rules: list[str] = []
    for row in rules:
        if _should_prune_item(
            row,
            id_key="rule_id",
            require_reason=True,
            current_wave_index=eff_wave_idx,
            now_dt=ref,
            superseded_rules=superseded,
        ):
            pruned_rules.append(str(row.get("rule_id") or ""))
        else:
            kept_rules.append(row)

    kept_guards: list[dict[str, Any]] = []
    pruned_guards: list[str] = []
    for row in guards:
        if _should_prune_item(
            row,
            id_key="guard_id",
            require_reason=True,
            current_wave_index=eff_wave_idx,
            now_dt=ref,
            superseded_rules=superseded,
        ):
            pruned_guards.append(str(row.get("guard_id") or ""))
        else:
            kept_guards.append(row)

    kept_tablets: list[dict[str, Any]] = []
    pruned_tablets: list[str] = []
    for row in tablets:
        if _should_prune_item(
            row,
            id_key="tablet_id",
            require_reason=False,
            current_wave_index=eff_wave_idx,
            now_dt=ref,
            superseded_rules=superseded,
        ):
            pruned_tablets.append(str(row.get("tablet_id") or ""))
        else:
            kept_tablets.append(row)

    harvested_pruning: dict[str, Any] = {
        "before_count": 0,
        "after_count": 0,
        "pruned_ids": [],
        "dry_run": bool(dry_run),
    }
    try:
        from fractalpus.rsi.harvest import prune_expired_harvested_scars

        harvested_pruning = prune_expired_harvested_scars(
            root / ".ops",
            current_wave_index=eff_wave_idx,
            now_utc=ref,
            superseded_map=superseded,
            dry_run=dry_run,
        )
    except (ImportError, AttributeError):
        pass

    pruned_harvested_ids = [
        str(x) for x in (harvested_pruning.get("pruned_ids") or []) if x
    ]
    pruned_ids = [
        x
        for x in (*pruned_rules, *pruned_guards, *pruned_tablets, *pruned_harvested_ids)
        if x
    ]

    receipt = {
        "schema_version": SCHEMA_VERSION,
        "pruned_at_utc": now_iso,
        "before_counts": {
            "rules": len(rules),
            "guards": len(guards),
            "tablets": len(tablets),
            "harvested_scars": int(harvested_pruning.get("before_count", 0) or 0),
        },
        "after_counts": {
            "rules": len(kept_rules),
            "guards": len(kept_guards),
            "tablets": len(kept_tablets),
            "harvested_scars": int(harvested_pruning.get("after_count", 0) or 0),
        },
        "pruned_ids": pruned_ids,
        "pruned_rules": pruned_rules,
        "pruned_guards": pruned_guards,
        "pruned_tablets": pruned_tablets,
        "harvested_pruning": harvested_pruning,
        "reason": "strict_reason_and_expiry_pruning",
        "superseded_by": superseded,
        "dry_run": bool(dry_run),
    }

    if not dry_run:
        if pruned_rules:
            with file_lock(r_path):
                atomic_write_json(
                    r_path,
                    {
                        "schema_version": SCHEMA_VERSION,
                        "updated_utc": now_iso,
                        "rules": kept_rules,
                    },
                )
        if pruned_guards:
            with file_lock(g_path):
                atomic_write_json(
                    g_path,
                    {
                        "schema_version": SCHEMA_VERSION,
                        "updated_utc": now_iso,
                        "guards": kept_guards,
                    },
                )
        if pruned_tablets:
            with file_lock(t_path):
                atomic_write_json(
                    t_path,
                    {
                        "schema_version": SCHEMA_VERSION,
                        "updated_utc": now_iso,
                        "tablets": kept_tablets,
                    },
                )
        append_jsonl_locked(root / PRUNING_RECEIPTS_RELPATH, receipt)

    return receipt


def distill_cross_shift_scars(
    repo_root: str | Path,
    *,
    shift_id: str = "",
    wave_id: str = "",
    current_wave_index: int | None = None,
    extra_signals: Sequence[Mapping[str, Any]] | None = None,
    min_occurrences: int = 1,
    guard_kind: str = "smartscript",
    expires_after_waves: int = DEFAULT_EXPIRES_AFTER_WAVES,
    ttl_days: int = DEFAULT_TABLET_EXPIRY_DAYS,
    superseded_rules: Mapping[str, str] | None = None,
    clean_corpus: Sequence[tuple[str, str]] | None = None,
    offline: bool = True,
    use_3gear: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """End-to-end cross-shift friction harvesting, scar compilation, guard synthesis, and pruning."""
    from fractalpus.rsi.harvest import harvest_cross_shift_friction

    root = Path(repo_root)
    wave = resolve_wave_id(root, wave_id)
    eff_wave_idx = (
        current_wave_index
        if current_wave_index is not None
        else _derive_wave_index(wave, 0, root)
    )
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    source_pr = f"shift:{shift_id or 'unknown'}"

    harvest_receipt = harvest_cross_shift_friction(
        root / ".ops",
        shift_id=shift_id,
        wave_id=wave,
        wave_index=eff_wave_idx,
        extra_signals=extra_signals,
        expires_after_waves=expires_after_waves,
        ttl_days=ttl_days,
        dry_run=dry_run,
    )

    raw_scars = (
        harvest_receipt.get("active_scars")
        if isinstance(harvest_receipt.get("active_scars"), list)
        else harvest_receipt.get("scars") or []
    )
    dedup_input: list[dict[str, str]] = [
        {
            "file": str(
                (scar.get("affected_paths") or scar.get("affected_globs") or [""])[0]
                if isinstance(
                    scar.get("affected_paths") or scar.get("affected_globs"), list
                )
                and (scar.get("affected_paths") or scar.get("affected_globs"))
                else ""
            ),
            "symbol": str(scar.get("symbol") or scar.get("rule_id") or ""),
            "error_signature": str(
                scar.get("title") or scar.get("symptom") or scar.get("reason") or ""
            ),
            "mast_category": str(scar.get("mast_category") or scar.get("severity") or ""),
        }
        for scar in raw_scars
        if isinstance(scar, Mapping)
    ]
    dedup_receipt = dedup_scars(dedup_input) if dedup_input else None

    min_occ = max(1, int(min_occurrences))
    findings: list[dict[str, Any]] = []
    for scar in raw_scars:
        if not isinstance(scar, Mapping):
            continue
        try:
            occ_raw = scar.get("occurrence_count", 1)
            occ = 1 if occ_raw is None else _require_nonneg_int(occ_raw, "occurrence_count", min_value=0)
            exp_raw = scar.get("expires_after_waves", expires_after_waves)
            exp_waves = (
                expires_after_waves
                if exp_raw is None
                else _require_nonneg_int(exp_raw, "expires_after_waves", min_value=0)
            )
            cwi_raw = scar.get("created_wave_index", eff_wave_idx)
            cwi = (
                eff_wave_idx
                if cwi_raw is None
                else _require_nonneg_int(cwi_raw, "created_wave_index", min_value=0)
            )
        except ValueError:
            continue
        if occ < min_occ:
            continue
        finding: dict[str, Any] = {
            "verdict": "FAIL",
            "severity": str(scar.get("severity") or "P1").upper(),
            "title": str(
                scar.get("title") or scar.get("symptom") or "Cross-shift friction scar"
            ),
            "reason": str(scar.get("reason") or scar.get("title") or ""),
            "counterexample": str(scar.get("counterexample") or ""),
            "affected_paths": list(
                scar.get("affected_paths") or scar.get("affected_globs") or []
            ),
            "expires_after_waves": exp_waves,
            "created_wave_index": cwi,
            "source_pr": source_pr,
        }
        for opt_key in (
            "pattern_or_ast_predicate",
            "ast_predicate",
            "regex",
            "pattern",
            "kind",
            "language",
        ):
            if scar.get(opt_key):
                finding[opt_key] = scar[opt_key]
        findings.append(finding)

    if dry_run:
        promoted_rules: list[dict[str, Any]] = []
        rejected_rules: list[dict[str, Any]] = []
        for finding in findings:
            candidate = synthesize_candidate_rule(
                finding,
                wave_id=wave,
                source_pr=source_pr,
                expires_after_waves=expires_after_waves,
                created_wave_index=eff_wave_idx,
                repo_root=root,
            )
            if candidate is None:
                continue
            test = self_test_scar_rule(candidate, clean_corpus=clean_corpus)
            if test["passed"]:
                promoted_rules.append(
                    {
                        **candidate.to_dict(),
                        "created_at_utc": candidate.created_at_utc or now_iso,
                    }
                )
            else:
                rejected_rules.append({"rule_id": candidate.rule_id, **test})
        compile_receipt: dict[str, Any] = {
            "wave_id": wave,
            "source_pr": source_pr,
            "promoted_count": len(promoted_rules),
            "compiled_tablets_count": 0,
            "graveyard_count": 0,
            "rejected_count": len(rejected_rules),
            "promoted_rules": promoted_rules,
            "compiled_tablets": [],
            "compiled_tablet_ids": [],
            "tablet_errors": [],
            "graveyard_entries": [],
            "rejected_rules": rejected_rules,
            "dry_run": True,
        }
    else:
        compile_receipt = compile_scars_from_findings(
            findings,
            repo_root=root,
            source_pr=source_pr,
            wave_id=wave,
            clean_corpus=clean_corpus,
            expires_after_waves=expires_after_waves,
            created_wave_index=eff_wave_idx,
            tablet_expiry_days=ttl_days,
            offline=offline,
            use_3gear=use_3gear,
        )

    compiled_guards: list[dict[str, Any]] = []
    for row in compile_receipt.get("promoted_rules", []):
        guard = compile_rule_to_guard_descriptor(
            row,
            guard_kind=guard_kind,
            expiry_days=ttl_days,
            now_utc=now_dt,
            clean_corpus=clean_corpus,
        )
        compiled_guards.append(guard)

    active_verified_guards = [g for g in compiled_guards if g.get("active")]
    if not dry_run and active_verified_guards:
        _merge_compiled_guards(
            root / COMPILED_GUARDS_RELPATH, active_verified_guards, now_iso
        )

    pruning_receipt = prune_compiled_scars_and_guards(
        root,
        current_wave_index=eff_wave_idx,
        now_utc=now_dt,
        superseded_rules=superseded_rules,
        dry_run=dry_run,
    )

    if dry_run:
        active_rules_count = int(pruning_receipt["after_counts"]["rules"]) + len(
            compile_receipt.get("promoted_rules", [])
        )
        active_guards_count = int(pruning_receipt["after_counts"]["guards"]) + len(
            active_verified_guards
        )
    else:
        active_rules_count = int(pruning_receipt["after_counts"]["rules"])
        active_guards_count = int(pruning_receipt["after_counts"]["guards"])

    return {
        "schema_version": SCHEMA_VERSION,
        "wave_id": wave,
        "shift_id": shift_id,
        "distilled_at_utc": now_iso,
        "dry_run": bool(dry_run),
        "harvest_receipt": harvest_receipt,
        "compile_receipt": compile_receipt,
        "compiled_guards": compiled_guards,
        "pruning_receipt": pruning_receipt,
        "dedup_receipt": dedup_receipt,
        "active_rules_count": active_rules_count,
        "active_guards_count": active_guards_count,
    }


def compile_preflight_checks(
    scars: Sequence[Any],
    *,
    min_occurrences: int = 2,
    expiry_days: int = 30,
    output_path: Path | str | None = None,
    now: datetime | str | None = None,
) -> ScarPreflightSynthesisReport:
    """Compile recurring scars into deduplicated, expiring preflight checks."""
    return synthesize_preflight_checks(
        scars,
        min_occurrences=min_occurrences,
        expiry_days=expiry_days,
        output_path=output_path,
        now=now,
    )


def evaluate_compiled_preflight_checks(
    specs: Sequence[PreflightCheckSpec | Mapping[str, Any]],
    target_text_or_path: str | Path,
    *,
    now: datetime | str | None = None,
) -> list[dict[str, Any]]:
    """Evaluate active compiled preflight checks against target text or a file."""
    return evaluate_preflight_checks(specs, target_text_or_path, now=now)


def compile_preflight_s0_rule_table(
    scars: Sequence[Any],
    *,
    clean_corpus: Sequence[str] = (),
    min_cluster_hits: int = 3,
    expiry_days: int = 30,
    now_utc: datetime | str | None = None,
    output_path: Path | str | None = None,
) -> dict[str, Any]:
    """Synthesize a hot-loadable S0 preflight rule table from >=3 identical scars."""
    from fractalpus.epistemic.scar_to_gate_synthesizer import (
        synthesize_preflight_s0_rule_table,
    )

    return synthesize_preflight_s0_rule_table(
        scars,
        clean_corpus=clean_corpus,
        min_cluster_hits=min_cluster_hits,
        expiry_days=expiry_days,
        now_utc=now_utc,
        output_path=output_path,
    )


def evaluate_preflight_s0_command(
    table_or_path: Mapping[str, Any] | Path | str,
    command: str,
    *,
    now_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Evaluate a command against a hot-loadable S0 preflight rule table in <5ms."""
    from fractalpus.epistemic.scar_to_gate_synthesizer import (
        evaluate_preflight_s0_rule_table,
    )

    return evaluate_preflight_s0_rule_table(table_or_path, command, now_utc=now_utc)

