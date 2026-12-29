"""Drop-in Go polyglot stack adapter cell."""

from __future__ import annotations

from fractalpus.onboarding_cells.adapters import (
    PolyglotStackDetection,
    RepoFileIndex,
    register_stack_adapter_cell,
)


@register_stack_adapter_cell("go", display_name="Go", priority=40)
def detect_go(index: RepoFileIndex) -> PolyglotStackDetection | None:
    """Detect Go repositories from ``go.mod`` / ``go.work`` and ``.go`` files."""
    go_mods = index.find_files_named("go.mod")
    go_works = index.find_files_named("go.work")
    go_sums = index.find_files_named("go.sum")
    go_count = index.ext_count(".go")

    manifests = go_mods + go_works + go_sums
    if not manifests and go_count == 0:
        return None

    evidence = manifests[:5] if manifests else index.files_with_ext(".go", limit=5)
    confidence = 0.98 if (go_mods or go_works) else (0.90 if manifests else 0.74)

    tools = ["go", "gofmt"]
    if index.find_files_named(".golangci.yml") or index.find_files_named(".golangci.yaml"):
        tools.append("golangci-lint")
        lint_cmds = ["go vet ./...", "golangci-lint run"]
    else:
        lint_cmds = ["go vet ./..."]

    return PolyglotStackDetection(
        stack_id="go",
        display_name="Go",
        confidence=confidence,
        detected_tools=tools,
        test_commands=["go test ./..."],
        lint_commands=lint_cmds,
        build_commands=["go build ./..."],
        marker_evidence=evidence[:5],
        source="onboarding_cell:go_cell",
    )
