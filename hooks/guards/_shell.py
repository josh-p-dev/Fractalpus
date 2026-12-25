"""Shell command segmentation, PowerShell variable expansion, and bus-event parsing."""

from __future__ import annotations

import re
from typing import Any

from ._context import _shell_split


_NON_EXEC_PREFIXES: tuple[str, ...] = (
    "git ",
    "echo ",
    "write-output ",
    "printf ",
    "#",
    "set-content ",
    "pytest ",
    "rg ",
    "select-string ",
    "write-host ",
)


_PYTEST_MOD_PREFIX_RE = re.compile(r"^(?:python3?|py)\s+(?:-\S+\s+)*-m\s+pytest\b", re.IGNORECASE)


_ORG_BUS_CMD_RE = re.compile(
    r"(?:org_bus\.py\b|\bfractalpus(?:\.exe)?[\"']?\s+bus\b|fractalpus_cli\.py[\"']?\s+bus\b|-m\s+scripts\.org_bus\b|-m\s+fractalpus(?:\.cli)?\s+bus\b)",
    re.IGNORECASE,
)


_BUS_LAUNCH_SUBCMD_RE = re.compile(r"\blaunch(?:-[a-z0-9]+)?\b", re.IGNORECASE)


_ROTATE_SHIFT_RE = re.compile(r"(?:\brotate-shift\b|--rotate-shift\b)", re.IGNORECASE)


_LAUNCH_SNIPER_RE = re.compile(r"\blaunch-sniper\b", re.IGNORECASE)


_BUS_CONTROL_SUBCMD_RE = re.compile(
    r"\b(?:launch(?:-[a-z0-9]+)?|status|watch|inbox|send|validate|retire|done|rotate-shift|rebind|prune-cards|audit-worktrees)\b",
    re.IGNORECASE,
)


_LEVEL_FLAG_RE = re.compile(
    r"[\"']?--lev(?:e(?:l)?)?[\"']?(?:=|\s+)(?P<val>[\"']?\$?[A-Za-z0-9_.-]+[\"']?)",
    re.IGNORECASE,
)


_PS_SCALAR_ASSIGN_RE = re.compile(
    r"^\s*\$(?P<var>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<val>\"[^\"]*\"|'[^']*'|[^\s;@()]+)\s*$"
)


_PS_ARRAY_ASSIGN_RE = re.compile(
    r"^\s*\$(?P<var>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*@\((?P<body>[^)]*)\)\s*$"
)


_PS_VAR_REF_RE = re.compile(r"[\$@]([A-Za-z_][A-Za-z0-9_]*)")


_DEPTH_LEVEL_RE = re.compile(r"^(?:l|level[-_\s]?)?(?P<num>\d+)$", re.IGNORECASE)


def _split_segments(cmd_text: str) -> list[str]:
    """Split shell command into quote-aware segments via `_shell_split`."""
    if not cmd_text:
        return []
    return _shell_split.split_shell_segments(cmd_text)


def _expand_command_candidates(cmd_text: str) -> list[str]:
    """Return `[cmd_text]` plus any wrapper-extracted inner commands (bounded depth)."""
    if not cmd_text:
        return []
    candidates = [cmd_text]
    for inner in _shell_split.detect_wrapper_commands(cmd_text):
        if inner and inner not in candidates:
            candidates.append(inner)
    return candidates


def _dequote_segment_tokens(seg: str) -> str:
    """Return a segment with outer quotes stripped per token for regex matching."""
    tokens, ok = _shell_split.tokenize_shell_segment(seg)
    if not tokens:
        return seg
    if ok:
        return " ".join(_shell_split.strip_shell_quotes(tok) for tok in tokens)
    # Fail-closed fallback on malformed quoting: drop quote chars so obfuscated tokens still match.
    return seg.replace('"', "").replace("'", "")


