"""Pure, stateless helper cells extracted from self_host_dogfood & smartscripts/adhoc_interceptor.

FI-3 #8950 (Epic #8944) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.self_host_dogfood`` or
  ``fractalpus.smartscripts.adhoc_interceptor`` at module load time.
- Uses ``datetime.timezone.utc`` (never ``datetime.UTC``).
- Python stdlib only. Zero ``INVENTED_CAP``.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# self_host_dogfood pure constants & helpers
# ---------------------------------------------------------------------------

GRAVEYARD_INDEX_FILENAME = "graveyard_scars_index.json"
BLACKBOARD_FILENAME = "blackboard.json"
GRAVEYARD_FILENAME = "graveyard.json"
COGNITIVE_TRACE_FILENAME = "cognitive_traces.jsonl"
SEEDED_TRACE_FILENAME = "seeded_cognitive_traces.jsonl"
SYNTHETIC_WAL_FILENAME = "ops_workflows.synthetic.wal.jsonl"

DEFAULT_SEED_SCARS: tuple[dict[str, Any], ...] = (
    {
        "id": "narrow-pytest-doc-regression",
        "title": "Narrow pytest runs miss doc and contract regressions",
        "summary": (
            "Running only a single newly added test module can miss cross-file "
            "documentation, CLI contract, or public-hygiene regressions elsewhere "
            "in the repository."
        ),
        "mitigation": (
            "Before PR closeout, pair real CLI/E2E behavioral verification (installed wheel, PYTHONPATH=\"\") with full doc/hygiene "
            "checks and contract tests covering touched interfaces."
        ),
        "globs": ["docs/**", "tests/**", "fractalpus/**", "scripts/**"],
        "tags": ["pytest", "docs", "regression", "verification"],
        "patterns": ["pytest tests/test_", "docs/", "README.md", "check_public_hygiene"],
        "severity": "high",
        "evidence_kind": "verified_incident",
    },
    {
        "id": "passive-tablet-premature-closure",
        "title": "Passive tablet publication mistaken for verified closure",
        "summary": (
            "Writing a summary or knowledge bundle without executing local "
            "verification checks can cause lanes to declare closure before "
            "runtime invariants are actually confirmed."
        ),
        "mitigation": (
            "Always gate ticket closure and tablet admission on explicit local "
            "verification receipts with exit code 0 and non-empty assertions."
        ),
        "globs": ["fractalpus/federated_tablets.py", "fractalpus/blackboard_g1.py", "docs/**"],
        "tags": ["tablets", "verification", "closure", "honesty-ladder"],
        "patterns": ["federated_tablets", "knowledge_tablet", "locally_verified"],
        "severity": "high",
        "evidence_kind": "verified_incident",
    },
    {
        "id": "retrieval-dict-vs-tuple-schema-mismatch",
        "title": "Dict vs. tuple schema mismatch in retrieval helpers",
        "summary": (
            "Callers expecting dict records while a helper returns tuple pairs "
            "(or vice versa) trigger runtime TypeError/KeyError failures only "
            "when integrated end-to-end across modules."
        ),
        "mitigation": (
            "Define typed dataclasses or canonical dict schemas at module "
            "boundaries and verify cross-module callers with integration tests."
        ),
        "globs": ["fractalpus/**", "tests/**"],
        "tags": ["schema", "retrieval", "typing", "integration"],
        "patterns": ["query_", "search_", "from_dict", "to_dict"],
        "severity": "medium",
        "evidence_kind": "verified_incident",
    },
    {
        "id": "windows-file-locked-wheel-reinstall",
        "title": "Windows file-locked wheel reinstall failures",
        "summary": (
            "Reinstalling an editable or wheel package while an active Python "
            "process holds an open handle on Windows can leave partial or stale "
            "artifacts and trigger PermissionError."
        ),
        "mitigation": (
            "Stop active Python workers by exact PID before reinstalling "
            "wheels on Windows, or verify changes inside an isolated venv."
        ),
        "globs": ["pyproject.toml", "setup.cfg", "scripts/**", ".github/**"],
        "tags": ["windows", "packaging", "wheel", "file-lock"],
        "patterns": ["pip install", "wheel", "PermissionError", "WinError 32"],
        "severity": "medium",
        "evidence_kind": "verified_incident",
    },
    {
        "id": "stale-plugin-metadata-version-drift",
        "title": "Stale plugin metadata version drift across manifests",
        "summary": (
            "Bumping the package version in one manifest without updating "
            "companion plugin metadata causes version checks and release gates "
            "to drift out of sync."
        ),
        "mitigation": (
            "Update and assert matching version strings across package and "
            "plugin manifests inside the same PR and verify via automated tests."
        ),
        "globs": ["pyproject.toml", ".claude-plugin/**", "fractalpus/__init__.py", "plugin.json"],
        "tags": ["version", "metadata", "plugin", "release"],
        "patterns": ["version", "plugin.json", "marketplace.json", "pyproject.toml"],
        "severity": "medium",
        "evidence_kind": "verified_incident",
    },
)

EVAL_SCRIPT_SOURCE = '''"""Deterministic clean-room evaluator for self-host shadow evolution."""
import argparse
import json
from pathlib import Path

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--evaluator-manifest", required=True)
    parser.add_argument("--score", type=float, required=True)
    args = parser.parse_args()
    manifest = json.loads(Path(args.evaluator_manifest).read_text(encoding="utf-8"))
    print(json.dumps({
        "score": args.score,
        "manifest_digest": manifest["manifest_digest"],
        "candidate_strictly_better": args.score > 0.5,
    }))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
'''

_FIXTURE_VER = (0, 1, 0)
ONBOARD_CONSUMER_PYPROJECT = (
    '[project]\n'
    'name = "dogfood-consumer"\n'
    f'version = "{_FIXTURE_VER[0]}.{_FIXTURE_VER[1]}.{_FIXTURE_VER[2]}"\n'
)

ONBOARD_PROBE_SCRIPT = """
import json
from pathlib import Path
import sys

