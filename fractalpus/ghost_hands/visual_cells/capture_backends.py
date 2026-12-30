"""Playwright and static HTML fallback capture backends."""

from __future__ import annotations

import hashlib
import re
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from fractalpus.ghost_hands.errors import BlockedOriginError
from fractalpus.ghost_hands.visual_cells.capture_constants import (
    _DOM_AUDIT_JS,
    _FALLBACK_ROLES,
    _FALLBACK_TAGS,
    _SKIP_TEXT_TAGS,
    _VIEWPORT_HEIGHT,
    _VIEWPORT_WIDTH,
    DEFAULT_CAPTURE_CODEC,
    DEFAULT_CAPTURE_QUALITY,
)
from fractalpus.ghost_hands.visual_cells.capture_target import (
    _is_loopback_host,
    _slugify,
)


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
        )
        if should_index:
            idx = self._counter
            self._counter += 1
            role_tag = role or tag_l
            id_raw = attr_map.get("id") or attr_map.get("data-testid") or attr_map.get("name") or ""
            id_slug = _slugify(id_raw, default="", max_len=32)
            elem_key = f"{role_tag}_{idx}_{id_slug}" if id_slug else f"{role_tag}_{idx}"
            selector = f"#{attr_map['id']}" if attr_map.get("id") else tag_l
            attr_parts = [f"{k}={attr_map[k][:80]}" for k in ("id", "name", "type", "aria-label", "data-testid", "placeholder", "alt", "href", "src", "title") if attr_map.get(k)]
            fallback_text = attr_map.get("aria-label") or attr_map.get("alt") or attr_map.get("placeholder") or attr_map.get("title") or ""
            entry: dict[str, Any] = {
                "element_key": elem_key,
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

    def _add_img_defect(self, selector: str, elem_desc: str, detail: str) -> None:
        self.defects.append({"kind": "broken_image", "severity": "error", "selector": selector, "element": elem_desc, "detail": detail, "source": "static_html_fallback"})

    def _check_local_image(self, attr_map: dict[str, str]) -> None:
        src = attr_map.get("src", "").strip()
        selector = f"#{attr_map['id']}" if attr_map.get("id") else "img"
        elem_desc = f"<img#{attr_map['id']}>" if attr_map.get("id") else "<img>"
        if not src:
            self._add_img_defect(selector, elem_desc, "Image element has empty src attribute")
            return
        lower_src = src.lower()
        if self.base_file is None or lower_src.startswith(("data:", "http://", "https://", "blob:")):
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
            self._add_img_defect(selector, elem_desc, f'Local image file not found: "{src}" (resolved to {img_path})')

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
