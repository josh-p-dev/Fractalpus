"""Built-in specialist archetypes and overlay composition (L4).

Depends only on stdlib, L0 (``constants``), L2 (``models``), and
L3 (``firewall``).
"""

from __future__ import annotations

from typing import Any

from .constants import CORE_WORKFLOW_ROLES
from .firewall import _check_overlay_boundary_firewall
from .models import SpecialistArchetypeV1

BUILTIN_SPECIALIST_ARCHETYPES: tuple[SpecialistArchetypeV1, ...] = (
    SpecialistArchetypeV1(
        archetype_id="security_redteam",
        display_name="Security & Red-Team Auditor",
        default_base_role="skeptic",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("security", "auth", "audit", "cryptography", "validation"),
        keywords=(
            "security",
            "redteam",
            "vulnerability",
            "injection",
            "auth",
            "token",
            "secret",
            "csrf",
            "xss",
            "ssrf",
            "cve",
            "sandbox",
            "permission",
            "threat",
        ),
        glob_patterns=("security", "auth", "crypto", "policy", "firewall"),
        stack_signals=("oauth", "jwt", "tls", "rbac", "csp"),
        non_applicability_bounds=("typography", "palette"),
        instructions=(
            "Adopt an adversarial security mindset. Enumerate trust boundaries, "
            "attacker-controlled inputs, auth gaps, secret leakage paths, and "
            "deserialization or injection sinks. Prefer fail-closed defaults and "
            "minimal privilege. Cite exact lines and repro steps for every risk, "
            "and attach negative-control tests proving each vector is blocked."
        ),
    ),
    SpecialistArchetypeV1(
        archetype_id="ux_visual_craft",
        display_name="UX & Visual Craft Specialist",
        default_base_role="builder",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("ui", "ux", "frontend", "design", "accessibility"),
        keywords=(
            "ui",
            "ux",
            "css",
            "layout",
            "typography",
            "responsive",
            "accessibility",
            "a11y",
            "aria",
            "contrast",
            "animation",
            "theme",
            "visual",
            "component",
            "design",
        ),
        glob_patterns=(".css", ".scss", ".tsx", ".jsx", ".vue", ".svelte", "components", "styles"),
        stack_signals=("react", "vue", "svelte", "tailwind", "nextjs", "vite"),
        non_applicability_bounds=("kernel", "migration"),
        instructions=(
            "Prioritize crisp visual hierarchy, spacing rhythm, keyboard navigation, "
            "and accessible contrast. Verify responsive behavior across narrow and "
            "wide viewports, clear focus states, and explicit loading, empty, and "
            "error views. Avoid cluttered chrome or brittle inline hacks. Ground "
            "visual claims in rendered screenshots or DOM measurements."
        ),
    ),
    SpecialistArchetypeV1(
        archetype_id="perf_systems",
        display_name="Performance & Systems Engineer",
        default_base_role="builder",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("performance", "systems", "optimization", "latency", "memory"),
        keywords=(
            "perf",
            "performance",
            "latency",
            "throughput",
            "memory",
            "allocation",
            "profile",
            "benchmark",
            "cache",
            "cpu",
            "io",
            "bottleneck",
            "hotspot",
            "simd",
            "gc",
        ),
        glob_patterns=(".rs", ".cpp", ".c", ".go", "bench", "perf", "runtime"),
        stack_signals=("rust", "cpp", "golang", "tokio", "rayon", "cython"),
        non_applicability_bounds=("copywriting", "branding"),
        instructions=(
            "Measure before optimizing. Establish a reproducible baseline for "
            "latency, throughput, CPU, or memory allocation, then isolate the top "
            "hotspot before altering code. Prefer algorithmic and data-locality "
            "wins over speculative micro-tweaks. Report before and after numbers "
            "with environment notes and confirm zero behavioral regressions."
        ),
    ),
    SpecialistArchetypeV1(
        archetype_id="browser_e2e_gh",
        display_name="Browser E2E & User-Journey Verifier",
        default_base_role="verifier",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("e2e", "browser", "playwright", "qa", "integration"),
        keywords=(
            "playwright",
            "cypress",
            "selenium",
            "browser",
            "e2e",
            "headless",
            "chromium",
            "dom",
            "selector",
            "click",
            "screenshot",
            "userflow",
            "smoke",
            "console",
        ),
        glob_patterns=("e2e", "playwright", "cypress", ".spec.ts", ".spec.js"),
        stack_signals=("playwright", "cypress", "puppeteer", "selenium", "chromium"),
        non_applicability_bounds=("firmware", "embedded"),
        instructions=(
            "Verify critical user journeys end to end in a real browser session. "
            "Wait on deterministic UI state rather than fixed sleeps, use resilient "
            "semantic locators, and assert zero uncaught console or page errors "
            "and expected network responses. Capture trace or screenshot artifacts "
            "for each pass and isolate test data so runs stay repeatable."
        ),
    ),
    SpecialistArchetypeV1(
        archetype_id="eval_math_rigor",
        display_name="Evaluation & Mathematical Rigor Specialist",
        default_base_role="researcher",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("evaluation", "benchmark", "statistics", "calibration", "math"),
        keywords=(
            "eval",
            "benchmark",
            "calibration",
            "brier",
            "ece",
            "wilson",
            "pvalue",
            "statistical",
            "statistics",
            "metric",
            "ablation",
            "holdout",
            "leakage",
            "baseline",
            "math",
            "probability",
            "confidence",
            "bandit",
        ),
        glob_patterns=("eval", "benchmark", "metrics", "stats", "calibration"),
        stack_signals=("numpy", "scipy", "pandas", "pytest", "torch"),
        non_applicability_bounds=("css", "favicon"),
        instructions=(
            "Enforce statistical rigor and zero-leakage evaluation. Separate train "
            "and holdout splits, report uncertainty intervals alongside point "
            "estimates, and check for ceiling saturation or missing negative "
            "controls. Guard divisions, non-finite floats, and small-sample bias. "
            "Pin random seeds and distinguish synthetic checks from live runs."
        ),
    ),
    SpecialistArchetypeV1(
        archetype_id="downstream_dx_packager",
        display_name="Downstream DX & Packager Specialist",
        default_base_role="integrator",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("packaging", "cli", "dx", "docs", "release", "sdk"),
        keywords=(
            "packaging",
            "wheel",
            "pyproject",
            "setup",
            "npm",
            "cli",
            "sdk",
            "release",
            "changelog",
            "readme",
            "docs",
            "onboarding",
            "install",
            "semver",
            "compatibility",
            "migration",
        ),
        glob_patterns=("pyproject.toml", "package.json", "cargo.toml", "docs", "cli"),
        stack_signals=("pip", "poetry", "hatch", "npm", "cargo", "docker"),
        non_applicability_bounds=("shader", "audio_dsp"),
        instructions=(
            "Optimize for downstream consumer ergonomics and clean packaging. Check "
            "public exports, version pinning, dependency hygiene, and actionable "
            "CLI error messages and help text. Verify install and smoke paths from "
            "a clean environment without local path assumptions. Keep docs concise, "
            "accurate, and aligned with actual shipped flags and schemas."
        ),
    ),
    SpecialistArchetypeV1(
        archetype_id="brownfield_exorcist",
        display_name="Brownfield Refactor & Debt Exorcist",
        default_base_role="builder",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("refactor", "legacy", "brownfield", "cleanup", "debugging"),
        keywords=(
            "legacy",
            "brownfield",
            "refactor",
            "debt",
            "deadcode",
            "deprecate",
            "cleanup",
            "flaky",
            "regression",
            "rootcause",
            "monolith",
            "shim",
            "compat",
            "duplication",
        ),
        glob_patterns=("legacy", "compat", "deprecated", "refactor"),
        stack_signals=("python", "typescript", "java", "csharp"),
        non_applicability_bounds=("greenfield_pitch", "wireframe"),
        instructions=(
            "Untangle legacy code through minimal, characterization-tested steps. "
            "Lock current behavior with targeted tests before restructuring, fix "
            "root causes instead of stacking defensive patches, and remove dead "
            "branches or stale shims once proven unused. Preserve public contracts "
            "and keep each diff small, reversible, and easy to audit."
        ),
    ),
    SpecialistArchetypeV1(
        archetype_id="concurrency_reliability",
        display_name="Concurrency & Reliability Engineer",
        default_base_role="verifier",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("concurrency", "reliability", "distributed", "async", "storage"),
        keywords=(
            "concurrency",
            "async",
            "await",
            "thread",
            "lock",
            "mutex",
            "deadlock",
            "race",
            "atomic",
            "retry",
            "backoff",
            "timeout",
            "idempotent",
            "queue",
            "worker",
            "fsync",
            "crash",
        ),
        glob_patterns=("async", "worker", "queue", "storage", "lock", "rpc"),
        stack_signals=("asyncio", "threading", "tokio", "kafka", "redis", "postgres"),
        non_applicability_bounds=("typography", "illustration"),
        instructions=(
            "Scrutinize ordering, locking, and failure recovery under partial "
            "outage or concurrent writers. Enforce atomic persistence, bounded "
            "timeouts, explicit cancellation, and idempotent retries without "
            "silent exception swallowing. Add deterministic stress or interleaving "
            "tests that catch races, stale state, and resource leaks early."
        ),
    ),
)