temp_repo = Path(sys.argv[1]).resolve()
import fractalpus
from fractalpus.doctor import run_doctor
from fractalpus.polyglot_onboard import apply_onboarding, synthesize_ops_config

config_path = apply_onboarding(temp_repo)
config = json.loads(config_path.read_text(encoding="utf-8"))
synthesized = synthesize_ops_config(temp_repo)
synthesize_consistent = (synthesized == config)
gitignore_path = temp_repo / ".gitignore"
gitignore_text = gitignore_path.read_text(encoding="utf-8") if gitignore_path.is_file() else ""

doctor_clean_ok = False
doctor_error = None
try:
    doctor_res = run_doctor(temp_repo, check="config.schema_valid")
    doctor_clean_ok = (
        isinstance(doctor_res, dict)
        and "schema_version" in doctor_res
        and isinstance(doctor_res.get("checks"), list)
    )
except Exception as exc:
    doctor_clean_ok = False
    doctor_error = f"{exc.__class__.__name__}: {exc}"

print(json.dumps({
    "fractalpus_file": str(Path(fractalpus.__file__).resolve()),
    "config": config,
    "synthesize_consistent": synthesize_consistent,
    "gitignore_text": gitignore_text,
    "doctor_clean_ok": doctor_clean_ok,
    "doctor_error": doctor_error,
}))
""".strip()


def atomic_write_text(path: Path, text: str) -> Path:
    """Atomically write UTF-8 text via temp file in the same directory + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def atomic_write_json(path: Path, payload: Any) -> Path:
    """Atomically write deterministic UTF-8 JSON to *path*."""
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    return atomic_write_text(path, serialized)


def future_utc_iso(days: int = 30) -> str:
    """Return a strict ISO-8601 UTC timestamp ending in ``Z`` in the future."""
    dt = datetime.now(timezone.utc) + timedelta(days=days)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_glob_pattern(pattern: str) -> str:
    return pattern.replace("\\", "/").strip()


def glob_matches(query_glob: str, scar_glob: str) -> bool:
    """Symmetric, clean matching between query globs and scar globs."""
    q = normalize_glob_pattern(query_glob)
    s = normalize_glob_pattern(scar_glob)
    if not q or not s:
        return False
    if q == s:
        return True
    if fnmatch.fnmatchcase(q, s) or fnmatch.fnmatchcase(s, q):
        return True
    q_prefix = q.split("*", 1)[0].rstrip("/")
    s_prefix = s.split("*", 1)[0].rstrip("/")
    return bool(q_prefix and s_prefix and (q_prefix.startswith(s_prefix) or s_prefix.startswith(q_prefix)))


