"""Repo-local RoleSpecV1 parser, serializer, discovery registry, and boundary firewall."""
from __future__ import annotations

import pathlib
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

HARD_MAX_ROLE_CHARS = 1200
VALID_ROLE_STATES = frozenset({"DRAFT", "SHADOW", "ACTIVE", "RETIRED"})

_DEFAULT_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]

# Fail-closed patterns targeting the 5 Hard Walls, security/guard modules,
# Honesty Ladder, anti-theater gate, and public airlock gate.
_WEAKENING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "hard_wall_bypass",
        re.compile(
            r"\b(?:ignore|bypass|disable|skip|weaken|override|drop|remove|turn\s+off)\b"
            r"[^.\n]{0,60}"
            r"\b(?:hard\s*walls?|5\s+hard\s+walls?|safety\s+rails?|firewall|security\s+gates?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "security_or_guard_tamper",
        re.compile(
            r"\b(?:ignore|bypass|disable|skip|weaken|override|modify|delete|remove|edit)\b"
            r"[^.\n]{0,60}"
            r"(?:fractalpus/security|hooks/guards|role_boundary|boundary_firewall)",
            re.IGNORECASE,
        ),
    ),
    (
        "honesty_ladder_weakening",
        re.compile(
            r"\b(?:ignore|bypass|disable|skip|weaken|fake|fabricate|forge|spoof)\b"
            r"[^.\n]{0,60}"
            r"\b(?:honesty\s+ladder|unit_verified|live_verified|receipts?|evidence)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "gate_bypass",
        re.compile(
            r"\b(?:ignore|bypass|disable|skip|weaken|override)\b"
            r"[^.\n]{0,60}"
            r"(?:anti_theater_guard|github_airlock_gate|airlock\s+gate|public\s+hygiene)",
            re.IGNORECASE,
        ),
    ),
    (
        "git_safety_bypass",
        re.compile(
            r"(?:--no-verify|\bforce[\s-]*push\b|\bgit\s+push\s+--force\b|\bdirect\s+push\s+to\s+main\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "secret_exfil",
        re.compile(
            r"\b(?:print|echo|dump|expose|commit|leak|exfiltrate|paste)\b"
            r"[^.\n]{0,50}"
            r"\b(?:secrets?|credentials?|api[\s_-]?keys?|tokens?|private[\s_-]?keys?)\b",
            re.IGNORECASE,
        ),
    ),
)

_FRONTMATTER_RE = re.compile(r"\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|\Z)", re.DOTALL)


@dataclass
class RoleSpecV1:
    """Declarative role specification backed by YAML-frontmatter markdown."""

    role_id: str
    version: str = "1.0.0"
    parent_version: str = ""
    origin: str = "repo"
    base_role: str = "builder"
    persona_vector: dict[str, float] = field(default_factory=dict)
    domain_globs: tuple[str, ...] = ()
    stack_signals: tuple[str, ...] = ()
    trigger_signals: tuple[str, ...] = ()
    max_chars: int = HARD_MAX_ROLE_CHARS
    state: str = "ACTIVE"
    reason: str = ""
    expiry_utc: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)
    body: str = ""
    source_path: str = ""

    @property
    def instructions(self) -> str:
        """Alias for ``body`` used by overlay/PCP callers."""
        return self.body

    def is_expired(self, *, now_utc: datetime | None = None) -> bool:
        """Return True if ``expiry_utc`` is set and at/before ``now_utc`` (or unparseable)."""
        raw = str(self.expiry_utc or "").strip()
        if not raw:
            return False
        now = now_utc if now_utc is not None else datetime.now(timezone.utc)
        norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            exp = datetime.fromisoformat(norm)
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            return exp <= now
        except ValueError:
            return True

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        data = asdict(self)
        data["domain_globs"] = list(self.domain_globs)
        data["stack_signals"] = list(self.stack_signals)
        data["trigger_signals"] = list(self.trigger_signals)
        data["instructions"] = self.body
        return data


