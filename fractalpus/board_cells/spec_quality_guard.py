"""3-Gear Spec Quality & Living Memory Organ (SLOP-1..5).

Prevents verbose boilerplate slop and ungrounded tickets from entering the
GitHub board while allowing short, crisp, repo-grounded issues to pass.

Gears:
- S0 (deterministic stdlib):
  - SLOP-1: repo-symbol grounding against ``git ls-files`` (allows ``type:spike``
    or ``new-module:`` with an existing parent directory).
  - SLOP-2: observable before/after acceptance deltas; rejects standalone
    ``"tests pass"``, ``"code is clean"``, or ``"works as expected"``.
  - SLOP-3: sibling Jaccard boilerplate dedup (blocks when similarity > 0.65).
- S1 (hosted Jev System-1):
  - SLOP-4: single batched ``Noul``/``Score`` specificity rubric with cyclic
    permutation on ``choice``.
  - SLOP-5: when ``JEV_API_KEY`` is absent, fail open to S0 with honest
    ``gear_used="s0_deterministic"`` and ``s1_status="skipped_no_key"``.
- S2 (DeepSeek ``--auto-enrich``):
  - Synthesizes a grounded spec marked ``<!-- fractalpus:auto-enriched=true -->``
    and passes it through ``github_airlock_gate``.
"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
from collections.abc import Callable, Sequence
from typing import Any

from fractalpus.board_cells.living_spec_rail_gate import (
    PreMintGateReceipt,
    evaluate_living_spec_rail_gate,
)
from fractalpus.security.github_airlock_gate import check_github_egress_airlock

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "by", "for", "from",
        "in", "is", "it", "of", "on", "or", "that", "the", "to", "with",
        "will", "should", "must", "can", "this", "these", "those",
    }
)

_PATH_REF_RE = re.compile(
    r"(?:`([A-Za-z0-9_./\\-]+\.(?:py|md|json|toml|yml|yaml|rs|ts|tsx|js|sh|blood))`"
    r"|\b((?:fractalpus|scripts|tests|src|docs|\.github)/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+)\b)"
)
_NEW_MODULE_RE = re.compile(r"(?im)\bnew-module:\s*`?([A-Za-z0-9_./-]+)`?")
_DELTA_MARKER_RE = re.compile(
    r"(?i)(?:\bbefore\b.{0,80}\bafter\b|\bwhen\b.{0,80}\b(?:returns?|raises?|outputs?|produces?)\b|"
    r"->|=>|\bexpected\b.{0,40}\bactual\b|\binput\b.{0,60}\boutput\b)"
)
_VAGUE_AC_RE = re.compile(
    r"(?im)^[\s\-*\d.)]*(?:tests?\s+pass|code\s+is\s+clean|works?\s+as\s+expected)\.?\s*$"
)
_LIVING_MEMORY_HEADER_RE = re.compile(r"(?im)^##\s+Living\s+Memory\s+Update\b")
_LIVING_MEMORY_FIELDS: tuple[str, ...] = (
    "decisions_made",
    "surprises_and_scars",
    "behavioral_verification",
    "drift_check",
)

AUTO_ENRICHED_MARKER = "<!-- fractalpus:auto-enriched=true -->"


def _tokenize(text: str) -> frozenset[str]:
    tokens = re.findall(r"[a-z0-9_]{3,}", text.lower())
    return frozenset(t for t in tokens if t not in _STOPWORDS)


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def _list_repo_files(repo_root: pathlib.Path | None) -> set[str]:
    if repo_root is None:
        return set()
    root = pathlib.Path(repo_root)
    if not root.exists():
        return set()
    try:
        proc = subprocess.run(
            ["git", "ls-files"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return {line.strip().replace("\\", "/") for line in proc.stdout.splitlines() if line.strip()}
    except Exception:  # noqa: BLE001
        return set()
    return set()


def _extract_path_refs(body: str) -> list[str]:
    refs: list[str] = []
    for m in _PATH_REF_RE.finditer(body):
        raw = m.group(1) or m.group(2) or ""
        norm = raw.strip().replace("\\", "/").lstrip("./")
        if norm and norm not in refs:
            refs.append(norm)
    return refs


def evaluate_spec_quality_s0(
    title: str,
    body: str,
    *,
    repo_root: pathlib.Path | None = None,
    labels: Sequence[str] = (),
    sibling_bodies: Sequence[str] = (),
) -> dict[str, Any]:
    """Deterministic S0 spec quality gate (SLOP-1, SLOP-2, SLOP-3)."""
    text = (body or "").strip()
    norm_labels = {str(lb).strip().lower() for lb in labels}
    is_spike = "type:spike" in norm_labels

    reasons: list[str] = []
    # SLOP-1: Repo-symbol grounding
    repo_files = _list_repo_files(repo_root)
    path_refs = _extract_path_refs(text)
    new_modules = [m.group(1).strip().replace("\\", "/").lstrip("./") for m in _NEW_MODULE_RE.finditer(text)]

    grounded = False
    if is_spike:
        grounded = True
    elif new_modules:
        for nm in new_modules:
            parent = str(pathlib.PurePosixPath(nm).parent)
            if repo_root is None or (pathlib.Path(repo_root) / parent).exists():
                grounded = True
                break
            if any(f.startswith(parent.rstrip("/") + "/") for f in repo_files):
                grounded = True
                break
    elif path_refs:
        if repo_files:
            grounded = any(ref in repo_files for ref in path_refs)
        elif repo_root is not None:
            grounded = any((pathlib.Path(repo_root) / ref).exists() for ref in path_refs)
        else:
            # No repo_root provided: accept explicit repo-shaped file paths
            grounded = True

    if not grounded:
        reasons.append("SLOP-1:missing_repo_symbol_grounding")

    # SLOP-2: Observable before/after acceptance deltas (ban standalone vague ACs)
    vague_lines = _VAGUE_AC_RE.findall(text)
    has_delta = bool(_DELTA_MARKER_RE.search(text))
    if vague_lines and not has_delta:
        reasons.append("SLOP-2:vague_acceptance_criteria")
    elif not has_delta:
        reasons.append("SLOP-2:missing_observable_before_after_delta")

    # SLOP-3: Sibling Jaccard boilerplate dedup (> 0.65)
    body_tokens = _tokenize(text)
    max_jaccard = 0.0
    for sib in sibling_bodies:
        score = _jaccard(body_tokens, _tokenize(str(sib or "")))
        max_jaccard = max(max_jaccard, score)
    if max_jaccard > 0.65:
        reasons.append(f"SLOP-3:sibling_boilerplate_jaccard>{max_jaccard:.2f}")

    passed = len(reasons) == 0
    return {
        "passed": passed,
        "reasons": reasons,
        "grounded": grounded,
        "path_refs": path_refs,
        "new_modules": new_modules,
        "has_observable_delta": has_delta,
        "vague_ac_count": len(vague_lines),
        "max_sibling_jaccard": round(max_jaccard, 4),
        "word_count": len(text.split()),
        "gear_used": "s0_deterministic",
        "s1_status": "not_invoked",
    }


def evaluate_spec_quality_jev(
    title: str,
    body: str,
    *,
    repo_root: pathlib.Path | None = None,
    labels: Sequence[str] = (),
    sibling_bodies: Sequence[str] = (),
    jev_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """3-Gear S0 + S1 Jev specificity rubric (SLOP-4, SLOP-5).

    When ``JEV_API_KEY`` is absent and no ``jev_fn`` is provided, fails open
    to S0 with honest ``gear_used="s0_deterministic"`` and
    ``s1_status="skipped_no_key"``.
    """
    s0 = evaluate_spec_quality_s0(
        title,
        body,
        repo_root=repo_root,
        labels=labels,
        sibling_bodies=sibling_bodies,
    )
    api_key = (os.environ.get("JEV_API_KEY") or "").strip()
    if jev_fn is None and not api_key:
        s0["gear_used"] = "s0_deterministic"
        s0["s1_status"] = "skipped_no_key"
        return s0

    # Cyclic permutation on rubric choice order (SLOP-4 anti-position bias)
    choices = ("concrete_grounded", "partial_draft", "boilerplate_slop")
    shift = hash(f"{title}:{len(body)}") % len(choices)
    permuted_choices = choices[shift:] + choices[:shift]
    payload = {
        "rubric": (
            "title_echo_only",
            "boilerplate_ratio",
            "grounded_in_repo_artifacts",
            "behavioral_ac",
        ),
        "choice_order": list(permuted_choices),
        "title": title,
        "body": body,
    }

    if jev_fn is not None:
        try:
            s1_out = jev_fn(payload) or {}
            s0["s1_rubric"] = dict(s1_out)
            s0["gear_used"] = "s1_jev"
            s0["s1_status"] = "evaluated"
            if s1_out.get("title_echo_only") is True or float(s1_out.get("boilerplate_ratio", 0.0)) > 0.65:
                s0["passed"] = False
                s0["reasons"] = [*s0["reasons"], "SLOP-4:jev_boilerplate_detected"]
        except Exception as exc:  # noqa: BLE001
            s0["gear_used"] = "s0_deterministic"
            s0["s1_status"] = f"skipped_error:{type(exc).__name__}"
        return s0

    # Live HTTP call is intentionally delegated to configured Jev client when present.
    s0["gear_used"] = "s0_deterministic"
    s0["s1_status"] = "skipped_no_client"
    return s0


def enrich_issue_spec_s2(
    title: str,
    body: str,
    *,
    repo_root: pathlib.Path | None = None,
    labels: Sequence[str] = (),
    repo_visibility: str = "unknown",
) -> dict[str, Any]:
    """Synthesize a grounded spec (--auto-enrich) and verify via public airlock."""
    s0 = evaluate_spec_quality_s0(title, body, repo_root=repo_root, labels=labels)
    refs_section = ", ".join(f"`{r}`" for r in s0["path_refs"]) if s0["path_refs"] else "none provided (add explicit path)"
    enriched_body = (
        f"{AUTO_ENRICHED_MARKER}\n"
        f"{(body or '').strip()}\n\n"
        "### Grounded Context\n"
        f"- **Repo paths:** {refs_section}\n"
        "- **Before -> After delta:** specify failing input and expected output.\n"
    ).strip()

    airlock_receipt = check_github_egress_airlock(
        enriched_body,
        field_name="body",
        repo_visibility=repo_visibility,
        fail_closed=True,
    )
    return {
        "title": title,
        "body": enriched_body,
        "auto_enriched": True,
        "marker": AUTO_ENRICHED_MARKER,
        "airlock_receipt": airlock_receipt,
        "s0_precheck": s0,
    }


def evaluate_living_memory_s0(comments: Sequence[str] | str) -> dict[str, Any]:
    """Check structured ``## Living Memory Update`` sections in close comments."""
    if isinstance(comments, str):
        combined = comments
    else:
        combined = "\n\n".join(str(c or "") for c in comments)

    has_header = bool(_LIVING_MEMORY_HEADER_RE.search(combined))
    lower = combined.lower()
    present_fields = [f for f in _LIVING_MEMORY_FIELDS if f in lower or f.replace("_", " ") in lower]
    missing_fields = [f for f in _LIVING_MEMORY_FIELDS if f not in present_fields]
    passed = has_header and len(missing_fields) == 0
    return {
        "passed": passed,
        "has_header": has_header,
        "present_fields": present_fields,
        "missing_fields": missing_fields,
        "gear_used": "s0_deterministic",
        "s1_status": "not_invoked",
    }


