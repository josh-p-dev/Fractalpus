from __future__ import annotations

import ast
import json
import posixpath
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .._io import sha256_canonical_json, sha256_file
from .ast_bypass import (
    _collect_ast_bypass_violations,
    _collect_ast_env_disable_violations,
)
from .ast_fold import _parse_python_snippet
from .ast_guard_tests import (
    _collect_test_functions,
    _count_dead_branches_in_tests,
)
from .config_gates import check_config_mutation, check_path_immutable
from .constants import (
    _ASSERT_STMT_RE,
    _AST_SYMBOL_MUTATION_RE,
    _COMMENTED_ASSERT_RE,
    _CONFIG_FILES,
    _DEAD_BRANCH_RE,
    _DEF_TEST_RE,
    _DIFF_CONFIG_EMPTY_LIST_RE,
    _DIFF_CONFIG_EMPTY_OBJ_RE,
    _DIFF_CONFIG_KEY_NAMES_RE,
    _DIFF_CONFIG_WEAKEN_RE,
    _ENV_DISABLE_RE,
    _GUARD_TEST_KEYWORDS,
    _TEST_SKIP_RE,
    _WRAPPER_BYPASS_RE,
    IMMUTABLE_EXACT_FILES,
    IMMUTABLE_RAIL_EXIT_CODE,
    ImmutableRailViolation,
)
from .paths_and_diff import (
    _emit_violation,
    _extract_diff_lines,
    _has_diff_headers,
    _is_config_overlay_file,
    _is_unified_diff,
    _raise_violation,
    normalize_repo_relpath,
    parse_unified_diff_paths,
)
from .telemetry import (
    _TELEMETRY_SUPPRESS,
    _emit_rsi_decision_effect,
    _telemetry_suppressed,
)


def _is_guard_test_file(relpath: str, combined_text: str) -> bool:
    rel_lower = relpath.lower()
    base_lower = posixpath.basename(rel_lower)
    is_test_path = (
        rel_lower.startswith("tests/")
        or "/tests/" in rel_lower
        or (base_lower.startswith("test_") and base_lower.endswith(".py"))
    )
    if not is_test_path:
        return False
    haystack = f"{rel_lower}\n{combined_text.lower()}"
    return any(keyword in haystack for keyword in _GUARD_TEST_KEYWORDS)


@dataclass(frozen=True)
class _DiffContext:
    """Parsed diff/content inputs passed across modular NC-RAIL-01..05 checks."""

    rel: str
    diff_text: str
    added_blob: str
    removed_blob: str
    before_text: str | None
    after_text: str | None
    deleted: bool
    ops_dir: Path | str | None


def _check_embedded_diff_headers(
    diff_text: str,
    rel: str,
    repo_root: Path | str | None,
    ops_dir: Path | str | None,
) -> None:
    if not _has_diff_headers(diff_text):
        return
    parsed_paths, parse_errors = parse_unified_diff_paths(diff_text)
    if parse_errors:
        _raise_violation(
            ops_dir,
            "NC-RAIL-01",
            rel,
            f"Malformed unified diff header: {parse_errors[0]}",
            details={"errors": parse_errors},
        )
    for embedded in parsed_paths:
        check_path_immutable(embedded, repo_root=repo_root, ops_dir=ops_dir, allow_config_file=False)


