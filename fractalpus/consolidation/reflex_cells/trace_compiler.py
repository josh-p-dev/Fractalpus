"""O(N) streaming trace-to-SmartScript compiler cells for the reflex harvester."""

from __future__ import annotations

import json
import pprint
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.consolidation.reflex_cells.constants import (
    _BUILTIN_FLEET_SKILL_IDS,
    _CANONICAL_WORKFLOWS,
    _FORBIDDEN_AST_CALLS,
    _FORBIDDEN_AST_IMPORTS,
    _FORBIDDEN_STEP_PATTERNS,
    _MAX_MOTIF_LEN,
    _MIN_MOTIF_LEN,
    _SESSION_GAP_SECONDS,
    _SHADOW_TIMEOUT_S,
    _TRIVIAL_NOOP_COMMANDS,
    _UNHEALTHY_SCRIPT_STATES,
    PROVENANCE_DRY_RUN_PREVIEW,
    PROVENANCE_LIVE,
    PROVENANCE_SHADOW_DRY_RUN,
    SCHEMA_VERSION,
)
from fractalpus.consolidation.reflex_cells.io_utils import (
    _atomic_write_json,
    _atomic_write_text_lf,
)
from fractalpus.consolidation.reflex_cells.models import (
    CompiledSmartScriptCandidate,
    TraceCompilerReport,
)
from fractalpus.smartscripts._primitives import InputParamSpec, SkillCondition
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    validate_step_safety,
)
from fractalpus.smartscripts.runtime import update_capability_index
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    check_step_safety_text as _sh_check_step_safety_text,
)
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    is_safe_cached_label as _sh_is_safe_cached_label,
)
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    match_canonical_workflows as _sh_match_canonical_workflows,
)
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    match_single_session_skeletons as _sh_match_single_session_skeletons,
)
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    match_spec_by_motifs as _sh_match_spec_by_motifs,
)
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    match_spec_by_skeletons as _sh_match_spec_by_skeletons,
)
from fractalpus.strangler_cells.reflex_and_autophagy_helpers import (
    validate_script_ast_safety as _sh_validate_script_ast_safety,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    fast_parse_ts_seconds as _fast_parse_ts_seconds,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    format_utc as _format_utc,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    normalize_lf as _normalize_lf,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    sha256_text as _sha256_text,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    slugify as _slugify,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    utc_now as _utc_now,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_NOISY_REFLEX_ID_PREFIXES: tuple[str, ...] = (
    "reflex-gh-run-view-",
    "reflex-gh-run-watch-",
    "reflex-gh-issue-view-",
    "reflex-gh-pr-view-",
    "reflex-python-b-",
    "reflex-python-c-",
    "reflex-git-status-",
    "reflex-select-string-",
    "reflex-set-location-",
    "reflex-write-host-",
    "reflex-rg-",
)

_NOISY_REFLEX_STEP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "shell_redirect_fragment",
        re.compile(r"<\s*n\s*>\s*>&\s*<\s*n\s*>|\b[0-9]>&[0-9]\b|>&\s*<\s*n\s*>", re.IGNORECASE),
    ),
    (
        "bare_python_oneshot",
        re.compile(
            r"\bpython(?:[0-9.]*)?(?:\.exe)?\s+(?:-[A-Za-z]+\s+)*(?:-c\b|-\s*$)",
            re.IGNORECASE,
        ),
    ),
    (
        "readonly_gh_view",
        re.compile(
            r"\bgh\s+(?:run\s+(?:view|watch|list)|issue\s+(?:view|list)|pr\s+(?:view|list|checks|diff))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "noisy_reflex_id",
        re.compile(
            r"\breflex-(?:gh-run-view|gh-run-watch|gh-issue-view|gh-pr-view|"
            r"python-b|python-c|git-status|select-string|set-location|write-host|rg)-",
            re.IGNORECASE,
        ),
    ),
)

_STANDALONE_GIT_STATUS_RE = re.compile(r"^git\s+status(?:\s+--?[a-zA-Z0-9-]+)*$", re.IGNORECASE)


