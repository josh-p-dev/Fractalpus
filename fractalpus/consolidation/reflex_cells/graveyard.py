"""Graveyard antibody harvesting cells for the sleep-consolidation reflex harvester."""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fractalpus.consolidation.reflex_cells.constants import (
    _FILE_LINE_RE,
    _GRAVEYARD_SCHEMA_VERSION,
    _INLINE_SHA256_ANY_RE,
    _INLINE_SHA256_RE,
    _MAX_ACTIVE_SCARS,
    _MAX_ADVICE_CHARS,
    DEFAULT_SCAR_TTL_DAYS,
    DEFAULT_SCAR_TTL_WAVES,
    SCHEMA_VERSION,
)
from fractalpus.consolidation.reflex_cells.io_utils import (
    _atomic_write_json,
    _cross_process_lock,
    _load_jsonl_records,
    _resolve_existing_file,
)
from fractalpus.consolidation.reflex_cells.models import (
    GraveyardHarvestReport,
    HarvestedScar,
)
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    scar_utility_key as _sh_scar_utility_key,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    as_str_list as _as_str_list,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    build_command_regex as _build_command_regex,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    collapse_ws as _collapse_ws,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    extract_command_from_text as _extract_command_from_text,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    extract_exit_code_from_text as _extract_exit_code_from_text,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    extract_file_line as _extract_file_line,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    extract_scar_id as _extract_scar_id,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    extract_scar_tokens as _extract_scar_tokens,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    format_utc as _format_utc,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    glob_prefix_key as _glob_prefix_key,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    is_exact_int as _is_exact_int,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    is_scar_expired as _is_scar_expired,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    normalize_severity as _normalize_severity,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    normalize_sha256 as _normalize_sha256,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    normalize_source as _normalize_source,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    parse_iso_utc as _parse_iso_utc,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    scar_fingerprint as _scar_fingerprint,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    sha256_file_hex as _sha256_file_hex,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    truncate as _truncate,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    utc_now as _utc_now,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _sym(facade: Any, name: str, fallback: Any) -> Any:
    return getattr(facade, name, fallback) if facade is not None else fallback


def _materialize_existing_graveyard(
    graveyard_path: Path,
    now_dt: datetime,
    *,
    facade: Any = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[tuple[str, str]]]:
    """Fold existing graveyard JSONL into (active_scars, expired_scars, newly_expired)."""
    if not graveyard_path.is_file():
        return [], [], []

    load_records = _sym(facade, "_load_jsonl_records", _load_jsonl_records)
    extract_scar_id = _sym(facade, "_extract_scar_id", _extract_scar_id)
    is_scar_expired = _sym(facade, "_is_scar_expired", _is_scar_expired)

    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    pending_events: list[dict[str, Any]] = []
    explicitly_expired_ids: set[str] = set()

    for rec in load_records(graveyard_path):
        event = str(rec.get("event") or "").strip().lower()
        if event in ("expire", "supersede", "quarantine", "hit", "prevented", "harden"):
            pending_events.append(rec)
            continue
        sid = extract_scar_id(rec)
        if not sid:
            continue
        scar = dict(rec)
        scar["id"] = sid
        scar.setdefault("scar_id", sid)
        scar.setdefault("hit_count", 1)
        scar.setdefault("prevented_count", 0)
        scar.setdefault("override_count", 0)
        scar.setdefault("firing_count", 0)
        if sid not in by_id:
            order.append(sid)
        by_id[sid] = scar
        inline_sup = str(scar.get("supersedes") or "").strip()
        if inline_sup:
            pending_events.append(
                {
                    "event": "supersede",
                    "target_id": inline_sup,
                    "superseded_by": sid,
                    "invalid_at": scar.get("valid_from") or scar.get("created_utc"),
                }
            )

    for ev in pending_events:
        event = str(ev.get("event") or "").strip().lower()
        target_id = str(ev.get("target_id") or ev.get("scar_id") or "").strip()
        target = by_id.get(target_id)
        if target is None:
            continue
        if event == "expire":
            explicitly_expired_ids.add(target_id)
            target["state"] = "expired"
            target["status"] = "expired"
            target["antibody_state"] = "expired"
            target["active"] = False
            vt = str(ev.get("valid_to") or ev.get("expires_utc") or ev.get("created_utc") or "").strip()
            if vt:
                target["valid_to"] = vt
                target["expires_utc"] = vt
        elif event == "supersede":
            explicitly_expired_ids.add(target_id)
            sup_by = str(ev.get("superseded_by") or "").strip()
            if sup_by:
                target["superseded_by"] = sup_by
            inv_at = str(ev.get("invalid_at") or ev.get("created_utc") or "").strip()
            if inv_at:
                target["invalid_at"] = inv_at
                target["valid_to"] = inv_at
            target["state"] = "superseded"
            target["status"] = "superseded"
            target["antibody_state"] = "superseded"
            target["active"] = False
        elif event == "quarantine":
            explicitly_expired_ids.add(target_id)
            target["quarantined"] = True
            target["state"] = "quarantined"
            target["status"] = "quarantined"
            target["antibody_state"] = "expired"
            target["active"] = False
        elif event == "hit":
            target["hit_count"] = int(target.get("hit_count") or 0) + 1
        elif event == "prevented":
            target["prevented_count"] = int(target.get("prevented_count") or 0) + 1
            target["firing_count"] = int(target.get("firing_count") or 0) + 1
            if ev.get("override") is True:
                target["override_count"] = int(target.get("override_count") or 0) + 1
        elif event == "harden":
            target["antibody_state"] = "hardened_by_test"
            target["status"] = "hardened_by_test"

    active: list[dict[str, Any]] = []
    expired: list[dict[str, Any]] = []
    newly_expired: list[tuple[str, str]] = []
    for sid in order:
        scar = by_id[sid]
        is_exp, reason = is_scar_expired(scar, now_dt)
        if is_exp:
            expired.append(scar)
            if sid not in explicitly_expired_ids and reason in ("ttl_expired", "ttl_waves_exhausted"):
                newly_expired.append((sid, reason))
        else:
            active.append(scar)
    return active, expired, newly_expired


