"""Real v3 Visual-QA Pipeline: Playwright capture, DOM geometry audit, ElementStore indexing, and Jev Vision Pyramid."""

from __future__ import annotations

import errno
import hashlib
import ipaddress
import json
import math
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

from fractalpus.cul.element_store import ElementStore
from fractalpus.cul.errors import BlockedOriginError, KillSwitchError
from fractalpus.cul.jev_vision_pyramid import JevVisualPyramid, VisionSearchBudget
from fractalpus.cul.native_bridge import normalize_origin
from fractalpus.cul.privacy_rail import (
    PrivatePathViolationError,
    validate_private_capture_path as _canonical_validate_private_capture_path,
)
from fractalpus.cul.trace_validator import serialize_trace_v1

__all__ = [
    "run_visual_qa",
    "CaptureContainmentError",
    "DEFAULT_CAPTURE_CODEC",
    "DEFAULT_CAPTURE_QUALITY",
    "DEFAULT_RING_BUFFER_MAX_BYTES",
    "DEFAULT_CAPTURE_TTL_HOURS",
    "CAPTURE_META_SCHEMA_VERSION",
    "resolve_visual_qa_capture_root",
    "validate_private_capture_path",
    "write_capture_metadata",
    "enforce_capture_ring_buffer",
]

DEFAULT_CAPTURE_CODEC = "jpeg"
DEFAULT_CAPTURE_QUALITY = 80
DEFAULT_RING_BUFFER_MAX_BYTES = 500 * 1024 * 1024
DEFAULT_CAPTURE_TTL_HOURS = 24.0
CAPTURE_META_SCHEMA_VERSION = "1.0"
_CAPTURE_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png"})


class CaptureContainmentError(PrivatePathViolationError):
    """Raised when a Visual QA capture path violates private containment rules."""

_VALID_VISION_MODES = frozenset({"dom-only", "jev-pyramid"})
_BLOCKING_SEVERITIES = frozenset({"error", "critical", "high", "blocking"})
_KILL_SWITCH_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "engaged"})
_VIEWPORT_WIDTH = 1280
_VIEWPORT_HEIGHT = 720
_VIEWPORT_HASH = f"{_VIEWPORT_WIDTH}x{_VIEWPORT_HEIGHT}"
_MAX_INDEXED_ELEMENTS = 5000
_MAX_LOOKUP_PROBES = 100
_EXPLICIT_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:([\\/]|$)")
_FALLBACK_TAGS = frozenset(
    {
        "button",
        "a",
        "input",
        "select",
        "textarea",
        "h1",
        "h2",
        "h3",
        "nav",
        "main",
        "form",
        "header",
        "footer",
        "img",
    }
)
_FALLBACK_ROLES = frozenset({"button", "link", "textbox", "navigation", "main"})
_SKIP_TEXT_TAGS = frozenset({"script", "style", "noscript", "template"})