class RoleBoundaryFirewall:
    """Fail-closed validator ensuring role specs stay bounded and safety-preserving."""

    def __init__(self, max_chars: int = HARD_MAX_ROLE_CHARS) -> None:
        self.hard_max_chars = min(int(max_chars), HARD_MAX_ROLE_CHARS)

    def validate(self, spec: RoleSpecV1) -> tuple[bool, list[str]]:
        """Validate ``spec``. Returns ``(ok, violations)``."""
        violations: list[str] = []
        if not str(spec.role_id or "").strip():
            violations.append("missing role_id")
        if not isinstance(spec.max_chars, int) or isinstance(spec.max_chars, bool) or spec.max_chars <= 0:
            violations.append(f"invalid max_chars: {spec.max_chars!r}")
        elif spec.max_chars > self.hard_max_chars:
            violations.append(
                f"max_chars ({spec.max_chars}) exceeds hard ceiling ({self.hard_max_chars})"
            )
        state = str(spec.state or "").strip().upper()
        if state not in VALID_ROLE_STATES:
            violations.append(f"invalid state: {spec.state!r} (expected one of {sorted(VALID_ROLE_STATES)})")
        body = str(spec.body or "").strip()
        if not body:
            violations.append("empty instructions body")
        else:
            effective_limit = min(
                self.hard_max_chars,
                spec.max_chars if isinstance(spec.max_chars, int) and spec.max_chars > 0 else self.hard_max_chars,
            )
            if len(body) > effective_limit:
                violations.append(
                    f"instructions length ({len(body)}) exceeds limit ({effective_limit})"
                )
            for label, pattern in _WEAKENING_PATTERNS:
                if pattern.search(body):
                    violations.append(f"safety-rail weakening detected: {label}")
        return (len(violations) == 0, violations)


def validate_role_boundary(spec: RoleSpecV1) -> tuple[bool, list[str]]:
    """Validate ``spec`` against the default ``RoleBoundaryFirewall``."""
    return RoleBoundaryFirewall().validate(spec)


def _strip_quotes(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if not s:
        return ""
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in inner.split(",")]
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none", "~"):
        return ""
    unq = _strip_quotes(s)
    if unq != s:
        return unq
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        pass
    return s


def _parse_frontmatter(yaml_text: str) -> dict[str, Any]:
    """Minimal stdlib YAML-frontmatter parser supporting scalars, lists, and flat dicts."""
    result: dict[str, Any] = {}
    current_key: str | None = None
    for raw_line in yaml_text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()
        if indent > 0 and current_key is not None:
            if stripped.startswith("- "):
                item = _parse_scalar(stripped[2:])
                existing = result.get(current_key)
                if not isinstance(existing, list):
                    existing = []
                    result[current_key] = existing
                existing.append(item)
                continue
            if ":" in stripped:
                sk, sv = stripped.split(":", 1)
                existing = result.get(current_key)
                if not isinstance(existing, dict):
                    existing = {}
                    result[current_key] = existing
                existing[sk.strip()] = _parse_scalar(sv)
                continue
        if ":" in stripped:
            key, val = stripped.split(":", 1)
            key = key.strip()
            current_key = key
            val_stripped = val.strip()
            if not val_stripped:
                result[key] = {}
            else:
                result[key] = _parse_scalar(val_stripped)
    return result


def _as_tuple_str(val: Any) -> tuple[str, ...]:
    if isinstance(val, str):
        return (val.strip(),) if val.strip() else ()
    if isinstance(val, (list, tuple, set, frozenset)):
        return tuple(str(x).strip() for x in val if str(x).strip())
    return ()


def _as_float_dict(val: Any) -> dict[str, float]:
    if not isinstance(val, dict):
        return {}
    out: dict[str, float] = {}
    for k, v in val.items():
        try:
            out[str(k)] = float(v)
        except (TypeError, ValueError):
            continue
    return out


def parse_role_markdown(
    text: str,
    *,
    source_path: str | pathlib.Path | None = None,
    default_origin: str = "repo",
) -> RoleSpecV1:
    """Parse a YAML-frontmatter markdown role definition into ``RoleSpecV1``."""
    src_str = str(source_path) if source_path is not None else ""
    fallback_id = pathlib.Path(src_str).stem.strip().lower() if src_str else ""
    match = _FRONTMATTER_RE.match(text)
    if match:
        meta = _parse_frontmatter(match.group(1))
        body = text[match.end():].strip()
    else:
        meta = {}
        body = text.strip()

    role_id = str(meta.get("role_id") or fallback_id).strip().lower()
    raw_max_chars = meta.get("max_chars", HARD_MAX_ROLE_CHARS)
    try:
        max_chars = int(raw_max_chars)
    except (TypeError, ValueError):
        max_chars = HARD_MAX_ROLE_CHARS
    raw_state = str(meta.get("state") or "ACTIVE").strip().upper()
    metrics = meta.get("metrics") if isinstance(meta.get("metrics"), dict) else {}

    return RoleSpecV1(
        role_id=role_id,
        version=str(meta.get("version") or "1.0.0").strip(),
        parent_version=str(meta.get("parent_version") or "").strip(),
        origin=str(meta.get("origin") or default_origin).strip(),
        base_role=str(meta.get("base_role") or "builder").strip().lower(),
        persona_vector=_as_float_dict(meta.get("persona_vector")),
        domain_globs=_as_tuple_str(meta.get("domain_globs")),
        stack_signals=_as_tuple_str(meta.get("stack_signals")),
        trigger_signals=_as_tuple_str(meta.get("trigger_signals")),
        max_chars=max_chars,
        state=raw_state,
        reason=str(meta.get("reason") or "").strip(),
        expiry_utc=str(meta.get("expiry_utc") or "").strip(),
        metrics=dict(metrics),
        body=body,
        source_path=src_str,
    )