def is_noisy_reflex_step(text: str) -> str:
    """Return rejection reason if a step/identifier is a noisy 1-liner fragment, else empty."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return "empty_step"
    low = cleaned.lower()
    for prefix in _NOISY_REFLEX_ID_PREFIXES:
        if low.startswith(prefix):
            return f"noisy_reflex_id:{prefix.rstrip('-')}"
    for reason, pat in _NOISY_REFLEX_STEP_PATTERNS:
        if pat.search(cleaned):
            return reason
    return ""


def check_reflex_draft_candidate(
    draft: Mapping[str, Any],
    *,
    min_steps: int = 2,
    min_recurrence: int = 2,
    facade: Any = None,
) -> str:
    """Return rejection reason if a reflex draft is noisy/non-recurring, else empty string.

    Requires genuine multi-step recurring workflows with distinct, safe, non-noisy
    steps before permitting graduation to active SmartScripts.
    """
    if not isinstance(draft, Mapping):
        return "invalid_draft_payload"
    portal_id = str(draft.get("portal_id") or draft.get("skill_id") or "").strip()
    if not portal_id:
        return "missing_draft_id"
    id_noise = is_noisy_reflex_step(portal_id)
    if id_noise:
        return id_noise

    raw_steps = draft.get("steps")
    if not isinstance(raw_steps, list) or len(raw_steps) < max(2, int(min_steps)):
        return "insufficient_steps:requires_multi_step"

    raw_recurrence = draft.get("recurrence_count")
    if raw_recurrence is not None and not isinstance(raw_recurrence, bool):
        try:
            if int(raw_recurrence) < max(1, int(min_recurrence)):
                return "insufficient_recurrence"
        except (TypeError, ValueError):
            return "invalid_recurrence_count"

    distinct_actions: set[str] = set()
    non_git_status_count = 0
    for raw_step in raw_steps:
        if isinstance(raw_step, str):
            action = raw_step.strip()
        elif isinstance(raw_step, Mapping):
            action = str(
                raw_step.get("action")
                or raw_step.get("command")
                or raw_step.get("cmd")
                or ""
            ).strip()
        else:
            return "invalid_step_entry"
        if not action:
            return "empty_step"
        safety_reason = _check_step_safety_text(action, facade=facade)
        if safety_reason:
            return safety_reason
        noise_reason = is_noisy_reflex_step(action)
        if noise_reason:
            return noise_reason
        if not _STANDALONE_GIT_STATUS_RE.match(action):
            non_git_status_count += 1
        distinct_actions.add(action.lower())

    if non_git_status_count == 0:
        return "noisy_readonly_git_status"
    if len(distinct_actions) < 2:
        return "insufficient_distinct_steps"
    return ""


def _sym(facade: Any, name: str, fallback: Any) -> Any:
    return getattr(facade, name, fallback) if facade is not None else fallback


def _check_step_safety_text(token: str, *, facade: Any = None) -> str:
    """Return rejection reason if a step token violates safety rules, else empty string."""
    trivial = _sym(facade, "_TRIVIAL_NOOP_COMMANDS", _TRIVIAL_NOOP_COMMANDS)
    forbidden = _sym(facade, "_FORBIDDEN_STEP_PATTERNS", _FORBIDDEN_STEP_PATTERNS)
    return _sh_check_step_safety_text(
        token,
        trivial_noop_commands=trivial,
        forbidden_step_patterns=forbidden,
    )


def _stream_trace_sessions(
    traces_path: Path,
    *,
    facade: Any = None,
) -> tuple[list[list[str]], list[list[str]], int, int, float, dict[str, set[str]]]:
    """Stream cognitive_traces.jsonl in O(N) into deduplicated session token and skeleton lists."""
    t0 = time.perf_counter()
    if not traces_path.is_file():
        return [], [], 0, 0, 0.0, {}

    fast_parse_ts = _sym(facade, "_fast_parse_ts_seconds", _fast_parse_ts_seconds)
    session_gap = _sym(facade, "_SESSION_GAP_SECONDS", _SESSION_GAP_SECONDS)

    loads = json.loads
    day_cache: dict[str, int] = {}
    token_skeletons: dict[str, set[str]] = {}

    explicit_sessions: dict[str, list[str]] = defaultdict(list)
    explicit_session_skels: dict[str, list[str]] = defaultdict(list)
    explicit_last_pre: dict[str, str] = {}
    implicit_sessions: list[list[str]] = []
    implicit_session_skels: list[list[str]] = []
    current_implicit: list[str] = []
    current_implicit_skels: list[str] = []
    current_implicit_ts = -1
    current_implicit_last_pre = ""

    lines_scanned = 0
    corrupt_skipped = 0

    with traces_path.open("rb") as fh:
        for raw_line in fh:
            if not raw_line or raw_line.isspace():
                continue
            lines_scanned += 1
            try:
                rec = loads(raw_line)
            except (ValueError, UnicodeDecodeError):
                corrupt_skipped += 1
                continue
            if type(rec) is not dict:
                corrupt_skipped += 1
                continue

            sig = rec.get("signature")
            token = sig if sig else rec.get("tool_name")
            if not token:
                continue
            if type(token) is not str:
                token = str(token)
            token = token.strip().lower()
            if not token:
                continue

            skel_text = ""
            skel = rec.get("command_skeleton")
            if skel and type(skel) is str:
                skel_text = skel
            else:
                argv = rec.get("argv_template")
                if argv and type(argv) is list:
                    skel_text = " ".join(str(x) for x in argv[:12])

            sset = token_skeletons.get(token)
            if sset is None:
                sset = set()
                token_skeletons[token] = sset
            if skel_text and len(sset) < 64:
                sset.add(skel_text)

            skel_label = skel_text.strip().lower() if skel_text else ""

            ev_type = rec.get("event_type")
            sid = rec.get("session_id") or rec.get("conversation_id")
            if sid:
                if ev_type == "PreToolUse":
                    explicit_last_pre[sid] = token
                    explicit_sessions[sid].append(token)
                    explicit_session_skels[sid].append(skel_label)
                elif ev_type == "PostToolUse":
                    if explicit_last_pre.get(sid) == token:
                        explicit_last_pre[sid] = ""
                        if skel_label and explicit_session_skels[sid] and not explicit_session_skels[sid][-1]:
                            explicit_session_skels[sid][-1] = skel_label
                        continue
                    explicit_sessions[sid].append(token)
                    explicit_session_skels[sid].append(skel_label)
                else:
                    explicit_sessions[sid].append(token)
                    explicit_session_skels[sid].append(skel_label)
            else:
                ts_sec = fast_parse_ts(rec.get("ts_utc") or "", day_cache)
                if current_implicit and current_implicit_ts >= 0 and ts_sec >= 0:
                    gap = ts_sec - current_implicit_ts
                    if gap > session_gap or gap < -session_gap:
                        implicit_sessions.append(current_implicit)
                        implicit_session_skels.append(current_implicit_skels)
                        current_implicit = []
                        current_implicit_skels = []
                        current_implicit_last_pre = ""
                if ts_sec >= 0:
                    current_implicit_ts = ts_sec
                if ev_type == "PreToolUse":
                    current_implicit_last_pre = token
                    current_implicit.append(token)
                    current_implicit_skels.append(skel_label)
                elif ev_type == "PostToolUse":
                    if current_implicit_last_pre == token:
                        current_implicit_last_pre = ""
                        if skel_label and current_implicit_skels and not current_implicit_skels[-1]:
                            current_implicit_skels[-1] = skel_label
                        continue
                    current_implicit.append(token)
                    current_implicit_skels.append(skel_label)
                else:
                    current_implicit.append(token)
                    current_implicit_skels.append(skel_label)

    if current_implicit:
        implicit_sessions.append(current_implicit)
        implicit_session_skels.append(current_implicit_skels)

    sessions = list(explicit_sessions.values()) + implicit_sessions
    session_skels = list(explicit_session_skels.values()) + implicit_session_skels
    scan_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return sessions, session_skels, lines_scanned, corrupt_skipped, scan_ms, token_skeletons


def _validate_script_ast_safety(source: str, *, facade: Any = None) -> tuple[bool, str]:
    forbidden_imports = _sym(facade, "_FORBIDDEN_AST_IMPORTS", _FORBIDDEN_AST_IMPORTS)
    forbidden_calls = _sym(facade, "_FORBIDDEN_AST_CALLS", _FORBIDDEN_AST_CALLS)
    return _sh_validate_script_ast_safety(
        source,
        forbidden_ast_imports=forbidden_imports,
        forbidden_ast_calls=forbidden_calls,
    )


def _generate_candidate_script(
    manifest: SmartScriptManifest,
    motif: Sequence[str],
    *,
    facade: Any = None,
) -> str:
    """Emit a pure-stdlib, deterministic, LF-normalized SmartScript Python module."""
    normalize_lf = _sym(facade, "_normalize_lf", _normalize_lf)
    manifest_meta = {
        "skill_id": manifest.skill_id,
        "workflow_name": manifest.workflow_name,
        "version": int(manifest.version),
        "schema_version": manifest.schema_version,
        "manifest_schema_version": manifest.manifest_schema_version,
        "compiler_abi": manifest.compiler_abi,
        "provenance": manifest.provenance,
        "verified_run_count": int(manifest.verified_run_count),
        "motif": list(motif),
    }
    input_schema = [s.to_dict() for s in manifest.input_schema]
    preconditions = [c.to_dict() for c in manifest.preconditions]
    steps = [s.to_dict() for s in manifest.steps]
    postconditions = [c.to_dict() for c in manifest.postconditions]

    lines = [
        f'"""Auto-generated SmartScript for workflow {manifest.workflow_name!r} (v{manifest.version}).',
        "",
        "Compiled by fractalpus.consolidation.reflex_harvester.",
        "Pure Python 3.10+ stdlib; deterministic dry-run; zero dynamic code evaluation.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "import argparse",
        "import json",
        "import sys",
        "from typing import Any",
        "",
        f"SKILL_ID: str = {manifest.skill_id!r}",
        f"VERSION: int = {int(manifest.version)}",
        f"MANIFEST_META: dict[str, Any] = {pprint.pformat(manifest_meta, sort_dicts=True)}",
        f"INPUT_SCHEMA: list[dict[str, Any]] = {pprint.pformat(input_schema, sort_dicts=True)}",
        f"PRECONDITIONS: list[dict[str, Any]] = {pprint.pformat(preconditions, sort_dicts=True)}",
        f"STEPS: list[dict[str, Any]] = {pprint.pformat(steps, sort_dicts=True)}",
        f"POSTCONDITIONS: list[dict[str, Any]] = {pprint.pformat(postconditions, sort_dicts=True)}",
        "",
        "",
        "def run(inputs: dict[str, Any], *, runtime: Any = None) -> dict[str, Any]:",
        '    """Execute via SmartScriptRuntime or return a deterministic dry-run plan."""',
        "    if runtime is not None:",
        "        receipt = runtime.run(SKILL_ID, inputs, version=VERSION)",
        "        return receipt.to_dict()",
        '    dry_run = bool(inputs.get("dry_run", True))',
        '    repo_root = str(inputs.get("repo_root", "."))',
        "    executed_steps = [",
        "        {",
        '            "step_index": int(step["step_index"]),',
        '            "action": str(step["action"]),',
        '            "step_kind": str(step["step_kind"]),',
        '            "mode": "dry_run" if dry_run else "planned",',
        "        }",
        "        for step in STEPS",
        "    ]",
        "    return {",
        '        "skill_id": SKILL_ID,',
        '        "version": VERSION,',
        '        "status": "ok",',
        '        "dry_run": dry_run,',
        '        "repo_root": repo_root,',
        '        "step_count": len(executed_steps),',
        '        "steps": executed_steps,',
        "    }",
        "",
        "",
        "def _main(argv: list[str] | None = None) -> int:",
        "    parser = argparse.ArgumentParser(prog=SKILL_ID)",
        '    parser.add_argument("--dry-run", action="store_true", default=True)',
        '    parser.add_argument("--json", action="store_true", default=False)',
        '    parser.add_argument("--repo-root", default=".")',
        "    args = parser.parse_args(argv)",
        '    result = run({"dry_run": bool(args.dry_run), "repo_root": args.repo_root})',
        "    if args.json:",
        "        sys.stdout.write(json.dumps(result, sort_keys=True) + '\\n')",
        "    else:",
        "        sys.stdout.write(f\"{result['skill_id']} v{result['version']}: {result['status']}\\n\")",
        "    return 0",
        "",
        "",
        'if __name__ == "__main__":',
        "    raise SystemExit(_main())",
        "",
    ]
    return normalize_lf("\n".join(lines))