_DOM_AUDIT_JS = r"""() => {
  const viewportW = window.innerWidth;
  const viewportH = window.innerHeight;
  const rootEl = document.documentElement;
  const bodyEl = document.body;
  const rootScrollW = Math.max(
    rootEl ? rootEl.scrollWidth : 0,
    bodyEl ? bodyEl.scrollWidth : 0
  );
  const rootScrollH = Math.max(
    rootEl ? rootEl.scrollHeight : 0,
    bodyEl ? bodyEl.scrollHeight : 0
  );

  const cssEscape = (val) => {
    if (window.CSS && typeof window.CSS.escape === "function") {
      return window.CSS.escape(val);
    }
    return String(val).replace(/[^a-zA-Z0-9_-]/g, "\\$&");
  };

  const buildSelector = (el) => {
    if (!el || el.nodeType !== 1) return "document";
    if (el.id) return "#" + cssEscape(el.id);
    const parts = [];
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && cur !== document.body && cur !== document.documentElement && depth < 4) {
      let part = cur.tagName.toLowerCase();
      if (cur.id) {
        parts.unshift("#" + cssEscape(cur.id));
        break;
      }
      const cls = typeof cur.className === "string"
        ? cur.className.trim().split(/\s+/).filter(Boolean).slice(0, 2)
        : [];
      if (cls.length) {
        part += "." + cls.map(cssEscape).join(".");
      }
      if (cur.parentElement) {
        const siblings = Array.from(cur.parentElement.children).filter(
          (s) => s.tagName === cur.tagName
        );
        if (siblings.length > 1) {
          part += `:nth-of-type(${siblings.indexOf(cur) + 1})`;
        }
      }
      parts.unshift(part);
      cur = cur.parentElement;
      depth += 1;
    }
    return parts.join(" > ") || el.tagName.toLowerCase();
  };

  const describeElement = (el) => {
    if (!el || el.nodeType !== 1) return "document";
    const tag = el.tagName.toLowerCase();
    const idPart = el.id ? "#" + el.id : "";
    const text = (el.innerText || el.textContent || el.getAttribute("aria-label") || el.getAttribute("alt") || "")
      .trim()
      .replace(/\s+/g, " ")
      .slice(0, 40);
    return text ? `<${tag}${idPart}> "${text}"` : `<${tag}${idPart}>`;
  };

  const hasHiddenAncestor = (el) => {
    let cur = el;
    while (cur && cur.nodeType === 1) {
      if (cur.hasAttribute("hidden")) return true;
      const cs = window.getComputedStyle(cur);
      if (cs.display === "none" || cs.visibility === "hidden") return true;
      cur = cur.parentElement;
    }
    return false;
  };

  const isBackgroundOpaque = (bg) => {
    if (!bg) return false;
    const norm = bg.trim().toLowerCase();
    if (!norm || norm === "transparent") return false;
    const rgbaMatch = norm.match(/^rgba\(\s*[\d.]+\s*,\s*[\d.]+\s*,\s*[\d.]+\s*,\s*([\d.]+)\s*\)$/);
    if (rgbaMatch) {
      return parseFloat(rgbaMatch[1]) > 0.05;
    }
    return true;
  };

  const isVisuallyOpaqueOccluder = (hit, target) => {
    let cur = hit;
    while (cur && cur.nodeType === 1 && cur !== document.body && cur !== document.documentElement && !cur.contains(target)) {
      const cs = window.getComputedStyle(cur);
      const opacity = parseFloat(cs.opacity || "1");
      if (cs.display === "none" || cs.visibility === "hidden" || opacity <= 0.05) {
        return null;
      }
      const hasBg = isBackgroundOpaque(cs.backgroundColor) || (cs.backgroundImage && cs.backgroundImage !== "none");
      if (hasBg || cs.pointerEvents !== "none") {
        return { el: cur, zIndex: cs.zIndex || "auto" };
      }
      cur = cur.parentElement;
    }
    return null;
  };

  const defects = [];
  const allBodyEls = Array.from(document.querySelectorAll("body *"));

  // 1. Horizontal overflow
  if (rootScrollW > viewportW + 1) {
    const overflowing = [];
    for (const el of allBodyEls) {
      if (hasHiddenAncestor(el)) continue;
      const rect = el.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0 && (rect.right > viewportW + 1 || rect.left < -1)) {
        overflowing.push({ el, rect });
      }
    }
    const overflowSet = new Set(overflowing.map((o) => o.el));
    const leafOverflowing = overflowing.filter((o) => {
      for (const child of Array.from(o.el.querySelectorAll("*"))) {
        if (overflowSet.has(child)) return false;
      }
      return true;
    });
    const chosen = (leafOverflowing.length ? leafOverflowing : overflowing).slice(0, 15);
    if (chosen.length === 0) {
      defects.push({
        kind: "horizontal_overflow",
        severity: "error",
        selector: "document",
        element: "document",
        detail: `Document scrollWidth (${rootScrollW}px) exceeds viewport innerWidth (${viewportW}px) by ${Math.round(rootScrollW - viewportW)}px`,
        source: "dom_geometry",
      });
    } else {
      for (const item of chosen) {
        const rightDelta = item.rect.right - viewportW;
        const leftDelta = -item.rect.left;
        const delta = Math.max(rightDelta, leftDelta);
        defects.push({
          kind: "horizontal_overflow",
          severity: "error",
          selector: buildSelector(item.el),
          element: describeElement(item.el),
          detail: `Element overflows horizontal viewport (${viewportW}px, scrollWidth=${rootScrollW}px) by ${Math.round(delta)}px (left=${Math.round(item.rect.left)}, right=${Math.round(item.rect.right)})`,
          source: "dom_geometry",
        });
      }
    }
  }

  // 2. Interactive element occlusion & 4. zero-size controls
  const interactiveSelector = 'button, a[href], input:not([type="hidden"]), select, textarea, [role="button"], [tabindex]:not([tabindex="-1"])';
  const interactiveEls = Array.from(document.querySelectorAll(interactiveSelector));

  for (const el of interactiveEls) {
    if (hasHiddenAncestor(el)) continue;
    const cs = window.getComputedStyle(el);
    const opacity = parseFloat(cs.opacity || "1");
    if (cs.display === "none" || cs.visibility === "hidden" || opacity <= 0) continue;
    const rect = el.getBoundingClientRect();

    // 4. zero_size_control
    if (rect.width === 0 || rect.height === 0) {
      defects.push({
        kind: "zero_size_control",
        severity: "error",
        selector: buildSelector(el),
        element: describeElement(el),
        detail: `Visible interactive control has zero rendered dimension (${Math.round(rect.width)}x${Math.round(rect.height)}px)`,
        source: "dom_geometry",
      });
      continue;
    }

    // 2. element_occlusion
    if (rect.width <= 1 || rect.height <= 1) continue;
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    if (cx < 0 || cx > viewportW || cy < 0 || cy > viewportH) continue;

    const samplePoints = [
      [cx, cy, true],
      [rect.left + rect.width * 0.25, rect.top + rect.height * 0.25, false],
      [rect.left + rect.width * 0.75, rect.top + rect.height * 0.25, false],
      [rect.left + rect.width * 0.25, rect.top + rect.height * 0.75, false],
      [rect.left + rect.width * 0.75, rect.top + rect.height * 0.75, false],
    ];

    let occludedCount = 0;
    let firstOccluder = null;
    let centerOccluded = false;
    let validPoints = 0;

    for (const [px, py, isCenter] of samplePoints) {
      if (px < 0 || px > viewportW || py < 0 || py > viewportH) continue;
      validPoints += 1;
      const hits = document.elementsFromPoint ? document.elementsFromPoint(px, py) : [];
      const topEl = hits.length > 0 ? hits[0] : null;
      if (topEl && topEl !== el && !el.contains(topEl) && !topEl.contains(el)) {
        const occluder = isVisuallyOpaqueOccluder(topEl, el);
        if (occluder) {
          occludedCount += 1;
          if (isCenter) centerOccluded = true;
          if (!firstOccluder) firstOccluder = occluder;
        }
      }
    }

    if (firstOccluder) {
      const occDesc = describeElement(firstOccluder.el);
      const occSel = buildSelector(firstOccluder.el);
      defects.push({
        kind: "element_occlusion",
        severity: "error",
        selector: buildSelector(el),
        element: describeElement(el),
        detail: `Occluded by ${occDesc} (${occSel}, z-index=${firstOccluder.zIndex}) at ${occludedCount}/${validPoints} sample points (center=${centerOccluded})`,
        source: "dom_geometry",
      });
    }
  }

  // 3. Broken images
  const imgEls = Array.from(document.querySelectorAll("img"));
  for (const img of imgEls) {
    if (hasHiddenAncestor(img)) continue;
    const cs = window.getComputedStyle(img);
    if (cs.display === "none" || cs.visibility === "hidden") continue;
    if (!img.complete || img.naturalWidth === 0) {
      const src = img.getAttribute("src") || "";
      defects.push({
        kind: "broken_image",
        severity: "error",
        selector: buildSelector(img),
        element: describeElement(img),
        detail: `Image failed to load (src="${src}", complete=${img.complete}, naturalWidth=${img.naturalWidth})`,
        source: "dom_geometry",
      });
    }
  }

  // 5. Clipped text
  const skipTextTags = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE", "INPUT", "TEXTAREA", "SELECT", "OPTION"]);
  for (const el of allBodyEls) {
    if (skipTextTags.has(el.tagName)) continue;
    if (hasHiddenAncestor(el)) continue;
    const hasDirectText = Array.from(el.childNodes).some(
      (n) => n.nodeType === 3 && n.textContent && n.textContent.trim().length > 0
    );
    if (!hasDirectText) continue;
    const cs = window.getComputedStyle(el);
    const opacity = parseFloat(cs.opacity || "1");
    if (cs.display === "none" || cs.visibility === "hidden" || opacity <= 0) continue;
    if (cs.textOverflow === "ellipsis") continue;
    const ov = cs.overflow;
    const ovX = cs.overflowX || ov;
    const ovY = cs.overflowY || ov;
    const clipsX = ovX === "hidden" || ovX === "clip" || ov === "hidden" || ov === "clip";
    const clipsY = ovY === "hidden" || ovY === "clip" || ov === "hidden" || ov === "clip";
    if (!clipsX && !clipsY) continue;
    if (el.clientWidth <= 0 || el.clientHeight <= 0) continue;
    const clipDeltaX = clipsX ? el.scrollWidth - el.clientWidth : 0;
    const clipDeltaY = clipsY ? el.scrollHeight - el.clientHeight : 0;
    if (clipDeltaX > 2 || clipDeltaY > 2) {
      const maxClip = Math.max(clipDeltaX, clipDeltaY);
      const severity = maxClip > 10 ? "error" : "warning";
      defects.push({
        kind: "clipped_text",
        severity,
        selector: buildSelector(el),
        element: describeElement(el),
        detail: `Text clipped with overflow (${ovX}/${ovY}): scroll=${el.scrollWidth}x${el.scrollHeight}, client=${el.clientWidth}x${el.clientHeight}, overflow_px=${Math.round(clipDeltaX)}x${Math.round(clipDeltaY)}`,
        source: "dom_geometry",
      });
    }
  }

  // Element extraction for ElementStore BM25F indexing
  const extractSelector = 'button, a[href], input:not([type="hidden"]), select, textarea, [role="button"], [role="link"], [role="textbox"], [role="navigation"], [role="main"], h1, h2, h3, nav, main, form, header, footer, img';
  const candidateEls = Array.from(document.querySelectorAll(extractSelector)).slice(0, 250);
  const elements = [];
  for (let idx = 0; idx < candidateEls.length; idx += 1) {
    const el = candidateEls[idx];
    const tag = el.tagName.toLowerCase();
    const roleTag = (el.getAttribute("role") || tag).toLowerCase();
    const rect = el.getBoundingClientRect();
    const attrParts = [];
    for (const attrName of ["id", "name", "type", "aria-label", "data-testid", "placeholder", "alt", "href", "src", "title"]) {
      const val = el.getAttribute(attrName);
      if (val) attrParts.push(`${attrName}=${val.slice(0, 80)}`);
    }
    const visibleText = (el.innerText || el.textContent || el.getAttribute("aria-label") || el.getAttribute("alt") || el.getAttribute("placeholder") || "")
      .trim()
      .replace(/\s+/g, " ")
      .slice(0, 200);
    const idSlug = (el.id || el.getAttribute("data-testid") || el.getAttribute("name") || "")
      .toLowerCase()
      .replace(/[^a-z0-9_-]+/g, "_")
      .replace(/^_+|_+$/g, "")
      .slice(0, 32);
    const elementKey = idSlug ? `${roleTag}_${idx}_${idSlug}` : `${roleTag}_${idx}`;
    elements.push({
      element_key: elementKey,
      role_tag: roleTag,
      attrs: attrParts.join(" "),
      visible_text: visibleText,
      bbox: [Math.round(rect.x), Math.round(rect.y), Math.round(rect.width), Math.round(rect.height)],
      selector: buildSelector(el),
    });
  }

  return {
    viewport: { width: viewportW, height: viewportH },
    document_scroll: { width: rootScrollW, height: rootScrollH },
    defects,
    elements,
  };
}"""