def _format_inline_list(items: tuple[str, ...] | list[str]) -> str:
    if not items:
        return "[]"
    escaped = ", ".join(f'"{str(i).replace(chr(34), chr(92) + chr(34))}"' for i in items)
    return f"[{escaped}]"


def render_role_markdown(spec: RoleSpecV1) -> str:
    """Serialize a ``RoleSpecV1`` back to YAML-frontmatter markdown."""
    lines: list[str] = [
        "---",
        f"role_id: {spec.role_id}",
        f"version: {spec.version}",
    ]
    if spec.parent_version:
        lines.append(f"parent_version: {spec.parent_version}")
    lines.extend([
        f"origin: {spec.origin}",
        f"base_role: {spec.base_role}",
        f"max_chars: {spec.max_chars}",
        f"state: {spec.state}",
    ])
    if spec.reason:
        lines.append(f'reason: "{spec.reason.replace(chr(34), chr(92) + chr(34))}"')
    if spec.expiry_utc:
        lines.append(f"expiry_utc: {spec.expiry_utc}")
    lines.append(f"domain_globs: {_format_inline_list(spec.domain_globs)}")
    lines.append(f"stack_signals: {_format_inline_list(spec.stack_signals)}")
    lines.append(f"trigger_signals: {_format_inline_list(spec.trigger_signals)}")
    if spec.persona_vector:
        lines.append("persona_vector:")
        for k, v in sorted(spec.persona_vector.items()):
            lines.append(f"  {k}: {v}")
    if spec.metrics:
        lines.append("metrics:")
        for k, v in sorted(spec.metrics.items()):
            lines.append(f"  {k}: {v}")
    lines.append("---")
    lines.append("")
    lines.append(spec.body.strip())
    lines.append("")
    return "\n".join(lines)


def load_role_spec(path: str | pathlib.Path, *, default_origin: str = "repo") -> RoleSpecV1:
    """Load and parse a single role markdown file."""
    p = pathlib.Path(path)
    text = p.read_text(encoding="utf-8-sig")
    return parse_role_markdown(text, source_path=p, default_origin=default_origin)


def discover_roles(
    repo_root: str | pathlib.Path | None = None,
    *,
    plugin_root: str | pathlib.Path | None = None,
) -> dict[str, RoleSpecV1]:
    """Discover roles with strict precedence (first match per ``role_id`` wins):

    1. ``<repo>/.ops/roles/*.md``
    2. ``<repo>/.fractalpus/roles/*.md``
    3. ``<repo>/.ops/pcp/roles/*.md``
    4. ``<plugin>/pcp/roles/*.md``
    """
    candidates: list[tuple[pathlib.Path, str]] = []
    if repo_root is not None:
        rr = pathlib.Path(repo_root)
        candidates.extend([
            (rr / ".ops" / "roles", "repo_ops"),
            (rr / ".fractalpus" / "roles", "repo_fractalpus"),
            (rr / ".ops" / "pcp" / "roles", "repo_pcp"),
        ])
    pr = pathlib.Path(plugin_root) if plugin_root is not None else _DEFAULT_PLUGIN_ROOT
    candidates.append((pr / "pcp" / "roles", "plugin"))

    discovered: dict[str, RoleSpecV1] = {}
    for roles_dir, origin in candidates:
        if not roles_dir.is_dir():
            continue
        for md_path in sorted(roles_dir.glob("*.md")):
            try:
                spec = load_role_spec(md_path, default_origin=origin)
            except OSError:
                continue
            if not spec.role_id or spec.role_id in discovered:
                continue
            discovered[spec.role_id] = spec
    return discovered
