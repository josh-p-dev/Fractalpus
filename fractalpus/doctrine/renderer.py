"""Deterministic markdown renderer for Fractalpus Living Doctrine."""

from __future__ import annotations

from .schema import DoctrineRegistryV1


def render_doctrine_markdown(registry: DoctrineRegistryV1) -> str:
    """Render ``DoctrineRegistryV1`` to the canonical ``docs/DOCTRINE.md`` format."""
    cov = registry.coverage_receipt
    lines: list[str] = [
        f"# Fractalpus Living Doctrine (`{registry.schema_version}`)",
        "",
        "> Deterministically rendered from [`docs/DOCTRINE.json`](DOCTRINE.json) (*Code Generates Prose*).",
        (
            f"> **Zero regex/keyword blacklists.** Semantic judgment lives in hosted "
            f"`{cov.s1_model}` (S1) and uncapped `{cov.s2_model}` (S2)."
        ),
        "",
        f"- **Repo:** `{registry.repo}`",
        f"- **Schema:** `{registry.schema_version}`",
        f"- **Generated:** `{registry.generated_utc}`",
        (
            f"- **Coverage:** `{cov.records_read}/{cov.total_records}` records "
            f"(`truncated_bytes={cov.truncated_bytes}`, `airgap_ok={cov.airgap_ok}`)"
        ),
        f"- **Models:** S1 `{cov.s1_model}` | S2 `{cov.s2_model}`",
    ]

    if registry.temporal_constitution_version or registry.axioms or registry.mechanism_bindings:
        tc_ver = registry.temporal_constitution_version or "TemporalConstitutionV2"
        lines.append(
            f"- **Temporal Constitution:** `{tc_ver}` "
            f"(Layer 1: {len(registry.axioms)} timeless axioms | "
            f"Layer 2: {len(registry.mechanism_bindings)} replaceable substrate bindings)"
        )
        if registry.axioms:
            lines.extend(
                [
                    "",
                    f"## Layer 1 — Timeless Axioms (`{tc_ver}`)",
                    "",
                    "Layer 1 captures founder-anchored `end_ux_invariant` goals free of hardcoded model slugs, latency numbers, context-window sizes, or tool/engine names.",
                    "",
                    "| Axiom | Slug | Title | Authority | Status |",
                    "| --- | --- | --- | --- | --- |",
                ]
            )
            for ax in registry.axioms:
                lines.append(
                    f"| `{ax.get('axiom_id', '')}` | `{ax.get('slug', '')}` | "
                    f"{ax.get('title', '')} | `{ax.get('authority', '')}` | "
                    f"`{ax.get('status', '')}` |"
                )
        if registry.mechanism_bindings:
            lines.extend(
                [
                    "",
                    "## Layer 2 — Mechanism Bindings (Replaceable Substrate Bindings)",
                    "",
                    "Layer 2 binds timeless axioms to today's verified substrate with explicit constraints, supersession triggers, and a bounded 90-day hard expiry.",
                    "",
                    "| Binding | Implements Axioms | Target Organs | Risk Tier | Auto-Apply | Hard Expiry (UTC) |",
                    "| --- | --- | --- | --- | --- | --- |",
                ]
            )
            for binding in registry.mechanism_bindings:
                axioms_str = ", ".join(f"`{a}`" for a in (binding.get("implements_axioms") or ()))
                organs_str = ", ".join(f"`{o}`" for o in (binding.get("target_organs") or ()))
                auto_str = "true" if binding.get("auto_apply_eligible") else "false"
                expiry = (binding.get("reason_and_expiry") or {}).get("hard_expiry_utc", "")
                lines.append(
                    f"| `{binding.get('binding_id', '')}` | {axioms_str} | {organs_str} | "
                    f"`{binding.get('risk_tier', '')}` | `{auto_str}` | `{expiry}` |"
                )

    lines.extend(
        [
            "",
            "## Principles",
        ]
    )

    for principle in registry.principles:
        lines.extend(
            [
                "",
                f"### {principle.doctrine_id} — {principle.title}",
                "",
                (
                    f"- **Slug:** `{principle.slug}` | "
                    f"**Rank:** #{principle.repetition_rank} (`count={principle.repetition_count}`) | "
                    f"**Status:** `{principle.status}`"
                ),
                f"- **Principle:** {principle.principle}",
                f"- **Rejected Anti-Pattern:** {principle.anti_pattern}",
            ]
        )

        if principle.generator_reasoning:
            lines.append(f"- **Generator Reasoning:** {principle.generator_reasoning}")
        if principle.constituent_channel:
            lines.append(f"- **Constituent Channel:** {principle.constituent_channel}")
        if principle.known_flattening_modes:
            lines.append("- **Known Flattening Modes:**")
            for mode in principle.known_flattening_modes:
                lines.append(f"  - {mode}")

        tgd = principle.three_gear_division
        rubric = principle.rubric
        lines.extend(
            [
                "- **3-Gear Division:**",
                f"  - **System-0 (Exact/Formal):** {tgd.system_0}",
                f"  - **System-1 (`{cov.s1_model}`):** {tgd.system_1}",
                f"  - **System-2 (`DeepSeek :floor` / Swarms):** {tgd.system_2}",
                f"- **Audit Question (S1):** {principle.audit_question}",
                "- **Rubric:**",
                f"  - **ALIGNED:** {rubric.aligned}",
                f"  - **VIOLATION:** {rubric.violation}",
                f"  - **ESCALATE:** {rubric.escalate}",
            ]
        )

    return "\n".join(lines) + "\n"


__all__ = ["render_doctrine_markdown"]