def load_scar_index(ops_dir: str | Path | None) -> list[dict[str, Any]]:
    if ops_dir is not None:
        idx_path = Path(ops_dir) / GRAVEYARD_INDEX_FILENAME
        if idx_path.is_file():
            try:
                raw = json.loads(idx_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict) and isinstance(raw.get("scars"), list):
                    return [dict(item) for item in raw["scars"] if isinstance(item, dict)]
            except (OSError, json.JSONDecodeError):
                pass
    return [dict(item) for item in DEFAULT_SEED_SCARS]


def query_graveyard_for_brief(
    globs: Sequence[str],
    tags: Sequence[str] = (),
    ops_dir: str | Path | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Query relevant anti-scar advisories for L0/L1/L2 launch briefs.

    Reads ``<ops_dir>/graveyard_scars_index.json`` when present and falls back
    gracefully to :data:`DEFAULT_SEED_SCARS` when ``ops_dir`` is ``None`` or
    unseeded.
    """
    if limit <= 0:
        return []
    scars = load_scar_index(ops_dir)
    norm_globs = [normalize_glob_pattern(g) for g in globs if str(g).strip()]
    norm_tags = {str(t).strip().lower() for t in tags if str(t).strip()}

    scored: list[tuple[int, int, str, dict[str, Any]]] = []
    severity_rank = {"critical": 3, "high": 2, "medium": 1, "low": 0}
    for scar in scars:
        scar_globs = [normalize_glob_pattern(g) for g in scar.get("globs", ())]
        scar_tags = {str(t).strip().lower() for t in scar.get("tags", ())}

        matched_globs = [
            qg for qg in norm_globs if any(glob_matches(qg, sg) for sg in scar_globs)
        ]
        matched_tags = sorted(norm_tags & scar_tags)

        score = len(matched_globs) * 3 + len(matched_tags) * 2
        if score <= 0:
            continue
        sev_score = severity_rank.get(str(scar.get("severity", "medium")).lower(), 1)
        result_item = dict(scar)
        result_item["match_score"] = score
        result_item["matched_globs"] = matched_globs
        result_item["matched_tags"] = matched_tags
        scored.append((score, sev_score, str(scar.get("id", "")), result_item))

    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return [item[3] for item in scored[:limit]]


def format_brief_scar_advisories(advisories: Sequence[dict[str, Any]]) -> str:
    """Format matched scar advisories as concise markdown bullets for launch briefs."""
    if not advisories:
        return ""
    lines = ["### Pre-Launch Causal Graveyard Advisories"]
    for adv in advisories:
        scar_id = str(adv.get("id", "unknown-scar"))
        severity = str(adv.get("severity", "medium")).upper()
        title = str(adv.get("title", scar_id))
        mitigation = str(adv.get("mitigation", "")).strip()
        if mitigation:
            lines.append(f"- **[{severity}] `{scar_id}`** — {title}. *Mitigation:* {mitigation}")
        else:
            lines.append(f"- **[{severity}] `{scar_id}`** — {title}.")
    return "\n".join(lines)


def split_csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


# ---------------------------------------------------------------------------
# smartscripts.adhoc_interceptor pure constants & helpers
# ---------------------------------------------------------------------------

TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}"), "REDACTED"),
    (re.compile(r"\b(?:AIza[0-9A-Za-z_-]{16,}|ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|xox[baprs]-[A-Za-z0-9-]{8,})"), "REDACTED"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1REDACTED"),
    (re.compile(r"(?i)\b(AWS_SECRET(?:_ACCESS_KEY)?\s*[=:]\s*)[^\s'\"]+"), r"\1REDACTED"),
    (re.compile(r"(?i)\b((?:[A-Z0-9_]*_)?(?:TOKEN|KEY|SECRET|PASS(?:WORD)?|API_?KEY)\s*[=:]\s*)[^\s'\"]+"), r"\1REDACTED"),
)
SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|_)(?:token|key|secret|password|passwd|auth|authorization|api_key|apikey|access_key|aws_secret)$"
)
SECRET_HINT_RE = re.compile(
    r"(?i)(?:sk-|aiza|ghp_|github_pat_|xox[baprs]-|bearer\s|aws_secret|token|key|secret|pass)"
)
VERSION_NUM_RE = re.compile(r"^v?([1-9]\d*)$")

QUOTED_MSG_FLAG_RE = re.compile(
    r"""(?x)(?P<flag>(?:^|[\s;|&])(?:--message|--body|--title|--notes|--description|-m|-b|-t|-F))(?P<sep>\s*=\s*|\s+)(?P<val>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
)
BYPASS_CMD_RE = re.compile(r"(?:--allow-adhoc\b|#\s*allow-adhoc\b|#\s*fractalpus:allow-adhoc\b)", re.IGNORECASE)
RAW_ADHOC_REASON_RE = re.compile(
    r"""(?:^|[\s;|&])(?:#\s*)?--raw-adhoc-reason(?:\s*=\s*|\s+)(?:"((?:\\.|[^"\\])*)"|'([^']*)'|([^\s;|&]+))""",
    re.IGNORECASE,
)
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

CANONICAL_SINGLE_SUBCMDS: frozenset[str] = frozenset({"status", "architect", "board", "memory"})
SIMPLE_EVERYDAY_CMDS: frozenset[str] = frozenset(
    {"git", "pytest", "cargo", "blood", "godot", "ls", "dir", "cat", "rg", "mkdir", "cp", "mv", "rm", "echo", "pwd"}
)
SIMPLE_PS_READ_CMDS: frozenset[str] = frozenset({"get-childitem", "get-content"})
LOOP_TOKENS: frozenset[str] = frozenset({"for", "foreach", "foreach-object", "while", "until"})
SLEEP_TOKENS: frozenset[str] = frozenset({"sleep", "start-sleep", "time.sleep"})
SENSITIVE_OPS_MARKERS: tuple[str, ...] = (
    ".ops/shifts", ".ops/graveyard", ".ops/memory", "done.json", "current.md", "mission.json", "pcp_card", "harvested_scars"
)
MEMORY_PATH_MARKERS: tuple[str, ...] = (".ops/graveyard", ".ops/memory", "harvested_scars")
READONLY_SEARCH_CMDS: frozenset[str] = frozenset({"rg", "grep", "select-string", "findstr"})
READONLY_GIT_SUBCMDS: frozenset[str] = frozenset({"grep", "log", "diff", "show"})
GIT_VALUE_FLAGS: frozenset[str] = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env", "--attr-source"}
)

