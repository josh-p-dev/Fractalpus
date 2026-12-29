"""Drop-in Blood polyglot stack adapter cell."""

from __future__ import annotations

from fractalpus.onboarding_cells.adapters import (
    PolyglotStackDetection,
    RepoFileIndex,
    register_stack_adapter_cell,
)


@register_stack_adapter_cell("blood", display_name="Blood", priority=50)
def detect_blood(index: RepoFileIndex) -> PolyglotStackDetection | None:
    """Detect Blood repositories from ``package.blood``, ``workspace.blood``, ``blood.toml``, or ``*.blood``."""
    pkg_blood = index.find_files_named("package.blood")
    ws_blood = index.find_files_named("workspace.blood")
    blood_tomls = index.find_files_named("blood.toml")
    blood_count = index.ext_count(".blood")

    manifests = pkg_blood + ws_blood + blood_tomls
    if not manifests and blood_count == 0:
        return None

    evidence = manifests[:5] if manifests else index.files_with_ext(".blood", limit=5)
    confidence = 0.98 if manifests else 0.78

    return PolyglotStackDetection(
        stack_id="blood",
        display_name="Blood",
        confidence=confidence,
        detected_tools=["blood", "fractalpus-blood"],
        test_commands=["blood test"],
        lint_commands=["blood check"],
        build_commands=["blood build"],
        marker_evidence=evidence[:5],
        source="onboarding_cell:blood_cell",
    )