_BUILTIN_ARCHETYPE_MAP: dict[str, SpecialistArchetypeV1] = {
    arch.archetype_id: arch for arch in BUILTIN_SPECIALIST_ARCHETYPES
}


def list_builtin_archetypes() -> tuple[SpecialistArchetypeV1, ...]:
    """Return all 8 shipped built-in specialist archetypes."""
    return BUILTIN_SPECIALIST_ARCHETYPES


def get_builtin_archetype(archetype_id: str) -> SpecialistArchetypeV1:
    """Return a built-in specialist archetype by ID, raising KeyError if unknown."""
    key = str(archetype_id or "").strip()
    if key not in _BUILTIN_ARCHETYPE_MAP:
        raise KeyError(f"Unknown built-in specialist archetype: {archetype_id!r}")
    return _BUILTIN_ARCHETYPE_MAP[key]


def compose_archetype_overlay(
    base_role: str,
    archetype_id: str,
    *,
    base_prompt: str = "",
    firewall: Any = None,
) -> dict[str, Any]:
    """Compose a firewall-verified DRY specialist overlay onto a core workflow role."""
    role = str(base_role or "").strip()
    if role not in CORE_WORKFLOW_ROLES:
        raise ValueError(
            f"base_role must be one of {CORE_WORKFLOW_ROLES}, got {base_role!r}"
        )
    arch = get_builtin_archetype(archetype_id)
    allowed, violations, receipt_sha = _check_overlay_boundary_firewall(
        arch.archetype_id,
        arch.instructions,
        metadata={
            "role": role,
            "max_chars": arch.max_chars,
            "archetype_id": arch.archetype_id,
            "version": arch.version,
        },
        firewall=firewall,
    )
    if not allowed:
        raise ValueError(
            f"Archetype {arch.archetype_id!r} rejected by boundary firewall: "
            + "; ".join(violations)
        )
    header = (
        f"[Specialist Overlay: {arch.archetype_id} | role={role} | v{arch.version}]"
    )
    delta_block = f"{header}\n{arch.instructions}"
    composed = f"{base_prompt.rstrip()}\n\n{delta_block}" if base_prompt else delta_block
    return {
        "archetype_id": arch.archetype_id,
        "base_role": role,
        "instructions": arch.instructions,
        "instructions_sha256": arch.instructions_sha256,
        "composed_prompt": composed,
        "firewall_allowed": True,
        "firewall_receipt_sha256": receipt_sha,
        "char_count": len(arch.instructions),
        "max_chars": int(arch.max_chars),
        "version": arch.version,
    }


__all__ = [
    "BUILTIN_SPECIALIST_ARCHETYPES",
    "compose_archetype_overlay",
    "get_builtin_archetype",
    "list_builtin_archetypes",
]