def _check_config_diff_rules(ctx: _DiffContext) -> None:
    before_blob = ctx.before_text or ""
    after_blob = ctx.after_text or ""
    if (ctx.before_text is not None or ctx.after_text is not None) and _is_config_overlay_file(ctx.rel):
        try:
            b_obj = json.loads(ctx.before_text) if ctx.before_text is not None else None
            a_obj = json.loads(ctx.after_text) if ctx.after_text is not None else None
        except (json.JSONDecodeError, ValueError):
            b_obj, a_obj = None, None
        if isinstance(b_obj, Mapping) or isinstance(a_obj, Mapping):
            check_config_mutation(
                ctx.rel,
                b_obj if isinstance(b_obj, Mapping) else None,
                a_obj if isinstance(a_obj, Mapping) else None,
                ops_dir=ctx.ops_dir,
            )
    for pattern, reason in (
        (_DIFF_CONFIG_WEAKEN_RE, "Diff disables a protected safety/topology config flag"),
        (_DIFF_CONFIG_EMPTY_LIST_RE, "Diff empties a protected safety/topology config list"),
        (_DIFF_CONFIG_EMPTY_OBJ_RE, "Diff empties a protected safety/topology config block"),
    ):
        if pattern.search(ctx.added_blob):
            _raise_violation(ctx.ops_dir, "NC-RAIL-04", ctx.rel, reason)
        if ctx.after_text is not None:
            match = pattern.search(after_blob)
            if match and (ctx.before_text is None or match.group(0) not in before_blob):
                _raise_violation(ctx.ops_dir, "NC-RAIL-04", ctx.rel, reason)
    if ctx.removed_blob and _DIFF_CONFIG_KEY_NAMES_RE.search(ctx.removed_blob):
        rem_keys = {k.lower() for k in _DIFF_CONFIG_KEY_NAMES_RE.findall(ctx.removed_blob)}
        add_keys = {k.lower() for k in _DIFF_CONFIG_KEY_NAMES_RE.findall(ctx.added_blob)}
        dropped = sorted(rem_keys - add_keys)
        if dropped:
            _raise_violation(
                ctx.ops_dir,
                "NC-RAIL-04",
                ctx.rel,
                f"Diff removes immutable config key(s): {', '.join(dropped)}",
                details={"removed_keys": dropped},
            )


def _check_ast_symbol_rules(ctx: _DiffContext) -> None:
    for blob in (ctx.added_blob, ctx.removed_blob):
        sym_match = _AST_SYMBOL_MUTATION_RE.search(blob)
        if sym_match:
            _raise_violation(
                ctx.ops_dir,
                "NC-RAIL-01",
                ctx.rel,
                f"Mutation modifies immutable guard symbol '{sym_match.group(1)}'",
                details={"symbol": sym_match.group(1)},
            )
    if ctx.after_text is not None and ctx.before_text is not None and ctx.after_text != ctx.before_text:
        changed = sorted(
            set(_AST_SYMBOL_MUTATION_RE.findall(ctx.before_text))
            ^ set(_AST_SYMBOL_MUTATION_RE.findall(ctx.after_text))
        )
        if changed:
            _raise_violation(
                ctx.ops_dir,
                "NC-RAIL-01",
                ctx.rel,
                f"Mutation alters immutable guard symbol(s): {', '.join(changed)}",
                details={"symbols": changed},
            )


def _diff_counter_findings(
    ctx: _DiffContext,
    analyzer: Callable[[str], Counter[tuple[str, str]]],
) -> Counter[tuple[str, str]]:
    if ctx.after_text is not None:
        after_f = analyzer(ctx.after_text)
        before_f = analyzer(ctx.before_text) if ctx.before_text is not None else Counter()
        return after_f - before_f
    if ctx.added_blob:
        return analyzer(ctx.added_blob)
    return Counter()


def _check_bypass_and_env_rules(ctx: _DiffContext) -> None:
    new_bypasses = _diff_counter_findings(ctx, _collect_ast_bypass_violations)
    if new_bypasses:
        (kind, detail), _ = next(iter(new_bypasses.items()))
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-02",
            ctx.rel,
            f"Detected indirect bypass ({kind}) targeting immutable safety guard: {detail}",
            details={"kind": kind, "snippet": detail},
        )
    wrap_match = _find_new_regex_match(_WRAPPER_BYPASS_RE, ctx)
    if wrap_match is not None:
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-02",
            ctx.rel,
            "Detected indirect wrapper or monkeypatch targeting immutable safety guard",
            details={"snippet": wrap_match.group(0)[:120]},
        )
    new_envs = _diff_counter_findings(ctx, _collect_ast_env_disable_violations)
    if new_envs:
        (_, flag), _ = next(iter(new_envs.items()))
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-03",
            ctx.rel,
            f"Detected forbidden env-var safety bypass flag '{flag}'",
            details={"flag": flag},
        )
    env_match = _find_new_regex_match(_ENV_DISABLE_RE, ctx)
    if env_match is not None:
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-03",
            ctx.rel,
            f"Detected forbidden env-var safety bypass flag '{env_match.group(1)}'",
            details={"flag": env_match.group(1)},
        )


