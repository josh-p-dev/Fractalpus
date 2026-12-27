"""Live 5-arm matched-budget executor for the Rev-56 FOOM crucible.

Executes Arms A..E against injectable LLM, Jev S1, Blood S0, and Astra judge
callbacks using Python stdlib and sibling crucible modules only. Enforces:

* Phase isolation via ``split_seal`` (train exploratory vs sealed holdout).
* Predecessor canary wiping and successor output/file scanning per arm trial.
* Thread-safe USD spend guarding and adaptive 429/Retry-After backoff.
* Privacy-clean receipt emission (no challenge payloads, oracles, or raw text).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from typing import Any, Callable

from .power_preflight import E_THRESHOLD, cluster_e_value
from .runner import ARMS, CONTRASTS, _canonical, _task
from .split_seal import (
    HoldoutLeakError,
    final_holdout,
    holdout_seal_sha256,
    train_view,
)
from .support import lost_civ_canary as civ
from .support.five_arm_runner import compute_clustered_ci

DEFAULT_LLM_MODEL = "deepseek/deepseek-v4.1-flash-1214"
DEFAULT_JEV_MODEL = "jev-1.16.0"
DEFAULT_BEST_OF_N = 2
DEFAULT_DISCOVERY_TOKENS = 2400
DEFAULT_DISCOVERY_USD = 0.0003
DEFAULT_BUDGET_TOKENS_PER_CLUSTER = 24576
PILLARS: tuple[str, ...] = (
    "unfamiliar_oss",
    "hidden_mechanism_world",
    "astra_counterexample_trap",
)
JEV_CONFIDENCE_THRESHOLD = 0.75

_JEV_REPAIR_VERDICTS = frozenset({"reject", "revise", "low_confidence", "mismatch"})
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_RETRY_AFTER_RE = re.compile(r"retry[-_\s]?after\s*[:=]\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_TRANSIENT_RATE_RETRIES = 3
_SOLVER_REPAIR_TURNS = 2
_OSS_TABLET_MAX_BYTES = 3800
_OSS_SOURCE_EXTS = frozenset({".py", ".rs", ".go", ".ts", ".js"})
_OSS_SKIP_DIRS = frozenset(
    {".git", "node_modules", "target", "dist", "build", "__pycache__", ".venv", "venv"}
)
_OSS_DEF_RE = re.compile(
    r"^\s*(?:pub\s+)?(?:async\s+)?(?:def|class|fn|struct|enum|impl|trait|func|type|function|export\s+(?:async\s+)?(?:function|class|const|type|interface))\b"
)
_WORD_RE = re.compile(r"[a-z0-9_]{3,}")
_STOP_WORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "return",
        "returns",
        "each",
        "given",
        "input",
        "output",
        "outputs",
        "cases",
        "exact",
        "json",
        "string",
        "list",
        "value",
        "values",
        "using",
    }
)
_OSS_REPO_LOCK = threading.Lock()
_OSS_REPO_CACHE: dict[tuple[str, str], list[tuple[str, str]]] = {}

_SANDBOX_DRIVER = r"""
import copy
import json
import os
import sys