def _ensure_scar_fingerprint(scar: Mapping[str, Any], *, facade: Any = None) -> str:
    existing = str(scar.get("fingerprint") or "").strip().lower()
    if len(existing) == 64 and all(c in "0123456789abcdef" for c in existing):
        return existing
    as_str_list = _sym(facade, "_as_str_list", _as_str_list)
    scar_fingerprint = _sym(facade, "_scar_fingerprint", _scar_fingerprint)
    tm = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), Mapping) else {}
    tools = as_str_list(scar.get("tools") or tm.get("tools"))
    globs = as_str_list(scar.get("globs") or scar.get("owned_globs") or tm.get("file_globs"))
    return scar_fingerprint(
        source=str(scar.get("source") or "manual"),
        symptom=str(scar.get("symptom") or scar.get("symptom_pattern") or scar.get("title") or ""),
        tool=tools[0] if tools else "",
        command_pattern=str(scar.get("command") or tm.get("command_regex") or ""),
        globs=globs,
    )


def _fetch_gh_closed_bugs_with_diagnostics(
    repo_root: Path | None,
    *,
    facade: Any = None,
) -> tuple[list[dict[str, Any]], str | None]:
    sp = _sym(facade, "subprocess", subprocess)
    silent_kwargs = _sym(facade, "windows_silent_subprocess_kwargs", windows_silent_subprocess_kwargs)
    truncate = _sym(facade, "_truncate", _truncate)
    cmd = [
        "gh",
        "issue",
        "list",
        "--state",
        "closed",
        "--label",
        "type:bug",
        "--json",
        "number,title,body,labels,url,closedAt",
        "--limit",
        "50",
    ]
    try:
        proc = sp.run(
            cmd,
            cwd=str(repo_root) if repo_root is not None else None,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            shell=False,
            **silent_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], f"gh_closed_bugs_error:{type(exc).__name__}:{truncate(exc, 160)}"
    if proc.returncode != 0:
        stderr_excerpt = truncate(proc.stderr or proc.stdout or "", 160)
        msg = f"gh_closed_bugs_exit_{proc.returncode}"
        if stderr_excerpt:
            msg = f"{msg}:{stderr_excerpt}"
        return [], msg
    if not proc.stdout.strip():
        return [], None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return [], f"gh_closed_bugs_json_error:{truncate(exc, 160)}"
    if not isinstance(data, list):
        return [], f"gh_closed_bugs_invalid_payload:{type(data).__name__}"
    return [item for item in data if isinstance(item, dict)], None


def _fetch_gh_closed_bugs(repo_root: Path | None, *, facade: Any = None) -> list[dict[str, Any]]:
    fetch_diag = _sym(
        facade,
        "_fetch_gh_closed_bugs_with_diagnostics",
        _fetch_gh_closed_bugs_with_diagnostics,
    )
    issues, _ = fetch_diag(repo_root)
    return issues


