"""Strict JSON loaders and normalization helpers for A/B diff assertions/journeys."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.visual_cells.ab_constants import (
    _ALLOWED_ASSERTION_KEYS,
    _ALLOWED_CHECK_NAMES,
    _ALLOWED_TOP_LEVEL_KEYS,
    _SUPPORTED_JOURNEY_ACTIONS,
    DEFAULT_JOURNEY,
)


def _no_duplicate_keys_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key {key!r} is not allowed")
        obj[key] = value
    return obj


def _extract_session_errors(events: Sequence[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Extract (console_errors, network_errors) from CDP event dicts for one session."""
    console_errors: list[str] = []
    network_errors: list[str] = []
    for evt in events:
        method = evt.get("method")
        params = evt.get("params") if isinstance(evt.get("params"), dict) else {}
        if method == "Runtime.consoleAPICalled":
            if params.get("type") == "error":
                args = params.get("args") or []
                parts = [
                    str(a.get("value") if "value" in a else a.get("description", ""))
                    for a in args
                    if isinstance(a, dict)
                ]
                msg = " ".join(p for p in parts if p).strip() or "console.error"
                console_errors.append(msg)
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") if isinstance(params.get("exceptionDetails"), dict) else {}
            exc = details.get("exception") if isinstance(details.get("exception"), dict) else {}
            desc = str(exc.get("description") or details.get("text") or "Runtime.exceptionThrown")
            console_errors.append(desc)
        elif method == "Log.entryAdded":
            entry = params.get("entry") if isinstance(params.get("entry"), dict) else {}
            if entry.get("level") == "error":
                console_errors.append(str(entry.get("text") or "Log.entryAdded error"))
        elif method == "Network.loadingFailed":
            err_text = str(params.get("errorText") or "loadingFailed")
            network_errors.append(f"loadingFailed: {err_text}")
        elif method == "Network.responseReceived":
            resp = params.get("response") if isinstance(params.get("response"), dict) else {}
            status = resp.get("status")
            if isinstance(status, (int, float)) and status >= 400:
                resp_url = str(resp.get("url") or "")
                network_errors.append(f"HTTP {int(status)}: {resp_url}")
    return console_errors, network_errors


