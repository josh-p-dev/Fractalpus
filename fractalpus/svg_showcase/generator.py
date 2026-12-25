"""Deterministic, privacy-safe pure-stdlib SVG generators for living architecture & release Pareto charts.

Zero external dependencies. Strictly compliant with the Hard Privacy Rail:
- Zero raster embeds (``<image>``, ``data:image/``)
- Zero active/foreign content (``<script>``, ``<foreignObject>``)
- Zero external/data ``href`` or ``xlink:href`` URIs
- Zero machine-local OS paths, emails, or secret tokens
- 100% deterministic output (identical input -> byte-for-byte identical SVG)
"""

from __future__ import annotations

import json
import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Sequence
from xml.sax.saxutils import escape as xml_escape

# ---------------------------------------------------------------------------
# Privacy & XML Verification (Fail-Closed Hard Privacy Rail)
# ---------------------------------------------------------------------------

_FORBIDDEN_TAGS = frozenset({"image", "foreignobject", "script"})

_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("forbidden_tag_image", re.compile(r"<\s*image\b", re.IGNORECASE)),
    ("forbidden_tag_foreignObject", re.compile(r"<\s*foreignobject\b", re.IGNORECASE)),
    ("forbidden_tag_script", re.compile(r"<\s*script\b", re.IGNORECASE)),
    ("forbidden_data_image_uri", re.compile(r"data\s*:\s*image/", re.IGNORECASE)),
    ("forbidden_xlink_href", re.compile(r"\bxlink:href\s*=", re.IGNORECASE)),
    ("forbidden_external_href", re.compile(r"\bhref\s*=\s*['\"]\s*(?:https?:|file:|data:)", re.IGNORECASE)),
    ("forbidden_windows_user_path", re.compile(r"[A-Za-z]:[/\\](?:Users|Documents and Settings)[/\\]", re.IGNORECASE)),
    ("forbidden_windows_drive_path", re.compile(r"\b[A-Za-z]:\\[^\s<>\"']+")),
    ("forbidden_unix_home_path", re.compile(r"(?:/Users/|/home/)[^\s<>\"']+")),
    ("forbidden_email_address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("forbidden_secret_token", re.compile(r"(?:\bsk-[A-Za-z0-9_-]{8,}|\bghp_[A-Za-z0-9]{10,}|\bgho_[A-Za-z0-9]{10,}|\bgithub_pat_[A-Za-z0-9_]{10,}|\bBearer\s+[A-Za-z0-9._-]{8,}|\bJEV_API_KEY\b)")),
)


@dataclass(frozen=True)
class PrivacyAuditResult:
    """Result of fail-closed XML and Hard Privacy Rail verification."""

    ok: bool
    violations: tuple[str, ...] = ()


class PrivacyViolationError(ValueError):
    """Raised when generated SVG violates XML well-formedness or Hard Privacy Rail rules."""

    def __init__(self, violations: Sequence[str]) -> None:
        self.violations = tuple(violations)
        super().__init__("SVG failed Hard Privacy Rail / XML verification: " + "; ".join(self.violations))


def _local_tag_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower()
    return tag.lower()


def verify_svg_privacy_and_xml(svg_text: str) -> PrivacyAuditResult:
    """Fail-closed verifier ensuring SVG is well-formed XML and free of privacy/security hazards."""
    violations: list[str] = []

    if not isinstance(svg_text, str) or not svg_text.strip():
        return PrivacyAuditResult(ok=False, violations=("empty_svg",))

    # 1. Raw-text pattern scan
    for label, pattern in _FORBIDDEN_PATTERNS:
        if pattern.search(svg_text):
            violations.append(label)

    # 2. Strict XML parse & DOM walk
    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError as exc:
        violations.append(f"malformed_xml:{exc}")
        return PrivacyAuditResult(ok=False, violations=tuple(dict.fromkeys(violations)))

    if _local_tag_name(root.tag) != "svg":
        violations.append(f"invalid_root_tag:{_local_tag_name(root.tag)}")

    for elem in root.iter():
        lname = _local_tag_name(elem.tag)
        if lname in _FORBIDDEN_TAGS:
            violations.append(f"forbidden_element:{lname}")
        for attr_name, attr_val in elem.attrib.items():
            attr_local = _local_tag_name(attr_name)
            val_str = str(attr_val or "")
            if attr_local == "href" or "xlink" in attr_name.lower():
                if not val_str.startswith("#"):
                    violations.append(f"forbidden_href_attr:{attr_local}")
            if "data:image/" in val_str.lower():
                violations.append("forbidden_data_image_attr")

    deduped = tuple(dict.fromkeys(violations))
    return PrivacyAuditResult(ok=len(deduped) == 0, violations=deduped)