def _parse_ps_variables(cmd_text: str) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Parse simple PowerShell scalar and array assignments from `cmd_text`."""
    scalar_vars: dict[str, str] = {}
    array_vars: dict[str, list[str]] = {}
    # Split on statement separators (not parentheses) so PowerShell `@(...)` arrays stay intact.
    for seg in re.split(r"[;\r\n]+", cmd_text):
        stripped = seg.strip()
        if not stripped:
            continue
        m_arr = _PS_ARRAY_ASSIGN_RE.match(stripped)
        if m_arr:
            var_name = m_arr.group("var").lower()
            body = m_arr.group("body")
            tokens: list[str] = []
            for raw_tok in body.split(","):
                tok = raw_tok.strip().strip("\"'")
                if tok:
                    tokens.append(tok)
            if tokens:
                array_vars[var_name] = tokens
            continue
        m_sc = _PS_SCALAR_ASSIGN_RE.match(stripped)
        if m_sc:
            var_name = m_sc.group("var").lower()
            val = m_sc.group("val").strip().strip("\"'")
            if val:
                scalar_vars[var_name] = val
    return scalar_vars, array_vars


def _is_non_exec_segment(stripped: str) -> bool:
    low = stripped.lower()
    if low.startswith(_NON_EXEC_PREFIXES):
        return True
    if _PYTEST_MOD_PREFIX_RE.match(stripped):
        return True
    return False


def _normalize_line_continuations(cmd_text: str) -> str:
    """Join POSIX (``\\``) and PowerShell (`` ` ``) line continuations without inserting whitespace."""
    if not cmd_text:
        return ""
    return re.sub(r"[`\\][ \t]*\r?\n", "", cmd_text)


def _strip_unquoted_shell_comment(segment: str) -> str:
    """Strip an unquoted `# ...` comment from a single shell command segment."""
    if not segment or "#" not in segment:
        return segment
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(segment):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and not in_single:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            continue
        if ch == "#" and not in_single and not in_double:
            if idx == 0 or segment[idx - 1].isspace():
                return segment[:idx].rstrip()
    return segment


def _extract_level_values_from_candidate(cand: str, scalar_vars: dict[str, str]) -> list[str]:
    """Extract `--level` values from a bus launch candidate, handling quoted flags & values."""
    vals: list[str] = []
    tokens, ok = _shell_split.tokenize_shell_segment(cand)
    if ok and tokens:
        i = 0
        while i < len(tokens):
            tok = _shell_split.strip_shell_quotes(tokens[i])
            low = tok.lower()
            raw_val: str | None = None
            if low in ("--lev", "--leve", "--level") and i + 1 < len(tokens):
                raw_val = _shell_split.strip_shell_quotes(tokens[i + 1]).strip()
                i += 2
            elif "=" in tok:
                flag_part, val_part = tok.split("=", 1)
                if flag_part.lower() in ("--lev", "--leve", "--level"):
                    raw_val = _shell_split.strip_shell_quotes(val_part).strip()
                i += 1
            else:
                i += 1
            if raw_val:
                resolved = scalar_vars.get(raw_val[1:].lower()) if raw_val.startswith("$") else raw_val
                if resolved:
                    vals.append(resolved)
        if vals:
            return vals
    for match in _LEVEL_FLAG_RE.finditer(cand):
        raw_val = match.group("val").strip().strip("\"'")
        if not raw_val:
            continue
        resolved = scalar_vars.get(raw_val[1:].lower()) if raw_val.startswith("$") else raw_val
        if resolved:
            vals.append(resolved)
    return vals