def _collect_friction_candidates(
    ops_dir: Path,
    *,
    repo_root: Path | None,
    friction_sources: Sequence[Path | str] | None,
    bug_issues: Sequence[Mapping[str, Any]] | None,
    fetch_gh_bugs: bool,
    warnings: list[str] | None = None,
    facade: Any = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    load_records = _sym(facade, "_load_jsonl_records", _load_jsonl_records)
    fetch_diag = _sym(
        facade,
        "_fetch_gh_closed_bugs_with_diagnostics",
        _fetch_gh_closed_bugs_with_diagnostics,
    )
    candidates: list[dict[str, Any]] = []
    sources_scanned: list[str] = []

    fc_path = ops_dir / "runtime" / "friction_candidates.jsonl"
    if fc_path.is_file():
        sources_scanned.append(str(fc_path))
        for rec in load_records(fc_path):
            item = dict(rec)
            item.setdefault("_origin", str(fc_path))
            item.setdefault("source", "tool_failure")
            candidates.append(item)

    events_path = ops_dir / "rsi" / "events.jsonl"
    if events_path.is_file():
        sources_scanned.append(str(events_path))
        for rec in load_records(events_path):
            ev_name = str(rec.get("event") or "").strip().lower()
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            if ev_name == "smartscript.deopt_bailout":
                item = dict(payload)
                item.setdefault("event_name", ev_name)
                item.setdefault("source", "deopt_bailout")
                item.setdefault(
                    "title",
                    f"Deopt bailout: {payload.get('skill_id') or 'smartscript'} "
                    f"({payload.get('deopt_code') or 'bailout'})",
                )
                item.setdefault(
                    "symptom",
                    str(
                        payload.get("failed_assertion")
                        or payload.get("stderr_excerpt")
                        or payload.get("deopt_code")
                        or ev_name
                    ),
                )
                item.setdefault("tools", ["smartscripts"])
                item.setdefault("_origin", f"{events_path}:{ev_name}")
                candidates.append(item)
            elif any(
                k in ev_name
                for k in (
                    "ci_failure",
                    "ci.failure",
                    "tool_failure",
                    "tool.failure",
                    "test.failure",
                    "gate.failure",
                )
            ):
                item = dict(payload)
                item.setdefault("event_name", ev_name)
                item.setdefault("source", "ci_failure" if "ci" in ev_name else "tool_failure")
                item.setdefault("title", str(payload.get("title") or ev_name))
                item.setdefault(
                    "symptom",
                    str(
                        payload.get("symptom")
                        or payload.get("error")
                        or payload.get("stderr_excerpt")
                        or ev_name
                    ),
                )
                item.setdefault("_origin", f"{events_path}:{ev_name}")
                candidates.append(item)

    for raw_src in friction_sources or ():
        src_path = Path(raw_src)
        if not src_path.is_file():
            continue
        sources_scanned.append(str(src_path))
        suffix = src_path.suffix.lower()
        if suffix == ".jsonl":
            for rec in load_records(src_path):
                item = dict(rec)
                item.setdefault("_origin", str(src_path))
                item.setdefault("source", "tool_failure")
                candidates.append(item)
        elif suffix == ".json":
            try:
                loaded = json.loads(src_path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                loaded = None
            if isinstance(loaded, dict):
                item = dict(loaded)
                item.setdefault("_origin", str(src_path))
                item.setdefault("receipt_path", str(src_path))
                item.setdefault("source", "tool_failure")
                candidates.append(item)
            elif isinstance(loaded, list):
                for rec in loaded:
                    if isinstance(rec, dict):
                        item = dict(rec)
                        item.setdefault("_origin", str(src_path))
                        item.setdefault("receipt_path", str(src_path))
                        item.setdefault("source", "tool_failure")
                        candidates.append(item)
        else:
            try:
                text = src_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), src_path.name)
            candidates.append(
                {
                    "title": f"Log failure: {src_path.name}",
                    "symptom": first_line[:240],
                    "body": text,
                    "source": "ci_failure" if "ci" in src_path.name.lower() else "tool_failure",
                    "receipt_path": str(src_path),
                    "_origin": str(src_path),
                    "_raw_log_path": str(src_path),
                }
            )

    if bug_issues:
        sources_scanned.append("bug_issues")
        for issue in bug_issues:
            if not isinstance(issue, Mapping):
                continue
            item = dict(issue)
            num = item.get("number")
            origin = f"bug_issue#{num}" if num is not None else "bug_issue"
            item.setdefault("_origin", origin)
            item.setdefault("source", "astra_catch")
            candidates.append(item)

    if fetch_gh_bugs:
        gh_issues, gh_warning = fetch_diag(repo_root)
        sources_scanned.append("gh:closed:type:bug")
        if gh_warning and warnings is not None:
            warnings.append(gh_warning)
        for issue in gh_issues:
            item = dict(issue)
            num = item.get("number")
            item.setdefault("_origin", f"gh_issue#{num}" if num is not None else "gh_issue")
            item.setdefault("source", "astra_catch")
            candidates.append(item)

    return candidates, sources_scanned


