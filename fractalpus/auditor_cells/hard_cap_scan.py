"""Invented parallel cap text scanning and Python hard-cap AST scan orchestration."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.auditor_cells._constants import (
    DETECTOR_INVENTED_PARALLEL_CAP,
    SandbagFinding,
    _CAP_NEGATION_RE,
    _INVENTED_CAP_PATTERNS,
    _facade_attr,
)
from fractalpus.auditor_cells.config_and_io import (
    _collect_cap_target_files,
    _collect_python_target_files,
    _display_path,
    _read_text_safe,
    _sentence_for_span,
    is_topology_unlimited,
)
from fractalpus.auditor_cells.hard_cap_ast import extract_hard_cap_ast_evidence


def _scan_text_for_invented_caps(text: str, *, path: str) -> list[SandbagFinding]:
    findings: list[SandbagFinding] = []
    lines = text.splitlines()
    for line_no, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        if '"fanout_cap"' in line or "'fanout_cap'" in line:
            continue
        emitted_spans: list[tuple[int, int]] = []
        for pattern in _INVENTED_CAP_PATTERNS:
            for match in pattern.finditer(line):
                span = match.span()
                if any(span[0] < e and s < span[1] for s, e in emitted_spans):
                    continue
                matched = match.group(0)
                if "{{" in matched or "}}" in matched:
                    continue
                sentence = _sentence_for_span(line, span[0], span[1])
                if _CAP_NEGATION_RE.search(sentence):
                    continue
                # Guard quoted template placeholders directly around the match.
                win_start = max(0, span[0] - 4)
                win_end = min(len(line), span[1] + 4)
                if "{{" in line[win_start:win_end] or "}}" in line[win_start:win_end]:
                    continue
                emitted_spans.append(span)
                findings.append(
                    SandbagFinding(
                        detector=DETECTOR_INVENTED_PARALLEL_CAP,
                        severity="P1",
                        path=path,
                        line=line_no,
                        evidence=matched.strip(),
                        message=(
                            f"Prescriptive concurrency cap '{matched.strip()}' found while "
                            "topology concurrency caps are unlimited."
                        ),
                        remediation=(
                            "Remove the invented concurrency/slot cap and express parallelism "
                            "as #unlimited bounded only by strict file-glob disjointness, "
                            "real causal independence (Brooks's Law), and host resource safety."
                        ),
                    )
                )
    return findings


def _collect_python_ast_evidence(
    root: Path,
    *,
    target_paths: Sequence[Path | str] | None = None,
) -> list[dict[str, Any]]:
    collect_py = _facade_attr("_collect_python_target_files", _collect_python_target_files)
    extract_ast = _facade_attr("extract_hard_cap_ast_evidence", extract_hard_cap_ast_evidence)
    collected: list[dict[str, Any]] = []
    for file_path in collect_py(root, target_paths):
        text = _read_text_safe(file_path)
        if text is None:
            continue
        rel = _display_path(file_path, root)
        collected.extend(extract_ast(text, path=rel))
    return collected


def _evidence_to_finding(ev: Mapping[str, Any]) -> SandbagFinding:
    kind = str(ev.get("kind", "hard_cap_constant"))
    symbol = str(ev.get("symbol", ""))
    value = ev.get("value")
    val_suffix = f"={value}" if value is not None else ""
    snippet = str(ev.get("snippet", "")).strip()
    return SandbagFinding(
        detector=DETECTOR_INVENTED_PARALLEL_CAP,
        severity="P1",
        path=str(ev.get("path", "<memory>")),
        line=int(ev.get("line", 1)),
        evidence=snippet or symbol,
        message=(
            f"Static concurrency hard-cap slop ({kind}: {symbol}{val_suffix}) "
            "detected while topology concurrency caps are unlimited."
        ),
        remediation=(
            "Replace static hard-cap slop with unbounded/caller-requested concurrency "
            "bounded by live adaptive host resource telemetry (RAM/CPU pressure, "
            "HTTP 429/Retry-After), unless verified as a real RFC/protocol spec."
        ),
    )


def scan_python_for_hard_cap_slop(
    repo_root: Path | str,
    *,
    target_paths: Sequence[Path | str] | None = None,
    config: Mapping[str, Any] | None = None,
) -> list[SandbagFinding]:
    """Scan Python source files for static concurrency hard-cap slop via AST."""
    root = Path(repo_root)
    topo_unlimited = _facade_attr("is_topology_unlimited", is_topology_unlimited)
    if not topo_unlimited(root, config=config):
        return []
    collect_ev = _facade_attr("_collect_python_ast_evidence", _collect_python_ast_evidence)
    to_finding = _facade_attr("_evidence_to_finding", _evidence_to_finding)
    evidence = collect_ev(root, target_paths=target_paths)
    return [to_finding(ev) for ev in evidence]


def _extract_evidence_from_python_sources(sources: Any) -> list[dict[str, Any]]:
    if sources is None:
        return []
    extract_ast = _facade_attr("extract_hard_cap_ast_evidence", extract_hard_cap_ast_evidence)
    extracted: list[dict[str, Any]] = []
    if isinstance(sources, Mapping):
        for src_path, src_text in sources.items():
            if isinstance(src_text, str):
                extracted.extend(extract_ast(src_text, path=str(src_path)))
    elif isinstance(sources, str):
        extracted.extend(extract_ast(sources, path="<python_source>"))
    elif isinstance(sources, Sequence):
        for item in sources:
            if not isinstance(item, (str, Path)):
                continue
            file_path = Path(item)
            if not file_path.is_file():
                continue
            text = _read_text_safe(file_path)
            if text is not None:
                extracted.extend(extract_ast(text, path=str(item)))
    return extracted


def detect_invented_parallel_caps(
    repo_root: Path | str,
    *,
    config: Mapping[str, Any] | None = None,
    target_paths: Sequence[Path | str] | None = None,
) -> list[SandbagFinding]:
    """Flag prescriptive invented concurrency/slot caps when topology is unlimited."""
    root = Path(repo_root)
    topo_unlimited = _facade_attr("is_topology_unlimited", is_topology_unlimited)
    if not topo_unlimited(root, config=config):
        return []
    collect_cap = _facade_attr("_collect_cap_target_files", _collect_cap_target_files)
    scan_text = _facade_attr("_scan_text_for_invented_caps", _scan_text_for_invented_caps)
    findings: list[SandbagFinding] = []
    for file_path in collect_cap(root, target_paths):
        text = _read_text_safe(file_path)
        if text is None:
            continue
        rel = _display_path(file_path, root)
        findings.extend(scan_text(text, path=rel))
    return findings