def _iter_bus_launch_level_values(cmd_text: str) -> list[str]:
    """Extract `--level` argument values from `org_bus.py` / `fractalpus bus` launch segments."""
    if not cmd_text:
        return []
    values: list[str] = []
    for raw_cmd in _expand_command_candidates(cmd_text):
        norm_cmd = _shell_split.normalize_ps_command(_normalize_line_continuations(raw_cmd))
        scalar_vars, array_vars = _parse_ps_variables(norm_cmd)
        for seg in _split_segments(norm_cmd):
            stripped = _strip_unquoted_shell_comment(seg.strip())
            if not stripped or _is_non_exec_segment(stripped):
                continue
            dequoted = _dequote_segment_tokens(stripped)
            if not _ORG_BUS_CMD_RE.search(dequoted):
                continue
            candidates: list[str] = [stripped]
            for v_match in _PS_VAR_REF_RE.finditer(dequoted):
                v_key = v_match.group(1).lower()
                if v_key in array_vars:
                    candidates.append(stripped + " " + " ".join(array_vars[v_key]))
            for cand in candidates:
                cand_deq = _dequote_segment_tokens(cand)
                if not _BUS_LAUNCH_SUBCMD_RE.search(cand_deq):
                    continue
                values.extend(_extract_level_values_from_candidate(cand, scalar_vars))
    return values


def _iter_bus_launch_events(cmd_text: str) -> list[dict[str, Any]]:
    """Extract launch/rotate-shift events (subcmd, level values, flags) from `org_bus` segments."""
    if not cmd_text:
        return []
    events: list[dict[str, Any]] = []
    for raw_cmd in _expand_command_candidates(cmd_text):
        norm_cmd = _shell_split.normalize_ps_command(_normalize_line_continuations(raw_cmd))
        scalar_vars, array_vars = _parse_ps_variables(norm_cmd)
        for seg in _split_segments(norm_cmd):
            stripped = _strip_unquoted_shell_comment(seg.strip())
            if not stripped or _is_non_exec_segment(stripped):
                continue
            dequoted = _dequote_segment_tokens(stripped)
            if not _ORG_BUS_CMD_RE.search(dequoted):
                continue
            candidates: list[str] = [stripped]
            for v_match in _PS_VAR_REF_RE.finditer(dequoted):
                v_key = v_match.group(1).lower()
                if v_key in array_vars:
                    candidates.append(stripped + " " + " ".join(array_vars[v_key]))
            matched_subcmd = ""
            is_rotate = False
            is_sniper = False
            is_help = False
            has_manifest = False
            levels: list[str] = []
            seen_levels: set[str] = set()
            for cand in candidates:
                cand_deq = _dequote_segment_tokens(cand)
                sub_m = _BUS_LAUNCH_SUBCMD_RE.search(cand_deq)
                cand_rotate = bool(_ROTATE_SHIFT_RE.search(cand_deq))
                if not sub_m and not cand_rotate:
                    continue
                if sub_m and not matched_subcmd:
                    matched_subcmd = sub_m.group(0).lower()
                if cand_rotate:
                    is_rotate = True
                if _LAUNCH_SNIPER_RE.search(cand_deq):
                    is_sniper = True
                if re.search(r"(?:^|\s)(?:--help|-h)(?:\s|$)", cand_deq):
                    is_help = True
                if re.search(
                    r"(?:^|\s)--manifest(?:=|\s+)(?:\"[^\"]+\"|'[^']+'|[^\s;|&\"'-][^\s;|&]*)",
                    cand_deq,
                    re.IGNORECASE,
                ):
                    has_manifest = True
                for resolved in _extract_level_values_from_candidate(cand, scalar_vars):
                    if resolved and resolved.lower() not in seen_levels:
                        seen_levels.add(resolved.lower())
                        levels.append(resolved)
            if matched_subcmd or is_rotate:
                events.append({
                    "subcmd": matched_subcmd or "rotate-shift",
                    "levels": levels,
                    "is_rotate": is_rotate,
                    "is_sniper": is_sniper,
                    "is_help": is_help,
                    "has_manifest": has_manifest,
                })
    return events


def _count_launch_one_calls(cmd_text: str) -> int:
    """Count `launch-one` subcommand invocations inside `cmd_text`."""
    return sum(1 for ev in _iter_bus_launch_events(cmd_text) if ev["subcmd"] == "launch-one")