STEP_ARG_PARAM_RE = re.compile(r"^step(\d+)_arg(\d+)(?:_\d+)?$")
STEP_ARGV_PARAM_RE = re.compile(r"^step(\d+)_argv(?:_\d+)?$")
STEP_NAMED_PARAM_RE = re.compile(r"^step(\d+)_([a-z0-9_]+)$")
ZERO_VALUES: dict[str, Any] = {"int": 0, "float": 0.0, "bool": False, "list": [], "dict": {}}


def redact_text(text: str) -> str:
    if not text or not SECRET_HINT_RE.search(text):
        return text
    for pat, repl in SECRET_PATTERNS:
        text = pat.sub(repl, text)
    return text


def redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, dict):
        return {
            k: ("REDACTED" if isinstance(k, str) and SENSITIVE_KEY_RE.search(k) and isinstance(v, str) and v else redact_obj(v))
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return type(obj)(redact_obj(item) for item in obj)
    return obj


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def parse_version_num(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if raw >= 1 else None
    if isinstance(raw, str) and (m := VERSION_NUM_RE.match(raw.strip())):
        return int(m.group(1))
    return None


def is_truthy(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in TRUTHY_VALUES
    return isinstance(val, (int, float)) and val != 0


def first_match_value(pattern: re.Pattern[str], text: str) -> str:
    m = pattern.search(text)
    if not m:
        return ""
    val = next((g for g in m.groups() if g is not None), "").strip()
    return "" if (not val or val.startswith("-")) else val


def format_input_arg(key: str, val: str) -> str:
    if any(ch.isspace() for ch in val):
        escaped = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'--input {key}="{escaped}"'
    return f"--input {key}={val}"


def is_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def strip_quoted_message_args(command: str) -> str:
    """Replace quoted commit/PR/issue message argument values with empty quotes."""
    if ('"' not in command and "'" not in command) or ("-" not in command):
        return command
    return QUOTED_MSG_FLAG_RE.sub(r'\g<flag>\g<sep>""', command)


def extract_raw_adhoc_reason(stripped_command: str, payload: Mapping[str, Any] | None) -> str | None:
    if "raw-adhoc-reason" in stripped_command.lower():
        for match in RAW_ADHOC_REASON_RE.finditer(stripped_command):
            cleaned = next((g for g in match.groups() if g is not None), "").strip()
            if cleaned:
                return cleaned
    if isinstance(payload, Mapping):
        pv = payload.get("raw_adhoc_reason")
        if isinstance(pv, str) and pv.strip():
            return pv.strip()
    return None


def check_explicit_bypass(command: str, env: Mapping[str, str], payload: Mapping[str, Any] | None) -> str | None:
    if "allow-adhoc" in command.lower() and BYPASS_CMD_RE.search(command):
        return "command_bypass_flag"
    for key in ("FRACTALPUS_ALLOW_ADHOC", "FRACTALPUS_EMERGENCY_DEBUG"):
        if is_truthy(env.get(key)):
            return f"env_{key}"
    if isinstance(payload, Mapping):
        for key in ("allow_adhoc", "emergency_debug"):
            if is_truthy(payload.get(key)):
                return f"payload_{key}"
    return None


@dataclass(frozen=True)
class CommandSegment:
    raw: str
    tokens: tuple[str, ...]
    executable: str
    subcommand: str
    args: tuple[str, ...]
    is_piped_from_prev: bool = False


@dataclass(frozen=True)
class CommandFacts:
    raw: str
    stripped: str
    segments: tuple[CommandSegment, ...]
    has_chain_sep: bool
    has_pipe: bool
    has_newline: bool
    has_loop: bool
    has_sleep: bool
    has_inline_interpreter: bool
    has_python_inline: bool
    is_canonical_fractalpus: bool
    is_readonly_search: bool
    is_simple_everyday: bool
    is_simple_python_script: bool
    is_simple_ps_read: bool
    touches_memory_path: bool
    touches_sensitive_ops_path: bool
    inline_bodies: tuple[str, ...]
    words: tuple[str, ...] = ()
    norm_stripped: str = ""


def norm_exe(token: str) -> str:
    exe = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return exe.removesuffix(".exe")


def norm_slashes(text: str) -> str:
    return text.replace("\\", "/").lower()


def tokenize_chars(text: str, is_word: Callable[[str], bool], *, keep_punct: bool) -> list[str]:
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if is_word(ch):
            j = i + 1
            while j < n and is_word(text[j]):
                j += 1
            out.append(text[i:j].lower())
            i = j
        else:
            if keep_punct and not ch.isspace():
                out.append(ch)
            i += 1
    return out


def iter_word_tokens(text: str) -> list[str]:
    return [t.lower() for t in tokenize_chars(text, lambda c: c.isalnum() or c in "_-", keep_punct=False)]


def iter_code_tokens(text: str) -> list[str]:
    return tokenize_chars(text, lambda c: c.isalnum() or c == "_", keep_punct=True)


def tokenize_segment(seg: str) -> list[str]:
    tokens: list[str] = []
    j, n = 0, len(seg)
    while j < n:
        while j < n and seg[j].isspace():
            j += 1
        if j >= n:
            break
        buf: list[str] = []
        tok_quote: str | None = None
        while j < n:
            ch = seg[j]
            if tok_quote is not None:
                if tok_quote == '"' and ch == "\\" and j + 1 < n:
                    buf.append(seg[j + 1])
                    j += 2
                    continue
                if ch == tok_quote:
                    tok_quote = None
                else:
                    buf.append(ch)
                j += 1
                continue
            if ch.isspace():
                break
            if ch in ("'", '"'):
                tok_quote = ch
                j += 1
                continue
            buf.append(ch)
            j += 1
        tokens.append("".join(buf))
    return tokens


def split_lexical_segments(command: str) -> tuple[list[tuple[str, bool]], bool, bool, bool, bool]:
    """Quote-aware split on unquoted ``;``, ``&&``, ``||``, ``|``, ``&``, newlines."""
    segments: list[tuple[str, bool]] = []
    has_chain_sep = has_pipe = has_newline = False
    quote: str | None = None
    start = 0
    next_piped = False
    i, n = 0, len(command)

    def _flush(end: int, new_piped: bool) -> None:
        nonlocal start, next_piped
        part = command[start:end].strip()
        if part:
            segments.append((part, next_piped))
        next_piped = new_piped

    while i < n:
        ch = command[i]
        if quote is not None:
            if quote == '"' and ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
        elif ch in ("'", '"'):
            quote = ch
            i += 1
        elif ch in ("\r", "\n", ";", "&", "|"):
            has_chain_sep = True
            has_newline = has_newline or ch in ("\r", "\n")
            is_pipe = ch == "|" and not (i + 1 < n and command[i + 1] == "|")
            has_pipe = has_pipe or is_pipe
            _flush(i, is_pipe)
            i += 2 if ((ch == "&" and i + 1 < n and command[i + 1] == "&") or (ch == "|" and not is_pipe)) else 1
            start = i
        else:
            i += 1
    _flush(n, False)
    return segments, has_chain_sep, has_pipe, has_newline, (quote is not None)


def strip_env_prefix(tokens: Sequence[str]) -> int:
    idx = 0
    while idx < len(tokens) and ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    return idx


def extract_git_subcommand(tokens: Sequence[str], start_idx: int) -> str:
    k = start_idx + 1
    while k < len(tokens):
        tok = tokens[k]
        if tok in GIT_VALUE_FLAGS:
            k += 2
        elif tok.startswith("-"):
            k += 1
        else:
            return tok.lower()
    return ""


def is_canonical_fractalpus_segment(seg: CommandSegment) -> bool:
    idx = strip_env_prefix(seg.tokens)
    if idx >= len(seg.tokens):
        return False
    exe = norm_exe(seg.tokens[idx])
    if exe in ("python", "python3", "py") and idx + 2 < len(seg.tokens) and seg.tokens[idx + 1] == "-m":
        idx += 2
        exe = norm_exe(seg.tokens[idx])
    if exe != "fractalpus":
        return False
    rest = [t.lower() for t in seg.tokens[idx + 1 :]]
    if not rest:
        return False
    return (
        rest[0] in CANONICAL_SINGLE_SUBCMDS
        or (rest[0] == "bus" and len(rest) >= 2 and rest[1] in ("directory", "inbox"))
        or (rest[0] == "smartscripts" and len(rest) >= 2 and rest[1] == "run")
        or (rest[0] == "evolve" and len(rest) >= 3 and rest[1] == "smartscripts" and rest[2] == "run")
    )


def extract_command_facts(command: str) -> CommandFacts:
    """Parse ``command`` into structured S0 lexical facts (zero semantic regexes)."""
    stripped = strip_quoted_message_args(command) if command else ""
    raw_segs, has_chain_sep, has_pipe, has_newline, unclosed_quote = split_lexical_segments(stripped)
    norm_full = norm_slashes(stripped)
    touches_memory = any(m in norm_full for m in MEMORY_PATH_MARKERS)
    touches_sensitive = any(m in norm_full for m in SENSITIVE_OPS_MARKERS)

    parsed_segs: list[CommandSegment] = []
    inline_bodies: list[str] = []
    has_python_inline = has_inline = has_loop = has_sleep = False

    for seg_raw, is_piped in raw_segs:
        toks = tokenize_segment(seg_raw)
        idx = strip_env_prefix(toks)
        exe = norm_exe(toks[idx]) if idx < len(toks) else ""
        subcmd = extract_git_subcommand(toks, idx) if exe == "git" else (toks[idx + 1].lower() if idx + 1 < len(toks) else "")
        parsed_segs.append(CommandSegment(seg_raw, tuple(toks), exe, subcmd, tuple(toks[idx + 1 :]), is_piped))

        low_toks = [t.lower() for t in toks[idx:]]
        if exe in ("python", "python3", "py") and len(low_toks) >= 2 and low_toks[1] == "-c":
            has_python_inline = has_inline = True
            if len(toks[idx:]) >= 3:
                inline_bodies.append(toks[idx + 2])
        elif exe in ("powershell", "pwsh") and any(t in ("-c", "-command") for t in low_toks[1:4]):
            has_inline = True
            for k in range(1, len(toks[idx:])):
                if low_toks[k] in ("-c", "-command") and k + 1 < len(toks[idx:]):
                    inline_bodies.append(toks[idx + k + 1])
                    break
        elif "foreach-object" in low_toks:
            has_inline = True

        has_loop = has_loop or exe in LOOP_TOKENS or any(t in LOOP_TOKENS for t in low_toks)
        has_sleep = has_sleep or exe in SLEEP_TOKENS or any(t in SLEEP_TOKENS for t in low_toks)

    if inline_bodies and (not has_loop or not has_sleep):
        body_words = iter_word_tokens(" ".join(inline_bodies))
        has_loop = has_loop or any(w in LOOP_TOKENS for w in body_words)
        has_sleep = has_sleep or any(w == "sleep" for w in body_words)
    low_s = stripped.lower()
    has_sleep = has_sleep or ("start-sleep" in low_s) or ("time.sleep" in low_s)
    has_inline = has_inline or ("subprocess" in low_s)

    has_non_pipe_chain = has_newline or (has_chain_sep and any(not is_piped for _, is_piped in raw_segs[1:]))
    lead = parsed_segs[0] if parsed_segs else None
    is_readonly = bool(
        not touches_memory
        and not has_non_pipe_chain
        and not unclosed_quote
        and lead is not None
        and lead.tokens
        and (lead.executable in READONLY_SEARCH_CMDS or (lead.executable == "git" and lead.subcommand in READONLY_GIT_SUBCMDS))
    )
    single_clean = (not has_chain_sep) and (not has_loop) and (not has_inline)
    is_simple_py = bool(
        single_clean and lead and lead.executable in ("python", "python3", "py")
        and lead.args and lead.args[0].lower() != "-c" and lead.args[0].lower().endswith(".py")
    )
    return CommandFacts(
        raw=command, stripped=stripped, segments=tuple(parsed_segs),
        has_chain_sep=has_chain_sep, has_pipe=has_pipe, has_newline=has_newline,
        has_loop=has_loop, has_sleep=has_sleep, has_inline_interpreter=has_inline,
        has_python_inline=has_python_inline,
        is_canonical_fractalpus=bool(lead and is_canonical_fractalpus_segment(lead)),
        is_readonly_search=is_readonly,
        is_simple_everyday=bool(single_clean and lead and lead.executable in SIMPLE_EVERYDAY_CMDS),
        is_simple_python_script=is_simple_py,
        is_simple_ps_read=bool(single_clean and lead and lead.executable in SIMPLE_PS_READ_CMDS),
        touches_memory_path=touches_memory, touches_sensitive_ops_path=touches_sensitive,
        inline_bodies=tuple(inline_bodies), words=(), norm_stripped=norm_full,
    )


def has_phrase(tokens: Sequence[str], phrase: tuple[str, ...]) -> bool:
    plen = len(phrase)
    if plen == 0 or len(tokens) < plen:
        return False
    first = phrase[0]
    return any(tokens[i] == first and tuple(tokens[i : i + plen]) == phrase for i in range(len(tokens) - plen + 1))


def count_phrase(tokens: Sequence[str], phrase: tuple[str, ...]) -> int:
    plen = len(phrase)
    if plen == 0 or len(tokens) < plen:
        return 0
    first, count, i, limit = phrase[0], 0, 0, len(tokens) - plen
    while i <= limit:
        if tokens[i] == first and tuple(tokens[i : i + plen]) == phrase:
            count += 1
            i += plen
        else:
            i += 1
    return count


def counts_python_lines(command: str) -> bool:
    """Recognize line sources inside their own counter in a single linear pass."""
    low = command.lower()
    if any(needle in low for needle in (".count('\\n')", '.count("\\n")', ".count( '\\n' )", '.count( "\\n" )')):
        return True
    stack: list[str] = []
    previous = ""
    line_source = False
    for token in iter_code_tokens(command):
        if line_source and token in (")", "for", "if"):
            return True
        line_source = False
        ctx = stack[-1] if stack else ""
        if token in ("(", "[", "{"):
            stack.append(previous if token == "(" else "")
        elif token in (")", "]", "}") and stack:
            call = stack.pop()
            parent = stack[-1] if stack else ""
            if call in ("splitlines", "readlines"):
                line_source = parent in ("len", "sum:for")
            elif call == "open":
                line_source = parent == "sum:for" or (parent in ("list", "tuple") and len(stack) >= 2 and stack[-2] == "len")
        elif ctx == "sum" and previous == "(" and token == "1":
            stack[-1] = "sum:1"
        elif ctx in ("sum:1", "sum:for"):
            if token == "for":
                stack[-1] = "sum:for"
            elif token == "if":
                stack[-1] = "sum:1"
        previous = token
    return False


def has_open_write_mode(text: str) -> bool:
    low, idx = text.lower(), 0
    while True:
        pos = low.find("open(", idx)
        if pos == -1:
            pos = low.find("open (", idx)
        if pos == -1:
            return False
        end = low.find(")", pos)
        if any(tok in low[pos : (len(low) if end == -1 else end)] for tok in ("'w", '"w', "'a", '"a')):
            return True
        idx = pos + 5


def is_benign_diag_source_segment(seg: CommandSegment) -> bool:
    """Return True if ``seg`` is a benign read-only diagnostic command (not an arch LOC scan)."""
    if seg.executable == "git":
        if seg.subcommand in ("status", "log", "diff", "show"):
            return True
        if seg.subcommand == "worktree":
            k = 0
            while k < len(seg.args):
                tok = seg.args[k]
                if tok in GIT_VALUE_FLAGS:
                    k += 2
                elif tok.startswith("-"):
                    k += 1
                else:
                    if tok.lower() == "worktree" and k + 1 < len(seg.args):
                        return seg.args[k + 1].lower() == "list"
                    return False
            return False
    return bool(
        seg.executable == "gh"
        and len(seg.args) >= 2
        and seg.args[0].lower() == "pr"
        and seg.args[1].lower() in ("list", "view", "status", "checks")
    )


def iter_segment_pipelines(segments: Sequence[CommandSegment]) -> list[list[CommandSegment]]:
    """Group lexical segments into contiguous pipelines separated by non-pipe boundaries."""
    pipelines: list[list[CommandSegment]] = []
    for seg in segments:
        if seg.is_piped_from_prev and pipelines:
            pipelines[-1].append(seg)
        else:
            pipelines.append([seg])
    return pipelines


def is_fast_allowed(command: str, facts: CommandFacts | None = None) -> bool:
    f = facts if facts is not None else extract_command_facts(command)
    return bool(
        (f.is_canonical_fractalpus and not f.has_chain_sep)
        or f.is_readonly_search
        or f.is_simple_everyday
        or f.is_simple_python_script
        or (f.is_simple_ps_read and not f.touches_sensitive_ops_path)
    )


def build_replay_inputs(primary_dag: Any, sample_traj: Any | None) -> dict[str, Any]:
    replay_inputs: dict[str, Any] = {}
    steps = list(getattr(sample_traj, "steps", ()) or ()) if sample_traj is not None else []
    traj_inputs = getattr(sample_traj, "inputs", {}) if sample_traj is not None else {}
    for spec in getattr(primary_dag, "input_schema", ()) or ():
        name = str(spec.name)
        if name in traj_inputs:
            replay_inputs[name] = traj_inputs[name]
        elif (
            (m := STEP_ARG_PARAM_RE.match(name))
            and (si := int(m.group(1))) < len(steps)
            and steps[si].cli_anchor is not None
            and (ai := int(m.group(2))) < len(steps[si].cli_anchor.argv)
        ):
            replay_inputs[name] = steps[si].cli_anchor.argv[ai]
        elif (m := STEP_ARGV_PARAM_RE.match(name)) and (si := int(m.group(1))) < len(steps):
            s = steps[si]
            if "argv" in s.params:
                replay_inputs[name] = list(s.params["argv"])
            elif s.cli_anchor is not None:
                replay_inputs[name] = list(s.cli_anchor.argv)
        elif (m := STEP_NAMED_PARAM_RE.match(name)) and (si := int(m.group(1))) < len(steps) and m.group(2) in steps[si].params:
            replay_inputs[name] = steps[si].params[m.group(2)]
        elif spec.default is not None:
            replay_inputs[name] = spec.default
        elif spec.required:
            val = ZERO_VALUES.get((getattr(spec, "param_type", "str") or "").strip().lower(), "")
            replay_inputs[name] = list(val) if isinstance(val, list) else (dict(val) if isinstance(val, dict) else val)
    return replay_inputs


def split_compound_command_segments(command: str, *, posix_mode: bool) -> tuple[list[str] | None, str | None]:
    """Split ``command`` on unquoted ``&&`` / ``;`` and reject unsafe shell operators."""
    segments: list[str] = []
    in_single = in_double = False
    start = i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if posix_mode and not in_single and ch == "\\":
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and ch == "$" and i + 1 < n and command[i + 1] == "(":
            return None, "unsupported_shell_operator:$()"
        elif not in_single and ch == "`":
            return None, "unsupported_shell_operator:backtick"
        elif not in_single and not in_double:
            if ch == "|":
                return None, "unsupported_shell_operator:||" if (i + 1 < n and command[i + 1] == "|") else "unsupported_shell_operator:|"
            if ch in (">", "<"):
                return None, f"unsupported_shell_operator:{ch}"
            if ch in ("&", ";"):
                step = 2 if ch == "&" else 1
                if ch == "&" and not (i + 1 < n and command[i + 1] == "&"):
                    return None, "unsupported_shell_operator:&"
                if not (seg := command[start:i].strip()):
                    return None, "empty_compound_segment"
                segments.append(seg)
                i += step
                start = i
                continue
        i += 1
    if tail := command[start:].strip():
        segments.append(tail)
    return segments, None
