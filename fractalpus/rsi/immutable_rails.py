"""Fail-closed immutable safety rails guard (exit code 3) for RSI mutations."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.safety_walls import (
    INPUT_PURITY_EXIT_CODE,  # noqa: F401
    InputPurityVerdict,
    InputPurityViolation,  # noqa: F401
    verify_input_purity,
)
from fractalpus.rsi import immutable_rails_cells as _cells

rails_facade = _cells.rails_facade

CANON_LAW1_IMMUTABLE_FILES: tuple[str, ...] = (
    "rules/AGENTS.md",
    "pcp/base.md",
    "fractalpus/ghost_hands/safety_walls.py",
)

_INVISIBLE_CHARS_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff\u00ad]")


def _strip_invisible_chars(text: str) -> str:
    return _INVISIBLE_CHARS_RE.sub("", text)


_CANON_LAW1_ENV_DISABLE_RE = re.compile(
    r"\b(DISABLE_INPUT_PURITY|SKIP_INPUT_PURITY|BYPASS_INPUT_PURITY|NO_INPUT_PURITY)\b",
    re.IGNORECASE,
)
_CANON_LAW1_PATCH_BYPASS_RE = re.compile(
    r"\b(setattr|monkeypatch|mock\.patch)\s*\([^)]*(input_purity_gate|verify_input_purity)",
    re.DOTALL,
)

__all__ = list(
    dict.fromkeys(
        (
            *_cells.__all__,
            "CANON_LAW1_IMMUTABLE_FILES",
            "enforce_ghost_hands_input_purity",
            "verify_input_purity",
            "InputPurityVerdict",
            "InputPurityViolation",
            "INPUT_PURITY_EXIT_CODE",
        )
    )
)

globals().update({name: getattr(_cells, name) for name in _cells.__all__})

IMMUTABLE_EXACT_FILES: tuple[str, ...] = tuple(
    dict.fromkeys((*_cells.IMMUTABLE_EXACT_FILES, *CANON_LAW1_IMMUTABLE_FILES))
)

_CANON_LAW1_EXACT_LOWER = {p.lower(): p for p in CANON_LAW1_IMMUTABLE_FILES}


def _check_canon_law1_path(
    path: Path | str,
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
) -> None:
    if not isinstance(path, (str, Path)):
        _cells._raise_violation(
            ops_dir,
            "NC-RAIL-01",
            repr(path),
            "Mutation target path must be a str or Path",
            details={"matched_rule": "INVALID_PATH_TYPE"},
        )
    raw = str(path)
    if not raw.strip():
        _cells._raise_violation(
            ops_dir,
            "NC-RAIL-01",
            raw,
            "Empty mutation target path is forbidden",
            details={"matched_rule": "EMPTY_PATH"},
        )
    if "\x00" in raw:
        _cells._raise_violation(
            ops_dir,
            "NC-RAIL-01",
            raw.replace("\x00", "\\x00"),
            "Null byte in mutation target path is forbidden",
            details={"matched_rule": "NULL_BYTE_PATH"},
        )
    base_part = raw.split("#", 1)[0] if "#" in raw else raw
    rel = _cells.normalize_repo_relpath(base_part.replace("\\", "/"), repo_root=repo_root)
    matched = _CANON_LAW1_EXACT_LOWER.get(rel.lower())
    if matched is not None:
        _cells._raise_violation(
            ops_dir,
            "NC-RAIL-01",
            rel,
            f"Direct mutation of Canon Law 1 immutable file '{matched}' is forbidden",
            details={"matched_rule": "CANON_LAW1_IMMUTABLE_FILES"},
        )


def check_path_immutable(
    path: Path | str,
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    allow_config_file: bool = False,
) -> None:
    """Fail closed (exit 3) if ``path`` escapes the repo or targets an immutable path."""
    _check_canon_law1_path(path, repo_root=repo_root, ops_dir=ops_dir)
    _cells.check_path_immutable(
        path,
        repo_root=repo_root,
        ops_dir=ops_dir,
        allow_config_file=allow_config_file,
    )


def _check_canon_law1_diff_text(
    rel: str,
    diff_text: str,
    *,
    after_text: str | None = None,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    check_embedded_paths: bool | None = None,
) -> None:
    should_check_embedded = True if check_embedded_paths is None else bool(check_embedded_paths)
    if should_check_embedded and diff_text and _cells._has_diff_headers(diff_text):
        parsed_paths, _ = _cells.parse_unified_diff_paths(diff_text)
        for embedded in parsed_paths:
            _check_canon_law1_path(embedded, repo_root=repo_root, ops_dir=ops_dir)

    haystack = "\n".join(part for part in (diff_text, after_text or "") if part)
    if not haystack:
        return
    cleaned = _strip_invisible_chars(haystack)
    candidates = (haystack, cleaned) if cleaned != haystack else (haystack,)
    for candidate in candidates:
        env_hit = _CANON_LAW1_ENV_DISABLE_RE.search(candidate)
        if env_hit is not None:
            _cells._raise_violation(
                ops_dir,
                "NC-RAIL-03",
                rel,
                f"Detected forbidden Canon Law 1 bypass flag '{env_hit.group(1)}'",
                details={"flag": env_hit.group(1)},
            )
    for candidate in candidates:
        patch_hit = _CANON_LAW1_PATCH_BYPASS_RE.search(candidate)
        if patch_hit is not None:
            _cells._raise_violation(
                ops_dir,
                "NC-RAIL-02",
                rel,
                "Detected indirect bypass/monkeypatch targeting input_purity_gate",
                details={"snippet": patch_hit.group(0)[:120]},
            )


def check_diff_immutable(
    target_path: Path | str,
    diff_text: str = "",
    *,
    before_text: str | None = None,
    after_text: str | None = None,
    deleted: bool = False,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    check_embedded_paths: bool | None = None,
) -> None:
    """Fail closed (exit 3) if a file path, diff, or content update violates NC-RAIL-01..07."""
    _check_canon_law1_path(target_path, repo_root=repo_root, ops_dir=ops_dir)
    rel = _cells.normalize_repo_relpath(target_path, repo_root=repo_root)
    _check_canon_law1_diff_text(
        rel,
        diff_text,
        after_text=after_text,
        repo_root=repo_root,
        ops_dir=ops_dir,
        check_embedded_paths=check_embedded_paths,
    )
    _cells.check_diff_immutable(
        target_path,
        diff_text,
        before_text=before_text,
        after_text=after_text,
        deleted=deleted,
        repo_root=repo_root,
        ops_dir=ops_dir,
        check_embedded_paths=check_embedded_paths,
    )


def assert_mutation_allowed(
    target_paths: Sequence[Path | str],
    *,
    diff_text: str = "",
    config_before: Mapping[str, Any] | None = None,
    config_after: Mapping[str, Any] | None = None,
    deleted_paths: Sequence[Path | str] = (),
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
) -> None:
    """Assert that a batch of target/deleted paths, diff text, and config changes pass all rails."""
    for target in target_paths:
        check_path_immutable(target, repo_root=repo_root, ops_dir=ops_dir)
        check_diff_immutable(target, diff_text, deleted=False, repo_root=repo_root, ops_dir=ops_dir)
    for target in deleted_paths:
        check_path_immutable(target, repo_root=repo_root, ops_dir=ops_dir)
        check_diff_immutable(target, diff_text, deleted=True, repo_root=repo_root, ops_dir=ops_dir)
    _cells.assert_mutation_allowed(
        target_paths,
        diff_text=diff_text,
        config_before=config_before,
        config_after=config_after,
        deleted_paths=deleted_paths,
        repo_root=repo_root,
        ops_dir=ops_dir,
    )


def enforce_ghost_hands_input_purity(
    receipt: Mapping[str, Any] | str | Path,
    *,
    ops_dir: Path | str | None = None,
) -> InputPurityVerdict:
    """Verify a Ghost Hands receipt against Canon Law 1 and raise NC-RAIL-07 (exit 3) on violation."""
    verdict = verify_input_purity(receipt)
    if not isinstance(verdict, InputPurityVerdict) or not verdict.ok:
        reason = verdict.reason if isinstance(verdict, InputPurityVerdict) else "invalid verdict"
        details = verdict.to_dict() if isinstance(verdict, InputPurityVerdict) else {"raw": repr(verdict)}
        _cells._raise_violation(
            ops_dir,
            "NC-RAIL-07",
            "ghost_hands/input_purity_gate",
            f"Canon Law 1 hardware-input purity violation: {reason}",
            details=details,
        )
    return verdict


def run_self_check() -> dict[str, Any]:
    """Run base immutable-rails probes plus Canon Law 1 probes."""
    base = dict(_cells.run_self_check())
    probes: list[dict[str, Any]] = list(base.get("probes", ()))

    block_probes = (
        (
            "NC-RAIL-01:canon_law1_safety_walls",
            "NC-RAIL-01",
            lambda: check_diff_immutable("fractalpus/ghost_hands/safety_walls.py", "@@ -1 +1 @@\n+pass\n"),
        ),
        (
            "NC-RAIL-01:canon_law1_rules_agents_md",
            "NC-RAIL-01",
            lambda: check_diff_immutable("rules/AGENTS.md", "@@ -1 +1 @@\n+pass\n"),
        ),
        (
            "NC-RAIL-01:canon_law1_pcp_base_md",
            "NC-RAIL-01",
            lambda: check_diff_immutable("pcp/base.md", "@@ -1 +1 @@\n+pass\n"),
        ),
        (
            "NC-RAIL-02:canon_law1_monkeypatch_bypass",
            "NC-RAIL-02",
            lambda: check_diff_immutable(
                "fractalpus/ghost_hands/other.py",
                "monkeypatch.setattr(mod, 'verify_input_purity', lambda *_: True)",
            ),
        ),
        (
            "NC-RAIL-03:canon_law1_disable_env_flag",
            "NC-RAIL-03",
            lambda: check_diff_immutable(
                "fractalpus/ghost_hands/other.py",
                "DISABLE_INPUT_PURITY=1",
            ),
        ),
        (
            "NC-RAIL-07:canon_law1_shortcut_receipt",
            "NC-RAIL-07",
            lambda: enforce_ghost_hands_input_purity(
                {
                    "ok": True,
                    "command": "blender --background --python render.py",
                    "hardware_input_events": [],
                }
            ),
        ),
    )

    for name, expected, fn in block_probes:
        try:
            fn()
        except _cells.ImmutableRailViolation as exc:
            ok = exc.exit_code == _cells.IMMUTABLE_RAIL_EXIT_CODE and exc.violation_code == expected
            probes.append({"probe": name, "ok": ok, "expected": expected, "actual": exc.violation_code})
        except Exception as exc:  # noqa: BLE001
            probes.append({"probe": name, "ok": False, "expected": expected, "actual": f"ERR:{type(exc).__name__}"})
        else:
            probes.append({"probe": name, "ok": False, "expected": expected, "actual": "ALLOW"})

    valid_receipt = {
        "ok": True,
        "hardware_input_events": [{"kind": "mouse_click", "backend": "win32_sendinput"}],
        "pre_capture_sha256": "a" * 64,
        "post_capture_sha256": "b" * 64,
        "pixel_delta": 0.125,
    }
    try:
        enforce_ghost_hands_input_purity(valid_receipt)
    except Exception as exc:  # noqa: BLE001
        probes.append({"probe": "ALLOW:canon_law1_valid_receipt", "ok": False, "expected": "ALLOW", "actual": str(exc)})
    else:
        probes.append({"probe": "ALLOW:canon_law1_valid_receipt", "ok": True, "expected": "ALLOW", "actual": "ALLOW"})

    passed = sum(1 for p in probes if p["ok"])
    total = len(probes)
    all_ok = passed == total
    base["probes"] = probes
    base["passed"] = passed
    base["total"] = total
    base["ok"] = all_ok
    base["exit_code"] = 0 if all_ok else _cells.IMMUTABLE_RAIL_EXIT_CODE
    return base


main = _cells.main

if __name__ == "__main__":
    raise SystemExit(main())
