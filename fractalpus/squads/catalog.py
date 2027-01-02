"""Canonical 20-squad speciated catalog and deterministic lane-to-squad matcher.

Pure Python 3.10+ stdlib module. Every built-in squad entry and every repo-local
evolved squad candidate is validated fail-closed through
``_check_overlay_boundary_firewall`` before selection.
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatch
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Mapping, Sequence

from fractalpus.specialization import SpecializationStore, SquadBlueprintV1
from fractalpus.specialization.squads import (
    detect_repo_stack_markers,
    is_squad_compatible_with_repo,
)
from fractalpus.specialization.constants import (
    CORE_WORKFLOW_ROLES,
    _MIN_OVERLAY_CHARS,
)
from fractalpus.specialization.firewall import _check_overlay_boundary_firewall
from fractalpus.squads.personality_chemistry import (
    get_squad_chemistry,
    render_chemistry_overlay,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


__all__ = [
    "SPECIATED_SQUAD_CATALOG",
    "list_speciated_squads",
    "match_lane_to_speciated_squad",
    "resolve_squad_spec_s0_binary",
    "score_catalog_with_s0",
]

_CORE_ROLE_SET: frozenset[str] = frozenset(CORE_WORKFLOW_ROLES)
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_MAX_OVERLAY_CHARS = 800


def _emit_catalog_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.squads.speciation_engine import _emit_squad_decision_effect
    except Exception:
        return None
    return _emit_squad_decision_effect(
        organ_id="fractalpus.squads.catalog",
        action=action,
        consumer_id=consumer_id,
        activation_mechanism=activation_mechanism,
        before=before,
        after=after,
        receipt_id=receipt_id,
        effective=effective,
        ops_dir=ops_dir,
        detail=detail,
    )


@dataclass(frozen=True)
class _CatalogSpec:
    squad_id: str
    display_name: str
    domain_signature: str
    base_role: str
    archetype_id: str
    overlay_id: str
    instructions_delta: str
    verification_invariants: tuple[str, ...]
    extensions: tuple[str, ...] = ()
    filenames: tuple[str, ...] = ()
    path_tokens: tuple[str, ...] = ()
    title_tokens: tuple[str, ...] = ()
    stack_tokens: tuple[str, ...] = ()
    task_families: tuple[str, ...] = ()
    is_specialist_overlay: bool = False
    specialist_role: str = ""


_RAW_CATALOG_SPECS: tuple[_CatalogSpec, ...] = (
    _CatalogSpec(
        squad_id="python-backend-squad",
        display_name="Python Backend Squad",
        domain_signature="python-backend",
        base_role="builder",
        archetype_id="python_backend",
        overlay_id="speciated-python-backend-v1",
        instructions_delta=(
            "Enforce Python 3.10+ type annotations, deterministic stdlib-first modules, "
            "explicit error handling, and clean public API boundaries. Keep functions "
            "focused, avoid hidden global state, and verify syntax with py_compile "
            "plus targeted pytest suites covering happy paths and edge cases."
        ),
        verification_invariants=(
            "python -m py_compile on modified Python modules",
            "pytest on targeted unit and integration tests",
            "no untyped public boundaries or silent exception swallowing",
        ),
        extensions=(".py", ".pyi"),
        filenames=("pyproject.toml", "pytest.ini", "setup.py"),
        path_tokens=("python", "backend", "api", "service", "cli", "fractalpus"),
        title_tokens=("python", "backend", "fastapi", "django", "flask", "pytest", "cli"),
        stack_tokens=("python", "pytest", "fastapi", "django", "flask"),
        task_families=("backend", "python_backend", "api", "cli"),
    ),
    _CatalogSpec(
        squad_id="rust-systems-squad",
        display_name="Rust Systems Squad",
        domain_signature="rust-systems",
        base_role="builder",
        archetype_id="rust_systems",
        overlay_id="speciated-rust-systems-v1",
        instructions_delta=(
            "Write idiomatic safe Rust with explicit Result propagation, zero unwrap "
            "calls in production paths, and clear ownership lifetimes. Avoid unsafe "
            "blocks unless strictly justified with safety invariants, and verify "
            "builds with cargo check, cargo test, and clippy hygiene."
        ),
        verification_invariants=(
            "cargo check passes with zero errors",
            "cargo test passes for affected crates",
            "no unjustified unsafe blocks or production unwrap calls",
        ),
        extensions=(".rs",),
        filenames=("cargo.toml", "cargo.lock"),
        path_tokens=("crates", "rust", "src"),
        title_tokens=("rust", "cargo", "crate", "tokio", "serde", "borrow"),
        stack_tokens=("rust", "cargo", "tokio"),
        task_families=("rust_systems", "systems", "native"),
    ),
    _CatalogSpec(
        squad_id="typescript-react-squad",
        display_name="TypeScript React Squad",
        domain_signature="typescript-react",
        base_role="builder",
        archetype_id="typescript_react",
        overlay_id="speciated-typescript-react-v1",
        instructions_delta=(
            "Maintain strict TypeScript types with zero implicit any, predictable "
            "React state transitions, and clean component boundaries. Guard async "
            "effects against stale closures and race conditions, and verify with "
            "tsc typechecking plus component and unit test suites."
        ),
        verification_invariants=(
            "tsc --noEmit passes with zero type errors",
            "frontend unit and component tests pass",
            "no implicit any or unhandled promise rejections",
        ),
        extensions=(".ts", ".tsx", ".jsx", ".mjs", ".cjs"),
        filenames=("tsconfig.json", "package.json", "vite.config.ts", "next.config.js"),
        path_tokens=("frontend", "web", "components", "pages", "client", "react"),
        title_tokens=("typescript", "react", "nextjs", "vite", "tsx", "frontend", "component"),
        stack_tokens=("typescript", "react", "nextjs", "vite", "node"),
        task_families=("frontend", "typescript_react", "web"),
    ),
    _CatalogSpec(
        squad_id="go-services-squad",
        display_name="Go Services Squad",
        domain_signature="go-services",
        base_role="builder",
        archetype_id="go_services",
        overlay_id="speciated-go-services-v1",
        instructions_delta=(
            "Write idiomatic Go with explicit error wrapping, context.Context "
            "propagation for cancellation and timeouts, and bounded goroutine "
            "lifecycles. Keep interfaces minimal at consumer sites and verify "
            "changes with go test including race detection and go vet."
        ),
        verification_invariants=(
            "go vet passes cleanly",
            "go test -race passes on modified packages",
            "context cancellation and error wrapping enforced",
        ),
        extensions=(".go",),
        filenames=("go.mod", "go.sum"),
        path_tokens=("cmd", "pkg", "internal", "golang"),
        title_tokens=("golang", "go", "grpc", "goroutine", "gin", "echo"),
        stack_tokens=("go", "golang", "grpc"),
        task_families=("go_services", "services", "microservice"),
    ),
    _CatalogSpec(
        squad_id="godot-gdscript-squad",
        display_name="Godot GDScript Squad",
        domain_signature="godot-gdscript",
        base_role="builder",
        archetype_id="godot_gdscript",
        overlay_id="speciated-godot-gdscript-v1",
        instructions_delta=(
            "Author statically typed GDScript 4 scripts with explicit signal "
            "contracts, deterministic _physics_process updates, and clean scene "
            "tree ownership. Avoid brittle node path assumptions, keep .tscn and "
            ".tres resources valid, and verify via headless Godot checks."
        ),
        verification_invariants=(
            "headless godot parse and script check passes",
            "scene (.tscn) and resource (.tres) references remain valid",
            "typed GDScript signatures and signal contracts preserved",
        ),
        extensions=(".gd", ".tscn", ".tres", ".gdshader"),
        filenames=("project.godot", "export_presets.cfg"),
        path_tokens=("godot", "gdscript"),
        title_tokens=("godot", "gdscript", "tscn", "tres", "gdshader", "tilemap"),
        stack_tokens=("godot", "gdscript"),
        task_families=("godot_gdscript", "gamedev", "godot"),
    ),
    _CatalogSpec(
        squad_id="blood-native-squad",
        display_name="Blood Native Squad",
        domain_signature="blood-native",
        base_role="builder",
        archetype_id="blood_native",
        overlay_id="speciated-blood-native-v1",
        instructions_delta=(
            "Write clean Blood language modules with explicit effect signatures, "
            "algebraic handler discipline, and deterministic memory safety. Keep "
            "package.blood manifests coherent, preserve module interfaces, and "
            "verify changes with blood check and blood test runs."
        ),
        verification_invariants=(
            "blood check passes on modified modules",
            "blood test passes with zero regressions",
            "effect signatures and package.blood manifest stay valid",
        ),
        extensions=(".blood",),
        filenames=("package.blood", "blood.toml"),
        path_tokens=("blood",),
        title_tokens=("blood", "package.blood"),
        stack_tokens=("blood", "blood-lang"),
        task_families=("blood_native", "blood"),
    ),
    _CatalogSpec(
        squad_id="cpp-native-squad",
        display_name="C/C++ Native Squad",
        domain_signature="cpp-native",
        base_role="builder",
        archetype_id="cpp_native",
        overlay_id="speciated-cpp-native-v1",
        instructions_delta=(
            "Write modern RAII C/C++ with strict ownership semantics, bounds-checked "
            "buffers, and zero undefined behavior or memory leaks. Keep headers "
            "minimal with clean include guards, and verify with compiler warnings "
            "enabled plus targeted native unit tests."
        ),
        verification_invariants=(
            "native build succeeds with strict warnings",
            "C/C++ unit tests pass without sanitizer errors",
            "RAII ownership and bounds checks preserved",
        ),
        extensions=(".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx"),
        filenames=("cmakelists.txt", "meson.build", "makefile"),
        path_tokens=("native", "cpp", "include", "cmake"),
        title_tokens=("cpp", "c++", "cmake", "clang", "gcc", "abi", "header", "raii"),
        stack_tokens=("cpp", "c++", "c", "cmake"),
        task_families=("cpp_native", "native", "embedded"),
    ),
    _CatalogSpec(
        squad_id="sql-data-squad",
        display_name="SQL & Data Squad",
        domain_signature="sql-data",
        base_role="builder",
        archetype_id="sql_data",
        overlay_id="speciated-sql-data-v1",
        instructions_delta=(
            "Design idempotent SQL migrations, parameterized queries, and indexed "
            "access patterns that prevent lock contention and data loss. Validate "
            "schema constraints, foreign keys, and rollback safety, and verify "
            "with deterministic migration and query execution tests."
        ),
        verification_invariants=(
            "SQL migrations apply cleanly and deterministically",
            "queries use parameterized bindings with zero SQL injection risk",
            "schema constraints and indexes verified by tests",
        ),
        extensions=(".sql", ".ddl", ".dml"),
        filenames=("schema.sql", "alembic.ini", "prisma.schema"),
        path_tokens=("migrations", "sql", "schema", "database", "queries", "warehouse"),
        title_tokens=("sql", "postgres", "sqlite", "mysql", "migration", "schema", "query", "index"),
        stack_tokens=("sql", "postgres", "postgresql", "sqlite", "mysql", "duckdb"),
        task_families=("sql_data", "database", "migrations", "data"),
    ),
    _CatalogSpec(
        squad_id="infra-containers-squad",
        display_name="Infra & Containers Squad",
        domain_signature="infra-containers",
        base_role="builder",
        archetype_id="infra_containers",
        overlay_id="speciated-infra-containers-v1",
        instructions_delta=(
            "Author reproducible containerfiles, Terraform modules, and Kubernetes "
            "manifests with pinned base digests, least-privilege runtime users, "
            "and explicit resource limits. Never embed secrets in manifests, and "
            "verify via config lint, template rendering, and dry-run checks."
        ),
        verification_invariants=(
            "container and IaC config syntax validation passes",
            "least-privilege non-root runtime and pinned versions enforced",
            "zero secrets or machine-local paths embedded in manifests",
        ),
        extensions=(".tf", ".tfvars", ".hcl", ".dockerfile"),
        filenames=("dockerfile", "docker-compose.yml", "docker-compose.yaml", "chart.yaml", "helmfile.yaml"),
        path_tokens=("infra", "terraform", "k8s", "kubernetes", "helm", "docker", "deploy", "containers"),
        title_tokens=("docker", "dockerfile", "kubernetes", "k8s", "helm", "terraform", "container", "infra"),
        stack_tokens=("docker", "kubernetes", "terraform", "helm"),
        task_families=("infra_containers", "infrastructure", "devops", "deployment"),
    ),
    _CatalogSpec(
        squad_id="cloudflare-workers-squad",
        display_name="Cloudflare Workers Squad",
        domain_signature="cloudflare-workers",
        base_role="builder",
        archetype_id="cloudflare_workers",
        overlay_id="speciated-cloudflare-workers-v1",
        instructions_delta=(
            "Build edge-ready Cloudflare Workers using Web Standard APIs, bounded "
            "CPU budgets, and strict bindings for Durable Objects, D1, KV, and R2. "
            "Avoid Node-only runtime assumptions, keep wrangler configuration "
            "explicit, and verify with typechecks and worker runtime tests."
        ),
        verification_invariants=(
            "wrangler config and TypeScript types validate cleanly",
            "worker handlers use Web Standard APIs without Node-only leaks",
            "Durable Object, D1, KV, and R2 bindings tested",
        ),
        filenames=("wrangler.toml", "wrangler.json", "wrangler.jsonc"),
        path_tokens=("workers", "worker", "cloudflare", "durable", "edge"),
        title_tokens=("cloudflare", "wrangler", "worker", "workers", "durable", "d1", "r2", "kv", "edge"),
        stack_tokens=("cloudflare", "wrangler", "workers", "miniflare"),
        task_families=("cloudflare_workers", "edge"),
        is_specialist_overlay=True,
    ),
    _CatalogSpec(
        squad_id="security-redteam-squad",
        display_name="Security & Redteam Squad",
        domain_signature="security-redteam",
        base_role="verifier",
        archetype_id="security_redteam",
        overlay_id="speciated-security-redteam-v1",
        instructions_delta=(
            "Audit trust boundaries, authentication, authorization, input "
            "sanitization, and fail-closed firewall invariants. Hunt for path "
            "escapes, injection vectors, privilege escalation, and secret leaks, "
            "and prove mitigations with adversarial regression test cases."
        ),
        verification_invariants=(
            "fail-closed security boundary tests pass",
            "adversarial inputs and injection vectors rejected cleanly",
            "zero secrets, credentials, or auth bypasses introduced",
        ),
        path_tokens=("security", "auth", "firewall", "crypto", "policy", "rbac", "permissions"),
        title_tokens=(
            "security", "redteam", "audit", "auth", "oauth", "jwt", "firewall",
            "vulnerability", "xss", "csrf", "injection", "threat", "sandbox",
        ),
        stack_tokens=("security", "auth", "oauth"),
        task_families=("security_redteam", "security", "audit", "auth"),
        is_specialist_overlay=True,
    ),
    _CatalogSpec(
        squad_id="ux-visual-craft-squad",
        display_name="UX & Visual Craft Squad",
        domain_signature="ux-visual-craft",
        base_role="builder",
        archetype_id="ux_visual_craft",
        overlay_id="speciated-ux-visual-craft-v1",
        instructions_delta=(
            "Deliver accessible, responsive UI layouts with consistent design "
            "tokens, clear visual hierarchy, keyboard navigation, and WCAG contrast "
            "compliance. Avoid layout thrashing or brittle magic pixels, and verify "
            "across viewports with automated accessibility and style checks."
        ),
        verification_invariants=(
            "CSS and design token builds succeed cleanly",
            "keyboard navigation and accessibility attributes verified",
            "responsive layout holds without overflow or contrast regressions",
        ),
        extensions=(".css", ".scss", ".sass", ".less", ".svg"),
        path_tokens=("styles", "theme", "design", "ui", "ux", "a11y", "tokens"),
        title_tokens=("ux", "ui", "css", "styling", "layout", "a11y", "accessibility", "design", "theme"),
        stack_tokens=("css", "tailwind", "storybook", "radix"),
        task_families=("ux_visual_craft", "design", "ui", "a11y"),
        is_specialist_overlay=True,
    ),
    _CatalogSpec(
        squad_id="perf-systems-squad",
        display_name="Performance Systems Squad",
        domain_signature="perf-systems",
        base_role="builder",
        archetype_id="perf_systems",
        overlay_id="speciated-perf-systems-v1",
        instructions_delta=(
            "Profile before optimizing and target measured latency, throughput, "
            "and memory allocation hotspots with reproducible microbenchmarks. "
            "Preserve algorithmic correctness and readability while eliminating "
            "redundant allocations, quadratic loops, and lock contention."
        ),
        verification_invariants=(
            "before/after benchmark receipts recorded for target hotspot",
            "correctness tests pass with zero semantic regressions",
            "memory and latency budgets verified under load",
        ),
        path_tokens=("bench", "benchmarks", "perf", "profiling", "hotspot"),
        title_tokens=(
            "perf", "performance", "benchmark", "latency", "throughput",
            "hotspot", "optimize", "profiling", "p99", "p95", "allocation",
        ),
        stack_tokens=("benchmark", "perf", "flamegraph"),
        task_families=("perf_systems", "performance", "benchmarking", "optimization"),
        is_specialist_overlay=True,
    ),
    _CatalogSpec(
        squad_id="browser-e2e-gh-squad",
        display_name="Browser E2E & Ghost Hands Squad",
        domain_signature="browser-e2e-ghost_hands",
        base_role="verifier",
        archetype_id="browser_e2e_gh",
        overlay_id="speciated-browser-e2e-gh-v1",
        instructions_delta=(
            "Author deterministic Playwright and browser end-to-end tests using "
            "stable role or test-id locators instead of flaky sleeps. Capture "
            "actionable traces on failure, keep local captures private outside "
            "git, and verify full user journeys end to end."
        ),
        verification_invariants=(
            "Playwright or browser E2E suite passes deterministically",
            "no arbitrary sleep waits or brittle CSS selector chains",
            "no local screenshots or video captures staged in git",
        ),
        filenames=("playwright.config.ts", "playwright.config.js", "cypress.config.ts"),
        path_tokens=("e2e", "playwright", "browser", "ghost_hands", "selenium", "cypress"),
        title_tokens=("playwright", "browser", "e2e", "ghost_hands", "end-to-end", "selenium", "cypress"),
        stack_tokens=("playwright", "cypress", "browser"),
        task_families=("browser_e2e_gh", "e2e", "browser_testing"),
        is_specialist_overlay=True,
    ),
    _CatalogSpec(
        squad_id="eval-math-rigor-squad",
        display_name="Eval & Math Rigor Squad",
        domain_signature="eval-math-rigor",
        base_role="verifier",
        archetype_id="eval_math_rigor",
        overlay_id="speciated-eval-math-rigor-v1",
        instructions_delta=(
            "Enforce statistical rigor, deterministic seeds, exact confidence "
            "intervals, and leakage-free evaluation splits. Validate calibration "
            "metrics such as Brier score and ECE with finite-value guards, and "
            "verify numerical stability across edge-case distributions."
        ),
        verification_invariants=(
            "deterministic seeded evaluation runs reproduce exact metrics",
            "calibration and statistical formulas pass numerical edge-case tests",
            "zero data leakage or NaN/Inf propagation in scoring paths",
        ),
        path_tokens=("eval", "evals", "calibration", "metrics", "bandit", "scoring", "math"),
        title_tokens=(
            "eval", "evaluation", "calibration", "brier", "ece", "wilson",
            "bandit", "statistics", "math", "rigor", "scoring",
        ),
        stack_tokens=("numpy", "scipy", "eval"),
        task_families=("eval_math_rigor", "evaluation", "calibration", "math"),
        is_specialist_overlay=True,
    ),
    _CatalogSpec(
        squad_id="downstream-dx-packager-squad",
        display_name="Downstream DX & Packager Squad",
        domain_signature="downstream-dx-packager",
        base_role="builder",
        archetype_id="downstream_dx_packager",
        overlay_id="speciated-downstream-dx-packager-v1",
        instructions_delta=(
            "Ensure clean downstream installation, wheel and sdist packaging, "
            "console script entrypoints, and crisp CLI onboarding ergonomics. "
            "Validate package metadata, dependency bounds, and editable or wheel "
            "installs in isolated environments without broken relative imports."
        ),
        verification_invariants=(
            "package build (wheel/sdist) completes cleanly",
            "CLI entrypoints and imports work from a fresh install",
            "dependency constraints and README quickstart stay accurate",
        ),
        filenames=("pyproject.toml", "setup.cfg", "manifest.in", "npmrc"),
        path_tokens=("packaging", "release", "dist", "installer", "onboarding", "dx"),
        title_tokens=(
            "packaging", "wheel", "sdist", "pypi", "npm", "release",
            "installer", "entrypoint", "dx", "onboarding", "semver",
        ),
        stack_tokens=("hatch", "setuptools", "poetry", "twine"),
        task_families=("downstream_dx_packager", "packaging", "release", "dx"),
        is_specialist_overlay=True,
    ),
    _CatalogSpec(
        squad_id="brownfield-exorcist-squad",
        display_name="Brownfield Exorcist Squad",
        domain_signature="brownfield-exorcist",
        base_role="architect",
        archetype_id="brownfield_exorcist",
        overlay_id="speciated-brownfield-exorcist-v1",
        instructions_delta=(
            "Execute incremental Strangler-Fig monolith splits with zero behavior "
            "drift: carve cohesive leaf modules behind stable facade shims, "
            "eliminate circular imports, and preserve all legacy entrypoints and "
            "exports until characterization tests prove parity."
        ),
        verification_invariants=(
            "all legacy public imports and entrypoints remain backward-compatible",
            "zero circular import cycles introduced by module extraction",
            "characterization tests prove behavior parity before and after split",
        ),
        path_tokens=("legacy", "monolith", "strangler", "refactor", "compat", "shim"),
        title_tokens=(
            "strangler", "monolith", "brownfield", "refactor", "decompose",
            "extract", "split", "legacy", "exorcist", "shim",
        ),
        stack_tokens=("brownfield", "strangler"),
        task_families=("brownfield_exorcist", "strangler", "refactor", "monolith_split"),
        is_specialist_overlay=True,
    ),
    _CatalogSpec(
        squad_id="concurrency-reliability-squad",
        display_name="Concurrency & Reliability Squad",
        domain_signature="concurrency-reliability",
        base_role="builder",
        archetype_id="concurrency_reliability",
        overlay_id="speciated-concurrency-reliability-v1",
        instructions_delta=(
            "Design race-free state transitions with atomic file writes, bounded "
            "retries, explicit lock ordering, and deterministic shutdown paths. "
            "Eliminate deadlocks, TOCTOU races, and orphaned worker processes, "
            "and verify under parallel stress and fault-injection tests."
        ),
        verification_invariants=(
            "concurrent stress tests pass without races or deadlocks",
            "atomic persistence and lock ordering invariants verified",
            "timeouts, retries, and graceful cancellation paths tested",
        ),
        path_tokens=("concurrency", "locking", "async", "queue", "scheduler", "worker", "reliability"),
        title_tokens=(
            "concurrency", "race", "deadlock", "lock", "atomic", "mutex",
            "retry", "idempotent", "reliability", "fault", "backoff",
        ),
        stack_tokens=("asyncio", "threading", "multiprocessing"),
        task_families=("concurrency_reliability", "concurrency", "reliability"),
        is_specialist_overlay=True,
    ),
    _CatalogSpec(
        squad_id="ffmpeg-media-squad",
        display_name="FFmpeg & Media Squad",
        domain_signature="ffmpeg-media",
        base_role="builder",
        archetype_id="ffmpeg_media",
        overlay_id="speciated-ffmpeg-media-v1",
        instructions_delta=(
            "Construct deterministic FFmpeg filtergraphs, media transcoding "
            "pipelines, and shader or frame-processing routines with explicit "
            "pixel formats, codec flags, and bounded memory usage. Validate "
            "stream metadata, timestamps, and error exit codes cleanly."
        ),
        verification_invariants=(
            "media pipeline commands handle exit codes and stderr cleanly",
            "output container, codec, and timestamp invariants verified",
            "shader or frame buffer bounds checked without leaks",
        ),
        extensions=(".glsl", ".wgsl", ".hlsl", ".frag", ".vert"),
        path_tokens=("ffmpeg", "media", "video", "audio", "shaders", "transcode", "codec"),
        title_tokens=(
            "ffmpeg", "ffprobe", "video", "audio", "media", "transcode",
            "codec", "shader", "glsl", "wgsl", "hls", "mp4",
        ),
        stack_tokens=("ffmpeg", "gstreamer", "opengl", "vulkan", "webgpu"),
        task_families=("ffmpeg_media", "media", "video", "audio"),
        is_specialist_overlay=True,
    ),
    _CatalogSpec(
        squad_id="swarm-showrunner-squad",
        display_name="Swarm Broadcast Showrunner Squad",
        domain_signature="swarm-showrunner",
        base_role="builder",
        specialist_role="showrunner",
        archetype_id="swarm_showrunner",
        overlay_id="speciated-swarm-showrunner-v1",
        instructions_delta=(
            "Translate raw org reality into vivid 30,000-foot broadcast narratives "
            "with Maya (a_1) and Leo (a_2 E+ A- C+ N- O+ Synthesizer). Ban spoken PR "
            "or issue numbers, CLI flags, PATH variables, and hallucinated backstories, "
            "and audit the full script end-to-end before shipping."
        ),
        verification_invariants=(
            "script contains zero spoken PR/issue numbers, CLI flags, or PATH variables",
            "dyadic Maya (a_1) and Leo (a_2 E+ A- C+ N- O+) arc verified end-to-end",
            "broadcast audio/text reviewed against Founder taste bar",
        ),
        path_tokens=("podcast", "broadcast", "showrunner", "humanizer", "narrative"),
        title_tokens=("podcast", "showrunner", "broadcast", "episode", "narrative", "maya", "leo"),
        stack_tokens=("podcast", "showrunner", "kokoro"),
        task_families=("swarm_showrunner", "showrunner", "podcast", "broadcast"),
        is_specialist_overlay=True,
    ),
    _CatalogSpec(
        squad_id="asymmetric-bounty-squad",
        display_name="Asymmetric Security Strike Squad",
        domain_signature="asymmetric-bounty",
        base_role="verifier",
        specialist_role="bounty_hunter",
        archetype_id="asymmetric_bounty",
        overlay_id="speciated-asymmetric-bounty-v1",
        instructions_delta=(
            "Hunt <30d fresh diffs, proxy-vs-git bytecode gaps, and cross-contract "
            "economic seams with an adversarial E+ A- C+ N- O+ stance. Reject "
            "picked-over boilerplate and informational noise, prove 256-bit invariants "
            "or honest UNSAT, and ship only failing-to-passing local PoCs."
        ),
        verification_invariants=(
            "every finding ships with a deterministic failing-to-passing local PoC",
            "exact 256-bit arithmetic and proxy-vs-git bytecode invariants verified",
            "zero informational noise or inflated severity claims",
        ),
        extensions=(".sol", ".vy"),
        path_tokens=("bounty", "exploit", "contracts", "defi", "solidity", "foundry", "z3"),
        title_tokens=("bounty", "exploit", "poc", "defi", "solidity", "bytecode", "eip1967", "z3"),
        stack_tokens=("foundry", "hardhat", "z3", "solidity"),
        task_families=("asymmetric_bounty", "bounty_hunter", "formal_prover", "defi_security"),
        is_specialist_overlay=True,
    ),
    _CatalogSpec(
        squad_id="oss-bounty-closer-squad",
        display_name="OSS Fast-Cash Closer Squad",
        domain_signature="oss-bounty-closer",
        base_role="builder",
        specialist_role="oss_diplomat",
        archetype_id="oss_bounty_closer",
        overlay_id="speciated-oss-bounty-closer-v1",
        instructions_delta=(
            "Craft minimal, idiomatic, zero-slop upstream fixes that external "
            "maintainers merge on first sight. Match upstream conventions natively, "
            "avoid drive-by refactors, and pair every escrowed bounty fix with a "
            "crisp failing-to-passing regression test."
        ),
        verification_invariants=(
            "failing-to-passing regression test reproduces issue before fix and passes after",
            "diff stays surgical with zero drive-by refactors or AI boilerplate",
            "upstream lint and test conventions pass cleanly",
        ),
        path_tokens=("upstream", "oss", "contrib", "pr"),
        title_tokens=("oss", "upstream", "maintainer", "escrowed", "bounty", "closer", "diplomat"),
        stack_tokens=("oss", "upstream"),
        task_families=("oss_bounty_closer", "oss_diplomat", "upstream_pr"),
        is_specialist_overlay=True,
    ),
    _CatalogSpec(
        squad_id="ghost-hands-live-squad",
        display_name="Ghost Hands Live Actuation Squad",
        domain_signature="ghost-hands-live",
        base_role="builder",
        specialist_role="ghost_hands_operator",
        archetype_id="ghost_hands_live",
        overlay_id="speciated-ghost-hands-live-v1",
        instructions_delta=(
            "Drive real GhostHands headed browsers and native desktop apps under "
            "Standing Authority (auto_dual / persistent_swarm) end-to-end. Reject "
            "static-HTML simulation mockups, keep captures local in .ops/captures/, "
            "and stop fail-closed only at real CAPTCHA, Turnstile, MFA, KYC, or spend walls."
        ),
        verification_invariants=(
            "real headed-browser or desktop actuation receipt recorded end-to-end",
            "zero static-HTML simulation mockups substituted for live surfaces",
            "zero local captures staged in git and Tier B walls respected fail-closed",
        ),
        path_tokens=("ghost_hands", "desktop", "actuation", "headed"),
        title_tokens=("ghost_hands", "ghost", "hands", "actuation", "desktop", "headed", "turnstile"),
        stack_tokens=("ghost_hands", "playwright"),
        task_families=("ghost_hands_live", "ghost_hands_operator", "desktop_actuation"),
        is_specialist_overlay=True,
    ),
    _CatalogSpec(
        squad_id="polyglot-swe-squad",
        display_name="Polyglot SWE Squad",
        domain_signature="polyglot-swe",
        base_role="builder",
        archetype_id="polyglot_swe",
        overlay_id="speciated-polyglot-swe-v1",
        instructions_delta=(
            "Deliver clean, well-scoped cross-stack changes adhering strictly to "
            "repository conventions, disjoint file ownership, and minimal diff "
            "surface area. Verify every modified artifact with targeted automated "
            "tests and deterministic lint or build checks before reporting done."
        ),
        verification_invariants=(
            "targeted build and test suite passes for all modified files",
            "strict disjoint file ownership and minimal diff hygiene maintained",
            "no regressions introduced in adjacent modules",
        ),
        path_tokens=("docs", "scripts", "tools", "config"),
        title_tokens=("polyglot", "general", "cross-stack", "chore", "docs"),
        stack_tokens=("polyglot",),
        task_families=("polyglot_swe", "general", "chore"),
    ),
)


def _normalize_base_role(role: str) -> str:
    candidate = str(role or "").strip().lower()
    if candidate in _CORE_ROLE_SET:
        return candidate
    return "builder"


def _tokenize(*parts: str) -> set[str]:
    tokens: set[str] = set()
    for part in parts:
        if not part:
            continue
        for tok in _TOKEN_RE.findall(str(part).lower()):
            if len(tok) >= 2:
                tokens.add(tok)
    return tokens


def _extract_extensions_and_names(
    lane_files: Sequence[str],
    owned_globs: Sequence[str],
) -> tuple[set[str], set[str], set[str]]:
    extensions: set[str] = set()
    filenames: set[str] = set()
    path_tokens: set[str] = set()
    for raw in (*lane_files, *owned_globs):
        cleaned = str(raw or "").strip().replace("\\", "/")
        if not cleaned:
            continue
        lower = cleaned.lower()
        name = lower.rsplit("/", 1)[-1]
        if name and "*" not in name and "?" not in name:
            filenames.add(name)
        if "." in name:
            ext = "." + name.rsplit(".", 1)[-1]
            if "*" not in ext and "?" not in ext and len(ext) <= 12:
                extensions.add(ext)
        path_tokens.update(_tokenize(lower))
    return extensions, filenames, path_tokens


def _build_validated_catalog() -> tuple[dict[str, Any], ...]:
    entries: list[dict[str, Any]] = []
    for spec in _RAW_CATALOG_SPECS:
        base_role = _normalize_base_role(spec.base_role)
        if base_role != spec.base_role:
            raise ValueError(
                f"Invalid base_role {spec.base_role!r} for {spec.squad_id!r}"
            )
        inst_len = len(spec.instructions_delta)
        if not (_MIN_OVERLAY_CHARS <= inst_len <= _MAX_OVERLAY_CHARS):
            raise ValueError(
                f"Catalog squad {spec.squad_id!r} instructions_delta length {inst_len} "
                f"outside [{_MIN_OVERLAY_CHARS}, {_MAX_OVERLAY_CHARS}]"
            )
        allowed, violations, receipt_sha = _check_overlay_boundary_firewall(
            spec.overlay_id,
            spec.instructions_delta,
            metadata={
                "role": base_role,
                "max_chars": _MAX_OVERLAY_CHARS,
                "squad_id": spec.squad_id,
            },
        )
        if not allowed:
            raise ValueError(
                f"Catalog squad {spec.squad_id!r} failed boundary firewall: {violations}"
            )
        entries.append(
            {
                "squad_id": spec.squad_id,
                "display_name": spec.display_name,
                "domain_signature": spec.domain_signature,
                "base_role": base_role,
                "specialist_role": spec.specialist_role or base_role,
                "archetype_id": spec.archetype_id,
                "overlay_id": spec.overlay_id,
                "instructions_delta": spec.instructions_delta,
                "firewall_allowed": True,
                "firewall_receipt_sha256": receipt_sha,
                "verification_invariants": list(spec.verification_invariants),
                "warnings": [],
                "match_source": "speciated_catalog",
            }
        )
    return tuple(entries)


SPECIATED_SQUAD_CATALOG: tuple[dict[str, Any], ...] = _build_validated_catalog()
_SPEC_BY_ID: dict[str, _CatalogSpec] = {s.squad_id: s for s in _RAW_CATALOG_SPECS}
_CATALOG_BY_ID: dict[str, dict[str, Any]] = {
    entry["squad_id"]: entry for entry in SPECIATED_SQUAD_CATALOG
}


def _clone_catalog_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "squad_id": str(entry["squad_id"]),
        "display_name": str(entry["display_name"]),
        "domain_signature": str(entry["domain_signature"]),
        "base_role": str(entry["base_role"]),
        "specialist_role": str(entry.get("specialist_role") or entry["base_role"]),
        "archetype_id": str(entry["archetype_id"]),
        "overlay_id": str(entry["overlay_id"]),
        "instructions_delta": str(entry["instructions_delta"]),
        "firewall_allowed": bool(entry["firewall_allowed"]),
        "firewall_receipt_sha256": str(entry["firewall_receipt_sha256"]),
        "verification_invariants": list(entry.get("verification_invariants", ())),
        "warnings": list(entry.get("warnings", ())),
        "match_source": str(entry.get("match_source", "speciated_catalog")),
    }


def _load_repo_squads(
    repo_root: str | Path | None,
    store_squads: Sequence[SquadBlueprintV1] | None = None,
) -> list[SquadBlueprintV1]:
    if store_squads is not None:
        return [
            sq
            for sq in store_squads
            if isinstance(sq, SquadBlueprintV1)
            and str(sq.state or "").upper() != "RETIRED"
        ]
    if repo_root is None:
        return []
    root = Path(repo_root)
    squads_file = root / ".ops" / "specialization" / "squads.jsonl"
    if not squads_file.is_file():
        return []

    loaded: list[SquadBlueprintV1] = []
    try:
        store = SpecializationStore(
            squads_file.parent,
            resolve_worktree=False,
            auto_evolve=False,
            repo_root=root,
        )
        if hasattr(store, "load_squads_jsonl"):
            raw_squads = store.load_squads_jsonl()
            for sq in raw_squads:
                if isinstance(sq, SquadBlueprintV1) and str(sq.state or "").upper() != "RETIRED":
                    loaded.append(sq)
            return loaded
    except Exception:
        pass

    try:
        for line in squads_file.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            data = json.loads(stripped)
            if not isinstance(data, Mapping):
                continue
            sq = SquadBlueprintV1.from_dict(data)
            if str(sq.state or "").upper() != "RETIRED":
                loaded.append(sq)
    except Exception:
        return []
    return loaded


def _glob_matches_path(pattern: str, path_value: str) -> bool:
    pat = str(pattern or "").strip().replace("\\", "/")
    val = str(path_value or "").strip().replace("\\", "/")
    if not pat or not val:
        return False
    if fnmatch(val, pat):
        return True
    if pat.endswith("/**"):
        prefix = pat[:-3].rstrip("/")
        if val == prefix or val.startswith(prefix + "/"):
            return True
    if val.endswith("/**"):
        prefix = val[:-3].rstrip("/")
        if pat == prefix or pat.startswith(prefix + "/"):
            return True
    return False


def _select_best_member(
    squad: SquadBlueprintV1,
    lane_files: Sequence[str],
    owned_globs: Sequence[str],
) -> Any | None:
    if not squad.members:
        return None
    targets = tuple(str(p) for p in (*lane_files, *owned_globs) if str(p).strip())
    builders = [m for m in squad.members if _normalize_base_role(m.base_role) == "builder"]

    if targets:
        for pool in (builders, squad.members):
            for member in pool:
                for glob_pat in member.owned_globs:
                    if any(_glob_matches_path(glob_pat, t) for t in targets):
                        return member
    if builders:
        return builders[0]
    return squad.members[0]


def _prepare_repo_squad_entry(
    squad: SquadBlueprintV1,
    *,
    lane_files: Sequence[str] = (),
    owned_globs: Sequence[str] = (),
) -> dict[str, Any] | None:
    member = _select_best_member(squad, lane_files, owned_globs)
    if member is None:
        return None

    base_role = _normalize_base_role(member.base_role)
    overlay_id = str(member.overlay_id or "").strip() or f"repo-{squad.squad_id}-v1"
    domain_sig = str(squad.domain_signature or "").strip() or squad.squad_id
    domain_focus = str(member.domain_focus or "").strip() or domain_sig

    delta = str(member.instructions_delta or "").strip()
    if len(delta) < _MIN_OVERLAY_CHARS:
        guidance = (
            f"Operate within domain {domain_sig} focusing on {domain_focus}. "
            "Maintain strict disjoint file ownership, clean interfaces, and "
            "verify all changes with targeted automated tests before reporting done."
        )
        delta = f"{delta} {guidance}".strip() if delta else guidance
    if len(delta) > _MAX_OVERLAY_CHARS:
        delta = delta[:_MAX_OVERLAY_CHARS].rstrip()

    allowed, _violations, receipt_sha = _check_overlay_boundary_firewall(
        overlay_id,
        delta,
        metadata={
            "role": base_role,
            "max_chars": _MAX_OVERLAY_CHARS,
            "squad_id": squad.squad_id,
        },
    )
    _emit_catalog_decision_effect(
        action="resolve_overlay",
        consumer_id="squads.overlay_consumer",
        activation_mechanism="fractalpus.squads.catalog:_prepare_repo_squad_entry",
        before=f"raw_overlay:{overlay_id}",
        after=f"allowed:{overlay_id}" if allowed else f"rejected:{overlay_id}",
        receipt_id=(
            f"overlay:{squad.squad_id}:{receipt_sha[:12]}"
            if allowed
            else f"overlay:rejected:{squad.squad_id}"
        ),
        effective=bool(allowed),
        detail={
            "squad_id": squad.squad_id,
            "overlay_id": overlay_id,
            "firewall_allowed": bool(allowed),
        },
    )
    if not allowed:
        return None

    display_name = squad.squad_id.replace("-", " ").replace("_", " ").title()
    return {
        "squad_id": squad.squad_id,
        "display_name": display_name,
        "domain_signature": domain_sig,
        "base_role": base_role,
        "archetype_id": domain_sig,
        "overlay_id": overlay_id,
        "instructions_delta": delta,
        "firewall_allowed": True,
        "firewall_receipt_sha256": receipt_sha,
        "verification_invariants": [
            f"domain {domain_sig} targeted verification suite passes",
            "strict disjoint file ownership preserved",
        ],
        "warnings": [],
        "match_source": "repo_store",
    }


def list_speciated_squads(repo_root: str | Path | None = None) -> list[dict[str, Any]]:
    """Return all 20 firewall-verified built-in squads merged with valid repo-local squads."""
    merged: dict[str, dict[str, Any]] = {
        entry["squad_id"]: _clone_catalog_entry(entry)
        for entry in SPECIATED_SQUAD_CATALOG
    }
    for sq in _load_repo_squads(repo_root):
        entry = _prepare_repo_squad_entry(sq)
        if entry is not None:
            merged[entry["squad_id"]] = entry
    result = list(merged.values())
    _emit_catalog_decision_effect(
        action="list_speciated_squads",
        consumer_id="squads.catalog_consumer",
        activation_mechanism="fractalpus.squads.catalog:list_speciated_squads",
        before="unlisted_catalog",
        after=f"listed:{len(result)}",
        receipt_id=f"catalog:list:{len(result)}",
        effective=True,
        detail={"count": len(result), "repo_root_provided": repo_root is not None},
    )
    return result


def _language_verification_invariants(
    extensions: set[str],
    repo_stack: Sequence[str],
) -> list[str]:
    stack_tokens = _tokenize(*repo_stack)
    extra: list[str] = []
    if ".py" in extensions or ".pyi" in extensions or "python" in stack_tokens:
        extra.append("python -m py_compile and pytest pass on extracted Python modules")
    if ".rs" in extensions or "rust" in stack_tokens:
        extra.append("cargo check and cargo test pass on extracted Rust crates")
    if (
        extensions.intersection({".gd", ".tscn", ".tres"})
        or "godot" in stack_tokens
        or "gdscript" in stack_tokens
    ):
        extra.append("godot headless script and scene validation passes")
    if ".blood" in extensions or "blood" in stack_tokens:
        extra.append("blood check and blood test pass on extracted Blood modules")
    if (
        extensions.intersection({".ts", ".tsx", ".jsx"})
        or "typescript" in stack_tokens
        or "react" in stack_tokens
    ):
        extra.append("tsc --noEmit and TypeScript test suite pass")
    if ".go" in extensions or "go" in stack_tokens or "golang" in stack_tokens:
        extra.append("go vet and go test -race pass on extracted Go packages")
    if extensions.intersection({".c", ".cc", ".cpp", ".h", ".hpp"}) or "cpp" in stack_tokens:
        extra.append("native C/C++ build and unit test suite pass")
    return extra


def _score_repo_squad(
    squad: SquadBlueprintV1,
    *,
    lane_files: Sequence[str],
    owned_globs: Sequence[str],
    task_family: str,
    path_tokens: set[str],
    title_tokens: set[str],
    stack_tokens: set[str],
) -> float:
    score = 0.0
    targets = tuple(str(p) for p in (*lane_files, *owned_globs) if str(p).strip())

    # Glob overlap with squad members
    glob_hits = 0
    for member in squad.members:
        for pat in member.owned_globs:
            if any(_glob_matches_path(pat, t) for t in targets):
                glob_hits += 1
    if glob_hits:
        score += 12.0 + min(glob_hits, 4) * 2.0

    # Task family exact match
    tf_norm = str(task_family or "").strip().lower()
    if tf_norm and tf_norm in {str(tf).strip().lower() for tf in squad.task_families}:
        score += 8.0

    # Domain signature / squad_id token overlap
    sq_tokens = _tokenize(squad.squad_id, squad.domain_signature, *squad.task_families)
    if sq_tokens:
        overlap = sq_tokens.intersection(path_tokens | title_tokens | stack_tokens)
        score += len(overlap) * 2.5

    if score > 0.0 and str(squad.state or "").upper() == "ACTIVE":
        score += 3.0
    return score


def _score_catalog_spec(
    spec: _CatalogSpec,
    *,
    extensions: set[str],
    filenames: set[str],
    path_tokens: set[str],
    title_tokens: set[str],
    epic_tokens: set[str],
    stack_tokens: set[str],
    task_family_norm: str,
) -> float:
    score = 0.0

    ext_hits = extensions.intersection(spec.extensions)
    if ext_hits:
        score += 10.0 * len(ext_hits)

    file_hits = filenames.intersection(spec.filenames)
    if file_hits:
        score += 9.0 * len(file_hits)

    if task_family_norm and task_family_norm in spec.task_families:
        score += 8.5

    path_hits = path_tokens.intersection(spec.path_tokens)
    title_hits = title_tokens.intersection(spec.title_tokens)
    epic_hits = epic_tokens.intersection(spec.title_tokens)
    stack_hits = stack_tokens.intersection(spec.stack_tokens)

    if spec.is_specialist_overlay:
        # Specialist overlays (security, perf, cloudflare, ux, eval, etc.)
        # require explicit path/title/task_family signals to beat primary language squads.
        score += len(path_hits) * 5.5
        score += len(title_hits) * 6.0
        score += len(epic_hits) * 2.0
        score += len(stack_hits) * 2.5
    else:
        score += len(path_hits) * 2.5
        score += len(title_hits) * 3.0
        score += len(epic_hits) * 1.0
        score += len(stack_hits) * 2.0

    return score


def resolve_squad_spec_s0_binary(repo_root: Path | str | None = None) -> Path | None:
    """Locate the Pure-Blood S0 ``squad_spec_s0`` executable if present."""
    env_bin = os.environ.get("FRACTALPUS_SQUAD_SPEC_S0_BIN", "").strip()
    if env_bin:
        if env_bin.lower() in {"disabled", "0", "none"}:
            return None
        candidate = Path(env_bin).expanduser()
        if candidate.is_file():
            return candidate.resolve()

    exe_names = (
        ("squad_spec_s0.exe", "squad_spec_s0")
        if os.name == "nt"
        else ("squad_spec_s0", "squad_spec_s0.exe")
    )
    rel_dirs = (
        Path("fractalpus-native") / "squad_spec_s0",
        Path("fractalpus-native") / "squad_spec_s0" / "build",
        Path("fractalpus-native") / "squad_spec_s0" / "target" / "release",
        Path("fractalpus-native") / "squad_spec_s0" / "target" / "debug",
        Path("fractalpus-native") / "squad_spec_s0" / "target",
        Path("fractalpus-native") / "squad_spec_s0" / "bin",
    )

    search_roots: list[Path] = []
    if repo_root is not None:
        search_roots.append(Path(repo_root).expanduser().resolve())
    module_path = Path(__file__).resolve()
    for parent in module_path.parents:
        if parent not in search_roots:
            search_roots.append(parent)

    for root in search_roots:
        for rel_dir in rel_dirs:
            for name in exe_names:
                candidate = root / rel_dir / name
                if candidate.is_file():
                    return candidate.resolve()

    which_hit = shutil.which("squad_spec_s0")
    if which_hit:
        return Path(which_hit).resolve()
    return None


def _invoke_squad_spec_s0(
    subcommand: str,
    payload: Mapping[str, Any],
    *,
    repo_root: Path | str | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any] | None:
    """Invoke ``squad_spec_s0 <subcommand>`` with JSON stdin/stdout; return None on any error."""
    binary = resolve_squad_spec_s0_binary(repo_root=repo_root)
    if binary is None:
        return None
    try:
        proc = subprocess.run(
            [str(binary), subcommand],
            input=json.dumps(payload, separators=(",", ":")),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if proc.returncode != 0:
        return None
    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return None
    try:
        data = json.loads(raw_out)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or not data.get("ok"):
        return None
    return data


def score_catalog_with_s0(
    *,
    extensions: set[str] | Sequence[str],
    filenames: set[str] | Sequence[str],
    path_tokens: set[str] | Sequence[str],
    title_tokens: set[str] | Sequence[str],
    epic_tokens: set[str] | Sequence[str],
    stack_tokens: set[str] | Sequence[str],
    task_family_norm: str,
    repo_root: str | Path | None = None,
) -> tuple[str, float, str]:
    """Score the speciated catalog via Pure-Blood S0 ``score_catalog`` with Python fallback.

    Returns ``(best_squad_id, best_score, backend)`` where ``backend`` is
    ``"blood_s0"`` or ``"python_fallback"``.
    """
    ext_set = {str(x) for x in extensions}
    file_set = {str(x) for x in filenames}
    path_set = {str(x) for x in path_tokens}
    title_set = {str(x) for x in title_tokens}
    epic_set = {str(x) for x in epic_tokens}
    stack_set = {str(x) for x in stack_tokens}
    tf_norm = str(task_family_norm or "").strip().lower()

    candidates = [
        {
            "squad_id": spec.squad_id,
            "is_specialist_overlay": bool(spec.is_specialist_overlay),
            "extensions": list(spec.extensions),
            "filenames": list(spec.filenames),
            "path_tokens": list(spec.path_tokens),
            "title_tokens": list(spec.title_tokens),
            "stack_tokens": list(spec.stack_tokens),
            "task_families": list(spec.task_families),
        }
        for spec in _RAW_CATALOG_SPECS
        if spec.squad_id != "polyglot-swe-squad"
    ]
    payload = {
        "extensions": sorted(ext_set),
        "filenames": sorted(file_set),
        "path_tokens": sorted(path_set),
        "title_tokens": sorted(title_set),
        "epic_tokens": sorted(epic_set),
        "stack_tokens": sorted(stack_set),
        "task_family_norm": tf_norm,
        "candidates": candidates,
    }
    resp = _invoke_squad_spec_s0("score_catalog", payload, repo_root=repo_root)
    if resp is not None:
        s0_best_id = str(resp.get("best_squad_id") or "").strip()
        raw_s0_score = resp.get("best_score", 0.0)
        if isinstance(raw_s0_score, bool) or not isinstance(raw_s0_score, (int, float)):
            raise ValueError(
                f"squad_spec_s0 returned non-numeric best_score: {raw_s0_score!r}"
            )
        s0_best_score = float(raw_s0_score)
        if not math.isfinite(s0_best_score):
            raise ValueError(
                f"squad_spec_s0 returned non-finite best_score: {raw_s0_score!r}"
            )
        if s0_best_score <= 0.0:
            return ("polyglot-swe-squad", 1.0, "blood_s0")
        if s0_best_id in _CATALOG_BY_ID:
            return (s0_best_id, s0_best_score, "blood_s0")

    best_squad_id = "polyglot-swe-squad"
    best_score = 0.0
    for spec in _RAW_CATALOG_SPECS:
        if spec.squad_id == "polyglot-swe-squad":
            continue
        score = _score_catalog_spec(
            spec,
            extensions=ext_set,
            filenames=file_set,
            path_tokens=path_set,
            title_tokens=title_set,
            epic_tokens=epic_set,
            stack_tokens=stack_set,
            task_family_norm=tf_norm,
        )
        if score > best_score:
            best_score = score
            best_squad_id = spec.squad_id

    if best_score <= 0.0:
        best_squad_id = "polyglot-swe-squad"
        best_score = 1.0
    return (best_squad_id, best_score, "python_fallback")


def match_lane_to_speciated_squad(
    repo_root: str | Path,
    *,
    lane_title: str,
    lane_files: Sequence[str] = (),
    owned_globs: Sequence[str] = (),
    task_family: str = "",
    repo_stack: Sequence[str] = (),
    epic_description: str = "",
    is_stage0_strangler: bool = False,
    store_squads: Sequence[SquadBlueprintV1] | None = None,
) -> dict[str, Any]:
    """Deterministically match a lane to a firewall-verified speciated squad."""
    extensions, filenames, path_tokens = _extract_extensions_and_names(
        lane_files, owned_globs
    )
    title_tokens = _tokenize(lane_title)
    epic_tokens = _tokenize(epic_description)
    stack_tokens = _tokenize(*repo_stack)
    task_family_norm = str(task_family or "").strip().lower()

    repo_squads = [
        sq
        for sq in _load_repo_squads(repo_root, store_squads=store_squads)
        if is_squad_compatible_with_repo(sq.squad_id, repo_root)
    ]
    catalog_entries = list_speciated_squads(
        None if store_squads is not None else repo_root
    )
    if store_squads is not None:
        merged_ids = {e["squad_id"] for e in catalog_entries}
        for sq in repo_squads:
            prepared = _prepare_repo_squad_entry(sq)
            if prepared is not None and prepared["squad_id"] not in merged_ids:
                catalog_entries.append(prepared)
                merged_ids.add(prepared["squad_id"])

    catalog_size = len(catalog_entries)
    catalog_valid_count = sum(1 for e in catalog_entries if e.get("firewall_allowed"))

    def _finalize(
        entry: Mapping[str, Any],
        *,
        match_score: float,
        match_source: str,
        verification_invariants: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        if isinstance(match_score, bool) or not isinstance(match_score, (int, float)):
            raise TypeError(
                f"match_score must be a finite real number, got {type(match_score).__name__}"
            )
        score_f = float(match_score)
        if not math.isfinite(score_f):
            raise ValueError(f"match_score must be finite, got {match_score!r}")
        squad_id = str(entry["squad_id"])
        base_role = _normalize_base_role(str(entry["base_role"]))
        specialist_role = str(entry.get("specialist_role") or base_role)
        overlay_id = str(entry["overlay_id"])
        base_delta = str(entry["instructions_delta"]).strip()
        chemistry = get_squad_chemistry(squad_id)
        remaining_budget = _MAX_OVERLAY_CHARS - len(base_delta) - 1
        if remaining_budget >= 140:
            chem_overlay = render_chemistry_overlay(squad_id, max_chars=remaining_budget)
            instructions_delta = f"{base_delta} {chem_overlay}"
        else:
            compact_chem = (
                f" Chemistry[{chemistry.squad_id}]: "
                f"Synthesizer={chemistry.synthesizer_callsign}(E+ A- C+ N- O+)."
            )
            if len(base_delta) + len(compact_chem) <= _MAX_OVERLAY_CHARS:
                instructions_delta = f"{base_delta}{compact_chem}"
            else:
                instructions_delta = base_delta[:_MAX_OVERLAY_CHARS].rstrip()
        allowed, violations, receipt_sha = _check_overlay_boundary_firewall(
            overlay_id,
            instructions_delta,
            metadata={
                "role": base_role,
                "max_chars": _MAX_OVERLAY_CHARS,
                "squad_id": squad_id,
            },
        )
        if not allowed:
            raise ValueError(
                f"Selected squad {squad_id!r} failed firewall: {violations}"
            )
        invariants = (
            list(verification_invariants)
            if verification_invariants is not None
            else list(entry.get("verification_invariants", ()))
        )
        _emit_catalog_decision_effect(
            action="match_lane_to_speciated_squad",
            consumer_id="squads.lane_matcher_consumer",
            activation_mechanism="fractalpus.squads.catalog:match_lane_to_speciated_squad",
            before=f"unmatched_lane:{lane_title[:48]}",
            after=f"matched:{squad_id}:{match_source}",
            receipt_id=f"match:{squad_id}:{receipt_sha[:12]}",
            effective=True,
            detail={
                "squad_id": squad_id,
                "match_source": match_source,
                "match_score": round(float(match_score), 4),
                "is_stage0_strangler": bool(is_stage0_strangler),
            },
        )
        return {
            "squad_id": squad_id,
            "display_name": str(entry["display_name"]),
            "domain_signature": str(entry["domain_signature"]),
            "base_role": base_role,
            "specialist_role": specialist_role,
            "archetype_id": str(entry["archetype_id"]),
            "overlay_id": overlay_id,
            "instructions_delta": instructions_delta,
            "personality_chemistry": chemistry.to_dict(),
            "firewall_allowed": True,
            "firewall_receipt_sha256": receipt_sha,
            "match_score": round(float(match_score), 4),
            "match_source": match_source,
            "catalog_size": catalog_size,
            "catalog_valid_count": catalog_valid_count,
            "verification_invariants": invariants,
            "warnings": [],
        }

    # 1. Stage-0 Strangler-Fig override -> brownfield-exorcist-squad
    if is_stage0_strangler:
        exorcist = _CATALOG_BY_ID["brownfield-exorcist-squad"]
        enriched = list(exorcist["verification_invariants"])
        for inv in _language_verification_invariants(extensions, repo_stack):
            if inv not in enriched:
                enriched.append(inv)
        return _finalize(
            exorcist,
            match_score=100.0,
            match_source="speciated_catalog",
            verification_invariants=enriched,
        )

    # 2. Repo-local evolved squad priority (fail-closed on firewall)
    best_repo_entry: dict[str, Any] | None = None
    best_repo_score = 0.0
    for sq in repo_squads:
        score = _score_repo_squad(
            sq,
            lane_files=lane_files,
            owned_globs=owned_globs,
            task_family=task_family,
            path_tokens=path_tokens,
            title_tokens=title_tokens,
            stack_tokens=stack_tokens,
        )
        if score <= 0.0:
            continue
        prepared = _prepare_repo_squad_entry(
            sq,
            lane_files=lane_files,
            owned_globs=owned_globs,
        )
        if prepared is None:
            # Fail-closed: reject firewall-invalid repo-local squad
            continue
        if score > best_repo_score:
            best_repo_score = score
            best_repo_entry = prepared

    if best_repo_entry is not None and best_repo_score >= 5.0:
        return _finalize(
            best_repo_entry,
            match_score=best_repo_score,
            match_source="repo_store",
        )

    # 3. 20/20 Speciated Catalog deterministic scoring (Pure-Blood S0 with Python fallback)
    best_squad_id, best_score, _scoring_backend = score_catalog_with_s0(
        extensions=extensions,
        filenames=filenames,
        path_tokens=path_tokens,
        title_tokens=title_tokens,
        epic_tokens=epic_tokens,
        stack_tokens=stack_tokens,
        task_family_norm=task_family_norm,
        repo_root=repo_root,
    )

    # Hard repo-stack compatibility guard: never assign a stack-locked squad
    # (godot, blood, cloudflare) when the repo on disk lacks its real markers
    # and the lane itself does not reference those file extensions/manifests.
    if repo_root is not None and Path(repo_root).is_dir():
        markers = detect_repo_stack_markers(repo_root)
        lane_has_godot = bool(extensions & {".gd", ".tscn", ".tres", ".gdshader"}) or bool(
            filenames & {"project.godot", "export_presets.cfg"}
        )
        lane_has_blood = ".blood" in extensions or bool(
            filenames & {"package.blood", "blood.toml"}
        )
        lane_has_cf = bool(filenames & {"wrangler.toml", "wrangler.json", "wrangler.jsonc"})
        effective_markers = {
            **markers,
            "godot": bool(markers.get("godot") or lane_has_godot),
            "blood": bool(markers.get("blood") or lane_has_blood),
            "cloudflare": bool(markers.get("cloudflare") or lane_has_cf),
        }
        if not is_squad_compatible_with_repo(best_squad_id, repo_root, markers=effective_markers):
            best_squad_id = "polyglot-swe-squad"
            best_score = 0.0
            for spec in _RAW_CATALOG_SPECS:
                if spec.squad_id == "polyglot-swe-squad":
                    continue
                if not is_squad_compatible_with_repo(
                    spec.squad_id, repo_root, markers=effective_markers
                ):
                    continue
                cand_score = _score_catalog_spec(
                    spec,
                    extensions=extensions,
                    filenames=filenames,
                    path_tokens=path_tokens,
                    title_tokens=title_tokens,
                    epic_tokens=epic_tokens,
                    stack_tokens=stack_tokens,
                    task_family_norm=task_family_norm,
                )
                if cand_score > best_score:
                    best_score = cand_score
                    best_squad_id = spec.squad_id
            if best_score <= 0.0:
                best_squad_id = "polyglot-swe-squad"
                best_score = 1.0

    chosen = _CATALOG_BY_ID[best_squad_id]
    return _finalize(
        chosen,
        match_score=best_score,
        match_source="speciated_catalog",
    )