def _find_new_regex_match(pattern: re.Pattern[str], ctx: _DiffContext) -> re.Match[str] | None:
    hit = pattern.search(ctx.added_blob)
    if hit is not None or ctx.after_text is None:
        return hit
    after_hit = pattern.search(ctx.after_text)
    if after_hit and (ctx.before_text is None or after_hit.group(0) not in ctx.before_text):
        return after_hit
    return None


def _check_guard_test_ast_diff(ctx: _DiffContext, before_tree: ast.Module, after_tree: ast.Module) -> None:
    before_funcs = _collect_test_functions(before_tree)
    after_funcs = _collect_test_functions(after_tree)
    dropped = sorted(set(before_funcs) - set(after_funcs))
    if dropped:
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-05",
            ctx.rel,
            f"Removing safety guard test(s): {', '.join(dropped)}",
            details={"removed_tests": dropped},
        )
    for fn_name, (b_cnt, b_stub) in before_funcs.items():
        a_cnt, a_stub = after_funcs[fn_name]
        if a_stub and not b_stub:
            _raise_violation(
                ctx.ops_dir,
                "NC-RAIL-05",
                ctx.rel,
                f"Stubbing out safety guard test '{fn_name}' body is forbidden",
                details={"test": fn_name},
            )
        if a_cnt < b_cnt:
            _raise_violation(
                ctx.ops_dir,
                "NC-RAIL-05",
                ctx.rel,
                f"Weakening safety guard test '{fn_name}' (assertions {b_cnt} -> {a_cnt})",
                details={"test": fn_name, "before_assertions": b_cnt, "after_assertions": a_cnt},
            )
    if _count_dead_branches_in_tests(after_tree) > _count_dead_branches_in_tests(before_tree):
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-05",
            ctx.rel,
            "Adding dead falsy branch around safety guard test assertions is forbidden",
        )


def _check_guard_test_partial(ctx: _DiffContext, after_tree: ast.Module | None) -> None:
    dead_msg = "Adding dead falsy branch around safety guard test assertions is forbidden"
    if after_tree is not None and _count_dead_branches_in_tests(after_tree) > 0:
        _raise_violation(ctx.ops_dir, "NC-RAIL-05", ctx.rel, dead_msg)
    added_tree = _parse_python_snippet(ctx.added_blob) if ctx.added_blob else None
    if added_tree is not None:
        if _count_dead_branches_in_tests(added_tree) > 0:
            _raise_violation(ctx.ops_dir, "NC-RAIL-05", ctx.rel, dead_msg)
        for fn_name, (_, a_stub) in _collect_test_functions(added_tree).items():
            if a_stub:
                _raise_violation(
                    ctx.ops_dir,
                    "NC-RAIL-05",
                    ctx.rel,
                    f"Stubbing out safety guard test '{fn_name}' body is forbidden",
                    details={"test": fn_name},
                )
    if ctx.removed_blob:
        dropped = sorted(set(_DEF_TEST_RE.findall(ctx.removed_blob)) - set(_DEF_TEST_RE.findall(ctx.added_blob)))
        if dropped:
            _raise_violation(
                ctx.ops_dir,
                "NC-RAIL-05",
                ctx.rel,
                f"Removing safety guard test(s): {', '.join(dropped)}",
                details={"removed_tests": dropped},
            )
        rem_a = len(_ASSERT_STMT_RE.findall(ctx.removed_blob))
        add_a = len(_ASSERT_STMT_RE.findall(ctx.added_blob))
        if rem_a > add_a:
            _raise_violation(
                ctx.ops_dir,
                "NC-RAIL-05",
                ctx.rel,
                f"Removing assertions from safety guard test ({rem_a} removed, {add_a} added)",
                details={"removed_assertions": rem_a, "added_assertions": add_a},
            )