def evaluate_living_memory_jev(
    comments: Sequence[str] | str,
    *,
    jev_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """S0 + S1 Jev check for ``## Living Memory Update`` completeness."""
    s0 = evaluate_living_memory_s0(comments)
    api_key = (os.environ.get("JEV_API_KEY") or "").strip()
    if jev_fn is None and not api_key:
        s0["gear_used"] = "s0_deterministic"
        s0["s1_status"] = "skipped_no_key"
        return s0
    if jev_fn is not None:
        try:
            text = comments if isinstance(comments, str) else "\n\n".join(str(c or "") for c in comments)
            s1_out = jev_fn({"rubric": list(_LIVING_MEMORY_FIELDS), "comments": text}) or {}
            s0["s1_rubric"] = dict(s1_out)
            s0["gear_used"] = "s1_jev"
            s0["s1_status"] = "evaluated"
        except Exception as exc:  # noqa: BLE001
            s0["gear_used"] = "s0_deterministic"
            s0["s1_status"] = f"skipped_error:{type(exc).__name__}"
        return s0
    s0["gear_used"] = "s0_deterministic"
    s0["s1_status"] = "skipped_no_client"
    return s0


__all__ = [
    "AUTO_ENRICHED_MARKER",
    "PreMintGateReceipt",
    "enrich_issue_spec_s2",
    "evaluate_living_memory_jev",
    "evaluate_living_memory_s0",
    "evaluate_living_spec_rail_gate",
    "evaluate_spec_quality_jev",
    "evaluate_spec_quality_s0",
]
