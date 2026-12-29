"""Constants, DOM audit JS, and containment error for visual QA capture."""

from __future__ import annotations

import re

from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError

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


_MAX_LOOKUP_PROBES = 100


_MAX_INDEXED_ELEMENTS = 5000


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


_DOM_AUDIT_JS = r"""() => { const viewportW = window.innerWidth; const viewportH = window.innerHeight; const rootEl = document.documentElement;
const bodyEl = document.body; const rootScrollW = Math.max( rootEl ? rootEl.scrollWidth : 0, bodyEl ? bodyEl.scrollWidth : 0 );
const rootScrollH = Math.max( rootEl ? rootEl.scrollHeight : 0, bodyEl ? bodyEl.scrollHeight : 0 ); const cssEscape = (val) => {
if (window.CSS && typeof window.CSS.escape === "function") { return window.CSS.escape(val); }
return String(val).replace(/[^a-zA-Z0-9_-]/g, "\\$&"); }; const buildSelector = (el) => { if (!el || el.nodeType !== 1) return "document";
if (el.id) return "#" + cssEscape(el.id); const parts = []; let cur = el; let depth = 0;
while (cur && cur.nodeType === 1 && cur !== document.body && cur !== document.documentElement && depth < 4) {
let part = cur.tagName.toLowerCase(); if (cur.id) { parts.unshift("#" + cssEscape(cur.id)); break; }
const cls = typeof cur.className === "string" ? cur.className.trim().split(/\s+/).filter(Boolean).slice(0, 2) : []; if (cls.length) {
part += "." + cls.map(cssEscape).join("."); } if (cur.parentElement) { const siblings = Array.from(cur.parentElement.children).filter(
(s) => s.tagName === cur.tagName ); if (siblings.length > 1) { part += `:nth-of-type(${siblings.indexOf(cur) + 1})`; } }
parts.unshift(part); cur = cur.parentElement; depth += 1; } return parts.join(" > ") || el.tagName.toLowerCase(); };
const describeElement = (el) => { if (!el || el.nodeType !== 1) return "document"; const tag = el.tagName.toLowerCase();
const idPart = el.id ? "#" + el.id : "";
const text = (el.innerText || el.textContent || el.getAttribute("aria-label") || el.getAttribute("alt") || "") .trim() .replace(/\s+/g, " ")
.slice(0, 40); return text ? `<${tag}${idPart}> "${text}"` : `<${tag}${idPart}>`; }; const hasHiddenAncestor = (el) => { let cur = el;
while (cur && cur.nodeType === 1) { if (cur.hasAttribute("hidden")) return true; const cs = window.getComputedStyle(cur);
if (cs.display === "none" || cs.visibility === "hidden") return true; cur = cur.parentElement; } return false; };
const isBackgroundOpaque = (bg) => { if (!bg) return false; const norm = bg.trim().toLowerCase();
if (!norm || norm === "transparent") return false;
const rgbaMatch = norm.match(/^rgba\(\s*[\d.]+\s*,\s*[\d.]+\s*,\s*[\d.]+\s*,\s*([\d.]+)\s*\)$/); if (rgbaMatch) {
return parseFloat(rgbaMatch[1]) > 0.05; } return true; }; const isVisuallyOpaqueOccluder = (hit, target) => { let cur = hit;
while (cur && cur.nodeType === 1 && cur !== document.body && cur !== document.documentElement && !cur.contains(target)) {
const cs = window.getComputedStyle(cur); const opacity = parseFloat(cs.opacity || "1");
if (cs.display === "none" || cs.visibility === "hidden" || opacity <= 0.05) { return null; }
const hasBg = isBackgroundOpaque(cs.backgroundColor) || (cs.backgroundImage && cs.backgroundImage !== "none");
if (hasBg || cs.pointerEvents !== "none") { return { el: cur, zIndex: cs.zIndex || "auto" }; } cur = cur.parentElement; } return null; };
const defects = []; const allBodyEls = Array.from(document.querySelectorAll("body *")); if (rootScrollW > viewportW + 1) {
const overflowing = []; for (const el of allBodyEls) { if (hasHiddenAncestor(el)) continue; const rect = el.getBoundingClientRect();
if (rect.width > 0 && rect.height > 0 && (rect.right > viewportW + 1 || rect.left < -1)) { overflowing.push({ el, rect }); } }
const overflowSet = new Set(overflowing.map((o) => o.el)); const leafOverflowing = overflowing.filter((o) => {
for (const child of Array.from(o.el.querySelectorAll("*"))) { if (overflowSet.has(child)) return false; } return true; });
const chosen = (leafOverflowing.length ? leafOverflowing : overflowing).slice(0, 15); if (chosen.length === 0) { defects.push({
kind: "horizontal_overflow", severity: "error", selector: "document", element: "document",
detail: `Document scrollWidth (${rootScrollW}px) exceeds viewport innerWidth (${viewportW}px) by ${Math.round(rootScrollW - viewportW)}px`,
source: "dom_geometry", }); } else { for (const item of chosen) { const rightDelta = item.rect.right - viewportW;
const leftDelta = -item.rect.left; const delta = Math.max(rightDelta, leftDelta); defects.push({ kind: "horizontal_overflow",
severity: "error", selector: buildSelector(item.el), element: describeElement(item.el),
detail: `Element overflows horizontal viewport (${viewportW}px, scrollWidth=${rootScrollW}px) by ${Math.round(delta)}px (left=${Math.round(item.rect.left)}, right=${Math.round(item.rect.right)})`,
source: "dom_geometry", }); } } }
const interactiveSelector = 'button, a[href], input:not([type="hidden"]), select, textarea, [role="button"], [tabindex]:not([tabindex="-1"])';
const interactiveEls = Array.from(document.querySelectorAll(interactiveSelector)); for (const el of interactiveEls) {
if (hasHiddenAncestor(el)) continue; const cs = window.getComputedStyle(el); const opacity = parseFloat(cs.opacity || "1");
if (cs.display === "none" || cs.visibility === "hidden" || opacity <= 0) continue; const rect = el.getBoundingClientRect();
if (rect.width === 0 || rect.height === 0) { defects.push({ kind: "zero_size_control", severity: "error", selector: buildSelector(el),
element: describeElement(el),
detail: `Visible interactive control has zero rendered dimension (${Math.round(rect.width)}x${Math.round(rect.height)}px)`,
source: "dom_geometry", }); continue; } if (rect.width <= 1 || rect.height <= 1) continue; const cx = rect.left + rect.width / 2;
const cy = rect.top + rect.height / 2; if (cx < 0 || cx > viewportW || cy < 0 || cy > viewportH) continue; const samplePoints = [
[cx, cy, true], [rect.left + rect.width * 0.25, rect.top + rect.height * 0.25, false],
[rect.left + rect.width * 0.75, rect.top + rect.height * 0.25, false],
[rect.left + rect.width * 0.25, rect.top + rect.height * 0.75, false],
[rect.left + rect.width * 0.75, rect.top + rect.height * 0.75, false], ]; let occludedCount = 0; let firstOccluder = null;
let centerOccluded = false; let validPoints = 0; for (const [px, py, isCenter] of samplePoints) {
if (px < 0 || px > viewportW || py < 0 || py > viewportH) continue; validPoints += 1;
const hits = document.elementsFromPoint ? document.elementsFromPoint(px, py) : []; const topEl = hits.length > 0 ? hits[0] : null;
if (topEl && topEl !== el && !el.contains(topEl) && !topEl.contains(el)) { const occluder = isVisuallyOpaqueOccluder(topEl, el);
if (occluder) { occludedCount += 1; if (isCenter) centerOccluded = true; if (!firstOccluder) firstOccluder = occluder; } } }
if (firstOccluder) { const occDesc = describeElement(firstOccluder.el); const occSel = buildSelector(firstOccluder.el); defects.push({
kind: "element_occlusion", severity: "error", selector: buildSelector(el), element: describeElement(el),
detail: `Occluded by ${occDesc} (${occSel}, z-index=${firstOccluder.zIndex}) at ${occludedCount}/${validPoints} sample points (center=${centerOccluded})`,
source: "dom_geometry", }); } } const imgEls = Array.from(document.querySelectorAll("img")); for (const img of imgEls) {
if (hasHiddenAncestor(img)) continue; const cs = window.getComputedStyle(img);
if (cs.display === "none" || cs.visibility === "hidden") continue; if (!img.complete || img.naturalWidth === 0) {
const src = img.getAttribute("src") || ""; defects.push({ kind: "broken_image", severity: "error", selector: buildSelector(img),
element: describeElement(img), detail: `Image failed to load (src="${src}", complete=${img.complete}, naturalWidth=${img.naturalWidth})`,
source: "dom_geometry", }); } }
const skipTextTags = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE", "INPUT", "TEXTAREA", "SELECT", "OPTION"]);
for (const el of allBodyEls) { if (skipTextTags.has(el.tagName)) continue; if (hasHiddenAncestor(el)) continue;
const hasDirectText = Array.from(el.childNodes).some( (n) => n.nodeType === 3 && n.textContent && n.textContent.trim().length > 0 );
if (!hasDirectText) continue; const cs = window.getComputedStyle(el); const opacity = parseFloat(cs.opacity || "1");
if (cs.display === "none" || cs.visibility === "hidden" || opacity <= 0) continue; if (cs.textOverflow === "ellipsis") continue;
const ov = cs.overflow; const ovX = cs.overflowX || ov; const ovY = cs.overflowY || ov;
const clipsX = ovX === "hidden" || ovX === "clip" || ov === "hidden" || ov === "clip";
const clipsY = ovY === "hidden" || ovY === "clip" || ov === "hidden" || ov === "clip"; if (!clipsX && !clipsY) continue;
if (el.clientWidth <= 0 || el.clientHeight <= 0) continue; const clipDeltaX = clipsX ? el.scrollWidth - el.clientWidth : 0;
const clipDeltaY = clipsY ? el.scrollHeight - el.clientHeight : 0; if (clipDeltaX > 2 || clipDeltaY > 2) {
const maxClip = Math.max(clipDeltaX, clipDeltaY); const severity = maxClip > 10 ? "error" : "warning"; defects.push({ kind: "clipped_text",
severity, selector: buildSelector(el), element: describeElement(el),
detail: `Text clipped with overflow (${ovX}/${ovY}): scroll=${el.scrollWidth}x${el.scrollHeight}, client=${el.clientWidth}x${el.clientHeight}, overflow_px=${Math.round(clipDeltaX)}x${Math.round(clipDeltaY)}`,
source: "dom_geometry", }); } }
const extractSelector = 'button, a[href], input:not([type="hidden"]), select, textarea, [role="button"], [role="link"], [role="textbox"], [role="navigation"], [role="main"], h1, h2, h3, nav, main, form, header, footer, img';
const candidateEls = Array.from(document.querySelectorAll(extractSelector)).slice(0, 250); const elements = [];
for (let idx = 0; idx < candidateEls.length; idx += 1) { const el = candidateEls[idx]; const tag = el.tagName.toLowerCase();
const roleTag = (el.getAttribute("role") || tag).toLowerCase(); const rect = el.getBoundingClientRect(); const attrParts = [];
for (const attrName of ["id", "name", "type", "aria-label", "data-testid", "placeholder", "alt", "href", "src", "title"]) {
const val = el.getAttribute(attrName); if (val) attrParts.push(`${attrName}=${val.slice(0, 80)}`); }
const visibleText = (el.innerText || el.textContent || el.getAttribute("aria-label") || el.getAttribute("alt") || el.getAttribute("placeholder") || "")
.trim() .replace(/\s+/g, " ") .slice(0, 200); const idSlug = (el.id || el.getAttribute("data-testid") || el.getAttribute("name") || "")
.toLowerCase() .replace(/[^a-z0-9_-]+/g, "_") .replace(/^_+|_+$/g, "") .slice(0, 32);
const elementKey = idSlug ? `${roleTag}_${idx}_${idSlug}` : `${roleTag}_${idx}`; elements.push({ element_key: elementKey, role_tag: roleTag,
attrs: attrParts.join(" "), visible_text: visibleText,
bbox: [Math.round(rect.x), Math.round(rect.y), Math.round(rect.width), Math.round(rect.height)], selector: buildSelector(el), }); } return {
viewport: { width: viewportW, height: viewportH }, document_scroll: { width: rootScrollW, height: rootScrollH }, defects, elements, }; }
"""
