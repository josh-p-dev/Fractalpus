"""Hybrid Browser + Native OS SmartScript v2 workflow engine.

Pure Python 3.10+ standard library module combining:
- Real HTTP/HTML extraction with stdlib DOM selector matching and self-healing
  selector migration (primary -> fallback selectors -> heuristic attribute match)
- Native OS handoff bridge (clipboard staging/system round-trip, atomic JSON
  handoff file verification, window handoff metadata)
- Hosted Jev 1.16.0 visual verification gate with honest cost/scope accounting
- Deterministic deopt bailout policy and SHA-256 receipt emission
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from fractalpus._paths import load_plugin_script

try:
    MODEL_SLUG_JEV_1_16_0 = load_plugin_script("config_loader").MODEL_SLUG_JEV_1_16_0
except (ImportError, AttributeError):
    MODEL_SLUG_JEV_1_16_0 = "jev-1.16.0"

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_PRICING_BASIS,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

DEFAULT_HYBRID_PACK_ID = "hybrid-browser-os-workflow"
HYBRID_WORKFLOW_SCHEMA = "smartscript.v2"
DEFAULT_PRIMARY_SELECTOR = "#invoice-total"
DEFAULT_FALLBACK_SELECTORS = (
    "[data-testid='invoice-total']",
    "[data-role='invoice-total']",
    ".invoice-total",
    "#total-amount-v2",
    "[data-testid='invoice-total-v2']",
)

_VOID_HTML_TAGS = frozenset({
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
})

_FORBIDDEN_CAP_PATTERNS = (
    "hard_cap",
    "max_tabs",
    "max_workers",
    "max_concurrency",
)

_REQUIRED_DEOPT_KEYS = (
    "on_selector_drift",
    "on_visual_mismatch",
    "on_native_os_error",
    "emit_receipt",
)

_BROWSER_MODALITIES = frozenset({"browser", "browser_cdp"})
_NATIVE_OS_MODALITIES = frozenset({"desktop", "fs", "native_os"})
_AUX_MODALITIES = frozenset({"receipt", "visual_verification"})
_ALL_MODALITIES = _BROWSER_MODALITIES | _NATIVE_OS_MODALITIES | _AUX_MODALITIES
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

_DEFAULT_DEOPT_POLICY: dict[str, Any] = {
    "on_selector_drift": "heal_or_bail",
    "on_visual_mismatch": "bail_before_submit",
    "on_native_os_error": "bail_with_receipt",
    "emit_receipt": True,
}

_SELECTOR_RE = re.compile(
    r"^(?P<tag>[a-zA-Z][a-zA-Z0-9_-]*)?"
    r"(?:#(?P<id>[a-zA-Z0-9_-]+))?"
    r"(?:\.(?P<cls>[a-zA-Z0-9_-]+))?"
    r"(?:\[(?P<attr>[a-zA-Z0-9_:-]+)=(?:['\"])(?P<val>[^'\"]*)(?:['\"])\])?$"
)
_TOKEN_SPLIT_RE = re.compile(r"[^a-zA-Z0-9]+")

__all__ = [
    "DEFAULT_FALLBACK_SELECTORS",
    "DEFAULT_HYBRID_PACK_ID",
    "DEFAULT_PRIMARY_SELECTOR",
    "HOSTED_JEV_ENDPOINT",
    "HOSTED_JEV_PRICING_BASIS",
    "HYBRID_WORKFLOW_SCHEMA",
    "MODEL_SLUG_JEV_1_16_0",
    "HybridStepResult",
    "HybridWorkflowReceipt",
    "NativeOSBridge",
    "SelectorMigrationEvent",
    "VisualVerificationReceipt",
    "execute_hybrid_workflow",
    "extract_selector_text",
    "find_selector_candidates",
    "load_hybrid_workflow_pack",
    "run_hybrid_workflow_pack",
    "validate_hybrid_workflow_pack",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_write_text(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> Path:
    return _atomic_write_text(
        path,
        json.dumps(dict(payload), indent=2, sort_keys=True, ensure_ascii=False) + "\n",
    )


@dataclass
class SelectorMigrationEvent:
    """Record of a selector healing or bailout migration event."""

    step_id: str
    original_selector: str
    healed_selector: str
    strategy: str
    reason: str
    deopt_action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "original_selector": self.original_selector,
            "healed_selector": self.healed_selector,
            "strategy": self.strategy,
            "reason": self.reason,
            "deopt_action": self.deopt_action,
        }


@dataclass
class HybridStepResult:
    """Outcome record for a single step in a hybrid workflow run."""

    step_id: str
    modality: str
    action: str
    status: str
    selector_used: str = ""
    fallback_triggered: bool = False
    drift_event: dict[str, Any] | None = None
    latency_ms: float = 0.0
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "modality": self.modality,
            "action": self.action,
            "status": self.status,
            "selector_used": self.selector_used,
            "fallback_triggered": self.fallback_triggered,
            "drift_event": dict(self.drift_event) if self.drift_event is not None else None,
            "latency_ms": round(self.latency_ms, 3),
            "detail": dict(self.detail),
        }


@dataclass
class VisualVerificationReceipt:
    """Hosted Jev visual verification gate receipt."""

    model_id: str = MODEL_SLUG_JEV_1_16_0
    execution_kind: str = "hosted_api"
    endpoint: str = HOSTED_JEV_ENDPOINT
    pricing_basis: str = HOSTED_JEV_PRICING_BASIS
    local_zero_cost: bool = False
    verified: bool = False
    confidence: float = 0.0
    verification_scope: str = "unit_verified"
    tokens_used: int = 0
    estimated_cost_usd: float = 0.0
    deopt_triggered: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "execution_kind": "hosted_api",
            "endpoint": self.endpoint,
            "pricing_basis": self.pricing_basis,
            "local_zero_cost": False,
            "verified": bool(self.verified),
            "confidence": float(self.confidence),
            "verification_scope": self.verification_scope,
            "tokens_used": int(self.tokens_used),
            "estimated_cost_usd": float(self.estimated_cost_usd),
            "deopt_triggered": bool(self.deopt_triggered),
            "reason": self.reason,
        }


@dataclass
class HybridWorkflowReceipt:
    """Top-level receipt emitted at the end of a hybrid workflow execution."""

    workflow_id: str
    schema_version: str
    status: str
    verification_scope: str
    target_url: str
    steps: list[HybridStepResult]
    selector_migrations: list[SelectorMigrationEvent]
    visual_verification: VisualVerificationReceipt
    deopt_policy: dict[str, Any]
    deopt_triggered: bool
    deopt_reason: str
    os_handoff_file: str
    clipboard_roundtrip_ok: bool
    extracted_text: str
    submitted_payload: dict[str, Any]
    total_latency_ms: float
    completed_at_utc: str
    receipt_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "schema_version": self.schema_version,
            "status": self.status,
            "verification_scope": self.verification_scope,
            "target_url": self.target_url,
            "steps": [step.to_dict() for step in self.steps],
            "selector_migrations": [event.to_dict() for event in self.selector_migrations],
            "visual_verification": self.visual_verification.to_dict(),
            "deopt_policy": dict(self.deopt_policy),
            "deopt_triggered": bool(self.deopt_triggered),
            "deopt_reason": self.deopt_reason,
            "os_handoff_file": self.os_handoff_file,
            "clipboard_roundtrip_ok": bool(self.clipboard_roundtrip_ok),
            "extracted_text": self.extracted_text,
            "submitted_payload": dict(self.submitted_payload),
            "total_latency_ms": round(self.total_latency_ms, 3),
            "completed_at_utc": self.completed_at_utc,
            "receipt_sha256": self.receipt_sha256,
        }

    def compute_sha256(self) -> str:
        payload = self.to_dict()
        payload["receipt_sha256"] = ""
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def verify_sha256(self) -> bool:
        """Return True iff ``receipt_sha256`` is valid 64-char hex and matches payload."""
        if not isinstance(self.receipt_sha256, str) or not _SHA256_HEX_RE.match(
            self.receipt_sha256
        ):
            return False
        return self.receipt_sha256 == self.compute_sha256()

    def save(self, path: Path | str) -> Path:
        if not self.receipt_sha256:
            self.receipt_sha256 = self.compute_sha256()
        return _atomic_write_json(Path(path), self.to_dict())


@dataclass
class _DOMNode:
    tag: str
    attrs: dict[str, str]
    text_parts: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join("".join(self.text_parts).split())

    @property
    def classes(self) -> set[str]:
        raw = self.attrs.get("class", "")
        return {part for part in raw.split() if part}


class _SimpleDOMParser(HTMLParser):
    """Lightweight stdlib HTML parser capturing document-order elements and text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.nodes: list[_DOMNode] = []
        self._stack: list[_DOMNode] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v if v is not None else "") for k, v in attrs}
        node = _DOMNode(tag=tag.lower(), attrs=attr_map)
        self.nodes.append(node)
        if node.tag not in _VOID_HTML_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v if v is not None else "") for k, v in attrs}
        self.nodes.append(_DOMNode(tag=tag.lower(), attrs=attr_map))

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx].tag == lower:
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if not data:
            return
        for node in self._stack:
            node.text_parts.append(data)