def _validate_and_promote_candidate(
    raw: Mapping[str, Any],
    *,
    ops_dir: Path,
    repo_root: Path | None,
    now_dt: datetime,
    ttl_days: int,
    ttl_waves: int,
    facade: Any = None,
) -> tuple[HarvestedScar | None, str]:
    """Validate candidate under strict fail-closed NC-RSI-1 rules."""
    normalize_source = _sym(facade, "_normalize_source", _normalize_source)
    as_str_list = _sym(facade, "_as_str_list", _as_str_list)
    normalize_sha256 = _sym(facade, "_normalize_sha256", _normalize_sha256)
    resolve_existing_file = _sym(facade, "_resolve_existing_file", _resolve_existing_file)
    extract_file_line = _sym(facade, "_extract_file_line", _extract_file_line)
    collapse_ws = _sym(facade, "_collapse_ws", _collapse_ws)
    extract_command_from_text = _sym(
        facade, "_extract_command_from_text", _extract_command_from_text
    )
    is_exact_int = _sym(facade, "_is_exact_int", _is_exact_int)
    extract_exit_code_from_text = _sym(
        facade, "_extract_exit_code_from_text", _extract_exit_code_from_text
    )
    sha256_file_hex = _sym(facade, "_sha256_file_hex", _sha256_file_hex)
    truncate = _sym(facade, "_truncate", _truncate)
    build_command_regex = _sym(facade, "_build_command_regex", _build_command_regex)
    scar_fingerprint = _sym(facade, "_scar_fingerprint", _scar_fingerprint)
    format_utc = _sym(facade, "_format_utc", _format_utc)
    normalize_severity = _sym(facade, "_normalize_severity", _normalize_severity)
    max_advice_chars = _sym(facade, "_MAX_ADVICE_CHARS", _MAX_ADVICE_CHARS)
    graveyard_schema = _sym(facade, "_GRAVEYARD_SCHEMA_VERSION", _GRAVEYARD_SCHEMA_VERSION)
    scar_cls = _sym(facade, "HarvestedScar", HarvestedScar)

    source = normalize_source(raw.get("source"), default="tool_failure")
    labels = as_str_list(raw.get("labels"))
    text_blob = "\n".join(
        str(raw.get(k) or "")
        for k in ("body", "stderr_excerpt", "failed_assertion", "evidence", "symptom", "title")
        if raw.get(k)
    )

    # 1. Explicit SHA-256 validation (reject immediately if malformed).
    explicit_sha: str | None = None
    for key in ("falsifying_receipt_sha256", "receipt_sha256", "sha256"):
        if key not in raw or raw[key] is None:
            continue
        val = raw[key]
        if not isinstance(val, str):
            return None, f"invalid_sha256:{key}"
        stripped = val.strip()
        if not stripped:
            continue
        normalized = normalize_sha256(stripped)
        if normalized is None:
            return None, f"invalid_sha256:{key}"
        explicit_sha = normalized
        break

    receipt_ref = str(raw.get("falsifying_receipt") or raw.get("receipt_path") or "").strip()
    if explicit_sha is None and receipt_ref.lower().startswith("sha256:"):
        normalized = normalize_sha256(receipt_ref)
        if normalized is None:
            return None, "invalid_sha256:falsifying_receipt"
        explicit_sha = normalized

    if explicit_sha is None:
        any_inline = _INLINE_SHA256_ANY_RE.search(text_blob)
        if any_inline:
            valid_inline = _INLINE_SHA256_RE.search(text_blob)
            if valid_inline is None:
                return None, "invalid_sha256:inline_text"
            explicit_sha = f"sha256:{valid_inline.group(1).lower()}"

    # 2. Resolve optional on-disk receipt file (for concrete evidence and/or SHA-256).
    disk_receipt_path: Path | None = None
    disk_receipt_text = ""
    raw_log_path = str(raw.get("_raw_log_path") or "").strip()
    if raw_log_path:
        disk_receipt_path = resolve_existing_file(raw_log_path, ops_dir=ops_dir, repo_root=repo_root)
    if disk_receipt_path is None and receipt_ref:
        disk_receipt_path = resolve_existing_file(receipt_ref, ops_dir=ops_dir, repo_root=repo_root)
    if disk_receipt_path is not None:
        try:
            disk_receipt_text = disk_receipt_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            disk_receipt_path = None
            disk_receipt_text = ""

    combined_text = f"{text_blob}\n{disk_receipt_text}" if disk_receipt_text else text_blob

    # 3. Extract concrete failure evidence: file:line OR (command AND non-zero int exit_code).
    file_line = str(raw.get("file_line") or "").strip().replace("\\", "/")
    if file_line and not _FILE_LINE_RE.fullmatch(file_line):
        extracted_fl = extract_file_line(file_line)
        file_line = extracted_fl
    if not file_line:
        file_line = extract_file_line(combined_text)

    command = collapse_ws(
        raw.get("command") or raw.get("command_skeleton") or raw.get("cmd") or ""
    )
    if not command and disk_receipt_text:
        command = extract_command_from_text(disk_receipt_text)
    if not command and text_blob:
        command = extract_command_from_text(text_blob)

    raw_ec = raw.get("exit_code")
    exit_code: int | None = None
    if raw_ec is not None:
        if is_exact_int(raw_ec):
            exit_code = int(raw_ec)
        elif isinstance(raw_ec, bool):
            return None, "invalid_exit_code:bool"
    if exit_code is None and combined_text:
        exit_code = extract_exit_code_from_text(combined_text)

    has_file_line = bool(file_line)
    has_cmd_nonzero = bool(command) and exit_code is not None and exit_code != 0
    is_deopt = (
        str(raw.get("event_name") or "").lower() == "smartscript.deopt_bailout"
        or source == "deopt_bailout"
    )
    has_deopt_evidence = (
        is_deopt
        and bool(str(raw.get("deopt_code") or "").strip())
        and bool(str(raw.get("failed_assertion") or "").strip())
        and (has_file_line or (exit_code is not None and exit_code != 0))
    )

    has_sha_source = explicit_sha is not None or disk_receipt_path is not None
    if not (has_file_line or has_cmd_nonzero or has_deopt_evidence):
        if command:
            if exit_code is None:
                if not has_sha_source:
                    return None, "missing_exit_code_and_sha256"
                return None, "missing_exit_code"
            if exit_code == 0:
                return None, "zero_exit_code"
        return None, "missing_file_line_and_command"

    # 4. Compute SHA-256 ONLY from an existing verified on-disk receipt file when absent.
    final_sha = explicit_sha
    if final_sha is None:
        if disk_receipt_path is None:
            return None, "missing_receipt_sha256"
        try:
            final_sha = f"sha256:{sha256_file_hex(disk_receipt_path)}"
        except OSError:
            return None, "unreadable_receipt_file"

    # 5. Construct v2.0 scar fields & deterministic fingerprint.
    title = truncate(
        raw.get("title")
        or (f"Bug #{raw['number']}" if raw.get("number") is not None else "")
        or raw.get("symptom")
        or command
        or file_line
        or "Verified failure scar",
        120,
    )
    symptom = truncate(
        raw.get("symptom")
        or raw.get("failed_assertion")
        or raw.get("error")
        or raw.get("title")
        or command
        or file_line,
        240,
    )
    default_advice = (
        f"Avoid repeating failure at {file_line}; verify with targeted test before merging."
        if file_line
        else f"Guard command `{command[:80]}` (exit {exit_code}); add failing-case check."
    )
    antibody_advice = truncate(
        raw.get("antibody_advice") or raw.get("do_instead") or raw.get("advice") or default_advice,
        max_advice_chars,
    )
    do_instead = truncate(raw.get("do_instead") or antibody_advice, max_advice_chars)

    globs = as_str_list(raw.get("globs") or raw.get("owned_globs") or raw.get("file_globs"))
    if not globs and file_line:
        fl_path = file_line.rsplit(":", 1)[0]
        if fl_path:
            globs = [fl_path]
    tools = [t.lower() for t in as_str_list(raw.get("tools") or raw.get("tool_name"))]
    tags = sorted({t.lower() for t in as_str_list(raw.get("tags") or labels) if t})
    if source not in tags:
        tags.append(source)
    if "nc-rsi-1" not in tags:
        tags.append("nc-rsi-1")

    cmd_regex = build_command_regex(command)
    fingerprint = scar_fingerprint(
        source=source,
        symptom=symptom,
        tool=tools[0] if tools else "",
        command_pattern=command,
        globs=globs,
    )
    scar_id = f"scar-{fingerprint[:12]}"
    created_utc = format_utc(now_dt)
    expires_utc = format_utc(now_dt + timedelta(days=max(1, int(ttl_days))))
    severity = normalize_severity(raw.get("severity"), labels)
    final_receipt_ref = receipt_ref or (str(disk_receipt_path) if disk_receipt_path else final_sha)

    scar = scar_cls(
        schema_version=graveyard_schema,
        event="scar",
        id=scar_id,
        scar_id=scar_id,
        fingerprint=fingerprint,
        created_utc=created_utc,
        valid_from=created_utc,
        expires_utc=expires_utc,
        valid_to=expires_utc,
        ttl_days=int(ttl_days),
        ttl_waves=int(ttl_waves),
        invalid_at=None,
        superseded_by=None,
        trust_tier="receipt_verified",
        state="active",
        status="active",
        antibody_state="active",
        active=True,
        severity=severity,
        source=source,
        title=title,
        symptom=symptom,
        symptom_pattern=symptom,
        antibody_advice=antibody_advice,
        do_instead=do_instead,
        falsifying_receipt_sha256=final_sha,
        falsifying_receipt=final_receipt_ref,
        file_line=file_line,
        command=command,
        exit_code=exit_code,
        globs=globs,
        owned_globs=list(globs),
        tags=tags,
        tools=tools,
        trigger_matcher={
            "tools": tools,
            "file_globs": globs,
            "command_regex": cmd_regex,
        },
    )
    return scar, ""


