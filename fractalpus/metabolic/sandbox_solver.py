# wiring-exempt: reason=Staged Rev 71 OURO02 module wired by OURO01 metabolic CLI/init (#2897) expiry=2027-01-31
"""Isolated external-repo sandbox solver and battle-forged portal harvester.

Provides secret-scrubbed environment construction, strict sandbox path
validation, ``CONTRIBUTING.*`` inspection, local git-clone sandbox setup,
bounded test execution, honest visual verification receipts, and zero-secret
``smartscript.v2`` portal harvesting for downstream reuse.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess
import time
from typing import Any

try:
    from fractalpus.metabolic import ledger as _metabolic_ledger
except ImportError:
    _metabolic_ledger = None  # type: ignore[assignment]

try:
    from fractalpus.sovereign import squad_process as _squad_process
except ImportError:
    _squad_process = None  # type: ignore[assignment]

try:
    from fractalpus.sovereign import hyper_squad_runner as _hyper_squad_runner
except ImportError:
    _hyper_squad_runner = None  # type: ignore[assignment]

try:
    from fractalpus.cul import visual_pr_gate as _visual_pr_gate
except ImportError:
    _visual_pr_gate = None  # type: ignore[assignment]

try:
    from fractalpus import effective_work as _effective_work
except ImportError:
    _effective_work = None  # type: ignore[assignment]

_LEDGER_AVAILABLE = _metabolic_ledger is not None
_SQUAD_PROCESS_AVAILABLE = _squad_process is not None
_HYPER_SQUAD_RUNNER_AVAILABLE = _hyper_squad_runner is not None
_VISUAL_PR_GATE_AVAILABLE = _visual_pr_gate is not None
_EFFECTIVE_WORK_AVAILABLE = _effective_work is not None

DEFAULT_SANDBOX_ROOT = Path("D:/Fractalpus-bounties")
DECISION_EFFECT_PRODUCER = "metabolic.sandbox_solver"

_SCRUBBED_ENV_PATTERNS: tuple[str, ...] = (
    "*KEY*",
    "*TOKEN*",
    "*SECRET*",
    "*PASSWORD*",
    "*CREDENTIAL*",
    "AWS_*",
    "GH_*",
    "GITHUB_*",
    "OPENROUTER_*",
    "OPENAI_*",
    "ANTHROPIC_*",
    "JEV_*",
    "CLOUDFLARE_*",
    "NPM_TOKEN",
    "PYPI_*",
    "DATABASE_URL",
)

_CONTRIBUTING_CANDIDATES: tuple[str, ...] = (
    "CONTRIBUTING.md",
    "CONTRIBUTING.rst",
    "CONTRIBUTING.txt",
    ".github/CONTRIBUTING.md",
    "docs/CONTRIBUTING.md",
)

_TEST_REQUIREMENT_RE = re.compile(
    r"\b(?:"
    r"pytest|npm\s+test|yarn\s+test|pnpm\s+test|cargo\s+test|go\s+test|"
    r"mvn\s+test|gradle\s+test|make\s+test|unittest|unit\s+tests?|"
    r"integration\s+tests?|run\s+(?:the\s+)?tests|running\s+(?:the\s+)?tests|"
    r"test\s+suite|tests?\s+must\s+pass|passing\s+tests|all\s+tests\s+pass|"
    r"tox|jest|vitest|rspec"
    r")\b",
    re.IGNORECASE,
)

_DCO_CLA_RE = re.compile(
    r"\b(?:"
    r"signed-off-by|dco|developer\s+certificate\s+of\s+origin|"
    r"cla|contributor\s+license\s+agreement|sign-off|git\s+commit\s+-s"
    r")\b",
    re.IGNORECASE,
)

_SUMMARY_KEYWORD_RE = re.compile(
    r"\b(?:"
    r"test|pytest|npm|cargo|go\s+test|pull\s+request|pr\b|dco|cla|"
    r"signed-off-by|setup|install|lint|format|branch|commit"
    r")\b",
    re.IGNORECASE,
)

_LOCAL_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z]:[/\\]+Users[/\\]+[^/\\:\s\"'`<>|]+", re.IGNORECASE),
    re.compile(r"/Users/[^/\s\"'`<>|]+"),
    re.compile(r"/home/[^/\s\"'`<>|]+"),
)

_BEARER_TOKEN_RE = re.compile(
    r"(?i)\b(Bearer)\s+(?!\[REDACTED\])[A-Za-z0-9._\-+/=]+"
)

_INLINE_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)[A-Z0-9_]*)"
    r"(\s*=\s*)"
    r"(?!\[REDACTED\])"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)

_SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\b"),
    re.compile(r"\b(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{10,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"),
    re.compile(
        r"\bsk-(?:(?:or-v1|proj|ant|live|test)-[A-Za-z0-9_\-]+|"
        r"(?=[A-Za-z0-9_\-]*\d)[A-Za-z0-9_\-]{6,}|"
        r"[A-Za-z0-9_\-]{16,})\b"
    ),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{10,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{8,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


@dataclass(frozen=True)
class ContributingProfile:
    """Summary of a target repository's contributor guidelines."""

    found: bool
    path: str | None
    requires_tests: bool
    requires_dco_or_cla: bool
    summary_lines: tuple[str, ...]


