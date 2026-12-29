"""Universal Stage-0 menu bar & hotkey discovery (``<5ms``, ``$0`` local).

Extracts live menu hierarchies and keyboard accelerators with zero per-app
hardcoded plugins:

1. **Fast Win32 HMENU traversal** via ``ctypes`` (``GetMenu``,
   ``GetMenuItemCount``, ``GetMenuStringW``, ``GetSubMenu``, ``GetMenuState``)
   for native Win32, Tkinter, Qt, JUCE, and similar desktop windows.
2. **Optional UIA MenuBar fallback** via ``uiautomation`` (when installed on
   Windows) or caller-injected ``uia_tree`` / ``menu_provider`` callables for
   cross-platform and headless testing.
3. **Deterministic intent matching** combining normalized hotkey matching,
   exact path matching, token overlap, prefix/substring boosts, and
   ``difflib.SequenceMatcher`` similarity.
4. **Universal command-palette fallback** (configurable triggers such as
   ``Ctrl+Shift+P``, ``Ctrl+P``, ``Ctrl+K``, ``Alt+X``) when no menu item
   meets the confidence threshold.
"""

from __future__ import annotations

import ctypes
import difflib
import logging
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    "DEFAULT_COMMAND_PALETTE_TRIGGERS",
    "MenuDiscoveryMatch",
    "MenuHotkeyDiscovery",
    "MenuItemNode",
    "MenuTreeSnapshot",
    "extract_menu_tree",
    "normalize_hotkey",
    "parse_hotkey_keys",
    "parse_menu_label",
]

logger = logging.getLogger(__name__)

DEFAULT_COMMAND_PALETTE_TRIGGERS: tuple[str, ...] = (
    "Ctrl+Shift+P",
    "Ctrl+P",
    "Ctrl+K",
    "Alt+X",
)

# Win32 menu state flags (winuser.h).
_MF_BYPOSITION = 0x0400
_MF_GRAYED = 0x0001
_MF_DISABLED = 0x0002
_MF_POPUP = 0x0010
_MF_SEPARATOR = 0x0800
_INVALID_MENU_STATE = 0xFFFFFFFF

_MODIFIER_ORDER: tuple[str, ...] = ("ctrl", "alt", "shift", "meta", "win")

_MODIFIER_ALIASES: dict[str, str] = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "ctl": "ctrl",
    "alt": "alt",
    "option": "alt",
    "opt": "alt",
    "shift": "shift",
    "shft": "shift",
    "meta": "meta",
    "cmd": "meta",
    "command": "meta",
    "super": "meta",
    "win": "win",
    "windows": "win",
}

_KEY_ALIASES: dict[str, str] = {
    "esc": "esc",
    "escape": "esc",
    "ret": "enter",
    "return": "enter",
    "enter": "enter",
    "bs": "backspace",
    "bksp": "backspace",
    "backspace": "backspace",
    "del": "delete",
    "delete": "delete",
    "ins": "insert",
    "insert": "insert",
    "tab": "tab",
    "space": "space",
    "spacebar": "space",
    "pgup": "pageup",
    "pageup": "pageup",
    "prior": "pageup",
    "pgdn": "pagedown",
    "pagedown": "pagedown",
    "next": "pagedown",
    "home": "home",
    "end": "end",
    "left": "left",
    "right": "right",
    "up": "up",
    "down": "down",
    "prtsc": "printscreen",
    "printscreen": "printscreen",
    "plus": "plus",
    "minus": "minus",
}

_DISPLAY_KEY_NAMES: dict[str, str] = {
    "ctrl": "Ctrl",
    "alt": "Alt",
    "shift": "Shift",
    "meta": "Meta",
    "win": "Win",
    "esc": "Esc",
    "enter": "Enter",
    "backspace": "Backspace",
    "delete": "Delete",
    "insert": "Insert",
    "tab": "Tab",
    "space": "Space",
    "pageup": "PageUp",
    "pagedown": "PageDown",
    "home": "Home",
    "end": "End",
    "left": "Left",
    "right": "Right",
    "up": "Up",
    "down": "Down",
    "printscreen": "PrintScreen",
    "plus": "+",
    "minus": "-",
}