def _scar_utility_key(
    scar: Mapping[str, Any],
    now_dt: datetime,
    *,
    facade: Any = None,
) -> tuple[int, float, str]:
    parse_iso_utc = _sym(facade, "_parse_iso_utc", _parse_iso_utc)
    extract_scar_id = _sym(facade, "_extract_scar_id", _extract_scar_id)
    return _sh_scar_utility_key(
        scar,
        now_dt,
        parse_iso_utc_fn=parse_iso_utc,
        extract_scar_id_fn=extract_scar_id,
    )


def _compile_graveyard_index(
    active_scars: Sequence[Mapping[str, Any]],
    *,
    graveyard_path: Path,
    now_dt: datetime,
    facade: Any = None,
) -> dict[str, Any]:
    max_active = _sym(facade, "_MAX_ACTIVE_SCARS", _MAX_ACTIVE_SCARS)
    max_advice = _sym(facade, "_MAX_ADVICE_CHARS", _MAX_ADVICE_CHARS)
    graveyard_schema = _sym(facade, "_GRAVEYARD_SCHEMA_VERSION", _GRAVEYARD_SCHEMA_VERSION)
    default_ttl_waves = _sym(facade, "DEFAULT_SCAR_TTL_WAVES", DEFAULT_SCAR_TTL_WAVES)
    scar_utility_key = _sym(facade, "_scar_utility_key", _scar_utility_key)
    extract_scar_id = _sym(facade, "_extract_scar_id", _extract_scar_id)
    truncate = _sym(facade, "_truncate", _truncate)
    as_str_list = _sym(facade, "_as_str_list", _as_str_list)
    is_exact_int = _sym(facade, "_is_exact_int", _is_exact_int)
    glob_prefix_key = _sym(facade, "_glob_prefix_key", _glob_prefix_key)
    extract_scar_tokens = _sym(facade, "_extract_scar_tokens", _extract_scar_tokens)
    sha256_file_hex = _sym(facade, "_sha256_file_hex", _sha256_file_hex)
    format_utc = _sym(facade, "_format_utc", _format_utc)

    ordered = sorted(
        active_scars,
        key=lambda s: scar_utility_key(s, now_dt),
        reverse=True,
    )[:max_active]

    scars_map: dict[str, dict[str, Any]] = {}
    by_tool: dict[str, list[str]] = {}
    by_glob_prefix: dict[str, list[str]] = {}
    by_token: dict[str, list[str]] = {}
    regex_candidates: list[dict[str, str]] = []

    for scar in ordered:
        sid = extract_scar_id(scar)
        if not sid:
            continue
        tm = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), Mapping) else {}
        cmd_regex = str(tm.get("command_regex") or "").strip()
        advice = truncate(
            scar.get("antibody_advice")
            or scar.get("do_instead")
            or scar.get("advice")
            or scar.get("symptom")
            or "",
            max_advice,
        )
        globs = as_str_list(scar.get("globs") or scar.get("owned_globs") or tm.get("file_globs"))
        tags = as_str_list(scar.get("tags"))
        tools = as_str_list(scar.get("tools") or tm.get("tools"))
        symptom = str(scar.get("symptom") or scar.get("symptom_pattern") or "").strip()
        title = str(scar.get("title") or symptom or sid).strip()

        scars_map[sid] = {
            "id": sid,
            "scar_id": sid,
            "title": title,
            "symptom": symptom,
            "advice": advice,
            "antibody_advice": advice,
            "cmd_regex": cmd_regex,
            "regex": cmd_regex,
            "globs": globs,
            "tags": tags,
            "active": True,
            "state": "active",
            "status": "active",
            "severity": str(scar.get("severity") or "P1").upper(),
            "source": str(scar.get("source") or "manual").lower(),
            "prevented_count": int(scar.get("prevented_count") or 0),
            "hit_count": int(scar.get("hit_count") or 0),
            "expires_utc": str(scar.get("expires_utc") or scar.get("valid_to") or ""),
            "ttl_waves": int(scar.get("ttl_waves") if is_exact_int(scar.get("ttl_waves")) else default_ttl_waves),
            "trust_tier": str(scar.get("trust_tier") or "receipt_verified"),
            "falsifying_receipt_sha256": str(scar.get("falsifying_receipt_sha256") or ""),
        }
        for tool in tools:
            by_tool.setdefault(tool.lower(), []).append(sid)
        for glob_pat in globs:
            pkey = glob_prefix_key(glob_pat)
            if pkey:
                by_glob_prefix.setdefault(pkey, []).append(sid)
        for tok in extract_scar_tokens(scar):
            by_token.setdefault(tok, []).append(sid)
        if cmd_regex:
            regex_candidates.append({"scar_id": sid, "cmd_regex": cmd_regex, "regex": cmd_regex})

    for mapping in (by_tool, by_glob_prefix, by_token):
        for key in list(mapping.keys()):
            mapping[key] = sorted(set(mapping[key]))

    source_sha = sha256_file_hex(graveyard_path) if graveyard_path.is_file() else ""
    now_iso = format_utc(now_dt)
    return {
        "schema_version": graveyard_schema,
        "updated_utc": now_iso,
        "built_utc": now_iso,
        "source_jsonl_sha256": source_sha,
        "active_count": len(scars_map),
        "max_active_cap": max_active,
        "scars": scars_map,
        "by_tool": dict(sorted(by_tool.items())),
        "by_glob_prefix": dict(sorted(by_glob_prefix.items())),
        "by_token": dict(sorted(by_token.items())),
        "regex_candidates": regex_candidates,
    }