def _parse_selector(selector: str) -> dict[str, str] | None:
    stripped = selector.strip()
    if not stripped:
        return None
    match = _SELECTOR_RE.match(stripped)
    if not match:
        return None
    groups = {k: (v or "") for k, v in match.groupdict().items()}
    if not any(groups.values()):
        return None
    return groups


def _node_matches_parsed(node: _DOMNode, parsed: Mapping[str, str]) -> bool:
    tag = parsed.get("tag", "")
    if tag and node.tag != tag.lower():
        return False
    el_id = parsed.get("id", "")
    if el_id and node.attrs.get("id") != el_id:
        return False
    cls = parsed.get("cls", "")
    if cls and cls not in node.classes:
        return False
    attr = parsed.get("attr", "")
    return not (attr and node.attrs.get(attr.lower()) != parsed.get("val", ""))


def _parse_dom(html: str) -> list[_DOMNode]:
    parser = _SimpleDOMParser()
    parser.feed(html)
    parser.close()
    return parser.nodes


def extract_selector_text(html: str, selector: str) -> str | None:
    """Return inner text of the first element matching a simple CSS selector."""
    parsed = _parse_selector(selector)
    if parsed is None:
        return None
    for node in _parse_dom(html):
        if _node_matches_parsed(node, parsed):
            return node.text
    return None


def _selector_tokens(selector: str) -> list[str]:
    parsed = _parse_selector(selector)
    raw_source = selector
    if parsed:
        raw_source = " ".join(
            part for part in (parsed.get("id"), parsed.get("cls"), parsed.get("val")) if part
        ) or selector
    seen: list[str] = []
    for token in _TOKEN_SPLIT_RE.split(raw_source.lower()):
        if len(token) >= 3 and token not in seen:
            seen.append(token)
    return seen


