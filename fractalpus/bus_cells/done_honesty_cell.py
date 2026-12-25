"""DONE.json honesty ladder, telemetry, and Astra pass-1 validation helpers."""
from __future__ import annotations

from ._shared import *  # noqa: F401,F403
from org_bus_supervisor import _read_json_dict_quiet


def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _validate_l3_telemetry_fields(data: dict[str, Any]) -> list[str]:
    """Validate optional L3 delegation telemetry fields in DONE.json."""
    errs: list[str] = []
    for key in ("l3_children_count", "l3_subagents_count"):
        if key in data and data[key] is not None:
            val = data[key]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                errs.append(f"invalid_{key}:{val!r}")
    if "independent_verifier_used" in data and data["independent_verifier_used"] is not None:
        if not isinstance(data["independent_verifier_used"], bool):
            errs.append(f"invalid_independent_verifier_used:{data['independent_verifier_used']!r}")
    if "delegation_mode" in data and data["delegation_mode"] is not None:
        dm = data["delegation_mode"]
        if not isinstance(dm, str) or not dm.strip() or dm.strip() not in VALID_DELEGATION_MODES:
            allowed_dm = ", ".join(sorted(VALID_DELEGATION_MODES))
            errs.append(f"invalid_delegation_mode:{dm!r} (allowed: {allowed_dm})")
    return errs


def _validate_honesty_fields(data: dict[str, Any]) -> list[str]:
    """Validate optional v1.2.0 DONE.json honesty ladder and capability-accounting fields."""
    errs: list[str] = []
    if "verification_tier" in data and data["verification_tier"] is not None:
        vt = data["verification_tier"]
        if not isinstance(vt, str) or vt.strip().lower() not in VALID_VERIFICATION_TIERS:
            allowed_vt = ", ".join(sorted(VALID_VERIFICATION_TIERS))
            errs.append(f"invalid_verification_tier:{vt!r} (allowed: {allowed_vt})")
    if "activated_live" in data and data["activated_live"] is not None:
        if not isinstance(data["activated_live"], bool):
            errs.append(f"invalid_activated_live:{data['activated_live']!r}")
    if "capability_accounting" in data and data["capability_accounting"] is not None:
        ca = data["capability_accounting"]
        if not isinstance(ca, list):
            errs.append("invalid_capability_accounting:must_be_list")
        else:
            for idx, item in enumerate(ca):
                if not isinstance(item, dict):
                    errs.append(f"invalid_capability_accounting[{idx}]:must_be_object")
                    continue
                if not _is_nonempty_str(item.get("removed_capability")):
                    errs.append(f"invalid_capability_accounting[{idx}]:missing_removed_capability")
                has_new_home = _is_nonempty_str(item.get("new_home"))
                has_retired = _is_nonempty_str(item.get("retired_reason"))
                if not (has_new_home or has_retired):
                    errs.append(
                        f"invalid_capability_accounting[{idx}]:requires_new_home_or_retired_reason"
                    )
    return errs


_SIGNAL_RECEIPT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("git_sha", re.compile(r"(?<![A-Za-z0-9])(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}(?![A-Za-z0-9])")),
    ("diff_stat", re.compile(r"\b\d+\s+files?\s+changed\b|\binsertions?\(\+\)|\bdeletions?\(-\)", re.IGNORECASE)),
    ("test_output", re.compile(r"\b\d+\s+passed\b|\bpytest\b|\bPASS:|command exited|\bRan\s+\d+\s+tests?\b", re.IGNORECASE)),
    ("exit_code", re.compile(r"\bexit(?:ed)?(?:\s+(?:with\s+)?code)?\s*[=:]?\s*\d+\b|\brc\s*=\s*\d+\b", re.IGNORECASE)),
    (
        "artifact_path",
        re.compile(
            r"(?:\.json|\.py|\.md|\.toml|\.yml|\.yaml|\.sh|\.ps1)\b(?::\d+|#L\d+)?|file://|[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+",
            re.IGNORECASE,
        ),
    ),
)
_THEATER_PROSE_RE = re.compile(
    r"\b(?:successfully completed|seamlessly|excited to|thrilled to|flawless(?:ly)?|"
    r"100%\s+done|everything looks great|comprehensive solution|robust and scalable|"
    r"mission accomplished|rock[- ]solid|effortlessly)\b",
    re.IGNORECASE,
)
_RUNTIME_PATH_HINT_RE = re.compile(
    r"(?:^|[/\\])(?:scripts|hooks|src|bin)[/\\]|(?:\.py|\.sh|\.ps1|\.js|\.ts)\b|\bcli\b",
    re.IGNORECASE,
)


