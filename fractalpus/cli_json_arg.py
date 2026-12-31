"""Quote-proof CLI JSON argument parsing (Windows PowerShell 5.1 resilient).

Provides:
- ``parse_kv_pairs(pairs)``: parse repeatable ``key=value`` strings with dot-path
  nesting (``a.b.c=true``) and auto-typing (bool, null, int, float, JSON array/object,
  PS5.1 quote-stripped JSON, fallback ``str``).
- ``parse_ps51_json(raw)``: parse standard JSON first, falling back to a
  deterministic recursive-descent parser for PowerShell 5.1 quote-stripped JSON
  such as ``{mode:auto,onboarded:true,gear:cruise}``.
- ``load_json_arg(raw, json_file, json_b64, set_pairs)``: unify ``--json-patch``,
  ``--json-file``, ``--json-b64``, and repeatable ``--set KEY=VALUE`` overrides.
"""

from __future__ import annotations

import base64
import binascii
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_JSON_WS = " \t\r\n"


def deep_merge_dicts(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``overlay`` into a shallow copy of ``base``."""
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge_dicts(merged[key], value)
        else:
            merged[key] = value
    return merged


def _set_nested_path(target: dict[str, Any], segments: list[str], value: Any) -> None:
    """Set ``value`` at dotted ``segments`` inside ``target``, creating intermediate dicts."""
    cur = target
    for seg in segments[:-1]:
        existing = cur.get(seg)
        if not isinstance(existing, dict):
            existing = {}
            cur[seg] = existing
        cur = existing
    cur[segments[-1]] = value


def _parse_scalar_token(raw: str) -> Any:
    """Convert an unquoted scalar token to bool, None, int, float, or str."""
    text = raw.strip()
    lowered = text.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered == "null":
        return None
    if text:
        try:
            return int(text)
        except ValueError:
            pass
        try:
            return float(text)
        except ValueError:
            pass
    return text


class _PS51JsonParser:
    """Deterministic recursive-descent parser for quote-stripped PS5.1 JSON."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.n = len(text)
        self.pos = 0

    def _skip_ws(self) -> None:
        while self.pos < self.n and self.text[self.pos] in _JSON_WS:
            self.pos += 1

    def parse(self) -> Any:
        self._skip_ws()
        if self.pos >= self.n:
            raise ValueError("empty JSON input")
        value = self._parse_value()
        self._skip_ws()
        if self.pos < self.n:
            snippet = self.text[self.pos : self.pos + 24]
            raise ValueError(f"unexpected trailing content at position {self.pos}: {snippet!r}")
        return value

    def _parse_value(self) -> Any:
        self._skip_ws()
        if self.pos >= self.n:
            raise ValueError("unexpected end of JSON input")
        ch = self.text[self.pos]
        if ch == "{":
            return self._parse_object()
        if ch == "[":
            return self._parse_array()
        if ch in ('"', "'"):
            return self._parse_quoted_string(ch)
        return self._parse_unquoted_scalar(stop_chars=",}]")

    def _parse_quoted_string(self, quote: str) -> str:
        self.pos += 1  # skip opening quote
        out: list[str] = []
        while self.pos < self.n:
            ch = self.text[self.pos]
            self.pos += 1
            if ch == "\\":
                if self.pos >= self.n:
                    raise ValueError("unterminated escape sequence in string")
                esc = self.text[self.pos]
                self.pos += 1
                escape_map = {
                    '"': '"',
                    "'": "'",
                    "\\": "\\",
                    "/": "/",
                    "b": "\b",
                    "f": "\f",
                    "n": "\n",
                    "r": "\r",
                    "t": "\t",
                }
                if esc in escape_map:
                    out.append(escape_map[esc])
                elif esc == "u":
                    hex_digits = self.text[self.pos : self.pos + 4]
                    if len(hex_digits) != 4:
                        raise ValueError("invalid \\u escape sequence in string")
                    try:
                        out.append(chr(int(hex_digits, 16)))
                    except ValueError as exc:
                        raise ValueError(f"invalid \\u escape sequence: \\u{hex_digits}") from exc
                    self.pos += 4
                else:
                    raise ValueError(f"invalid escape sequence: \\{esc}")
            elif ch == quote:
                return "".join(out)
            else:
                out.append(ch)
        raise ValueError("unterminated quoted string")

    def _parse_unquoted_key(self) -> str:
        self._skip_ws()
        if self.pos >= self.n:
            raise ValueError("expected object key, reached end of input")
        if self.text[self.pos] in ('"', "'"):
            return self._parse_quoted_string(self.text[self.pos])
        start = self.pos
        while self.pos < self.n and self.text[self.pos] not in ":{}[],":
            self.pos += 1
        key = self.text[start : self.pos].strip()
        if not key:
            raise ValueError(f"expected object key at position {start}")
        return key

    def _parse_unquoted_scalar(self, *, stop_chars: str) -> Any:
        start = self.pos
        while self.pos < self.n and self.text[self.pos] not in stop_chars:
            ch = self.text[self.pos]
            if ch in "{[":
                raise ValueError(f"unexpected {ch!r} inside scalar at position {self.pos}")
            self.pos += 1
        raw = self.text[start : self.pos].strip()
        if not raw:
            raise ValueError(f"expected value at position {start}")
        return _parse_scalar_token(raw)

    def _parse_object(self) -> dict[str, Any]:
        self.pos += 1  # skip '{'
        obj: dict[str, Any] = {}
        self._skip_ws()
        if self.pos < self.n and self.text[self.pos] == "}":
            self.pos += 1
            return obj
        while True:
            self._skip_ws()
            key = self._parse_unquoted_key()
            self._skip_ws()
            if self.pos >= self.n or self.text[self.pos] != ":":
                raise ValueError(f"expected ':' after key {key!r} at position {self.pos}")
            self.pos += 1  # skip ':'
            value = self._parse_value()
            obj[key] = value
            self._skip_ws()
            if self.pos >= self.n:
                raise ValueError("unterminated object: expected ',' or '}'")
            ch = self.text[self.pos]
            if ch == ",":
                self.pos += 1
                self._skip_ws()
                if self.pos < self.n and self.text[self.pos] == "}":
                    self.pos += 1
                    return obj
                continue
            if ch == "}":
                self.pos += 1
                return obj
            raise ValueError(f"expected ',' or '}}' in object at position {self.pos}, got {ch!r}")

    def _parse_array(self) -> list[Any]:
        self.pos += 1  # skip '['
        items: list[Any] = []
        self._skip_ws()
        if self.pos < self.n and self.text[self.pos] == "]":
            self.pos += 1
            return items
        while True:
            self._skip_ws()
            value = self._parse_value()
            items.append(value)
            self._skip_ws()
            if self.pos >= self.n:
                raise ValueError("unterminated array: expected ',' or ']'")
            ch = self.text[self.pos]
            if ch == ",":
                self.pos += 1
                self._skip_ws()
                if self.pos < self.n and self.text[self.pos] == "]":
                    self.pos += 1
                    return items
                continue
            if ch == "]":
                self.pos += 1
                return items
            raise ValueError(f"expected ',' or ']' in array at position {self.pos}, got {ch!r}")


def parse_ps51_json(raw: str) -> Any:
    """Parse standard JSON or PowerShell 5.1 quote-stripped JSON.

    Raises ``ValueError`` with an actionable message if the input is malformed.
    """
    if not isinstance(raw, str):
        raise TypeError(f"expected string JSON input, got {type(raw).__name__}")
    text = raw.strip()
    if not text:
        raise ValueError("JSON input is empty")
    try:
        return json.loads(text)
    except json.JSONDecodeError as std_exc:
        if text[0] not in "{[":
            raise ValueError(
                f"invalid JSON: {std_exc} "
                "(tip: on PowerShell 5.1, use --set key=value, --json-file <path>, or --json-b64 <b64>)"
            ) from std_exc
        try:
            return _PS51JsonParser(text).parse()
        except ValueError as ps_exc:
            raise ValueError(
                f"invalid JSON (standard error: {std_exc}; PS5.1 fallback error: {ps_exc}). "
                "Use --set key=value, --json-file <path>, or --json-b64 <b64>."
            ) from ps_exc


def coerce_cli_value(raw: str) -> Any:
    """Auto-type a CLI value string (bool, null, int, float, JSON/PS5.1 obj/array, or str)."""
    text = raw.strip()
    if not text:
        return ""
    lowered = text.lower()
    if lowered in ("true", "false", "null"):
        return json.loads(lowered)
    if text[0] in "[{":
        try:
            return parse_ps51_json(text)
        except ValueError:
            return raw
    if text[0] == '"':
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return raw
    if text[0].isdigit() or (text[0] == "-" and len(text) > 1 and text[1].isdigit()):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return raw
    return raw


def parse_kv_pairs(pairs: Sequence[str]) -> dict[str, Any]:
    """Parse repeatable ``key=value`` strings into a nested dict with auto-typing."""
    result: dict[str, Any] = {}
    for item in pairs:
        if "=" not in item:
            raise ValueError(f"invalid --set {item!r}: expected KEY=VALUE")
        raw_key, raw_val = item.split("=", 1)
        key = raw_key.strip()
        if not key:
            raise ValueError(f"invalid --set {item!r}: key cannot be empty")
        segments = [seg.strip() for seg in key.split(".")]
        if any(not seg for seg in segments):
            raise ValueError(f"invalid --set {item!r}: empty path segment in {key!r}")
        _set_nested_path(result, segments, coerce_cli_value(raw_val))
    return result


def load_json_arg(
    raw: str | None = None,
    json_file: str | None = None,
    json_b64: str | None = None,
    set_pairs: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Load and merge a JSON object from file, base64, raw string, and ``--set`` pairs.

    Precedence (lowest to highest): ``json_file`` -> ``json_b64`` -> ``raw`` -> ``set_pairs``.
    Raises ``ValueError`` with an actionable message on malformed input or non-object JSON.
    """
    merged: dict[str, Any] = {}

    if json_file:
        try:
            if json_file == "-":
                file_text = sys.stdin.read()
            else:
                file_text = Path(json_file).read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise ValueError(f"failed to read --json-file {json_file!r}: {exc}") from exc
        parsed_file = parse_ps51_json(file_text)
        if not isinstance(parsed_file, dict):
            raise ValueError(
                f"--json-file {json_file!r} must contain a JSON object, got {type(parsed_file).__name__}"
            )
        merged = deep_merge_dicts(merged, parsed_file)

    if json_b64:
        try:
            decoded_bytes = base64.b64decode(json_b64, validate=True)
            decoded_text = decoded_bytes.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"invalid --json-b64 payload: {exc}") from exc
        parsed_b64 = parse_ps51_json(decoded_text)
        if not isinstance(parsed_b64, dict):
            raise ValueError(
                f"--json-b64 must decode to a JSON object, got {type(parsed_b64).__name__}"
            )
        merged = deep_merge_dicts(merged, parsed_b64)

    if raw is not None and raw != "":
        parsed_raw = parse_ps51_json(raw)
        if not isinstance(parsed_raw, dict):
            raise ValueError(
                f"JSON argument must be an object, got {type(parsed_raw).__name__}"
            )
        merged = deep_merge_dicts(merged, parsed_raw)

    if set_pairs:
        overrides = parse_kv_pairs(set_pairs)
        merged = deep_merge_dicts(merged, overrides)

    return merged