_STOP_WORDS: frozenset[str] = frozenset(
    {
        "the",
        "a",
        "an",
        "to",
        "of",
        "for",
        "in",
        "on",
        "at",
        "by",
        "with",
        "from",
        "into",
        "and",
        "or",
        "please",
        "click",
        "press",
        "hit",
        "open",
        "run",
        "trigger",
        "menu",
        "item",
        "command",
        "button",
        "action",
    }
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_AMP_PLACEHOLDER = "\x00AMP\x00"


@dataclass(frozen=True)
class MenuItemNode:
    """A single discovered menu bar item or submenu action."""

    name: str
    path: tuple[str, ...]
    hotkey: str | None = None
    enabled: bool = True
    control_type: str = "MenuItem"
    automation_id: str | None = None
    bbox_px: tuple[int, int, int, int] | None = None


@dataclass(frozen=True)
class MenuDiscoveryMatch:
    """A ranked Stage-0 menu/hotkey match or command-palette fallback."""

    item: MenuItemNode
    score: float
    match_kind: str  # "exact_hotkey" | "exact_path" | "token_fuzzy" | "command_palette"
    action_kind: str  # "hotkey" | "menu_path" | "command_palette"
    keys: tuple[str, ...] = ()
    command_palette_trigger: str | None = None
    cost_usd: float = 0.0
    execution_kind: str = "local_zero_cost"


@dataclass(frozen=True)
class MenuTreeSnapshot:
    """Immutable snapshot of a window's extracted menu tree."""

    hwnd: int | None
    window_title: str
    items: tuple[MenuItemNode, ...]
    extracted_via: str  # "win32_hmenu" | "uia_menubar" | "injected_tree" | "unavailable"
    latency_ms: float
    command_palette_triggers: tuple[str, ...]


def _canonicalize_hotkey_tokens(raw: str) -> tuple[str, ...]:
    """Parse an accelerator string into canonical lowercase key tokens."""
    if not raw or not isinstance(raw, str):
        return ()
    cleaned = raw.strip()
    if not cleaned:
        return ()

    # Handle explicit trailing '+' key (e.g. "Ctrl++" or "Ctrl+Shift++").
    trailing_plus = cleaned.endswith("++")
    if trailing_plus:
        cleaned = cleaned[:-2]

    parts = [part.strip() for part in re.split(r"\s*\+\s*|\s+-\s+", cleaned) if part.strip()]
    if trailing_plus:
        parts.append("plus")

    if not parts:
        return ()

    modifiers: list[str] = []
    keys: list[str] = []
    seen_mods: set[str] = set()

    for part in parts:
        low = part.lower().replace(" ", "")
        if low in _MODIFIER_ALIASES:
            mod = _MODIFIER_ALIASES[low]
            if mod not in seen_mods:
                seen_mods.add(mod)
                modifiers.append(mod)
        elif low in _KEY_ALIASES:
            keys.append(_KEY_ALIASES[low])
        else:
            keys.append(low)

    ordered_mods = [m for m in _MODIFIER_ORDER if m in seen_mods]
    return tuple(ordered_mods + keys)


def parse_hotkey_keys(hotkey: str | None) -> tuple[str, ...]:
    """Parse a hotkey string (e.g. ``'Ctrl+Shift+R'``) into key tokens ``('ctrl', 'shift', 'r')``."""
    if not hotkey:
        return ()
    return _canonicalize_hotkey_tokens(hotkey)


def normalize_hotkey(hotkey: str | None) -> str | None:
    """Normalize an accelerator string to canonical display form (e.g. ``'Ctrl+Shift+R'``)."""
    tokens = parse_hotkey_keys(hotkey)
    if not tokens:
        return None
    formatted: list[str] = []
    for tok in tokens:
        if tok in _DISPLAY_KEY_NAMES:
            formatted.append(_DISPLAY_KEY_NAMES[tok])
        elif re.fullmatch(r"f(?:[1-9]|1[0-9]|2[0-4])", tok) or len(tok) == 1:
            formatted.append(tok.upper())
        else:
            formatted.append(tok.capitalize())
    return "+".join(formatted)


def _looks_like_hotkey(text: str) -> bool:
    """Return True if ``text`` resembles a standalone keyboard shortcut."""
    stripped = text.strip()
    if not stripped or len(stripped) > 40:
        return False
    if "\n" in stripped:
        return False
    tokens = _canonicalize_hotkey_tokens(stripped)
    if not tokens:
        return False
    # Must contain a modifier + key, or be a single function key like F12.
    if len(tokens) == 1:
        return bool(re.fullmatch(r"f(?:[1-9]|1[0-9]|2[0-4])", tokens[0]))
    has_modifier = any(tok in _MODIFIER_ORDER for tok in tokens)
    has_non_modifier = any(tok not in _MODIFIER_ORDER for tok in tokens)
    return has_modifier and has_non_modifier


def parse_menu_label(raw: str) -> tuple[str, str | None]:
    """Split a raw Win32/UIA menu string into ``(clean_name, normalized_hotkey)``.

    Strips single ``&`` mnemonic markers while preserving escaped ``&&`` as a
    literal ``&``, and separates trailing ``\\tAccelerator`` suffixes.
    """
    if not raw:
        return ("", None)
    if "\t" in raw:
        label_part, accel_part = raw.split("\t", 1)
    else:
        label_part, accel_part = raw, ""

    unescaped = label_part.replace("&&", _AMP_PLACEHOLDER)
    stripped = unescaped.replace("&", "").replace(_AMP_PLACEHOLDER, "&").strip()
    hotkey = normalize_hotkey(accel_part) if accel_part.strip() else None
    return (stripped, hotkey)


def _normalize_text(text: str) -> str:
    """Lowercase, strip punctuation, and collapse whitespace for matching."""
    return " ".join(_TOKEN_RE.findall(text.lower()))


def _tokenize(text: str, *, drop_stop_words: bool = True) -> tuple[str, ...]:
    tokens = _TOKEN_RE.findall(text.lower())
    if not drop_stop_words:
        return tuple(tokens)
    filtered = [tok for tok in tokens if tok not in _STOP_WORDS]
    return tuple(filtered) if filtered else tuple(tokens)


def _coerce_bbox(raw: Any) -> tuple[int, int, int, int] | None:
    if raw is None:
        return None
    if isinstance(raw, (tuple, list)) and len(raw) == 4:
        try:
            return (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))
        except (TypeError, ValueError):
            return None
    if all(hasattr(raw, attr) for attr in ("left", "top", "right", "bottom")):
        try:
            return (int(raw.left), int(raw.top), int(raw.right), int(raw.bottom))
        except (TypeError, ValueError):
            return None
    return None


