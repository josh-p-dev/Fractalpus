"""DOM drift detector, selector migration patch synthesizer, atomic applier & rollback engine.

Pure Python 3.10+ stdlib-only (``html.parser`` — zero external dependencies).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Literal

from .crucible_leaderboard import (
    CrucibleLeaderboard,
    LeaderboardEntry,
    compute_percentiles,
    resolve_git_sha,
)

VOID_HTML_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)

_HIGH_PRIORITY_ATTRS = ("data-testid", "data-test", "data-cy")
_IDENTITY_ATTRS = ("data-testid", "data-test", "data-cy", "id", "name", "aria-label", "role", "type", "placeholder", "title")

_WHITESPACE_RE = re.compile(r"\s+")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_ATTR_SELECTOR_RE = re.compile(
    r"""^\[\s*([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*(?:(\*=|\^=|\$=|=)\s*(?:"([^"]*)"|'([^']*)'|([^\]]+?))\s*)?\]$"""
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_text(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _css_escape_attr_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _tokenize(value: str) -> set[str]:
    return {tok for tok in _TOKEN_SPLIT_RE.split(value.lower()) if tok}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    union = a | b
    return (len(a & b) / len(union)) if union else 0.0


def _split_classes(attrs: Mapping[str, str]) -> list[str]:
    raw = attrs.get("class", "")
    return [cls for cls in raw.split() if cls]


@dataclass(frozen=True)
class DOMElementSnapshot:
    """Immutable snapshot of a single parsed HTML DOM element."""

    tag: str
    attrs: dict[str, str]
    text: str
    ancestors: tuple[str, ...]
    child_index: int
    index: int
    parent_index: int | None
    path: str
    fingerprint: str


@dataclass(frozen=True)
class SelectorStep:
    """A single selector-based step in an HTML fixture crucible."""

    step_id: str
    selector: str
    expected_text: str | None = None
    expected_role: str | None = None
    expected_tag: str | None = None
    expected_attrs: Mapping[str, str] | None = None
    action: str = "click"


@dataclass(frozen=True)
class SelectorDriftFinding:
    """Drift check result for a single selector against an HTML snapshot."""

    step_id: str
    selector: str
    match_count: int
    status: Literal["healthy", "missing", "ambiguous"]
    matched_fingerprints: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "selector": self.selector,
            "match_count": self.match_count,
            "status": self.status,
            "matched_fingerprints": list(self.matched_fingerprints),
        }


@dataclass(frozen=True)
class DeoptBailoutTelemetry:
    """Structured fail-closed telemetry emitted when safe migration cannot proceed."""

    reason: str
    step_id: str
    old_selector: str
    candidate_count: int
    top_candidates: tuple[dict[str, Any], ...]
    confidence: float
    min_confidence: float
    margin: float
    min_margin: float
    timestamp_utc: str
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "step_id": self.step_id,
            "old_selector": self.old_selector,
            "candidate_count": self.candidate_count,
            "top_candidates": [dict(item) for item in self.top_candidates],
            "confidence": self.confidence,
            "min_confidence": self.min_confidence,
            "margin": self.margin,
            "min_margin": self.min_margin,
            "timestamp_utc": self.timestamp_utc,
            "details": dict(self.details),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DeoptBailoutTelemetry:
        return cls(
            reason=str(data["reason"]),
            step_id=str(data["step_id"]),
            old_selector=str(data["old_selector"]),
            candidate_count=int(data["candidate_count"]),
            top_candidates=tuple(dict(item) for item in data.get("top_candidates", ())),
            confidence=float(data["confidence"]),
            min_confidence=float(data["min_confidence"]),
            margin=float(data["margin"]),
            min_margin=float(data["min_margin"]),
            timestamp_utc=str(data["timestamp_utc"]),
            details=dict(data.get("details", {})),
        )


@dataclass(frozen=True)
class SelectorMigrationPatch:
    """A synthesized selector migration patch with rollback metadata."""

    patch_id: str
    step_id: str
    old_selector: str
    new_selector: str | None
    confidence: float
    runner_up_confidence: float
    evidence: dict[str, Any]
    rollback_snapshot: dict[str, Any]
    status: Literal["ready", "applied", "rolled_back", "deopt_bailout"]
    deopt_bailout: DeoptBailoutTelemetry | None
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "patch_id": self.patch_id,
            "step_id": self.step_id,
            "old_selector": self.old_selector,
            "new_selector": self.new_selector,
            "confidence": self.confidence,
            "runner_up_confidence": self.runner_up_confidence,
            "evidence": dict(self.evidence),
            "rollback_snapshot": dict(self.rollback_snapshot),
            "status": self.status,
            "deopt_bailout": (
                self.deopt_bailout.to_dict() if self.deopt_bailout is not None else None
            ),
            "timestamp_utc": self.timestamp_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SelectorMigrationPatch:
        raw_bailout = data.get("deopt_bailout")
        bailout = (
            DeoptBailoutTelemetry.from_dict(raw_bailout)
            if isinstance(raw_bailout, Mapping)
            else None
        )
        return cls(
            patch_id=str(data["patch_id"]),
            step_id=str(data["step_id"]),
            old_selector=str(data["old_selector"]),
            new_selector=(
                str(data["new_selector"]) if data.get("new_selector") is not None else None
            ),
            confidence=float(data["confidence"]),
            runner_up_confidence=float(data["runner_up_confidence"]),
            evidence=dict(data.get("evidence", {})),
            rollback_snapshot=dict(data.get("rollback_snapshot", {})),
            status=data["status"],
            deopt_bailout=bailout,
            timestamp_utc=str(data["timestamp_utc"]),
        )


@dataclass(frozen=True)
class MigrationApplyResult:
    """Outcome of atomically applying (and optionally rolling back) a migration patch."""

    ok: bool
    applied: bool
    rolled_back: bool
    patch: SelectorMigrationPatch
    verification_pass_rate: float
    deopt_bailout: DeoptBailoutTelemetry | None
    reason: str
    pre_hash: str
    post_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "applied": self.applied,
            "rolled_back": self.rolled_back,
            "patch": self.patch.to_dict(),
            "verification_pass_rate": self.verification_pass_rate,
            "deopt_bailout": (
                self.deopt_bailout.to_dict() if self.deopt_bailout is not None else None
            ),
            "reason": self.reason,
            "pre_hash": self.pre_hash,
            "post_hash": self.post_hash,
        }


@dataclass(frozen=True)
class FixtureCrucibleResult:
    """Result of running selector steps against an HTML fixture."""

    app_fixture_id: str
    adapter_exercised: str
    verification_tier: str
    passed_steps: int
    total_steps: int
    pass_rate: float
    p50_latency_ms: float
    p95_latency_ms: float
    step_results: tuple[dict[str, Any], ...]
    leaderboard_entry: LeaderboardEntry | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "app_fixture_id": self.app_fixture_id,
            "adapter_exercised": self.adapter_exercised,
            "verification_tier": self.verification_tier,
            "passed_steps": self.passed_steps,
            "total_steps": self.total_steps,
            "pass_rate": self.pass_rate,
            "p50_latency_ms": self.p50_latency_ms,
            "p95_latency_ms": self.p95_latency_ms,
            "step_results": [dict(item) for item in self.step_results],
            "leaderboard_entry": (
                self.leaderboard_entry.to_dict() if self.leaderboard_entry is not None else None
            ),
        }


class _DOMSnapshotBuilder(HTMLParser):
    """Stdlib HTMLParser collecting elements, hierarchy, and descendant text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._records: list[dict[str, Any]] = []
        self._stack: list[int] = []
        self._child_counts: dict[int | None, int] = {}

    def _next_child_index(self, parent_index: int | None) -> int:
        count = self._child_counts.get(parent_index, 0)
        self._child_counts[parent_index] = count + 1
        return count

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower_tag = tag.lower()
        parent_index = self._stack[-1] if self._stack else None
        child_index = self._next_child_index(parent_index)
        ancestors = tuple(self._records[i]["tag"] for i in self._stack)
        index = len(self._records)
        attr_map = {k.lower(): ("" if v is None else v) for k, v in attrs}
        path_parts = [f"{self._records[i]['tag']}[{self._records[i]['child_index']}]" for i in self._stack]
        path_parts.append(f"{lower_tag}[{child_index}]")
        self._records.append(
            {
                "tag": lower_tag,
                "attrs": attr_map,
                "text_parts": [],
                "ancestors": ancestors,
                "child_index": child_index,
                "index": index,
                "parent_index": parent_index,
                "path": "/".join(path_parts),
            }
        )
        if lower_tag not in VOID_HTML_TAGS:
            self._stack.append(index)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        lower_tag = tag.lower()
        if lower_tag not in VOID_HTML_TAGS and self._stack:
            self._stack.pop()

    def handle_endtag(self, tag: str) -> None:
        lower_tag = tag.lower()
        if lower_tag in VOID_HTML_TAGS:
            return
        for pos in range(len(self._stack) - 1, -1, -1):
            if self._records[self._stack[pos]]["tag"] == lower_tag:
                del self._stack[pos:]
                break

    def handle_data(self, data: str) -> None:
        if not data or not self._stack:
            return
        for idx in self._stack:
            self._records[idx]["text_parts"].append(data)

    def build(self) -> list[DOMElementSnapshot]:
        snapshots: list[DOMElementSnapshot] = []
        for rec in self._records:
            text = _normalize_text(" ".join(rec["text_parts"]))
            fp_payload = json.dumps(
                {
                    "tag": rec["tag"],
                    "attrs": rec["attrs"],
                    "text": text,
                    "path": rec["path"],
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            )
            fingerprint = _sha256_text(fp_payload)
            snapshots.append(
                DOMElementSnapshot(
                    tag=rec["tag"],
                    attrs=dict(rec["attrs"]),
                    text=text,
                    ancestors=rec["ancestors"],
                    child_index=rec["child_index"],
                    index=rec["index"],
                    parent_index=rec["parent_index"],
                    path=rec["path"],
                    fingerprint=fingerprint,
                )
            )
        return snapshots


def parse_html_snapshot(html: str) -> list[DOMElementSnapshot]:
    """Parse raw HTML into deterministic :class:`DOMElementSnapshot` nodes."""
    parser = _DOMSnapshotBuilder()
    parser.feed(html)
    parser.close()
    return parser.build()


@dataclass(frozen=True)
class _CompoundSelector:
    tag: str | None
    elem_id: str | None
    classes: tuple[str, ...]
    attr_checks: tuple[tuple[str, str | None, str | None], ...]


def _parse_compound_selector(token: str) -> _CompoundSelector:
    token = token.strip()
    if not token:
        raise ValueError("Empty compound CSS selector")

    tag: str | None = None
    elem_id: str | None = None
    classes: list[str] = []
    attr_checks: list[tuple[str, str | None, str | None]] = []

    i = 0
    n = len(token)
    while i < n:
        ch = token[i]
        if ch == "#":
            j = i + 1
            while j < n and token[j] not in ".#[":
                j += 1
            if j == i + 1:
                raise ValueError(f"Invalid id selector in {token!r}")
            elem_id = token[i + 1 : j]
            i = j
        elif ch == ".":
            j = i + 1
            while j < n and token[j] not in ".#[":
                j += 1
            if j == i + 1:
                raise ValueError(f"Invalid class selector in {token!r}")
            classes.append(token[i + 1 : j])
            i = j
        elif ch == "[":
            depth = 0
            quote: str | None = None
            j = i
            while j < n:
                c = token[j]
                if quote is not None:
                    if c == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if c == quote:
                        quote = None
                else:
                    if c in ('"', "'"):
                        quote = c
                    elif c == "[":
                        depth += 1
                    elif c == "]":
                        depth -= 1
                        if depth == 0:
                            break
                j += 1
            if j >= n or token[j] != "]":
                raise ValueError(f"Unclosed attribute selector in {token!r}")
            raw_attr = token[i : j + 1]
            m = _ATTR_SELECTOR_RE.match(raw_attr)
            if not m:
                raise ValueError(f"Unsupported attribute selector {raw_attr!r}")
            attr_name = m.group(1).lower()
            op = m.group(2)
            raw_val = m.group(3) if m.group(3) is not None else (
                m.group(4) if m.group(4) is not None else m.group(5)
            )
            if raw_val is not None:
                raw_val = raw_val.strip() if m.group(5) is not None else raw_val
                raw_val = raw_val.replace('\\"', '"').replace("\\\\", "\\")
            attr_checks.append((attr_name, op, raw_val))
            i = j + 1
        else:
            j = i
            while j < n and token[j] not in ".#[":
                j += 1
            ident = token[i:j].strip().lower()
            if ident and ident != "*":
                tag = ident
            i = j

    return _CompoundSelector(
        tag=tag,
        elem_id=elem_id,
        classes=tuple(classes),
        attr_checks=tuple(attr_checks),
    )


def _tokenize_selector(selector: str) -> list[tuple[str | None, _CompoundSelector]]:
    """Parse a CSS selector into ``(combinator, compound)`` steps."""
    s = selector.strip()
    if not s:
        return []

    parts: list[tuple[str | None, str]] = []
    buf: list[str] = []
    pending_comb: str | None = None
    in_bracket = 0
    quote: str | None = None

    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                i += 1
                buf.append(s[i])
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "[":
            in_bracket += 1
            buf.append(ch)
            i += 1
            continue
        if ch == "]":
            in_bracket = max(0, in_bracket - 1)
            buf.append(ch)
            i += 1
            continue
        if in_bracket == 0 and ch == ">":
            if buf:
                parts.append((pending_comb, "".join(buf).strip()))
                buf = []
            pending_comb = ">"
            i += 1
            continue
        if in_bracket == 0 and ch.isspace():
            if buf:
                parts.append((pending_comb, "".join(buf).strip()))
                buf = []
                if pending_comb != ">":
                    pending_comb = " "
            i += 1
            continue
        buf.append(ch)
        i += 1

    if buf:
        parts.append((pending_comb, "".join(buf).strip()))

    return [(comb, _parse_compound_selector(tok)) for comb, tok in parts if tok]


def _matches_compound(node: DOMElementSnapshot, comp: _CompoundSelector) -> bool:
    if comp.tag is not None and node.tag != comp.tag:
        return False
    if comp.elem_id is not None and node.attrs.get("id") != comp.elem_id:
        return False
    if comp.classes:
        node_classes = set(_split_classes(node.attrs))
        if not all(cls in node_classes for cls in comp.classes):
            return False
    for attr_name, op, expected in comp.attr_checks:
        if attr_name not in node.attrs:
            return False
        if op is None:
            continue
        actual = node.attrs[attr_name]
        exp = expected or ""
        if op == "=" and actual != exp:
            return False
        if op == "*=" and exp not in actual:
            return False
        if op == "^=" and not actual.startswith(exp):
            return False
        if op == "$=" and not actual.endswith(exp):
            return False
    return True


def match_css_selector(nodes: Sequence[DOMElementSnapshot], selector: str) -> list[DOMElementSnapshot]:
    """Match a CSS selector against parsed :class:`DOMElementSnapshot` nodes."""
    steps = _tokenize_selector(selector)
    if not steps:
        return []

    by_index: dict[int, DOMElementSnapshot] = {node.index: node for node in nodes}
    matched: list[DOMElementSnapshot] = []

    for node in nodes:
        if not _matches_compound(node, steps[-1][1]):
            continue
        if len(steps) == 1:
            matched.append(node)
            continue

        # Walk backwards through combinators
        ok = True
        curr = node
        for pos in range(len(steps) - 1, 0, -1):
            comb = steps[pos][0]
            prev_comp = steps[pos - 1][1]
            if comb == ">":
                parent_idx = curr.parent_index
                if parent_idx is None or parent_idx not in by_index:
                    ok = False
                    break
                parent = by_index[parent_idx]
                if not _matches_compound(parent, prev_comp):
                    ok = False
                    break
                curr = parent
            else:
                # Descendant combinator: find nearest matching ancestor
                found: DOMElementSnapshot | None = None
                p_idx = curr.parent_index
                while p_idx is not None and p_idx in by_index:
                    anc = by_index[p_idx]
                    if _matches_compound(anc, prev_comp):
                        found = anc
                        break
                    p_idx = anc.parent_index
                if found is None:
                    ok = False
                    break
                curr = found

        if ok:
            matched.append(node)

    return matched


def detect_drift(
    html: str,
    selectors: Mapping[str, str] | Sequence[SelectorStep],
) -> list[SelectorDriftFinding]:
    """Check selector health against an HTML snapshot."""
    nodes = parse_html_snapshot(html)
    pairs: list[tuple[str, str]] = []
    if isinstance(selectors, Mapping):
        for step_id, sel in selectors.items():
            pairs.append((str(step_id), str(sel)))
    else:
        for step in selectors:
            pairs.append((step.step_id, step.selector))

    findings: list[SelectorDriftFinding] = []
    for step_id, sel in pairs:
        hits = match_css_selector(nodes, sel)
        count = len(hits)
        if count == 0:
            status: Literal["healthy", "missing", "ambiguous"] = "missing"
        elif count == 1:
            status = "healthy"
        else:
            status = "ambiguous"
        findings.append(
            SelectorDriftFinding(
                step_id=step_id,
                selector=sel,
                match_count=count,
                status=status,
                matched_fingerprints=tuple(h.fingerprint for h in hits),
            )
        )
    return findings


def _extract_selector_hints(selector: str) -> dict[str, Any]:
    hints: dict[str, Any] = {"tag": None, "id": None, "classes": [], "attrs": {}, "tokens": set()}
    try:
        steps = _tokenize_selector(selector)
    except ValueError:
        hints["tokens"] = _tokenize(selector)
        return hints

    if steps:
        leaf = steps[-1][1]
        hints["tag"] = leaf.tag
        hints["id"] = leaf.elem_id
        hints["classes"] = list(leaf.classes)
        for attr_name, op, val in leaf.attr_checks:
            if op == "=" and val is not None:
                hints["attrs"][attr_name] = val
            if val:
                hints["tokens"] |= _tokenize(val)
        if leaf.elem_id:
            hints["tokens"] |= _tokenize(leaf.elem_id)
        for cls in leaf.classes:
            hints["tokens"] |= _tokenize(cls)
    return hints


def _score_candidate(
    node: DOMElementSnapshot,
    *,
    baseline_node: DOMElementSnapshot | None,
    selector_hints: dict[str, Any],
    expected_hints: Mapping[str, Any] | None,
) -> tuple[float, list[str]]:
    score = 0.0
    max_possible = 0.0
    reasons: list[str] = []

    def add_signal(weight: float, matched: float, label: str | None = None) -> None:
        nonlocal score, max_possible
        max_possible += weight
        if matched > 0.0:
            score += weight * matched
            if label:
                reasons.append(label)

    # Baseline-derived strong identity signals
    if baseline_node is not None:
        for attr in _HIGH_PRIORITY_ATTRS:
            base_val = baseline_node.attrs.get(attr)
            if base_val:
                hit = 1.0 if node.attrs.get(attr) == base_val else 0.0
                add_signal(4.0, hit, f"attr:{attr}={base_val}" if hit else None)
        for attr in ("aria-label", "name", "id"):
            base_val = baseline_node.attrs.get(attr)
            if base_val:
                hit = 1.0 if node.attrs.get(attr) == base_val else 0.0
                add_signal(3.0, hit, f"attr:{attr}={base_val}" if hit else None)
        base_role = baseline_node.attrs.get("role")
        if base_role:
            hit = 1.0 if node.attrs.get("role") == base_role else 0.0
            add_signal(2.0, hit, f"role={base_role}" if hit else None)
        if baseline_node.text:
            if node.text == baseline_node.text:
                add_signal(3.0, 1.0, f"text={baseline_node.text}")
            else:
                sim = _jaccard(_tokenize(baseline_node.text), _tokenize(node.text))
                add_signal(3.0, sim, f"text_sim={sim:.2f}" if sim > 0.0 else None)
        add_signal(1.5, 1.0 if node.tag == baseline_node.tag else 0.0, f"tag={node.tag}" if node.tag == baseline_node.tag else None)

        base_classes = set(_split_classes(baseline_node.attrs))
        if base_classes:
            node_classes = set(_split_classes(node.attrs))
            cls_tokens_base = {t for c in base_classes for t in _tokenize(c)}
            cls_tokens_node = {t for c in node_classes for t in _tokenize(c)}
            cls_sim = _jaccard(cls_tokens_base, cls_tokens_node)
            add_signal(1.0, cls_sim, f"class_sim={cls_sim:.2f}" if cls_sim > 0.0 else None)

        if baseline_node.ancestors:
            anc_sim = _jaccard(set(baseline_node.ancestors), set(node.ancestors))
            add_signal(0.8, anc_sim, f"ancestor_sim={anc_sim:.2f}" if anc_sim > 0.0 else None)
    else:
        # Selector-derived signals when no baseline HTML is available
        if selector_hints["tag"]:
            hit = 1.0 if node.tag == selector_hints["tag"] else 0.0
            add_signal(1.5, hit, f"tag={node.tag}" if hit else None)
        for attr, val in selector_hints["attrs"].items():
            weight = 4.0 if attr in _HIGH_PRIORITY_ATTRS else 2.5
            hit = 1.0 if node.attrs.get(attr) == val else 0.0
            add_signal(weight, hit, f"attr:{attr}={val}" if hit else None)
        if selector_hints["tokens"]:
            node_tokens: set[str] = set()
            node_tokens |= _tokenize(node.text)
            for attr in _IDENTITY_ATTRS:
                if attr in node.attrs:
                    node_tokens |= _tokenize(node.attrs[attr])
            for cls in _split_classes(node.attrs):
                node_tokens |= _tokenize(cls)
            sim = _jaccard(selector_hints["tokens"], node_tokens)
            add_signal(2.5, sim, f"token_sim={sim:.2f}" if sim > 0.0 else None)

    # Explicit expected_hints override/reinforcement
    if expected_hints:
        exp_text = expected_hints.get("text") or expected_hints.get("expected_text")
        if exp_text:
            hit = 1.0 if _normalize_text(str(exp_text)) == node.text else _jaccard(_tokenize(str(exp_text)), _tokenize(node.text))
            add_signal(3.0, hit, f"expected_text={exp_text}" if hit > 0 else None)
        exp_role = expected_hints.get("role") or expected_hints.get("expected_role")
        if exp_role:
            hit = 1.0 if node.attrs.get("role") == str(exp_role) else 0.0
            add_signal(2.0, hit, f"expected_role={exp_role}" if hit else None)
        exp_tag = expected_hints.get("tag") or expected_hints.get("expected_tag")
        if exp_tag:
            hit = 1.0 if node.tag == str(exp_tag).lower() else 0.0
            add_signal(1.5, hit, f"expected_tag={exp_tag}" if hit else None)
        exp_attrs = expected_hints.get("attrs") or expected_hints.get("expected_attrs")
        if isinstance(exp_attrs, Mapping):
            for k, v in exp_attrs.items():
                key = str(k).lower()
                val = str(v)
                weight = 4.0 if key in _HIGH_PRIORITY_ATTRS else 2.5
                hit = 1.0 if node.attrs.get(key) == val else 0.0
                add_signal(weight, hit, f"expected_attr:{key}={val}" if hit else None)

    if max_possible <= 0.0:
        return (0.0, [])
    return (round(score / max_possible, 6), reasons)


def _construct_unique_selector(
    nodes: Sequence[DOMElementSnapshot],
    target: DOMElementSnapshot,
) -> str | None:
    def is_unique(candidate: str) -> bool:
        try:
            hits = match_css_selector(nodes, candidate)
        except ValueError:
            return False
        return len(hits) == 1 and hits[0].fingerprint == target.fingerprint

    # 1. High-priority test attributes
    for attr in _HIGH_PRIORITY_ATTRS:
        val = target.attrs.get(attr)
        if val:
            cand = f'[{attr}="{_css_escape_attr_value(val)}"]'
            if is_unique(cand):
                return cand

    # 2. Element id
    elem_id = target.attrs.get("id")
    if elem_id and re.match(r"^[A-Za-z_][A-Za-z0-9_-]*$", elem_id):
        cand = f"#{elem_id}"
        if is_unique(cand):
            return cand

    # 3. aria-label / name
    for attr in ("aria-label", "name"):
        val = target.attrs.get(attr)
        if val:
            cand = f'[{attr}="{_css_escape_attr_value(val)}"]'
            if is_unique(cand):
                return cand

    # 4. tag + attribute combinations
    for attr in ("data-testid", "data-test", "data-cy", "aria-label", "name", "role", "type", "placeholder", "title", "href", "value"):
        val = target.attrs.get(attr)
        if val:
            cand = f'{target.tag}[{attr}="{_css_escape_attr_value(val)}"]'
            if is_unique(cand):
                return cand

    # 5. Unique class combination
    classes = _split_classes(target.attrs)
    if classes:
        for cls in classes:
            cand = f"{target.tag}.{cls}"
            if is_unique(cand):
                return cand
        cand = f"{target.tag}." + ".".join(classes)
        if is_unique(cand):
            return cand

    # 6. Ancestor-qualified child path
    by_index = {n.index: n for n in nodes}
    chain: list[DOMElementSnapshot] = [target]
    curr = target
    while curr.parent_index is not None and curr.parent_index in by_index:
        parent = by_index[curr.parent_index]
        chain.append(parent)
        parts: list[str] = []
        for item in reversed(chain):
            item_id = item.attrs.get("id")
            if item_id and re.match(r"^[A-Za-z_][A-Za-z0-9_-]*$", item_id):
                parts.append(f"#{item_id}")
            elif item.attrs.get("data-testid"):
                parts.append(f'{item.tag}[data-testid="{_css_escape_attr_value(item.attrs["data-testid"])}"]')
            elif _split_classes(item.attrs):
                parts.append(f"{item.tag}.{_split_classes(item.attrs)[0]}")
            else:
                parts.append(item.tag)
        cand = " > ".join(parts)
        if is_unique(cand):
            return cand
        curr = parent

    return None


def synthesize_migration_patch(
    html: str,
    old_selector: str,
    *,
    step_id: str = "",
    expected_hints: Mapping[str, Any] | None = None,
    baseline_html: str | None = None,
    rollback_snapshot: Mapping[str, Any] | None = None,
    min_confidence: float = 0.55,
    min_margin: float = 0.15,
) -> SelectorMigrationPatch:
    """Synthesize a verified unique CSS selector patch, failing closed on low confidence or ambiguity."""
    nodes = parse_html_snapshot(html)
    timestamp = _utc_now_iso()
    patch_id = f"patch-{uuid.uuid4().hex[:12]}"
    resolved_step_id = step_id or old_selector
    rb_snapshot = dict(rollback_snapshot) if rollback_snapshot is not None else {}

    baseline_node: DOMElementSnapshot | None = None
    if baseline_html is not None:
        base_nodes = parse_html_snapshot(baseline_html)
        base_matches = match_css_selector(base_nodes, old_selector)
        if len(base_matches) == 1:
            baseline_node = base_matches[0]

    selector_hints = _extract_selector_hints(old_selector)

    scored: list[tuple[float, DOMElementSnapshot, list[str]]] = []
    for node in nodes:
        conf, reasons = _score_candidate(
            node,
            baseline_node=baseline_node,
            selector_hints=selector_hints,
            expected_hints=expected_hints,
        )
        if conf > 0.0:
            scored.append((conf, node, reasons))

    scored.sort(key=lambda item: (-item[0], item[1].index))
    top_candidates = tuple(
        {
            "tag": node.tag,
            "attrs": dict(node.attrs),
            "text": node.text,
            "path": node.path,
            "confidence": conf,
            "reasons": list(reasons),
        }
        for conf, node, reasons in scored[:5]
    )

    def bailout(reason: str, confidence: float, runner_up: float, details: dict[str, Any]) -> SelectorMigrationPatch:
        margin = round(confidence - runner_up, 6)
        telemetry = DeoptBailoutTelemetry(
            reason=reason,
            step_id=resolved_step_id,
            old_selector=old_selector,
            candidate_count=len(scored),
            top_candidates=top_candidates,
            confidence=confidence,
            min_confidence=min_confidence,
            margin=margin,
            min_margin=min_margin,
            timestamp_utc=timestamp,
            details=details,
        )
        return SelectorMigrationPatch(
            patch_id=patch_id,
            step_id=resolved_step_id,
            old_selector=old_selector,
            new_selector=None,
            confidence=confidence,
            runner_up_confidence=runner_up,
            evidence={"reasons": details.get("reasons", [])},
            rollback_snapshot=rb_snapshot,
            status="deopt_bailout",
            deopt_bailout=telemetry,
            timestamp_utc=timestamp,
        )

    if not scored:
        return bailout("no_candidates", 0.0, 0.0, {"message": "No candidate elements matched any signals."})

    top_conf, top_node, top_reasons = scored[0]
    runner_up_conf = scored[1][0] if len(scored) > 1 else 0.0
    margin = round(top_conf - runner_up_conf, 6)

    if top_conf < min_confidence:
        return bailout(
            "low_confidence",
            top_conf,
            runner_up_conf,
            {"reasons": top_reasons, "message": f"Top confidence {top_conf} < min_confidence {min_confidence}."},
        )

    if len(scored) > 1 and margin < min_margin:
        return bailout(
            "ambiguous_candidates",
            top_conf,
            runner_up_conf,
            {"reasons": top_reasons, "message": f"Confidence margin {margin} < min_margin {min_margin}."},
        )

    new_selector = _construct_unique_selector(nodes, top_node)
    if new_selector is None:
        return bailout(
            "no_unique_selector",
            top_conf,
            runner_up_conf,
            {"reasons": top_reasons, "message": "Could not construct a unique CSS selector for target element."},
        )

    return SelectorMigrationPatch(
        patch_id=patch_id,
        step_id=resolved_step_id,
        old_selector=old_selector,
        new_selector=new_selector,
        confidence=top_conf,
        runner_up_confidence=runner_up_conf,
        evidence={
            "reasons": top_reasons,
            "target_fingerprint": top_node.fingerprint,
            "target_path": top_node.path,
            "baseline_matched": baseline_node is not None,
        },
        rollback_snapshot=rb_snapshot,
        status="ready",
        deopt_bailout=None,
        timestamp_utc=timestamp,
    )


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _dict_hash(mapping: Mapping[str, str]) -> str:
    payload = json.dumps(dict(mapping), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return _sha256_text(payload)


def apply_migration_patch(
    target: str | Path | dict[str, str],
    patch: SelectorMigrationPatch,
    *,
    verifier: Callable[[dict[str, str]], float | bool] | None = None,
    html: str | None = None,
) -> MigrationApplyResult:
    """Atomically apply a migration patch, verify it, and roll back byte-for-byte on failure."""
    is_file = not isinstance(target, dict)
    target_path = Path(target) if is_file else None

    if is_file and target_path is not None:
        raw_bytes = target_path.read_bytes()
        pre_hash = _sha256_bytes(raw_bytes)
        current_map: dict[str, str] = json.loads(raw_bytes.decode("utf-8"))
        snapshot = {
            **patch.rollback_snapshot,
            "target_type": "file",
            "path": str(target_path),
            "pre_hash": pre_hash,
            "raw_bytes_b64": base64.b64encode(raw_bytes).decode("ascii"),
        }
    else:
        assert isinstance(target, dict)
        current_map = dict(target)
        pre_hash = _dict_hash(current_map)
        snapshot = {
            **patch.rollback_snapshot,
            "target_type": "dict",
            "pre_hash": pre_hash,
            "mapping": dict(current_map),
        }

    if patch.new_selector is None or patch.deopt_bailout is not None:
        return MigrationApplyResult(
            ok=False,
            applied=False,
            rolled_back=False,
            patch=replace(patch, rollback_snapshot=snapshot),
            verification_pass_rate=0.0,
            deopt_bailout=patch.deopt_bailout,
            reason="patch_not_applicable",
            pre_hash=pre_hash,
            post_hash=pre_hash,
        )

    # Apply update
    updated_map = dict(current_map)
    if patch.step_id in updated_map:
        updated_map[patch.step_id] = patch.new_selector
    else:
        updated_key = False
        for k, v in list(updated_map.items()):
            if v == patch.old_selector:
                updated_map[k] = patch.new_selector
                updated_key = True
        if not updated_key:
            updated_map[patch.step_id] = patch.new_selector

    if is_file and target_path is not None:
        new_bytes = (json.dumps(updated_map, indent=2, sort_keys=True) + "\n").encode("utf-8")
        _atomic_write_bytes(target_path, new_bytes)
    else:
        assert isinstance(target, dict)
        target.clear()
        target.update(updated_map)

    # Verify post-patch state
    verify_error: str | None = None
    pass_rate = 1.0
    try:
        if verifier is not None:
            res = verifier(dict(updated_map))
            if isinstance(res, bool):
                pass_rate = 1.0 if res else 0.0
            else:
                pass_rate = float(res)
        elif html is not None:
            nodes = parse_html_snapshot(html)
            hits = match_css_selector(nodes, patch.new_selector)
            pass_rate = 1.0 if len(hits) == 1 else 0.0
    except Exception as exc:  # noqa: BLE001  # pragma: no cover - defensive rollback path
        pass_rate = 0.0
        verify_error = f"{type(exc).__name__}: {exc}"

    if pass_rate < 1.0:
        patched_with_snapshot = replace(patch, rollback_snapshot=snapshot, status="rolled_back")
        rollback_migration_patch(target, patched_with_snapshot)
        if is_file and target_path is not None:
            post_hash = _sha256_bytes(target_path.read_bytes())
        else:
            assert isinstance(target, dict)
            post_hash = _dict_hash(target)
        bailout = DeoptBailoutTelemetry(
            reason="post_patch_verification_failed",
            step_id=patch.step_id,
            old_selector=patch.old_selector,
            candidate_count=1,
            top_candidates=(),
            confidence=patch.confidence,
            min_confidence=0.0,
            margin=round(patch.confidence - patch.runner_up_confidence, 6),
            min_margin=0.0,
            timestamp_utc=_utc_now_iso(),
            details={
                "verification_pass_rate": pass_rate,
                "error": verify_error,
                "pre_hash": pre_hash,
                "post_hash": post_hash,
            },
        )
        rolled_patch = replace(patched_with_snapshot, deopt_bailout=bailout)
        return MigrationApplyResult(
            ok=False,
            applied=False,
            rolled_back=True,
            patch=rolled_patch,
            verification_pass_rate=pass_rate,
            deopt_bailout=bailout,
            reason="post_patch_verification_failed",
            pre_hash=pre_hash,
            post_hash=post_hash,
        )

    if is_file and target_path is not None:
        post_hash = _sha256_bytes(target_path.read_bytes())
    else:
        assert isinstance(target, dict)
        post_hash = _dict_hash(target)

    applied_patch = replace(patch, rollback_snapshot=snapshot, status="applied")
    return MigrationApplyResult(
        ok=True,
        applied=True,
        rolled_back=False,
        patch=applied_patch,
        verification_pass_rate=pass_rate,
        deopt_bailout=None,
        reason="applied",
        pre_hash=pre_hash,
        post_hash=post_hash,
    )


def rollback_migration_patch(
    target: str | Path | dict[str, str],
    patch: SelectorMigrationPatch,
) -> bool:
    """Restore the pre-patch state captured in ``patch.rollback_snapshot``."""
    snapshot = patch.rollback_snapshot
    if not snapshot:
        return False

    if isinstance(target, dict):
        saved = snapshot.get("mapping")
        if not isinstance(saved, Mapping):
            return False
        target.clear()
        target.update({str(k): str(v) for k, v in saved.items()})
        return True

    target_path = Path(target)
    b64 = snapshot.get("raw_bytes_b64")
    if isinstance(b64, str):
        raw_bytes = base64.b64decode(b64.encode("ascii"))
        _atomic_write_bytes(target_path, raw_bytes)
        return True
    saved = snapshot.get("mapping")
    if isinstance(saved, Mapping):
        raw_bytes = (json.dumps(dict(saved), indent=2, sort_keys=True) + "\n").encode("utf-8")
        _atomic_write_bytes(target_path, raw_bytes)
        return True
    return False


def evaluate_html_fixture_crucible(
    html: str,
    steps: Sequence[SelectorStep],
    *,
    app_fixture_id: str,
    adapter_exercised: str = "html_dom_crucible",
    leaderboard: CrucibleLeaderboard | None = None,
    verification_tier: str = "unit_verified",
    provenance: str = "local_html_fixture",
    git_sha: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> FixtureCrucibleResult:
    """Execute real CSS selector checks against an HTML fixture and optionally record to leaderboard."""
    nodes = parse_html_snapshot(html)
    step_results: list[dict[str, Any]] = []
    latencies_ms: list[float] = []
    passed_steps = 0

    for step in steps:
        t0 = time.perf_counter()
        hits = match_css_selector(nodes, step.selector)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(elapsed_ms)

        ok = len(hits) == 1
        reason = "ok" if ok else ("missing" if len(hits) == 0 else "ambiguous")
        if ok:
            node = hits[0]
            if step.expected_tag is not None and node.tag != step.expected_tag.lower():
                ok = False
                reason = "tag_mismatch"
            elif step.expected_role is not None and node.attrs.get("role") != step.expected_role:
                ok = False
                reason = "role_mismatch"
            elif step.expected_text is not None and node.text != _normalize_text(step.expected_text):
                ok = False
                reason = "text_mismatch"
            elif step.expected_attrs is not None:
                for k, v in step.expected_attrs.items():
                    if node.attrs.get(str(k).lower()) != str(v):
                        ok = False
                        reason = f"attr_mismatch:{k}"
                        break

        if ok:
            passed_steps += 1
        step_results.append(
            {
                "step_id": step.step_id,
                "selector": step.selector,
                "action": step.action,
                "match_count": len(hits),
                "ok": ok,
                "reason": reason,
                "latency_ms": elapsed_ms,
                "matched_fingerprint": hits[0].fingerprint if len(hits) == 1 else None,
            }
        )

    total_steps = len(steps)
    pass_rate = (passed_steps / total_steps) if total_steps > 0 else 0.0
    p50_ms, p95_ms = compute_percentiles(latencies_ms)

    entry: LeaderboardEntry | None = None
    if leaderboard is not None:
        entry = LeaderboardEntry(
            run_id=uuid.uuid4().hex,
            timestamp_utc=_utc_now_iso(),
            app_fixture_id=app_fixture_id,
            adapter_exercised=adapter_exercised,
            pass_rate=pass_rate,
            passed_steps=passed_steps,
            total_steps=total_steps,
            p50_latency_ms=p50_ms,
            p95_latency_ms=p95_ms,
            git_sha=git_sha if git_sha is not None else resolve_git_sha(),
            verification_tier=verification_tier,
            provenance=provenance,
            metadata=dict(metadata) if metadata is not None else {},
        )
        leaderboard.append(entry)

    return FixtureCrucibleResult(
        app_fixture_id=app_fixture_id,
        adapter_exercised=adapter_exercised,
        verification_tier=verification_tier,
        passed_steps=passed_steps,
        total_steps=total_steps,
        pass_rate=pass_rate,
        p50_latency_ms=p50_ms,
        p95_latency_ms=p95_ms,
        step_results=tuple(step_results),
        leaderboard_entry=entry,
    )
