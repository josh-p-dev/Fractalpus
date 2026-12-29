"""Drop-in Rust polyglot stack adapter cell."""

from __future__ import annotations

from fractalpus.onboarding_cells.adapters import (
    PolyglotStackDetection,
    RepoFileIndex,
    register_stack_adapter_cell,
)


@register_stack_adapter_cell("rust", display_name="Rust", priority=20)
def detect_rust(index: RepoFileIndex) -> PolyglotStackDetection | None:
    """Detect Rust repositories from Cargo manifests and ``.rs`` source files."""
    cargo_tomls = index.find_files_named("Cargo.toml")
    cargo_locks = index.find_files_named("Cargo.lock")
    toolchains = index.find_files_named("rust-toolchain.toml") + index.find_files_named("rust-toolchain")
    rs_count = index.ext_count(".rs")

    manifests = cargo_tomls + cargo_locks + toolchains
    if not manifests and rs_count == 0:
        return None

    evidence = manifests[:5] if manifests else index.files_with_ext(".rs", limit=5)
    confidence = 0.98 if cargo_tomls else (0.90 if manifests else 0.74)

    cargo_text = index.read_text_safe(cargo_tomls[0]) if cargo_tomls else ""
    is_workspace = "[workspace]" in cargo_text

    tools = ["cargo", "rustc", "clippy", "rustfmt"]
    test_cmds = ["cargo test --workspace" if is_workspace else "cargo test"]
    lint_cmds = [
        "cargo clippy --all-targets" if not is_workspace else "cargo clippy --workspace --all-targets",
        "cargo fmt --check",
    ]
    build_cmds = ["cargo check --workspace" if is_workspace else "cargo check", "cargo build"]

    return PolyglotStackDetection(
        stack_id="rust",
        display_name="Rust",
        confidence=confidence,
        detected_tools=tools,
        test_commands=test_cmds,
        lint_commands=lint_cmds,
        build_commands=build_cmds,
        marker_evidence=evidence[:5],
        source="onboarding_cell:rust_cell",
    )
