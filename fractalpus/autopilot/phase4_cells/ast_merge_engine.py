"""Semistructured 3-way AST merge engine for Phase-4 semantic gate."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
from typing import Any, Callable, Mapping, Sequence

from fractalpus.autopilot.phase4_cells._shared import (
    SemistructuredMergeResult,
    _SemanticSegment,
    _detect_lang,
    _facade_attr,
    _norm_rel,
    _run_cmd,
)
from fractalpus.autopilot.phase4_cells.container_merge import (
    _find_import_binding_conflict,
    _merge_imports_3way,
    _try_recursive_container_merge,
)


def _builtin_ast_3way_merge(
    rel_path: str,
    base_text: str,
    ours_text: str,
    theirs_text: str,
) -> tuple[bool, str | None, str | None]:
    """Return ``(ok, merged_text, conflict_reason)`` for a single file."""
    if ours_text == theirs_text:
        return True, ours_text, None
    if ours_text == base_text:
        return True, theirs_text, None
    if theirs_text == base_text:
        return True, ours_text, None

    from fractalpus.autopilot.phase4_cells.segmentation import _segment_source

    segment_source = _facade_attr("_segment_source", _segment_source)
    base_segs = segment_source(rel_path, base_text)
    ours_segs = segment_source(rel_path, ours_text)
    theirs_segs = segment_source(rel_path, theirs_text)
    if base_segs is None or ours_segs is None or theirs_segs is None:
        return False, None, f"Unable to structurally segment '{rel_path}' for 3-way AST merge"

    def _split_groups(
        segs: list[_SemanticSegment],
    ) -> tuple[list[_SemanticSegment], list[_SemanticSegment], dict[str, str], list[str]]:
        headers = [s for s in segs if s.kind == "header"]
        imports = [s for s in segs if s.kind == "import"]
        body_map: dict[str, str] = {}
        body_order: list[str] = []
        for s in segs:
            if s.kind in ("decl", "other"):
                if s.key in body_map:
                    return headers, imports, {}, []  # duplicate symbol key -> fail closed
                body_map[s.key] = s.text
                body_order.append(s.key)
        return headers, imports, body_map, body_order

    b_hdr, b_imp, b_map, b_ord = _split_groups(base_segs)
    o_hdr, o_imp, o_map, o_ord = _split_groups(ours_segs)
    t_hdr, t_imp, t_map, t_ord = _split_groups(theirs_segs)

    # Check if any side had duplicate keys (indicated by empty map when decls existed)
    for segs, m in ((base_segs, b_map), (ours_segs, o_map), (theirs_segs, t_map)):
        if any(s.kind in ("decl", "other") for s in segs) and not m:
            return False, None, f"Duplicate declaration keys detected in '{rel_path}'"

    # 1. Merge headers
    b_h = "\n".join(s.text for s in b_hdr)
    o_h = "\n".join(s.text for s in o_hdr)
    t_h = "\n".join(s.text for s in t_hdr)
    if o_h == t_h:
        merged_header = o_h
    elif o_h == b_h:
        merged_header = t_h
    elif t_h == b_h:
        merged_header = o_h
    else:
        return False, None, f"Conflicting header edits in '{rel_path}'"

    # 2. Merge imports (grouped 3-way set merge per language)
    lang = _detect_lang(rel_path)
    merge_imports_3way = _facade_attr("_merge_imports_3way", _merge_imports_3way)
    merged_imports = merge_imports_3way(lang, b_imp, o_imp, t_imp)
    conflict_binding = _facade_attr("_find_import_binding_conflict", _find_import_binding_conflict)(lang, merged_imports)
    if conflict_binding is not None:
        return False, None, f"Conflicting import binding for '{conflict_binding}' in '{rel_path}'"

    # 3. Merge declarations & other top-level units (with recursive container member merge)
    ordered_keys: list[str] = []
    for k in (*b_ord, *o_ord, *t_ord):
        if k not in ordered_keys:
            ordered_keys.append(k)

    try_recursive = _facade_attr(
        "_try_recursive_container_merge", _try_recursive_container_merge
    )
    merged_decls: list[str] = []
    for k in ordered_keys:
        bv = b_map.get(k)
        ov = o_map.get(k)
        tv = t_map.get(k)
        if ov == tv:
            chosen = ov
        elif ov == bv:
            chosen = tv
        elif tv == bv:
            chosen = ov
        else:
            rec_ok, rec_text, rec_err = try_recursive(rel_path, k, bv, ov, tv)
            if not rec_ok or rec_text is None:
                return (
                    False,
                    None,
                    rec_err or f"Overlapping conflicting edits to symbol '{k}' in '{rel_path}'",
                )
            chosen = rec_text
        if chosen is not None:
            merged_decls.append(chosen)

    parts: list[str] = []
    if merged_header.strip():
        parts.append(merged_header.rstrip("\n"))
    if merged_imports:
        parts.append("\n".join(merged_imports))
    if merged_decls:
        sep = "\n\n\n" if lang == "python" else "\n\n"
        parts.append(sep.join(merged_decls))

    merged_text = "\n\n".join(parts).rstrip("\n") + "\n"
    return True, merged_text, None


def _run_external_driver_merge(
    driver: str,
    rel_path: str,
    base_text: str,
    ours_text: str,
    theirs_text: str,
    *,
    driver_runner: Callable[..., Any] | None = None,
    timeout_s: float = 60.0,
) -> tuple[bool, str | None, str | None]:
    from fractalpus.autopilot.phase4_cells.syntax_scanners import _check_conflict_markers

    ext = os.path.splitext(rel_path)[1] or ".txt"
    with tempfile.TemporaryDirectory(prefix="fractalpus_ast_drv_") as tmp:
        tmp_path = Path(tmp)
        f_base = tmp_path / f"base{ext}"
        f_ours = tmp_path / f"ours{ext}"
        f_theirs = tmp_path / f"theirs{ext}"
        f_out = tmp_path / f"merged{ext}"
        f_base.write_text(base_text, encoding="utf-8")
        f_ours.write_text(ours_text, encoding="utf-8")
        f_theirs.write_text(theirs_text, encoding="utf-8")

        if driver == "mergiraf":
            cmd = [
                shutil.which("mergiraf") or "mergiraf",
                "merge",
                str(f_base),
                str(f_ours),
                str(f_theirs),
                "-o",
                str(f_out),
            ]
        else:
            weave_bin = shutil.which("weave-driver") or shutil.which("weave") or "weave-driver"
            cmd = [weave_bin, str(f_base), str(f_ours), str(f_theirs)]

        run_cmd = _facade_attr("_run_cmd", _run_cmd)
        rc, out, err = run_cmd(
            cmd, tmp_path, timeout_s=timeout_s, command_runner=driver_runner
        )
        if rc != 0:
            return False, None, (err or out or f"{driver} exited {rc}").strip()
        if f_out.is_file():
            merged = f_out.read_text(encoding="utf-8", errors="replace")
        elif driver == "weave":
            merged = out if out else f_ours.read_text(encoding="utf-8", errors="replace")
        else:
            merged = out
        check_conflict_markers = _facade_attr(
            "_check_conflict_markers", _check_conflict_markers
        )
        if check_conflict_markers(rel_path, merged):
            return False, None, f"{driver} left conflict markers in '{rel_path}'"
        return True, merged, None


def run_semistructured_ast_merge(
    repo_root: str | Path,
    file_triples: Mapping[str, tuple[str, str, str]],
    *,
    driver: str = "auto",
    changed_files: Sequence[str] | None = None,
    extra_base_snapshots: Mapping[str, str] | None = None,
    extra_ours_snapshots: Mapping[str, str] | None = None,
    extra_theirs_snapshots: Mapping[str, str] | None = None,
    driver_runner: Callable[..., Any] | None = None,
    run_lint_type: bool = True,
    run_cone_tests: bool = True,
    include_always_on_invariants: bool = True,
    command_runner: Callable[..., Any] | None = None,
    pytest_runner: Callable[..., Any] | None = None,
    timeout_s: float = 60.0,
) -> SemistructuredMergeResult:
    """Run semistructured AST 3-way merge followed by mandatory fail-closed Phase-4 gate."""
    from fractalpus.autopilot.phase4_cells.gate_runner import (
        normalize_ast_merge_driver,
        run_phase4_semantic_gate,
    )

    norm_driver = _facade_attr("normalize_ast_merge_driver", normalize_ast_merge_driver)
    driver_requested = norm_driver(driver)
    root = Path(repo_root)
    norm_triples = {_norm_rel(k): v for k, v in file_triples.items()}

    if driver_requested == "off":
        err = "Semistructured AST merge driver is disabled ('off')"
        return SemistructuredMergeResult(
            ok=False,
            driver_requested=driver_requested,
            driver_used="off",
            merged_files=(),
            conflict_files=tuple(sorted(norm_triples)),
            phase4_result=None,
            verdict="REJECT_DRIVER_UNAVAILABLE",
            repair_packet={
                "verdict": "REJECT_DRIVER_UNAVAILABLE",
                "driver_requested": "off",
                "error": err,
            },
            error=err,
        )

    # Resolve driver availability (fail closed for explicit unavailable drivers!)
    if driver_requested == "mergiraf":
        if driver_runner is None and shutil.which("mergiraf") is None:
            err = "Requested AST merge driver 'mergiraf' is not installed on PATH"
            return SemistructuredMergeResult(
                ok=False,
                driver_requested=driver_requested,
                driver_used="unavailable",
                merged_files=(),
                conflict_files=tuple(sorted(norm_triples)),
                phase4_result=None,
                verdict="REJECT_DRIVER_UNAVAILABLE",
                repair_packet={
                    "verdict": "REJECT_DRIVER_UNAVAILABLE",
                    "driver_requested": driver_requested,
                    "error": err,
                },
                error=err,
            )
        driver_used = "mergiraf"
    elif driver_requested == "weave":
        if driver_runner is None and (shutil.which("weave-driver") is None and shutil.which("weave") is None):
            err = "Requested AST merge driver 'weave' is not installed on PATH"
            return SemistructuredMergeResult(
                ok=False,
                driver_requested=driver_requested,
                driver_used="unavailable",
                merged_files=(),
                conflict_files=tuple(sorted(norm_triples)),
                phase4_result=None,
                verdict="REJECT_DRIVER_UNAVAILABLE",
                repair_packet={
                    "verdict": "REJECT_DRIVER_UNAVAILABLE",
                    "driver_requested": driver_requested,
                    "error": err,
                },
                error=err,
            )
        driver_used = "weave"
    elif driver_requested == "builtin_ast":
        driver_used = "builtin_ast"
    else:
        # auto: prefer mergiraf -> weave -> builtin_ast
        if driver_runner is not None:
            driver_used = "mergiraf"
        elif shutil.which("mergiraf") is not None:
            driver_used = "mergiraf"
        elif shutil.which("weave-driver") is not None or shutil.which("weave") is not None:
            driver_used = "weave"
        else:
            driver_used = "builtin_ast"

    merged_contents: dict[str, str] = {}
    conflict_files: list[str] = []
    conflict_reasons: list[str] = []

    run_ext = _facade_attr("_run_external_driver_merge", _run_external_driver_merge)
    builtin_merge = _facade_attr("_builtin_ast_3way_merge", _builtin_ast_3way_merge)
    for rel_path, (base_text, ours_text, theirs_text) in sorted(norm_triples.items()):
        if driver_used in ("mergiraf", "weave"):
            ok, merged_text, reason = run_ext(
                driver_used,
                rel_path,
                base_text,
                ours_text,
                theirs_text,
                driver_runner=driver_runner,
                timeout_s=timeout_s,
            )
        else:
            ok, merged_text, reason = builtin_merge(
                rel_path, base_text, ours_text, theirs_text
            )
        if not ok or merged_text is None:
            conflict_files.append(rel_path)
            if reason:
                conflict_reasons.append(reason)
        else:
            merged_contents[rel_path] = merged_text

    if conflict_files:
        err = "; ".join(conflict_reasons) or f"Semistructured merge conflicts in {conflict_files}"
        return SemistructuredMergeResult(
            ok=False,
            driver_requested=driver_requested,
            driver_used=driver_used,
            merged_files=tuple(sorted(merged_contents)),
            conflict_files=tuple(sorted(conflict_files)),
            phase4_result=None,
            verdict="REJECT_MERGE_CONFLICT",
            repair_packet={
                "verdict": "REJECT_MERGE_CONFLICT",
                "driver_used": driver_used,
                "conflict_files": sorted(conflict_files),
                "error": err,
            },
            error=err,
        )

    # Snapshot original files on disk for fail-closed rollback
    originals: dict[str, bytes | None] = {}
    for rel_path in merged_contents:
        target = root / rel_path
        originals[rel_path] = target.read_bytes() if target.is_file() else None

    def _rollback() -> None:
        for rel_path, orig_bytes in originals.items():
            target = root / rel_path
            if orig_bytes is None:
                if target.exists():
                    target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(orig_bytes)

    try:
        for rel_path, content in merged_contents.items():
            target = root / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        all_changed = sorted(
            set(merged_contents) | ({_norm_rel(f) for f in changed_files} if changed_files else set())
        )
        base_snaps = {_norm_rel(k): v for k, v in (extra_base_snapshots or {}).items()}
        ours_snaps = {_norm_rel(k): v for k, v in (extra_ours_snapshots or {}).items()}
        theirs_snaps = {_norm_rel(k): v for k, v in (extra_theirs_snapshots or {}).items()}
        for k, v in norm_triples.items():
            base_snaps[k] = v[0]
            ours_snaps[k] = v[1]
            theirs_snaps[k] = v[2]

        run_gate = _facade_attr("run_phase4_semantic_gate", run_phase4_semantic_gate)
        phase4 = run_gate(
            root,
            all_changed,
            base_snapshots=base_snaps,
            ours_snapshots=ours_snaps,
            theirs_snapshots=theirs_snaps,
            run_lint_type=run_lint_type,
            run_cone_tests=run_cone_tests,
            include_always_on_invariants=include_always_on_invariants,
            command_runner=command_runner,
            pytest_runner=pytest_runner,
            timeout_s=timeout_s,
        )
        if not phase4.passed:
            _rollback()
            return SemistructuredMergeResult(
                ok=False,
                driver_requested=driver_requested,
                driver_used=driver_used,
                merged_files=tuple(sorted(merged_contents)),
                conflict_files=(),
                phase4_result=phase4,
                verdict="REJECT_ROUTE_TO_REPAIR",
                repair_packet=phase4.repair_packet,
                error="Phase-4 semantic verification gate rejected semistructured merge",
            )

        return SemistructuredMergeResult(
            ok=True,
            driver_requested=driver_requested,
            driver_used=driver_used,
            merged_files=tuple(sorted(merged_contents)),
            conflict_files=(),
            phase4_result=phase4,
            verdict="MERGED_VERIFIED",
            repair_packet=None,
            error=None,
        )
    except Exception as exc:
        _rollback()
        err = f"Semistructured merge fail-closed error: {type(exc).__name__}: {exc}"
        return SemistructuredMergeResult(
            ok=False,
            driver_requested=driver_requested,
            driver_used=driver_used,
            merged_files=(),
            conflict_files=tuple(sorted(norm_triples)),
            phase4_result=None,
            verdict="REJECT_ROUTE_TO_REPAIR",
            repair_packet={
                "verdict": "REJECT_ROUTE_TO_REPAIR",
                "driver_used": driver_used,
                "error": err,
            },
            error=err,
        )


__all__ = [
    "_builtin_ast_3way_merge",
    "_run_external_driver_merge",
    "run_semistructured_ast_merge",
]