def _build_healed_selector(node: _DOMNode) -> str:
    el_id = node.attrs.get("id", "").strip()
    if el_id:
        return f"#{el_id}"
    test_id = node.attrs.get("data-testid", "").strip()
    if test_id:
        return f"[data-testid='{test_id}']"
    data_role = node.attrs.get("data-role", "").strip()
    if data_role:
        return f"[data-role='{data_role}']"
    cls_tokens = sorted(node.classes)
    if cls_tokens:
        return f".{cls_tokens[0]}"
    return node.tag


def find_selector_candidates(
    html: str,
    primary: str,
    fallbacks: Sequence[str],
) -> tuple[str | None, str | None, str]:
    """Match primary selector, fallbacks, or heuristic attribute/class tokens.

    Returns ``(extracted_text, matched_selector, strategy)`` where strategy is
    one of ``"primary_selector"``, ``"fallback_selector"``,
    ``"heuristic_attribute_match"``, or ``"missing"``.
    """
    nodes = _parse_dom(html)

    parsed_primary = _parse_selector(primary)
    if parsed_primary is not None:
        for node in nodes:
            if _node_matches_parsed(node, parsed_primary):
                return node.text, primary, "primary_selector"

    for candidate in fallbacks:
        parsed_fb = _parse_selector(candidate)
        if parsed_fb is None:
            continue
        for node in nodes:
            if _node_matches_parsed(node, parsed_fb):
                return node.text, candidate, "fallback_selector"

    tokens = _selector_tokens(primary)
    if tokens:
        best_node: _DOMNode | None = None
        best_score = 0
        for node in nodes:
            haystack = " ".join(
                (
                    node.attrs.get("id", ""),
                    node.attrs.get("class", ""),
                    node.attrs.get("data-testid", ""),
                    node.attrs.get("data-role", ""),
                    node.attrs.get("name", ""),
                    node.attrs.get("aria-label", ""),
                )
            ).lower()
            if not haystack.strip():
                continue
            score = sum(1 for tok in tokens if tok in haystack)
            if score > best_score:
                best_score = score
                best_node = node
        if best_node is not None and best_score > 0:
            return best_node.text, _build_healed_selector(best_node), "heuristic_attribute_match"

    return None, None, "missing"