def _assert_privacy_safe(svg_text: str) -> str:
    audit = verify_svg_privacy_and_xml(svg_text)
    if not audit.ok:
        raise PrivacyViolationError(audit.violations)
    return svg_text


# ---------------------------------------------------------------------------
# 1. Living Architecture Introspection & SVG Rendering
# ---------------------------------------------------------------------------

_IGNORED_DIRS = frozenset(
    {
        ".git",
        ".github",
        ".ops",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "build",
        "dist",
        "tests",
        "docs",
        "scripts",
        "htmlcov",
        "site",
    }
)

_TIER_SPECS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "CLI & Interface Cells",
        "#58a6ff",
        ("command", "cli", "ui", "web", "api", "server", "showcase", "svg", "dashboard", "doc", "report"),
    ),
    (
        "Core Orchestration & Autonomy",
        "#bc8cff",
        ("core", "bus", "autopilot", "orchestr", "swarm", "agent", "plan", "mission", "state", "config", "router", "model", "engine", "pcp"),
    ),
    (
        "Sensory & Execution Bridges",
        "#3fb950",
        ("bridge", "cul", "ghost", "browser", "mcp", "tool", "runner", "exec", "worker", "smartscript", "plugin", "hook", "integrat", "io", "vision"),
    ),
    (
        "Verification & Safety Rails",
        "#f78166",
        ("guard", "safety", "verif", "audit", "check", "secur", "privac", "doctor", "lint", "eval", "metric", "monitor", "hygiene", "gate"),
    ),
)


@dataclass(frozen=True)
class OrganInfo:
    """Discovered package/organ metadata."""

    name: str
    rel_path: str
    tier: str
    module_count: int
    loc: int
    sub_items: tuple[str, ...] = ()


@dataclass(frozen=True)
class TierGroup:
    """Architectural tier containing sorted organs."""

    name: str
    accent: str
    organs: tuple[OrganInfo, ...]


@dataclass(frozen=True)
class ArchitectureModel:
    """Introspected repository architecture model."""

    repo_name: str
    total_modules: int
    total_loc: int
    command_cells: tuple[str, ...]
    tiers: tuple[TierGroup, ...]


def _classify_tier(organ_name: str) -> str:
    lowered = organ_name.lower()
    for tier_name, _accent, keywords in _TIER_SPECS:
        if any(kw in lowered for kw in keywords):
            return tier_name
    return "Core Orchestration & Autonomy"


def _count_py_stats(directory: Path) -> tuple[int, int]:
    """Count Python modules and non-empty lines of code under ``directory``."""
    mod_count = 0
    loc = 0
    for py_file in sorted(directory.rglob("*.py")):
        if any(part in _IGNORED_DIRS or part.endswith(".egg-info") for part in py_file.parts):
            continue
        mod_count += 1
        try:
            text = py_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        loc += sum(1 for line in text.splitlines() if line.strip())
    return mod_count, loc


def _is_ignored_dir(path: Path) -> bool:
    name = path.name
    return name.startswith(".") or name in _IGNORED_DIRS or name.endswith(".egg-info")