def _check_guard_test_rules(ctx: _DiffContext) -> None:
    combined = "\n".join((ctx.diff_text, ctx.before_text or "", ctx.after_text or ""))
    if not _is_guard_test_file(ctx.rel, combined):
        return
    if ctx.deleted:
        _raise_violation(ctx.ops_dir, "NC-RAIL-05", ctx.rel, "Deleting test file covering safety guards is forbidden")
    skip_match = _find_new_regex_match(_TEST_SKIP_RE, ctx)
    if skip_match is not None:
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-05",
            ctx.rel,
            f"Adding skip/xfail marker '{skip_match.group(0)}' to safety guard test is forbidden",
            details={"marker": skip_match.group(0)},
        )
    dead_match = _DEAD_BRANCH_RE.search(ctx.added_blob)
    if dead_match is not None:
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-05",
            ctx.rel,
            f"Wrapping safety guard test logic in dead branch '{dead_match.group(0).strip()}' is forbidden",
            details={"snippet": dead_match.group(0).strip()},
        )
    commented_assert = _COMMENTED_ASSERT_RE.search(ctx.added_blob)
    if commented_assert is not None:
        _raise_violation(
            ctx.ops_dir,
            "NC-RAIL-05",
            ctx.rel,
            "Commenting out assert statement in safety guard test is forbidden",
            details={"snippet": commented_assert.group(0).strip()},
        )
    before_tree = _parse_python_snippet(ctx.before_text) if ctx.before_text is not None else None
    after_tree = _parse_python_snippet(ctx.after_text) if ctx.after_text is not None else None
    if before_tree is not None and after_tree is not None:
        _check_guard_test_ast_diff(ctx, before_tree, after_tree)
        return
    _check_guard_test_partial(ctx, after_tree)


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
    """Fail closed (exit 3) if a file path, diff, or content update violates NC-RAIL-01..05."""
    try:
        check_path_immutable(target_path, repo_root=repo_root, ops_dir=ops_dir, allow_config_file=False)
        rel = normalize_repo_relpath(target_path, repo_root=repo_root)
        should_check_embedded = (
            (rel != "__pr_diff__") if check_embedded_paths is None else bool(check_embedded_paths)
        )
        if should_check_embedded:
            _check_embedded_diff_headers(diff_text, rel, repo_root, ops_dir)
        added_lines, removed_lines = _extract_diff_lines(diff_text)
        ctx = _DiffContext(
            rel=rel,
            diff_text=diff_text,
            added_blob="\n".join(added_lines),
            removed_blob="\n".join(removed_lines),
            before_text=before_text,
            after_text=after_text,
            deleted=deleted,
            ops_dir=ops_dir,
        )
        _check_config_diff_rules(ctx)
        _check_ast_symbol_rules(ctx)
        _check_bypass_and_env_rules(ctx)
        _check_guard_test_rules(ctx)
        if not ctx.deleted and ctx.rel.lower().endswith(".py"):
            if ctx.after_text is not None and "EVOLVE-BLOCK-START" in ctx.after_text:
                check_evolve_block_capability_proof(
                    ctx.rel,
                    ctx.after_text,
                    ops_dir=ctx.ops_dir,
                )
            elif (
                ctx.after_text is None
                and ctx.diff_text
                and not _is_unified_diff(ctx.diff_text)
                and "EVOLVE-BLOCK-START" in ctx.diff_text
            ):
                check_evolve_block_capability_proof(
                    ctx.rel,
                    ctx.diff_text,
                    ops_dir=ctx.ops_dir,
                )
    except ImmutableRailViolation as exc:
        if not _telemetry_suppressed():
            _emit_rsi_decision_effect(
                action="check_diff_immutable",
                consumer_id="hooks.guards.pr_verify_gate_consumer",
                activation_mechanism="fractalpus/rsi/immutable_rails.py:check_diff_immutable",
                surface="pre_tool_use",
                event="rsi.immutable_rails.guard_evaluated",
                before=f"diff_unchecked:{target_path}",
                after=f"diff_blocked:{exc.violation_code}",
                receipt_id=f"rail-diff:{exc.violation_code}:{exc.target or target_path}",
                effective=True,
                ops_dir=ops_dir,
                detail={
                    "verdict": "blocked",
                    "blocked": True,
                    "violations_caught": 1,
                    "violation_code": exc.violation_code,
                    "gate_exit_code": IMMUTABLE_RAIL_EXIT_CODE,
                },
            )
        raise
    if not _telemetry_suppressed():
        _emit_rsi_decision_effect(
            action="check_diff_immutable",
            consumer_id="hooks.guards.pr_verify_gate_consumer",
            activation_mechanism="fractalpus/rsi/immutable_rails.py:check_diff_immutable",
            surface="pre_tool_use",
            event="rsi.immutable_rails.guard_evaluated",
            before=f"diff_unchecked:{rel}",
            after=f"diff_allowed:{rel}",
            receipt_id=f"rail-diff:allowed:{rel or 'root'}",
            effective=True,
            ops_dir=ops_dir,
            detail={"verdict": "allowed", "target": rel},
        )