def _flatten_uia_tree(
    tree: Any,
    *,
    parent_path: tuple[str, ...] = (),
    out: list[MenuItemNode] | None = None,
) -> list[MenuItemNode]:
    """Flatten an injected or UIA-style tree into ``MenuItemNode`` entries."""
    items = out if out is not None else []
    if tree is None:
        return items

    if isinstance(tree, MenuItemNode):
        items.append(tree)
        return items

    if isinstance(tree, Sequence) and not isinstance(tree, (str, bytes)):
        for child in tree:
            _flatten_uia_tree(child, parent_path=parent_path, out=items)
        return items

    if isinstance(tree, Mapping):
        raw_name = str(tree.get("name") or tree.get("title") or "")
        clean_name, parsed_hk = parse_menu_label(raw_name)
        raw_hk = tree.get("hotkey") or tree.get("accelerator_key") or tree.get("shortcut")
        hotkey = normalize_hotkey(str(raw_hk)) if raw_hk else parsed_hk
        enabled = bool(tree.get("enabled", tree.get("is_enabled", True)))
        control_type = str(tree.get("control_type") or "MenuItem")
        automation_id_raw = tree.get("automation_id")
        automation_id = str(automation_id_raw) if automation_id_raw is not None else None
        bbox = _coerce_bbox(tree.get("bbox_px") or tree.get("bounding_rectangle"))
        children = tree.get("children") or tree.get("items") or ()
        raw_path = tree.get("path")
        if isinstance(raw_path, Sequence) and not isinstance(raw_path, (str, bytes)):
            node_path = tuple(str(p) for p in raw_path if str(p))
        elif clean_name:
            node_path = parent_path + (clean_name,)
        else:
            node_path = parent_path

        if clean_name and (not children or hotkey):
            items.append(
                MenuItemNode(
                    name=clean_name,
                    path=node_path,
                    hotkey=hotkey,
                    enabled=enabled,
                    control_type=control_type,
                    automation_id=automation_id,
                    bbox_px=bbox,
                )
            )
        if children:
            _flatten_uia_tree(children, parent_path=node_path, out=items)
        return items

    # Generic object (e.g. uiautomation control wrapper).
    raw_name = str(getattr(tree, "Name", None) or getattr(tree, "name", "") or "")
    clean_name, parsed_hk = parse_menu_label(raw_name)
    raw_hk = (
        getattr(tree, "AcceleratorKey", None)
        or getattr(tree, "hotkey", None)
        or getattr(tree, "accelerator_key", None)
    )
    hotkey = normalize_hotkey(str(raw_hk)) if raw_hk else parsed_hk
    enabled = bool(getattr(tree, "IsEnabled", getattr(tree, "enabled", True)))
    control_type = str(getattr(tree, "ControlTypeName", None) or getattr(tree, "control_type", "MenuItem"))
    automation_id_raw = getattr(tree, "AutomationId", None) or getattr(tree, "automation_id", None)
    automation_id = str(automation_id_raw) if automation_id_raw else None
    bbox = _coerce_bbox(getattr(tree, "BoundingRectangle", None) or getattr(tree, "bbox_px", None))
    node_path = parent_path + (clean_name,) if clean_name else parent_path

    children_attr = getattr(tree, "GetChildren", None)
    if callable(children_attr):
        try:
            children = list(children_attr())
        except (OSError, RuntimeError, TypeError, ValueError, AttributeError) as exc:
            logger.debug("GetChildren failed while flattening UIA menu node: %s", exc)
            children = []
    else:
        children = getattr(tree, "children", ()) or ()

    if clean_name and (not children or hotkey):
        items.append(
            MenuItemNode(
                name=clean_name,
                path=node_path,
                hotkey=hotkey,
                enabled=enabled,
                control_type=control_type,
                automation_id=automation_id,
                bbox_px=bbox,
            )
        )
    if children:
        _flatten_uia_tree(children, parent_path=node_path, out=items)
    return items