def _normalize_verdict(raw: Any, *, entry_id: str, key_name: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(
            f"Assertion {entry_id!r} key {key_name!r} must be a string "
            f"('PASS', 'FAIL', 'pass', or 'defect'), got {type(raw).__name__}"
        )
    token = raw.strip()
    lower = token.lower()
    if lower == "pass":
        return "PASS"
    if lower in ("fail", "defect"):
        return "FAIL"
    raise ValueError(
        f"Assertion {entry_id!r} has invalid {key_name!r} value {raw!r}; "
        "expected 'PASS'/'FAIL' (or 'pass'/'defect')"
    )


def load_blind_assertions(path: Path) -> dict[str, Any]:
    """Load and strictly validate a blind CoS assertion JSON file.

    Fails closed with a descriptive ``ValueError`` if the file is empty,
    invalid JSON, has unexpected keys, duplicate IDs, or ambiguous verdict keys.
    """
    raw_text = Path(path).read_text(encoding="utf-8")
    if not raw_text.strip():
        raise ValueError(f"Blind assertions file is empty: {path}")
    try:
        data = json.loads(raw_text, object_pairs_hook=_no_duplicate_keys_hook)
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in blind assertions file {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(
            f"Blind assertions file {path} must contain a top-level JSON object, "
            f"got {type(data).__name__}"
        )

    received_top = sorted(data.keys())
    unknown_top = sorted(set(data.keys()) - _ALLOWED_TOP_LEVEL_KEYS)
    if unknown_top:
        raise ValueError(
            f"Unexpected top-level keys in blind assertions file {path}: "
            f"expected {sorted(_ALLOWED_TOP_LEVEL_KEYS)}, received {received_top} "
            f"(unknown: {unknown_top})"
        )

    if "assertions" not in data:
        raise ValueError(
            f"Missing required top-level key 'assertions' in {path}: "
            f"expected {sorted(_ALLOWED_TOP_LEVEL_KEYS)}, received {received_top}"
        )

    entries = data["assertions"]
    if not isinstance(entries, list):
        raise ValueError(
            f"Top-level 'assertions' in {path} must be a list, got {type(entries).__name__}"
        )
    if not entries:
        raise ValueError(f"Top-level 'assertions' list in {path} must not be empty")

    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(
                f"Assertion entry at index {idx} in {path} must be an object, "
                f"got {type(entry).__name__}"
            )
        received_keys = sorted(entry.keys())
        unknown_keys = sorted(set(entry.keys()) - _ALLOWED_ASSERTION_KEYS)
        if unknown_keys:
            raise ValueError(
                f"Unexpected keys in assertion entry {idx} of {path}: "
                f"expected subset of {sorted(_ALLOWED_ASSERTION_KEYS)}, "
                f"received {received_keys} (unknown: {unknown_keys})"
            )

        entry_id = entry.get("id")
        if not isinstance(entry_id, str) or not entry_id.strip():
            raise ValueError(
                f"Assertion entry {idx} in {path} must have a non-empty string 'id'"
            )
        clean_id = entry_id.strip()
        if clean_id in seen_ids:
            raise ValueError(f"Duplicate assertion id {clean_id!r} in {path}")
        seen_ids.add(clean_id)

        has_expected_verdict = "expected_verdict" in entry
        has_expected = "expected" in entry
        if has_expected_verdict and has_expected:
            raise ValueError(
                f"Assertion {clean_id!r} in {path} specifies both 'expected_verdict' "
                "and 'expected'; provide only one to avoid ambiguity"
            )
        if not has_expected_verdict and not has_expected:
            raise ValueError(
                f"Assertion {clean_id!r} in {path} must include 'expected_verdict' "
                f"(or alias 'expected'); received keys {received_keys}"
            )

        key_name = "expected_verdict" if has_expected_verdict else "expected"
        verdict = _normalize_verdict(entry[key_name], entry_id=clean_id, key_name=key_name)

        norm_entry: dict[str, Any] = {
            "id": clean_id,
            "expected_verdict": verdict,
        }
        for opt_key in ("description", "check", "notes"):
            if opt_key in entry and entry[opt_key] is not None:
                val = entry[opt_key]
                if not isinstance(val, str):
                    raise ValueError(
                        f"Assertion {clean_id!r} in {path} key {opt_key!r} must be a string, "
                        f"got {type(val).__name__}"
                    )
                if opt_key == "check":
                    clean_check = val.strip()
                    if clean_check not in _ALLOWED_CHECK_NAMES:
                        raise ValueError(
                            f"Assertion {clean_id!r} in {path} has invalid 'check' value "
                            f"{val!r}; expected one of {sorted(_ALLOWED_CHECK_NAMES)}"
                        )
                    norm_entry[opt_key] = clean_check
                else:
                    norm_entry[opt_key] = val
        normalized.append(norm_entry)

    return {"assertions": normalized, "path": str(path)}


def load_journey(path: Path | None) -> list[dict[str, Any]]:
    """Load and validate an optional semantic journey JSON file."""
    if path is None:
        return list(DEFAULT_JOURNEY)
    raw_text = Path(path).read_text(encoding="utf-8")
    if not raw_text.strip():
        raise ValueError(f"Journey file is empty: {path}")
    data = json.loads(raw_text)
    if isinstance(data, dict) and "steps" in data:
        steps = data["steps"]
    elif isinstance(data, list):
        steps = data
    else:
        raise ValueError(
            f"Journey file {path} must be a list of step objects or an object with 'steps'"
        )
    if not isinstance(steps, list) or not steps:
        raise ValueError(f"Journey steps in {path} must be a non-empty list")
    validated: list[dict[str, Any]] = []
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"Journey step {idx} in {path} must be an object")
        action = str(step.get("action", "")).strip()
        if action not in _SUPPORTED_JOURNEY_ACTIONS:
            raise ValueError(
                f"Unsupported journey action {action!r} at step {idx}; "
                f"expected one of {sorted(_SUPPORTED_JOURNEY_ACTIONS)}"
            )
        validated.append(dict(step))
    return validated
