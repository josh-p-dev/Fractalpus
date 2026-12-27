"""Fast negative-ledger antibody mining, compilation, persistence, and gating.

Pure Python 3.10+ stdlib module with zero network calls and sub-millisecond
predicate checks over dispatch and pre-PR contexts.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any

try:
    from fractalpus.jev_cells.cache_keys import scrub_egress_text as _scrub_egress_text
except Exception:  # pragma: no cover - optional reuse fallback
    _scrub_egress_text = None

_ORGAN_ID = "fractalpus.immune.negative_ledger_antibodies"

_SUCCESS_STATUSES: frozenset[str] = frozenset(
    {"ok", "passed", "merged", "completed", "success"}
)
_BLOCK_SEVERITIES: frozenset[str] = frozenset({"block", "critical", "error"})

# Additional secret / local-path redaction patterns layered over scrub_egress_text.
_WIN_USER_PATH_RE = re.compile(r"(?i)([A-Z]:[\\/]+Users[\\/]+)([^\\/\s\"'&;,\]\)]+)")
_POSIX_USER_PATH_RE = re.compile(r"(/(?:Users|home)/)([^/\s\"'&;,\]\)]+)")
_BEARER_RE = re.compile(r"(?i)\bbearer(?:\s+|%20|\+)[^\s\"'&;,\]\)]+")
_PREFIX_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{10,}|ghp_[A-Za-z0-9]{12,}|gho_[A-Za-z0-9]{12,}|"
    r"github_pat_[A-Za-z0-9_]{16,}|AIza[0-9A-Za-z_-]{16,}|AKIA[0-9A-Z]{16}|"
    r"xox[baprs]-[A-Za-z0-9-]{8,})\b"
)
_QUOTED_KV_SECRET_RE = re.compile(
    r"(?i)(['\"]?\b(?:api_?key|access_?token|auth_?token|refresh_?token|token|secret|"
    r"password|passwd)\b['\"]?\s*[:=]\s*)(['\"])([^'\"\r\n]+)\2"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(api_?key|access_?token|auth_?token|refresh_?token|token|secret|"
    r"password|passwd)\s*[:=]\s*([^\s\"'&;,\]\)\}]+)"
)
_DOTENV_ASSIGN_RE = re.compile(
    r"\b([A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|DSN|URI)[A-Z0-9_]*)\s*=\s*"
    r"(?:(['\"])([^'\"\r\n]+)\2|([^\s'\"&;,\])\}]+))"
)
_GLOB_CHARS_RE = re.compile(r"[*?\[\]]")
_WORD_SPLIT_RE = re.compile(r"[^a-z0-9_.-]+")


def _redact_dotenv_match(match: re.Match[str]) -> str:
    key = match.group(1)
    quote = match.group(2)
    if quote:
        return f"{key}={quote}[REDACTED]{quote}"
    return f"{key}=[REDACTED]"


def scrub_local_paths_and_secrets(text: str) -> str:
    """Redact local user paths, credentials, tokens, and .env assignments."""
    if not text:
        return ""
    out = str(text)
    if _scrub_egress_text is not None:
        out = _scrub_egress_text(out)
    out = _BEARER_RE.sub("Bearer [REDACTED]", out)
    out = _PREFIX_TOKEN_RE.sub("[REDACTED]", out)
    out = _DOTENV_ASSIGN_RE.sub(_redact_dotenv_match, out)
    out = _QUOTED_KV_SECRET_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]{m.group(2)}", out
    )
    out = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", out)

    userprofile = os.environ.get("USERPROFILE", "")
    if userprofile:
        out = out.replace(userprofile, "<USERPROFILE>")
        out = out.replace(userprofile.replace("\\", "/"), "<USERPROFILE>")
    try:
        home_str = str(Path.home())
        if home_str:
            out = out.replace(home_str, "<USERPROFILE>")
            out = out.replace(home_str.replace("\\", "/"), "<USERPROFILE>")
    except Exception:
        pass
    out = _WIN_USER_PATH_RE.sub(r"\1<user>", out)
    out = _POSIX_USER_PATH_RE.sub(r"\1<user>", out)
    return out


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _norm_path(value: str) -> str:
    cleaned = scrub_local_paths_and_secrets(value).strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _fast_norm_path(value: str) -> str:
    cleaned = value.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lower()


def _norm_str(value: Any, *, scrub: bool = True) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return scrub_local_paths_and_secrets(text) if scrub else text


def _norm_tuple(
    value: Any,
    *,
    lower: bool = False,
    is_path: bool = False,
    scrub: bool = True,
) -> tuple[str, ...]:
    if value is None:
        return ()
    raw_items: Iterable[Any]
    if isinstance(value, str):
        raw_items = (value,)
    elif isinstance(value, (bytes, bytearray)):
        raw_items = (value.decode("utf-8", errors="replace"),)
    elif isinstance(value, Iterable):
        raw_items = value
    else:
        raw_items = (value,)

    seen: set[str] = set()
    result: list[str] = []
    for item in raw_items:
        if item is None:
            continue
        text = str(item).strip()
        if not text:
            continue
        if is_path:
            text = _norm_path(text)
        elif scrub:
            text = scrub_local_paths_and_secrets(text)
        if lower:
            text = text.lower()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return tuple(sorted(result))


def _first_present(record: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in record and record[key] not in (None, "", [], ()):
            return record[key]
    return None


def _collect_items(record: Mapping[str, Any], *keys: str) -> list[Any]:
    items: list[Any] = []
    for key in keys:
        val = record.get(key)
        if val is None or val == "":
            continue
        if isinstance(val, (str, bytes, bytearray)):
            items.append(val)
        elif isinstance(val, Iterable):
            items.extend(val)
        else:
            items.append(val)
    return items


def _compute_signature_key(
    *,
    file_patterns: tuple[str, ...],
    command_patterns: tuple[str, ...],
    error_patterns: tuple[str, ...],
    anti_pattern_tags: tuple[str, ...],
    subsystem: str,
) -> str:
    payload = {
        "file_patterns": sorted(fp.lower() for fp in file_patterns),
        "command_patterns": sorted(cp.lower() for cp in command_patterns),
        "error_patterns": sorted(ep.lower() for ep in error_patterns),
        "anti_pattern_tags": sorted(tp.lower() for tp in anti_pattern_tags),
        "subsystem": subsystem.lower().strip(),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def _compute_antibody_id(signature_key: str) -> str:
    digest = hashlib.sha256(signature_key.encode("utf-8")).hexdigest()[:16]
    return f"ab-{digest}"


def _is_auto_revert_record(record: Mapping[str, Any]) -> bool:
    for flag_key in ("is_auto_revert", "auto_revert", "reverted"):
        if bool(record.get(flag_key)):
            return True
    for text_key in ("event", "type", "action", "verdict", "outcome", "status", "reason", "source"):
        val = record.get(text_key)
        if isinstance(val, str) and "auto_revert" in val.lower():
            return True
    return False


def _should_skip_trajectory(record: Mapping[str, Any]) -> bool:
    if _is_auto_revert_record(record):
        return False
    status = str(record.get("status") or record.get("outcome") or "").strip().lower()
    return status in _SUCCESS_STATUSES


def _normalize_entry_from_mapping(
    record: Mapping[str, Any],
    *,
    source: str,
    index: int,
) -> NegativeLedgerEntry | None:
    if _should_skip_trajectory(record):
        return None

    is_auto_revert = _is_auto_revert_record(record)
    file_patterns = _norm_tuple(
        _collect_items(record, "file_patterns", "files", "changed_files", "owned_globs", "paths", "file"),
        is_path=True,
    )
    command_patterns = _norm_tuple(
        _collect_items(record, "command_patterns", "commands", "command", "cmd", "tools", "tool"),
        lower=True,
    )
    error_patterns = _norm_tuple(
        _collect_items(record, "error_patterns", "errors", "error", "error_text", "stderr", "exception"),
        lower=True,
    )
    anti_pattern_tags = _norm_tuple(
        _collect_items(record, "anti_pattern_tags", "tags", "labels", "anti_patterns"),
        lower=True,
    )
    subsystem = _norm_str(_first_present(record, "subsystem", "domain", "component", "area")).lower()
    summary = _norm_str(
        _first_present(record, "summary", "reason", "description", "title", "message")
        or (error_patterns[0] if error_patterns else "")
    )
    safe_alternative = _norm_str(
        _first_present(record, "safe_alternative", "remediation", "fix", "mitigation", "recommendation")
        or "Inspect prior failure receipt and apply a verified alternative approach."
    )
    raw_severity = _norm_str(_first_present(record, "severity", "level")).lower()
    if is_auto_revert or raw_severity in _BLOCK_SEVERITIES:
        severity = "block"
    else:
        severity = "warn"

    receipt_id = _norm_str(_first_present(record, "receipt_id", "id", "entry_id", "run_id"))
    created_at = _norm_str(_first_present(record, "created_at", "timestamp", "ts")) or _utc_now_iso()

    sig_input = _first_present(record, "signature_key", "signature")
    if isinstance(sig_input, str) and sig_input.strip():
        signature_key = scrub_local_paths_and_secrets(sig_input.strip())
    else:
        signature_key = _compute_signature_key(
            file_patterns=file_patterns,
            command_patterns=command_patterns,
            error_patterns=error_patterns,
            anti_pattern_tags=anti_pattern_tags,
            subsystem=subsystem,
        )

    raw_entry_id = _first_present(record, "entry_id", "id")
    if isinstance(raw_entry_id, str) and raw_entry_id.strip():
        entry_id = scrub_local_paths_and_secrets(raw_entry_id.strip())
    else:
        seed = f"{source}:{index}:{signature_key}:{receipt_id}"
        entry_id = f"nle-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:16]}"

    return NegativeLedgerEntry(
        entry_id=entry_id,
        source=source,
        signature_key=signature_key,
        file_patterns=file_patterns,
        command_patterns=command_patterns,
        error_patterns=error_patterns,
        anti_pattern_tags=anti_pattern_tags,
        subsystem=subsystem,
        summary=summary,
        safe_alternative=safe_alternative,
        is_auto_revert=is_auto_revert,
        severity=severity,
        receipt_id=receipt_id,
        created_at=created_at,
    )


def _match_file_pattern(path: str, pattern: str) -> bool:
    p_low = pattern.lower()
    f_low = path.lower()
    if not p_low or not f_low:
        return False
    if _GLOB_CHARS_RE.search(p_low):
        return fnmatch.fnmatchcase(f_low, p_low)
    return f_low == p_low or f_low.endswith(f"/{p_low}")


def _extract_context_fields(
    context: Mapping[str, Any],
) -> tuple[tuple[str, ...], tuple[str, ...], str, str, frozenset[str], frozenset[str], str]:
    files = tuple(
        _fast_norm_path(str(x))
        for x in _collect_items(context, "files", "changed_files", "owned_globs", "paths", "file")
        if str(x).strip()
    )
    commands = tuple(
        str(x).strip().lower()
        for x in _collect_items(context, "commands", "command", "cmd", "tools", "tool")
        if str(x).strip()
    )
    text_parts = [
        str(context[k]).strip().lower()
        for k in ("brief", "description", "diff", "title", "summary", "proposal", "patch")
        if context.get(k)
    ]
    text = "\n".join(text_parts)
    error_parts = [
        str(context[k]).strip().lower()
        for k in ("error", "error_text", "stderr", "traceback", "exception")
        if context.get(k)
    ]
    error_text = "\n".join(error_parts)
    tags = frozenset(
        str(x).strip().lower()
        for x in _collect_items(context, "tags", "anti_pattern_tags", "labels")
        if str(x).strip()
    )
    text_tokens = frozenset(tok for tok in _WORD_SPLIT_RE.split(text) if tok)
    subsystem = str(
        _first_present(context, "subsystem", "domain", "component", "area") or ""
    ).strip().lower()
    return files, commands, text, error_text, tags, text_tokens, subsystem


@dataclass(frozen=True)
class NegativeLedgerEntry:
    """Normalized record mined from graveyard, negative ledger, or failed trajectories."""

    entry_id: str
    source: str
    signature_key: str
    file_patterns: tuple[str, ...]
    command_patterns: tuple[str, ...]
    error_patterns: tuple[str, ...]
    anti_pattern_tags: tuple[str, ...]
    subsystem: str
    summary: str
    safe_alternative: str
    is_auto_revert: bool
    severity: str
    receipt_id: str
    created_at: str


@dataclass(frozen=True)
class NegativeLedgerAntibody:
    """Compiled fast-matching antibody derived from one or more negative-ledger entries."""

    antibody_id: str
    signature_key: str
    file_patterns: tuple[str, ...]
    command_patterns: tuple[str, ...]
    error_patterns: tuple[str, ...]
    anti_pattern_tags: tuple[str, ...]
    subsystem: str
    counterfactual_warning: str
    safe_alternative: str
    severity: str
    source_receipt_ids: tuple[str, ...]
    auto_revert_count: int
    created_at: str

    def _matches_extracted(
        self,
        extracted: tuple[tuple[str, ...], tuple[str, ...], str, str, frozenset[str], frozenset[str], str],
    ) -> bool:
        fp_norm = tuple(_fast_norm_path(p) for p in self.file_patterns if p and p.strip())
        cp_norm = tuple(p.strip().lower() for p in self.command_patterns if p and p.strip())
        ep_norm = tuple(p.strip().lower() for p in self.error_patterns if p and p.strip())
        tp_norm = tuple(p.strip().lower() for p in self.anti_pattern_tags if p and p.strip())
        if not (fp_norm or cp_norm or ep_norm or tp_norm):
            return False
        ctx_files, ctx_cmds, ctx_text, ctx_err, ctx_tags, ctx_tokens, ctx_sub = extracted
        sub_norm = self.subsystem.strip().lower()
        if sub_norm and ctx_sub and sub_norm != ctx_sub:
            return False

        file_match = (
            any(_match_file_pattern(f, p) for p in fp_norm for f in ctx_files)
            if fp_norm and ctx_files
            else False
        )
        cmd_match = (
            any(
                any(p in c for c in ctx_cmds) or (len(p) >= 3 and p in ctx_text)
                for p in cp_norm
            )
            if cp_norm
            else False
        )
        err_match = (
            any((p in ctx_err) or (p in ctx_text) for p in ep_norm)
            if ep_norm
            else False
        )
        tag_match = (
            any((p in ctx_tags) or (p in ctx_tokens) for p in tp_norm)
            if tp_norm
            else False
        )

        secondary_match = cmd_match or err_match or tag_match
        if fp_norm and (cp_norm or ep_norm or tp_norm):
            return file_match and secondary_match
        if fp_norm:
            return file_match
        return secondary_match

    @property
    def fast_predicate(self) -> Callable[[Mapping[str, Any]], bool]:
        """Return a pre-normalized, sub-millisecond matching closure."""
        fp_norm = tuple(_fast_norm_path(p) for p in self.file_patterns if p and p.strip())
        cp_norm = tuple(p.strip().lower() for p in self.command_patterns if p and p.strip())
        ep_norm = tuple(p.strip().lower() for p in self.error_patterns if p and p.strip())
        tp_norm = tuple(p.strip().lower() for p in self.anti_pattern_tags if p and p.strip())
        sub_norm = self.subsystem.strip().lower()
        has_any_pattern = bool(fp_norm or cp_norm or ep_norm or tp_norm)
        has_secondary = bool(cp_norm or ep_norm or tp_norm)

        def _predicate(context: Mapping[str, Any]) -> bool:
            if not has_any_pattern or not isinstance(context, Mapping):
                return False
            ctx_files, ctx_cmds, ctx_text, ctx_err, ctx_tags, ctx_tokens, ctx_sub = (
                _extract_context_fields(context)
            )
            if sub_norm and ctx_sub and sub_norm != ctx_sub:
                return False

            file_match = (
                any(_match_file_pattern(f, p) for p in fp_norm for f in ctx_files)
                if fp_norm and ctx_files
                else False
            )
            cmd_match = (
                any(
                    any(p in c for c in ctx_cmds) or (len(p) >= 3 and p in ctx_text)
                    for p in cp_norm
                )
                if cp_norm
                else False
            )
            err_match = (
                any((p in ctx_err) or (p in ctx_text) for p in ep_norm)
                if ep_norm
                else False
            )
            tag_match = (
                any((p in ctx_tags) or (p in ctx_tokens) for p in tp_norm)
                if tp_norm
                else False
            )

            secondary_match = cmd_match or err_match or tag_match
            if fp_norm and has_secondary:
                return file_match and secondary_match
            if fp_norm:
                return file_match
            return secondary_match

        return _predicate

    def matches(self, context: Mapping[str, Any]) -> bool:
        """Return True when ``context`` meaningfully matches this antibody."""
        return self.fast_predicate(context)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this antibody to a JSON-compatible dictionary."""
        return {
            "antibody_id": self.antibody_id,
            "signature_key": self.signature_key,
            "file_patterns": list(self.file_patterns),
            "command_patterns": list(self.command_patterns),
            "error_patterns": list(self.error_patterns),
            "anti_pattern_tags": list(self.anti_pattern_tags),
            "subsystem": self.subsystem,
            "counterfactual_warning": self.counterfactual_warning,
            "safe_alternative": self.safe_alternative,
            "severity": self.severity,
            "source_receipt_ids": list(self.source_receipt_ids),
            "auto_revert_count": int(self.auto_revert_count),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> NegativeLedgerAntibody:
        """Deserialize an antibody from a mapping, raising ValueError if invalid."""
        if not isinstance(data, Mapping):
            raise ValueError("antibody record must be a mapping")
        antibody_id = _norm_str(data.get("antibody_id"))
        signature_key = _norm_str(data.get("signature_key"))
        if not antibody_id or not signature_key:
            raise ValueError("antibody requires non-empty 'antibody_id' and 'signature_key'")
        raw_severity = _norm_str(data.get("severity")).lower()
        severity = "block" if raw_severity in _BLOCK_SEVERITIES else "warn"
        auto_revert_count = int(data.get("auto_revert_count", 0) or 0)
        if auto_revert_count < 0:
            raise ValueError("auto_revert_count cannot be negative")
        return cls(
            antibody_id=antibody_id,
            signature_key=signature_key,
            file_patterns=_norm_tuple(data.get("file_patterns"), is_path=True),
            command_patterns=_norm_tuple(data.get("command_patterns"), lower=True),
            error_patterns=_norm_tuple(data.get("error_patterns"), lower=True),
            anti_pattern_tags=_norm_tuple(data.get("anti_pattern_tags"), lower=True),
            subsystem=_norm_str(data.get("subsystem")).lower(),
            counterfactual_warning=_norm_str(data.get("counterfactual_warning")),
            safe_alternative=_norm_str(data.get("safe_alternative")),
            severity=severity,
            source_receipt_ids=_norm_tuple(data.get("source_receipt_ids")),
            auto_revert_count=auto_revert_count,
            created_at=_norm_str(data.get("created_at")) or _utc_now_iso(),
        )


@dataclass(frozen=True)
class AntibodyEvaluationResult:
    """Result of evaluating a dispatch or pre-PR context against compiled antibodies."""

    stage: str
    action: str
    prevented_dead_end: bool
    matched_antibody_ids: tuple[str, ...]
    warnings: tuple[str, ...]
    eval_latency_ms: float
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]