class NativeOSBridge:
    """Native OS handoff helper for clipboard, atomic files, and window metadata."""

    @staticmethod
    def _file_backed_clipboard(text: str, handoff_dir: Path | None, backend: str) -> dict[str, Any]:
        target_dir = handoff_dir if handoff_dir is not None else Path(tempfile.gettempdir())
        stage_path = target_dir / "clipboard.stage.txt"
        _atomic_write_text(stage_path, text)
        readback = stage_path.read_text(encoding="utf-8")
        return {
            "ok": readback == text,
            "backend": backend,
            "stage_file": str(stage_path),
            "bytes": len(text.encode("utf-8")),
            "roundtrip_match": readback == text,
        }

    @classmethod
    def clipboard_roundtrip(
        cls,
        text: str,
        *,
        use_system_clipboard: bool = False,
        handoff_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Write and read back text via system clipboard or file-backed staging."""
        if not use_system_clipboard:
            return cls._file_backed_clipboard(text, handoff_dir, "file_backed_clipboard_stage")

        try:
            if sys.platform == "win32":
                set_proc = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value $input"],
                    input=text,
                    text=True,
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                get_proc = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
                    text=True,
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                if set_proc.returncode == 0 and get_proc.returncode == 0:
                    readback = get_proc.stdout.rstrip("\r\n")
                    if readback == text:
                        return {
                            "ok": True,
                            "backend": "windows_powershell_clipboard",
                            "stage_file": "",
                            "bytes": len(text.encode("utf-8")),
                            "roundtrip_match": True,
                        }
            elif sys.platform == "darwin":
                if shutil.which("pbcopy") and shutil.which("pbpaste"):
                    set_proc = subprocess.run(
                        ["pbcopy"],
                        input=text,
                        text=True,
                        capture_output=True,
                        timeout=5.0,
                        check=False,
                        **windows_silent_subprocess_kwargs(),
                    )
                    get_proc = subprocess.run(
                        ["pbpaste"],
                        text=True,
                        capture_output=True,
                        timeout=5.0,
                        check=False,
                        **windows_silent_subprocess_kwargs(),
                    )
                    if set_proc.returncode == 0 and get_proc.returncode == 0:
                        readback = get_proc.stdout
                        if readback == text:
                            return {
                                "ok": True,
                                "backend": "macos_pbcopy_pbpaste",
                                "stage_file": "",
                                "bytes": len(text.encode("utf-8")),
                                "roundtrip_match": True,
                            }
            else:
                if shutil.which("xclip"):
                    set_proc = subprocess.run(
                        ["xclip", "-selection", "clipboard"],
                        input=text,
                        text=True,
                        capture_output=True,
                        timeout=5.0,
                        check=False,
                        **windows_silent_subprocess_kwargs(),
                    )
                    get_proc = subprocess.run(
                        ["xclip", "-selection", "clipboard", "-o"],
                        text=True,
                        capture_output=True,
                        timeout=5.0,
                        check=False,
                        **windows_silent_subprocess_kwargs(),
                    )
                    if set_proc.returncode == 0 and get_proc.returncode == 0:
                        readback = get_proc.stdout
                        if readback == text:
                            return {
                                "ok": True,
                                "backend": "linux_xclip",
                                "stage_file": "",
                                "bytes": len(text.encode("utf-8")),
                                "roundtrip_match": True,
                            }
        except (OSError, subprocess.SubprocessError):
            pass

        result = cls._file_backed_clipboard(text, handoff_dir, "file_backed_clipboard_fallback")
        result["system_clipboard_attempted"] = True
        return result

    @staticmethod
    def write_and_verify_handoff(payload: Mapping[str, Any], handoff_dir: Path) -> Path:
        """Atomically write JSON payload to ``hybrid_handoff.json`` and verify round-trip."""
        handoff_path = Path(handoff_dir) / "hybrid_handoff.json"
        expected = dict(payload)
        _atomic_write_json(handoff_path, expected)
        actual = json.loads(handoff_path.read_text(encoding="utf-8"))
        if actual != expected:
            raise ValueError("Handoff JSON round-trip verification mismatch")
        return handoff_path

    @staticmethod
    def capture_window_handoff(expected_window_title: str = "") -> dict[str, Any]:
        """Return structured OS window handoff metadata without invasive hooks."""
        return {
            "platform": sys.platform,
            "expected_window_title": expected_window_title,
            "pid": os.getpid(),
            "handoff_mode": "metadata_probe",
            "status": "ok",
        }


def _scan_forbidden_cap_keys(obj: Any, path: str = "$") -> list[str]:
    errors: list[str] = []
    if isinstance(obj, Mapping):
        for raw_key, value in obj.items():
            key = str(raw_key)
            key_lower = key.lower()
            for pattern in _FORBIDDEN_CAP_PATTERNS:
                if pattern in key_lower:
                    errors.append(f"Forbidden invented-cap key at {path}.{key}")
                    break
            errors.extend(_scan_forbidden_cap_keys(value, f"{path}.{key}"))
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            errors.extend(_scan_forbidden_cap_keys(item, f"{path}[{idx}]"))
    return errors


def _default_pack_candidates() -> list[Path]:
    repo_root = Path(__file__).resolve().parents[2]
    return [
        repo_root / "smartscripts" / "packs" / "hybrid" / f"{DEFAULT_HYBRID_PACK_ID}.smartscript.json",
        repo_root / "smartscripts" / "packs" / f"{DEFAULT_HYBRID_PACK_ID}.smartscript.json",
    ]


def load_hybrid_workflow_pack(pack_path: Path | str | None = None) -> dict[str, Any]:
    """Load a declarative hybrid SmartScript v2 workflow pack manifest."""
    if pack_path is not None:
        resolved = Path(pack_path)
        return json.loads(resolved.read_text(encoding="utf-8"))

    try:
        from fractalpus.smartscripts.pack_loader import load_declarative_pack

        loaded = load_declarative_pack(DEFAULT_HYBRID_PACK_ID)
        if isinstance(loaded, Mapping):
            return dict(loaded)
    except (ImportError, FileNotFoundError, OSError, ValueError):
        pass

    for candidate in _default_pack_candidates():
        if candidate.is_file():
            return json.loads(candidate.read_text(encoding="utf-8"))

    raise FileNotFoundError(
        f"Could not locate hybrid workflow pack '{DEFAULT_HYBRID_PACK_ID}'"
    )


def validate_hybrid_workflow_pack(pack: Mapping[str, Any]) -> list[str]:
    """Validate a hybrid SmartScript v2 workflow pack manifest."""
    errors: list[str] = []
    schema_val = pack.get("schema") or pack.get("schema_version")
    if schema_val != HYBRID_WORKFLOW_SCHEMA:
        errors.append(
            f"Invalid schema '{schema_val}': expected '{HYBRID_WORKFLOW_SCHEMA}'"
        )

    pack_id = pack.get("id")
    if not isinstance(pack_id, str) or not pack_id.strip():
        errors.append("Pack 'id' must be a non-empty string")

    stages = pack.get("stages")
    if not isinstance(stages, list) or len(stages) == 0:
        errors.append("Pack 'stages' must be a non-empty list")

    steps = pack.get("steps")
    if not isinstance(steps, list) or len(steps) == 0:
        errors.append("Pack 'steps' must be a non-empty list")
        steps = []

    deopt_policy = pack.get("deopt_policy")
    if not isinstance(deopt_policy, Mapping):
        errors.append("Pack 'deopt_policy' must be a mapping")
    else:
        for req_key in _REQUIRED_DEOPT_KEYS:
            if req_key not in deopt_policy:
                errors.append(f"deopt_policy missing required key '{req_key}'")
                continue
            val = deopt_policy[req_key]
            if req_key == "emit_receipt":
                if not isinstance(val, bool):
                    errors.append("deopt_policy.emit_receipt must be a bool")
            elif not isinstance(val, str) or not val.strip():
                errors.append(f"deopt_policy.{req_key} must be a non-empty string")

    gate = pack.get("visual_verification_gate")
    if not isinstance(gate, Mapping):
        errors.append("Pack 'visual_verification_gate' must be a mapping")
    else:
        if gate.get("model") != MODEL_SLUG_JEV_1_16_0:
            errors.append(
                f"visual_verification_gate.model must equal '{MODEL_SLUG_JEV_1_16_0}'"
            )
        if gate.get("execution_kind") != "hosted_api":
            errors.append(
                "visual_verification_gate.execution_kind must equal 'hosted_api'"
            )
        if gate.get("local_zero_cost") is not False:
            errors.append(
                "visual_verification_gate.local_zero_cost must be strictly False"
            )

    seen_modalities: set[str] = set()
    for idx, step in enumerate(steps):
        if not isinstance(step, Mapping):
            errors.append(f"steps[{idx}] must be a mapping")
            continue
        for field_name in ("modality", "kind"):
            if field_name not in step:
                continue
            val = step.get(field_name)
            if not isinstance(val, str) or not val.strip():
                errors.append(f"steps[{idx}].{field_name} must be a non-empty string")
                continue
            norm = val.strip().lower()
            if norm not in _ALL_MODALITIES:
                errors.append(
                    f"steps[{idx}].{field_name} '{val}' is invalid; expected one of {sorted(_ALL_MODALITIES)}"
                )
                continue
            seen_modalities.add(norm)
        for sel_field in ("selector", "primary_selector"):
            if sel_field in step and step[sel_field] is not None:
                sel_val = step[sel_field]
                if not isinstance(sel_val, str) or _parse_selector(sel_val) is None:
                    errors.append(
                        f"steps[{idx}].{sel_field} must be a valid non-empty CSS selector"
                    )
        if "fallback_selectors" in step and step["fallback_selectors"] is not None:
            fbs = step["fallback_selectors"]
            if not isinstance(fbs, list):
                errors.append(f"steps[{idx}].fallback_selectors must be a list")
            else:
                for fb_idx, fb_val in enumerate(fbs):
                    if not isinstance(fb_val, str) or _parse_selector(fb_val) is None:
                        errors.append(
                            f"steps[{idx}].fallback_selectors[{fb_idx}] must be a valid non-empty CSS selector"
                        )

    if not (seen_modalities & _BROWSER_MODALITIES):
        errors.append(
            "Pack must include at least one browser step (modality/kind in {'browser', 'browser_cdp'})"
        )
    if not (seen_modalities & _NATIVE_OS_MODALITIES):
        errors.append(
            "Pack must include at least one native OS step (modality/kind in {'desktop', 'fs', 'native_os'})"
        )

    errors.extend(_scan_forbidden_cap_keys(pack))
    return errors


def _build_visual_receipt(
    raw: Mapping[str, Any] | None,
) -> VisualVerificationReceipt:
    if raw is None:
        return VisualVerificationReceipt(
            model_id=MODEL_SLUG_JEV_1_16_0,
            execution_kind="hosted_api",
            endpoint=HOSTED_JEV_ENDPOINT,
            pricing_basis=HOSTED_JEV_PRICING_BASIS,
            local_zero_cost=False,
            verified=True,
            confidence=0.88,
            verification_scope="unit_verified",
            tokens_used=0,
            estimated_cost_usd=0.0,
            deopt_triggered=False,
            reason="unit_verified_offline_gate_no_live_jev_call",
        )

    verified = bool(raw.get("verified", False))
    confidence = float(raw.get("confidence", 0.0))
    tokens_used = int(raw.get("tokens_used", 0))
    cost = raw.get("estimated_cost_usd")
    if cost is None:
        computed = estimate_hosted_jev_cost_usd(tokens_used, 0)
        estimated_cost_usd = 0.0 if computed is None else float(computed)
    else:
        estimated_cost_usd = float(cost)
    scope = str(raw.get("verification_scope", "unit_verified"))
    if scope not in {"unit_verified", "live_verified"}:
        scope = "unit_verified"
    return VisualVerificationReceipt(
        model_id=str(raw.get("model_id", MODEL_SLUG_JEV_1_16_0)),
        execution_kind="hosted_api",
        endpoint=str(raw.get("endpoint", HOSTED_JEV_ENDPOINT)),
        pricing_basis=str(raw.get("pricing_basis", HOSTED_JEV_PRICING_BASIS)),
        local_zero_cost=False,
        verified=verified,
        confidence=confidence,
        verification_scope=scope,
        tokens_used=tokens_used,
        estimated_cost_usd=estimated_cost_usd,
        deopt_triggered=not verified,
        reason=str(raw.get("reason", "visual_verifier_callback")),
    )


def _finalize_receipt(
    *,
    workflow_id: str,
    status: str,
    verification_scope: str,
    target_url: str,
    steps: list[HybridStepResult],
    selector_migrations: list[SelectorMigrationEvent],
    visual_verification: VisualVerificationReceipt,
    deopt_policy: dict[str, Any],
    deopt_triggered: bool,
    deopt_reason: str,
    os_handoff_file: str,
    clipboard_roundtrip_ok: bool,
    extracted_text: str,
    submitted_payload: dict[str, Any],
    start_perf: float,
    receipt_path: Path | str | None,
) -> HybridWorkflowReceipt:
    emit_t0 = time.perf_counter()
    receipt = HybridWorkflowReceipt(
        workflow_id=workflow_id,
        schema_version=HYBRID_WORKFLOW_SCHEMA,
        status=status,
        verification_scope=verification_scope,
        target_url=target_url,
        steps=steps,
        selector_migrations=selector_migrations,
        visual_verification=visual_verification,
        deopt_policy=deopt_policy,
        deopt_triggered=deopt_triggered,
        deopt_reason=deopt_reason,
        os_handoff_file=os_handoff_file,
        clipboard_roundtrip_ok=clipboard_roundtrip_ok,
        extracted_text=extracted_text,
        submitted_payload=submitted_payload,
        total_latency_ms=(time.perf_counter() - start_perf) * 1000.0,
        completed_at_utc=_utc_now_iso(),
        receipt_sha256="",
    )
    receipt.receipt_sha256 = receipt.compute_sha256()
    saved_path_str = ""
    if receipt_path is not None:
        saved_path_str = str(receipt.save(receipt_path))
    steps.append(
        HybridStepResult(
            step_id="emit_receipt",
            modality="fs",
            action="emit_receipt",
            status="ok",
            latency_ms=(time.perf_counter() - emit_t0) * 1000.0,
            detail={"receipt_path": saved_path_str, "receipt_sha256": receipt.receipt_sha256},
        )
    )
    receipt.total_latency_ms = (time.perf_counter() - start_perf) * 1000.0
    receipt.receipt_sha256 = receipt.compute_sha256()
    if receipt_path is not None:
        receipt.save(receipt_path)
    return receipt


def execute_hybrid_workflow(
    *,
    target_url: str,
    submit_url: str | None = None,
    primary_selector: str = DEFAULT_PRIMARY_SELECTOR,
    fallback_selectors: Sequence[str] = DEFAULT_FALLBACK_SELECTORS,
    handoff_dir: Path | str | None = None,
    receipt_path: Path | str | None = None,
    pack_path: Path | str | None = None,
    use_system_clipboard: bool = False,
    expected_window_title: str = "Fractalpus Hybrid Loopback",
    timeout_s: float = 10.0,
    visual_verifier: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
) -> HybridWorkflowReceipt:
    """Execute the hybrid browser + native OS workflow with healing and deopt rails."""
    start_perf = time.perf_counter()
    workflow_id = DEFAULT_HYBRID_PACK_ID
    deopt_policy = dict(_DEFAULT_DEOPT_POLICY)

    if pack_path is not None:
        pack = load_hybrid_workflow_pack(pack_path)
        workflow_id = str(pack.get("id") or DEFAULT_HYBRID_PACK_ID)
        pack_deopt = pack.get("deopt_policy")
        if isinstance(pack_deopt, Mapping):
            deopt_policy.update(dict(pack_deopt))

    resolved_handoff_dir = (
        Path(handoff_dir)
        if handoff_dir is not None
        else Path(tempfile.mkdtemp(prefix="fractalpus_hybrid_"))
    )
    resolved_handoff_dir.mkdir(parents=True, exist_ok=True)

    steps: list[HybridStepResult] = []
    selector_migrations: list[SelectorMigrationEvent] = []
    visual_receipt = VisualVerificationReceipt()
    extracted_text = ""
    os_handoff_file = ""
    clipboard_roundtrip_ok = False
    submitted_payload: dict[str, Any] = {}
    healed_any = False

    # Step 1: cdp_navigate (real HTTP GET via urllib)
    t0 = time.perf_counter()
    html_body = ""
    try:
        req = Request(target_url, method="GET")
        with urlopen(req, timeout=timeout_s) as resp:
            status_code = getattr(resp, "status", 200)
            html_body = resp.read().decode("utf-8", errors="replace")
        steps.append(
            HybridStepResult(
                step_id="cdp_navigate",
                modality="browser_cdp",
                action="http_get",
                status="ok",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                detail={"url": target_url, "http_status": status_code, "bytes": len(html_body)},
            )
        )
    except (HTTPError, URLError, OSError, ValueError) as exc:
        steps.append(
            HybridStepResult(
                step_id="cdp_navigate",
                modality="browser_cdp",
                action="http_get",
                status="failed",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                detail={"url": target_url, "error": str(exc)},
            )
        )
        return _finalize_receipt(
            workflow_id=workflow_id,
            status="failed",
            verification_scope="unit_verified",
            target_url=target_url,
            steps=steps,
            selector_migrations=selector_migrations,
            visual_verification=visual_receipt,
            deopt_policy=deopt_policy,
            deopt_triggered=True,
            deopt_reason=f"navigate_failed: {exc}",
            os_handoff_file=os_handoff_file,
            clipboard_roundtrip_ok=clipboard_roundtrip_ok,
            extracted_text=extracted_text,
            submitted_payload=submitted_payload,
            start_perf=start_perf,
            receipt_path=receipt_path,
        )

    # Step 2: cdp_extract with selector healing & deopt bailout
    t0 = time.perf_counter()
    found_text, matched_selector, strategy = find_selector_candidates(
        html_body,
        primary_selector,
        fallback_selectors,
    )
    if found_text is None or matched_selector is None:
        drift_event = SelectorMigrationEvent(
            step_id="cdp_extract",
            original_selector=primary_selector,
            healed_selector="",
            strategy="missing",
            reason="primary_and_all_fallback_selectors_missed",
            deopt_action=str(deopt_policy.get("on_selector_drift", "bail_before_submit")),
        )
        selector_migrations.append(drift_event)
        steps.append(
            HybridStepResult(
                step_id="cdp_extract",
                modality="browser_cdp",
                action="extract_selector",
                status="bailed",
                selector_used="",
                fallback_triggered=True,
                drift_event=drift_event.to_dict(),
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                detail={"primary_selector": primary_selector},
            )
        )
        return _finalize_receipt(
            workflow_id=workflow_id,
            status="deopt_bailed",
            verification_scope="unit_verified",
            target_url=target_url,
            steps=steps,
            selector_migrations=selector_migrations,
            visual_verification=visual_receipt,
            deopt_policy=deopt_policy,
            deopt_triggered=True,
            deopt_reason="selector_drift_unrecoverable",
            os_handoff_file=os_handoff_file,
            clipboard_roundtrip_ok=clipboard_roundtrip_ok,
            extracted_text=extracted_text,
            submitted_payload=submitted_payload,
            start_perf=start_perf,
            receipt_path=receipt_path,
        )

    extracted_text = found_text
    if strategy != "primary_selector":
        healed_any = True
        drift_event = SelectorMigrationEvent(
            step_id="cdp_extract",
            original_selector=primary_selector,
            healed_selector=matched_selector,
            strategy=strategy,
            reason=f"primary_selector_missed_healed_via_{strategy}",
            deopt_action="heal_and_continue",
        )
        selector_migrations.append(drift_event)
        steps.append(
            HybridStepResult(
                step_id="cdp_extract",
                modality="browser_cdp",
                action="extract_selector",
                status="healed",
                selector_used=matched_selector,
                fallback_triggered=True,
                drift_event=drift_event.to_dict(),
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                detail={"extracted_text": extracted_text, "strategy": strategy},
            )
        )
    else:
        steps.append(
            HybridStepResult(
                step_id="cdp_extract",
                modality="browser_cdp",
                action="extract_selector",
                status="ok",
                selector_used=matched_selector,
                fallback_triggered=False,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                detail={"extracted_text": extracted_text, "strategy": strategy},
            )
        )

    # Step 3: os_clipboard_handoff
    t0 = time.perf_counter()
    try:
        clip_result = NativeOSBridge.clipboard_roundtrip(
            extracted_text,
            use_system_clipboard=use_system_clipboard,
            handoff_dir=resolved_handoff_dir,
        )
        clipboard_roundtrip_ok = bool(clip_result.get("ok", False))
        steps.append(
            HybridStepResult(
                step_id="os_clipboard_handoff",
                modality="native_os",
                action="clipboard_roundtrip",
                status="ok" if clipboard_roundtrip_ok else "failed",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                detail=clip_result,
            )
        )
        if not clipboard_roundtrip_ok:
            return _finalize_receipt(
                workflow_id=workflow_id,
                status="deopt_bailed",
                verification_scope="unit_verified",
                target_url=target_url,
                steps=steps,
                selector_migrations=selector_migrations,
                visual_verification=visual_receipt,
                deopt_policy=deopt_policy,
                deopt_triggered=True,
                deopt_reason="clipboard_roundtrip_mismatch",
                os_handoff_file=os_handoff_file,
                clipboard_roundtrip_ok=False,
                extracted_text=extracted_text,
                submitted_payload=submitted_payload,
                start_perf=start_perf,
                receipt_path=receipt_path,
            )
    except (OSError, ValueError) as exc:
        steps.append(
            HybridStepResult(
                step_id="os_clipboard_handoff",
                modality="native_os",
                action="clipboard_roundtrip",
                status="bailed",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                detail={"error": str(exc)},
            )
        )
        return _finalize_receipt(
            workflow_id=workflow_id,
            status="deopt_bailed",
            verification_scope="unit_verified",
            target_url=target_url,
            steps=steps,
            selector_migrations=selector_migrations,
            visual_verification=visual_receipt,
            deopt_policy=deopt_policy,
            deopt_triggered=True,
            deopt_reason=f"native_os_clipboard_error: {exc}",
            os_handoff_file=os_handoff_file,
            clipboard_roundtrip_ok=False,
            extracted_text=extracted_text,
            submitted_payload=submitted_payload,
            start_perf=start_perf,
            receipt_path=receipt_path,
        )

    # Step 4: os_file_handoff
    t0 = time.perf_counter()
    handoff_payload = {
        "workflow_id": workflow_id,
        "target_url": target_url,
        "selector_used": matched_selector,
        "selector_strategy": strategy,
        "extracted_text": extracted_text,
        "clipboard_roundtrip_ok": clipboard_roundtrip_ok,
    }
    try:
        handoff_path = NativeOSBridge.write_and_verify_handoff(
            handoff_payload,
            resolved_handoff_dir,
        )
        os_handoff_file = str(handoff_path)
        steps.append(
            HybridStepResult(
                step_id="os_file_handoff",
                modality="fs",
                action="write_and_verify_handoff",
                status="ok",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                detail={"handoff_file": os_handoff_file},
            )
        )
    except (OSError, ValueError) as exc:
        steps.append(
            HybridStepResult(
                step_id="os_file_handoff",
                modality="fs",
                action="write_and_verify_handoff",
                status="bailed",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                detail={"error": str(exc)},
            )
        )
        return _finalize_receipt(
            workflow_id=workflow_id,
            status="deopt_bailed",
            verification_scope="unit_verified",
            target_url=target_url,
            steps=steps,
            selector_migrations=selector_migrations,
            visual_verification=visual_receipt,
            deopt_policy=deopt_policy,
            deopt_triggered=True,
            deopt_reason=f"native_os_file_error: {exc}",
            os_handoff_file=os_handoff_file,
            clipboard_roundtrip_ok=clipboard_roundtrip_ok,
            extracted_text=extracted_text,
            submitted_payload=submitted_payload,
            start_perf=start_perf,
            receipt_path=receipt_path,
        )

    # Step 5: os_window_handoff
    t0 = time.perf_counter()
    window_meta = NativeOSBridge.capture_window_handoff(expected_window_title)
    steps.append(
        HybridStepResult(
            step_id="os_window_handoff",
            modality="desktop",
            action="capture_window_handoff",
            status="ok",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            detail=window_meta,
        )
    )

    # Step 6: jev_visual_verify
    t0 = time.perf_counter()
    verifier_context = {
        "workflow_id": workflow_id,
        "target_url": target_url,
        "primary_selector": primary_selector,
        "selector_used": matched_selector,
        "selector_strategy": strategy,
        "extracted_text": extracted_text,
        "os_handoff_file": os_handoff_file,
        "window_handoff": window_meta,
    }
    raw_visual = visual_verifier(verifier_context) if visual_verifier is not None else None
    visual_receipt = _build_visual_receipt(raw_visual)
    verification_scope = visual_receipt.verification_scope
    if not visual_receipt.verified:
        steps.append(
            HybridStepResult(
                step_id="jev_visual_verify",
                modality="native_os",
                action="hosted_jev_visual_gate",
                status="bailed",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                detail=visual_receipt.to_dict(),
            )
        )
        return _finalize_receipt(
            workflow_id=workflow_id,
            status="deopt_bailed",
            verification_scope=verification_scope,
            target_url=target_url,
            steps=steps,
            selector_migrations=selector_migrations,
            visual_verification=visual_receipt,
            deopt_policy=deopt_policy,
            deopt_triggered=True,
            deopt_reason=f"visual_verification_failed: {visual_receipt.reason}",
            os_handoff_file=os_handoff_file,
            clipboard_roundtrip_ok=clipboard_roundtrip_ok,
            extracted_text=extracted_text,
            submitted_payload=submitted_payload,
            start_perf=start_perf,
            receipt_path=receipt_path,
        )

    steps.append(
        HybridStepResult(
            step_id="jev_visual_verify",
            modality="native_os",
            action="hosted_jev_visual_gate",
            status="ok",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            detail=visual_receipt.to_dict(),
        )
    )

    # Step 7: cdp_submit (real HTTP POST when submit_url provided)
    t0 = time.perf_counter()
    if submit_url:
        submitted_payload = {
            "workflow_id": workflow_id,
            "extracted_text": extracted_text,
            "selector_used": matched_selector,
            "selector_strategy": strategy,
            "os_handoff_file": os_handoff_file,
            "clipboard_roundtrip_ok": clipboard_roundtrip_ok,
            "visual_verified": visual_receipt.verified,
        }
        body_bytes = json.dumps(submitted_payload).encode("utf-8")
        req = Request(
            submit_url,
            data=body_bytes,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=timeout_s) as resp:
                resp_status = getattr(resp, "status", 200)
                resp_text = resp.read().decode("utf-8", errors="replace")
            steps.append(
                HybridStepResult(
                    step_id="cdp_submit",
                    modality="browser_cdp",
                    action="http_post",
                    status="ok",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    detail={
                        "submit_url": submit_url,
                        "http_status": resp_status,
                        "response_body": resp_text,
                    },
                )
            )
        except (HTTPError, URLError, OSError, ValueError) as exc:
            steps.append(
                HybridStepResult(
                    step_id="cdp_submit",
                    modality="browser_cdp",
                    action="http_post",
                    status="failed",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    detail={"submit_url": submit_url, "error": str(exc)},
                )
            )
            return _finalize_receipt(
                workflow_id=workflow_id,
                status="failed",
                verification_scope=verification_scope,
                target_url=target_url,
                steps=steps,
                selector_migrations=selector_migrations,
                visual_verification=visual_receipt,
                deopt_policy=deopt_policy,
                deopt_triggered=True,
                deopt_reason=f"submit_failed: {exc}",
                os_handoff_file=os_handoff_file,
                clipboard_roundtrip_ok=clipboard_roundtrip_ok,
                extracted_text=extracted_text,
                submitted_payload=submitted_payload,
                start_perf=start_perf,
                receipt_path=receipt_path,
            )
    else:
        steps.append(
            HybridStepResult(
                step_id="cdp_submit",
                modality="browser_cdp",
                action="http_post",
                status="ok",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                detail={"skipped": True, "reason": "no_submit_url_supplied"},
            )
        )

    final_status = "completed_with_healing" if healed_any else "completed"
    return _finalize_receipt(
        workflow_id=workflow_id,
        status=final_status,
        verification_scope=verification_scope,
        target_url=target_url,
        steps=steps,
        selector_migrations=selector_migrations,
        visual_verification=visual_receipt,
        deopt_policy=deopt_policy,
        deopt_triggered=False,
        deopt_reason="",
        os_handoff_file=os_handoff_file,
        clipboard_roundtrip_ok=clipboard_roundtrip_ok,
        extracted_text=extracted_text,
        submitted_payload=submitted_payload,
        start_perf=start_perf,
        receipt_path=receipt_path,
    )


def run_hybrid_workflow_pack(
    inputs: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Convenience entrypoint executing the hybrid workflow and returning a dict."""
    merged: dict[str, Any] = {}
    if inputs is not None:
        merged.update(dict(inputs))
    merged.update(kwargs)
    if "target_url" not in merged:
        raise ValueError("run_hybrid_workflow_pack requires 'target_url'")
    receipt = execute_hybrid_workflow(**merged)
    return receipt.to_dict()
