"""Cross-OS keybinding and accelerator normalization for semantic GUI primitives."""

from __future__ import annotations

import sys

__all__ = [
    "SEMANTIC_ACCELERATORS",
    "normalize_hotkey",
    "normalize_os_name",
    "parse_hotkey_tokens",
    "resolve_accelerator",
]

_OS_ALIASES: dict[str, str] = {
    "win": "windows",
    "win32": "windows",
    "windows": "windows",
    "nt": "windows",
    "darwin": "macos",
    "mac": "macos",
    "macos": "macos",
    "osx": "macos",
    "linux": "linux",
    "linux2": "linux",
    "posix": "linux",
    "x11": "linux",
    "wayland": "linux",
}

_PRIMARY_TOKENS: frozenset[str] = frozenset({"primary", "accel", "cmdorctrl"})
_CTRL_TOKENS: frozenset[str] = frozenset({"ctrl", "control", "ctl"})
_CMD_TOKENS: frozenset[str] = frozenset({"cmd", "command", "meta", "super"})
_ALT_TOKENS: frozenset[str] = frozenset({"alt", "option", "opt"})
_SHIFT_TOKENS: frozenset[str] = frozenset({"shift", "shft"})
_WIN_TOKENS: frozenset[str] = frozenset({"win", "windows"})

_KEY_DISPLAY: dict[str, str] = {
    "esc": "Esc",
    "escape": "Esc",
    "enter": "Enter",
    "return": "Enter",
    "ret": "Enter",
    "tab": "Tab",
    "space": "Space",
    "spacebar": "Space",
    "backspace": "Backspace",
    "bs": "Backspace",
    "bksp": "Backspace",
    "delete": "Delete",
    "del": "Delete",
    "insert": "Insert",
    "ins": "Insert",
    "home": "Home",
    "end": "End",
    "pageup": "PageUp",
    "pgup": "PageUp",
    "pagedown": "PageDown",
    "pgdn": "PageDown",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "plus": "Plus",
    "minus": "Minus",
}

SEMANTIC_ACCELERATORS: dict[str, dict[str, str]] = {
    "copy": {"windows": "Ctrl+C", "linux": "Ctrl+C", "macos": "Cmd+C"},
    "paste": {"windows": "Ctrl+V", "linux": "Ctrl+V", "macos": "Cmd+V"},
    "cut": {"windows": "Ctrl+X", "linux": "Ctrl+X", "macos": "Cmd+X"},
    "select_all": {"windows": "Ctrl+A", "linux": "Ctrl+A", "macos": "Cmd+A"},
    "save": {"windows": "Ctrl+S", "linux": "Ctrl+S", "macos": "Cmd+S"},
    "undo": {"windows": "Ctrl+Z", "linux": "Ctrl+Z", "macos": "Cmd+Z"},
    "redo": {
        "windows": "Ctrl+Y",
        "linux": "Ctrl+Shift+Z",
        "macos": "Cmd+Shift+Z",
    },
    "find": {"windows": "Ctrl+F", "linux": "Ctrl+F", "macos": "Cmd+F"},
    "command_palette": {
        "windows": "Ctrl+Shift+P",
        "linux": "Ctrl+Shift+P",
        "macos": "Cmd+Shift+P",
    },
    "quick_open": {"windows": "Ctrl+K", "linux": "Ctrl+K", "macos": "Cmd+K"},
    "next_tab": {
        "windows": "Ctrl+Tab",
        "linux": "Ctrl+Tab",
        "macos": "Ctrl+Tab",
    },
    "prev_tab": {
        "windows": "Ctrl+Shift+Tab",
        "linux": "Ctrl+Shift+Tab",
        "macos": "Ctrl+Shift+Tab",
    },
    "new_tab": {"windows": "Ctrl+T", "linux": "Ctrl+T", "macos": "Cmd+T"},
    "close_tab": {"windows": "Ctrl+W", "linux": "Ctrl+W", "macos": "Cmd+W"},
    "close_window": {
        "windows": "Alt+F4",
        "linux": "Alt+F4",
        "macos": "Cmd+Q",
    },
    "focus_address_bar": {
        "windows": "Ctrl+L",
        "linux": "Ctrl+L",
        "macos": "Cmd+L",
    },
    "submit": {"windows": "Enter", "linux": "Enter", "macos": "Enter"},
}


def normalize_os_name(os_name: str | None = None) -> str:
    """Normalize an OS or platform string to ``windows``, ``macos``, or ``linux``."""
    raw = (os_name if os_name is not None else sys.platform).strip().lower()
    if raw in _OS_ALIASES:
        return _OS_ALIASES[raw]
    if raw.startswith("win"):
        return "windows"
    if raw.startswith(("darwin", "mac")):
        return "macos"
    if raw.startswith("linux"):
        return "linux"
    return raw or "linux"


def _canonical_key(token: str) -> str:
    low = token.strip().lower()
    if low in _KEY_DISPLAY:
        return _KEY_DISPLAY[low]
    if len(low) == 1:
        return low.upper()
    if low.startswith("f") and low[1:].isdigit():
        return low.upper()
    return token.strip()


def parse_hotkey_tokens(chord: str, *, os_name: str | None = None) -> list[str]:
    """Parse and normalize a key chord into ordered OS-native tokens."""
    if not chord or not isinstance(chord, str):
        return []
    target_os = normalize_os_name(os_name)
    is_mac = target_os == "macos"

    raw_parts = [part.strip() for part in chord.replace("-", "+").split("+") if part.strip()]
    modifiers: list[str] = []
    keys: list[str] = []

    def _add_mod(mod: str) -> None:
        if mod not in modifiers:
            modifiers.append(mod)

    for part in raw_parts:
        low = part.lower()
        if low in _PRIMARY_TOKENS:
            _add_mod("Cmd" if is_mac else "Ctrl")
        elif low in _CTRL_TOKENS:
            _add_mod("Cmd" if is_mac and "tab" not in [p.lower() for p in raw_parts] else "Ctrl")
        elif low in _CMD_TOKENS:
            _add_mod("Cmd" if is_mac else "Ctrl")
        elif low in _ALT_TOKENS:
            _add_mod("Option" if is_mac else "Alt")
        elif low in _SHIFT_TOKENS:
            _add_mod("Shift")
        elif low in _WIN_TOKENS:
            _add_mod("Cmd" if is_mac else "Win")
        else:
            keys.append(_canonical_key(part))

    order = (
        ("Cmd", "Ctrl", "Option", "Shift")
        if is_mac
        else ("Ctrl", "Alt", "Shift", "Win")
    )
    ordered_mods = [m for m in order if m in modifiers]
    return [*ordered_mods, *keys]


def normalize_hotkey(chord: str, *, os_name: str | None = None) -> str:
    """Translate a canonical or OS-specific hotkey chord into the target OS chord."""
    tokens = parse_hotkey_tokens(chord, os_name=os_name)
    return "+".join(tokens)


def resolve_accelerator(semantic_action: str, *, os_name: str | None = None) -> str:
    """Resolve a named semantic action (e.g. ``copy``, ``command_palette``) to an OS chord."""
    target_os = normalize_os_name(os_name)
    key = semantic_action.strip().lower().replace("-", "_").replace(" ", "_")
    mapping = SEMANTIC_ACCELERATORS.get(key)
    if mapping is None:
        return normalize_hotkey(semantic_action, os_name=target_os)
    return mapping.get(target_os, mapping["linux"])