def _mine_jsonl_file(path: Path | str | None, *, source: str) -> tuple[list[NegativeLedgerEntry], int]:
    if path is None:
        return [], 0
    file_path = Path(path)
    if not file_path.is_file():
        return [], 0
    entries: list[NegativeLedgerEntry] = []
    skipped = 0
    with file_path.open("r", encoding="utf-8", errors="replace") as fh:
        for idx, raw_line in enumerate(fh):
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                skipped += 1
                continue
            if not isinstance(parsed, Mapping):
                skipped += 1
                continue
            entry = _normalize_entry_from_mapping(parsed, source=source, index=idx)
            if entry is not None:
                entries.append(entry)
    return entries, skipped


def mine_negative_ledger(
    graveyard_path: Path | str | None = None,
    negative_ledger_path: Path | str | None = None,
    trajectories: Iterable[Mapping[str, Any]] | None = None,
) -> tuple[list[NegativeLedgerEntry], int]:
    """Mine graveyard JSONL, negative-ledger JSONL, and failed trajectories.

    Returns ``(entries, skipped_malformed_count)``.
    """
    entries: list[NegativeLedgerEntry] = []
    skipped = 0

    gy_entries, gy_skipped = _mine_jsonl_file(graveyard_path, source="graveyard")
    entries.extend(gy_entries)
    skipped += gy_skipped

    nl_entries, nl_skipped = _mine_jsonl_file(negative_ledger_path, source="negative_ledger")
    entries.extend(nl_entries)
    skipped += nl_skipped

    if trajectories is not None:
        for idx, item in enumerate(trajectories):
            if not isinstance(item, Mapping):
                skipped += 1
                continue
            entry = _normalize_entry_from_mapping(item, source="trajectory", index=idx)
            if entry is not None:
                entries.append(entry)

    return entries, skipped