def scan_repo_architecture(repo_root: Path) -> ArchitectureModel:
    """Dynamically introspect a repository's live package layout, organs, and CLI command cells."""
    root = Path(repo_root).resolve()
    repo_name = root.name or "repository"

    # Discover top-level Python packages
    top_packages: list[Path] = []
    if root.is_dir():
        for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_dir() or _is_ignored_dir(child):
                continue
            if (child / "__init__.py").is_file() or any(child.glob("*.py")):
                top_packages.append(child)

    organs: list[OrganInfo] = []
    command_cells: list[str] = []

    if len(top_packages) == 1:
        # Single primary package (e.g., fractalpus/): expand its subpackages as organs
        primary = top_packages[0]
        sub_dirs = [
            d
            for d in sorted(primary.iterdir(), key=lambda p: p.name.lower())
            if d.is_dir() and not _is_ignored_dir(d) and any(d.rglob("*.py"))
        ]
        # Root-level .py files in primary package form `<pkg>.core`
        root_py = sorted(p for p in primary.glob("*.py") if p.is_file())
        if root_py:
            root_loc = 0
            for py_file in root_py:
                try:
                    root_loc += sum(1 for line in py_file.read_text(encoding="utf-8", errors="ignore").splitlines() if line.strip())
                except OSError:
                    pass
            organs.append(
                OrganInfo(
                    name=f"{primary.name}.core",
                    rel_path=primary.name,
                    tier=_classify_tier("core"),
                    module_count=len(root_py),
                    loc=root_loc,
                    sub_items=tuple(p.stem for p in root_py[:6]),
                )
            )
        for sub in sub_dirs:
            mod_count, loc = _count_py_stats(sub)
            rel_path = f"{primary.name}/{sub.name}"
            if sub.name == "commands":
                cells = sorted(
                    p.stem.removesuffix("_cmd")
                    for p in sub.glob("*_cmd.py")
                    if p.is_file() and not p.name.startswith("_")
                )
                command_cells.extend(cells)
                sub_items = tuple(cells[:6])
            else:
                sub_items = tuple(
                    p.stem
                    for p in sorted(sub.glob("*.py"))
                    if p.is_file() and not p.name.startswith("_")
                )[:6]
            organs.append(
                OrganInfo(
                    name=sub.name,
                    rel_path=rel_path,
                    tier=_classify_tier(sub.name),
                    module_count=mod_count,
                    loc=loc,
                    sub_items=sub_items,
                )
            )
    else:
        # Multi-package repo: each top-level package is an organ (and check for commands/*_cmd.py)
        for pkg in top_packages:
            mod_count, loc = _count_py_stats(pkg)
            cmd_dir = pkg / "commands"
            if cmd_dir.is_dir():
                cells = sorted(
                    p.stem.removesuffix("_cmd")
                    for p in cmd_dir.glob("*_cmd.py")
                    if p.is_file() and not p.name.startswith("_")
                )
                command_cells.extend(cells)
            sub_items = tuple(
                p.stem
                for p in sorted(pkg.glob("*.py"))
                if p.is_file() and not p.name.startswith("_")
            )[:6]
            organs.append(
                OrganInfo(
                    name=pkg.name,
                    rel_path=pkg.name,
                    tier=_classify_tier(pkg.name),
                    module_count=mod_count,
                    loc=loc,
                    sub_items=sub_items,
                )
            )

    # Group into deterministic tiers
    tier_map: dict[str, list[OrganInfo]] = {name: [] for name, _, _ in _TIER_SPECS}
    for organ in sorted(organs, key=lambda o: (o.name.lower(), o.rel_path.lower())):
        tier_map[organ.tier].append(organ)

    tiers = tuple(
        TierGroup(name=tier_name, accent=accent, organs=tuple(tier_map[tier_name]))
        for tier_name, accent, _ in _TIER_SPECS
        if tier_map[tier_name]
    )

    total_modules = sum(o.module_count for o in organs)
    total_loc = sum(o.loc for o in organs)

    return ArchitectureModel(
        repo_name=repo_name,
        total_modules=total_modules,
        total_loc=total_loc,
        command_cells=tuple(sorted(set(command_cells))),
        tiers=tiers,
    )


