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
        "",
        "## Principles",
    ]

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
