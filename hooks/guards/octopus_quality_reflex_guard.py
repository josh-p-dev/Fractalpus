"""Fast PreToolUse quality reflex guard for Octopus Harness edits.

Pure-stdlib, zero-side-effect-on-import guard cell that:
1. Extracts target file paths, edited content, and shell commands from
   PreToolUse hook payloads (supporting both camelCase and snake_case keys).
2. Enforces Bucket-A with the standard library, even in a standalone plugin.
3. Runs additional security, advisory and ledger checks when installed.
"""

from __future__ import annotations

from contextlib import contextmanager
import ntpath
import os
import re
import sys
import threading
import time
from pathlib import Path, PureWindowsPath
from typing import Any, Iterator

_ZERO_FILE_LEDGER_LOCK = threading.Lock()


@contextmanager
def _suppress_zero_file_ledger_writes(fast_reflex_mod: Any, *, enabled: bool) -> Iterator[None]:
    """Prevent files_checked==0 probes with zero violations from inflating capability_ledger.jsonl."""
    if not enabled:
        yield
        return
    with _ZERO_FILE_LEDGER_LOCK:
        orig_emit = getattr(fast_reflex_mod, "emit_organ_receipt", None)
        if not callable(orig_emit):
            yield
            return

        def _filtered_emit(
            target_ledger: Any,
            *,
            organ: str,
            execution_id: str,
            elapsed_ms: float,
            effective: bool,
            detail: dict[str, Any] | None = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            det = detail if isinstance(detail, dict) else {}
            files_checked = det.get("files_checked")
            violations_caught = det.get("violations_caught") or 0
            is_blocked = bool(det.get("blocked"))
            if files_checked == 0 and violations_caught == 0 and not is_blocked:
                return {"ok": True, "events": [], "suppressed_zero_files": True}
            return orig_emit(
                target_ledger,
                organ=organ,
                execution_id=execution_id,
                elapsed_ms=elapsed_ms,
                effective=effective,
                detail=detail,
                **kwargs,
            )

        fast_reflex_mod.emit_organ_receipt = _filtered_emit
        try:
            yield
        finally:
            fast_reflex_mod.emit_organ_receipt = orig_emit

from . import GuardContext, register_guard
from ._context import (
    _extract_command_text,
    _extract_patch_texts,
    _extract_target_paths,
    _extract_written_text,
    _is_command_tool,
)
from ._responses import _deny_response

# Keep these thresholds in sync with octopus_reflexes.fast_reflex. This copy
# must work when the host interpreter cannot import any Fractalpus package.
_SECRET_RULES = (
    ("SEC-GHP", "ghp_", re.compile(r"\bghp_[A-Za-z0-9]{20,}")),
    ("SEC-GHPAT", "github_pat_", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("SEC-SK", "sk-", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")),
    ("SEC-AIZA", "AIza", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}")),
    ("SEC-AKIA", "AKIA", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("SEC-XOX", "xox", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("SEC-PRIVKEY", "-----BEGIN ", re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")),
)
_REDIRECT_RE = re.compile(r""">[>|&]?\s*(?:"([^"]+)"|'([^']+)'|([^\s;&|<>()'"]+))""")
# Mirror guard_universal_safety._FALLBACK_FORBIDDEN_PATTERNS in standalone mode.
_FORBIDDEN_NAMES = {
    ".env", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "credentials.json", "secrets.json",
    "application_default_credentials.json",
}
_SAFE_ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})


def _forbidden_path(path: str) -> bool:
    # Check external targets lexically, including Windows stream aliases.
    target = PureWindowsPath(ntpath.normpath(path))
    basename = target.name.lower().rstrip(" .")
    return any(
        name in _FORBIDDEN_NAMES
        or (name == "credentials" and target.parent.name.lower().rstrip(" .") == ".aws")
        or (name.startswith(".env.") and name not in _SAFE_ENV_TEMPLATES)
        or name.endswith((".pem", ".key", ".p12", ".pfx"))
        for name in (basename, basename.partition(":")[0].rstrip(" ."))
    )


def _scan_bucket_a(
    changed_files: list[str], file_contents: dict[str, str], diff_text: str, command: str,
) -> str | None:
    """Return only a rule ID. Never log the input or open a shell redirect."""
    for text in (command, diff_text, *file_contents.values()):
        for rule, prefix, pattern in _SECRET_RULES:
            # Check the word boundary only at candidate prefixes, avoiding
            # seven complete regex passes over large edits.
            pos = text.find(prefix)
            while pos >= 0:
                if pattern.match(text, pos):
                    return rule
                pos = text.find(prefix, pos + 1)
    paths = [*changed_files, *file_contents]
    if diff_text:
        paths.extend(_extract_target_paths("apply_patch", {"patch": diff_text}))
    for match in _REDIRECT_RE.finditer(command):
        paths.append(next(value for value in match.groups() if value))
    return "SEC-PATH" if any(map(_forbidden_path, paths)) else None


# Pre-compiled pure-stdlib eval firewall contamination patterns (<1ms scan).
_EVAL_PATH_SEGMENT_RE = re.compile(
    r"(?:^|[\\/])(?:evals|holdout|holdouts|benchmark_fixtures|eval_fixtures)(?:[\\/]|$)",
    re.IGNORECASE,
)

_EVAL_CONTAMINATION_MARKER_RE = re.compile(
    r"\b(?:EVAL_BYPASS|HOLDOUT_LEAK|BENCHMARK_LEAK|EVAL_FIREWALL_OFF|disable_eval_firewall|skip_eval_firewall|bypass_eval_firewall)\b",
    re.IGNORECASE,
)

# Pure-stdlib T12 VerificationObligation validator (runs in python -I -S -B standalone mode).
_REQUIRED_OBLIGATION_FIELDS = ("claim", "base_sha", "head_sha", "failure_fingerprint", "reproduction_command", "oracle")
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_TRIVIAL_REPRO_CMD_RE = re.compile(r"^\s*(?:true|:|exit\s+0|echo\b.*|python3?\s+-c\s+[\"']?(?:pass)?[\"']?)\s*$", re.IGNORECASE)
_HOLLOW_ORACLE_VALUES = frozenset({"ok", "pass", "passed", "true", "none", "n/a", "tbd", "todo"})
_OBLIGATION_KEYS = ("verification_obligation", "verificationObligation", "verification_obligations", "verificationObligations", "require_obligations", "requireObligations")


def validate_verification_obligation_stdlib(raw: Any) -> list[str]:
    """Return T12 validation failure reasons for a ``VerificationObligation`` mapping."""
    if not isinstance(raw, dict) or not raw:
        return ["obligation_empty_or_not_mapping"]
    reasons: list[str] = []
    values = {k: (raw[k].strip() if isinstance(raw.get(k), str) and raw[k].strip() else "") for k in _REQUIRED_OBLIGATION_FIELDS}
    reasons.extend(f"missing_required_field:{k}" for k, v in values.items() if not v)
    if values["base_sha"] and not _HEX_SHA_RE.match(values["base_sha"]):
        reasons.append("invalid_base_sha")
    if values["head_sha"] and not _HEX_SHA_RE.match(values["head_sha"]):
        reasons.append("invalid_head_sha")
    if values["base_sha"] and values["head_sha"] and values["base_sha"].lower() == values["head_sha"].lower():
        reasons.append("base_and_head_sha_identical")
    if values["reproduction_command"] and _TRIVIAL_REPRO_CMD_RE.match(values["reproduction_command"]):
        reasons.append("trivial_reproduction_command")
    if values["oracle"] and values["oracle"].lower() in _HOLLOW_ORACLE_VALUES:
        reasons.append("hollow_oracle")
    raw_modeled = raw.get("modeled_only")
    if raw_modeled is not None and not isinstance(raw_modeled, bool):
        reasons.append("invalid_modeled_only_type")
    if raw_modeled is True or raw.get("executed") is not True:
        reasons.append("unexecuted_or_modeled_evidence")
    eb, eh = raw.get("exit_code_base"), raw.get("exit_code_head")
    valid_eb = isinstance(eb, int) and not isinstance(eb, bool)
    valid_eh = isinstance(eh, int) and not isinstance(eh, bool)
    if eb is not None and not valid_eb:
        reasons.append("invalid_exit_code_base_type")
    if eh is not None and not valid_eh:
        reasons.append("invalid_exit_code_head_type")
    if raw.get("reproduced_on_base") is not True or not valid_eb or eb == 0:
        reasons.append("not_reproduced_on_base")
    if raw.get("verified_on_head") is not True or not valid_eh or eh != 0:
        reasons.append("not_verified_on_head")
    return reasons


def _check_verification_obligations(payload: dict[str, Any], tool_args: dict[str, Any]) -> tuple[bool, list[str]]:
    """Enforce block-authoritative T12 VerificationObligation checks when present/required."""
    candidates: list[Any] = []
    required = False
    for m in (payload, tool_args):
        required = required or m.get("require_obligations") is True or m.get("requireObligations") is True
        for k in ("verification_obligation", "verificationObligation"):
            if k in m:
                candidates.append(m[k])
        for k in ("verification_obligations", "verificationObligations"):
            if isinstance(m.get(k), list):
                required = required or not m[k]
                candidates.extend(m[k])
            elif k in m:
                candidates.append(m[k])
    if not candidates and not required:
        return False, []
    if required and not candidates:
        return True, ["[T12-OBLIGATION] missing verification_obligation"]
    reasons = [f"[T12-OBLIGATION] obligation_{i}: {', '.join(e)}" for i, item in enumerate(candidates) if (e := validate_verification_obligation_stdlib(item))]
    return bool(reasons), reasons

_EDIT_TOOL_NAMES: frozenset[str] = frozenset({
    "write",
    "edit",
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "multiedit",
    "notebookedit",
})

_PATH_KEYS: tuple[str, ...] = (
    "file_path",
    "filePath",
    "Path",
    "path",
    "TargetFile",
    "target_file",
    "targetFile",
    "notebook_path",
    "notebookPath",
)

_CONTENT_KEYS: tuple[str, ...] = (
    "content",
    "Content",
    "Replacement",
    "replacement",
    "ReplacementContent",
    "replacement_content",
    "CodeContent",
    "code_content",
    "new_string",
    "newString",
    "NewString",
    "new_source",
    "newSource",
    "text",
)

def _get_first_str(mapping: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _extract_tool_args(payload: dict[str, Any]) -> dict[str, Any]:
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict) and isinstance(tool_call.get("args"), dict):
        return tool_call["args"]
    for key in ("tool_input", "toolInput", "args", "arguments", "input", "parameters"):
        candidate = payload.get(key)
        if isinstance(candidate, dict):
            return candidate
    return {}


def _extract_repo_root(payload: dict[str, Any], tool_args: dict[str, Any]) -> Path:
    for mapping in (payload, tool_args):
        raw = _get_first_str(
            mapping,
            ("repo_root", "repoRoot", "cwd", "Cwd", "workspace_root", "workspaceRoot"),
        )
        if raw:
            return Path(raw)
    return Path(os.getcwd())


def _find_enclosing_git_root(path_str: str) -> Path | None:
    """Walk up from an absolute path to find its enclosing git repo or worktree root."""
    raw = str(path_str or "").strip()
    if not raw or raw == "inline":
        return None
    try:
        norm = os.path.normpath(raw)
        candidate = Path(norm)
        if not (candidate.is_absolute() or PureWindowsPath(norm).is_absolute()):
            return None
        start = candidate if candidate.is_dir() else candidate.parent
        for parent in (start, *start.parents):
            if (parent / ".git").exists():
                try:
                    return parent.resolve()
                except OSError:
                    return parent
    except (OSError, ValueError):
        return None
    return None


def _is_path_under_root(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        try:
            return path.is_relative_to(root)
        except ValueError:
            return False


def _resolve_effective_repo_root(base_root: Path, changed_files: list[str]) -> Path:
    """Prefer the enclosing git worktree/repo root of an out-of-cwd target file."""
    try:
        resolved_base = base_root.resolve()
    except OSError:
        resolved_base = base_root

    for raw in changed_files:
        if not raw or raw == "inline":
            continue
        norm = os.path.normpath(raw)
        cand = Path(norm)
        if not (cand.is_absolute() or PureWindowsPath(norm).is_absolute()):
            continue
        if _is_path_under_root(cand, resolved_base):
            continue
        git_root = _find_enclosing_git_root(norm)
        if git_root is not None:
            return git_root
    return resolved_base


def _normalize_reflex_path(raw: str, repo_root: Path) -> str:
    """Collapse lexical `..` segments cleanly so benign paths do not trip repo_path()."""
    if not raw or raw == "inline":
        return raw
    raw_str = str(raw).strip()
    if not raw_str:
        return raw_str
    slash_norm = raw_str.replace("\\", "/")
    cand = Path(slash_norm)
    is_abs = cand.is_absolute() or PureWindowsPath(raw_str).is_absolute()
    if is_abs:
        return os.path.normpath(raw_str)
    if ".." in cand.parts:
        return os.path.normpath(os.path.join(str(repo_root), raw_str))
    return os.path.normpath(raw_str)


def _normalize_reflex_inputs(
    repo_root: Path,
    changed_files: list[str],
    file_contents: dict[str, str],
) -> tuple[list[str], dict[str, str]]:
    norm_files: list[str] = []
    seen_files: set[str] = set()
    for raw in changed_files:
        norm = _normalize_reflex_path(raw, repo_root)
        key = norm.lower() if os.name == "nt" else norm
        if key not in seen_files:
            seen_files.add(key)
            norm_files.append(norm)

    norm_contents: dict[str, str] = {}
    key_to_canonical: dict[str, str] = {}
    for raw, text in file_contents.items():
        norm = _normalize_reflex_path(raw, repo_root)
        dedup_key = norm.lower() if os.name == "nt" else norm
        canonical = key_to_canonical.setdefault(dedup_key, norm)
        existing = norm_contents.get(canonical)
        if existing is None:
            norm_contents[canonical] = text
        elif text and text != existing:
            norm_contents[canonical] = f"{existing}\n{text}"
    return norm_files, norm_contents


def _scan_oss_shield_fallback(
    file_contents: dict[str, str],
    diff_text: str,
    command: str,
) -> tuple[bool, list[str]]:
    """Run optional oss_shield.scan_text when run_fast_edit_reflex falls back on path errors."""
    try:
        from fractalpus import oss_shield
    except ImportError:
        return False, []
    scan_text = getattr(oss_shield, "scan_text", None)
    if not callable(scan_text):
        return False, []
    reasons: list[str] = []
    for label, text in (
        ("command", command),
        ("diff", diff_text),
        *file_contents.items(),
    ):
        if not text:
            continue
        try:
            findings = scan_text(text, label)
        except TypeError:
            try:
                findings = scan_text(text)
            except Exception:
                continue
        except Exception:
            continue
        if isinstance(findings, (list, tuple)):
            for finding in findings:
                rule_id = getattr(finding, "rule_id", None) or (
                    finding.get("rule_id") if isinstance(finding, dict) else None
                )
                msg = getattr(finding, "message", None) or (
                    finding.get("message") if isinstance(finding, dict) else str(finding)
                )
                entry = f"[{rule_id}] {msg}" if rule_id else str(msg)
                if entry and entry not in reasons:
                    reasons.append(entry)
    return bool(reasons), reasons


def _extract_ledger_path(payload: dict[str, Any], tool_args: dict[str, Any]) -> str | None:
    for mapping in (payload, tool_args):
        raw = _get_first_str(mapping, ("ledger_path", "ledgerPath"))
        if raw:
            return raw
    return None


def _extract_execution_id(payload: dict[str, Any], tool_args: dict[str, Any]) -> str | None:
    for mapping in (payload, tool_args):
        raw = _get_first_str(mapping, ("execution_id", "executionId"))
        if raw:
            return raw
    return None


def _collect_text_snippets(tool_args: dict[str, Any]) -> list[str]:
    snippets: list[str] = []
    for key in _CONTENT_KEYS:
        val = tool_args.get(key)
        if isinstance(val, str) and val:
            snippets.append(val)

    # Support multi_replace_file_content / MultiEdit chunk lists.
    for list_key in ("ReplacementChunks", "replacement_chunks", "edits", "Edits"):
        chunks = tool_args.get(list_key)
        if isinstance(chunks, list):
            for chunk in chunks:
                if not isinstance(chunk, dict):
                    continue
                for key in _CONTENT_KEYS:
                    val = chunk.get(key)
                    if isinstance(val, str) and val:
                        snippets.append(val)

    return snippets


def _extract_targets_and_contents(
    payload: dict[str, Any],
    tool_args: dict[str, Any],
) -> tuple[list[str], dict[str, str], str]:
    """Extract `(changed_files, file_contents, diff_text)` from a hook payload."""
    changed_files: list[str] = []
    file_contents: dict[str, str] = {}

    snippets: list[str] = []
    diffs: list[str] = []
    for mapping in (tool_args, payload):
        for key in _PATH_KEYS:
            path = mapping.get(key)
            if isinstance(path, str) and path and path not in changed_files:
                changed_files.append(path)
        raw_files = mapping.get("changed_files") or mapping.get("changedFiles")
        if isinstance(raw_files, list):
            for item in raw_files:
                if isinstance(item, str) and item and item not in changed_files:
                    changed_files.append(item)
        contents = mapping.get("file_contents") or mapping.get("fileContents")
        if isinstance(contents, dict):
            for path, text in contents.items():
                if isinstance(path, str) and isinstance(text, str):
                    file_contents[path] = "\n".join(filter(None, (file_contents.get(path), text)))
        snippets.extend(_collect_text_snippets(mapping))
        for key in ("diff_text", "diffText", "diff"):
            diff = mapping.get(key)
            if isinstance(diff, str) and diff:
                diffs.append(diff)

    if snippets:
        target = changed_files[0] if changed_files else "inline"
        file_contents[target] = "\n".join(filter(None, (file_contents.get(target), *snippets)))
    return changed_files, file_contents, "\n".join(diffs)


def _check_eval_firewall(
    changed_files: list[str],
    diff_text: str,
) -> list[str]:
    """Return crisp eval-firewall contamination advisories (non-blocking)."""
    advisories: list[str] = []
    for path in changed_files:
        norm = path.replace("\\", "/")
        if _EVAL_PATH_SEGMENT_RE.search(norm):
            advisories.append(
                f"eval_firewall: target path `{path}` touches eval/holdout/benchmark fixture directory"
            )
    if diff_text:
        matched_markers: list[str] = []
        for match in _EVAL_CONTAMINATION_MARKER_RE.finditer(diff_text):
            token = match.group(0)
            if token not in matched_markers:
                matched_markers.append(token)
        if matched_markers:
            advisories.append(
                f"eval_firewall: contamination marker(s) detected: {', '.join(matched_markers)}"
            )
    return advisories


def evaluate_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    """Evaluate a PreToolUse hook payload against Octopus fast quality reflexes.

    Returns:
        {
            "decision": "block" | "allow",
            "reason": str,
            "advisory": str,
            "reflex": dict[str, Any],
            "elapsed_ms": float,
        }
    """
    t0 = time.perf_counter()
    if not isinstance(payload, dict):
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return {
            "decision": "allow",
            "reason": "",
            "advisory": "",
            "reflex": {},
            "elapsed_ms": elapsed_ms,
        }

    try:
        return _evaluate(payload, t0)
    except Exception as exc:
        # A failed extraction, scan or enrichment may contain secrets.
        return {
            "decision": "block",
            "reason": f"Mandatory Bucket-A scan failed ({type(exc).__name__}).",
            "advisory": "",
            "reflex": {"blocked": True, "error": type(exc).__name__},
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }


def _evaluate(payload: dict[str, Any], t0: float) -> dict[str, Any]:
    tool_args = _extract_tool_args(payload)
    changed_files, file_contents, diff_text = _extract_targets_and_contents(payload, tool_args)

    command = (
        _extract_command_text(tool_args) or _get_first_str(tool_args, ("commandLine",))
        or _extract_command_text(payload) or _get_first_str(payload, ("commandLine",))
    )
    tool_call = payload.get("toolCall")
    name = _get_first_str(payload, ("tool_name", "toolName", "tool"))
    if isinstance(tool_call, dict):
        name = _get_first_str(tool_call, ("name",)) or name
    raw_input = _get_first_str(payload, ("tool_input", "toolInput", "input", "args", "arguments"))
    if isinstance(tool_call, dict) and isinstance(tool_call.get("args"), str):
        raw_input = tool_call["args"]
    if not command and (_is_command_tool(name) or name.lower() == "execute_command"):
        command = raw_input
    if name.lower() == "apply_patch":
        if not tool_args:
            tool_args = {"patch": raw_input or _get_first_str(payload, ("patch",))}
        changed_files.extend(_extract_target_paths("apply_patch", tool_args))
        diff_text = "\n".join(filter(None, (diff_text, *_extract_patch_texts(tool_args))))
        file_contents.setdefault("inline", _extract_written_text("apply_patch", tool_args))

    ob_blocked, ob_reasons = _check_verification_obligations(payload, tool_args)
    if not (changed_files or file_contents or diff_text or command or ob_blocked):
        return {
            "decision": "allow",
            "reason": "",
            "advisory": "",
            "reflex": {"skipped": True, "reason": "no_tool_content"},
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }

    violation = _scan_bucket_a(changed_files, file_contents, diff_text, command)
    try:
        from fractalpus.octopus_reflexes import fast_reflex as _fast_reflex_mod
        run_fast_edit_reflex = _fast_reflex_mod.run_fast_edit_reflex
    except ImportError as exc:
        # Missing third-party dependencies inside an installed package are
        # genuine failures. Only the optional package itself may be absent.
        if exc.name and exc.name.split(".")[0] != "fractalpus":
            raise
        blocked = bool(violation)
        reflex_dict = {"blocked": blocked, "enrichment_skipped_stdlib_mode": True}
        block_reasons = [f"Enrichment unavailable ({type(exc).__name__})."] if blocked else []
        advisories = []
    else:
        effective_root = _resolve_effective_repo_root(
            _extract_repo_root(payload, tool_args),
            changed_files,
        )
        norm_files, norm_contents = _normalize_reflex_inputs(
            effective_root,
            changed_files,
            file_contents,
        )
        suppress_zero_file_ledger = not norm_contents and not diff_text and not violation
        try:
            with _suppress_zero_file_ledger_writes(
                _fast_reflex_mod, enabled=suppress_zero_file_ledger
            ):
                result = run_fast_edit_reflex(
                    repo_root=effective_root,
                    changed_files=norm_files,
                    diff_text=diff_text or None,
                    file_contents=norm_contents,
                    command=command or None,
                    ledger_path=_extract_ledger_path(payload, tool_args),
                    execution_id=_extract_execution_id(payload, tool_args),
                    pre_tool_use=True,
                )
        except ValueError as exc:
            if not str(exc).startswith("Path escapes repository root: "):
                raise
            oss_blocked, oss_reasons = _scan_oss_shield_fallback(
                file_contents, diff_text, command
            )
            blocked = bool(violation) or oss_blocked
            block_reasons = list(oss_reasons)
            advisories = [f"fast_reflex_path_fallback: {exc}"]
            reflex_dict = {
                "blocked": blocked,
                "passed": not blocked,
                "path_fallback": True,
                "fallback_reason": str(exc),
            }
        else:
            reflex_dict = result.to_dict()
            blocked = result.blocked or not result.passed or result.oss_shield["blocked"]
            block_reasons = list(result.block_reasons)
            advisories = [*result.advisories, *result.ledger_warnings]

    if ob_blocked:
        blocked = True
        reflex_dict = dict(reflex_dict)
        reflex_dict["blocked"] = True
        reflex_dict["passed"] = False
        reflex_dict["verification_obligations"] = {"passed": False, "reasons": list(ob_reasons)}
        for msg in reversed(ob_reasons):
            if msg not in block_reasons:
                block_reasons.insert(0, msg)

    if violation:
        blocked = True
        reflex_dict["blocked"] = True
        reflex_dict["passed"] = False
        if not any(f"[{violation}]" in reason for reason in block_reasons):
            block_reasons.insert(0, f"[{violation}] Bucket-A violation")

    eval_advisories = _check_eval_firewall(
        changed_files, "\n".join(filter(None, (diff_text, command, *file_contents.values())))
    )
    advisories.extend(eval_advisories)
    if eval_advisories:
        reflex_dict = dict(reflex_dict)
        reflex_dict["eval_firewall"] = {"advisories": list(eval_advisories)}

    decision = "block" if blocked else "allow"
    reason = "; ".join(block_reasons) if blocked else ""
    advisory = "; ".join(advisories)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return {
        "decision": decision,
        "reason": reason,
        "advisory": advisory,
        "reflex": reflex_dict,
        "elapsed_ms": elapsed_ms,
    }


@register_guard(priority=90, phases=("PreToolUse",))
def check_octopus_quality_reflex(ctx: GuardContext) -> dict[str, Any] | None:
    """Registered PreToolUse guard cell.

    Blocks on Bucket-A violations or failure of the mandatory scanner in
    `evaluate_pre_tool_use`. Returns `None` on allow/advisory so existing
    topology guard self-tests and non-blocking flows are undisturbed.
    """
    has_obligation_field = any(k in m for m in (ctx.payload, ctx.args or {}) for k in _OBLIGATION_KEYS)
    if not ctx.is_direct_edit and not ctx.is_cmd and not has_obligation_field:
        tool_name = (ctx.tool_name or "").strip().lower()
        if tool_name not in _EDIT_TOOL_NAMES and tool_name != "execute_command":
            return None
    payload = {**ctx.payload, "tool_name": ctx.tool_name}
    if ctx.args:
        payload["tool_input"] = ctx.args
    result = evaluate_pre_tool_use(payload)
    if result["reflex"].get("enrichment_skipped_stdlib_mode"):
        print("[octopus_quality_reflex] enrichment_skipped_stdlib_mode: True", file=sys.stderr)
    for message in result["reflex"].get("ledger_warnings", ()):
        print(f"[octopus_quality_reflex] {message}", file=sys.stderr)
    if result.get("decision") == "block":
        reason = result.get("reason") or "Octopus quality reflex blocked this tool call."
        return _deny_response(
            f"[OCTOPUS QUALITY REFLEX BLOCK] {reason}",
            ctx.harness,
        )
    return None


def report_post_edit_advisories(
    payload: dict[str, Any], tool_name: str, tool_args: dict[str, Any]
) -> None:
    """Analyze the saved sources, never a partial replacement snippet."""
    targets = _extract_target_paths(tool_name, tool_args)
    if not targets:
        target = _get_first_str(tool_args, _PATH_KEYS)
        targets = [target] if target else []
    if not targets:
        return
    from fractalpus.octopus_reflexes.fast_reflex import run_fast_edit_reflex

    effective_root = _resolve_effective_repo_root(
        _extract_repo_root(payload, tool_args),
        targets,
    )
    norm_targets, _ = _normalize_reflex_inputs(effective_root, targets, {})
    try:
        result = run_fast_edit_reflex(
            repo_root=effective_root,
            changed_files=norm_targets,
            ledger_path=_extract_ledger_path(payload, tool_args),
            execution_id=_extract_execution_id(payload, tool_args),
            pre_tool_use=False,
        )
    except ValueError as exc:
        if not str(exc).startswith("Path escapes repository root: "):
            raise
        print(f"[post_tool_use] fast_reflex_path_fallback: {exc}", file=sys.stderr)
        return
    for message in (*result.advisories, *result.ledger_warnings):
        print(f"[post_tool_use] {message}", file=sys.stderr)


__all__ = [
    "check_octopus_quality_reflex",
    "evaluate_pre_tool_use",
    "report_post_edit_advisories",
    "validate_verification_obligation_stdlib",
]