def render_architecture_svg(model: ArchitectureModel, *, title: str | None = None) -> str:
    """Render a deterministic dark-mode vector SVG of the introspected architecture."""
    svg_title = title or f"{model.repo_name} — Living Architecture"
    width = 1080
    pad_x = 36
    header_h = 104
    footer_h = 56
    card_w = 228
    card_h = 74
    card_gap_x = 16
    card_gap_y = 14
    cols = 4
    tier_pad_top = 42
    tier_pad_bottom = 18
    tier_gap = 28

    # Compute dynamic height based on discovered tiers & organs
    tier_layouts: list[tuple[TierGroup, int, int]] = []
    cursor_y = header_h + 20
    if model.tiers:
        for tier in model.tiers:
            rows = max(1, math.ceil(len(tier.organs) / cols))
            tier_h = tier_pad_top + rows * card_h + (rows - 1) * card_gap_y + tier_pad_bottom
            tier_layouts.append((tier, cursor_y, tier_h))
            cursor_y += tier_h + tier_gap
        total_height = cursor_y - tier_gap + 20 + footer_h
    else:
        total_height = header_h + 180 + footer_h

    organ_count = sum(len(t.organs) for t in model.tiers)
    lines: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {total_height}" width="{width}" height="{total_height}" role="img" aria-label="{xml_escape(svg_title)}">',
        "  <defs>",
        '    <linearGradient id="bg-grad" x1="0" y1="0" x2="0" y2="1">',
        '      <stop offset="0%" stop-color="#0d1117"/>',
        '      <stop offset="100%" stop-color="#11161f"/>',
        "    </linearGradient>",
        '    <linearGradient id="header-accent" x1="0" y1="0" x2="1" y2="0">',
        '      <stop offset="0%" stop-color="#58a6ff"/>',
        '      <stop offset="50%" stop-color="#bc8cff"/>',
        '      <stop offset="100%" stop-color="#3fb950"/>',
        "    </linearGradient>",
        "  </defs>",
        f'  <rect x="0" y="0" width="{width}" height="{total_height}" fill="url(#bg-grad)" rx="12"/>',
        f'  <rect x="0" y="0" width="{width}" height="4" fill="url(#header-accent)" rx="2"/>',
        # Header
        f'  <text x="{pad_x}" y="44" fill="#f0f6fc" font-family="system-ui, -apple-system, sans-serif" font-size="22" font-weight="700">{xml_escape(svg_title)}</text>',
        f'  <text x="{pad_x}" y="68" fill="#8b949e" font-family="system-ui, -apple-system, sans-serif" font-size="13">Dynamically introspected from live repository layout (Code Generates Visuals)</text>',
    ]

    # Summary pills
    pills = [
        (f"{organ_count} organs", "#58a6ff"),
        (f"{model.total_modules} modules", "#bc8cff"),
        (f"{model.total_loc:,} LOC", "#3fb950"),
        (f"{len(model.command_cells)} CLI cells", "#f78166"),
    ]
    pill_x = width - pad_x
    for label, color in reversed(pills):
        pw = max(92, len(label) * 8 + 24)
        pill_x -= pw
        lines.append(f'  <rect x="{pill_x}" y="26" width="{pw}" height="28" rx="14" fill="#161b22" stroke="{color}" stroke-width="1.2"/>')
        lines.append(
            f'  <text x="{pill_x + pw // 2}" y="44" text-anchor="middle" fill="{color}" font-family="system-ui, -apple-system, sans-serif" font-size="12" font-weight="600">{xml_escape(label)}</text>'
        )
        pill_x -= 10

    lines.append(f'  <line x1="{pad_x}" y1="{header_h}" x2="{width - pad_x}" y2="{header_h}" stroke="#30363d" stroke-width="1"/>')

    if not tier_layouts:
        lines.append(f'  <rect x="{pad_x}" y="{header_h + 24}" width="{width - 2 * pad_x}" height="120" rx="10" fill="#161b22" stroke="#30363d" stroke-width="1"/>')
        lines.append(
            f'  <text x="{width // 2}" y="{header_h + 90}" text-anchor="middle" fill="#8b949e" font-family="system-ui, -apple-system, sans-serif" font-size="15">No Python packages discovered in repository</text>'
        )
    else:
        for idx, (tier, ty, th) in enumerate(tier_layouts):
            # Tier container
            lines.append(
                f'  <rect x="{pad_x}" y="{ty}" width="{width - 2 * pad_x}" height="{th}" rx="10" fill="#161b22" stroke="#30363d" stroke-width="1.2"/>'
            )
            lines.append(f'  <rect x="{pad_x}" y="{ty}" width="5" height="{th}" rx="2" fill="{tier.accent}"/>')
            lines.append(
                f'  <text x="{pad_x + 18}" y="{ty + 26}" fill="{tier.accent}" font-family="system-ui, -apple-system, sans-serif" font-size="14" font-weight="700">{xml_escape(tier.name)}</text>'
            )
            lines.append(
                f'  <text x="{width - pad_x - 16}" y="{ty + 26}" text-anchor="end" fill="#8b949e" font-family="system-ui, -apple-system, sans-serif" font-size="12">{len(tier.organs)} organ{"s" if len(tier.organs) != 1 else ""}</text>'
            )

            # Organ cards
            for o_idx, organ in enumerate(tier.organs):
                col = o_idx % cols
                row = o_idx // cols
                cx = pad_x + 18 + col * (card_w + card_gap_x)
                cy = ty + tier_pad_top + row * (card_h + card_gap_y)
                display_name = organ.name if len(organ.name) <= 24 else organ.name[:21] + "..."
                stat_text = f"{organ.module_count} mod | {organ.loc:,} LOC"
                lines.append(
                    f'  <rect x="{cx}" y="{cy}" width="{card_w}" height="{card_h}" rx="8" fill="#0d1117" stroke="#30363d" stroke-width="1"/>'
                )
                lines.append(f'  <circle cx="{cx + 14}" cy="{cy + 22}" r="4" fill="{tier.accent}"/>')
                lines.append(
                    f'  <text x="{cx + 26}" y="{cy + 26}" fill="#e6edf3" font-family="system-ui, -apple-system, sans-serif" font-size="13" font-weight="600">{xml_escape(display_name)}</text>'
                )
                lines.append(
                    f'  <text x="{cx + 14}" y="{cy + 48}" fill="#8b949e" font-family="system-ui, -apple-system, sans-serif" font-size="11">{xml_escape(stat_text)}</text>'
                )
                if organ.sub_items:
                    preview = ", ".join(organ.sub_items[:3])
                    if len(preview) > 30:
                        preview = preview[:27] + "..."
                    lines.append(
                        f'  <text x="{cx + 14}" y="{cy + 64}" fill="#6e7681" font-family="system-ui, -apple-system, sans-serif" font-size="10">{xml_escape(preview)}</text>'
                    )

            # Downward connector arrow to next tier
            if idx < len(tier_layouts) - 1:
                mid_x = width // 2
                y1 = ty + th + 2
                y2 = ty + th + tier_gap - 6
                lines.append(f'  <path d="M {mid_x} {y1} L {mid_x} {y2}" stroke="#484f58" stroke-width="2" fill="none"/>')
                lines.append(f'  <polygon points="{mid_x - 5},{y2 - 2} {mid_x + 5},{y2 - 2} {mid_x},{y2 + 5}" fill="#58a6ff"/>')

    # Footer legend
    fy = total_height - footer_h + 12
    lines.append(f'  <line x1="{pad_x}" y1="{fy - 10}" x2="{width - pad_x}" y2="{fy - 10}" stroke="#21262d" stroke-width="1"/>')
    lx = pad_x
    for tier_name, accent, _ in _TIER_SPECS:
        short_label = tier_name.split("&")[0].strip()
        lines.append(f'  <circle cx="{lx + 6}" cy="{fy + 14}" r="4.5" fill="{accent}"/>')
        lines.append(
            f'  <text x="{lx + 16}" y="{fy + 18}" fill="#8b949e" font-family="system-ui, -apple-system, sans-serif" font-size="11">{xml_escape(short_label)}</text>'
        )
        lx += len(short_label) * 6 + 34

    lines.append(
        f'  <text x="{width - pad_x}" y="{fy + 18}" text-anchor="end" fill="#6e7681" font-family="system-ui, -apple-system, sans-serif" font-size="11">Pure-Vector SVG | Privacy-Safe | Deterministic</text>'
    )
    lines.append("</svg>")

    return _assert_privacy_safe("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# 2. Release-over-Release Pareto Frontier & SVG Rendering
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReleasePoint:
    """Single verified release/eval point for Pareto frontier analysis."""

    version: str
    quality: float
    cost: float
    pr_count: int | None = None
    pass_rate: float | None = None
    is_pareto: bool = False


def compute_pareto_frontier(points: Sequence[ReleasePoint]) -> list[ReleasePoint]:
    """Compute Pareto-optimal points (maximizing ``quality``, minimizing ``cost``).

    Returns a deterministically sorted list of :class:`ReleasePoint` with ``is_pareto`` set.
    """
    ordered = sorted(points, key=lambda p: (p.cost, -p.quality, p.version))
    result: list[ReleasePoint] = []
    for i, pt in enumerate(ordered):
        dominated = False
        for j, other in enumerate(ordered):
            if i == j:
                continue
            if other.cost <= pt.cost and other.quality >= pt.quality and (
                other.cost < pt.cost or other.quality > pt.quality
            ):
                dominated = True
                break
        result.append(replace(pt, is_pareto=not dominated))
    return result


def _parse_release_row(row: Mapping[str, Any], index: int) -> ReleasePoint:
    version = str(row.get("version") or row.get("release") or row.get("label") or row.get("id") or f"r{index + 1}")
    raw_quality = row.get("quality")
    if raw_quality is None:
        raw_quality = row.get("score")
    if raw_quality is None:
        raw_quality = row.get("pass_rate")
    if raw_quality is None:
        raw_quality = row.get("accuracy", 0.0)

    raw_cost = row.get("cost_usd")
    if raw_cost is None:
        raw_cost = row.get("cost")
    if raw_cost is None:
        raw_cost = row.get("latency_ms")
    if raw_cost is None:
        raw_cost = row.get("latency", 0.0)

    pr_count = int(row["pr_count"]) if row.get("pr_count") is not None else None
    pass_rate = float(row["pass_rate"]) if row.get("pass_rate") is not None else None

    return ReleasePoint(
        version=version,
        quality=float(raw_quality),
        cost=float(raw_cost),
        pr_count=pr_count,
        pass_rate=pass_rate,
        is_pareto=False,
    )


def load_release_pareto_metrics(source: Path | Sequence[Mapping[str, Any]]) -> list[ReleasePoint]:
    """Load verified release metrics from JSON, JSONL, or an in-memory sequence of mappings."""
    rows: list[Mapping[str, Any]] = []
    if isinstance(source, (str, Path)):
        path = Path(source)
        if not path.is_file():
            return []
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            return []
        if path.suffix.lower() == ".jsonl":
            for line in text.splitlines():
                stripped = line.strip()
                if stripped:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, Mapping):
                        rows.append(parsed)
        else:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                rows = [r for r in parsed if isinstance(r, Mapping)]
            elif isinstance(parsed, Mapping):
                for key in ("releases", "points", "metrics", "items"):
                    val = parsed.get(key)
                    if isinstance(val, list):
                        rows = [r for r in val if isinstance(r, Mapping)]
                        break
    else:
        rows = [r for r in source if isinstance(r, Mapping)]

    points = [_parse_release_row(row, idx) for idx, row in enumerate(rows)]
    return compute_pareto_frontier(points)