def compile_antibodies(
    entries: Sequence[NegativeLedgerEntry],
) -> list[NegativeLedgerAntibody]:
    """Deduplicate entries by signature_key and compile deterministic antibodies."""
    grouped: dict[str, list[NegativeLedgerEntry]] = {}
    for entry in entries:
        grouped.setdefault(entry.signature_key, []).append(entry)

    compiled: list[NegativeLedgerAntibody] = []
    for sig_key in sorted(grouped):
        group = grouped[sig_key]
        file_patterns = tuple(sorted({p for e in group for p in e.file_patterns if p}))
        command_patterns = tuple(sorted({p for e in group for p in e.command_patterns if p}))
        error_patterns = tuple(sorted({p for e in group for p in e.error_patterns if p}))
        anti_pattern_tags = tuple(sorted({t for e in group for t in e.anti_pattern_tags if t}))
        subsystems = sorted({e.subsystem for e in group if e.subsystem})
        subsystem = subsystems[0] if subsystems else ""
        receipt_ids = tuple(sorted({e.receipt_id for e in group if e.receipt_id}))
        auto_revert_count = sum(1 for e in group if e.is_auto_revert)
        is_block = auto_revert_count > 0 or any(
            e.severity.lower() in _BLOCK_SEVERITIES for e in group
        )
        severity = "block" if is_block else "warn"

        alt_candidates = [e.safe_alternative for e in group if e.is_auto_revert and e.safe_alternative]
        if not alt_candidates:
            alt_candidates = [e.safe_alternative for e in group if e.safe_alternative]
        safe_alternative = (
            alt_candidates[0]
            if alt_candidates
            else "Inspect prior failure receipt and choose a verified safe alternative."
        )

        summaries = [e.summary for e in group if e.summary]
        lead_summary = summaries[0] if summaries else f"signature {sig_key}"
        revert_note = (
            f" ({auto_revert_count} AUTO_REVERT)"
            if auto_revert_count > 0
            else ""
        )
        counterfactual_warning = scrub_local_paths_and_secrets(
            f"Prior failure matched ({len(group)} record(s){revert_note}): {lead_summary}. "
            f"Safe alternative: {safe_alternative}"
        )

        timestamps = sorted(e.created_at for e in group if e.created_at)
        created_at = timestamps[0] if timestamps else _utc_now_iso()

        compiled.append(
            NegativeLedgerAntibody(
                antibody_id=_compute_antibody_id(sig_key),
                signature_key=sig_key,
                file_patterns=file_patterns,
                command_patterns=command_patterns,
                error_patterns=error_patterns,
                anti_pattern_tags=anti_pattern_tags,
                subsystem=subsystem,
                counterfactual_warning=counterfactual_warning,
                safe_alternative=safe_alternative,
                severity=severity,
                source_receipt_ids=receipt_ids,
                auto_revert_count=auto_revert_count,
                created_at=created_at,
            )
        )

    compiled.sort(key=lambda ab: ab.antibody_id)
    return compiled


