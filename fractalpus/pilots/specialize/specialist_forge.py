"""Autonomic specialist forge + chained unhollow -> specialize -> shatter portal.

Generates strictly scoped specialist role/organ specs and enforces fail-closed
disjoint write-glob validation so parallel waves never collide on shared files.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from fractalpus.pilots.unhollow.unhollow_engine import (
    DEFAULT_SKIP_DIRS,
    RipUnifyAction,
    UnhollowEngine,
    UnhollowReport,
)


@dataclass(frozen=True)
class GlobOverlap:
    """Deterministic record of an overlapping write-glob pair between two specs."""

    left_specialist: str
    left_glob: str
    right_specialist: str
    right_glob: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "left_specialist": self.left_specialist,
            "left_glob": self.left_glob,
            "right_specialist": self.right_specialist,
            "right_glob": self.right_glob,
            "reason": self.reason,
        }


class OverlapViolationError(ValueError):
    """Raised fail-closed when two specialist specs claim overlapping write globs."""

    def __init__(self, overlaps: Sequence[GlobOverlap]) -> None:
        self.overlaps = list(overlaps)
        summary = "; ".join(
            f"{o.left_specialist}({o.left_glob}) <-> {o.right_specialist}({o.right_glob}): {o.reason}"
            for o in self.overlaps
        )
        super().__init__(f"Fail-closed disjoint write-glob violation: {summary}")


@dataclass(frozen=True)
class SpecialistSpec:
    """Strictly scoped role/organ specialist specification."""

    specialist_id: str
    role: str
    domain: str
    objective: str
    write_globs: tuple[str, ...]
    read_globs: tuple[str, ...] = field(default_factory=tuple)
    actions: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "specialist_id": self.specialist_id,
            "role": self.role,
            "domain": self.domain,
            "objective": self.objective,
            "write_globs": list(self.write_globs),
            "read_globs": list(self.read_globs),
            "actions": list(self.actions),
        }


@dataclass(frozen=True)
class ShatterSlice:
    """Disjoint execution slice emitted by the shatter stage of the chained portal."""

    slice_id: str
    specialist_id: str
    role: str
    write_globs: tuple[str, ...]
    actions: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "slice_id": self.slice_id,
            "specialist_id": self.specialist_id,
            "role": self.role,
            "write_globs": list(self.write_globs),
            "actions": list(self.actions),
        }


@dataclass
class ChainedPortalPlan:
    """Output of the chained unhollow -> specialize -> shatter portal."""

    root: str
    unhollow_report: UnhollowReport
    specialists: list[SpecialistSpec]
    shatter_slices: list[ShatterSlice]
    disjoint_verified: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "disjoint_verified": self.disjoint_verified,
            "unhollow_summary": {
                "scanned_files": self.unhollow_report.scanned_files,
                "hollow_stubs": len(self.unhollow_report.hollow_stubs),
                "zero_caller_modules": len(self.unhollow_report.zero_caller_modules),
                "duplicate_implementations": len(self.unhollow_report.duplicate_implementations),
                "rip_unify_actions": len(self.unhollow_report.rip_unify_plan),
            },
            "specialists": [s.to_dict() for s in self.specialists],
            "shatter_slices": [sl.to_dict() for sl in self.shatter_slices],
        }


def _normalize_glob(pattern: str) -> str:
    cleaned = pattern.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    while "//" in cleaned:
        cleaned = cleaned.replace("//", "/")
    return cleaned.rstrip("/")


def _has_wildcard(seg: str) -> bool:
    return any(ch in seg for ch in ("*", "?", "["))


def _static_prefix_parts(glob_pat: str) -> list[str]:
    parts = glob_pat.split("/")
    prefix: list[str] = []
    for part in parts:
        if part == "**" or _has_wildcard(part):
            break
        prefix.append(part)
    return prefix


def _globs_overlap(left: str, right: str) -> str | None:
    """Conservative, deterministic overlap check between two normalized POSIX globs."""
    a = _normalize_glob(left)
    b = _normalize_glob(right)
    if not a or not b:
        return "empty_glob"
    if a == b:
        return "exact_match"
    if fnmatchcase(a, b) or fnmatchcase(b, a):
        return "fnmatch_containment"

    a_parts = a.split("/")
    b_parts = b.split("/")

    # Handle ** recursive globs by checking static prefix containment
    if "**" in a_parts or "**" in b_parts:
        a_pref = _static_prefix_parts(a)
        b_pref = _static_prefix_parts(b)
        min_len = min(len(a_pref), len(b_pref))
        if a_pref[:min_len] == b_pref[:min_len]:
            return "recursive_prefix_overlap"
        return None

    # Same-depth segment-wise compatibility check
    if len(a_parts) != len(b_parts):
        return None

    for seg_a, seg_b in zip(a_parts, b_parts):
        if seg_a == seg_b:
            continue
        if _has_wildcard(seg_a) or _has_wildcard(seg_b):
            if fnmatchcase(seg_a, seg_b) or fnmatchcase(seg_b, seg_a):
                continue
            # Two wildcards in the same directory segment can intersect (e.g. a_*.py and *_b.py)
            if _has_wildcard(seg_a) and _has_wildcard(seg_b):
                return "wildcard_segment_intersection"
            return None
        return None

    return "segment_overlap"


def validate_disjoint_globs(
    specs: Sequence[SpecialistSpec],
    *,
    raise_on_violation: bool = True,
) -> list[GlobOverlap]:
    """Validate that no two specialist specs claim overlapping write globs."""
    overlaps: list[GlobOverlap] = []
    n = len(specs)
    for i in range(n):
        left_spec = specs[i]
        for j in range(i + 1, n):
            right_spec = specs[j]
            for lg in left_spec.write_globs:
                for rg in right_spec.write_globs:
                    reason = _globs_overlap(lg, rg)
                    if reason is not None:
                        overlaps.append(
                            GlobOverlap(
                                left_specialist=left_spec.specialist_id,
                                left_glob=lg,
                                right_specialist=right_spec.specialist_id,
                                right_glob=rg,
                                reason=reason,
                            )
                        )
    overlaps.sort(
        key=lambda o: (o.left_specialist, o.left_glob, o.right_specialist, o.right_glob)
    )
    if overlaps and raise_on_violation:
        raise OverlapViolationError(overlaps)
    return overlaps


class SpecialistForge:
    """Autonomic forge that synthesizes strictly disjoint specialist specs."""

    def forge_from_actions(
        self,
        actions: Sequence[RipUnifyAction],
    ) -> list[SpecialistSpec]:
        """Group rip/unify actions into strictly disjoint per-file/component specialists."""
        # Partition files into connected components so multi-file UNIFY_DUPLICATE actions
        # never split a shared file across two specialists.
        parent: dict[str, str] = {}

        def _find(x: str) -> str:
            while parent.get(x, x) != x:
                parent[x] = parent.get(parent[x], parent[x])
                x = parent[x]
            return x

        def _union(x: str, y: str) -> None:
            rx, ry = _find(x), _find(y)
            if rx != ry:
                if rx < ry:
                    parent[ry] = rx
                else:
                    parent[rx] = ry

        file_actions: dict[str, list[RipUnifyAction]] = defaultdict(list)
        for act in actions:
            norm_files = sorted({_normalize_glob(f) for f in act.target_files if f})
            if not norm_files:
                continue
            first = norm_files[0]
            parent.setdefault(first, first)
            for nf in norm_files[1:]:
                parent.setdefault(nf, nf)
                _union(first, nf)
            file_actions[first].append(act)

        components: dict[str, set[str]] = defaultdict(set)
        for f in sorted(parent.keys()):
            components[_find(f)].add(f)

        comp_actions: dict[str, list[RipUnifyAction]] = defaultdict(list)
        for f, acts in file_actions.items():
            comp_actions[_find(f)].extend(acts)

        specs: list[SpecialistSpec] = []
        for idx, root_file in enumerate(sorted(components.keys()), start=1):
            files = tuple(sorted(components[root_file]))
            acts = comp_actions[root_file]
            kinds = sorted({a.action_kind for a in acts})
            if "UNIFY_DUPLICATE" in kinds:
                role = "dedup-unifier"
            elif "RIP_SHELFWARE" in kinds:
                role = "shelfware-reaper"
            else:
                role = "unhollow-surgeon"

            domain = root_file.split("/")[0] if "/" in root_file else "root"
            spec_id = f"spec-{idx:02d}-{role}-{domain}"
            objective = (
                f"Execute {', '.join(kinds)} across {len(files)} disjoint file(s): "
                f"{', '.join(files)}"
            )
            action_summaries = tuple(
                f"{a.action_kind}:{','.join(a.symbols)}" for a in acts
            )
            specs.append(
                SpecialistSpec(
                    specialist_id=spec_id,
                    role=role,
                    domain=domain,
                    objective=objective,
                    write_globs=files,
                    read_globs=files,
                    actions=action_summaries,
                )
            )

        validate_disjoint_globs(specs, raise_on_violation=True)
        return specs

    def shatter(self, specs: Sequence[SpecialistSpec]) -> list[ShatterSlice]:
        """Validate disjointness fail-closed and emit parallel shatter slices."""
        validate_disjoint_globs(specs, raise_on_violation=True)
        return [
            ShatterSlice(
                slice_id=f"slice-{idx:02d}-{spec.specialist_id}",
                specialist_id=spec.specialist_id,
                role=spec.role,
                write_globs=spec.write_globs,
                actions=spec.actions,
            )
            for idx, spec in enumerate(specs, start=1)
        ]


def run_unhollow_specialize_shatter(
    root: str | Path,
    *,
    skip_dirs: frozenset[str] = DEFAULT_SKIP_DIRS,
    duplicate_threshold: float = 0.85,
) -> ChainedPortalPlan:
    """Run the chained unhollow -> specialize -> shatter portal end-to-end."""
    engine = UnhollowEngine(
        skip_dirs=skip_dirs,
        duplicate_threshold=duplicate_threshold,
    )
    report = engine.scan(root)
    forge = SpecialistForge()
    specs = forge.forge_from_actions(report.rip_unify_plan)
    slices = forge.shatter(specs)
    return ChainedPortalPlan(
        root=str(Path(root).resolve()),
        unhollow_report=report,
        specialists=specs,
        shatter_slices=slices,
        disjoint_verified=True,
    )