def harvest_graveyard_antibodies(
    ops_dir: Path | str,
    *,
    repo_root: Path | str | None = None,
    friction_sources: Sequence[Path | str] | None = None,
    bug_issues: Sequence[Mapping[str, Any]] | None = None,
    dry_run: bool = True,
    ttl_days: int = DEFAULT_SCAR_TTL_DAYS,
    ttl_waves: int = DEFAULT_SCAR_TTL_WAVES,
    fetch_gh_bugs: bool = False,
    facade: Any = None,
) -> GraveyardHarvestReport:
    """Harvest receipt-verified v2.0 graveyard antibodies under fail-closed NC-RSI-1 gating."""
    t0 = time.perf_counter()
    ops_path = Path(ops_dir)
    root_path = Path(repo_root) if repo_root is not None else None
    graveyard_path = ops_path / "graveyard.jsonl"
    index_path = ops_path / "graveyard_scars_index.json"

    utc_now = _sym(facade, "_utc_now", _utc_now)
    format_utc = _sym(facade, "_format_utc", _format_utc)
    materialize = _sym(facade, "_materialize_existing_graveyard", _materialize_existing_graveyard)
    ensure_fp = _sym(facade, "_ensure_scar_fingerprint", _ensure_scar_fingerprint)
    collect_candidates = _sym(facade, "_collect_friction_candidates", _collect_friction_candidates)
    validate_candidate = _sym(facade, "_validate_and_promote_candidate", _validate_and_promote_candidate)
    cross_lock = _sym(facade, "_cross_process_lock", _cross_process_lock)
    compile_index = _sym(facade, "_compile_graveyard_index", _compile_graveyard_index)
    atomic_write_json = _sym(facade, "_atomic_write_json", _atomic_write_json)
    graveyard_schema = _sym(facade, "_GRAVEYARD_SCHEMA_VERSION", _GRAVEYARD_SCHEMA_VERSION)
    schema_version = _sym(facade, "SCHEMA_VERSION", SCHEMA_VERSION)
    report_cls = _sym(facade, "GraveyardHarvestReport", GraveyardHarvestReport)

    now_dt = utc_now()

    existing_active, existing_expired, _newly_expired = materialize(
        graveyard_path, now_dt
    )
    seen_fps: set[str] = {ensure_fp(s) for s in existing_active}

    warnings: list[str] = []
    candidates, sources_scanned = collect_candidates(
        ops_path,
        repo_root=root_path,
        friction_sources=friction_sources,
        bug_issues=bug_issues,
        fetch_gh_bugs=fetch_gh_bugs,
        warnings=warnings,
    )

    promoted: list[HarvestedScar] = []
    rejected_reasons: list[dict[str, str]] = []
    rejection_counts: Counter[str] = Counter()
    deduplicated = 0

    for raw in candidates:
        scar, reject_reason = validate_candidate(
            raw,
            ops_dir=ops_path,
            repo_root=root_path,
            now_dt=now_dt,
            ttl_days=ttl_days,
            ttl_waves=ttl_waves,
        )
        if scar is None:
            rejection_counts[reject_reason] += 1
            rejected_reasons.append(
                {
                    "origin": str(raw.get("_origin") or "unknown"),
                    "reason": reject_reason,
                }
            )
            continue
        if scar.fingerprint in seen_fps:
            deduplicated += 1
            continue
        seen_fps.add(scar.fingerprint)
        promoted.append(scar)

    final_active: list[dict[str, Any]] = list(existing_active) + [s.to_dict() for s in promoted]

    if not dry_run:
        ops_path.mkdir(parents=True, exist_ok=True)
        lock_path = ops_path / ".graveyard.lock"
        with cross_lock(lock_path):
            locked_active, locked_expired, locked_newly_expired = materialize(
                graveyard_path, now_dt
            )
            locked_fps = {ensure_fp(s) for s in locked_active}
            lines_to_append: list[str] = []
            now_iso = format_utc(now_dt)
            for exp_id, exp_reason in locked_newly_expired:
                exp_event = {
                    "schema_version": graveyard_schema,
                    "event": "expire",
                    "target_id": exp_id,
                    "scar_id": exp_id,
                    "expiry_condition": exp_reason,
                    "valid_to": now_iso,
                    "expires_utc": now_iso,
                    "created_utc": now_iso,
                }
                lines_to_append.append(json.dumps(exp_event, sort_keys=True, separators=(",", ":")))

            merged_active = list(locked_active)
            for scar in promoted:
                if scar.fingerprint in locked_fps:
                    continue
                locked_fps.add(scar.fingerprint)
                scar_dict = scar.to_dict()
                lines_to_append.append(json.dumps(scar_dict, sort_keys=True, separators=(",", ":")))
                merged_active.append(scar_dict)

            if lines_to_append:
                with graveyard_path.open("a", encoding="utf-8", newline="\n") as fh:
                    for line in lines_to_append:
                        fh.write(line + "\n")
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass

            index_payload = compile_index(
                merged_active,
                graveyard_path=graveyard_path,
                now_dt=now_dt,
            )
            atomic_write_json(index_path, index_payload)
            final_active = merged_active
            existing_expired = locked_expired

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return report_cls(
        schema_version=schema_version,
        dry_run=bool(dry_run),
        ops_dir=str(ops_path),
        sources_scanned=sources_scanned,
        candidates_seen=len(candidates),
        scars_promoted=len(promoted),
        scars_deduplicated=deduplicated,
        scars_rejected_unverified=len(rejected_reasons),
        scars_expired=len(existing_expired),
        active_scars_count=len(final_active),
        graveyard_path=str(graveyard_path),
        index_path=str(index_path),
        promoted_scars=[s.to_dict() for s in promoted],
        rejected_reasons=rejected_reasons,
        rejection_summary=dict(sorted(rejection_counts.items())),
        warnings=warnings,
        elapsed_ms=elapsed_ms,
    )