def save_antibodies(
    antibodies: Sequence[NegativeLedgerAntibody],
    path: Path | str,
) -> None:
    """Atomically save compiled antibodies as ``.json`` array or ``.jsonl``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = [ab.to_dict() for ab in antibodies]

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            if target.suffix.lower() == ".jsonl":
                for item in serialized:
                    fh.write(json.dumps(item, sort_keys=True, ensure_ascii=True))
                    fh.write("\n")
            else:
                json.dump(serialized, fh, indent=2, sort_keys=True, ensure_ascii=True)
                fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_antibodies(path: Path | str) -> tuple[list[NegativeLedgerAntibody], int]:
    """Load antibodies from ``.json`` or ``.jsonl``, skipping corrupt entries."""
    target = Path(path)
    if not target.is_file():
        return [], 0

    antibodies: list[NegativeLedgerAntibody] = []
    skipped = 0

    if target.suffix.lower() == ".jsonl":
        with target.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                    antibodies.append(NegativeLedgerAntibody.from_dict(parsed))
                except (json.JSONDecodeError, TypeError, ValueError):
                    skipped += 1
        return antibodies, skipped

    try:
        raw_text = target.read_text(encoding="utf-8", errors="replace")
        parsed = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError):
        return [], 1

    if not isinstance(parsed, list):
        return [], 1

    for item in parsed:
        try:
            antibodies.append(NegativeLedgerAntibody.from_dict(item))
        except (TypeError, ValueError):
            skipped += 1
    return antibodies, skipped


def _evaluate(
    stage: str,
    context: Mapping[str, Any],
    antibodies: Sequence[NegativeLedgerAntibody],
    *,
    consumer_id: str,
) -> AntibodyEvaluationResult:
    start = time.perf_counter()
    matched_ids: list[str] = []
    warnings: list[str] = []
    should_block = False

    extracted = _extract_context_fields(context) if isinstance(context, Mapping) else None
    for ab in antibodies:
        if extracted is not None and ab._matches_extracted(extracted):
            matched_ids.append(ab.antibody_id)
            warnings.append(ab.counterfactual_warning)
            if ab.severity.lower() in _BLOCK_SEVERITIES:
                should_block = True

    if should_block:
        action = "BLOCK"
    elif matched_ids:
        action = "WARN"
    else:
        action = "ALLOW"

    prevented_dead_end = action != "ALLOW"
    elapsed_ms = (time.perf_counter() - start) * 1000.0

    receipt_seed = f"{stage}:{consumer_id}:{action}:{','.join(sorted(matched_ids))}"
    receipt_id = f"antibody:{stage}:{hashlib.sha256(receipt_seed.encode('utf-8')).hexdigest()[:12]}"

    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": f"{_ORGAN_ID}:{stage}",
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if prevented_dead_end else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(prevented_dead_end),
            "before": f"{stage}:ALLOW",
            "after": f"{stage}:{action}",
            "receipt_id": receipt_id,
        },
    }

    return AntibodyEvaluationResult(
        stage=stage,
        action=action,
        prevented_dead_end=prevented_dead_end,
        matched_antibody_ids=tuple(matched_ids),
        warnings=tuple(warnings),
        eval_latency_ms=elapsed_ms,
        decision_contract=decision_contract,
        decision_effect=decision_effect,
    )


def evaluate_pre_dispatch(
    context: Mapping[str, Any],
    antibodies: Sequence[NegativeLedgerAntibody],
    *,
    consumer_id: str = "fractalpus.bus.dispatch",
) -> AntibodyEvaluationResult:
    """Evaluate a dispatch proposal against compiled negative-ledger antibodies."""
    return _evaluate("pre_dispatch", context, antibodies, consumer_id=consumer_id)


def evaluate_pre_pr(
    context: Mapping[str, Any],
    antibodies: Sequence[NegativeLedgerAntibody],
    *,
    consumer_id: str = "fractalpus.pr.gate",
) -> AntibodyEvaluationResult:
    """Evaluate a pre-PR proposal against compiled negative-ledger antibodies."""
    return _evaluate("pre_pr", context, antibodies, consumer_id=consumer_id)


__all__ = [
    "AntibodyEvaluationResult",
    "NegativeLedgerAntibody",
    "NegativeLedgerEntry",
    "compile_antibodies",
    "evaluate_pre_dispatch",
    "evaluate_pre_pr",
    "load_antibodies",
    "mine_negative_ledger",
    "save_antibodies",
    "scrub_local_paths_and_secrets",
]