def _verify_candidate_static_safety(
    script_source: str,
    manifest: SmartScriptManifest,
    *,
    allowed_provenances: frozenset[str] | set[str] | tuple[str, ...] = (
        PROVENANCE_LIVE,
        PROVENANCE_SHADOW_DRY_RUN,
        PROVENANCE_DRY_RUN_PREVIEW,
    ),
    facade: Any = None,
) -> tuple[bool, str]:
    """Run pure in-memory static safety, AST, LF, and SHA-256 self-consistency checks."""
    normalize_lf = _sym(facade, "_normalize_lf", _normalize_lf)
    validate_step = _sym(facade, "validate_step_safety", validate_step_safety)
    validate_ast = _sym(facade, "_validate_script_ast_safety", _validate_script_ast_safety)
    sha256_text = _sym(facade, "_sha256_text", _sha256_text)

    if "\r" in script_source:
        return False, "non_lf_line_endings"
    normalized_source = normalize_lf(script_source)
    if manifest.provenance not in allowed_provenances:
        return False, f"invalid_provenance:{manifest.provenance}"
    if len(manifest.steps) < 2:
        return False, "insufficient_steps"
    if not manifest.preconditions or not manifest.postconditions:
        return False, "missing_pre_or_postconditions"
    for step in manifest.steps:
        ok, reason = validate_step(step)
        if not ok:
            return False, f"unsafe_step:{reason}"
    ast_ok, ast_reason = validate_ast(normalized_source)
    if not ast_ok:
        return False, ast_reason
    actual_script_sha = sha256_text(normalized_source)
    if not manifest.script_sha256 or manifest.script_sha256 != actual_script_sha:
        return False, "integrity_failed:script_sha256_mismatch"
    expected_manifest_sha = manifest.compute_sha256()
    if not manifest.manifest_sha256 or manifest.manifest_sha256 != expected_manifest_sha:
        return False, "integrity_failed:manifest_sha256_mismatch"
    return True, "ok"