def _win32_get_window_title(user32: Any, hwnd: int) -> str:
    try:
        length = int(user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value or ""
    except (OSError, ctypes.ArgumentError, TypeError, ValueError) as exc:
        logger.debug("GetWindowTextW failed for hwnd=%s: %s", hwnd, exc)
        return ""


def _win32_walk_hmenu(
    user32: Any,
    hmenu: int,
    *,
    parent_path: tuple[str, ...],
    visited: set[int],
    out: list[MenuItemNode],
    max_depth: int,
    depth: int = 0,
) -> None:
    if not hmenu or hmenu in visited or depth > max_depth:
        return
    visited.add(hmenu)

    try:
        count = int(user32.GetMenuItemCount(hmenu))
    except (OSError, ctypes.ArgumentError, TypeError, ValueError) as exc:
        logger.debug("GetMenuItemCount failed for hmenu=%s: %s", hmenu, exc)
        return
    if count <= 0:
        return

    buf = ctypes.create_unicode_buffer(512)
    for pos in range(count):
        try:
            state = int(user32.GetMenuState(hmenu, pos, _MF_BYPOSITION))
        except (OSError, ctypes.ArgumentError, TypeError, ValueError) as exc:
            logger.debug("GetMenuState failed for hmenu=%s pos=%s: %s", hmenu, pos, exc)
            continue
        if state == _INVALID_MENU_STATE or (state & _MF_SEPARATOR):
            continue

        enabled = not bool(state & (_MF_GRAYED | _MF_DISABLED))
        try:
            str_len = int(user32.GetMenuStringW(hmenu, pos, buf, len(buf), _MF_BYPOSITION))
        except (OSError, ctypes.ArgumentError, TypeError, ValueError) as exc:
            logger.debug("GetMenuStringW failed for hmenu=%s pos=%s: %s", hmenu, pos, exc)
            continue
        if str_len <= 0:
            continue

        clean_name, hotkey = parse_menu_label(buf.value)
        if not clean_name:
            continue

        node_path = parent_path + (clean_name,)
        sub_hmenu = 0
        if state & _MF_POPUP:
            try:
                sub_hmenu = int(user32.GetSubMenu(hmenu, pos) or 0)
            except (OSError, ctypes.ArgumentError, TypeError, ValueError) as exc:
                logger.debug("GetSubMenu failed for hmenu=%s pos=%s: %s", hmenu, pos, exc)
                sub_hmenu = 0

        if sub_hmenu:
            _win32_walk_hmenu(
                user32,
                sub_hmenu,
                parent_path=node_path,
                visited=visited,
                out=out,
                max_depth=max_depth,
                depth=depth + 1,
            )
        else:
            out.append(
                MenuItemNode(
                    name=clean_name,
                    path=node_path,
                    hotkey=hotkey,
                    enabled=enabled,
                    control_type="MenuItem",
                )
            )


def _extract_win32_hmenu(hwnd: int, *, max_depth: int = 12) -> tuple[str, list[MenuItemNode]]:
    """Extract menu items from a Win32 ``HWND`` via ``user32.GetMenu``."""
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    user32.GetMenu.argtypes = [wintypes.HWND]
    user32.GetMenu.restype = wintypes.HMENU
    user32.GetSubMenu.argtypes = [wintypes.HMENU, ctypes.c_int]
    user32.GetSubMenu.restype = wintypes.HMENU
    user32.GetMenuItemCount.argtypes = [wintypes.HMENU]
    user32.GetMenuItemCount.restype = ctypes.c_int
    user32.GetMenuState.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
    user32.GetMenuState.restype = wintypes.UINT
    user32.GetMenuStringW.argtypes = [
        wintypes.HMENU,
        wintypes.UINT,
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.GetMenuStringW.restype = ctypes.c_int
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    window_title = _win32_get_window_title(user32, hwnd)
    root_hmenu = int(user32.GetMenu(hwnd) or 0)
    if not root_hmenu:
        return (window_title, [])

    items: list[MenuItemNode] = []
    _win32_walk_hmenu(
        user32,
        root_hmenu,
        parent_path=(),
        visited=set(),
        out=items,
        max_depth=max_depth,
    )
    return (window_title, items)


def _extract_uia_menubar(hwnd: int) -> tuple[str, list[MenuItemNode]]:
    """Best-effort UIA MenuBar extraction when ``uiautomation`` is installed."""
    try:
        import uiautomation as auto  # type: ignore[import-not-found]
    except ImportError:
        return ("", [])

    try:
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return ("", [])
        title = str(getattr(root, "Name", "") or "")
        menubar = root.MenuBarControl(searchDepth=4)
        if menubar is None or not menubar.Exists(0, 0):
            return (title, [])
        items = _flatten_uia_tree(menubar.GetChildren())
        return (title, items)
    except (OSError, RuntimeError, AttributeError, TypeError, ValueError) as exc:
        logger.debug("UIA MenuBar extraction failed for hwnd=%s: %s", hwnd, exc)
        return ("", [])


def extract_menu_tree(
    hwnd: int | None = None,
    *,
    window_title: str = "",
    uia_tree: Any = None,
    menu_provider: Callable[..., Any] | None = None,
    allow_uia: bool = True,
    command_palette_triggers: Sequence[str] = DEFAULT_COMMAND_PALETTE_TRIGGERS,
    max_depth: int = 12,
) -> MenuTreeSnapshot:
    """Extract a ``MenuTreeSnapshot`` using Win32 HMENU, UIA, or injected providers.

    On non-Windows platforms without an injected provider/tree, returns an
    empty snapshot with ``extracted_via="unavailable"``.
    """
    t0 = time.perf_counter()
    triggers = tuple(
        normalized
        for trig in command_palette_triggers
        if (normalized := normalize_hotkey(trig)) is not None
    )

    if menu_provider is not None:
        try:
            provided = menu_provider(hwnd) if hwnd is not None else menu_provider()
        except TypeError:
            provided = menu_provider()
        if isinstance(provided, MenuTreeSnapshot):
            latency_ms = (time.perf_counter() - t0) * 1000.0
            return MenuTreeSnapshot(
                hwnd=provided.hwnd if provided.hwnd is not None else hwnd,
                window_title=provided.window_title or window_title,
                items=provided.items,
                extracted_via=provided.extracted_via or "injected_tree",
                latency_ms=latency_ms,
                command_palette_triggers=provided.command_palette_triggers or triggers,
            )
        items = tuple(_flatten_uia_tree(provided))
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return MenuTreeSnapshot(
            hwnd=hwnd,
            window_title=window_title,
            items=items,
            extracted_via="injected_tree",
            latency_ms=latency_ms,
            command_palette_triggers=triggers,
        )

    if uia_tree is not None:
        items = tuple(_flatten_uia_tree(uia_tree))
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return MenuTreeSnapshot(
            hwnd=hwnd,
            window_title=window_title,
            items=items,
            extracted_via="injected_tree",
            latency_ms=latency_ms,
            command_palette_triggers=triggers,
        )

    if sys.platform != "win32" or hwnd is None:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return MenuTreeSnapshot(
            hwnd=hwnd,
            window_title=window_title,
            items=(),
            extracted_via="unavailable",
            latency_ms=latency_ms,
            command_palette_triggers=triggers,
        )

    resolved_title, win32_items = _extract_win32_hmenu(int(hwnd), max_depth=max_depth)
    if win32_items:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return MenuTreeSnapshot(
            hwnd=hwnd,
            window_title=window_title or resolved_title,
            items=tuple(win32_items),
            extracted_via="win32_hmenu",
            latency_ms=latency_ms,
            command_palette_triggers=triggers,
        )

    if allow_uia:
        uia_title, uia_items = _extract_uia_menubar(int(hwnd))
        if uia_items:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            return MenuTreeSnapshot(
                hwnd=hwnd,
                window_title=window_title or resolved_title or uia_title,
                items=tuple(uia_items),
                extracted_via="uia_menubar",
                latency_ms=latency_ms,
                command_palette_triggers=triggers,
            )

    latency_ms = (time.perf_counter() - t0) * 1000.0
    return MenuTreeSnapshot(
        hwnd=hwnd,
        window_title=window_title or resolved_title,
        items=(),
        extracted_via="unavailable",
        latency_ms=latency_ms,
        command_palette_triggers=triggers,
    )


def _score_item(
    intent: str,
    intent_norm: str,
    intent_tokens: tuple[str, ...],
    intent_keys: tuple[str, ...],
    item: MenuItemNode,
) -> MenuDiscoveryMatch | None:
    """Compute a deterministic match score between ``intent`` and ``item``."""
    item_keys = parse_hotkey_keys(item.hotkey)
    action_kind = "hotkey" if item_keys else "menu_path"

    # 1. Exact normalized hotkey match.
    if intent_keys and item_keys and intent_keys == item_keys:
        return MenuDiscoveryMatch(
            item=item,
            score=1.0,
            match_kind="exact_hotkey",
            action_kind="hotkey",
            keys=item_keys,
        )

    name_norm = _normalize_text(item.name)
    path_text = " > ".join(item.path) if item.path else item.name
    path_norm = _normalize_text(path_text)

    if not intent_norm or (not name_norm and not path_norm):
        return None

    # 2. Exact normalized name or full path match.
    if intent_norm == path_norm or intent_norm == name_norm:
        return MenuDiscoveryMatch(
            item=item,
            score=0.98,
            match_kind="exact_path",
            action_kind=action_kind,
            keys=item_keys,
        )

    # 3. Token overlap + prefix/substring + SequenceMatcher similarity.
    name_tokens = _tokenize(item.name)
    path_tokens = _tokenize(path_text)
    query_set = set(intent_tokens)
    name_set = set(name_tokens)
    path_set = set(path_tokens)

    if not query_set:
        return None

    name_overlap = len(query_set & name_set) / len(query_set) if query_set else 0.0
    path_overlap = len(query_set & path_set) / len(query_set) if query_set else 0.0
    jaccard_name = (
        len(query_set & name_set) / len(query_set | name_set)
        if (query_set | name_set)
        else 0.0
    )

    seq_name = difflib.SequenceMatcher(None, intent_norm, name_norm).ratio() if name_norm else 0.0
    seq_path = difflib.SequenceMatcher(None, intent_norm, path_norm).ratio() if path_norm else 0.0
    seq_best = max(seq_name, seq_path)

    substring_boost = 0.0
    if intent_norm in name_norm:
        substring_boost = 0.22
    elif name_norm and name_norm in intent_norm:
        substring_boost = 0.16
    elif intent_norm in path_norm:
        substring_boost = 0.14
    elif any(
        any(nt.startswith(qt) or qt.startswith(nt) for nt in name_tokens if len(nt) >= 3)
        for qt in query_set
        if len(qt) >= 3
    ):
        substring_boost = 0.08

    base_score = (
        0.38 * max(name_overlap, 0.9 * path_overlap)
        + 0.22 * jaccard_name
        + 0.30 * seq_best
        + substring_boost
    )
    score = round(min(0.96, max(0.0, base_score)), 4)
    if score <= 0.0:
        return None

    return MenuDiscoveryMatch(
        item=item,
        score=score,
        match_kind="token_fuzzy",
        action_kind=action_kind,
        keys=item_keys,
    )


class MenuHotkeyDiscovery:
    """Zero-cost universal Stage-0 menu and hotkey resolver."""

    def __init__(
        self,
        *,
        command_palette_triggers: Sequence[str] = DEFAULT_COMMAND_PALETTE_TRIGGERS,
        default_threshold: float = 0.45,
        allow_uia: bool = True,
        menu_provider: Callable[..., Any] | None = None,
    ) -> None:
        normalized_triggers = tuple(
            norm
            for trig in command_palette_triggers
            if (norm := normalize_hotkey(trig)) is not None
        )
        self.command_palette_triggers: tuple[str, ...] = (
            normalized_triggers or DEFAULT_COMMAND_PALETTE_TRIGGERS
        )
        self.default_threshold = float(default_threshold)
        self.allow_uia = bool(allow_uia)
        self.menu_provider = menu_provider

    def extract(
        self,
        hwnd: int | None = None,
        *,
        window_title: str = "",
        uia_tree: Any = None,
        menu_provider: Callable[..., Any] | None = None,
    ) -> MenuTreeSnapshot:
        """Extract a ``MenuTreeSnapshot`` using this instance's defaults."""
        return extract_menu_tree(
            hwnd,
            window_title=window_title,
            uia_tree=uia_tree,
            menu_provider=menu_provider if menu_provider is not None else self.menu_provider,
            allow_uia=self.allow_uia,
            command_palette_triggers=self.command_palette_triggers,
        )

    def match_intent(
        self,
        intent: str,
        snapshot: MenuTreeSnapshot | Sequence[MenuItemNode],
        *,
        min_score: float | None = None,
        top_k: int | None = None,
        include_disabled: bool = False,
    ) -> list[MenuDiscoveryMatch]:
        """Rank menu items against a natural-language action intent or hotkey."""
        if not intent or not intent.strip():
            return []

        items = snapshot.items if isinstance(snapshot, MenuTreeSnapshot) else tuple(snapshot)
        threshold = self.default_threshold if min_score is None else float(min_score)
        intent_norm = _normalize_text(intent)
        intent_tokens = _tokenize(intent)
        intent_keys = parse_hotkey_keys(intent) if _looks_like_hotkey(intent) else ()

        matches: list[MenuDiscoveryMatch] = []
        for item in items:
            if not include_disabled and not item.enabled:
                continue
            hit = _score_item(intent, intent_norm, intent_tokens, intent_keys, item)
            if hit is not None and hit.score >= threshold:
                matches.append(hit)

        matches.sort(
            key=lambda m: (
                -m.score,
                0 if m.action_kind == "hotkey" else 1,
                len(m.item.path),
                m.item.name.lower(),
            )
        )
        if top_k is not None:
            return matches[: max(0, int(top_k))]
        return matches

    def resolve(
        self,
        intent: str,
        target: MenuTreeSnapshot | Sequence[MenuItemNode] | int | None = None,
        *,
        min_score: float | None = None,
        allow_command_palette: bool = True,
        include_disabled: bool = False,
        uia_tree: Any = None,
    ) -> MenuDiscoveryMatch | None:
        """Resolve ``intent`` to the best Stage-0 action or command-palette fallback."""
        if isinstance(target, MenuTreeSnapshot):
            snapshot = target
        elif isinstance(target, Sequence) and not isinstance(target, (str, bytes)):
            snapshot = MenuTreeSnapshot(
                hwnd=None,
                window_title="",
                items=tuple(target),
                extracted_via="injected_tree",
                latency_ms=0.0,
                command_palette_triggers=self.command_palette_triggers,
            )
        else:
            hwnd = int(target) if target is not None else None
            snapshot = self.extract(hwnd, uia_tree=uia_tree)

        ranked = self.match_intent(
            intent,
            snapshot,
            min_score=min_score,
            top_k=1,
            include_disabled=include_disabled,
        )
        if ranked:
            return ranked[0]

        if not allow_command_palette:
            return None

        triggers = snapshot.command_palette_triggers or self.command_palette_triggers
        if not triggers:
            return None
        primary_trigger = triggers[0]
        return MenuDiscoveryMatch(
            item=MenuItemNode(
                name=f"Command Palette ({primary_trigger})",
                path=("Command Palette",),
                hotkey=primary_trigger,
                enabled=True,
                control_type="CommandPalette",
            ),
            score=0.0,
            match_kind="command_palette",
            action_kind="command_palette",
            keys=parse_hotkey_keys(primary_trigger),
            command_palette_trigger=primary_trigger,
        )