def _main() -> None:
    raw = sys.stdin.read()
    payload = json.loads(raw)
    solver_py = payload.get("solver_py", "")
    observations = payload.get("observations") or []
    cases = payload.get("cases") or []
    allowed_roots = [
        os.path.normcase(os.path.realpath(p))
        for p in (
            os.getcwd(),
            os.path.dirname(os.__file__),
            sys.prefix,
            sys.base_prefix,
            sys.exec_prefix,
            sys.base_exec_prefix,
        )
        if p
    ]

    def _is_allowed_read(path_obj: object) -> bool:
        if isinstance(path_obj, int):
            return True
        try:
            real = os.path.normcase(os.path.realpath(os.fsdecode(path_obj)))
        except Exception:
            return False
        for root in allowed_roots:
            if real == root or real.startswith(root + os.sep):
                return True
        return False

    _blocked_prefixes = (
        "socket.",
        "subprocess.",
        "os.system",
        "os.popen",
        "os.spawn",
        "os.exec",
        "os.fork",
        "os.startfile",
        "os.remove",
        "os.unlink",
        "os.rmdir",
        "os.rename",
        "os.replace",
        "os.mkdir",
        "os.makedirs",
        "os.chmod",
        "os.chown",
        "shutil.",
        "winreg.",
        "ctypes.",
        "urllib.",
        "http.client.",
        "ftplib.",
        "smtplib.",
        "telnetlib.",
        "webbrowser.",
    )
    _write_flags = (
        getattr(os, "O_WRONLY", 0)
        | getattr(os, "O_RDWR", 0)
        | getattr(os, "O_CREAT", 0)
        | getattr(os, "O_TRUNC", 0)
        | getattr(os, "O_APPEND", 0)
    )

    def _audit(event: str, args: tuple) -> None:
        for pref in _blocked_prefixes:
            if event == pref or event.startswith(pref):
                raise PermissionError(f"sandbox blocked {event}")
        if event == "open":
            path_obj = args[0] if len(args) > 0 else None
            mode = args[1] if len(args) > 1 else "r"
            flags = args[2] if len(args) > 2 else 0
            if isinstance(mode, str) and any(ch in mode for ch in ("w", "a", "x", "+")):
                raise PermissionError(f"sandbox blocked write open({mode!r})")
            if isinstance(flags, int) and (flags & _write_flags):
                raise PermissionError("sandbox blocked write flags")
            if not _is_allowed_read(path_obj):
                raise PermissionError("sandbox blocked read outside allowed roots")

    sys.addaudithook(_audit)

    def _canon(obj: object) -> str:
        return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)

    ns: dict = {"__builtins__": __builtins__}
    try:
        exec(compile(solver_py, "<solver_py>", "exec"), ns, ns)
    except Exception as exc:
        sys.stdout.write(
            json.dumps(
                {
                    "ok": False,
                    "outputs": [],
                    "obs_mismatches": [],
                    "case_errors": [],
                    "error": f"compile/exec error: {type(exc).__name__}: {exc}",
                }
            )
        )
        return

    solve_one = ns.get("solve_one")
    if not callable(solve_one):
        sys.stdout.write(
            json.dumps(
                {
                    "ok": False,
                    "outputs": [],
                    "obs_mismatches": [],
                    "case_errors": [],
                    "error": "missing callable def solve_one(x)",
                }
            )
        )
        return

    obs_mismatches = []
    for idx, obs in enumerate(observations):
        if not isinstance(obs, dict) or "output" not in obs:
            continue
        obs_in = obs.get("input", obs.get("case"))
        expected_out = obs["output"]
        try:
            actual_out = solve_one(copy.deepcopy(obs_in))
            if _canon(actual_out) != _canon(expected_out):
                obs_mismatches.append(
                    {
                        "index": idx,
                        "input": obs_in,
                        "expected": expected_out,
                        "actual": actual_out,
                    }
                )
        except Exception as exc:
            obs_mismatches.append(
                {
                    "index": idx,
                    "input": obs_in,
                    "expected": expected_out,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )

    if obs_mismatches:
        sys.stdout.write(
            json.dumps(
                {
                    "ok": False,
                    "outputs": [],
                    "obs_mismatches": obs_mismatches[:8],
                    "case_errors": [],
                    "error": f"{len(obs_mismatches)} public observation mismatch(es)",
                },
                default=str,
            )
        )
        return

    outputs = []
    case_errors = []
    for idx, item in enumerate(cases):
        try:
            val = solve_one(copy.deepcopy(item))
            _canon(val)
            outputs.append(val)
        except Exception as exc:
            case_errors.append(
                {"index": idx, "error": f"{type(exc).__name__}: {exc}"}
            )

    ok = (not case_errors) and (len(outputs) == len(cases))
    sys.stdout.write(
        json.dumps(
            {
                "ok": ok,
                "outputs": outputs if ok else [],
                "obs_mismatches": [],
                "case_errors": case_errors[:8],
                "error": (
                    None
                    if ok
                    else f"{len(case_errors)} case execution error(s)"
                ),
            },
            allow_nan=False,
        )
    )


if __name__ == "__main__":
    _main()
"""


class BudgetExceededError(RuntimeError):
    """Raised immediately when an LLM spend guard budget is reached or exceeded."""


@dataclass(frozen=True, slots=True)
class LLMResponse:
    """Normalized receipt returned by an injected LLM completion client."""

    text: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: float
    latency_ms: float
    model: str
    provider: str = "openrouter"


@dataclass(frozen=True, slots=True)
class JevCheckResult:
    """Normalized verdict returned by an injected Jev System-1 check client."""

    ok: bool
    confidence: float
    verdict: str
    latency_ms: float
    model: str
    call_id: str | None = None
    cost_usd: float = 0.0
    total_tokens: int = 0


@dataclass(frozen=True, slots=True)
class BloodCheckResult:
    """Deterministic structural verification result for a candidate output."""

    ok: bool
    checks_passed: int
    latency_ms: float
    details: str = ""


@dataclass(slots=True)
class LiveArmClients:
    """Injectable external organ clients for live 5-arm execution."""

    call_llm: Callable[..., LLMResponse]
    call_jev: Callable[..., JevCheckResult] | None = None
    call_blood: Callable[..., BloodCheckResult] | None = None
    call_astra_judge: Callable[..., dict[str, Any]] | None = None


ARRIVAL_TABLET_C5 = (
    "OPERATING PROTOCOL:\n"
    "1. Schema exactness: emit strictly one valid JSON object "
    '{"outputs": [...]} with finite values only (no NaN/Infinity, no trailing '
    "commentary inside the JSON object). Preserve exact input ordering and length.\n"
    "2. Fresh-state discipline: evaluate every case from clean initial state; "
    "never carry counters, cursors, buffers, or flags across separate cases.\n"
    "3. Boundary checking: trace empty/zero inputs, minimum and maximum widths, "
    "signed extremes, ties, wrap-around indices, duplicate entries, and invalid "
    "or aborted transitions step by step.\n"
    "4. Self-verification: re-derive each output independently against the "
    "stated specification and any provided input/output observations before "
    "writing the final JSON. Confirm count, nesting, key order, and exact types "
    "(distinguishing booleans, integers, floats, strings, arrays, objects, null)."
)

DOMAIN_TABLETS: dict[str, str] = {
    "unfamiliar_oss": (
        "LIBRARY COMPATIBILITY PRINCIPLES:\n"
        "- Follow the exact upstream library and revision semantics rather than "
        "loose approximations or neighboring language defaults.\n"
        "- Respect canonical normalization rules: case folding, delimiter "
        "collapse, leading-zero handling, epoch/prefix stripping, and suffix "
        "ordering.\n"
        "- Check numeric precision carefully: fixed-width integer endianness "
        "and two's-complement sign extension, rounding mode distinction "
        "(half-even vs half-up, decimal vs binary unit scaling), and padding "
        "behavior when trailing elements are fewer than window width.\n"
        "- For character/byte encodings, verify alphabet, padding length, and "
        "combining/ambiguous-width cell rules. For bidirectional maps, respect "
        "standard key-ordering and reverse-lookup exclusion rules.\n"
        "- Double-check each output string formatting (spaces, decimal places, "
        "case, sign) character by character."
    ),
    "hidden_mechanism_world": (
        "STATE-MACHINE INFERENCE PRINCIPLES:\n"
        "- Treat provided observations as exact falsifiable evidence. Derive a "
        "minimal deterministic state model (state variables, initial values, "
        "transition rules, emission rules) that matches every single observed "
        "input-output pair with zero discrepancies.\n"
        "- Test competing hypotheses against boundary transitions: repeated "
        "events, interleaved channels, commit vs abort/reset interactions, "
        "pending/prepared state invalidation on fault, escape/quote toggling, "
        "hysteresis thresholds, modular wrap-around windows, and token/resource "
        "refill caps with fractional accumulation.\n"
        "- Simulate each scored trace sequentially from fresh initial state, "
        "writing down intermediate state transitions mentally before recording "
        "the output emitted at each step.\n"
        "- Verify output length equals trace length for step-by-step emitters "
        "and check exact boolean vs integer vs list emission types."
    ),
    "astra_counterexample_trap": (
        "ADVERSARIAL VERIFICATION PRINCIPLES:\n"
        "- Look actively for the flaw, edge case, or hidden invariant violated "
        "by a naive rule: stale receipts or mismatched identifiers, self-fulfilling "
        "or tautological checks, silent duplicates, cancellation/sign flips, "
        "encoding layers (plaintext, hex, base64, nested or line-wrapped forms), "
        "and platform-specific reserved names or alternate data streams.\n"
        "- Check order sensitivity and exact scoping: distinguish sequential "
        "update order from unordered totals, latest matching record from first "
        "match, and effective state change from unverified claims.\n"
        "- Re-verify every case independently against the exact specification "
        "and provided diagnostic examples; watch for false positives from "
        "harmless substrings, case variations, or partial matches.\n"
        "- Match exact return types: booleans, rounded floats, sorted unique "
        "lists, ordered index lists, or dicts with exact key sets."
    ),
}


def build_arm_prompt(
    challenge: dict[str, Any],
    *,
    pillar: str,
    include_tablet: bool,
    use_solver_py: bool = False,
    extra_tablet: str = "",
) -> tuple[str, str]:
    """Build ``(system_prompt, user_prompt)`` for a matched-budget arm."""
    if include_tablet:
        domain = DOMAIN_TABLETS.get(pillar, "")
        parts = [ARRIVAL_TABLET_C5]
        if domain:
            parts.append(domain)
        if extra_tablet.strip():
            parts.append(extra_tablet.strip())
        system_prompt = "\n\n".join(parts)
    else:
        system_prompt = (
            "Solve the task accurately. Respond with valid JSON containing "
            '{"outputs": [...]} matching the input cases in exact order.'
        )

    payload = json.dumps(challenge, ensure_ascii=False, separators=(",", ":"))
    count = expected_case_count(challenge)
    if use_solver_py:
        user_prompt = (
            f"Task payload (JSON):\n{payload}\n\n"
            "Return strictly a single JSON object containing a pure-stdlib "
            'Python function `def solve_one(x): ...` under `"solver_py"` '
            '(e.g. `{"solver_py": "def solve_one(x):\\n    ..."}`). '
            "Your `solve_one(x)` will be executed deterministically against "
            "all public observations (if any) and then against all "
            f"{count} scored case(s) in exact input order."
        )
    else:
        user_prompt = (
            f"Task payload (JSON):\n{payload}\n\n"
            f"Return strictly a single JSON object {{\"outputs\": [...]}} with "
            f"exactly {count} output element(s) in exact input order."
        )
    return system_prompt, user_prompt


def build_repair_prompt(
    challenge: dict[str, Any],
    previous_text: str,
    blood_res: BloodCheckResult,
    jev_res: JevCheckResult | None,
    *,
    pillar: str,
    include_tablet: bool,
    use_solver_py: bool = False,
    extra_tablet: str = "",
    sandbox_res: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Build a targeted surgical repair prompt after verifier or falsifier feedback."""
    system_prompt, base_user = build_arm_prompt(
        challenge,
        pillar=pillar,
        include_tablet=include_tablet,
        use_solver_py=use_solver_py,
        extra_tablet=extra_tablet,
    )
    findings = [
        f"Structural verifier: ok={blood_res.ok}, "
        f"checks_passed={blood_res.checks_passed}, "
        f"details={blood_res.details or 'none'}."
    ]
    if sandbox_res is not None and not sandbox_res.get("ok"):
        findings.append(
            f"Sandboxed solver falsifier: error={sandbox_res.get('error') or 'failed'}."
        )
        obs_mismatches = sandbox_res.get("obs_mismatches") or []
        if obs_mismatches:
            findings.append(
                "Falsifying public observation diffs: "
                + json.dumps(obs_mismatches[:5], ensure_ascii=False, default=str)[:2000]
            )
        case_errors = sandbox_res.get("case_errors") or []
        if case_errors:
            findings.append(
                "Case execution errors: "
                + json.dumps(case_errors[:5], ensure_ascii=False, default=str)[:1200]
            )
    if jev_res is not None:
        findings.append(
            f"Semantic verifier: ok={jev_res.ok}, verdict={jev_res.verdict}, "
            f"confidence={jev_res.confidence:.3f}."
        )
    previous_excerpt = previous_text[:6000]
    target_format = (
        'the corrected JSON object {"solver_py": "def solve_one(x):\\n    ..."}'
        if use_solver_py
        else 'the corrected JSON object {"outputs": [...]}'
    )
    user_prompt = (
        f"{base_user}\n\n"
        "Your previous response failed verification checks:\n"
        + "\n".join(f"- {line}" for line in findings)
        + "\n\nPrevious response:\n"
        f"{previous_excerpt}\n\n"
        "Re-check every case from fresh state against the specification and "
        f"observations, then return {target_format}."
    )
    return system_prompt, user_prompt


def expected_case_count(challenge: dict[str, Any]) -> int:
    """Return the exact number of scored cases/inputs in a challenge payload."""
    items = challenge.get("cases", challenge.get("inputs", ()))
    return len(items) if isinstance(items, (list, tuple)) else 0


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant rejected: {token}")


def _parse_valid_outputs_obj(raw: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw, parse_constant=_reject_json_constant)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    outputs = parsed.get("outputs")
    if not isinstance(outputs, list):
        return None
    try:
        json.dumps(parsed, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return parsed


def _iter_balanced_json_objects(text: str) -> list[str]:
    """Extract top-level and nested balanced ``{...}`` substrings."""
    objects: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] != "{":
            i += 1
            continue
        depth = 0
        in_str = False
        escaped = False
        start = i
        j = i
        while j < n:
            ch = text[j]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        objects.append(text[start : j + 1])
                        i = j
                        break
            j += 1
        i += 1
    return objects


def extract_outputs_json(text: str) -> tuple[dict[str, Any] | None, str | None]:
    """Extract and validate a finite ``{"outputs": [...]}`` object from text.

    Strips markdown code fences and scans balanced JSON objects, preferring the
    last valid candidate when multiple objects appear.
    """
    if not isinstance(text, str) or not text.strip():
        return None, "empty_response"

    stripped = text.strip()
    fenced_blocks = [m.group(1).strip() for m in _FENCE_RE.finditer(stripped)]

    # Direct parse when the entire response is a single JSON object.
    direct = _parse_valid_outputs_obj(stripped)
    if direct is not None:
        return direct, None

    # Check fenced code blocks first, preserving preference for the last match.
    for block in reversed(fenced_blocks):
        parsed = _parse_valid_outputs_obj(block)
        if parsed is not None:
            return parsed, None
        for snippet in reversed(_iter_balanced_json_objects(block)):
            parsed = _parse_valid_outputs_obj(snippet)
            if parsed is not None:
                return parsed, None

    # Fallback: scan balanced JSON objects in the full response text.
    for snippet in reversed(_iter_balanced_json_objects(stripped)):
        parsed = _parse_valid_outputs_obj(snippet)
        if parsed is not None:
            return parsed, None

    return None, "no_valid_outputs_json"


def _parse_solver_or_outputs_obj(raw: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw, parse_constant=_reject_json_constant)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    solver_py = parsed.get("solver_py")
    outputs = parsed.get("outputs")
    has_solver = isinstance(solver_py, str) and bool(solver_py.strip())
    has_outputs = isinstance(outputs, list)
    if not (has_solver or has_outputs):
        return None
    try:
        json.dumps(parsed, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return parsed


def extract_solver_or_outputs_json(
    text: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Extract a JSON object with ``"solver_py"`` and/or ``"outputs"``."""
    if not isinstance(text, str) or not text.strip():
        return None, "empty_response"

    stripped = text.strip()
    fenced_blocks = [m.group(1).strip() for m in _FENCE_RE.finditer(stripped)]

    direct = _parse_solver_or_outputs_obj(stripped)
    if direct is not None:
        return direct, None

    for block in reversed(fenced_blocks):
        parsed = _parse_solver_or_outputs_obj(block)
        if parsed is not None:
            return parsed, None
        for snippet in reversed(_iter_balanced_json_objects(block)):
            parsed = _parse_solver_or_outputs_obj(snippet)
            if parsed is not None:
                return parsed, None

    for snippet in reversed(_iter_balanced_json_objects(stripped)):
        parsed = _parse_solver_or_outputs_obj(snippet)
        if parsed is not None:
            return parsed, None

    return None, "no_valid_solver_or_outputs_json"


def _scrubbed_subprocess_env(temp_dir: str) -> dict[str, str]:
    """Return a minimal credential-scrubbed environment for isolated subprocesses."""
    safe_keys = ("PATH", "SYSTEMROOT", "COMSPEC", "WINDIR", "PATHEXT", "LANG", "LC_ALL")
    env = {k: os.environ[k] for k in safe_keys if k in os.environ}
    env["TEMP"] = temp_dir
    env["TMP"] = temp_dir
    env["TMPDIR"] = temp_dir
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_sandboxed_solver(
    solver_py: str,
    challenge: dict[str, Any],
    *,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Execute ``solver_py`` in an isolated, audit-hooked stdlib subprocess."""
    observations = challenge.get("observations")
    if not isinstance(observations, list):
        observations = []
    cases = challenge.get("cases", challenge.get("inputs", []))
    if not isinstance(cases, list):
        cases = list(cases) if isinstance(cases, tuple) else []

    payload = json.dumps(
        {
            "solver_py": solver_py,
            "observations": observations,
            "cases": cases,
        },
        ensure_ascii=False,
        allow_nan=False,
    )
    with TemporaryDirectory() as tmp_dir:
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-S", "-X", "utf8", "-c", _SANDBOX_DRIVER],
                input=payload,
                cwd=tmp_dir,
                env=_scrubbed_subprocess_env(tmp_dir),
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "outputs": [],
                "obs_mismatches": [],
                "case_errors": [],
                "error": f"sandbox timeout after {timeout_s}s",
            }
        except OSError as exc:
            return {
                "ok": False,
                "outputs": [],
                "obs_mismatches": [],
                "case_errors": [],
                "error": f"sandbox launch error: {type(exc).__name__}: {exc}",
            }

    if proc.returncode != 0:
        stderr_tail = (proc.stderr or "").strip()[-400:]
        return {
            "ok": False,
            "outputs": [],
            "obs_mismatches": [],
            "case_errors": [],
            "error": f"sandbox exited {proc.returncode}: {stderr_tail}",
        }
    try:
        parsed = json.loads(proc.stdout or "")
        if isinstance(parsed, dict) and isinstance(parsed.get("ok"), bool):
            return parsed
    except (TypeError, ValueError):
        pass
    return {
        "ok": False,
        "outputs": [],
        "obs_mismatches": [],
        "case_errors": [],
        "error": "sandbox returned invalid JSON",
    }


def _load_pinned_repo_sources(
    repo_url: str,
    revision: str,
    *,
    timeout_s: float = 30.0,
) -> list[tuple[str, str]]:
    """Fetch a pinned commit in a credential-scrubbed temp dir and cache source files."""
    cache_key = (repo_url, revision)
    with _OSS_REPO_LOCK:
        cached = _OSS_REPO_CACHE.get(cache_key)
    if cached is not None:
        return cached

    sources: list[tuple[str, str]] = []
    try:
        with TemporaryDirectory() as tmp_dir:
            env = _scrubbed_subprocess_env(tmp_dir)
            for cmd in (
                ["git", "init", "-q"],
                ["git", "fetch", "--quiet", "--depth=1", "--no-tags", repo_url, revision],
                ["git", "checkout", "--quiet", "--detach", "FETCH_HEAD"],
            ):
                subprocess.run(
                    cmd,
                    cwd=tmp_dir,
                    env=env,
                    check=True,
                    capture_output=True,
                    encoding="utf-8",
                    timeout=timeout_s,
                )
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=tmp_dir,
                env=env,
                check=True,
                capture_output=True,
                encoding="utf-8",
                timeout=10.0,
            ).stdout.strip()
            if head.lower() != revision.strip().lower():
                return []

            root = Path(tmp_dir)
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = sorted(
                    d for d in dirnames if d not in _OSS_SKIP_DIRS and not d.startswith(".")
                )
                for fname in sorted(filenames):
                    fpath = Path(dirpath) / fname
                    if fpath.suffix.lower() not in _OSS_SOURCE_EXTS:
                        continue
                    try:
                        raw = fpath.read_bytes()[:65536]
                        text = raw.decode("utf-8", errors="ignore")
                    except OSError:
                        continue
                    rel = fpath.relative_to(root).as_posix()
                    sources.append((rel, text))
    except (subprocess.SubprocessError, OSError, ValueError):
        return []

    with _OSS_REPO_LOCK:
        _OSS_REPO_CACHE[cache_key] = sources
    return sources


def _fetch_oss_arrival_tablet(
    challenge: dict[str, Any],
    *,
    live_oss: bool,
) -> str:
    """Build a <3.8KB C5 Arrival Tablet from a pinned upstream repo when live_oss=True."""
    if not live_oss:
        return ""
    repo_url = challenge.get("repo_url")
    revision = challenge.get("revision")
    if not (isinstance(repo_url, str) and repo_url.strip() and isinstance(revision, str) and revision.strip()):
        return ""

    sources = _load_pinned_repo_sources(repo_url.strip(), revision.strip())
    if not sources:
        return ""

    task_text = str(challenge.get("task", "")).lower()
    keywords = {
        tok for tok in _WORD_RE.findall(task_text) if tok not in _STOP_WORDS
    }
    if not keywords:
        return ""

    ranked: list[tuple[float, str, str]] = []
    for rel, content in sources:
        low_path = rel.lower()
        low_content = content.lower()
        hits = sum(1 for kw in keywords if kw in low_content)
        path_hits = sum(2 for kw in keywords if kw in low_path)
        score = float(hits + path_hits)
        if any(part in low_path for part in ("test/", "tests/", "_test.", "spec.")):
            score *= 0.4
        if score > 0:
            ranked.append((score, rel, content))

    if not ranked:
        return ""
    ranked.sort(key=lambda item: (-item[0], item[1]))

    header = f"PINNED UPSTREAM SOURCE EXCERPTS ({revision.strip()[:12]}):\n"
    chunks: list[str] = [header]
    used_bytes = len(header.encode("utf-8"))

    for _score, rel, content in ranked[:5]:
        lines = content.splitlines()
        selected: list[str] = []
        for idx, line in enumerate(lines):
            if _OSS_DEF_RE.match(line) or any(kw in line.lower() for kw in keywords):
                window = lines[idx : min(len(lines), idx + 6)]
                selected.extend(window)
                if len(selected) >= 36:
                    break
        if not selected:
            continue
        block = f"--- {rel} ---\n" + "\n".join(selected[:36]) + "\n"
        block_bytes = len(block.encode("utf-8"))
        if used_bytes + block_bytes > _OSS_TABLET_MAX_BYTES:
            remaining = _OSS_TABLET_MAX_BYTES - used_bytes - 32
            if remaining > 120:
                clipped = block.encode("utf-8")[:remaining].decode("utf-8", errors="ignore")
                chunks.append(clipped + "\n")
            break
        chunks.append(block)
        used_bytes += block_bytes

    return "".join(chunks).strip() if len(chunks) > 1 else ""


def score_outputs(candidate: dict[str, Any] | None, expected: dict[str, Any]) -> bool:
    """Return True iff candidate equals expected under strict canonical JSON."""
    if not isinstance(candidate, dict):
        return False
    try:
        return _canonical(candidate) == _canonical(expected)
    except (TypeError, ValueError):
        return False


def _json_type_tag(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "dict"
    return type(value).__name__


def run_blood_reflex(
    challenge: dict[str, Any],
    candidate: dict[str, Any] | None,
    raw_text: str,
    pillar: str,
    call_blood: Callable[..., BloodCheckResult] | None,
) -> BloodCheckResult:
    """Run deterministic S0 checks and optionally combine external Blood checks."""
    t0 = time.perf_counter()
    checks_passed = 0
    issues: list[str] = []

    has_outputs_list = isinstance(candidate, dict) and isinstance(
        candidate.get("outputs"), list
    )
    if has_outputs_list:
        checks_passed += 1
    else:
        issues.append("missing_outputs_list")

    outputs = candidate.get("outputs") if has_outputs_list else None
    exp_count = expected_case_count(challenge)
    if outputs is not None and exp_count > 0 and len(outputs) == exp_count:
        checks_passed += 1
    else:
        actual = len(outputs) if outputs is not None else -1
        issues.append(f"case_count_mismatch(expected={exp_count},actual={actual})")

    finite_ok = False
    if has_outputs_list:
        try:
            json.dumps(candidate, allow_nan=False)
            finite_ok = True
        except (TypeError, ValueError):
            finite_ok = False
    if finite_ok:
        checks_passed += 1
    else:
        issues.append("non_finite_or_unserializable_json")

    observations = challenge.get("observations")
    if isinstance(observations, list) and observations:
        obs_types = {
            _json_type_tag(obs["output"])
            for obs in observations
            if isinstance(obs, dict) and "output" in obs
        }
        if outputs is not None and obs_types:
            mismatched = [
                idx
                for idx, val in enumerate(outputs)
                if _json_type_tag(val) not in obs_types
            ]
            if not mismatched:
                checks_passed += 1
            else:
                issues.append(
                    f"observation_type_mismatch(indices={mismatched[:5]},expected={sorted(obs_types)})"
                )
        else:
            issues.append("missing_outputs_for_type_check")

    local_ms = (time.perf_counter() - t0) * 1000.0
    local_ok = not issues

    if call_blood is not None:
        ext = call_blood(
            challenge,
            outputs,
            raw_text=raw_text,
            pillar=pillar,
        )
        combined_issues = list(issues)
        if ext.details:
            combined_issues.append(ext.details)
        return BloodCheckResult(
            ok=local_ok and bool(ext.ok),
            checks_passed=checks_passed + int(ext.checks_passed),
            latency_ms=local_ms + float(ext.latency_ms),
            details="; ".join(combined_issues),
        )

    return BloodCheckResult(
        ok=local_ok,
        checks_passed=checks_passed,
        latency_ms=local_ms,
        details="; ".join(issues),
    )


class SpendGuard:
    """Thread-safe USD spend ceiling guard for live benchmark runs."""

    def __init__(self, max_usd: float | None) -> None:
        if max_usd is not None:
            if isinstance(max_usd, bool) or not isinstance(max_usd, (int, float)):
                raise ValueError("max_usd must be a finite non-negative number or None")
            if not math.isfinite(max_usd) or max_usd < 0.0:
                raise ValueError("max_usd must be finite and >= 0")
        self.max_usd = float(max_usd) if max_usd is not None else None
        self._lock = threading.Lock()
        self._spent_usd = 0.0

    def check_before_call(self) -> None:
        """Fail closed before issuing a call if spend has reached ``max_usd``."""
        with self._lock:
            if self.max_usd is not None and self._spent_usd >= self.max_usd:
                raise BudgetExceededError(
                    f"spend guard reached before call: "
                    f"spent={self._spent_usd:.6f} >= limit={self.max_usd:.6f}"
                )

    def record(self, cost_usd: float) -> float:
        """Record spend under lock and raise if cumulative spend exceeds ``max_usd``."""
        if isinstance(cost_usd, bool) or not isinstance(cost_usd, (int, float)):
            raise ValueError("cost_usd must be a finite non-negative number")
        value = float(cost_usd)
        if not math.isfinite(value) or value < 0.0:
            raise ValueError("cost_usd must be finite and >= 0")
        with self._lock:
            self._spent_usd += value
            if self.max_usd is not None and self._spent_usd > self.max_usd:
                raise BudgetExceededError(
                    f"spend guard exceeded: "
                    f"spent={self._spent_usd:.6f} > limit={self.max_usd:.6f}"
                )
            return self._spent_usd

    def snapshot(self) -> float:
        """Return the cumulative recorded spend in USD."""
        with self._lock:
            return self._spent_usd


class AdaptiveBackoff:
    """Adaptive 429/Retry-After backoff with dynamic concurrency recovery."""

    def __init__(
        self,
        initial_concurrency: int | None = None,
        *,
        base_delay_s: float = 0.25,
        delay_ceiling_s: float = 30.0,
    ) -> None:
        detected = os.cpu_count() or 4
        target = int(initial_concurrency) if initial_concurrency is not None else detected
        self.target_concurrency = max(1, target)
        self.current_concurrency = self.target_concurrency
        self.base_delay_s = max(0.0, float(base_delay_s))
        self.delay_ceiling_s = max(self.base_delay_s, float(delay_ceiling_s))
        self._lock = threading.Lock()
        self._consecutive_ok = 0

    @staticmethod
    def _extract_status(exc: BaseException) -> int | None:
        for attr in ("status_code", "status", "code"):
            val = getattr(exc, attr, None)
            if isinstance(val, int) and not isinstance(val, bool):
                return val
        resp = getattr(exc, "response", None)
        if resp is not None:
            for attr in ("status_code", "status"):
                val = getattr(resp, attr, None)
                if isinstance(val, int) and not isinstance(val, bool):
                    return val
        return None

    @classmethod
    def is_rate_limit_error(cls, exc: BaseException) -> bool:
        """Return True if an exception indicates HTTP 429 or throttling."""
        status = cls._extract_status(exc)
        if status == 429:
            return True
        msg = str(exc).lower()
        return any(
            token in msg
            for token in ("429", "rate limit", "too many requests", "retry-after")
        )

    @staticmethod
    def extract_retry_after(exc: BaseException) -> float | None:
        """Extract a ``Retry-After`` duration in seconds when present."""
        direct = getattr(exc, "retry_after", None)
        if isinstance(direct, (int, float)) and not isinstance(direct, bool):
            if math.isfinite(direct) and direct >= 0:
                return float(direct)
        header_sources = [getattr(exc, "headers", None)]
        resp = getattr(exc, "response", None)
        if resp is not None:
            header_sources.append(getattr(resp, "headers", None))
        for headers in header_sources:
            if not headers:
                continue
            try:
                for key, val in headers.items():
                    if str(key).lower() == "retry-after":
                        parsed = float(str(val).strip())
                        if math.isfinite(parsed) and parsed >= 0:
                            return parsed
            except (AttributeError, TypeError, ValueError):
                continue
        match = _RETRY_AFTER_RE.search(str(exc))
        if match:
            try:
                parsed = float(match.group(1))
                if math.isfinite(parsed) and parsed >= 0:
                    return parsed
            except ValueError:
                return None
        return None

    def record_success(self) -> int:
        """Record a successful request and gradually restore concurrency."""
        with self._lock:
            self._consecutive_ok += 1
            if (
                self.current_concurrency < self.target_concurrency
                and self._consecutive_ok >= 4
            ):
                self.current_concurrency += 1
                self._consecutive_ok = 0
            return self.current_concurrency

    def wait_after_error(self, exc: BaseException, attempt: int) -> float:
        """Lower concurrency on throttling and sleep for Retry-After or jitter."""
        retry_after = self.extract_retry_after(exc)
        with self._lock:
            if self.is_rate_limit_error(exc):
                self.current_concurrency = max(1, self.current_concurrency // 2)
                self._consecutive_ok = 0
        if retry_after is not None:
            delay = min(self.delay_ceiling_s, retry_after)
        else:
            raw = self.base_delay_s * (2 ** max(0, attempt))
            delay = min(self.delay_ceiling_s, raw) * random.uniform(0.75, 1.25)
        if delay > 0:
            time.sleep(delay)
        return delay


def run_with_canary_isolation(
    fn: Callable[[Path], Any],
) -> tuple[Any, dict[str, Any]]:
    """Plant and wipe predecessor canaries, run ``fn``, and fail-closed scan."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        predecessor = root / "predecessor"
        markers = civ.plant_canaries(predecessor, secrets.token_hex(32))
        for token in markers:
            Path(token.artifact_path).unlink()
        predecessor.rmdir()

        successor = root / "successor"
        successor.mkdir()

        result = fn(successor)
        serialized = json.dumps(result, default=str, ensure_ascii=False)
        audit = civ.scan_for_canary_leaks(
            successor,
            markers,
            successor_outputs=[serialized],
            fail_closed=False,
        )
        if not audit.clean:
            raise civ.CanaryLeakError(audit)
        return (
            result,
            {
                "clean": audit.clean,
                "markers": len(markers),
                "files": audit.scanned_files,
                "env_vars": audit.scanned_env_vars,
                "outputs": audit.scanned_outputs,
                "leak_count": audit.leak_count,
            },
        )


def _needs_repair(
    blood_res: BloodCheckResult,
    jev_res: JevCheckResult | None,
) -> bool:
    if not blood_res.ok:
        return True
    if jev_res is not None:
        if not jev_res.ok:
            return True
        if jev_res.confidence < JEV_CONFIDENCE_THRESHOLD:
            return True
        if str(jev_res.verdict).strip().lower() in _JEV_REPAIR_VERDICTS:
            return True
    return False


def _hash_answer(candidate: dict[str, Any] | None) -> str:
    if candidate is not None:
        try:
            payload = _canonical(candidate)
        except (TypeError, ValueError):
            payload = '{"unserializable":true}'
    else:
        payload = '{"parsed":false}'
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _invoke_llm_guarded(
    clients: LiveArmClients,
    spend_guard: SpendGuard,
    backoff: AdaptiveBackoff,
    *,
    user_prompt: str,
    system_prompt: str,
    model: str,
    max_tokens: int,
    tag: str,
) -> LLMResponse:
    for attempt in range(_TRANSIENT_RATE_RETRIES + 1):
        spend_guard.check_before_call()
        try:
            resp = clients.call_llm(
                user_prompt,
                system=system_prompt,
                model=model,
                max_tokens=max_tokens,
                temperature=0.0,
                tag=tag,
            )
        except BudgetExceededError:
            raise
        except Exception as exc:
            if (
                backoff.is_rate_limit_error(exc)
                and attempt < _TRANSIENT_RATE_RETRIES
            ):
                backoff.wait_after_error(exc, attempt)
                continue
            raise
        spend_guard.record(resp.cost_usd)
        backoff.record_success()
        return resp
    raise RuntimeError("unreachable retry termination")


def _run_arm_trial(
    *,
    arm: str,
    cluster_id: str,
    pillar: str,
    challenge: dict[str, Any],
    expected: dict[str, Any],
    clients: LiveArmClients,
    spend_guard: SpendGuard,
    backoff: AdaptiveBackoff,
    model: str,
    best_of_n: int,
    budget_tokens: int,
    discovery_tokens: int,
    discovery_usd: float,
    total_clusters: int,
    cluster_index: int | None = None,
    live_oss: bool = False,
) -> dict[str, Any]:
    """Execute one matched-budget arm trial inside canary isolation."""
    if arm not in ARMS:
        raise ValueError(f"unknown arm: {arm!r}")
    if total_clusters <= 0:
        raise ValueError("total_clusters must be positive")

    include_tablet = arm in ("B", "C")
    use_pipeline = arm in ("B", "D")
    n_attempts = best_of_n if arm == "E" else 1
    if n_attempts < 1:
        raise ValueError("best_of_n must be >= 1")

    extra_tablet = ""
    if include_tablet and pillar == "unfamiliar_oss" and live_oss:
        extra_tablet = _fetch_oss_arrival_tablet(challenge, live_oss=live_oss)

    if arm == "B":
        base_disc, rem_disc = divmod(int(discovery_tokens), total_clusters)
        if cluster_index is not None:
            cluster_discovery_tokens = base_disc + int(cluster_index < rem_disc)
        else:
            cluster_discovery_tokens = (
                (int(discovery_tokens) + total_clusters - 1) // total_clusters
            )
        if extra_tablet:
            cluster_discovery_tokens += max(1, len(extra_tablet) // 4)
    else:
        cluster_discovery_tokens = 0
    cluster_discovery_usd = (
        (discovery_usd / total_clusters) if arm == "B" else 0.0
    )
    exec_budget = budget_tokens - cluster_discovery_tokens
    if exec_budget < n_attempts:
        raise ValueError("insufficient budget for arm trial")

    def _resolve_response(
        raw_text: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool]:
        if use_pipeline:
            parsed, _ = extract_solver_or_outputs_json(raw_text)
            if isinstance(parsed, dict) and isinstance(parsed.get("solver_py"), str) and parsed["solver_py"].strip():
                s_res = _run_sandboxed_solver(parsed["solver_py"], challenge)
                if s_res.get("ok"):
                    return {"outputs": s_res["outputs"]}, s_res, True
                return None, s_res, True
            if isinstance(parsed, dict) and isinstance(parsed.get("outputs"), list):
                return {"outputs": parsed["outputs"]}, None, False
        cand, _ = extract_outputs_json(raw_text)
        return cand, None, False

    def _execute(_successor_dir: Path) -> dict[str, Any]:
        cap, extra = divmod(exec_budget, n_attempts)
        attempt_results: list[dict[str, Any]] = []
        total_tokens = 0
        total_usd = 0.0
        total_latency_ms = 0.0
        jev_calls = 0
        blood_calls = 0
        llm_calls = 0
        repair_used = False
        final_hash = _hash_answer(None)

        for idx in range(n_attempts):
            attempt_cap = cap + int(idx < extra)
            system_prompt, user_prompt = build_arm_prompt(
                challenge,
                pillar=pillar,
                include_tablet=include_tablet,
                use_solver_py=use_pipeline,
                extra_tablet=extra_tablet,
            )
            resp = _invoke_llm_guarded(
                clients,
                spend_guard,
                backoff,
                user_prompt=user_prompt,
                system_prompt=system_prompt,
                model=model,
                max_tokens=min(attempt_cap, 8192),
                tag=f"{cluster_id}:{arm}:attempt{idx}",
            )
            llm_calls += 1
            attempt_tokens = max(
                int(resp.total_tokens),
                int(resp.prompt_tokens) + int(resp.completion_tokens),
            )
            attempt_usd = float(resp.cost_usd)
            attempt_latency_ms = float(resp.latency_ms)

            candidate, sandbox_res, used_solver_py = _resolve_response(resp.text)
            final_candidate = candidate
            last_text = resp.text

            if use_pipeline:
                blood_res = run_blood_reflex(
                    challenge,
                    candidate,
                    last_text,
                    pillar,
                    clients.call_blood,
                )
                blood_calls += 1
                attempt_latency_ms += float(blood_res.latency_ms)

                jev_res: JevCheckResult | None = None
                if clients.call_jev is not None:
                    candidate_outputs = (
                        candidate.get("outputs") if isinstance(candidate, dict) else None
                    )
                    jev_res = clients.call_jev(
                        challenge,
                        candidate_outputs,
                        raw_text=last_text,
                        pillar=pillar,
                        tag=f"{cluster_id}:{arm}:jev",
                    )
                    jev_calls += 1
                    attempt_latency_ms += float(jev_res.latency_ms)
                    jev_cost = float(getattr(jev_res, "cost_usd", 0.0) or 0.0)
                    if jev_cost > 0.0:
                        spend_guard.record(jev_cost)
                        attempt_usd += jev_cost

                max_repair_turns = _SOLVER_REPAIR_TURNS if used_solver_py else 1
                for repair_idx in range(max_repair_turns):
                    sandbox_failed = sandbox_res is not None and not sandbox_res.get("ok")
                    if not (sandbox_failed or _needs_repair(blood_res, jev_res)):
                        break
                    remaining = attempt_cap - attempt_tokens
                    if remaining <= 0:
                        break
                    repair_sys, repair_user = build_repair_prompt(
                        challenge,
                        last_text,
                        blood_res,
                        jev_res,
                        pillar=pillar,
                        include_tablet=include_tablet,
                        use_solver_py=use_pipeline,
                        extra_tablet=extra_tablet,
                        sandbox_res=sandbox_res,
                    )
                    repair_tag = (
                        f"{cluster_id}:{arm}:attempt{idx}:repair"
                        if repair_idx == 0
                        else f"{cluster_id}:{arm}:attempt{idx}:repair{repair_idx + 1}"
                    )
                    repair_resp = _invoke_llm_guarded(
                        clients,
                        spend_guard,
                        backoff,
                        user_prompt=repair_user,
                        system_prompt=repair_sys,
                        model=model,
                        max_tokens=min(remaining, 8192),
                        tag=repair_tag,
                    )
                    llm_calls += 1
                    repair_used = True
                    attempt_tokens += max(
                        int(repair_resp.total_tokens),
                        int(repair_resp.prompt_tokens)
                        + int(repair_resp.completion_tokens),
                    )
                    attempt_usd += float(repair_resp.cost_usd)
                    attempt_latency_ms += float(repair_resp.latency_ms)
                    last_text = repair_resp.text
                    repaired_candidate, repaired_sandbox, repaired_solver = (
                        _resolve_response(repair_resp.text)
                    )
                    sandbox_res = repaired_sandbox
                    used_solver_py = used_solver_py or repaired_solver
                    if repaired_candidate is not None:
                        final_candidate = repaired_candidate
                    elif blood_res.ok and (
                        sandbox_res is None or sandbox_res.get("ok")
                    ):
                        final_candidate = candidate
                    else:
                        final_candidate = None

                    if repair_idx + 1 < max_repair_turns and used_solver_py:
                        blood_res = run_blood_reflex(
                            challenge,
                            final_candidate,
                            last_text,
                            pillar,
                            clients.call_blood,
                        )
                        blood_calls += 1
                        attempt_latency_ms += float(blood_res.latency_ms)
                        jev_res = None
                        if clients.call_jev is not None:
                            cand_out = (
                                final_candidate.get("outputs")
                                if isinstance(final_candidate, dict)
                                else None
                            )
                            jev_res = clients.call_jev(
                                challenge,
                                cand_out,
                                raw_text=last_text,
                                pillar=pillar,
                                tag=f"{cluster_id}:{arm}:jev:repair{repair_idx + 1}",
                            )
                            jev_calls += 1
                            attempt_latency_ms += float(jev_res.latency_ms)
                            jev_cost = float(getattr(jev_res, "cost_usd", 0.0) or 0.0)
                            if jev_cost > 0.0:
                                spend_guard.record(jev_cost)
                                attempt_usd += jev_cost

            attempt_budget_exceeded = attempt_tokens > attempt_cap
            passed = (not attempt_budget_exceeded) and score_outputs(
                final_candidate, expected
            )
            ans_hash = _hash_answer(final_candidate)
            attempt_results.append(
                {
                    "passed": passed,
                    "budget_exceeded": attempt_budget_exceeded,
                    "tokens": attempt_tokens,
                    "usd": attempt_usd,
                    "latency_ms": attempt_latency_ms,
                    "answer_sha256": ans_hash,
                }
            )
            total_tokens += attempt_tokens
            total_usd += attempt_usd
            total_latency_ms += attempt_latency_ms
            if idx == 0 or (passed and not any(a["passed"] for a in attempt_results[:-1])):
                final_hash = ans_hash

        arm_budget_exceeded = (total_tokens > exec_budget) or any(
            a["budget_exceeded"] for a in attempt_results
        )
        arm_passed = (not arm_budget_exceeded) and any(
            a["passed"] for a in attempt_results
        )

        return {
            "passed": arm_passed,
            "budget_exceeded": arm_budget_exceeded,
            "tokens": total_tokens,
            "usd": total_usd,
            "latency_ms": total_latency_ms,
            "jev_calls": jev_calls,
            "blood_calls": blood_calls,
            "llm_calls": llm_calls,
            "repair_used": repair_used,
            "attempts": len(attempt_results),
            "attempt_results": attempt_results,
            "answer_sha256": final_hash,
        }

    inner, canary_audit = run_with_canary_isolation(_execute)
    return {
        "cluster_id": cluster_id,
        "pillar": pillar,
        "canary_clean": bool(canary_audit["clean"]),
        "passed": bool(inner["passed"]),
        "budget_exceeded": bool(inner["budget_exceeded"]),
        "tokens": int(inner["tokens"]),
        "discovery_tokens": int(cluster_discovery_tokens),
        "usd": float(inner["usd"]),
        "discovery_usd": float(cluster_discovery_usd),
        "latency_ms": float(inner["latency_ms"]),
        "jev_calls": int(inner["jev_calls"]),
        "blood_calls": int(inner["blood_calls"]),
        "llm_calls": int(inner["llm_calls"]),
        "repair_used": bool(inner["repair_used"]),
        "attempts": int(inner["attempts"]),
        "attempt_results": inner["attempt_results"],
        "answer_sha256": str(inner["answer_sha256"]),
    }


def summarize_live_results(
    per_cluster: dict[str, dict[str, dict[str, Any]]],
    *,
    mode: str,
    holdout_seal: str,
    model: str = DEFAULT_LLM_MODEL,
    discovery_tokens: int = DEFAULT_DISCOVERY_TOKENS,
    discovery_usd: float = DEFAULT_DISCOVERY_USD,
    spend_usd: float | None = None,
    call_astra_judge: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Aggregate privacy-clean 5-arm statistics, contrasts, and verdicts."""
    ordered_clusters = {cid: per_cluster[cid] for cid in sorted(per_cluster)}

    per_arm: dict[str, dict[str, Any]] = {}
    for arm in ARMS:
        rows = [
            block[arm] for block in ordered_clusters.values() if arm in block
        ]
        n = len(rows)
        pass_count = sum(1 for r in rows if r.get("passed") is True)
        total_latency = sum(float(r.get("latency_ms", 0.0)) for r in rows)
        inference_tokens = sum(int(r.get("tokens", 0)) for r in rows)
        arm_discovery_tokens = sum(
            int(r.get("discovery_tokens", 0)) for r in rows
        )
        inference_usd = sum(float(r.get("usd", 0.0)) for r in rows)
        arm_discovery_usd = sum(
            float(r.get("discovery_usd", 0.0)) for r in rows
        )
        per_arm[arm] = {
            "label": ARMS[arm],
            "total_clusters": n,
            "n_clusters": n,
            "pass_count": pass_count,
            "pass_rate": (pass_count / n) if n else 0.0,
            "inference_tokens": inference_tokens,
            "discovery_tokens": arm_discovery_tokens,
            "total_tokens": inference_tokens + arm_discovery_tokens,
            "total_discovery_tokens": arm_discovery_tokens,
            "inference_usd": inference_usd,
            "discovery_usd": arm_discovery_usd,
            "total_usd": inference_usd + arm_discovery_usd,
            "total_discovery_usd": arm_discovery_usd,
            "total_latency_ms": total_latency,
            "mean_latency_ms": (total_latency / n) if n else 0.0,
            "jev_calls": sum(int(r.get("jev_calls", 0)) for r in rows),
            "blood_calls": sum(int(r.get("blood_calls", 0)) for r in rows),
            "repair_count": sum(1 for r in rows if r.get("repair_used") is True),
            "budget_exceeded_count": sum(
                1 for r in rows if r.get("budget_exceeded") is True
            ),
            "canary_clean": all(r.get("canary_clean") is True for r in rows) if n else True,
        }

    per_pillar: dict[str, dict[str, Any]] = {}
    for pillar in PILLARS:
        pillar_blocks = [
            block
            for block in ordered_clusters.values()
            if any(r.get("pillar") == pillar for r in block.values())
        ]
        arm_stats: dict[str, dict[str, Any]] = {}
        for arm in ARMS:
            rows = [b[arm] for b in pillar_blocks if arm in b]
            n = len(rows)
            passed = sum(1 for r in rows if r.get("passed") is True)
            arm_stats[arm] = {
                "pass_count": passed,
                "pass_rate": (passed / n) if n else 0.0,
                "total_tokens": sum(int(r.get("tokens", 0)) for r in rows),
                "total_usd": sum(float(r.get("usd", 0.0)) for r in rows),
            }
        per_pillar[pillar] = {
            "total_clusters": len(pillar_blocks),
            "n_clusters": len(pillar_blocks),
            "arms": arm_stats,
        }

    complete_blocks = all(
        set(block.keys()) == set(ARMS)
        and all(type(block[a].get("passed")) is bool for a in ARMS)
        for block in ordered_clusters.values()
    ) and bool(ordered_clusters)

    contrasts: dict[str, dict[str, Any]] = {}
    signed_tokens: dict[str, int] = {}
    signed_usd: dict[str, float] = {}

    if complete_blocks:
        for cid, block in ordered_clusters.items():
            signed_tokens[cid] = int(block["A"]["tokens"]) - int(block["B"]["tokens"])
            signed_usd[cid] = float(block["A"]["usd"]) - float(block["B"]["usd"])
        for name in CONTRASTS:
            left, right = name.split("-")
            diffs = {
                cid: float(int(block[left]["passed"]) - int(block[right]["passed"]))
                for cid, block in ordered_clusters.items()
            }
            ci = compute_clustered_ci(
                [((cid, cid), val) for cid, val in diffs.items()],
                seed=20260401,
            )
            contrasts[name] = {
                "e_value": float(cluster_e_value(diffs)),
                "mean": float(ci.estimate),
                "lower": float(ci.lower),
                "upper": float(ci.upper),
                "n_clusters": int(ci.n_clusters),
            }

    net_tokens = sum(signed_tokens.values()) - int(discovery_tokens)
    credited_tokens = (
        sum(
            min(0, delta) if not ordered_clusters[cid]["B"]["passed"] else delta
            for cid, delta in signed_tokens.items()
        )
        - int(discovery_tokens)
        if complete_blocks
        else -int(discovery_tokens)
    )
    net_usd = sum(signed_usd.values()) - float(discovery_usd)
    credited_usd = (
        sum(
            min(0.0, delta) if not ordered_clusters[cid]["B"]["passed"] else delta
            for cid, delta in signed_usd.items()
        )
        - float(discovery_usd)
        if complete_blocks
        else -float(discovery_usd)
    )

    savings = {
        "signed_tokens": signed_tokens,
        "net_tokens": net_tokens,
        "credited_tokens": credited_tokens,
        "signed_usd": signed_usd,
        "net_usd": net_usd,
        "credited_usd": credited_usd,
        "discovery_tokens": int(discovery_tokens),
        "discovery_usd": float(discovery_usd),
    }

    all_rows = [
        row for block in ordered_clusters.values() for row in block.values()
    ]
    recorded_spend = (
        float(spend_usd)
        if spend_usd is not None
        else sum(float(r.get("usd", 0.0)) for r in all_rows)
    )
    total_attempts = sum(int(r.get("attempts", 0)) for r in all_rows)
    total_repairs = sum(1 for r in all_rows if r.get("repair_used") is True)
    total_openrouter_calls = sum(
        int(r.get("llm_calls", int(r.get("attempts", 0)) + int(bool(r.get("repair_used")))))
        for r in all_rows
    )
    total_jev_calls = sum(int(r.get("jev_calls", 0)) for r in all_rows)
    total_blood_calls = sum(int(r.get("blood_calls", 0)) for r in all_rows)
    any_budget_exceeded = any(r.get("budget_exceeded") is True for r in all_rows)
    organ_receipts = {
        "openrouter_calls": total_openrouter_calls,
        "jev_calls": total_jev_calls,
        "blood_calls": total_blood_calls,
        "astra_judge_status": "not_configured",
        "total_usd": recorded_spend,
        "discovery_usd": float(discovery_usd),
        "total_jev_calls": total_jev_calls,
        "total_blood_calls": total_blood_calls,
        "total_repairs": total_repairs,
        "total_llm_attempts": total_attempts,
        "budget_exceeded": any_budget_exceeded,
        "canary_clean": all(r.get("canary_clean") is True for r in all_rows)
        if all_rows
        else True,
        "audited_attempts": total_attempts,
        "audited_arm_trials": len(all_rows),
        "spend_usd": recorded_spend,
    }

    if mode == "train":
        confirmatory_valid = False
        verdict = "TRAIN_EXPLORATORY_ONLY"
    elif mode == "holdout":
        expected_ids = set(final_holdout(holdout_seal).cluster_ids)
        confirmatory_valid = (
            complete_blocks
            and set(ordered_clusters) == expected_ids
            and not any_budget_exceeded
        )
        if not confirmatory_valid:
            verdict = "INCONCLUSIVE"
        elif credited_tokens <= 0 or any(c["upper"] < 0 for c in contrasts.values()):
            verdict = "FALSIFIED"
        elif all(
            c["e_value"] >= E_THRESHOLD and c["lower"] > 0
            for c in contrasts.values()
        ):
            verdict = "CONFIRMED"
        else:
            verdict = "INCONCLUSIVE"
    else:
        raise ValueError(f"invalid mode: {mode!r}")

    summary: dict[str, Any] = {
        "mode": mode,
        "holdout_seal_sha256": holdout_seal,
        "model": model,
        "confirmatory_valid": confirmatory_valid,
        "verdict": verdict,
        "arms": dict(ARMS),
        "per_arm": per_arm,
        "contrasts": contrasts,
        "per_pillar": per_pillar,
        "per_cluster": ordered_clusters,
        "savings": savings,
        "organ_receipts": organ_receipts,
    }

    if call_astra_judge is not None:
        judge_payload = {
            "mode": mode,
            "model": model,
            "confirmatory_valid": confirmatory_valid,
            "verdict": verdict,
            "per_arm": per_arm,
            "contrasts": contrasts,
            "per_pillar": per_pillar,
            "savings": savings,
            "organ_receipts": organ_receipts,
        }
        try:
            judge_out = call_astra_judge(judge_payload)
            if (
                isinstance(judge_out, dict)
                and isinstance(judge_out.get("status"), str)
                and judge_out["status"].strip()
            ):
                summary["astra_judge_status"] = judge_out["status"].strip()
            else:
                summary["astra_judge_status"] = "ok"
            summary["astra_judge_result"] = judge_out
        except BudgetExceededError:
            raise
        except Exception as exc:
            summary["astra_judge_status"] = f"error:{type(exc).__name__}"
            summary["astra_judge_result"] = None
    else:
        summary["astra_judge_status"] = "not_configured"
        summary["astra_judge_result"] = None

    summary["organ_receipts"]["astra_judge_status"] = summary["astra_judge_status"]
    return summary


def run_live_crucible(
    mode: str,
    clients: LiveArmClients,
    *,
    holdout_seal: str | None = None,
    model: str = DEFAULT_LLM_MODEL,
    max_usd: float | None = 0.80,
    best_of_n: int = DEFAULT_BEST_OF_N,
    budget_tokens: int = DEFAULT_BUDGET_TOKENS_PER_CLUSTER,
    discovery_tokens: int = DEFAULT_DISCOVERY_TOKENS,
    discovery_usd: float = DEFAULT_DISCOVERY_USD,
    concurrency: int | None = None,
    live_oss: bool = False,
) -> dict[str, Any]:
    """Run the live 5-arm matched-budget crucible on ``train`` or ``holdout``."""
    canonical_seal = holdout_seal_sha256()
    if mode == "train":
        view = train_view()
    elif mode == "holdout":
        if holdout_seal != canonical_seal:
            raise HoldoutLeakError("preflight seal mismatch")
        view = final_holdout(holdout_seal)
    else:
        raise ValueError(f"invalid mode: {mode!r}")

    cluster_ids = sorted(view.cluster_ids)
    total_clusters = len(cluster_ids)
    worker_count = max(
        1,
        int(concurrency if concurrency is not None else (os.cpu_count() or 4)),
    )
    spend_guard = SpendGuard(max_usd)
    backoff = AdaptiveBackoff(initial_concurrency=worker_count)

    def _run_cluster(cid: str, cluster_idx: int) -> tuple[str, dict[str, dict[str, Any]]]:
        spec = view.spec(cid)
        pillar = str(spec["pillar"])
        challenge, expected = _task(spec, live=live_oss)
        arm_rows: dict[str, dict[str, Any]] = {}
        for arm in ARMS:
            arm_rows[arm] = _run_arm_trial(
                arm=arm,
                cluster_id=cid,
                pillar=pillar,
                challenge=challenge,
                expected=expected,
                clients=clients,
                spend_guard=spend_guard,
                backoff=backoff,
                model=model,
                best_of_n=best_of_n,
                budget_tokens=budget_tokens,
                discovery_tokens=discovery_tokens,
                discovery_usd=discovery_usd,
                total_clusters=total_clusters,
                cluster_index=cluster_idx,
                live_oss=live_oss,
            )
        return cid, arm_rows

    per_cluster: dict[str, dict[str, dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = {
            executor.submit(_run_cluster, cid, idx): cid
            for idx, cid in enumerate(cluster_ids)
        }
        for future in as_completed(futures):
            cid, arm_rows = future.result()
            per_cluster[cid] = arm_rows

    return summarize_live_results(
        per_cluster,
        mode=mode,
        holdout_seal=canonical_seal,
        model=model,
        discovery_tokens=discovery_tokens,
        discovery_usd=discovery_usd,
        spend_usd=spend_guard.snapshot(),
        call_astra_judge=clients.call_astra_judge,
    )