def _inspect_deliverable_signal_first(deliv_path: pathlib.Path | None) -> dict[str, Any]:
    """Check leading 25 non-empty lines of deliverable.md for primary tool receipts."""
    if deliv_path is None or not deliv_path.is_file():
        return {
            "signal_first": None,
            "receipt_categories": [],
            "theater_hits": [],
        }
    try:
        text = deliv_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return {
            "signal_first": None,
            "receipt_categories": [],
            "theater_hits": [],
        }
    leading = [ln.strip() for ln in text.splitlines() if ln.strip()][:25]
    if not leading:
        return {
            "signal_first": None,
            "receipt_categories": [],
            "theater_hits": [],
        }
    sample = "\n".join(leading)
    categories = [name for name, pat in _SIGNAL_RECEIPT_PATTERNS if pat.search(sample)]
    theater_hits = sorted({m.group(0).lower() for m in _THEATER_PROSE_RE.finditer(sample)})
    return {
        "signal_first": len(categories) > 0,
        "receipt_categories": categories,
        "theater_hits": theater_hits,
    }


def _collect_runtime_path_hints(data: dict[str, Any], sibling_card: pathlib.Path) -> list[str]:
    hints: list[str] = []
    for key in ("files_changed", "changed_files", "owned_globs", "sniper_files"):
        vals = data.get(key)
        if isinstance(vals, list):
            for v in vals:
                if _is_nonempty_str(v) and _RUNTIME_PATH_HINT_RE.search(str(v)):
                    hints.append(str(v))
    if sibling_card.is_file():
        card = _read_json_dict_quiet(sibling_card)
        if card is not None:
            for key in ("owned_globs", "sniper_files"):
                vals = card.get(key)
                if isinstance(vals, list):
                    for v in vals:
                        if _is_nonempty_str(v) and _RUNTIME_PATH_HINT_RE.search(str(v)):
                            hints.append(str(v))
    return list(dict.fromkeys(hints))


def assess_done_honesty(path: pathlib.Path, data: dict[str, Any]) -> dict[str, Any]:
    """Compute non-fatal honesty ladder warnings and signal_first score for DONE.json."""
    warnings: list[str] = []
    raw_tier = data.get("verification_tier")
    norm_tier = raw_tier.strip().lower() if isinstance(raw_tier, str) else ""
    activated_live = data.get("activated_live") if isinstance(data.get("activated_live"), bool) else None
    cap_acct = data.get("capability_accounting") if isinstance(data.get("capability_accounting"), list) else []

    runtime_hints = _collect_runtime_path_hints(data, path.parent / "pcp_card.json")
    if norm_tier == "unit_verified":
        if activated_live is False:
            warnings.append(
                "verification_tier is 'unit_verified' and activated_live is false: live runtime path has not been exercised."
            )
        elif runtime_hints:
            sample = ", ".join(runtime_hints[:3])
            warnings.append(
                f"verification_tier is 'unit_verified' alongside runtime/CLI/hook paths ({sample}): verify live execution before closeout."
            )
        else:
            warnings.append(
                "verification_tier is 'unit_verified': unit checks passed, live end-to-end verification not declared."
            )

    if activated_live is False:
        warnings.append(
            "activated_live is false ('Is it on?'): confirm this change is wired and exercised in a real runtime path."
        )

    deliv_raw = data.get("deliverable_path")
    deliv_path = pathlib.Path(str(deliv_raw)) if _is_nonempty_str(deliv_raw) else None
    sig_info = _inspect_deliverable_signal_first(deliv_path)
    signal_first = sig_info["signal_first"]
    if signal_first is False:
        if sig_info["theater_hits"]:
            warnings.append(
                "signal_first is false: leading 25 lines of deliverable contain celebratory prose "
                f"({', '.join(sig_info['theater_hits'][:3])}) without primary tool receipts "
                "(git SHA, diff stat, test output, exit code, or artifact path)."
            )
        else:
            warnings.append(
                "signal_first is false: leading 25 lines of deliverable contain no primary tool receipts "
                "(git SHA, diff stat, test output, exit code, or artifact path)."
            )

    honesty_score = {
        "verification_tier": norm_tier or None,
        "activated_live": activated_live,
        "capability_accounting_count": len(cap_acct),
        "signal_first": signal_first,
        "leading_receipt_categories": sig_info["receipt_categories"],
        "leading_receipt_count": len(sig_info["receipt_categories"]),
        "theater_phrase_hits": sig_info["theater_hits"],
        "warning_count": len(warnings),
    }
    return {
        "warnings": warnings,
        "signal_first": signal_first,
        "honesty_score": honesty_score,
    }