def render_pareto_svg(
    points: Sequence[ReleasePoint],
    *,
    title: str = "Release-over-Release Pareto Frontier",
    x_label: str = "Cost / Latency (lower is better)",
    y_label: str = "Quality Score (higher is better)",
) -> str:
    """Render a deterministic dark-mode 2D scatter + Pareto frontier polyline SVG."""
    width = 960
    height = 540
    pad_left = 88
    pad_right = 44
    pad_top = 86
    pad_bottom = 86
    plot_w = width - pad_left - pad_right
    plot_h = height - pad_top - pad_bottom

    computed = compute_pareto_frontier(points)

    lines: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" aria-label="{xml_escape(title)}">',
        "  <defs>",
        '    <linearGradient id="pareto-bg" x1="0" y1="0" x2="0" y2="1">',
        '      <stop offset="0%" stop-color="#0d1117"/>',
        '      <stop offset="100%" stop-color="#11161f"/>',
        "    </linearGradient>",
        "  </defs>",
        f'  <rect x="0" y="0" width="{width}" height="{height}" fill="url(#pareto-bg)" rx="12"/>',
        f'  <text x="{pad_left}" y="42" fill="#f0f6fc" font-family="system-ui, -apple-system, sans-serif" font-size="20" font-weight="700">{xml_escape(title)}</text>',
        f'  <text x="{pad_left}" y="64" fill="#8b949e" font-family="system-ui, -apple-system, sans-serif" font-size="12">Pareto-optimal frontier (maximizing quality while minimizing cost/latency)</text>',
        f'  <rect x="{pad_left}" y="{pad_top}" width="{plot_w}" height="{plot_h}" rx="6" fill="#161b22" stroke="#30363d" stroke-width="1"/>',
    ]

    if not computed:
        lines.append(
            f'  <text x="{pad_left + plot_w // 2}" y="{pad_top + plot_h // 2}" text-anchor="middle" fill="#8b949e" font-family="system-ui, -apple-system, sans-serif" font-size="16" font-weight="600">No verified metrics yet</text>'
        )
        lines.append(
            f'  <text x="{pad_left + plot_w // 2}" y="{pad_top + plot_h // 2 + 24}" text-anchor="middle" fill="#6e7681" font-family="system-ui, -apple-system, sans-serif" font-size="12">Provide a JSON or JSONL release metrics file to plot the Pareto frontier</text>'
        )
        lines.append("</svg>")
        return _assert_privacy_safe("\n".join(lines) + "\n")

    xs = [p.cost for p in computed]
    ys = [p.quality for p in computed]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)

    # Guard against single-point or zero-span axes
    span_x = max_x - min_x
    span_y = max_y - min_y
    if span_x <= 1e-12:
        delta_x = max(abs(min_x) * 0.2, 1.0)
        min_x -= delta_x
        max_x += delta_x
    else:
        min_x -= span_x * 0.1
        max_x += span_x * 0.1

    if span_y <= 1e-12:
        delta_y = max(abs(min_y) * 0.2, 1.0)
        min_y -= delta_y
        max_y += delta_y
    else:
        min_y -= span_y * 0.1
        max_y += span_y * 0.1

    def map_x(val: float) -> float:
        return pad_left + ((val - min_x) / (max_x - min_x)) * plot_w

    def map_y(val: float) -> float:
        return pad_top + plot_h - ((val - min_y) / (max_y - min_y)) * plot_h

    # Gridlines & axis ticks (5 ticks)
    ticks = 5
    for i in range(ticks + 1):
        frac = i / ticks
        gx = pad_left + frac * plot_w
        gy = pad_top + plot_h - frac * plot_h
        x_val = min_x + frac * (max_x - min_x)
        y_val = min_y + frac * (max_y - min_y)

        lines.append(f'  <line x1="{gx:.1f}" y1="{pad_top}" x2="{gx:.1f}" y2="{pad_top + plot_h}" stroke="#21262d" stroke-width="1" stroke-dasharray="4,4"/>')
        lines.append(f'  <line x1="{pad_left}" y1="{gy:.1f}" x2="{pad_left + plot_w}" y2="{gy:.1f}" stroke="#21262d" stroke-width="1" stroke-dasharray="4,4"/>')
        lines.append(
            f'  <text x="{gx:.1f}" y="{pad_top + plot_h + 20}" text-anchor="middle" fill="#8b949e" font-family="system-ui, -apple-system, sans-serif" font-size="11">{x_val:.2f}</text>'
        )
        lines.append(
            f'  <text x="{pad_left - 10}" y="{gy + 4:.1f}" text-anchor="end" fill="#8b949e" font-family="system-ui, -apple-system, sans-serif" font-size="11">{y_val:.2f}</text>'
        )

    # Axis labels
    lines.append(
        f'  <text x="{pad_left + plot_w // 2}" y="{height - 22}" text-anchor="middle" fill="#c9d1d9" font-family="system-ui, -apple-system, sans-serif" font-size="12" font-weight="600">{xml_escape(x_label)}</text>'
    )
    lines.append(
        f'  <text x="24" y="{pad_top + plot_h // 2}" text-anchor="middle" fill="#c9d1d9" font-family="system-ui, -apple-system, sans-serif" font-size="12" font-weight="600" transform="rotate(-90 24 {pad_top + plot_h // 2})">{xml_escape(y_label)}</text>'
    )

    # Pareto frontier polyline
    frontier = [p for p in computed if p.is_pareto]
    if len(frontier) >= 2:
        poly_pts = " ".join(f"{map_x(p.cost):.1f},{map_y(p.quality):.1f}" for p in frontier)
        lines.append(f'  <polyline points="{poly_pts}" fill="none" stroke="#3fb950" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"/>')

    # Scatter nodes & non-overlapping labels
    placed_labels: list[tuple[float, float]] = []
    for pt in computed:
        px = map_x(pt.cost)
        py = map_y(pt.quality)
        if pt.is_pareto:
            lines.append(f'  <circle cx="{px:.1f}" cy="{py:.1f}" r="9" fill="#3fb950" fill-opacity="0.22"/>')
            lines.append(f'  <circle cx="{px:.1f}" cy="{py:.1f}" r="5.5" fill="#3fb950" stroke="#0d1117" stroke-width="1.5"/>')
            label_color = "#f0f6fc"
            font_weight = "700"
        else:
            lines.append(f'  <circle cx="{px:.1f}" cy="{py:.1f}" r="4.5" fill="#8b949e" stroke="#0d1117" stroke-width="1.2"/>')
            label_color = "#8b949e"
            font_weight = "400"

        # Simple deterministic label collision avoidance
        lx = px + 10
        ly = py - 8
        anchor = "start"
        if lx > pad_left + plot_w - 70:
            lx = px - 10
            anchor = "end"
        for ox, oy in placed_labels:
            if abs(lx - ox) < 56 and abs(ly - oy) < 16:
                ly += 18
        ly = max(pad_top + 14, min(pad_top + plot_h - 8, ly))
        placed_labels.append((lx, ly))

        lines.append(
            f'  <text x="{lx:.1f}" y="{ly:.1f}" text-anchor="{anchor}" fill="{label_color}" font-family="system-ui, -apple-system, sans-serif" font-size="11" font-weight="{font_weight}">{xml_escape(pt.version)}</text>'
        )

    # Legend (top-right)
    leg_x = width - pad_right - 250
    leg_y = 32
    lines.append(f'  <circle cx="{leg_x}" cy="{leg_y}" r="5" fill="#3fb950"/>')
    lines.append(
        f'  <text x="{leg_x + 12}" y="{leg_y + 4}" fill="#e6edf3" font-family="system-ui, -apple-system, sans-serif" font-size="11">Pareto Frontier ({len(frontier)})</text>'
    )
    lines.append(f'  <circle cx="{leg_x + 138}" cy="{leg_y}" r="4.5" fill="#8b949e"/>')
    lines.append(
        f'  <text x="{leg_x + 150}" y="{leg_y + 4}" fill="#8b949e" font-family="system-ui, -apple-system, sans-serif" font-size="11">Dominated ({len(computed) - len(frontier)})</text>'
    )

    lines.append("</svg>")
    return _assert_privacy_safe("\n".join(lines) + "\n")