@dataclass(frozen=True)
class SandboxTestResult:
    """Execution receipt for a command run inside a sandbox repository."""

    command: tuple[str, ...]
    exit_code: int
    passed: bool
    stdout: str
    stderr: str
    duration_s: float
    scrubbed_env_keys: tuple[str, ...]


@dataclass(frozen=True)
class VisualVerificationReceipt:
    """Honest receipt describing whether visual verification ran and passed."""

    available: bool
    passed: bool
    artifact_hash: str
    notes: str


@dataclass(frozen=True)
class SandboxWorkspace:
    """Prepared isolated sandbox clone and its DecisionEffectV1 record."""

    slug: str
    repo_dir: Path
    sandbox_root: Path
    contributing: ContributingProfile
    decision_effect: dict[str, Any]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _optional_module_flags() -> dict[str, bool]:
    return {
        "ledger": _LEDGER_AVAILABLE,
        "squad_process": _SQUAD_PROCESS_AVAILABLE,
        "hyper_squad_runner": _HYPER_SQUAD_RUNNER_AVAILABLE,
        "visual_pr_gate": _VISUAL_PR_GATE_AVAILABLE,
        "effective_work": _EFFECTIVE_WORK_AVAILABLE,
    }


def _validate_consumer_id(consumer_id: str) -> str:
    if not isinstance(consumer_id, str) or not consumer_id.strip():
        raise ValueError("consumer_id must be a non-empty string")
    cleaned = consumer_id.strip()
    if cleaned == DECISION_EFFECT_PRODUCER:
        raise ValueError(
            f"consumer_id must be distinct from producer_id {DECISION_EFFECT_PRODUCER!r}"
        )
    return cleaned


def _build_decision_effect(
    *,
    consumer_id: str,
    action: str,
    activation_mechanism: str,
    behavioral_delta: Mapping[str, Any],
    metrics: Mapping[str, Any],
    metadata: Mapping[str, Any],
    crashes: int = 0,
) -> dict[str, Any]:
    delta = dict(behavioral_delta)
    observed_work = bool(delta.get("changed")) and crashes == 0
    return {
        "schema": "DecisionEffectV1",
        "producer_id": DECISION_EFFECT_PRODUCER,
        "consumer_id": consumer_id,
        "timestamp_utc": _utc_now_iso(),
        "default_on": True,
        "activation_mode": "default_on",
        "activation_mechanism": activation_mechanism,
        "provenance": "live_execution",
        "crashes": crashes,
        "state": "EFFECTIVE" if observed_work else "INVOKED",
        "action": action,
        "behavioral_delta": delta,
        "metrics": dict(metrics),
        "metadata": dict(metadata),
    }


def _normalized_path(path: Path | str) -> Path:
    resolved = Path(path).resolve(strict=False)
    return Path(os.path.normcase(os.path.normpath(str(resolved))))