def _is_strict_done_schema_version(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    if isinstance(val, (int, float)):
        return val >= 2
    s = str(val).strip()
    if not s:
        return False
    try:
        return float(s.split(".", 1)[0]) >= 2
    except ValueError:
        return False


_ASTRA_DOCS_EXTS = (".md", ".rst", ".txt", ".png", ".jpg", ".jpeg", ".svg", ".gif")


def _is_docs_only_file(path: str) -> bool:
    norm = path.replace("\\", "/").strip().lower()
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return True
    if norm.startswith("docs/"):
        return True
    return norm.endswith(_ASTRA_DOCS_EXTS)


def assess_done_astra_pass1(data: dict[str, Any]) -> dict[str, Any]:
    """Compute non-blocking Astra Pass-1 receipt status for DONE.json (cap: max_astra_audits_per_pr=1)."""
    has_receipt = any(
        _is_nonempty_str(data.get(k))
        for k in ("astra_pass1_receipt", "astra_pass1_verdict")
    )
    if not has_receipt:
        ap1 = data.get("astra_pass1")
        if isinstance(ap1, dict):
            has_receipt = any(
                _is_nonempty_str(ap1.get(k))
                for k in ("verdict", "meta_path", "receipt", "status")
            )
    raw_files = data.get("files_changed")
    files = [str(f).strip() for f in raw_files if isinstance(f, str) and f.strip()] if isinstance(raw_files, list) else []
    non_docs = [f for f in files if not _is_docs_only_file(f)]
    if has_receipt:
        return {
            "status": "present",
            "max_astra_audits_per_pr": 1,
            "has_receipt": True,
            "warning": None,
        }
    if non_docs:
        return {
            "status": "missing_non_blocking",
            "max_astra_audits_per_pr": 1,
            "has_receipt": False,
            "warning": (
                f"astra_pass1 receipt missing for {len(non_docs)} non-docs file(s) "
                "(non-blocking; cap: max_astra_audits_per_pr=1, no Round-2+ loops)."
            ),
        }
    return {
        "status": "not_required",
        "max_astra_audits_per_pr": 1,
        "has_receipt": False,
        "warning": None,
    }


def validate_done_sentinel(
    path: pathlib.Path,
    *,
    expected_cid: str = "",
    expected_slot: str = "",
    strict: bool = False,
) -> dict[str, Any]:
    """Full DONE.json validation returning errors, non-fatal honesty warnings, and signal_first score."""
    ob = get_org_bus()
    errs = ob.validate_json_packet(
        path,
        "done",
        expected_cid=expected_cid,
        expected_slot=expected_slot,
        strict=strict,
    )
    data = _read_json_dict_quiet(path) if path.is_file() else None
    honesty = ob.assess_done_honesty(path, data) if data is not None else {
        "warnings": [],
        "signal_first": None,
        "honesty_score": None,
    }
    astra_info = ob.assess_done_astra_pass1(data) if data is not None else {
        "status": "not_required",
        "max_astra_audits_per_pr": 1,
        "has_receipt": False,
        "warning": None,
    }
    warnings = list(honesty["warnings"])
    if astra_info.get("warning"):
        warnings.append(str(astra_info["warning"]))
    return {
        "valid": len(errs) == 0,
        "file": str(path),
        "kind": "done",
        "errors": errs,
        "warnings": warnings,
        "signal_first": honesty["signal_first"],
        "honesty_score": honesty["honesty_score"],
        "astra_pass1": astra_info,
    }


def _is_valid_iso_utc(val: Any) -> bool:
    if not _is_nonempty_str(val):
        return False
    try:
        datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return True
    except ValueError:
        return False