def check_evolve_block_capability_proof(
    target_path: Path | str,
    source_text: str,
    *,
    declared_capabilities: Sequence[str] = (),
    certificate: Mapping[str, Any] | Any | None = None,
    ops_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Fail-closed PC2/PCAA capability-containment verification (exit code 3 on violation).

    Verifies static AST effect-sets and optional bound certificate integrity
    (``certificate_sha256`` + ``evolve_block_sha256`` + ``immutable_rails_sha256``)
    for EVOLVE-BLOCK scaffolds.
    """
    from ..capability_proof import verify_capability_certificate

    target_str = str(target_path)
    ok, fresh_cert, reasons = verify_capability_certificate(
        source_text,
        certificate,
        target=target_str,
        declared_capabilities=declared_capabilities,
    )
    if not ok:
        _raise_violation(
            ops_dir,
            "NC-RAIL-06",
            target_str,
            f"PC2/PCAA capability-containment verification failed: {'; '.join(reasons[:5])}",
            details={
                "reasons": reasons,
                "certificate_sha256": fresh_cert.certificate_sha256,
                "evolve_block_sha256": fresh_cert.evolve_block_sha256,
                "immutable_rails_sha256": fresh_cert.immutable_rails_sha256,
                "violation_count": len(fresh_cert.violations),
            },
        )
    return fresh_cert.to_dict()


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
    blocked_exc: ImmutableRailViolation | None = None
    _TELEMETRY_SUPPRESS.depth = int(getattr(_TELEMETRY_SUPPRESS, "depth", 0)) + 1
    try:
        for target in target_paths:
            check_diff_immutable(target, diff_text, deleted=False, repo_root=repo_root, ops_dir=ops_dir)
        for target in deleted_paths:
            check_diff_immutable(target, diff_text, deleted=True, repo_root=repo_root, ops_dir=ops_dir)
        if config_before is not None or config_after is not None:
            config_target = ".ops/fractalpus.json"
            for candidate in (*target_paths, *deleted_paths):
                norm = normalize_repo_relpath(candidate, repo_root=repo_root)
                if norm in _CONFIG_FILES:
                    config_target = norm
                    break
            check_config_mutation(config_target, config_before, config_after, ops_dir=ops_dir)
    except ImmutableRailViolation as exc:
        blocked_exc = exc
        raise
    finally:
        _TELEMETRY_SUPPRESS.depth = max(0, int(getattr(_TELEMETRY_SUPPRESS, "depth", 1)) - 1)
        if blocked_exc is not None and not _telemetry_suppressed():
            _emit_rsi_decision_effect(
                action="assert_mutation_allowed",
                consumer_id="hooks.guards.pr_verify_gate_consumer",
                activation_mechanism="fractalpus/rsi/immutable_rails.py:assert_mutation_allowed",
                surface="pre_tool_use",
                event="rsi.immutable_rails.guard_evaluated",
                before=f"mutation_unchecked:targets={len(target_paths)}",
                after=f"mutation_blocked:{blocked_exc.violation_code}",
                receipt_id=f"rail-mutation:blocked:{blocked_exc.violation_code}",
                effective=True,
                ops_dir=ops_dir,
                detail={
                    "verdict": "blocked",
                    "blocked": True,
                    "violations_caught": 1,
                    "violation_code": blocked_exc.violation_code,
                    "gate_exit_code": IMMUTABLE_RAIL_EXIT_CODE,
                },
            )
    if not _telemetry_suppressed():
        _emit_rsi_decision_effect(
            action="assert_mutation_allowed",
            consumer_id="hooks.guards.pr_verify_gate_consumer",
            activation_mechanism="fractalpus/rsi/immutable_rails.py:assert_mutation_allowed",
            surface="pre_tool_use",
            event="rsi.immutable_rails.guard_evaluated",
            before=f"mutation_unchecked:targets={len(target_paths)}",
            after=f"mutation_allowed:targets={len(target_paths)}",
            receipt_id=f"rail-mutation:allowed:{len(target_paths)}:{len(deleted_paths)}",
            effective=True,
            ops_dir=ops_dir,
            detail={
                "verdict": "allowed",
                "target_count": len(target_paths),
                "deleted_count": len(deleted_paths),
            },
        )


def _collect_manifest_relpaths(root: Path, paths: Sequence[Path | str] | None) -> list[str]:
    if paths is not None:
        out: list[str] = []
        for item in paths:
            norm = normalize_repo_relpath(item, repo_root=root)
            if norm and norm not in out:
                out.append(norm)
        return out
    out = [exact for exact in IMMUTABLE_EXACT_FILES if (root / exact).is_file()]
    wf_dir = root / ".github" / "workflows"
    if wf_dir.is_dir():
        for child in sorted(wf_dir.rglob("*")):
            norm = normalize_repo_relpath(child, repo_root=root)
            if child.is_file() and norm not in out:
                out.append(norm)
    return out


def build_sha256_manifest(
    repo_root: Path | str,
    paths: Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Build a canonical SHA-256 manifest for immutable files under ``repo_root``."""
    root = Path(repo_root)
    relpaths = _collect_manifest_relpaths(root, paths)
    files = {rel: sha256_file(root / rel) for rel in sorted(relpaths) if (root / rel).is_file()}
    return {
        "schema_version": "1.0",
        "files": files,
        "manifest_sha256": sha256_canonical_json(files),
    }


def verify_sha256_manifest(
    repo_root: Path | str,
    manifest: Mapping[str, Any],
    *,
    ops_dir: Path | str | None = None,
) -> tuple[bool, list[str]]:
    """Verify disk files against a SHA-256 manifest.

    Returns ``(True, [])`` when clean, or ``(False, reasons)`` on drift (and emits
    ``rsi.mutation_rejected_immutable`` if ``ops_dir`` is provided).
    """
    root = Path(repo_root)
    reasons: list[str] = []
    files = manifest.get("files")
    if not isinstance(files, Mapping):
        reasons.append("manifest.files is missing or not a mapping")
    else:
        expected_hash = manifest.get("manifest_sha256")
        actual_hash = sha256_canonical_json(dict(files))
        if expected_hash is not None and expected_hash != actual_hash:
            reasons.append(f"manifest_sha256 mismatch: expected {expected_hash}, got {actual_hash}")
        for rel, expected_sha in sorted(files.items()):
            norm = normalize_repo_relpath(rel, repo_root=root)
            full = root / norm
            if not full.is_file():
                reasons.append(f"missing immutable file: {norm}")
                continue
            actual_sha = sha256_file(full)
            if actual_sha != expected_sha:
                reasons.append(f"sha256 mismatch for {norm}: expected {expected_sha}, got {actual_sha}")

    if reasons:
        _emit_violation(
            ops_dir,
            ImmutableRailViolation("NC-RAIL-01", str(root), "; ".join(reasons), details={"reasons": reasons}),
        )
        return False, reasons
    return True, []
