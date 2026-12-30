"""Deterministic, privacy-audited living SVG architecture and Pareto chart generator.

Pure Python standard library (zero third-party dependencies, zero random IDs,
zero wall-clock timestamps, sorted discovery). All generated SVGs are checked
fail-closed by ``verify_svg_privacy`` before being returned.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import html
import math
from pathlib import Path
import re
from typing import Any
from urllib.parse import unquote as _url_unquote
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as _sax_escape

VALID_X_METRICS: tuple[str, ...] = ("cost_usd", "latency_ms")
VALID_DOMINANCE_MODES: tuple[str, ...] = ("2d", "3d")

_XML_ESCAPE_ENTITIES: dict[str, str] = {'"': "&quot;", "'": "&apos;"}

_EXCLUDED_CRATE_DIRS: frozenset[str] = frozenset({
    "target",
    "__pycache__",
    "node_modules",
    "dist",
    "build",
})
_EXCLUDED_SUBSYSTEM_DIRS: frozenset[str] = frozenset({
    "__pycache__",
})

# XML 1.0 illegal control characters (preserve tab, LF, CR).
_ILLEGAL_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\ufffe\uffff]")

# PEM header built without embedding a contiguous literal marker in source code.
_PRIVATE_KEY_PATTERN = (
    "-----" + "BEGIN " + r"[A-Z0-9 ]*" + "PRIVATE " + "KEY" + "-----"
)

# Ordered privacy-violation rules (specific patterns before broader patterns).
_TEXT_PRIVACY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("windows_home_path", re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+[^\s\"'<>]+", re.IGNORECASE)),
    (
        "windows_abs_path",
        re.compile(r"(?<![A-Za-z0-9_.-])[A-Za-z]:[\\/]+[^\s\"'<>]+", re.IGNORECASE),
    ),
    (
        "posix_home_path",
        re.compile(r"(?<![A-Za-z0-9_.-])/(?:Users|home)/[^\s\"'<>]+", re.IGNORECASE),
    ),
    ("openrouter_api_key", re.compile(r"sk-or-v1-[A-Za-z0-9_-]+", re.IGNORECASE)),
    ("api_key_sk", re.compile(r"sk-[A-Za-z0-9_-]{16,}", re.IGNORECASE)),
    ("github_pat_classic", re.compile(r"ghp_[A-Za-z0-9]{16,}")),
    ("github_oauth_token", re.compile(r"gho_[A-Za-z0-9]{16,}")),
    ("github_pat_fine", re.compile(r"github_pat_[A-Za-z0-9_]{16,}")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z_-]{20,}")),
    ("aws_access_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("slack_token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("bearer_token", re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)),
    ("private_key_header", re.compile(_PRIVATE_KEY_PATTERN)),
    (
        "inline_credential",
        re.compile(
            r"(?:api[_-]?key|secret|token|password)\s*[:=]\s*[\"']?[A-Za-z0-9._~+/=-]{8,}",
            re.IGNORECASE,
        ),
    ),
    (
        "data_uri_image",
        re.compile(
            r"data\s*:\s*image/[A-Za-z0-9.+-]+\s*(?:;\s*base64)?\s*,",
            re.IGNORECASE,
        ),
    ),
    ("capture_file_ref", re.compile(r"\.gh-capture\.", re.IGNORECASE)),
    ("capture_dir_ref", re.compile(r"\.ops[\\/]+captures[\\/]", re.IGNORECASE)),
)

_RASTER_TAG_RE = re.compile(
    r"<(?:[A-Za-z0-9_-]+:)?(?:image|feimage|foreignobject|img)\b",
    re.IGNORECASE,
)
_RASTER_TAG_REDACT_RE = re.compile(
    r"<(?:[A-Za-z0-9_-]+:)?(?:image|feimage|foreignobject|img)\b[^>]*(?:>|$)",
    re.IGNORECASE,
)
_ALL_PRIVACY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    *_TEXT_PRIVACY_PATTERNS,
    ("raster_image_element", _RASTER_TAG_RE),
)
_DISALLOWED_SVG_TAGS: frozenset[str] = frozenset({
    "image",
    "feimage",
    "foreignobject",
    "img",
})

_CORE_LIVE_ORGANS: tuple[tuple[str, str, str], ...] = (
    ("Ghost Hands", "Isolated browser & desktop automation", "#38bdf8"),
    ("Living MCP (mcp)", "Typed tool mesh & live protocol bridge", "#a78bfa"),
    ("SmartScripts", "Deterministic reusable workflow scripts", "#34d399"),
    ("Octopus Brain", "Ledger, routing, immune & RSI reflexes", "#fbbf24"),
)


class PrivacyViolationError(ValueError):
    """Raised when an SVG fails privacy or XML well-formedness verification.

    ``violations`` and the exception message contain only category codes and
    line/location markers, never raw matched secret values.
    """

    def __init__(self, violations: Sequence[str], message: str | None = None) -> None:
        self.violations: tuple[str, ...] = tuple(str(v) for v in violations)
        if message is None:
            summary = ", ".join(self.violations) if self.violations else "invalid_svg"
            message = (
                f"SVG privacy audit failed with {len(self.violations)} violation(s): {summary}"
            )
        super().__init__(message)


@dataclass(frozen=True)
class PrivacyAuditResult:
    """Result of auditing an SVG document for XML validity and privacy safety."""

    safe: bool
    xml_well_formed: bool
    violations: tuple[str, ...] = ()
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "safe": self.safe,
            "xml_well_formed": self.xml_well_formed,
            "violations": list(self.violations),
            "error": self.error,
        }


@dataclass(frozen=True)
class ArchitectureSnapshot:
    """Sorted structural snapshot of a Fractalpus repository."""

    repo_name: str
    blood_crates: tuple[str, ...]
    python_subsystems: tuple[str, ...]
    cli_commands: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_name": self.repo_name,
            "blood_crates": list(self.blood_crates),
            "python_subsystems": list(self.python_subsystems),
            "cli_commands": list(self.cli_commands),
        }


def _validate_finite_real(value: Any, field_name: str) -> float:
    """Validate that ``value`` is a finite real number (rejecting bool, NaN, Inf)."""
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a finite real number, not bool.")
    if not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite real number.")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{field_name} must be finite.") from None
    if not math.isfinite(number):
        raise ValueError(f"{field_name} must be finite.")
    if number == 0.0:
        return 0.0
    return number


@dataclass(frozen=True)
class ParetoPoint:
    """Single release evaluation point in (accuracy, cost_usd, latency_ms) space."""

    release: str
    label: str
    accuracy: float
    cost_usd: float
    latency_ms: float
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.release, str):
            raise ValueError("release must be a string.")
        if not isinstance(self.label, str):
            raise ValueError("label must be a string.")
        if not isinstance(self.metadata, dict):
            raise ValueError("metadata must be a dict.")

        accuracy = _validate_finite_real(self.accuracy, "accuracy")
        cost_usd = _validate_finite_real(self.cost_usd, "cost_usd")
        latency_ms = _validate_finite_real(self.latency_ms, "latency_ms")

        if accuracy < 0.0 or accuracy > 1.0:
            raise ValueError("accuracy must be within [0.0, 1.0].")
        if cost_usd < 0.0:
            raise ValueError("cost_usd must be >= 0.0.")
        if latency_ms < 0.0:
            raise ValueError("latency_ms must be >= 0.0.")

        object.__setattr__(self, "accuracy", accuracy)
        object.__setattr__(self, "cost_usd", cost_usd)
        object.__setattr__(self, "latency_ms", latency_ms)
        object.__setattr__(self, "metadata", dict(self.metadata))

    @classmethod
    def from_dict(
        cls,
        raw: dict[str, Any],
        *,
        allow_percent_accuracy: bool = True,
    ) -> ParetoPoint:
        """Construct a validated ``ParetoPoint`` from a JSON-like mapping."""
        if not isinstance(raw, dict):
            raise ValueError("ParetoPoint input must be a dict.")
        for key in ("accuracy", "cost_usd", "latency_ms"):
            if key not in raw:
                raise ValueError(f"Missing required ParetoPoint field: {key}")

        accuracy = _validate_finite_real(raw["accuracy"], "accuracy")
        cost_usd = _validate_finite_real(raw["cost_usd"], "cost_usd")
        latency_ms = _validate_finite_real(raw["latency_ms"], "latency_ms")

        if accuracy < 0.0:
            raise ValueError("accuracy must be >= 0.0.")
        if allow_percent_accuracy:
            if accuracy > 100.0:
                raise ValueError("accuracy percentage must be <= 100.0.")
            if accuracy > 1.0:
                accuracy = accuracy / 100.0
        elif accuracy > 1.0:
            raise ValueError("accuracy must be within [0.0, 1.0].")

        raw_release = raw.get("release", "")
        raw_label = raw.get("label", "")
        release = "" if raw_release is None else str(raw_release)
        label = "" if raw_label is None else str(raw_label)

        raw_meta = raw.get("metadata")
        if raw_meta is None:
            metadata: dict[str, Any] = {}
        elif isinstance(raw_meta, dict):
            metadata = dict(raw_meta)
        else:
            raise ValueError("metadata must be a dict.")

        return cls(
            release=release,
            label=label,
            accuracy=accuracy,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            metadata=metadata,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "release": self.release,
            "label": self.label,
            "accuracy": self.accuracy,
            "cost_usd": self.cost_usd,
            "latency_ms": self.latency_ms,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ParetoFrontierResult:
    """Deterministic Pareto frontier partition for a set of evaluation points."""

    points: tuple[ParetoPoint, ...]
    frontier: tuple[ParetoPoint, ...]
    dominated: tuple[ParetoPoint, ...]
    x_metric: str
    dominance_mode: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "points": [p.to_dict() for p in self.points],
            "frontier": [p.to_dict() for p in self.frontier],
            "dominated": [p.to_dict() for p in self.dominated],
            "x_metric": self.x_metric,
            "dominance_mode": self.dominance_mode,
        }


def _xml_escape(text: str) -> str:
    return _sax_escape(text, _XML_ESCAPE_ENTITIES)


def _strip_illegal_xml_chars(text: str) -> str:
    return _ILLEGAL_XML_CHARS_RE.sub("", text)


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _fmt_float(value: float, digits: int = 2) -> str:
    if abs(value) < 1e-12:
        return f"{0.0:.{digits}f}"
    return f"{value:.{digits}f}"


def sanitize_text_for_svg(text: str) -> str:
    """Redact privacy-sensitive substrings, strip illegal XML chars, and escape XML."""
    cleaned = _strip_illegal_xml_chars(_normalize_newlines(str(text)))
    cleaned = _RASTER_TAG_REDACT_RE.sub("[REDACTED]", cleaned)
    for _code, pattern in _TEXT_PRIVACY_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    return _xml_escape(cleaned)


def _line_number_at(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _decoded_variants(text: str) -> list[str]:
    """Return bounded HTML-unescaped and URL-decoded variants distinct from ``text``."""
    variants: list[str] = []
    seen: set[str] = {text}

    current = text
    for _ in range(3):
        nxt = html.unescape(current)
        if nxt == current:
            break
        if nxt not in seen:
            seen.add(nxt)
            variants.append(nxt)
        current = nxt

    for seed in (text, current):
        cur_url = seed
        for _ in range(2):
            nxt_url = _url_unquote(cur_url)
            if nxt_url == cur_url:
                break
            if nxt_url not in seen:
                seen.add(nxt_url)
                variants.append(nxt_url)
            cur_url = nxt_url

    return variants


def _scan_text_violations(text: str, *, location: str | None = None) -> list[str]:
    found: list[str] = []
    for code, pattern in _ALL_PRIVACY_PATTERNS:
        for match in pattern.finditer(text):
            if location is None:
                line_no = _line_number_at(text, match.start())
                found.append(f"{code}:line={line_no}")
            else:
                found.append(f"{code}:{location}")
    return found


def audit_text_privacy(text: str) -> tuple[str, ...]:
    """Audit arbitrary text for privacy violations and return category codes only.

    Never echoes matched secret or path values.
    """
    codes: list[str] = []
    seen: set[str] = set()

    def _add(code: str) -> None:
        if code not in seen:
            seen.add(code)
            codes.append(code)

    if not isinstance(text, str):
        return ("invalid_text_type",)

    scannable = text
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        _add("invalid_unicode")
        scannable = text.encode("utf-8", errors="ignore").decode("utf-8")

    candidates = [scannable, *_decoded_variants(scannable)]
    for candidate in candidates:
        for code, pattern in _ALL_PRIVACY_PATTERNS:
            if pattern.search(candidate):
                _add(code)

    return tuple(codes)


def verify_svg_privacy(svg_text: str) -> PrivacyAuditResult:
    """Audit SVG XML well-formedness and fail-closed privacy rules.

    Checks raw text, bounded HTML-unescaped / URL-decoded variants, and
    XML-decoded element text, tails, tags, and attribute keys/values.
    Never echoes matched secret values in returned violations or errors.
    """
    violations: list[str] = []
    seen: set[str] = set()

    def _add(entry: str) -> None:
        if entry not in seen:
            seen.add(entry)
            violations.append(entry)

    if not isinstance(svg_text, str):
        return PrivacyAuditResult(
            safe=False,
            xml_well_formed=False,
            violations=("invalid_svg_type",),
            error="SVG input must be a string.",
        )

    try:
        svg_text.encode("utf-8")
    except UnicodeEncodeError:
        return PrivacyAuditResult(
            safe=False,
            xml_well_formed=False,
            violations=("invalid_unicode",),
            error="Invalid Unicode encoding in SVG.",
        )

    for entry in _scan_text_violations(svg_text):
        _add(entry)

    # Also catch entity-encoded and URL-encoded bypasses across raw SVG.
    for variant in _decoded_variants(svg_text):
        for code, pattern in _ALL_PRIVACY_PATTERNS:
            for match in pattern.finditer(variant):
                line_no = _line_number_at(variant, match.start())
                _add(f"{code}:decoded_line={line_no}")

    xml_well_formed = True
    error = ""
    root: ET.Element | None = None
    try:
        root = ET.fromstring(svg_text)
    except (ET.ParseError, ValueError, UnicodeError) as exc:
        xml_well_formed = False
        error = f"XML parse error: {exc}"
        _add("xml_not_well_formed")

    if root is not None:
        for elem in root.iter():
            local_tag = elem.tag.rsplit("}", 1)[-1].lower()
            if local_tag in _DISALLOWED_SVG_TAGS:
                _add(f"raster_image_element:tag={local_tag}")
            if elem.text:
                for code in audit_text_privacy(elem.text):
                    _add(f"{code}:xml_text")
            if elem.tail:
                for code in audit_text_privacy(elem.tail):
                    _add(f"{code}:xml_tail")
            for attr_name, attr_val in elem.attrib.items():
                for code in audit_text_privacy(attr_name):
                    _add(f"{code}:xml_attr_name")
                for code in audit_text_privacy(attr_val):
                    _add(f"{code}:xml_attr")

    safe = xml_well_formed and not violations
    return PrivacyAuditResult(
        safe=safe,
        xml_well_formed=xml_well_formed,
        violations=tuple(violations),
        error=error,
    )


def assert_svg_privacy_safe(svg_text: str) -> None:
    """Raise ``PrivacyViolationError`` if ``svg_text`` fails privacy or XML checks."""
    audit = verify_svg_privacy(svg_text)
    if not audit.safe:
        violations = audit.violations or ("xml_not_well_formed",)
        raise PrivacyViolationError(violations)


def discover_architecture_snapshot(repo_root: str | Path) -> ArchitectureSnapshot:
    """Discover sorted Blood crates, Python subsystems, and CLI commands."""
    root = Path(repo_root).resolve()
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"Repository root directory not found: {repo_root}")

    native_dir = root / "fractalpus-native"
    if native_dir.exists() and native_dir.is_dir():
        blood_crates = tuple(
            sorted(
                entry.name
                for entry in native_dir.iterdir()
                if entry.is_dir()
                and not entry.name.startswith(".")
                and entry.name not in _EXCLUDED_CRATE_DIRS
            )
        )
    else:
        blood_crates = ()

    pkg_dir = root / "fractalpus"
    if pkg_dir.exists() and pkg_dir.is_dir():
        python_subsystems = tuple(
            sorted(
                entry.name
                for entry in pkg_dir.iterdir()
                if entry.is_dir()
                and not entry.name.startswith(".")
                and entry.name not in _EXCLUDED_SUBSYSTEM_DIRS
            )
        )
    else:
        python_subsystems = ()

    commands_dir = pkg_dir / "commands"
    if commands_dir.exists() and commands_dir.is_dir():
        cli_commands = tuple(
            sorted(
                entry.stem
                for entry in commands_dir.iterdir()
                if entry.is_file()
                and entry.suffix == ".py"
                and not entry.name.startswith("_")
            )
        )
    else:
        cli_commands = ()

    return ArchitectureSnapshot(
        repo_name=root.name,
        blood_crates=blood_crates,
        python_subsystems=python_subsystems,
        cli_commands=cli_commands,
    )


def _dominates(
    candidate: ParetoPoint,
    target: ParetoPoint,
    *,
    x_metric: str,
    dominance_mode: str,
) -> bool:
    """Return True iff ``candidate`` strictly Pareto-dominates ``target``."""
    if dominance_mode == "2d":
        cx = getattr(candidate, x_metric)
        tx = getattr(target, x_metric)
        ge_all = candidate.accuracy >= target.accuracy and cx <= tx
        strict = candidate.accuracy > target.accuracy or cx < tx
        return ge_all and strict

    ge_all = (
        candidate.accuracy >= target.accuracy
        and candidate.cost_usd <= target.cost_usd
        and candidate.latency_ms <= target.latency_ms
    )
    strict = (
        candidate.accuracy > target.accuracy
        or candidate.cost_usd < target.cost_usd
        or candidate.latency_ms < target.latency_ms
    )
    return ge_all and strict


def compute_pareto_frontier(
    points: Sequence[ParetoPoint],
    *,
    x_metric: str = "cost_usd",
    dominance_mode: str = "3d",
) -> ParetoFrontierResult:
    """Compute the deterministic Pareto frontier (maximize accuracy, minimize cost/latency)."""
    if x_metric not in VALID_X_METRICS:
        raise ValueError(
            f"Unsupported x_metric {x_metric!r}; expected one of {VALID_X_METRICS}."
        )
    if dominance_mode not in VALID_DOMINANCE_MODES:
        raise ValueError(
            f"Unsupported dominance_mode {dominance_mode!r}; expected one of {VALID_DOMINANCE_MODES}."
        )

    items = list(points)
    for item in items:
        if not isinstance(item, ParetoPoint):
            raise TypeError(f"Expected ParetoPoint instance, got {type(item).__name__}.")

    other_metric = "latency_ms" if x_metric == "cost_usd" else "cost_usd"
    sorted_points = tuple(
        sorted(
            items,
            key=lambda p: (
                getattr(p, x_metric),
                -p.accuracy,
                getattr(p, other_metric),
                p.release,
                p.label,
            ),
        )
    )

    frontier: list[ParetoPoint] = []
    dominated: list[ParetoPoint] = []
    for idx, point in enumerate(sorted_points):
        is_dominated = any(
            j != idx
            and _dominates(
                other,
                point,
                x_metric=x_metric,
                dominance_mode=dominance_mode,
            )
            for j, other in enumerate(sorted_points)
        )
        if is_dominated:
            dominated.append(point)
        else:
            frontier.append(point)

    return ParetoFrontierResult(
        points=sorted_points,
        frontier=tuple(frontier),
        dominated=tuple(dominated),
        x_metric=x_metric,
        dominance_mode=dominance_mode,
    )


def _wrap_items(items: Sequence[str], *, max_chars: int = 128) -> list[str]:
    """Pack sorted item names into deterministic comma-separated lines."""
    if not items:
        return ["(none)"]
    lines: list[str] = []
    current = ""
    for item in items:
        candidate = item if not current else f"{current}, {item}"
        if current and len(candidate) > max_chars:
            lines.append(current)
            current = item
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def render_architecture_svg(
    snapshot: ArchitectureSnapshot | None = None,
    *,
    repo_root: str | Path | None = None,
    title: str = "Fractalpus Living Architecture — 4-System Yin-Yang & 4-Tier Topology",
) -> str:
    """Render a deterministic vector SVG of the 4-System Yin-Yang stack and live organs."""
    if snapshot is None:
        target = Path(".") if repo_root is None else repo_root
        snapshot = discover_architecture_snapshot(target)

    crates = tuple(sorted(snapshot.blood_crates))
    subsystems = tuple(sorted(snapshot.python_subsystems))
    commands = tuple(sorted(snapshot.cli_commands))

    width = 1280
    pad_x = 40
    inner_w = width - 2 * pad_x

    # System 0 Blood crate pill grid.
    cols = 6
    pill_gap_x = 10
    pill_gap_y = 8
    pill_h = 28
    crate_grid_pad_x = 20
    pill_w = (inner_w - 2 * crate_grid_pad_x - (cols - 1) * pill_gap_x) // cols
    crate_rows = max(1, math.ceil(len(crates) / cols))
    crate_area_h = crate_rows * pill_h + (crate_rows - 1) * pill_gap_y

    header_y = 24
    header_h = 74
    stack_label_y = header_y + header_h + 28
    sys0_y = stack_label_y + 12
    sys0_h = 68 + crate_area_h + 18

    tier_row_y = sys0_y + sys0_h + 34
    tier_row_h = 154

    organs_label_y = tier_row_y + tier_row_h + 32
    organs_y = organs_label_y + 12
    organs_h = 92

    sub_lines = _wrap_items(subsystems, max_chars=132)
    cmd_lines = _wrap_items(commands, max_chars=132)
    inv_label_y = organs_y + organs_h + 30
    inv_y = inv_label_y + 12
    line_h = 18
    inv_h = 26 + len(sub_lines) * line_h + 18 + len(cmd_lines) * line_h + 16

    footer_y = inv_y + inv_h + 20
    footer_h = 52
    height = footer_y + footer_h + 24

    esc_title = _xml_escape(_normalize_newlines(title))
    esc_repo = _xml_escape(snapshot.repo_name)
    desc_text = (
        f"Living vector architecture for {_xml_escape(snapshot.repo_name)}: "
        f"{len(crates)} Blood crates, {len(subsystems)} Python subsystems, "
        f"{len(commands)} CLI commands."
    )

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" aria-labelledby="arch-title arch-desc">',
        f'  <title id="arch-title">{esc_title}</title>',
        f'  <desc id="arch-desc">{desc_text}</desc>',
        "  <defs>",
        '    <linearGradient id="bg-grad" x1="0" y1="0" x2="0" y2="1">',
        '      <stop offset="0%" stop-color="#0b1120"/>',
        '      <stop offset="100%" stop-color="#111827"/>',
        "    </linearGradient>",
        '    <linearGradient id="header-grad" x1="0" y1="0" x2="1" y2="0">',
        '      <stop offset="0%" stop-color="#172554"/>',
        '      <stop offset="55%" stop-color="#1e293b"/>',
        '      <stop offset="100%" stop-color="#064e3b"/>',
        "    </linearGradient>",
        '    <marker id="arrow-head" viewBox="0 0 10 10" refX="8" refY="5" '
        'markerWidth="7" markerHeight="7" orient="auto-start-reverse">',
        '      <path d="M 0 1 L 10 5 L 0 9 z" fill="#38bdf8"/>',
        "    </marker>",
        "  </defs>",
        '  <g id="layer-background">',
        f'    <rect x="0" y="0" width="{width}" height="{height}" fill="url(#bg-grad)"/>',
        "  </g>",
        '  <g id="layer-header">',
        f'    <rect x="{pad_x}" y="{header_y}" width="{inner_w}" height="{header_h}" '
        'rx="12" fill="url(#header-grad)" stroke="#334155" stroke-width="1.5"/>',
        f'    <text x="{pad_x + 24}" y="{header_y + 34}" fill="#f8fafc" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="22" font-weight="700">'
        f"{esc_title}</text>",
        f'    <text x="{pad_x + 24}" y="{header_y + 58}" fill="#94a3b8" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="13">'
        f"Repository: {esc_repo} | Pure vector SVG | Privacy-audited &amp; deterministic</text>",
        "  </g>",
        '  <g id="layer-yinyang-stack">',
        f'    <text x="{pad_x}" y="{stack_label_y}" fill="#38bdf8" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="12" font-weight="700" '
        'letter-spacing="1.2">4-SYSTEM YIN-YANG COGNITIVE STACK</text>',
        '    <g id="system-0-blood">',
        f'      <rect x="{pad_x}" y="{sys0_y}" width="{inner_w}" height="{sys0_h}" '
        'rx="12" fill="#0f172a" stroke="#ef4444" stroke-width="1.6"/>',
        f'      <rect x="{pad_x + 18}" y="{sys0_y + 16}" width="10" height="26" '
        'rx="3" fill="#ef4444"/>',
        f'      <text x="{pad_x + 38}" y="{sys0_y + 34}" fill="#fecaca" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="16" font-weight="700">'
        "System 0 — Blood (fractalpus-native)</text>",
        f'      <text x="{pad_x + inner_w - 20}" y="{sys0_y + 34}" text-anchor="end" '
        'fill="#fca5a5" font-family="Segoe UI, Arial, sans-serif" font-size="13" '
        f'font-weight="600">{len(crates)} Blood crates</text>',
        f'      <text x="{pad_x + 38}" y="{sys0_y + 54}" fill="#94a3b8" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="12">'
        "Deterministic native hot-path execution, FFI membrane, wire mesh &amp; kernel gates</text>",
    ]

    if crates:
        for idx, crate in enumerate(crates):
            row = idx // cols
            col = idx % cols
            px = pad_x + crate_grid_pad_x + col * (pill_w + pill_gap_x)
            py = sys0_y + 68 + row * (pill_h + pill_gap_y)
            esc_crate = _xml_escape(crate)
            parts.extend([
                f'      <g id="crate-{idx}">',
                f'        <title>Blood crate: {esc_crate}</title>',
                f'        <rect x="{px}" y="{py}" width="{pill_w}" height="{pill_h}" '
                'rx="6" fill="#1e293b" stroke="#475569" stroke-width="1"/>',
                f'        <text x="{px + pill_w // 2}" y="{py + 18}" text-anchor="middle" '
                'fill="#e2e8f0" font-family="Consolas, monospace" font-size="12">'
                f"{esc_crate}</text>",
                "      </g>",
            ])
    else:
        py = sys0_y + 68
        parts.append(
            f'      <text x="{pad_x + crate_grid_pad_x}" y="{py + 18}" fill="#64748b" '
            'font-family="Consolas, monospace" font-size="12">'
            "No Blood crates discovered under fractalpus-native/</text>"
        )

    parts.append("    </g>")

    # Row 2: System 1 Jev | System 2 Embedded LLM | System 2 Agentic
    card_gap = 18
    card_w = (inner_w - 2 * card_gap) // 3
    s1_x = pad_x
    s2e_x = pad_x + card_w + card_gap
    s2a_x = pad_x + 2 * (card_w + card_gap)
    s2a_w = inner_w - 2 * (card_w + card_gap)

    parts.extend([
        '    <g id="system-1-jev">',
        f'      <rect x="{s1_x}" y="{tier_row_y}" width="{card_w}" height="{tier_row_h}" '
        'rx="12" fill="#0f172a" stroke="#f59e0b" stroke-width="1.6"/>',
        f'      <text x="{s1_x + 20}" y="{tier_row_y + 30}" fill="#fde68a" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="15" font-weight="700">'
        "System 1 — Jev</text>",
        f'      <rect x="{s1_x + 20}" y="{tier_row_y + 44}" width="{card_w - 40}" height="28" '
        'rx="6" fill="#1e293b" stroke="#92400e" stroke-width="1"/>',
        f'      <text x="{s1_x + card_w // 2}" y="{tier_row_y + 62}" text-anchor="middle" '
        'fill="#fcd34d" font-family="Consolas, monospace" font-size="12">'
        "jev-1.16.0</text>",
        f'      <text x="{s1_x + 20}" y="{tier_row_y + 98}" fill="#cbd5e1" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="12">'
        "Hosted reflex triage &amp; vision scoring</text>",
        f'      <text x="{s1_x + 20}" y="{tier_row_y + 118}" fill="#94a3b8" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="11.5">'
        "Verifiable API receipts &amp; fast gating</text>",
        f'      <text x="{s1_x + 20}" y="{tier_row_y + 136}" fill="#94a3b8" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="11.5">'
        "Routes escalations up to System 2</text>",
        "    </g>",
        '    <g id="system-2-embedded-llm">',
        f'      <rect x="{s2e_x}" y="{tier_row_y}" width="{card_w}" height="{tier_row_h}" '
        'rx="12" fill="#0f172a" stroke="#a78bfa" stroke-width="1.6"/>',
        f'      <text x="{s2e_x + 20}" y="{tier_row_y + 30}" fill="#ddd6fe" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="15" font-weight="700">'
        "System 2 — Embedded LLM</text>",
        f'      <rect x="{s2e_x + 20}" y="{tier_row_y + 44}" width="{card_w - 40}" height="28" '
        'rx="6" fill="#1e293b" stroke="#6d28d9" stroke-width="1"/>',
        f'      <text x="{s2e_x + card_w // 2}" y="{tier_row_y + 62}" text-anchor="middle" '
        'fill="#c4b5fd" font-family="Consolas, monospace" font-size="11">'
        "deepseek/deepseek-v4.1-flash-1214</text>",
        f'      <text x="{s2e_x + 20}" y="{tier_row_y + 98}" fill="#cbd5e1" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="12">'
        "OpenRouter embedded synthesis lane</text>",
        f'      <text x="{s2e_x + 20}" y="{tier_row_y + 118}" fill="#94a3b8" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="11.5">'
        "Headless semantic checks &amp; planning</text>",
        f'      <text x="{s2e_x + 20}" y="{tier_row_y + 136}" fill="#94a3b8" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="11.5">'
        "Low-cost structured JSON reasoning</text>",
        "    </g>",
        '    <g id="system-2-agentic">',
        f'      <rect x="{s2a_x}" y="{tier_row_y}" width="{s2a_w}" height="{tier_row_h}" '
        'rx="12" fill="#0f172a" stroke="#10b981" stroke-width="1.6"/>',
        f'      <text x="{s2a_x + 20}" y="{tier_row_y + 30}" fill="#a7f3d0" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="15" font-weight="700">'
        "System 2 — Agentic 4-Tier</text>",
        f'      <rect x="{s2a_x + 20}" y="{tier_row_y + 44}" width="{s2a_w - 40}" height="28" '
        'rx="6" fill="#1e293b" stroke="#047857" stroke-width="1"/>',
        f'      <text x="{s2a_x + s2a_w // 2}" y="{tier_row_y + 62}" text-anchor="middle" '
        'fill="#6ee7b7" font-family="Consolas, monospace" font-size="11">'
        "L0 -&gt; L1 -&gt; L2 -&gt; Mode A L3 -&gt; /swarm</text>",
        f'      <text x="{s2a_x + 20}" y="{tier_row_y + 98}" fill="#cbd5e1" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="12">'
        "Strict disjoint-ownership orchestration</text>",
        f'      <text x="{s2a_x + 20}" y="{tier_row_y + 118}" fill="#94a3b8" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="11.5">'
        "Atomic workers &amp; independent verifiers</text>",
        f'      <text x="{s2a_x + 20}" y="{tier_row_y + 136}" fill="#94a3b8" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="11.5">'
        "Unbounded #unlimited parallel fan-out</text>",
        "    </g>",
        "  </g>",
        '  <g id="layer-flow-arrows">',
        f'    <line x1="{s1_x + card_w // 2}" y1="{sys0_y + sys0_h}" '
        f'x2="{s1_x + card_w // 2}" y2="{tier_row_y - 3}" '
        'stroke="#38bdf8" stroke-width="1.8" marker-end="url(#arrow-head)"/>',
        f'    <line x1="{s2e_x + card_w // 2}" y1="{sys0_y + sys0_h}" '
        f'x2="{s2e_x + card_w // 2}" y2="{tier_row_y - 3}" '
        'stroke="#38bdf8" stroke-width="1.8" marker-end="url(#arrow-head)"/>',
        f'    <line x1="{s2a_x + s2a_w // 2}" y1="{sys0_y + sys0_h}" '
        f'x2="{s2a_x + s2a_w // 2}" y2="{tier_row_y - 3}" '
        'stroke="#38bdf8" stroke-width="1.8" marker-end="url(#arrow-head)"/>',
        f'    <line x1="{s1_x + card_w}" y1="{tier_row_y + tier_row_h // 2}" '
        f'x2="{s2e_x - 3}" y2="{tier_row_y + tier_row_h // 2}" '
        'stroke="#38bdf8" stroke-width="1.6" marker-end="url(#arrow-head)"/>',
        f'    <line x1="{s2e_x + card_w}" y1="{tier_row_y + tier_row_h // 2}" '
        f'x2="{s2a_x - 3}" y2="{tier_row_y + tier_row_h // 2}" '
        'stroke="#38bdf8" stroke-width="1.6" marker-end="url(#arrow-head)"/>',
        "  </g>",
        '  <g id="layer-core-organs">',
        f'    <text x="{pad_x}" y="{organs_label_y}" fill="#34d399" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="12" font-weight="700" '
        'letter-spacing="1.2">CORE LIVE ORGANS</text>',
    ])

    organ_gap = 16
    organ_w = (inner_w - 3 * organ_gap) // 4
    for idx, (organ_name, organ_desc, accent) in enumerate(_CORE_LIVE_ORGANS):
        ox = pad_x + idx * (organ_w + organ_gap)
        ow = organ_w if idx < 3 else inner_w - 3 * (organ_w + organ_gap)
        parts.extend([
            f'    <g id="organ-{idx}">',
            f'      <rect x="{ox}" y="{organs_y}" width="{ow}" height="{organs_h}" '
            f'rx="10" fill="#0f172a" stroke="{accent}" stroke-width="1.4"/>',
            f'      <rect x="{ox}" y="{organs_y}" width="{ow}" height="5" rx="2" fill="{accent}"/>',
            f'      <text x="{ox + 16}" y="{organs_y + 38}" fill="#f1f5f9" '
            'font-family="Segoe UI, Arial, sans-serif" font-size="14" font-weight="700">'
            f"{_xml_escape(organ_name)}</text>",
            f'      <text x="{ox + 16}" y="{organs_y + 62}" fill="#94a3b8" '
            'font-family="Segoe UI, Arial, sans-serif" font-size="11.5">'
            f"{_xml_escape(organ_desc)}</text>",
            "    </g>",
        ])

    parts.extend([
        "  </g>",
        '  <g id="layer-inventory">',
        f'    <text x="{pad_x}" y="{inv_label_y}" fill="#94a3b8" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="12" font-weight="700" '
        'letter-spacing="1.2">DISCOVERED PYTHON SUBSYSTEMS &amp; CLI COMMANDS</text>',
        f'    <rect x="{pad_x}" y="{inv_y}" width="{inner_w}" height="{inv_h}" '
        'rx="10" fill="#0f172a" stroke="#334155" stroke-width="1.2"/>',
        f'    <text x="{pad_x + 18}" y="{inv_y + 20}" fill="#cbd5e1" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="11.5" font-weight="700">'
        f"Python subsystems ({len(subsystems)})</text>",
    ])

    cursor_y = inv_y + 38
    for line in sub_lines:
        parts.append(
            f'    <text x="{pad_x + 18}" y="{cursor_y}" fill="#94a3b8" '
            'font-family="Consolas, monospace" font-size="10.5">'
            f"{_xml_escape(line)}</text>"
        )
        cursor_y += line_h

    parts.append(
        f'    <text x="{pad_x + 18}" y="{cursor_y + 2}" fill="#cbd5e1" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="11.5" font-weight="700">'
        f"CLI commands ({len(commands)})</text>"
    )
    cursor_y += 20
    for line in cmd_lines:
        parts.append(
            f'    <text x="{pad_x + 18}" y="{cursor_y}" fill="#94a3b8" '
            'font-family="Consolas, monospace" font-size="10.5">'
            f"{_xml_escape(line)}</text>"
        )
        cursor_y += line_h

    parts.extend([
        "  </g>",
        '  <g id="layer-footer">',
        f'    <rect x="{pad_x}" y="{footer_y}" width="{inner_w}" height="{footer_h}" '
        'rx="10" fill="#1e293b" stroke="#334155" stroke-width="1.2"/>',
        f'    <text x="{pad_x + 20}" y="{footer_y + 31}" fill="#e2e8f0" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="13" font-weight="600">'
        f"Blood crates: {len(crates)}   |   Python subsystems: {len(subsystems)}   |   "
        f"CLI commands: {len(commands)}</text>",
        f'    <text x="{pad_x + inner_w - 20}" y="{footer_y + 31}" text-anchor="end" '
        'fill="#94a3b8" font-family="Consolas, monospace" font-size="11.5">'
        f"{esc_repo}</text>",
        "  </g>",
        "</svg>",
    ])

    svg = _normalize_newlines("\n".join(parts) + "\n")
    assert_svg_privacy_safe(svg)
    return svg


def _compute_axis_ticks(low: float, high: float, count: int = 5) -> list[float]:
    if count <= 1 or abs(high - low) < 1e-12:
        return [low]
    span = high - low
    if not math.isfinite(span):
        scale = max(abs(low), abs(high))
        if scale <= 0.0 or not math.isfinite(scale):
            return [low]
        lo_n = low / scale
        hi_n = high / scale
        step_n = (hi_n - lo_n) / float(count - 1)
        return [(lo_n + step_n * idx) * scale for idx in range(count)]
    step = span / float(count - 1)
    return [low + step * idx for idx in range(count)]


def _format_metric_tick(value: float, metric: str) -> str:
    if abs(value) >= 1e12:
        return f"${value:.2e}" if metric == "cost_usd" else f"{value:.2e}"
    if metric == "cost_usd":
        if abs(value) >= 1.0:
            return f"${_fmt_float(value, 2)}"
        return f"${_fmt_float(value, 4)}"
    if abs(value) >= 100.0:
        return f"{_fmt_float(value, 0)}"
    return f"{_fmt_float(value, 1)}"


def render_pareto_chart_svg(
    points: Sequence[ParetoPoint],
    *,
    title: str = "Release-Over-Release Pareto Frontier",
    x_metric: str = "cost_usd",
    dominance_mode: str = "3d",
) -> str:
    """Render a deterministic vector SVG Pareto frontier chart."""
    result = compute_pareto_frontier(
        points,
        x_metric=x_metric,
        dominance_mode=dominance_mode,
    )
    other_metric = "latency_ms" if x_metric == "cost_usd" else "cost_usd"
    x_label = "Cost (USD)" if x_metric == "cost_usd" else "Latency (ms)"
    z_label = "Latency (ms)" if x_metric == "cost_usd" else "Cost (USD)"

    width = 1040
    height = 640
    plot_x = 96
    plot_y = 92
    plot_w = 720
    plot_h = 440
    legend_x = 842

    esc_title = _xml_escape(_normalize_newlines(title))
    desc_text = (
        f"Pareto frontier chart ({_xml_escape(dominance_mode.upper())} dominance): "
        f"Accuracy vs {_xml_escape(x_label)} with marker radius encoding {_xml_escape(z_label)}."
    )

    # Coordinate scaling with zero-span and extreme-range overflow safety.
    all_points = result.points
    if all_points:
        x_vals = [getattr(p, x_metric) for p in all_points]
        raw_x_min = min(x_vals)
        raw_x_max = max(x_vals)
        raw_span = raw_x_max - raw_x_min
        if math.isfinite(raw_span) and abs(raw_span) < 1e-12:
            x_min = raw_x_min
            x_max = raw_x_max
            x_scale = 1.0
            x_lo_n = 0.0
            x_hi_n = 0.0
            zero_x_span = True
        elif math.isfinite(raw_span):
            pad = raw_span * 0.08
            cand_min = max(0.0, raw_x_min - pad)
            cand_max = raw_x_max + pad
            if math.isfinite(pad) and math.isfinite(cand_max) and math.isfinite(cand_max - cand_min):
                x_min = cand_min
                x_max = cand_max
                x_scale = 1.0
                x_lo_n = x_min
                x_hi_n = x_max
            else:
                x_min = raw_x_min
                x_max = raw_x_max
                x_scale = max(abs(raw_x_min), abs(raw_x_max), 1.0)
                lo_n = raw_x_min / x_scale
                hi_n = raw_x_max / x_scale
                pad_n = (hi_n - lo_n) * 0.08
                x_lo_n = max(0.0, lo_n - pad_n)
                x_hi_n = hi_n + pad_n
            zero_x_span = False
        else:
            x_min = raw_x_min
            x_max = raw_x_max
            x_scale = max(abs(raw_x_min), abs(raw_x_max), 1.0)
            lo_n = raw_x_min / x_scale
            hi_n = raw_x_max / x_scale
            pad_n = (hi_n - lo_n) * 0.08
            x_lo_n = max(0.0, lo_n - pad_n)
            x_hi_n = hi_n + pad_n
            zero_x_span = False

        z_vals = [getattr(p, other_metric) for p in all_points]
        z_min = min(z_vals)
        z_max = max(z_vals)
    else:
        x_min, x_max, x_scale, x_lo_n, x_hi_n = 0.0, 1.0, 1.0, 0.0, 1.0
        zero_x_span = False
        z_min, z_max = 0.0, 0.0

    def _map_x(val: float) -> float:
        if zero_x_span:
            return plot_x + plot_w / 2.0
        span_n = x_hi_n - x_lo_n
        if not math.isfinite(span_n) or abs(span_n) < 1e-12:
            return plot_x + plot_w / 2.0
        val_n = val / x_scale
        mapped = plot_x + ((val_n - x_lo_n) / span_n) * plot_w
        if not math.isfinite(mapped):
            return plot_x + plot_w / 2.0
        return mapped

    def _map_y(acc: float) -> float:
        mapped = plot_y + (1.0 - acc) * plot_h
        if not math.isfinite(mapped):
            return plot_y + plot_h / 2.0
        return mapped

    def _map_r(z_val: float) -> float:
        z_span = z_max - z_min
        if math.isfinite(z_span) and abs(z_span) < 1e-12:
            return 10.0
        if math.isfinite(z_span) and z_span > 0.0:
            ratio = (z_val - z_min) / z_span
        else:
            z_scale = max(abs(z_min), abs(z_max), 1.0)
            z_lo_n = z_min / z_scale
            z_hi_n = z_max / z_scale
            span_n = z_hi_n - z_lo_n
            if not math.isfinite(span_n) or span_n <= 0.0:
                return 10.0
            ratio = (z_val / z_scale - z_lo_n) / span_n
        radius = 6.0 + 10.0 * ratio
        if not math.isfinite(radius):
            return 10.0
        return max(6.0, min(16.0, radius))

    frontier_set = {id(p) for p in result.frontier}

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" role="img" aria-labelledby="pareto-title pareto-desc">',
        f'  <title id="pareto-title">{esc_title}</title>',
        f'  <desc id="pareto-desc">{desc_text}</desc>',
        '  <g id="layer-background">',
        f'    <rect x="0" y="0" width="{width}" height="{height}" fill="#0b1120"/>',
        f'    <rect x="{plot_x}" y="{plot_y}" width="{plot_w}" height="{plot_h}" '
        'rx="6" fill="#0f172a" stroke="#334155" stroke-width="1.2"/>',
        "  </g>",
        '  <g id="layer-header">',
        f'    <text x="{plot_x}" y="42" fill="#f8fafc" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="22" font-weight="700">'
        f"{esc_title}</text>",
        f'    <text x="{plot_x}" y="66" fill="#94a3b8" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="13">'
        f"Mode: {_xml_escape(dominance_mode.upper())} dominance | "
        f"X: {_xml_escape(x_label)} (lower better) | "
        "Y: Accuracy (higher better) | "
        f"Bubble size: {_xml_escape(z_label)}</text>",
        "  </g>",
        '  <g id="layer-grid">',
    ]

    # Y gridlines (0% to 100%).
    for pct in (0, 25, 50, 75, 100):
        gy = _map_y(pct / 100.0)
        gy_s = _fmt_float(gy, 2)
        parts.append(
            f'    <line x1="{plot_x}" y1="{gy_s}" x2="{plot_x + plot_w}" y2="{gy_s}" '
            'stroke="#1e293b" stroke-width="1" stroke-dasharray="4 4"/>'
        )
        parts.append(
            f'    <text x="{plot_x - 12}" y="{_fmt_float(gy + 4.0, 2)}" text-anchor="end" '
            'fill="#94a3b8" font-family="Consolas, monospace" font-size="11.5">'
            f"{pct}%</text>"
        )

    # X gridlines.
    x_ticks = [x_min] if zero_x_span else _compute_axis_ticks(x_min, x_max, 5)
    for tick in x_ticks:
        gx = _map_x(tick)
        gx_s = _fmt_float(gx, 2)
        parts.append(
            f'    <line x1="{gx_s}" y1="{plot_y}" x2="{gx_s}" y2="{plot_y + plot_h}" '
            'stroke="#1e293b" stroke-width="1" stroke-dasharray="4 4"/>'
        )
        parts.append(
            f'    <text x="{gx_s}" y="{plot_y + plot_h + 22}" text-anchor="middle" '
            'fill="#94a3b8" font-family="Consolas, monospace" font-size="11.5">'
            f"{_xml_escape(_format_metric_tick(tick, x_metric))}</text>"
        )

    parts.extend([
        "  </g>",
        '  <g id="layer-axes">',
        f'    <line x1="{plot_x}" y1="{plot_y}" x2="{plot_x}" y2="{plot_y + plot_h}" '
        'stroke="#64748b" stroke-width="1.5"/>',
        f'    <line x1="{plot_x}" y1="{plot_y + plot_h}" x2="{plot_x + plot_w}" '
        f'y2="{plot_y + plot_h}" stroke="#64748b" stroke-width="1.5"/>',
        f'    <text x="{plot_x + plot_w // 2}" y="{plot_y + plot_h + 52}" '
        'text-anchor="middle" fill="#cbd5e1" font-family="Segoe UI, Arial, sans-serif" '
        f'font-size="13" font-weight="600">{_xml_escape(x_label)}</text>',
        f'    <text x="32" y="{plot_y + plot_h // 2}" text-anchor="middle" '
        f'transform="rotate(-90 32 {plot_y + plot_h // 2})" fill="#cbd5e1" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="13" font-weight="600">'
        "Accuracy (%)</text>",
        "  </g>",
        '  <g id="layer-frontier">',
    ])

    if not all_points:
        parts.append(
            f'    <text x="{plot_x + plot_w // 2}" y="{plot_y + plot_h // 2}" '
            'text-anchor="middle" fill="#64748b" font-family="Segoe UI, Arial, sans-serif" '
            'font-size="15">No Pareto points supplied</text>'
        )
    else:
        if len(result.frontier) >= 2:
            poly_coords = " ".join(
                f"{_fmt_float(_map_x(getattr(p, x_metric)), 2)},{_fmt_float(_map_y(p.accuracy), 2)}"
                for p in result.frontier
            )
            parts.append(
                f'    <polyline id="pareto-frontier-line" fill="none" stroke="#38bdf8" '
                'stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round" '
                f'points="{poly_coords}"/>'
            )

        # Draw dominated points first, then frontier points on top.
        ordered_draw = [
            (p, False) for p in result.points if id(p) not in frontier_set
        ] + [
            (p, True) for p in result.points if id(p) in frontier_set
        ]

        for idx, (point, is_frontier) in enumerate(ordered_draw):
            cx = _map_x(getattr(point, x_metric))
            cy = _map_y(point.accuracy)
            radius = _map_r(getattr(point, other_metric))
            role = "frontier" if is_frontier else "dominated"
            fill = "#10b981" if is_frontier else "#64748b"
            stroke = "#e0f2fe" if is_frontier else "#94a3b8"
            stroke_w = "2.2" if is_frontier else "1.2"
            opacity = "0.95" if is_frontier else "0.72"
            display_label = point.label if point.label else point.release
            esc_display = _xml_escape(display_label)
            esc_release = _xml_escape(point.release)
            tooltip = (
                f"{esc_release} | {esc_display} | role={role} | "
                f"accuracy={_fmt_float(point.accuracy * 100.0, 2)}% | "
                f"cost_usd={_fmt_float(point.cost_usd, 4)} | "
                f"latency_ms={_fmt_float(point.latency_ms, 2)}"
            )
            label_y = cy - radius - 6.0
            if label_y < plot_y + 14:
                label_y = cy + radius + 14.0
            text_anchor = "middle"
            if cx < plot_x + 48:
                text_anchor = "start"
            elif cx > plot_x + plot_w - 48:
                text_anchor = "end"
            label_fill = "#ecfdf5" if is_frontier else "#94a3b8"
            parts.extend([
                f'    <g id="point-{idx}" class="pareto-point" data-pareto-role="{role}">',
                f'      <circle cx="{_fmt_float(cx, 2)}" cy="{_fmt_float(cy, 2)}" '
                f'r="{_fmt_float(radius, 2)}" fill="{fill}" fill-opacity="{opacity}" '
                f'stroke="{stroke}" stroke-width="{stroke_w}">',
                f"        <title>{tooltip}</title>",
                "      </circle>",
                f'      <text x="{_fmt_float(cx, 2)}" y="{_fmt_float(label_y, 2)}" '
                f'text-anchor="{text_anchor}" fill="{label_fill}" '
                'font-family="Segoe UI, Arial, sans-serif" font-size="11">'
                f"{esc_display}</text>",
                "    </g>",
            ])

    parts.extend([
        "  </g>",
        '  <g id="layer-legend">',
        f'    <rect x="{legend_x}" y="{plot_y}" width="174" height="236" '
        'rx="10" fill="#0f172a" stroke="#334155" stroke-width="1.2"/>',
        f'    <text x="{legend_x + 16}" y="{plot_y + 28}" fill="#f1f5f9" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="13" font-weight="700">'
        "Legend</text>",
        f'    <circle cx="{legend_x + 26}" cy="{plot_y + 58}" r="7" fill="#10b981" '
        'stroke="#e0f2fe" stroke-width="2"/>',
        f'    <text x="{legend_x + 42}" y="{plot_y + 62}" fill="#e2e8f0" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="11.5">'
        f"Frontier ({len(result.frontier)})</text>",
        f'    <circle cx="{legend_x + 26}" cy="{plot_y + 88}" r="7" fill="#64748b" '
        'fill-opacity="0.72" stroke="#94a3b8" stroke-width="1.2"/>',
        f'    <text x="{legend_x + 42}" y="{plot_y + 92}" fill="#94a3b8" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="11.5">'
        f"Dominated ({len(result.dominated)})</text>",
        f'    <line x1="{legend_x + 16}" y1="{plot_y + 116}" x2="{legend_x + 36}" '
        f'y2="{plot_y + 116}" stroke="#38bdf8" stroke-width="2.5"/>',
        f'    <text x="{legend_x + 42}" y="{plot_y + 120}" fill="#bae6fd" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="11.5">'
        "Frontier curve</text>",
        f'    <text x="{legend_x + 16}" y="{plot_y + 154}" fill="#cbd5e1" '
        'font-family="Segoe UI, Arial, sans-serif" font-size="11.5" font-weight="600">'
        f"Radius: {_xml_escape(z_label)}</text>",
        f'    <circle cx="{legend_x + 26}" cy="{plot_y + 180}" r="6" fill="none" '
        'stroke="#94a3b8" stroke-width="1.4"/>',
        f'    <text x="{legend_x + 44}" y="{plot_y + 184}" fill="#94a3b8" '
        'font-family="Consolas, monospace" font-size="10.5">'
        f"min {_xml_escape(_format_metric_tick(z_min, other_metric))}</text>",
        f'    <circle cx="{legend_x + 26}" cy="{plot_y + 210}" r="12" fill="none" '
        'stroke="#94a3b8" stroke-width="1.4"/>',
        f'    <text x="{legend_x + 44}" y="{plot_y + 214}" fill="#94a3b8" '
        'font-family="Consolas, monospace" font-size="10.5">'
        f"max {_xml_escape(_format_metric_tick(z_max, other_metric))}</text>",
        "  </g>",
        "</svg>",
    ])

    svg = _normalize_newlines("\n".join(parts) + "\n")
    assert_svg_privacy_safe(svg)
    return svg