def _sanitize_text(text: str) -> str:
    sanitized = text
    for pattern in _LOCAL_PATH_PATTERNS:
        sanitized = pattern.sub("<USER_HOME>", sanitized)
    sanitized = _BEARER_TOKEN_RE.sub(r"\1 [REDACTED]", sanitized)
    sanitized = _INLINE_SECRET_ASSIGN_RE.sub(r"\1\2[REDACTED]", sanitized)
    for pattern in _SECRET_VALUE_PATTERNS:
        sanitized = pattern.sub("[REDACTED]", sanitized)
    return sanitized


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        return _sanitize_text(value)
    if isinstance(value, Path):
        return _sanitize_text(str(value))
    if isinstance(value, Mapping):
        return {
            _sanitize_text(str(key)): _sanitize_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return _sanitize_text(str(value))


def _find_unredacted_leak(value: Any, location: str = "root") -> str | None:
    if isinstance(value, str):
        for pattern in _LOCAL_PATH_PATTERNS:
            if pattern.search(value):
                return f"local user path detected at {location}"
        if _BEARER_TOKEN_RE.search(value):
            return f"bearer token detected at {location}"
        if _INLINE_SECRET_ASSIGN_RE.search(value):
            return f"inline secret assignment detected at {location}"
        for pattern in _SECRET_VALUE_PATTERNS:
            if pattern.search(value):
                return f"secret pattern detected at {location}"
        return None
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_leak = _find_unredacted_leak(str(key), f"{location}.<key>")
            if key_leak is not None:
                return key_leak
            item_leak = _find_unredacted_leak(item, f"{location}.{key}")
            if item_leak is not None:
                return item_leak
        return None
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            item_leak = _find_unredacted_leak(item, f"{location}[{idx}]")
            if item_leak is not None:
                return item_leak
        return None
    return None


def _coerce_text(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def _is_secret_env_key(key: str) -> bool:
    upper_key = key.upper()
    return any(
        fnmatch.fnmatchcase(upper_key, pattern)
        for pattern in _SCRUBBED_ENV_PATTERNS
    )


def build_scrubbed_env(
    base_env: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Return a copy of ``base_env`` (or ``os.environ``) without secret keys."""
    source: Mapping[str, str] = os.environ if base_env is None else base_env
    clean_env: dict[str, str] = {}
    removed_keys: list[str] = []
    for key, value in source.items():
        if _is_secret_env_key(key):
            removed_keys.append(key)
        else:
            clean_env[key] = value
    return clean_env, tuple(sorted(removed_keys))


def validate_sandbox_path(
    slug: str,
    sandbox_root: Path | str = DEFAULT_SANDBOX_ROOT,
    *,
    forbidden_roots: Sequence[Path | str] = (),
) -> Path:
    """Validate that ``slug`` resolves strictly inside ``sandbox_root``.

    Rejects empty/whitespace slugs, null bytes, absolute or drive-prefixed
    paths, traversal components, paths escaping ``sandbox_root``, and paths
    equal to or inside any entry in ``forbidden_roots``.
    """
    if not isinstance(slug, str) or not slug.strip():
        raise ValueError("Sandbox slug must be a non-empty string")
    if "\x00" in slug:
        raise ValueError("Sandbox slug must not contain null bytes")
    root_str = str(sandbox_root)
    if "\x00" in root_str:
        raise ValueError("sandbox_root must not contain null bytes")

    win_slug = PureWindowsPath(slug)
    posix_slug = PurePosixPath(slug)
    if (
        slug.startswith(("/", "\\"))
        or win_slug.drive
        or win_slug.root
        or win_slug.is_absolute()
        or posix_slug.is_absolute()
        or Path(slug).is_absolute()
    ):
        raise ValueError(f"Sandbox slug must be relative, got {slug!r}")

    normalized_parts = slug.replace("\\", "/").split("/")
    if any(part in ("..", ".") for part in normalized_parts):
        raise ValueError(f"Sandbox slug must not contain traversal segments: {slug!r}")

    root_resolved = Path(sandbox_root).resolve(strict=False)
    target_resolved = (root_resolved / Path(*[p for p in normalized_parts if p])).resolve(
        strict=False
    )

    root_norm = _normalized_path(root_resolved)
    target_norm = _normalized_path(target_resolved)
    if target_norm == root_norm or not target_norm.is_relative_to(root_norm):
        raise ValueError(
            f"Sandbox slug {slug!r} escapes sandbox root"
        )

    for forbidden in forbidden_roots:
        forb_str = str(forbidden)
        if "\x00" in forb_str:
            raise ValueError("forbidden_roots entries must not contain null bytes")
        forb_norm = _normalized_path(forbidden)
        if target_norm.is_relative_to(forb_norm):
            raise ValueError(
                f"Sandbox slug {slug!r} targets a forbidden root"
            )

    return target_resolved


def _locate_contributing_file(repo_path: Path) -> tuple[Path, str] | None:
    if not repo_path.exists() or not repo_path.is_dir():
        return None
    for rel in _CONTRIBUTING_CANDIDATES:
        candidate = repo_path / rel
        if candidate.is_file():
            return candidate, rel

    # Case-insensitive fallback for case-sensitive filesystems.
    target_names = {
        "contributing.md",
        "contributing.rst",
        "contributing.txt",
    }
    search_dirs: tuple[tuple[Path, str], ...] = (
        (repo_path, ""),
        (repo_path / ".github", ".github/"),
        (repo_path / "docs", "docs/"),
    )
    for directory, prefix in search_dirs:
        if not directory.is_dir():
            continue
        for entry in sorted(directory.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_file() and entry.name.lower() in target_names:
                return entry, f"{prefix}{entry.name}"
    return None


def inspect_contributing_guidelines(repo_dir: Path | str) -> ContributingProfile:
    """Inspect a repository directory for ``CONTRIBUTING.*`` requirements."""
    repo_path = Path(repo_dir)
    located = _locate_contributing_file(repo_path)
    if located is None:
        return ContributingProfile(
            found=False,
            path=None,
            requires_tests=False,
            requires_dco_or_cla=False,
            summary_lines=(),
        )

    file_path, rel_path = located
    text = file_path.read_text(encoding="utf-8", errors="replace")
    requires_tests = bool(_TEST_REQUIREMENT_RE.search(text))
    requires_dco_or_cla = bool(_DCO_CLA_RE.search(text))

    non_empty_lines = [line.strip() for line in text.splitlines() if line.strip()]
    matched_lines = [
        line
        for line in non_empty_lines
        if line.startswith(("#", "-", "*", "+"))
        or bool(_SUMMARY_KEYWORD_RE.search(line))
    ]
    summary_source = matched_lines if matched_lines else non_empty_lines
    summary_lines = tuple(_sanitize_text(line) for line in summary_source)

    return ContributingProfile(
        found=True,
        path=rel_path,
        requires_tests=requires_tests,
        requires_dco_or_cla=requires_dco_or_cla,
        summary_lines=summary_lines,
    )


def prepare_sandbox(
    source_repo: str | Path,
    slug: str,
    *,
    sandbox_root: Path | str = DEFAULT_SANDBOX_ROOT,
    forbidden_roots: Sequence[Path | str] = (),
    consumer_id: str = "metabolic.triple_lock_gate",
) -> SandboxWorkspace:
    """Clone ``source_repo`` into an isolated sandbox directory and inspect it."""
    validated_consumer = _validate_consumer_id(consumer_id)
    source_str = str(source_repo)
    if not source_str.strip() or "\x00" in source_str:
        raise ValueError("source_repo must be a non-empty path or repository URL")

    root_resolved = Path(sandbox_root).resolve(strict=False)
    target_dir = validate_sandbox_path(
        slug,
        root_resolved,
        forbidden_roots=forbidden_roots,
    )

    root_resolved.mkdir(parents=True, exist_ok=True)
    if target_dir.exists():
        raise RuntimeError(f"Sandbox target already exists for slug {slug!r}")
    target_dir.parent.mkdir(parents=True, exist_ok=True)

    clean_env, removed_keys = build_scrubbed_env()
    try:
        subprocess.run(
            ["git", "clone", source_str, str(target_dir)],
            env=clean_env,
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        stderr = _sanitize_text(_coerce_text(exc.stderr)).strip()
        stdout = _sanitize_text(_coerce_text(exc.stdout)).strip()
        detail = stderr or stdout or f"exit code {exc.returncode}"
        raise RuntimeError(
            f"git clone failed for sandbox slug {slug!r}: {detail}"
        ) from exc
    except OSError as exc:
        raise RuntimeError(
            f"Failed to invoke git clone for sandbox slug {slug!r}: {_sanitize_text(str(exc))}"
        ) from exc

    contributing = inspect_contributing_guidelines(target_dir)
    repo_cloned = target_dir.is_dir()
    decision_effect = _build_decision_effect(
        consumer_id=validated_consumer,
        action="prepare_sandbox",
        activation_mechanism="metabolic.sandbox_solver.prepare_sandbox",
        behavioral_delta={
            "contributing_found": contributing.found,
            "repo_cloned": repo_cloned,
            "steps_harvested": 0,
            "changed": repo_cloned,
        },
        metrics={
            "contributing_found": contributing.found,
            "requires_tests": contributing.requires_tests,
            "requires_dco_or_cla": contributing.requires_dco_or_cla,
            "scrubbed_env_count": len(removed_keys),
        },
        metadata={
            "slug": _sanitize_text(slug),
            "contributing_path": contributing.path,
            "optional_modules": _optional_module_flags(),
        },
    )
    return SandboxWorkspace(
        slug=slug,
        repo_dir=target_dir,
        sandbox_root=root_resolved,
        contributing=contributing,
        decision_effect=decision_effect,
    )


def run_sandbox_tests(
    repo_dir: Path | str,
    command: Sequence[str],
    *,
    timeout_s: float = 120.0,
    base_env: Mapping[str, str] | None = None,
) -> SandboxTestResult:
    """Execute ``command`` in ``repo_dir`` using a secret-scrubbed environment."""
    if isinstance(command, (str, bytes)):
        raise ValueError("command must be a sequence of argument strings, not a bare string")
    cmd_tuple = tuple(str(part) for part in command)
    if not cmd_tuple or not cmd_tuple[0].strip():
        raise ValueError("command must be a non-empty sequence")

    if isinstance(timeout_s, bool) or not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("timeout_s must be a positive finite number")

    repo_path = Path(repo_dir)
    if not repo_path.exists():
        raise FileNotFoundError(f"Sandbox repo directory does not exist: {_sanitize_text(str(repo_path))}")
    if not repo_path.is_dir():
        raise NotADirectoryError(
            f"Sandbox repo path is not a directory: {_sanitize_text(str(repo_path))}"
        )

    clean_env, removed_keys = build_scrubbed_env(base_env)
    started = time.monotonic()
    try:
        completed = subprocess.run(
            list(cmd_tuple),
            cwd=repo_path,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        duration_s = time.monotonic() - started
        stdout = _coerce_text(exc.stdout)
        stderr = _coerce_text(exc.stderr)
        timeout_note = f"Command timed out after {timeout_s}s"
        combined_stderr = f"{stderr}\n{timeout_note}".strip() if stderr else timeout_note
        return SandboxTestResult(
            command=cmd_tuple,
            exit_code=124,
            passed=False,
            stdout=stdout,
            stderr=combined_stderr,
            duration_s=duration_s,
            scrubbed_env_keys=removed_keys,
        )

    duration_s = time.monotonic() - started
    return SandboxTestResult(
        command=cmd_tuple,
        exit_code=completed.returncode,
        passed=completed.returncode == 0,
        stdout=completed.stdout or "",
        stderr=completed.stderr or "",
        duration_s=duration_s,
        scrubbed_env_keys=removed_keys,
    )


def collect_visual_verification_receipt(
    repo_dir: Path | str,
    *,
    visual_runner: Callable[[Path], Mapping[str, Any]] | None = None,
) -> VisualVerificationReceipt:
    """Collect an honest visual verification receipt for ``repo_dir``.

    When ``visual_runner`` is omitted, ``passed`` is always ``False`` so module
    availability is never conflated with an executed visual verification pass.
    """
    repo_path = Path(repo_dir)
    if visual_runner is None:
        if _VISUAL_PR_GATE_AVAILABLE:
            return VisualVerificationReceipt(
                available=True,
                passed=False,
                artifact_hash="",
                notes=(
                    "visual_pr_gate module available, but no visual_runner was invoked; "
                    "visual verification was not executed."
                ),
            )
        return VisualVerificationReceipt(
            available=False,
            passed=False,
            artifact_hash="",
            notes=(
                "visual_pr_gate module unavailable and no visual_runner provided; "
                "visual verification was not executed."
            ),
        )

    raw_result = visual_runner(repo_path)
    available = bool(raw_result.get("available", True))
    passed = bool(raw_result.get("passed", False)) if available else False
    notes = _sanitize_text(str(raw_result.get("notes", "")))

    raw_hash = raw_result.get("artifact_hash")
    if isinstance(raw_hash, str) and raw_hash.strip():
        candidate_hash = _sanitize_text(raw_hash.strip())
        artifact_hash = (
            candidate_hash.lower()
            if _SHA256_HEX_RE.match(candidate_hash)
            else candidate_hash
        )
    elif available:
        canonical = json.dumps(
            {
                "available": available,
                "passed": passed,
                "notes": notes,
                "result": _sanitize_value(dict(raw_result)),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        artifact_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    else:
        artifact_hash = ""

    return VisualVerificationReceipt(
        available=available,
        passed=passed,
        artifact_hash=artifact_hash,
        notes=notes,
    )


def harvest_battle_forged_portal(
    *,
    portal_name: str,
    target_repo: str,
    workflow_steps: Sequence[Mapping[str, Any]],
    outcome_status: str = "COMPLETED",
    tags: Sequence[str] = (),
    consumer_id: str = "auto_composer.genius_capsule",
) -> dict[str, Any]:
    """Harvest a workflow into a zero-secret ``smartscript.v2`` Portal spec."""
    if not isinstance(portal_name, str) or not portal_name.strip():
        raise ValueError("portal_name must be a non-empty string")
    if not isinstance(target_repo, str) or not target_repo.strip():
        raise ValueError("target_repo must be a non-empty string")
    if not isinstance(outcome_status, str) or not outcome_status.strip():
        raise ValueError("outcome_status must be a non-empty string")
    validated_consumer = _validate_consumer_id(consumer_id)

    sanitized_portal_name = _sanitize_text(portal_name.strip())
    sanitized_target_repo = _sanitize_text(target_repo.strip())
    sanitized_outcome_status = _sanitize_text(outcome_status.strip())
    sanitized_tags = [_sanitize_text(str(tag)) for tag in tags]
    sanitized_steps: list[dict[str, Any]] = []
    for step in workflow_steps:
        if not isinstance(step, Mapping):
            raise TypeError("Each entry in workflow_steps must be a mapping")
        sanitized_steps.append(_sanitize_value(step))

    canonical_payload = json.dumps(
        {
            "portal_name": sanitized_portal_name,
            "target_repo": sanitized_target_repo,
            "reusable_steps": sanitized_steps,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()
    portal_id = f"portal-{digest[:16]}"

    portal_spec: dict[str, Any] = {
        "schema": "smartscript.v2",
        "portal_id": portal_id,
        "portal_name": sanitized_portal_name,
        "target_repo": sanitized_target_repo,
        "outcome_status": sanitized_outcome_status,
        "tags": sanitized_tags,
        "reusable_steps": sanitized_steps,
        "zero_secret_verified": True,
        "genius_capsule_ready": True,
    }

    leak = _find_unredacted_leak(portal_spec, location="portal")
    if leak is not None:
        raise ValueError(f"Zero-secret verification failed: {leak}")

    steps_harvested = len(sanitized_steps)
    portal_spec["decision_effect"] = _build_decision_effect(
        consumer_id=validated_consumer,
        action="harvest_battle_forged_portal",
        activation_mechanism="metabolic.sandbox_solver.harvest_battle_forged_portal",
        behavioral_delta={
            "contributing_found": False,
            "repo_cloned": False,
            "steps_harvested": steps_harvested,
            "changed": steps_harvested > 0,
        },
        metrics={
            "step_count": steps_harvested,
            "tag_count": len(sanitized_tags),
            "zero_secret_verified": True,
        },
        metadata={
            "portal_id": portal_id,
            "target_repo": sanitized_target_repo,
            "outcome_status": sanitized_outcome_status,
            "optional_modules": _optional_module_flags(),
        },
    )
    return portal_spec


__all__ = [
    "ContributingProfile",
    "DECISION_EFFECT_PRODUCER",
    "DEFAULT_SANDBOX_ROOT",
    "SandboxTestResult",
    "SandboxWorkspace",
    "VisualVerificationReceipt",
    "build_scrubbed_env",
    "collect_visual_verification_receipt",
    "harvest_battle_forged_portal",
    "inspect_contributing_guidelines",
    "prepare_sandbox",
    "run_sandbox_tests",
    "validate_sandbox_path",
]