def _normalize_for_compare(path: Path) -> Path:
    return Path(os.path.normcase(str(path)))


def _is_same_or_relative(cand: Path, base: Path) -> bool:
    c = _normalize_for_compare(cand)
    b = _normalize_for_compare(base)
    try:
        c.relative_to(b)
        return True
    except ValueError:
        return False


def _find_package_repo_root() -> Path | None:
    cur = Path(__file__).resolve()
    for anc in (cur, *cur.parents):
        if (anc / ".git").exists():
            return anc
    return None


def _parse_iso_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _safe_telemetry_digest(value: Any) -> str:
    """Return an opaque 12-hex SHA-256 digest without raising on surrogate paths."""
    try:
        raw = str(value).encode("utf-8", errors="surrogateescape")
    except Exception:
        raw = repr(value).encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:12]


def _emit_cul_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.cul.visual_qa_runner"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": max(0, int(crash_count)),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"cul:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def validate_private_capture_path(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
) -> Path:
    """Validate that a capture path stays outside git repos and the legacy tempdir."""
    path_digest = _safe_telemetry_digest(path)
    try:
        resolved = _canonical_validate_private_capture_path(path, repo_root=repo_root)
    except PrivatePathViolationError as exc:
        _emit_cul_decision_effect(
            action="validate_private_capture_path",
            consumer_id="fractalpus.cul.visual_qa_runner.run_visual_qa",
            activation_mechanism="private_path_containment_gate",
            before=f"unvalidated:{path_digest}",
            after="rejected:private_path_violation",
            receipt_id=f"vqa_path:{path_digest}",
            effective=False,
            crash_count=0,
            detail={
                "reason_code": "private_path_violation",
                "path_digest": path_digest,
            },
        )
        raise CaptureContainmentError(str(exc)) from exc

    raw_path = Path(path).expanduser()
    logical = Path(os.path.abspath(str(raw_path)))

    legacy_resolved = Path(tempfile.gettempdir()).resolve(strict=False) / "fractalpus_visual_qa"
    legacy_raw = Path(os.path.abspath(tempfile.gettempdir())) / "fractalpus_visual_qa"
    for candidate in (logical, resolved):
        for legacy in (legacy_resolved, legacy_raw):
            if _is_same_or_relative(candidate, legacy):
                _emit_cul_decision_effect(
                    action="validate_private_capture_path",
                    consumer_id="fractalpus.cul.visual_qa_runner.run_visual_qa",
                    activation_mechanism="private_path_containment_gate",
                    before=f"unvalidated:{path_digest}",
                    after="rejected:legacy_tempdir",
                    receipt_id=f"vqa_path:{path_digest}",
                    effective=False,
                    crash_count=0,
                    detail={
                        "reason_code": "legacy_tempdir",
                        "path_digest": path_digest,
                    },
                )
                raise CaptureContainmentError(
                    f"Capture path must not use legacy tempdir ({legacy}): {candidate}"
                )

    resolved_digest = _safe_telemetry_digest(resolved)
    _emit_cul_decision_effect(
        action="validate_private_capture_path",
        consumer_id="fractalpus.cul.visual_qa_runner.run_visual_qa",
        activation_mechanism="private_path_containment_gate",
        before=f"unvalidated:{path_digest}",
        after=f"allowed:{resolved_digest}",
        receipt_id=f"vqa_path:{path_digest}",
        effective=True,
        crash_count=0,
        detail={
            "reason_code": "allowed",
            "path_digest": path_digest,
        },
    )
    return resolved


def resolve_visual_qa_capture_root(*, repo_root: str | Path | None = None) -> Path:
    """Resolve and validate the canonical private Visual QA capture root directory."""
    env_capture_root = os.environ.get("FRACTALPUS_VISUAL_QA_CAPTURE_ROOT", "").strip()
    if env_capture_root:
        return validate_private_capture_path(Path(env_capture_root).expanduser(), repo_root=repo_root)

    env_ops_root = os.environ.get("FRACTALPUS_OPS_ROOT", "").strip()
    if env_ops_root:
        return validate_private_capture_path(
            Path(env_ops_root).expanduser() / "dogfood" / "visual_qa",
            repo_root=repo_root,
        )

    if os.name == "nt" and (Path("D:/Fractalpus-ops").exists() or Path("D:/").exists()):
        return validate_private_capture_path(
            Path("D:/Fractalpus-ops/dogfood/visual_qa"),
            repo_root=repo_root,
        )

    return validate_private_capture_path(
        Path.home() / ".local" / "share" / "fractalpus-ops" / "dogfood" / "visual_qa",
        repo_root=repo_root,
    )