def _verify_candidate_shadow_parity(
    script_source: str,
    manifest: SmartScriptManifest,
    *,
    facade: Any = None,
) -> tuple[bool, str]:
    """Run static safety, temp-dir integrity, and 2x consecutive dry-run parity checks."""
    normalize_lf = _sym(facade, "_normalize_lf", _normalize_lf)
    verify_static = _sym(facade, "_verify_candidate_static_safety", _verify_candidate_static_safety)
    sp = _sym(facade, "subprocess", subprocess)
    silent_kwargs = _sym(facade, "windows_silent_subprocess_kwargs", windows_silent_subprocess_kwargs)
    shadow_timeout = _sym(facade, "_SHADOW_TIMEOUT_S", _SHADOW_TIMEOUT_S)
    prov_live = _sym(facade, "PROVENANCE_LIVE", PROVENANCE_LIVE)
    prov_shadow = _sym(facade, "PROVENANCE_SHADOW_DRY_RUN", PROVENANCE_SHADOW_DRY_RUN)

    normalized_source = normalize_lf(script_source)
    static_ok, static_reason = verify_static(
        normalized_source,
        manifest,
        allowed_provenances=(prov_live, prov_shadow),
    )
    if not static_ok:
        return False, static_reason

    with tempfile.TemporaryDirectory(prefix="fractalpus-shadow-") as tmp:
        tmp_dir = Path(tmp)
        script_path = tmp_dir / (manifest.script_filename or "v1_script.py")
        manifest_path = tmp_dir / f"v{manifest.version}.manifest.json"
        script_path.write_bytes(normalized_source.encode("utf-8"))
        manifest_path.write_bytes(
            (json.dumps(manifest.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
        )
        integrity_ok, integrity_reason = manifest.verify_integrity(script_path)
        if not integrity_ok:
            return False, f"integrity_failed:{integrity_reason}"

        cmd = [sys.executable, "-B", str(script_path), "--dry-run", "--json"]
        outputs: list[str] = []
        for run_idx in range(2):
            try:
                proc = sp.run(
                    cmd,
                    check=False,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=shadow_timeout,
                    shell=False,
                    **silent_kwargs(),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return False, f"shadow_run_{run_idx + 1}_error:{exc}"
            if proc.returncode != 0:
                return False, f"shadow_run_{run_idx + 1}_exit:{proc.returncode}"
            out = proc.stdout.strip()
            if not out:
                return False, f"shadow_run_{run_idx + 1}_empty_stdout"
            try:
                parsed = json.loads(out)
            except json.JSONDecodeError:
                return False, f"shadow_run_{run_idx + 1}_invalid_json"
            if not isinstance(parsed, dict):
                return False, f"shadow_run_{run_idx + 1}_non_object_json"
            outputs.append(out)

        if outputs[0] != outputs[1]:
            return False, "shadow_parity_mismatch"

    return True, "ok"


def _build_manifest_for_workflow(
    *,
    skill_id: str,
    workflow_name: str,
    steps_spec: Sequence[tuple[str, str, dict[str, Any]]],
    motif: Sequence[str],
    occurrences: int,
    now_iso: str,
    provenance: str = PROVENANCE_SHADOW_DRY_RUN,
    verified_run_count: int = 0,
    facade: Any = None,
) -> tuple[SmartScriptManifest, str]:
    sha256_text = _sym(facade, "_sha256_text", _sha256_text)
    gen_script = _sym(facade, "_generate_candidate_script", _generate_candidate_script)
    step_cls = _sym(facade, "SmartScriptStep", SmartScriptStep)
    manifest_cls = _sym(facade, "SmartScriptManifest", SmartScriptManifest)
    input_spec_cls = _sym(facade, "InputParamSpec", InputParamSpec)
    cond_cls = _sym(facade, "SkillCondition", SkillCondition)

    steps: list[SmartScriptStep] = []
    for idx, (action, step_kind, params) in enumerate(steps_spec):
        steps.append(
            step_cls(
                step_index=idx,
                step_kind=step_kind,
                modality="cli",
                action=action,
                params=dict(params),
                expected_exit_code=0,
                timeout_s=30.0,
            )
        )
    motif_digest = sha256_text("|".join(motif))[:12]
    manifest = manifest_cls(
        skill_id=skill_id,
        workflow_name=workflow_name,
        version=1,
        schema_version="2.1",
        manifest_schema_version="2.1",
        compiler_abi="smartscripts.v2",
        input_schema=[
            input_spec_cls(name="repo_root", param_type="str", required=False, default="."),
            input_spec_cls(name="dry_run", param_type="bool", required=False, default=True),
        ],
        preconditions=[
            cond_cls(
                name="repo_root_non_empty",
                field_path="inputs.repo_root",
                operator="non_empty",
            )
        ],
        steps=steps,
        postconditions=[
            cond_cls(
                name="status_ok",
                field_path="outputs.status",
                operator="equals",
                expected="ok",
            )
        ],
        source_trajectory_ids=[f"trace-motif-{motif_digest}-n{occurrences}"],
        provenance=provenance,
        verified_run_count=int(verified_run_count),
        enabled=True,
        compiled_at_utc=now_iso,
        script_filename="v1_script.py",
    )
    script_source = gen_script(manifest, motif)
    manifest.script_sha256 = sha256_text(script_source)
    manifest.manifest_sha256 = manifest.compute_sha256()
    return manifest, script_source


def _is_safe_cached_label(label: str, cache: dict[str, bool], *, facade: Any = None) -> bool:
    check_safety = _sym(facade, "_check_step_safety_text", _check_step_safety_text)
    return _sh_is_safe_cached_label(label, cache, check_safety)


def _match_single_session_skeletons(
    toks: Sequence[str],
    skels: Sequence[str],
    skel_groups: Sequence[Sequence[str]],
    excludes: Sequence[str],
    skel_safe_cache: dict[str, bool],
    *,
    facade: Any = None,
) -> tuple[str, ...] | None:
    check_safety = _sym(facade, "_check_step_safety_text", _check_step_safety_text)
    max_motif_len = _sym(facade, "_MAX_MOTIF_LEN", _MAX_MOTIF_LEN)
    return _sh_match_single_session_skeletons(
        toks,
        skels,
        skel_groups,
        excludes,
        skel_safe_cache,
        check_safety_fn=check_safety,
        max_motif_len=max_motif_len,
    )


def _match_spec_by_skeletons(
    spec: dict[str, Any],
    sessions: Sequence[Sequence[str]],
    session_skels: Sequence[Sequence[str]],
    min_occurrences: int,
    skel_safe_cache: dict[str, bool],
    *,
    facade: Any = None,
) -> tuple[tuple[str, ...] | None, int]:
    check_safety = _sym(facade, "_check_step_safety_text", _check_step_safety_text)
    max_motif_len = _sym(facade, "_MAX_MOTIF_LEN", _MAX_MOTIF_LEN)
    return _sh_match_spec_by_skeletons(
        spec,
        sessions,
        session_skels,
        min_occurrences,
        skel_safe_cache,
        check_safety_fn=check_safety,
        max_motif_len=max_motif_len,
    )


def _match_spec_by_motifs(
    spec: dict[str, Any],
    motif_counts: Counter[tuple[str, ...]],
    min_occurrences: int,
    best_motif: tuple[str, ...] | None,
    best_count: int,
) -> tuple[tuple[str, ...] | None, int]:
    return _sh_match_spec_by_motifs(
        spec, motif_counts, min_occurrences, best_motif, best_count
    )


def _match_canonical_workflows(
    motif_counts: Counter[tuple[str, ...]],
    min_occurrences: int,
    *,
    sessions: Sequence[Sequence[str]] = (),
    session_skels: Sequence[Sequence[str]] = (),
    facade: Any = None,
) -> list[tuple[dict[str, Any], tuple[str, ...], int]]:
    canonical_workflows = _sym(facade, "_CANONICAL_WORKFLOWS", _CANONICAL_WORKFLOWS)
    builtin_ids = _sym(facade, "_BUILTIN_FLEET_SKILL_IDS", _BUILTIN_FLEET_SKILL_IDS)
    check_safety = _sym(facade, "_check_step_safety_text", _check_step_safety_text)
    max_motif_len = _sym(facade, "_MAX_MOTIF_LEN", _MAX_MOTIF_LEN)
    return _sh_match_canonical_workflows(
        canonical_workflows,
        builtin_ids,
        motif_counts,
        min_occurrences,
        sessions=sessions,
        session_skels=session_skels,
        check_safety_fn=check_safety,
        max_motif_len=max_motif_len,
    )


def _update_capability_index_preserving_existing(
    smartscripts_dir: Path,
    *,
    facade: Any = None,
) -> Path:
    update_idx = _sym(facade, "update_capability_index", update_capability_index)
    atomic_write_json = _sym(facade, "_atomic_write_json", _atomic_write_json)
    unhealthy_states = _sym(facade, "_UNHEALTHY_SCRIPT_STATES", _UNHEALTHY_SCRIPT_STATES)

    index_path = smartscripts_dir / "capability_index.json"
    prior_entries: list[dict[str, Any]] = []
    if index_path.is_file():
        try:
            prior = json.loads(index_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(prior, dict) and isinstance(prior.get("skills"), list):
                prior_entries = [e for e in prior["skills"] if isinstance(e, dict)]
        except (OSError, json.JSONDecodeError):
            prior_entries = []

    rebuilt = update_idx(smartscripts_dir)
    current_skills = list(rebuilt.get("skills") or [])
    current_ids = {str(s.get("skill_id") or "") for s in current_skills}

    merged = False
    for entry in prior_entries:
        sid = str(entry.get("skill_id") or "")
        if not sid or sid in current_ids:
            continue
        health = str(entry.get("health_state") or entry.get("status") or "healthy").strip().lower()
        if health in unhealthy_states:
            continue
        current_skills.append(entry)
        current_ids.add(sid)
        merged = True

    if merged:
        rebuilt["skills"] = sorted(current_skills, key=lambda s: str(s.get("skill_id") or ""))
        atomic_write_json(index_path, rebuilt)
    return index_path


def compile_traces_to_smartscripts(
    ops_dir: Path | str,
    *,
    repo_root: Path | str | None = None,
    traces_path: Path | str | None = None,
    smartscripts_dir: Path | str | None = None,
    dry_run: bool = True,
    min_occurrences: int = 3,
    max_candidates: int = 8,
    facade: Any = None,
) -> TraceCompilerReport:
    """Stream cognitive traces in O(N) and compile 2x-shadow-verified SmartScript packages."""
    del repo_root  # Reserved for caller parity; paths derive strictly from ops_dir/overrides.
    t0 = time.perf_counter()
    ops_path = Path(ops_dir)
    resolved_traces = Path(traces_path) if traces_path is not None else (ops_path / "cognitive_traces.jsonl")
    resolved_smartscripts = (
        Path(smartscripts_dir) if smartscripts_dir is not None else (ops_path / "smartscripts")
    )
    cap_index_path = resolved_smartscripts / "capability_index.json"
    min_occ = max(1, int(min_occurrences))
    max_cand = max(0, int(max_candidates))

    stream_traces = _sym(facade, "_stream_trace_sessions", _stream_trace_sessions)
    check_safety = _sym(facade, "_check_step_safety_text", _check_step_safety_text)
    match_canonical = _sym(facade, "_match_canonical_workflows", _match_canonical_workflows)
    build_manifest = _sym(facade, "_build_manifest_for_workflow", _build_manifest_for_workflow)
    verify_static = _sym(facade, "_verify_candidate_static_safety", _verify_candidate_static_safety)
    verify_shadow = _sym(facade, "_verify_candidate_shadow_parity", _verify_candidate_shadow_parity)
    atomic_write_text_lf = _sym(facade, "_atomic_write_text_lf", _atomic_write_text_lf)
    atomic_write_json = _sym(facade, "_atomic_write_json", _atomic_write_json)
    update_cap_idx = _sym(
        facade,
        "_update_capability_index_preserving_existing",
        _update_capability_index_preserving_existing,
    )
    format_utc = _sym(facade, "_format_utc", _format_utc)
    utc_now = _sym(facade, "_utc_now", _utc_now)
    slugify = _sym(facade, "_slugify", _slugify)
    sha256_text = _sym(facade, "_sha256_text", _sha256_text)
    min_motif_len = _sym(facade, "_MIN_MOTIF_LEN", _MIN_MOTIF_LEN)
    max_motif_len = _sym(facade, "_MAX_MOTIF_LEN", _MAX_MOTIF_LEN)
    builtin_ids = _sym(facade, "_BUILTIN_FLEET_SKILL_IDS", _BUILTIN_FLEET_SKILL_IDS)
    prov_preview = _sym(facade, "PROVENANCE_DRY_RUN_PREVIEW", PROVENANCE_DRY_RUN_PREVIEW)
    prov_shadow = _sym(facade, "PROVENANCE_SHADOW_DRY_RUN", PROVENANCE_SHADOW_DRY_RUN)
    schema_version = _sym(facade, "SCHEMA_VERSION", SCHEMA_VERSION)
    candidate_cls = _sym(facade, "CompiledSmartScriptCandidate", CompiledSmartScriptCandidate)
    report_cls = _sym(facade, "TraceCompilerReport", TraceCompilerReport)

    sessions, session_skels, lines_scanned, corrupt_skipped, scan_ms, _token_skeletons = (
        stream_traces(resolved_traces)
    )

    tok_safety_cache: dict[str, str] = {}
    skel_safety_cache: dict[str, str] = {}

    def _get_step_safety_reason(tok: str, skel: str) -> str:
        t_reason = tok_safety_cache.get(tok)
        if t_reason is None:
            t_reason = check_safety(tok) or is_noisy_reflex_step(tok)
            tok_safety_cache[tok] = t_reason
        if t_reason:
            return t_reason
        if not skel:
            return ""
        s_reason = skel_safety_cache.get(skel)
        if s_reason is None:
            s_reason = check_safety(skel) or is_noisy_reflex_step(skel)
            skel_safety_cache[skel] = s_reason
        return s_reason

    safe_motif_counts: Counter[tuple[str, ...]] = Counter()
    rejected_samples: list[dict[str, str]] = []
    rejected_by_reason_counter: Counter[str] = Counter()
    seen_rejected_keys: set[str] = set()
    total_rejected_motifs = 0

    for session, skels in zip(sessions, session_skels):
        n = len(session)
        if n < min_motif_len:
            continue
        step_reasons = [
            _get_step_safety_reason(tok, skel)
            for tok, skel in zip(session, skels)
        ]
        session_safe_motifs: set[tuple[str, ...]] = set()
        upper = min(max_motif_len, n)
        for length in range(min_motif_len, upper + 1):
            for start in range(n - length + 1):
                motif = tuple(session[start : start + length])
                if len(set(motif)) < 2:
                    continue
                if all(
                    _STANDALONE_GIT_STATUS_RE.match(tok)
                    or (skels[idx] and _STANDALONE_GIT_STATUS_RE.match(skels[idx]))
                    for idx, tok in enumerate(motif, start=start)
                ):
                    total_rejected_motifs += 1
                    rejected_by_reason_counter["noisy_readonly_git_status"] += 1
                    continue
                unsafe_reason = ""
                for idx in range(start, start + length):
                    r = step_reasons[idx]
                    if r:
                        unsafe_reason = r
                        break
                if unsafe_reason:
                    total_rejected_motifs += 1
                    rejected_by_reason_counter[unsafe_reason] += 1
                    rkey = f"{unsafe_reason}:{'->'.join(motif)}"
                    if rkey not in seen_rejected_keys and len(rejected_samples) < 50:
                        seen_rejected_keys.add(rkey)
                        rejected_samples.append(
                            {"motif": " -> ".join(motif), "reason": unsafe_reason}
                        )
                    continue
                session_safe_motifs.add(motif)
        for motif in session_safe_motifs:
            safe_motif_counts[motif] += 1

    recurring_motifs = [
        (motif, count)
        for motif, count in safe_motif_counts.items()
        if count >= min_occ
    ]
    recurring_motifs.sort(key=lambda item: (-item[1], -len(item[0]), item[0]))

    now_iso = format_utc(utc_now())
    planned_specs: list[tuple[str, str, list[tuple[str, str, dict[str, Any]]], tuple[str, ...], int, bool]] = []
    used_skill_ids: set[str] = set(builtin_ids)
    covered_motifs: set[tuple[str, ...]] = set()

    for spec, motif, count in match_canonical(
        safe_motif_counts,
        min_occ,
        sessions=sessions,
        session_skels=session_skels,
    ):
        if len(planned_specs) >= max_cand:
            break
        sid = str(spec["skill_id"])
        if sid in used_skill_ids:
            continue
        used_skill_ids.add(sid)
        covered_motifs.add(motif)
        steps_spec = [(a, k, dict(p)) for a, k, p in spec["steps"]]
        planned_specs.append((sid, str(spec["workflow_name"]), steps_spec, motif, count, True))

    for motif, count in recurring_motifs:
        if len(planned_specs) >= max_cand:
            break
        if motif in covered_motifs:
            continue
        slug_raw = "-".join(slugify(t.split(":", 1)[-1], 10) for t in motif[:3])
        slug = slugify(slug_raw, 28)
        hash6 = sha256_text("->".join(motif))[:6]
        sid = f"trace-workflow-{slug}-{hash6}"
        if sid in used_skill_ids:
            continue
        used_skill_ids.add(sid)
        covered_motifs.add(motif)
        wf_name = f"Trace Workflow: {' -> '.join(motif[:3])}"
        steps_spec = [
            (f"trace.{slugify(tok, 24).replace('-', '_')}", "python_callable", {"trace_token": tok})
            for tok in motif
        ]
        planned_specs.append((sid, wf_name, steps_spec, motif, count, False))

    compiled_candidates: list[CompiledSmartScriptCandidate] = []
    compiled_scripts: list[tuple[SmartScriptManifest, str]] = []
    shadow_rejected_count = 0
    shadow_verified_count = 0
    candidate_provenance = prov_preview if dry_run else prov_shadow

    for sid, wf_name, steps_spec, motif, count, is_canonical in planned_specs:
        manifest, script_source = build_manifest(
            skill_id=sid,
            workflow_name=wf_name,
            steps_spec=steps_spec,
            motif=motif,
            occurrences=count,
            now_iso=now_iso,
            provenance=candidate_provenance,
            verified_run_count=0,
        )
        if dry_run:
            ok, check_reason = verify_static(
                script_source,
                manifest,
                allowed_provenances=(prov_preview,),
            )
            is_shadow_verified = False
        else:
            ok, check_reason = verify_shadow(script_source, manifest)
            is_shadow_verified = ok
        if not ok:
            shadow_rejected_count += 1
            rejected_by_reason_counter[check_reason] += 1
            if len(rejected_samples) < 50:
                rejected_samples.append({"skill_id": sid, "reason": check_reason})
            continue
        if is_shadow_verified:
            shadow_verified_count += 1
        candidate = candidate_cls(
            skill_id=sid,
            workflow_name=wf_name,
            version=manifest.version,
            provenance=manifest.provenance,
            step_count=len(manifest.steps),
            occurrences=count,
            motif=list(motif),
            script_sha256=manifest.script_sha256,
            manifest_sha256=manifest.manifest_sha256,
            shadow_verified=is_shadow_verified,
            canonical=is_canonical,
            skill_dir=str(resolved_smartscripts / sid),
            manifest=manifest.to_dict(),
        )
        compiled_candidates.append(candidate)
        compiled_scripts.append((manifest, script_source))

    candidates_rejected = total_rejected_motifs + shadow_rejected_count
    rejected_reasons = list(rejected_samples[:50])

    skills_written: list[str] = []
    if not dry_run and compiled_scripts:
        resolved_smartscripts.mkdir(parents=True, exist_ok=True)
        for manifest, script_source in compiled_scripts:
            sdir = resolved_smartscripts / manifest.skill_id
            sdir.mkdir(parents=True, exist_ok=True)
            atomic_write_text_lf(sdir / manifest.script_filename, script_source)
            atomic_write_json(sdir / f"v{manifest.version}.manifest.json", manifest.to_dict())
            atomic_write_json(
                sdir / "active.json",
                {
                    "skill_id": manifest.skill_id,
                    "active_version": int(manifest.version),
                    "versions": [int(manifest.version)],
                    "history": [
                        {
                            "version": int(manifest.version),
                            "parent_version": None,
                            "reason": "reflex_harvester_shadow_verified",
                            "timestamp_utc": now_iso,
                        }
                    ],
                },
            )
            atomic_write_json(
                sdir / "health.json",
                {
                    "skill_id": manifest.skill_id,
                    "health_state": "healthy",
                    "consecutive_failures": 0,
                    "verified_run_count": 0,
                    "shadow_parity_runs": 2,
                    "shadow_parity_verified": True,
                    "provenance": manifest.provenance,
                    "updated_utc": now_iso,
                },
            )
            skills_written.append(manifest.skill_id)
        update_cap_idx(resolved_smartscripts)

    total_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return report_cls(
        schema_version=schema_version,
        dry_run=bool(dry_run),
        traces_path=str(resolved_traces),
        smartscripts_dir=str(resolved_smartscripts),
        lines_scanned=lines_scanned,
        corrupt_lines_skipped=corrupt_skipped,
        sessions_segmented=len(sessions),
        motifs_discovered=len(recurring_motifs),
        candidates_compiled=len(compiled_candidates),
        candidates_shadow_verified=shadow_verified_count,
        candidates_rejected=candidates_rejected,
        skills_written=skills_written,
        scan_elapsed_ms=scan_ms,
        total_elapsed_ms=total_ms,
        candidates=[c.to_dict() for c in compiled_candidates],
        rejected_reasons=rejected_reasons,
        rejected_samples=rejected_samples[:50],
        rejected_by_reason=dict(sorted(rejected_by_reason_counter.items())),
        capability_index_path=str(cap_index_path),
    )