def write_capture_metadata(
    capture_path: str | Path,
    *,
    capture_root: str | Path,
    codec: str = DEFAULT_CAPTURE_CODEC,
    quality: int | None = DEFAULT_CAPTURE_QUALITY,
    max_ring_buffer_bytes: int = DEFAULT_RING_BUFFER_MAX_BYTES,
    ttl_hours: float = DEFAULT_CAPTURE_TTL_HOURS,
    sha256: str | None = None,
    size_bytes: int | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Atomically write `<capture_path>.meta.json` sidecar metadata."""
    cap_path = Path(capture_path)
    norm_codec = codec.strip().lower()
    if norm_codec == "jpg":
        norm_codec = "jpeg"

    if (size_bytes is None or sha256 is None) and cap_path.is_file():
        try:
            data = cap_path.read_bytes()
        except OSError:
            data = None
        if data is not None:
            if size_bytes is None:
                size_bytes = len(data)
            if sha256 is None:
                sha256 = hashlib.sha256(data).hexdigest()

    now_dt = datetime.now(timezone.utc)
    expires_dt = now_dt + timedelta(hours=float(ttl_hours))
    meta_dict: dict[str, Any] = {
        "schema_version": CAPTURE_META_SCHEMA_VERSION,
        "created_utc": now_dt.isoformat(),
        "expires_utc": expires_dt.isoformat(),
        "ttl_hours": float(ttl_hours),
        "codec": norm_codec,
        "quality": int(quality) if (norm_codec == "jpeg" and quality is not None) else None,
        "max_ring_buffer_bytes": int(max_ring_buffer_bytes),
        "size_bytes": int(size_bytes) if size_bytes is not None else 0,
        "sha256": sha256,
        "capture_root": str(capture_root),
    }
    meta_path = Path(str(cap_path) + ".meta.json")
    meta_receipt = (
        f"vqa_meta:{sha256[:12]}"
        if sha256
        else f"vqa_meta:{hashlib.sha256(str(meta_path).encode('utf-8')).hexdigest()[:12]}"
    )
    try:
        _atomic_write_text(
            meta_path,
            json.dumps(meta_dict, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        )
    except Exception as exc:
        _emit_cul_decision_effect(
            action="write_capture_metadata",
            consumer_id="fractalpus.cul.visual_qa_runner.enforce_capture_ring_buffer",
            activation_mechanism="capture_metadata_sidecar_write",
            before=f"meta_missing:{meta_path.name}",
            after=f"write_error:{type(exc).__name__}",
            receipt_id=meta_receipt,
            effective=False,
            detail={"meta_path": str(meta_path), "error": str(exc)},
        )
        raise
    _emit_cul_decision_effect(
        action="write_capture_metadata",
        consumer_id="fractalpus.cul.visual_qa_runner.enforce_capture_ring_buffer",
        activation_mechanism="capture_metadata_sidecar_write",
        before=f"meta_missing:{meta_path.name}",
        after=f"meta_written:{meta_path.name}:{meta_dict['size_bytes']}",
        receipt_id=meta_receipt,
        effective=True,
        detail={"codec": norm_codec, "size_bytes": meta_dict["size_bytes"]},
    )
    return meta_path, meta_dict


def enforce_capture_ring_buffer(
    capture_root: str | Path,
    *,
    max_bytes: int = DEFAULT_RING_BUFFER_MAX_BYTES,
    ttl_hours: float = DEFAULT_CAPTURE_TTL_HOURS,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Enforce TTL expiry and FIFO byte budget on capture images and their .meta.json sidecars."""
    ring_receipt = f"vqa_ring:{hashlib.sha256(str(capture_root).encode('utf-8')).hexdigest()[:12]}"
    try:
        resolved_root = validate_private_capture_path(capture_root)
    except CaptureContainmentError as exc:
        _emit_cul_decision_effect(
            action="enforce_capture_ring_buffer",
            consumer_id="fractalpus.cul.visual_qa_runner.run_visual_qa",
            activation_mechanism="capture_ring_buffer_ttl_fifo",
            before=f"root={capture_root}",
            after=f"rejected:{type(exc).__name__}",
            receipt_id=ring_receipt,
            effective=False,
            detail={"error": str(exc)},
        )
        raise
    max_bytes_i = int(max_bytes)
    if not resolved_root.exists():
        _emit_cul_decision_effect(
            action="enforce_capture_ring_buffer",
            consumer_id="fractalpus.cul.visual_qa_runner.run_visual_qa",
            activation_mechanism="capture_ring_buffer_ttl_fifo",
            before=f"root_missing:max_bytes={max_bytes_i}",
            after="remaining=0:bytes=0:evicted=0",
            receipt_id=ring_receipt,
            effective=True,
        )
        return {
            "capture_root": str(resolved_root),
            "evicted_expired": [],
            "evicted_fifo": [],
            "remaining_files": 0,
            "remaining_bytes": 0,
            "max_bytes": max_bytes_i,
        }

    current_ts = float(now_ts) if now_ts is not None else time.time()
    ttl_seconds = float(ttl_hours) * 3600.0
    entries: list[dict[str, Any]] = []

    try:
        dir_entries = list(resolved_root.iterdir())
    except OSError as exc:
        _emit_cul_decision_effect(
            action="enforce_capture_ring_buffer",
            consumer_id="fractalpus.cul.visual_qa_runner.run_visual_qa",
            activation_mechanism="capture_ring_buffer_ttl_fifo",
            before=f"root={resolved_root}:max_bytes={max_bytes_i}",
            after=f"iterdir_error:{type(exc).__name__}",
            receipt_id=ring_receipt,
            effective=False,
            detail={"error": str(exc)},
        )
        return {
            "capture_root": str(resolved_root),
            "evicted_expired": [],
            "evicted_fifo": [],
            "remaining_files": 0,
            "remaining_bytes": 0,
            "max_bytes": max_bytes_i,
        }

    for entry in dir_entries:
        if entry.is_symlink():
            continue
        if not entry.is_file():
            continue
        if entry.suffix.lower() not in _CAPTURE_IMAGE_SUFFIXES:
            continue
        entry_resolved = entry.resolve(strict=False)
        if not _is_same_or_relative(entry_resolved, resolved_root):
            continue

        try:
            st = entry.stat()
        except OSError:
            continue
        img_size = st.st_size
        mtime = st.st_mtime

        meta_path = Path(str(entry) + ".meta.json")
        meta_valid = False
        meta_size = 0
        expires_ts: float | None = None
        created_ts: float | None = None
        if meta_path.exists() and not meta_path.is_symlink() and meta_path.is_file():
            meta_resolved = meta_path.resolve(strict=False)
            if _is_same_or_relative(meta_resolved, resolved_root):
                meta_valid = True
                try:
                    meta_size = meta_path.stat().st_size
                    meta_payload = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(meta_payload, dict):
                        expires_ts = _parse_iso_ts(meta_payload.get("expires_utc"))
                        created_ts = _parse_iso_ts(meta_payload.get("created_utc"))
                except (OSError, ValueError, TypeError):
                    pass

        is_expired = False
        if expires_ts is not None and current_ts >= expires_ts:
            is_expired = True
        elif current_ts - mtime > ttl_seconds:
            is_expired = True

        entries.append(
            {
                "path": entry,
                "meta_path": meta_path if meta_valid else None,
                "size": img_size + meta_size,
                "sort_ts": created_ts if created_ts is not None else mtime,
                "name": entry.name,
                "expired": is_expired,
            }
        )

    def _unlink_entry(item: dict[str, Any]) -> None:
        try:
            item["path"].unlink()
        except OSError:
            pass
        mp = item["meta_path"]
        if mp is not None:
            try:
                mp.unlink()
            except OSError:
                pass

    evicted_expired: list[str] = []
    remaining: list[dict[str, Any]] = []
    for item in entries:
        if item["expired"]:
            _unlink_entry(item)
            evicted_expired.append(item["name"])
        else:
            remaining.append(item)

    total_bytes = sum(item["size"] for item in remaining)
    evicted_fifo: list[str] = []
    if total_bytes > max_bytes_i:
        remaining.sort(key=lambda x: (x["sort_ts"], x["name"]))
        kept: list[dict[str, Any]] = []
        for item in remaining:
            if total_bytes > max_bytes_i:
                _unlink_entry(item)
                total_bytes -= item["size"]
                evicted_fifo.append(item["name"])
            else:
                kept.append(item)
        remaining = kept

    _emit_cul_decision_effect(
        action="enforce_capture_ring_buffer",
        consumer_id="fractalpus.cul.visual_qa_runner.run_visual_qa",
        activation_mechanism="capture_ring_buffer_ttl_fifo",
        before=f"entries={len(entries)}:max_bytes={max_bytes_i}",
        after=(
            f"remaining={len(remaining)}:bytes={max(0, total_bytes)}"
            f":evicted={len(evicted_expired) + len(evicted_fifo)}"
        ),
        receipt_id=ring_receipt,
        effective=True,
        detail={
            "evicted_expired_count": len(evicted_expired),
            "evicted_fifo_count": len(evicted_fifo),
            "remaining_files": len(remaining),
            "remaining_bytes": max(0, total_bytes),
        },
    )
    return {
        "capture_root": str(resolved_root),
        "evicted_expired": evicted_expired,
        "evicted_fifo": evicted_fifo,
        "remaining_files": len(remaining),
        "remaining_bytes": max(0, total_bytes),
        "max_bytes": max_bytes_i,
    }


def _assert_kill_switch_clear(
    kill_switch_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> None:
    """Fail-closed kill-switch verification via env var and sentinel files."""
    env_val = os.environ.get("FRACTALPUS_CUL_KILL_SWITCH", "").strip().lower()
    if env_val in _KILL_SWITCH_TRUE_VALUES:
        raise KillSwitchError("FRACTALPUS_CUL_KILL_SWITCH is engaged")

    candidates: list[Path] = []
    if kill_switch_path is not None:
        candidates.append(Path(kill_switch_path))
    candidates.append(Path(".ops/cul_kill_switch"))
    if repo_root is not None:
        candidates.append(Path(repo_root) / ".ops" / "cul_kill_switch")

    for path in candidates:
        if path.exists():
            raise KillSwitchError(f"Kill-switch sentinel file present: {path}")


def _is_loopback_host(hostname: str) -> bool:
    """Return True strictly for localhost or loopback IP addresses."""
    host = hostname.lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_and_resolve_target(
    target: str,
    repo_root: str | Path | None = None,
) -> tuple[str, str, str, Path | None]:
    """Validate target strictly and return (navigate_url, app_origin, route_pattern, resolved_file)."""
    if not isinstance(target, str) or not target.strip():
        raise ValueError("Visual QA target must be a non-empty string")

    raw_target = target.strip()
    lower_target = raw_target.lower()

    if lower_target.startswith(("http://", "https://")):
        parsed = urlsplit(raw_target)
        normalized_origin = normalize_origin(raw_target)
        hostname = parsed.hostname
        if not hostname or not _is_loopback_host(hostname):
            raise BlockedOriginError(
                f"Visual QA HTTP(S) target must use a strict loopback host (got {hostname!r})",
                details={"target": raw_target, "origin": normalized_origin, "hostname": hostname},
            )
        route_pattern = parsed.path or "/"
        return raw_target, normalized_origin, route_pattern, None

    if lower_target.startswith("file://"):
        parsed = urlsplit(raw_target)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            raise BlockedOriginError(
                f"Visual QA file:// target must not reference a remote host ({parsed.netloc!r})",
                details={"target": raw_target, "netloc": parsed.netloc},
            )
        local_path = Path(urllib.request.url2pathname(parsed.path))
        resolved = local_path.resolve()
        if not resolved.is_file():
            raise FileNotFoundError(
                errno.ENOENT,
                f"Visual QA target file not found: {resolved}",
                str(resolved),
            )
        return resolved.as_uri(), "file://local", resolved.name or "/", resolved

    if _EXPLICIT_SCHEME_RE.match(raw_target) and not _WINDOWS_DRIVE_RE.match(raw_target):
        scheme = raw_target.split(":", 1)[0].lower()
        raise BlockedOriginError(
            f"Unsupported URL scheme for Visual QA target: {scheme!r}",
            details={"target": raw_target, "scheme": scheme},
        )

    candidate = Path(raw_target).expanduser()
    if not candidate.is_file() and repo_root is not None and not candidate.is_absolute():
        repo_candidate = Path(repo_root) / raw_target
        if repo_candidate.is_file():
            candidate = repo_candidate
    if not candidate.is_file():
        raise FileNotFoundError(
            errno.ENOENT,
            f"Visual QA target file not found: {target}",
            str(candidate),
        )

    resolved = candidate.resolve()
    route_pattern = resolved.name or "/"
    if repo_root is not None:
        try:
            route_pattern = "/" + resolved.relative_to(Path(repo_root).resolve()).as_posix()
        except ValueError:
            pass
    return resolved.as_uri(), "file://local", route_pattern, resolved


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 LF text to *path* using a sibling temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _slugify(value: str, default: str = "target", max_len: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "_", value.lower()).strip("_-")
    if not slug:
        return default
    return slug[:max_len]


def _write_trace(
    trace_path: Path,
    *,
    target_label: str,
    ok: bool,
    start_ns: int,
) -> None:
    """Write a trace file atomically (canonical v1 NDJSON for .ndjson/.jsonl, JSON object otherwise)."""
    run_digest = hashlib.sha256(f"{target_label}:{start_ns}".encode("utf-8")).hexdigest()[:10]
    run_slug = f"vqa_{run_digest}"
    target_slug = _slugify(target_label, default="page")
    t0 = max(0, start_ns // 1000)

    def _ev(
        seq: int,
        kind: str,
        *,
        ref: int | None = None,
        approval: int | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return {
            "v": 1,
            "run": run_slug,
            "seq": seq,
            "t_us": t0 + seq,
            "source": "sim",
            "agent": "visual_qa",
            "task": "visual_qa_audit",
            "seat": 0,
            "epoch": 0,
            "scene": 0,
            "target": target_slug,
            "branch": "main",
            "approval": approval,
            "kind": kind,
            "ref": ref,
            "reason": reason,
        }

    if ok:
        events = [
            _ev(0, "observe"),
            _ev(1, "approve", ref=0),
            _ev(2, "dispatch", ref=0, approval=1),
            _ev(3, "verify", ref=2),
        ]
    else:
        events = [
            _ev(0, "observe"),
            _ev(1, "block", ref=0, reason="visual_defect"),
        ]

    if trace_path.suffix.lower() in {".ndjson", ".jsonl"}:
        content = serialize_trace_v1(events)
    else:
        payload = {
            "v": 1,
            "run": run_slug,
            "ok": ok,
            "target": target_label,
            "events": events,
        }
        content = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    _atomic_write_text(trace_path, content)


class _StaticHtmlFallbackParser(HTMLParser):
    """Stdlib HTML parser fallback when Playwright/Chromium is unavailable."""

    def __init__(self, base_file: Path | None) -> None:
        super().__init__(convert_charrefs=True)
        self.base_file = base_file
        self.elements: list[dict[str, Any]] = []
        self.defects: list[dict[str, Any]] = []
        self._skip_depth = 0
        self._active_stack: list[dict[str, Any]] = []
        self._counter = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l in _SKIP_TEXT_TAGS:
            self._skip_depth += 1
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag_l == "img":
            self._check_local_image(attr_map)

        role = attr_map.get("role", "").strip().lower()
        input_type = attr_map.get("type", "").strip().lower()
        is_hidden_input = tag_l == "input" and input_type == "hidden"
        should_index = (
            not is_hidden_input
            and (tag_l in _FALLBACK_TAGS or role in _FALLBACK_ROLES)
            and self._counter < _MAX_INDEXED_ELEMENTS
        )
        if should_index:
            idx = self._counter
            self._counter += 1
            role_tag = role or tag_l
            id_raw = attr_map.get("id") or attr_map.get("data-testid") or attr_map.get("name") or ""
            id_slug = _slugify(id_raw, default="", max_len=32)
            element_key = f"{role_tag}_{idx}_{id_slug}" if id_slug else f"{role_tag}_{idx}"
            selector = f"#{attr_map['id']}" if attr_map.get("id") else tag_l
            attr_parts = [
                f"{k}={attr_map[k][:80]}"
                for k in ("id", "name", "type", "aria-label", "data-testid", "placeholder", "alt", "href", "src", "title")
                if attr_map.get(k)
            ]
            fallback_text = (
                attr_map.get("aria-label")
                or attr_map.get("alt")
                or attr_map.get("placeholder")
                or attr_map.get("title")
                or ""
            )
            entry: dict[str, Any] = {
                "element_key": element_key,
                "role_tag": role_tag,
                "attrs": " ".join(attr_parts),
                "visible_text": fallback_text.strip()[:200],
                "bbox": None,
                "selector": selector,
                "_tag": tag_l,
                "_text_parts": [],
            }
            self.elements.append(entry)
            if tag_l not in {"img", "input"}:
                self._active_stack.append(entry)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _SKIP_TEXT_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        for idx in range(len(self._active_stack) - 1, -1, -1):
            if self._active_stack[idx]["_tag"] == tag_l:
                entry = self._active_stack.pop(idx)
                joined = " ".join(entry["_text_parts"]).strip()
                if joined:
                    entry["visible_text"] = re.sub(r"\s+", " ", joined)[:200]
                break

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        text = data.strip()
        if not text:
            return
        for entry in self._active_stack:
            entry["_text_parts"].append(text)

    def _check_local_image(self, attr_map: dict[str, str]) -> None:
        src = attr_map.get("src", "").strip()
        selector = f"#{attr_map['id']}" if attr_map.get("id") else "img"
        elem_desc = f"<img#{attr_map['id']}>" if attr_map.get("id") else "<img>"
        if not src:
            self.defects.append(
                {
                    "kind": "broken_image",
                    "severity": "error",
                    "selector": selector,
                    "element": elem_desc,
                    "detail": "Image element has empty src attribute",
                    "source": "static_html_fallback",
                }
            )
            return
        lower_src = src.lower()
        if lower_src.startswith(("data:", "http://", "https://", "blob:")):
            return
        if self.base_file is None:
            return
        if lower_src.startswith("file://"):
            parsed = urlsplit(src)
            if parsed.netloc and parsed.netloc.lower() != "localhost":
                return
            img_path = Path(urllib.request.url2pathname(parsed.path))
        else:
            clean_rel = urlsplit(src).path
            if not clean_rel:
                return
            img_path = self.base_file.parent / urllib.request.url2pathname(clean_rel)
        if not img_path.resolve().is_file():
            self.defects.append(
                {
                    "kind": "broken_image",
                    "severity": "error",
                    "selector": selector,
                    "element": elem_desc,
                    "detail": f'Local image file not found: "{src}" (resolved to {img_path})',
                    "source": "static_html_fallback",
                }
            )

    def finalize(self) -> list[dict[str, Any]]:
        for entry in self.elements:
            parts = entry.pop("_text_parts", [])
            entry.pop("_tag", None)
            if parts and not entry["visible_text"]:
                entry["visible_text"] = re.sub(r"\s+", " ", " ".join(parts))[:200]
        return self.elements


def _capture_with_playwright(
    navigate_url: str,
    screenshot_file: Path,
    *,
    codec: str = DEFAULT_CAPTURE_CODEC,
    quality: int = DEFAULT_CAPTURE_QUALITY,
) -> tuple[str, str, dict[str, Any]]:
    """Capture a 1280x720 screenshot and run the injected DOM geometry audit."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                viewport={"width": _VIEWPORT_WIDTH, "height": _VIEWPORT_HEIGHT},
                device_scale_factor=1,
            )
            page = context.new_page()
            page.goto(navigate_url, wait_until="load", timeout=15000)
            final_parsed = urlsplit(page.url)
            if final_parsed.scheme.lower() in {"http", "https"} and (
                not final_parsed.hostname or not _is_loopback_host(final_parsed.hostname)
            ):
                raise BlockedOriginError(
                    f"Blocked redirect to non-loopback origin: {page.url}",
                    details={"redirect_url": page.url},
                )
            try:
                page.wait_for_timeout(150)
                page.evaluate(
                    """() => Promise.all(
                        Array.from(document.images || []).map(img =>
                            img.complete ? Promise.resolve() : new Promise(resolve => {
                                img.addEventListener('load', resolve, { once: true });
                                img.addEventListener('error', resolve, { once: true });
                                setTimeout(resolve, 1500);
                            })
                        )
                    )"""
                )
            except Exception:
                pass
            screenshot_file.parent.mkdir(parents=True, exist_ok=True)
            norm_codec = codec.strip().lower()
            if norm_codec in {"jpeg", "jpg"}:
                page.screenshot(
                    path=str(screenshot_file),
                    full_page=False,
                    type="jpeg",
                    quality=int(quality),
                )
            else:
                page.screenshot(path=str(screenshot_file), full_page=False, type="png")
            audit_payload = page.evaluate(_DOM_AUDIT_JS)
        finally:
            browser.close()

    screenshot_bytes = screenshot_file.read_bytes()
    screenshot_sha256 = hashlib.sha256(screenshot_bytes).hexdigest()
    return str(screenshot_file), screenshot_sha256, audit_payload


class _LoopbackOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent HTTP fallback fetches from redirecting off loopback hosts."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urljoin(req.full_url, newurl)
        parsed = urlsplit(resolved)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname or not _is_loopback_host(parsed.hostname):
            raise BlockedOriginError(
                f"Blocked redirect to non-loopback origin: {resolved}",
                details={"redirect_url": resolved},
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _capture_static_fallback(
    navigate_url: str,
    resolved_file: Path | None,
    playwright_error: str,
) -> dict[str, Any]:
    """Static HTML fallback when Playwright or headless Chromium is unavailable."""
    html_text = ""
    fetch_error: str | None = None
    if resolved_file is not None:
        try:
            html_text = resolved_file.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            fetch_error = f"{type(exc).__name__}: {exc}"
    else:
        opener = urllib.request.build_opener(_LoopbackOnlyRedirectHandler)
        try:
            with opener.open(navigate_url, timeout=5) as resp:
                raw = resp.read(2 * 1024 * 1024)
                html_text = raw.decode("utf-8", errors="replace")
        except BlockedOriginError:
            raise
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            fetch_error = f"{type(exc).__name__}: {exc}"

    parser = _StaticHtmlFallbackParser(base_file=resolved_file)
    if html_text:
        parser.feed(html_text)
        parser.close()
    elements = parser.finalize()
    return {
        "viewport": {"width": _VIEWPORT_WIDTH, "height": _VIEWPORT_HEIGHT},
        "document_scroll": None,
        "defects": parser.defects,
        "elements": elements,
        "fallback_reason": playwright_error,
        "fetch_error": fetch_error,
    }


def _index_and_benchmark_elements(
    elements: list[dict[str, Any]],
    *,
    db_path: str | Path | None,
    app_origin: str,
    route_pattern: str,
) -> tuple[int, float, float]:
    """Index extracted elements into ElementStore and measure Tier-0/BM25F lookup latency."""
    store_target: str | Path = db_path if db_path is not None else ":memory:"
    with ElementStore(store_target) as store:
        for elem in elements:
            store.upsert(
                app_origin,
                route_pattern,
                elem["element_key"],
                role_tag=elem["role_tag"],
                attrs=elem["attrs"],
                visible_text=elem["visible_text"],
                bbox=elem["bbox"],
                viewport_hash=_VIEWPORT_HASH,
                locator={"css": elem["selector"]},
            )

        probes: list[str] = []
        for elem in elements:
            query_text = (elem["visible_text"] or elem["attrs"] or elem["role_tag"] or elem["element_key"]).strip()
            if query_text:
                probes.append(query_text[:120])
            if len(probes) >= _MAX_LOOKUP_PROBES:
                break

        if not probes:
            return len(elements), 0.0, 1.0

        timings_ms: list[float] = []
        resolved = 0
        for query_text in probes:
            t0 = time.perf_counter()
            tier0_hit = store.lookup_tier0(
                query_text,
                app_origin=app_origin,
                route_pattern=route_pattern,
                viewport_hash=_VIEWPORT_HASH,
            )
            if tier0_hit is not None:
                resolved += 1
            else:
                hits = store.search(
                    query_text,
                    app_origin=app_origin,
                    route_pattern=route_pattern,
                    viewport_hash=_VIEWPORT_HASH,
                    limit=1,
                )
                if hits:
                    resolved += 1
            timings_ms.append((time.perf_counter() - t0) * 1000.0)

        timings_ms.sort()
        p99_idx = min(len(timings_ms) - 1, max(0, math.ceil(0.99 * len(timings_ms)) - 1))
        p99_ms = round(timings_ms[p99_idx], 4)
        resolution_rate = round(resolved / len(probes), 4)
        return len(elements), p99_ms, resolution_rate


def _resolve_default_ask_pack() -> Callable[..., Any]:
    from fractalpus.jev_adapter import ask_pack

    return ask_pack


def _run_vision_audit(
    vision_mode: str,
    screenshot_path: str | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Run optional Jev Visual Pyramid inspection without ever crashing or discarding DOM defects."""
    if vision_mode == "dom-only":
        return (
            {
                "skipped": True,
                "mode": "dom-only",
                "status": "skipped",
                "defects_found": 0,
                "cost_usd": 0.0,
            },
            [],
        )

    if screenshot_path is None:
        return (
            {
                "skipped": True,
                "mode": "jev-pyramid",
                "status": "degraded",
                "reason": "no_screenshot_available",
                "defects_found": 0,
                "cost_usd": 0.0,
            },
            [],
        )

    try:
        ask_pack = _resolve_default_ask_pack()
        pyramid = JevVisualPyramid(ask_pack_fn=ask_pack)
        result = pyramid.inspect_visual_defects(
            screenshot_path,
            rubric=(
                "Inspect for visual defects: horizontal overflow, element occlusion or overlap, "
                "broken or missing images, zero-size interactive controls, clipped or truncated text, "
                "or layout corruption."
            ),
            budget=VisionSearchBudget(
                max_requests=64,
                max_tiles=64,
                max_cost_usd=50.0,
                max_seconds=180.0,
            ),
        )
    except KillSwitchError:
        raise
    except Exception as exc:
        return (
            {
                "skipped": False,
                "mode": "jev-pyramid",
                "status": "degraded",
                "abstained": True,
                "abstain_reason": "jev_unavailable",
                "error": f"{type(exc).__name__}: {exc}",
                "defects_found": 0,
                "requests_made": 0,
                "cost_usd": 0.0,
                "answered_model": None,
            },
            [],
        )

    vision_defects: list[dict[str, Any]] = []
    for match in result.matches:
        vision_defects.append(
            {
                "kind": match.label or "visual_defect",
                "severity": (match.severity or "warning").lower(),
                "selector": f"tile:{match.tile_id}",
                "element": f"bbox:{list(match.bbox_px)}",
                "detail": f"{match.query} (confidence={match.confidence:.2f}, noul={match.noul:.2f})",
                "source": "jev_vision",
                "bbox_px": list(match.bbox_px),
            }
        )

    status = "abstained" if (result.abstained and not result.matches) else "ok"
    return (
        {
            "skipped": False,
            "mode": "jev-pyramid",
            "status": status,
            "abstained": bool(result.abstained),
            "abstain_reason": result.abstain_reason,
            "defects_found": len(result.matches),
            "requests_made": int(result.requests_made),
            "cost_usd": round(float(result.estimated_cost_usd), 6),
            "answered_model": result.answered_model,
        },
        vision_defects,
    )


def _build_assertions(defects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Summarize deterministic DOM/visual checks as structured assertion records."""
    checks = (
        ("horizontal_overflow", True),
        ("element_occlusion", True),
        ("broken_image", True),
        ("zero_size_control", True),
        ("clipped_text", False),
    )
    assertions: list[dict[str, Any]] = []
    for kind, any_blocks in checks:
        matching = [d for d in defects if d.get("kind") == kind]
        blocking = [
            d for d in matching if str(d.get("severity", "")).lower() in _BLOCKING_SEVERITIES
        ]
        passed = (len(matching) == 0) if any_blocks else (len(blocking) == 0)
        assertions.append(
            {
                "name": kind,
                "passed": passed,
                "defect_count": len(matching),
                "blocking_count": len(blocking),
            }
        )
    return assertions


def run_visual_qa(
    *,
    target: str,
    out_path: str | Path | None = None,
    db_path: str | Path | None = None,
    trace_path: str | Path | None = None,
    cul_bin: str | Path | None = None,
    vision_mode: str = "jev-pyramid",
    kill_switch_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    screenshot_format: str | None = None,
    jpeg_quality: int = DEFAULT_CAPTURE_QUALITY,
    max_ring_buffer_bytes: int = DEFAULT_RING_BUFFER_MAX_BYTES,
    ttl_hours: float = DEFAULT_CAPTURE_TTL_HOURS,
) -> dict[str, Any]:
    """Run the real v3 Visual-QA pipeline against a local file or loopback HTTP(S) target."""
    _ = cul_bin  # Reserved for compatibility with caller contract.
    target_digest = _safe_telemetry_digest(target)
    run_receipt_fallback = f"vqa_run:{_safe_telemetry_digest(f'{target}:{vision_mode}')}"

    try:
        # 1. Fail-closed validation BEFORE launching Playwright or touching files.
        _assert_kill_switch_clear(kill_switch_path=kill_switch_path, repo_root=repo_root)
        if not isinstance(vision_mode, str) or vision_mode not in _VALID_VISION_MODES:
            raise ValueError(
                f"Unsupported vision_mode: {vision_mode!r}. Expected one of {sorted(_VALID_VISION_MODES)}."
            )
        navigate_url, app_origin, route_pattern, resolved_file = _validate_and_resolve_target(
            target, repo_root=repo_root
        )

        t_start = time.perf_counter()
        start_ns = time.time_ns()

        # 2. Private capture containment & Option B codec resolution BEFORE launching Playwright.
        effective_repo_root = (
            repo_root
            if (repo_root is not None and (Path(repo_root) / ".git").exists())
            else None
        )
        norm_fmt = screenshot_format.strip().lower() if isinstance(screenshot_format, str) else None
        if out_path is None:
            capture_root = resolve_visual_qa_capture_root(repo_root=effective_repo_root)
            codec = "png" if norm_fmt == "png" else DEFAULT_CAPTURE_CODEC
            sha12 = hashlib.sha256(target.strip().encode("utf-8")).hexdigest()[:12]
            screenshot_file = capture_root / f"{sha12}{'.png' if codec == 'png' else '.jpg'}"
            validate_private_capture_path(screenshot_file, repo_root=effective_repo_root)
        else:
            validate_private_capture_path(out_path, repo_root=effective_repo_root)
            out_p = Path(out_path)
            out_suffix = out_p.suffix.lower()
            if norm_fmt in {"jpeg", "jpg"}:
                codec = "jpeg"
                screenshot_file = out_p.with_suffix(".jpg")
            elif norm_fmt == "png":
                codec = "png"
                screenshot_file = out_p.with_suffix(".png")
            elif out_suffix in {".jpg", ".jpeg"}:
                codec = "jpeg"
                screenshot_file = out_p
            elif out_suffix in {".json", ".png"}:
                codec = "png"
                screenshot_file = out_p.with_suffix(".png")
            else:
                codec = DEFAULT_CAPTURE_CODEC
                screenshot_file = out_p.with_suffix(".jpg")
            validate_private_capture_path(screenshot_file, repo_root=effective_repo_root)
            capture_root = screenshot_file.parent

        # 3. Real visual capture via Playwright headless Chromium (+ clean static fallback).
        screenshot_path: str | None = None
        screenshot_sha256: str | None = None
        screenshot_meta_path: str | None = None
        capture_backend = "playwright"
        try:
            screenshot_path, screenshot_sha256, audit_payload = _capture_with_playwright(
                navigate_url,
                screenshot_file,
                codec=codec,
                quality=jpeg_quality,
            )
            meta_path, _ = write_capture_metadata(
                screenshot_file,
                capture_root=capture_root,
                codec=codec,
                quality=jpeg_quality if codec == "jpeg" else None,
                max_ring_buffer_bytes=max_ring_buffer_bytes,
                ttl_hours=ttl_hours,
                sha256=screenshot_sha256,
            )
            screenshot_meta_path = str(meta_path)
            enforce_capture_ring_buffer(
                capture_root,
                max_bytes=max_ring_buffer_bytes,
                ttl_hours=ttl_hours,
            )
        except BlockedOriginError:
            raise
        except Exception as exc:
            capture_backend = "static_html_fallback"
            screenshot_path = None
            screenshot_sha256 = None
            screenshot_meta_path = None
            audit_payload = _capture_static_fallback(
                navigate_url,
                resolved_file,
                playwright_error=f"{type(exc).__name__}: {exc}",
            )

        defects: list[dict[str, Any]] = list(audit_payload.get("defects", []))
        elements: list[dict[str, Any]] = list(audit_payload.get("elements", []))
        fetch_error = audit_payload.get("fetch_error")
        if fetch_error:
            defects.append(
                {
                    "kind": "capture_error",
                    "severity": "error",
                    "selector": "document",
                    "element": target,
                    "detail": f"Failed to load target: {fetch_error}",
                    "source": "dom_geometry",
                }
            )

        # 4. ElementStore BM25F indexing & lookup latency measurement.
        elements_indexed, element_store_p99_ms, zero_dollar_rate = _index_and_benchmark_elements(
            elements,
            db_path=db_path,
            app_origin=app_origin,
            route_pattern=route_pattern,
        )
        if fetch_error:
            zero_dollar_rate = 0.0

        # 5. Optional Jev Vision Pyramid inspection (never crashes or discards DOM defects).
        vision_audit, vision_defects = _run_vision_audit(vision_mode, screenshot_path)
        defects.extend(vision_defects)

        assertions = _build_assertions(defects)
        if fetch_error:
            assertions.append(
                {
                    "name": "capture_succeeded",
                    "passed": False,
                    "defect_count": 1,
                    "blocking_count": 1,
                    "detail": fetch_error,
                }
            )
        else:
            assertions.append(
                {
                    "name": "capture_succeeded",
                    "passed": True,
                    "defect_count": 0,
                    "blocking_count": 0,
                }
            )
        blocking_defects = [
            d for d in defects if str(d.get("severity", "")).lower() in _BLOCKING_SEVERITIES
        ]
        ok = len(blocking_defects) == 0

        dom_audit: dict[str, Any] = {
            "capture_backend": capture_backend,
            "viewport": audit_payload.get("viewport"),
            "document_scroll": audit_payload.get("document_scroll"),
            "defect_count": sum(1 for d in defects if d.get("source") != "jev_vision"),
            "blocking_count": sum(
                1
                for d in defects
                if d.get("source") != "jev_vision"
                and str(d.get("severity", "")).lower() in _BLOCKING_SEVERITIES
            ),
            "elements_found": len(elements),
        }
        if capture_backend == "static_html_fallback":
            dom_audit["fallback_reason"] = audit_payload.get("fallback_reason")
            if audit_payload.get("fetch_error"):
                dom_audit["fetch_error"] = audit_payload["fetch_error"]

        trace_path_str: str | None = None
        if trace_path is not None:
            trace_file = Path(trace_path)
            _write_trace(trace_file, target_label=route_pattern, ok=ok, start_ns=start_ns)
            trace_path_str = str(trace_file)

        out_path_str: str | None = str(Path(out_path)) if out_path is not None else None
        latency_ms = round((time.perf_counter() - t_start) * 1000.0, 2)

        result: dict[str, Any] = {
            "ok": ok,
            "target": target,
            "vision_mode": vision_mode,
            "capture_backend": capture_backend,
            "screenshot_path": screenshot_path,
            "screenshot_sha256": screenshot_sha256,
            "screenshot_codec": codec,
            "screenshot_meta_path": screenshot_meta_path,
            "capture_root": str(capture_root),
            "defects": defects,
            "assertions": assertions,
            "elements_indexed": elements_indexed,
            "element_store_p99_ms": element_store_p99_ms,
            "zero_dollar_local_resolution_rate": zero_dollar_rate,
            "dom_audit": dom_audit,
            "vision_audit": vision_audit,
            "trace_path": trace_path_str,
            "out_path": out_path_str,
            "latency_ms": latency_ms,
        }

        if out_path is not None and Path(out_path).resolve(strict=False) != screenshot_file.resolve(strict=False):
            _atomic_write_text(
                Path(out_path),
                json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
            )
    except Exception as exc:
        _emit_cul_decision_effect(
            action="run_visual_qa",
            consumer_id="fractalpus.cul.visual_pr_gate",
            activation_mechanism="visual_qa_pipeline_audit",
            before=f"target={target_digest}:mode={vision_mode}",
            after=f"exception:{type(exc).__name__}",
            receipt_id=run_receipt_fallback,
            effective=False,
            crash_count=1,
            detail={
                "reason_code": "exception",
                "error_type": type(exc).__name__,
                "target_digest": target_digest,
            },
        )
        raise

    _emit_cul_decision_effect(
        action="run_visual_qa",
        consumer_id="fractalpus.cul.visual_pr_gate",
        activation_mechanism="visual_qa_pipeline_audit",
        before=f"target={target_digest}:mode={vision_mode}",
        after=f"ok={ok}:backend={capture_backend}:defects={len(defects)}",
        receipt_id=(
            f"vqa_run:{screenshot_sha256[:12]}"
            if screenshot_sha256
            else run_receipt_fallback
        ),
        effective=bool(ok),
        crash_count=0,
        detail={
            "capture_backend": capture_backend,
            "blocking_defects": len(blocking_defects),
            "elements_indexed": elements_indexed,
            "target_digest": target_digest,
        },
    )
    return result
