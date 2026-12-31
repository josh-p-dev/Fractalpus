"""Polyglot repository stack probing, role normalization, and domain synthesis.

This module uses only the Python 3.10+ standard library so specialization
pipelines can dynamically detect tech stacks, organic codebase modules, task
families, and grounded specialist instructions for any repository.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
from typing import Any

CORE_WORKFLOW_ROLES: tuple[str, ...] = (
    "coordinator",
    "builder",
    "verifier",
    "researcher",
    "skeptic",
    "chief_of_staff",
    "architect",
)

_CORE_ROLE_SET: frozenset[str] = frozenset(CORE_WORKFLOW_ROLES)

ROLE_ALIAS_MAP: dict[str, str] = {
    # builder
    "implementer": "builder",
    "sniper": "builder",
    "coder": "builder",
    "engineer": "builder",
    "dev": "builder",
    "developer": "builder",
    "author": "builder",
    "writer": "builder",
    "fixer": "builder",
    "patcher": "builder",
    # coordinator
    "unknown": "coordinator",
    "graduation": "coordinator",
    "lead": "coordinator",
    "manager": "coordinator",
    "orchestrator": "coordinator",
    "l0": "coordinator",
    "l1": "coordinator",
    "l2": "coordinator",
    "l3": "coordinator",
    "exec": "coordinator",
    # verifier
    "qa": "verifier",
    "tester": "verifier",
    "auditor": "verifier",
    "validator": "verifier",
    "e2e": "verifier",
    "verify": "verifier",
    "test": "verifier",
    # researcher
    "scout": "researcher",
    "analyst": "researcher",
    "explorer": "researcher",
    "investigator": "researcher",
    "research": "researcher",
    # skeptic
    "reviewer": "skeptic",
    "redteam": "skeptic",
    "red_team": "skeptic",
    "critic": "skeptic",
    "security": "skeptic",
    "audit": "skeptic",
    # chief_of_staff
    "ops": "chief_of_staff",
    "release": "chief_of_staff",
    "merge_train": "chief_of_staff",
    "cos": "chief_of_staff",
    "train": "chief_of_staff",
    "board": "chief_of_staff",
    "pr_prep": "chief_of_staff",
    # architect
    "designer": "architect",
    "planner": "architect",
    "spec": "architect",
    "tech_lead": "architect",
}

_PRUNED_DIRS: frozenset[str] = frozenset({
    ".git",
    ".ops",
    "node_modules",
    "target",
    "dist",
    "build",
    "__pycache__",
    ".venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
    "vendor",
})

_SAMPLE_READ_BYTES = 16 * 1024
_MAX_EVIDENCE_FILES = 64
_MEDIA_TEXT_TOKENS: tuple[str, ...] = (
    "ffmpeg",
    "ffprobe",
    "libavcodec",
    "libavformat",
    "libavfilter",
    "gstreamer",
    "opencl",
    "vulkan",
)
_MEDIA_TEXT_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(tok) for tok in _MEDIA_TEXT_TOKENS) + r")\b",
    re.IGNORECASE,
)

_TEXT_SAMPLE_EXTS: frozenset[str] = frozenset({
    ".py",
    ".rs",
    ".go",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".c",
    ".cc",
    ".cpp",
    ".h",
    ".hpp",
    ".sh",
    ".bash",
    ".ps1",
    ".toml",
    ".yaml",
    ".yml",
    ".json",
    ".txt",
    ".cfg",
    ".ini",
    ".cmake",
    ".meson",
    ".mk",
    ".md",
    ".gd",
    ".tscn",
    ".tres",
    ".blood",
})

_REAL_SOURCE_EXTS: frozenset[str] = frozenset({
    ".rs",
    ".go",
    ".ts",
    ".tsx",
    ".jsx",
    ".js",
    ".mjs",
    ".cjs",
    ".py",
    ".c",
    ".cc",
    ".cpp",
    ".h",
    ".hpp",
    ".sql",
    ".glsl",
    ".wgsl",
    ".frag",
    ".vert",
    ".hlsl",
    ".sh",
    ".ps1",
    ".java",
    ".kt",
    ".cs",
    ".rb",
    ".php",
    ".swift",
    ".zig",
    ".tf",
    ".gd",
    ".tscn",
    ".tres",
    ".blood",
})

_ORGANIC_PARENT_PREFIXES: dict[str, str] = {
    "crates": "crate",
    "cmd": "cmd",
    "pkg": "pkg",
    "src": "src",
    "services": "service",
    "apps": "app",
}

_PLACEHOLDER_FAMILIES: frozenset[str] = frozenset({
    "",
    "general",
    "unknown",
    "default",
    "none",
    "null",
    "na",
    "n_a",
    "misc",
    "other",
    "unspecified",
    "unspecified_rework",
})

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_EXT_RE = re.compile(r"\.[a-z0-9]{1,8}\b")
_FORBIDDEN_REWORK_RE = re.compile(r"\bunspecified[_\s-]*rework\b", re.IGNORECASE)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:/")
_POSIX_LOCAL_ABS_RE = re.compile(r"^/(?:Users|home|root|tmp|private/tmp|var/folders)/")


def _is_machine_local_abs_path(value: str) -> bool:
    """Return True if ``value`` looks like a machine-local absolute or UNC path."""
    norm = value.replace("\\", "/").strip()
    if not norm:
        return False
    if _WINDOWS_DRIVE_RE.match(norm):
        return True
    if norm.startswith("//"):
        return True
    if _POSIX_LOCAL_ABS_RE.match(norm):
        return True
    return False


def _sanitize_evidence_path(path_str: str) -> str:
    """Normalize to a repo-relative POSIX path, dropping machine-local absolutes."""
    if not isinstance(path_str, str):
        return ""
    norm = path_str.replace("\\", "/").strip()
    if not norm or _is_machine_local_abs_path(norm) or norm.startswith("/"):
        return ""
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.strip("/")


def validate_overlay_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Fail-closed pure-stdlib validator for domain overlay / stack-signal payloads.

    Raises ``ValueError`` on missing required keys, wrong types, non-finite
    numeric values (``NaN``/``Inf``), empty identifiers, out-of-range
    confidence, or machine-local absolute paths in ``evidence_files``.
    """
    if not isinstance(payload, Mapping):
        raise ValueError(f"overlay payload must be a mapping, got {type(payload).__name__}")

    required = (
        "domain",
        "label",
        "evidence_files",
        "keywords",
        "verification_invariants",
        "confidence",
    )
    missing = [key for key in required if key not in payload]
    if missing:
        raise ValueError(f"overlay payload missing required keys: {', '.join(missing)}")

    domain = payload["domain"]
    if not isinstance(domain, str) or not domain.strip():
        raise ValueError("overlay field 'domain' must be a non-empty string")
    domain_slug = _slugify(domain)
    if not domain_slug:
        raise ValueError("overlay field 'domain' must contain alphanumeric characters")

    label = payload["label"]
    if not isinstance(label, str) or not label.strip():
        raise ValueError("overlay field 'label' must be a non-empty string")

    raw_conf = payload["confidence"]
    if isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)):
        raise ValueError(f"overlay field 'confidence' must be numeric, got {type(raw_conf).__name__}")
    conf = float(raw_conf)
    if not math.isfinite(conf):
        raise ValueError(f"overlay field 'confidence' must be finite, got {raw_conf!r}")
    if conf < 0.0 or conf > 1.0:
        raise ValueError(f"overlay field 'confidence' must be in [0.0, 1.0], got {conf!r}")

    def _validate_str_seq(field_name: str) -> list[str]:
        raw = payload[field_name]
        if not isinstance(raw, (list, tuple)):
            raise ValueError(
                f"overlay field '{field_name}' must be a list or tuple of strings"
            )
        items: list[str] = []
        for idx, item in enumerate(raw):
            if not isinstance(item, str) or not item.strip():
                raise ValueError(
                    f"overlay field '{field_name}[{idx}]' must be a non-empty string"
                )
            items.append(item.strip())
        return items

    evidence_raw = _validate_str_seq("evidence_files")
    evidence_clean: list[str] = []
    for idx, ev in enumerate(evidence_raw):
        sanitized = _sanitize_evidence_path(ev)
        if not sanitized:
            raise ValueError(
                f"overlay field 'evidence_files[{idx}]' must be a repo-relative POSIX path"
            )
        evidence_clean.append(sanitized)

    keywords = _validate_str_seq("keywords")
    invariants = _validate_str_seq("verification_invariants")

    return {
        "domain": domain_slug,
        "label": label.strip(),
        "evidence_files": tuple(sorted(set(evidence_clean))),
        "keywords": tuple(dict.fromkeys(keywords)),
        "verification_invariants": tuple(dict.fromkeys(invariants)),
        "confidence": round(conf, 4),
    }

_GUARDRAIL_PHRASE = (
    "Stay strictly within owned globs; never expose secrets, bypass approvals, "
    "or weaken safety rails."
)


@dataclass(frozen=True)
class _StackSpec:
    domain: str
    label: str
    manifests: frozenset[str]
    manifest_prefixes: tuple[tuple[str, str], ...]
    extensions: frozenset[str]
    keywords: tuple[str, ...]
    invariants: tuple[str, ...]
    text_sample_tokens: tuple[str, ...] = ()


_STACK_SPECS: tuple[_StackSpec, ...] = (
    _StackSpec(
        domain="rust_systems",
        label="Rust Systems",
        manifests=frozenset({"cargo.toml", "cargo.lock"}),
        manifest_prefixes=(),
        extensions=frozenset({".rs"}),
        keywords=("rust", "cargo", "crate", "clippy", "rustfmt", "tokio", "serde"),
        invariants=("cargo check", "cargo test", "cargo clippy"),
    ),
    _StackSpec(
        domain="go_services",
        label="Go Services",
        manifests=frozenset({"go.mod", "go.sum"}),
        manifest_prefixes=(),
        extensions=frozenset({".go"}),
        keywords=("go", "golang", "gomod", "goroutine", "grpc", "gin", "chi"),
        invariants=("go test ./...", "go vet ./...", "go build ./..."),
    ),
    _StackSpec(
        domain="typescript_react",
        label="TypeScript & React",
        manifests=frozenset({"package.json", "tsconfig.json"}),
        manifest_prefixes=(),
        extensions=frozenset({".ts", ".tsx", ".jsx"}),
        keywords=(
            "typescript",
            "react",
            "next",
            "nextjs",
            "vite",
            "tsx",
            "jsx",
            "tsc",
            "frontend",
            "component",
            "hook",
        ),
        invariants=(
            "typecheck tsc --noEmit",
            "build/test scripts",
            "React hook/render invariants",
        ),
    ),
    _StackSpec(
        domain="python_backend",
        label="Python Backend",
        manifests=frozenset({"pyproject.toml", "setup.py", "setup.cfg"}),
        manifest_prefixes=(("requirements", ".txt"),),
        extensions=frozenset({".py"}),
        keywords=("python", "pytest", "pydantic", "fastapi", "django", "flask", "wheel"),
        invariants=("pytest", "py_compile/typecheck", "packaging/wheel smoke"),
    ),
    _StackSpec(
        domain="cpp_native",
        label="C/C++ Native",
        manifests=frozenset({"cmakelists.txt", "makefile", "meson.build"}),
        manifest_prefixes=(),
        extensions=frozenset({".c", ".cc", ".cpp", ".h", ".hpp"}),
        keywords=("cpp", "cmake", "meson", "ctest", "native", "clang", "gcc", "abi"),
        invariants=(
            "clean compile with warnings",
            "unit/ctest run",
            "memory/UB safety",
        ),
    ),
    _StackSpec(
        domain="ffmpeg_media",
        label="FFmpeg & Media Pipeline",
        manifests=frozenset(),
        manifest_prefixes=(),
        extensions=frozenset({
            ".mp4",
            ".mkv",
            ".mov",
            ".webm",
            ".wav",
            ".flac",
            ".glsl",
            ".wgsl",
            ".frag",
            ".vert",
            ".hlsl",
        }),
        keywords=(
            "ffmpeg",
            "ffprobe",
            "libavcodec",
            "libavformat",
            "libavfilter",
            "gstreamer",
            "opencl",
            "vulkan",
            "media",
            "video",
            "audio",
            "codec",
            "shader",
            "transcode",
        ),
        invariants=(
            "codec/container probe with ffprobe",
            "frame/audio sync & exit-code checks",
            "deterministic media pipeline output",
        ),
        text_sample_tokens=_MEDIA_TEXT_TOKENS,
    ),
    _StackSpec(
        domain="sql_data",
        label="SQL & Data Layer",
        manifests=frozenset({"schema.prisma", "dbt_project.yml", "alembic.ini"}),
        manifest_prefixes=(),
        extensions=frozenset({".sql"}),
        keywords=(
            "sql",
            "postgres",
            "sqlite",
            "mysql",
            "prisma",
            "dbt",
            "alembic",
            "migration",
            "schema",
            "database",
            "query",
        ),
        invariants=(
            "migration reversibility/idempotency",
            "parameterized queries",
            "schema constraint checks",
        ),
    ),
    _StackSpec(
        domain="infra_containers",
        label="Infrastructure & Containers",
        manifests=frozenset({"dockerfile", "chart.yaml", "kustomization.yaml"}),
        manifest_prefixes=(
            ("docker-compose", ".yml"),
            ("docker-compose", ".yaml"),
        ),
        extensions=frozenset({".tf", ".tfvars"}),
        keywords=(
            "docker",
            "dockerfile",
            "compose",
            "terraform",
            "helm",
            "kustomize",
            "kubernetes",
            "k8s",
            "container",
            "infra",
        ),
        invariants=(
            "container build/validate",
            "config syntax lint",
            "least-privilege & zero-secret hygiene",
        ),
    ),
    _StackSpec(
        domain="godot_gdscript",
        label="Godot GDScript & Scenes",
        manifests=frozenset({"project.godot"}),
        manifest_prefixes=(),
        extensions=frozenset({".gd", ".tscn", ".tres"}),
        keywords=(
            "godot",
            "gdscript",
            "tscn",
            "tres",
            "preload",
            "class_name",
            "extends",
            "signal",
            "node",
            "scene",
        ),
        invariants=(
            "godot --headless --check-only",
            "gdscript parse/scene integrity",
            "res:// preload path resolution",
        ),
    ),
    _StackSpec(
        domain="blood_native",
        label="Blood Native Systems",
        manifests=frozenset({"package.blood"}),
        manifest_prefixes=(),
        extensions=frozenset({".blood"}),
        keywords=(
            "blood",
            "effect",
            "handler",
            "service",
            "needs",
            "fails",
            "package.blood",
            "blood-native",
        ),
        invariants=(
            "blood check",
            "blood test",
            "typed effects needs/fails verification",
        ),
    ),
)

_STACK_BY_DOMAIN: dict[str, _StackSpec] = {spec.domain: spec for spec in _STACK_SPECS}
_EXT_TO_STACK: dict[str, str] = {}
for _spec in _STACK_SPECS:
    for _ext in _spec.extensions:
        _EXT_TO_STACK[_ext] = _spec.domain

_TS_REACT_DEP_TOKENS: frozenset[str] = frozenset({
    "react",
    "react-dom",
    "next",
    "vite",
    "tsx",
    "typescript",
    "@vitejs/plugin-react",
})


@dataclass(frozen=True)
class PolyglotStackSignal:
    """Normalized signal describing a detected stack or organic repo module."""

    domain: str
    label: str
    evidence_files: tuple[str, ...]
    keywords: tuple[str, ...]
    verification_invariants: tuple[str, ...]
    confidence: float

    def __post_init__(self) -> None:
        normalized_domain = _slugify(self.domain) or "general"
        object.__setattr__(self, "domain", normalized_domain)
        try:
            raw_conf = float(self.confidence)
        except (TypeError, ValueError):
            raw_conf = 0.0
        clamped = min(1.0, max(0.0, raw_conf))
        object.__setattr__(self, "confidence", round(clamped, 4))


def _slugify(value: str | None) -> str:
    if not value:
        return ""
    cleaned = _SLUG_CLEAN_RE.sub("_", str(value).strip().lower()).strip("_")
    return cleaned


def _tokenize(text: str) -> list[str]:
    if not text:
        return []
    return [tok for tok in _TOKEN_SPLIT_RE.split(text.lower()) if tok]


def _unique_sorted_evidence(paths: set[str] | list[str]) -> tuple[str, ...]:
    if not paths:
        return ()
    cleaned = {sanitized for p in paths if (sanitized := _sanitize_evidence_path(p))}
    if not cleaned:
        return ()
    return tuple(sorted(cleaned)[:_MAX_EVIDENCE_FILES])


def _read_text_sample(path: Path) -> str:
    try:
        with path.open("rb") as handle:
            raw = handle.read(_SAMPLE_READ_BYTES)
    except OSError:
        return ""
    if b"\x00" in raw:
        return ""
    return raw.decode("utf-8", errors="ignore")


def _matches_manifest_prefix(filename_lower: str, spec: _StackSpec) -> bool:
    for prefix, suffix in spec.manifest_prefixes:
        if filename_lower.startswith(prefix) and filename_lower.endswith(suffix):
            return True
    return False


def _package_json_hints(sample: str) -> tuple[bool, list[str]]:
    """Return whether package.json indicates React/TS/Vite/Next and matched tokens."""
    if not sample:
        return False, []
    matched: list[str] = []
    try:
        data = json.loads(sample)
    except (ValueError, TypeError):
        lowered = sample.lower()
        for token in ("react", "next", "vite", "tsx", "typescript"):
            if f'"{token}"' in lowered:
                matched.append(token)
        return bool(matched), matched

    if not isinstance(data, dict):
        return False, []

    deps: dict[str, object] = {}
    for key in ("dependencies", "devDependencies", "peerDependencies"):
        section = data.get(key)
        if isinstance(section, dict):
            deps.update(section)

    dep_keys = {str(k).lower() for k in deps}
    for token in ("react", "react-dom", "next", "vite", "tsx", "typescript"):
        if token in dep_keys:
            matched.append(token)
    if any(k.startswith("@types/react") or k == "@vitejs/plugin-react" for k in dep_keys):
        if "react" not in matched:
            matched.append("react")

    scripts = data.get("scripts")
    if isinstance(scripts, dict):
        script_text = " ".join(str(v).lower() for v in scripts.values())
        for token in ("tsc", "vite", "next", "tsx"):
            if re.search(rf"\b{re.escape(token)}\b", script_text) and token not in matched:
                matched.append(token)

    return bool(dep_keys & _TS_REACT_DEP_TOKENS or matched), matched


def normalize_core_role(role: str) -> str:
    """Normalize any role label or alias to a canonical core workflow role.

    Never raises ``ValueError``; unrecognized inputs fall back to
    ``"coordinator"``.
    """
    if not isinstance(role, str):
        return "coordinator"
    normalized = _slugify(role.replace("-", " ").replace("/", " "))
    if not normalized:
        return "coordinator"
    if normalized in _CORE_ROLE_SET:
        return normalized
    if normalized in ROLE_ALIAS_MAP:
        return ROLE_ALIAS_MAP[normalized]

    # Check longest meaningful compound sub-phrases / prefix-suffix tokens.
    tokens = [tok for tok in normalized.split("_") if tok]
    for tok in tokens:
        if tok in _CORE_ROLE_SET:
            return tok
    for tok in tokens:
        mapped = ROLE_ALIAS_MAP.get(tok)
        if mapped and tok != "unknown":
            return mapped
    return "coordinator"


def probe_repo_stack(
    repo_root: Path | str,
    *,
    max_scan_files: int = 2000,
) -> list[PolyglotStackSignal]:
    """Probe a repository directory for polyglot tech stacks and organic modules.

    Returns signals sorted by descending ``confidence``, then ``domain``.
    Returns ``[]`` if ``repo_root`` does not exist or cannot be inspected.
    """
    try:
        root = Path(repo_root)
        if not root.exists() or not root.is_dir():
            return []
        root_resolved = root.resolve()
    except OSError:
        return []

    budget = max(0, int(max_scan_files))
    if budget == 0:
        return []

    stack_manifests: dict[str, set[str]] = {spec.domain: set() for spec in _STACK_SPECS}
    stack_sources: dict[str, set[str]] = {spec.domain: set() for spec in _STACK_SPECS}
    stack_source_counts: dict[str, int] = {spec.domain: 0 for spec in _STACK_SPECS}
    stack_extra_keywords: dict[str, set[str]] = {spec.domain: set() for spec in _STACK_SPECS}
    media_text_hits: set[str] = set()
    ts_package_json_confirmed = False

    # Track organic top-level code directories: (parent_dir, child_name)
    organic_sources: dict[tuple[str, str], list[str]] = {}
    organic_counts: dict[tuple[str, str], int] = {}
    organic_manifests: dict[tuple[str, str], list[str]] = {}
    organic_langs: dict[tuple[str, str], Counter[str]] = {}

    scanned = 0
    try:
        walker = os.walk(root_resolved, topdown=True, onerror=lambda _err: None)
        for current_dir, dirnames, filenames in walker:
            dirnames[:] = sorted(
                d for d in dirnames if d not in _PRUNED_DIRS and not d.startswith(".git")
            )
            filenames_sorted = sorted(filenames)
            cur_path = Path(current_dir)
            try:
                rel_dir = cur_path.relative_to(root_resolved)
                rel_parts = rel_dir.parts
            except ValueError:
                continue

            for filename in filenames_sorted:
                if scanned >= budget:
                    break
                scanned += 1
                file_path = cur_path / filename
                rel_posix = (rel_dir / filename).as_posix() if rel_parts else filename
                name_lower = filename.lower()
                ext_lower = file_path.suffix.lower()

                is_manifest_for_organic = False
                for spec in _STACK_SPECS:
                    if name_lower in spec.manifests or _matches_manifest_prefix(name_lower, spec):
                        if spec.domain == "typescript_react" and name_lower == "package.json":
                            sample = _read_text_sample(file_path)
                            is_ts_react, matched_tokens = _package_json_hints(sample)
                            if is_ts_react:
                                ts_package_json_confirmed = True
                                stack_manifests[spec.domain].add(rel_posix)
                                stack_extra_keywords[spec.domain].update(matched_tokens)
                                is_manifest_for_organic = True
                            if sample and _MEDIA_TEXT_PATTERN.search(sample):
                                media_text_hits.add(rel_posix)
                                for match in _MEDIA_TEXT_PATTERN.findall(sample):
                                    stack_extra_keywords["ffmpeg_media"].add(match.lower())
                        else:
                            stack_manifests[spec.domain].add(rel_posix)
                            is_manifest_for_organic = True

                    if ext_lower and ext_lower in spec.extensions:
                        stack_source_counts[spec.domain] += 1
                        if len(stack_sources[spec.domain]) < _MAX_EVIDENCE_FILES * 2:
                            stack_sources[spec.domain].add(rel_posix)

                # Inspect bounded sample for media references on manifests/scripts/sources.
                if (
                    name_lower in {
                        "cargo.toml",
                        "pyproject.toml",
                        "cmakelists.txt",
                        "makefile",
                        "meson.build",
                        "dockerfile",
                        "go.mod",
                    }
                    or ext_lower in _TEXT_SAMPLE_EXTS
                    or _matches_manifest_prefix(name_lower, _STACK_BY_DOMAIN["python_backend"])
                ) and not (name_lower == "package.json"):
                    sample = _read_text_sample(file_path)
                    if sample:
                        hits = _MEDIA_TEXT_PATTERN.findall(sample)
                        if hits:
                            media_text_hits.add(rel_posix)
                            for hit in hits:
                                stack_extra_keywords["ffmpeg_media"].add(hit.lower())

                # Track organic top-level code directories.
                if len(rel_parts) >= 2:
                    parent = rel_parts[0].lower()
                    child = rel_parts[1]
                    if parent in _ORGANIC_PARENT_PREFIXES and not child.startswith("."):
                        key = (parent, child)
                        if is_manifest_for_organic:
                            organic_manifests.setdefault(key, []).append(rel_posix)
                        if ext_lower in _REAL_SOURCE_EXTS:
                            organic_counts[key] = organic_counts.get(key, 0) + 1
                            bucket = organic_sources.setdefault(key, [])
                            if len(bucket) < _MAX_EVIDENCE_FILES:
                                bucket.append(rel_posix)
                            lang_domain = _EXT_TO_STACK.get(ext_lower)
                            if lang_domain:
                                organic_langs.setdefault(key, Counter())[lang_domain] += 1

            if scanned >= budget:
                break
    except OSError:
        return []

    signals: list[PolyglotStackSignal] = []

    for spec in _STACK_SPECS:
        manifests = stack_manifests[spec.domain]
        sources = stack_sources[spec.domain]
        src_count = stack_source_counts[spec.domain]
        extra_kw = stack_extra_keywords[spec.domain]

        if spec.domain == "ffmpeg_media":
            if src_count == 0 and not media_text_hits:
                continue
            conf = 0.0
            if src_count > 0:
                conf += min(0.55, 0.25 + 0.08 * src_count)
            if media_text_hits:
                conf += min(0.45, 0.20 + 0.05 * len(media_text_hits))
            evidence = _unique_sorted_evidence(sources | media_text_hits)
        else:
            if not manifests and src_count == 0:
                continue
            if spec.domain == "typescript_react" and manifests and not src_count and not ts_package_json_confirmed:
                # Only tsconfig.json was found without package.json confirmation or TS/React files.
                conf = 0.45
            else:
                conf = 0.0
                if manifests:
                    conf += min(0.65, 0.45 + 0.10 * (len(manifests) - 1))
                if src_count > 0:
                    conf += min(0.35, 0.12 + 0.04 * src_count)
            evidence = _unique_sorted_evidence(manifests | sources)

        keywords = tuple(dict.fromkeys((*spec.keywords, *sorted(extra_kw))))
        signals.append(
            PolyglotStackSignal(
                domain=spec.domain,
                label=spec.label,
                evidence_files=evidence,
                keywords=keywords,
                verification_invariants=spec.invariants,
                confidence=conf,
            )
        )

    # Emit organic top-level directory signals for non-trivial code directories.
    for (parent, child), src_count in sorted(organic_counts.items()):
        if src_count <= 0:
            continue
        child_slug = _slugify(child)
        if not child_slug:
            continue
        prefix = _ORGANIC_PARENT_PREFIXES[parent]
        domain = f"{prefix}_{child_slug}"
        if domain in _STACK_BY_DOMAIN:
            continue

        manifest_list = organic_manifests.get((parent, child), [])
        evidence = _unique_sorted_evidence(manifest_list + organic_sources.get((parent, child), []))
        conf = min(0.92, 0.35 + 0.06 * src_count + (0.15 if manifest_list else 0.0))

        lang_counts = organic_langs.get((parent, child))
        if lang_counts:
            dominant_domain = lang_counts.most_common(1)[0][0]
            dominant_spec = _STACK_BY_DOMAIN.get(dominant_domain)
            invariants = (
                dominant_spec.invariants
                if dominant_spec is not None
                else ("module unit tests", "static lint/typecheck", "minimal diff scope")
            )
            extra_kw = dominant_spec.keywords[:4] if dominant_spec is not None else ()
        else:
            invariants = ("module unit tests", "static lint/typecheck", "minimal diff scope")
            extra_kw = ()

        child_tokens = tuple(tok for tok in _tokenize(child) if len(tok) >= 2)
        keywords = tuple(dict.fromkeys((prefix, parent, child_slug, *child_tokens, *extra_kw)))
        label = f"{prefix.capitalize()} {child}"
        signals.append(
            PolyglotStackSignal(
                domain=domain,
                label=label,
                evidence_files=evidence,
                keywords=keywords,
                verification_invariants=invariants,
                confidence=conf,
            )
        )

    signals.sort(key=lambda sig: (-sig.confidence, sig.domain))
    return signals


def infer_task_family(
    raw_task_family: str | None,
    *,
    task_text: str = "",
    tags: Sequence[str] = (),
    owned_globs: Sequence[str] = (),
    repo_signals: Sequence[PolyglotStackSignal] = (),
) -> str:
    """Infer a semantic task family slug from raw label, globs, tags, text, and signals."""
    if raw_task_family is not None:
        raw_slug = _slugify(raw_task_family)
        if raw_slug and raw_slug not in _PLACEHOLDER_FAMILIES and not raw_slug.isdigit():
            return raw_slug

    globs_lower = [str(g).strip().lower().replace("\\", "/") for g in owned_globs if str(g).strip()]
    glob_exts = set()
    glob_tokens: set[str] = set()
    glob_basenames: set[str] = set()
    for glob in globs_lower:
        glob_tokens.update(_tokenize(glob))
        glob_exts.update(_EXT_RE.findall(glob))
        base = glob.rsplit("/", 1)[-1]
        if base and "*" not in base:
            glob_basenames.add(base)

    tag_slugs = {_slugify(str(t)) for t in tags if str(t).strip()}
    tag_tokens: set[str] = set()
    for t in tags:
        tag_tokens.update(_tokenize(str(t)))

    text_lower = str(task_text or "").lower()
    text_tokens = set(_tokenize(text_lower))
    text_exts = set(_EXT_RE.findall(text_lower))

    if not glob_tokens and not glob_exts and not tag_tokens and not text_tokens:
        return "general"

    scores: dict[str, float] = {}
    signal_conf: dict[str, float] = {}

    # Score provided repository signals (includes dynamic organic modules).
    for sig in repo_signals:
        domain = sig.domain
        if domain in _PLACEHOLDER_FAMILIES:
            continue
        signal_conf[domain] = max(signal_conf.get(domain, 0.0), sig.confidence)
        score = 0.0
        domain_tokens = {tok for tok in domain.split("_") if len(tok) >= 2}
        kw_set = {k.lower() for k in sig.keywords if k}

        # Evidence path overlap against owned_globs (highest weight)
        for ev in sig.evidence_files:
            ev_lower = ev.lower()
            ev_base = ev_lower.rsplit("/", 1)[-1]
            ev_dir_parts = set(_tokenize(ev_lower.rsplit("/", 1)[0])) if "/" in ev_lower else set()
            if ev_base in glob_basenames:
                score += 6.0
            if any(ev_lower == g or (g.endswith("/**") and ev_lower.startswith(g[:-3])) for g in globs_lower):
                score += 6.0
            dir_overlap = glob_tokens & ev_dir_parts
            if dir_overlap:
                score += 2.0 * min(len(dir_overlap), 2)

        # Domain / keyword overlap against globs, tags, text
        if domain in tag_slugs:
            score += 4.5
        if domain in _slugify(text_lower):
            score += 2.5

        glob_kw_hits = glob_tokens & (kw_set | domain_tokens)
        score += 4.0 * len(glob_kw_hits)

        tag_kw_hits = tag_tokens & (kw_set | domain_tokens)
        score += 3.0 * len(tag_kw_hits)

        text_kw_hits = text_tokens & (kw_set | domain_tokens)
        score += 1.8 * len(text_kw_hits)

        if score > 0:
            scores[domain] = max(scores.get(domain, 0.0), score)

    # Score built-in stack profiles directly (works even without repo_signals).
    for spec in _STACK_SPECS:
        score = 0.0
        domain = spec.domain
        domain_tokens = {tok for tok in domain.split("_") if len(tok) >= 2}
        kw_set = {k.lower() for k in spec.keywords}

        glob_ext_hits = glob_exts & spec.extensions
        score += 5.5 * len(glob_ext_hits)

        glob_manifest_hits = glob_basenames & spec.manifests
        score += 6.0 * len(glob_manifest_hits)

        glob_kw_hits = glob_tokens & (kw_set | domain_tokens)
        score += 4.0 * len(glob_kw_hits)

        if domain in tag_slugs:
            score += 4.5
        tag_kw_hits = tag_tokens & (kw_set | domain_tokens)
        score += 3.0 * len(tag_kw_hits)

        text_ext_hits = text_exts & spec.extensions
        score += 2.2 * len(text_ext_hits)
        text_kw_hits = text_tokens & (kw_set | domain_tokens)
        score += 1.8 * len(text_kw_hits)

        if score > 0:
            scores[domain] = max(scores.get(domain, 0.0), score)

    if not scores:
        return "general"

    # Break ties using repo signal confidence (only for candidates with >0 match score).
    ranked = sorted(
        scores.items(),
        key=lambda item: (-(item[1] + 0.25 * signal_conf.get(item[0], 0.0)), item[0]),
    )
    return ranked[0][0]


def _sanitize_failure_modes(failure_modes: Sequence[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for mode in failure_modes:
        if not mode:
            continue
        text = _FORBIDDEN_REWORK_RE.sub("", str(mode))
        text = re.sub(r"\s+", " ", text).strip(" ;,.-")
        if not text:
            continue
        key = text.lower()
        if key in {"unspecified", "unknown", "none", "n/a"} or key in seen:
            continue
        seen.add(key)
        cleaned.append(text)
    return cleaned


def _matching_signals(
    domain_slug: str,
    signals: Sequence[PolyglotStackSignal],
) -> tuple[list[PolyglotStackSignal], list[PolyglotStackSignal]]:
    exact: list[PolyglotStackSignal] = []
    loose: list[PolyglotStackSignal] = []
    domain_tokens = {tok for tok in domain_slug.split("_") if len(tok) >= 2}

    for sig in signals:
        sig_domain = _slugify(sig.domain)
        if sig_domain == domain_slug:
            exact.append(sig)
            continue
        sig_tokens = {tok for tok in sig_domain.split("_") if len(tok) >= 2}
        if (
            (domain_tokens and (domain_tokens & sig_tokens))
            or (domain_slug and domain_slug in sig_domain)
            or (sig_domain and sig_domain in domain_slug)
        ):
            loose.append(sig)

    exact.sort(key=lambda s: (-s.confidence, s.domain))
    loose.sort(key=lambda s: (-s.confidence, s.domain))
    return exact, loose


def synthesize_domain_instructions(
    domain: str,
    base_role: str,
    *,
    signals: Sequence[PolyglotStackSignal] = (),
    failure_modes: Sequence[str] = (),
    max_chars: int = 800,
) -> str:
    """Generate firewall-safe, toolchain-grounded specialist instructions.

    The returned string length is strictly within ``[100, min(max_chars, 1200)]``
    (with ``max_chars`` clamped to at least 100).
    """
    try:
        requested = int(max_chars)
    except (TypeError, ValueError):
        requested = 800
    limit = min(max(requested, 100), 1200)

    domain_slug = _slugify(domain) or "general"
    role = normalize_core_role(base_role)
    sanitized_failures = _sanitize_failure_modes(failure_modes)

    exact_sigs, loose_sigs = _matching_signals(domain_slug, signals)
    selected_sigs = exact_sigs + loose_sigs

    invariants: list[str] = []
    evidence: list[str] = []
    for sig in selected_sigs:
        for inv in sig.verification_invariants:
            inv_clean = _FORBIDDEN_REWORK_RE.sub("", inv).strip()
            if inv_clean and inv_clean not in invariants:
                invariants.append(inv_clean)
        for ev in sig.evidence_files[:3]:
            ev_clean = _sanitize_evidence_path(ev)
            if ev_clean and ev_clean not in evidence:
                evidence.append(ev_clean)

    evidence = sorted(set(evidence))

    if not invariants:
        builtin = _STACK_BY_DOMAIN.get(domain_slug)
        if builtin is not None:
            invariants.extend(builtin.invariants)
        else:
            invariants.extend(("targeted unit tests", "static lint/typecheck", "diff hygiene"))

    domain_label = domain_slug.replace("_", " ")
    header = f"Role: {role} | Domain: {domain_label}."
    guardrail = _GUARDRAIL_PHRASE

    def _assemble(inv_list: list[str], fail_list: list[str], ev_list: list[str]) -> str:
        parts = [header]
        if inv_list:
            parts.append("Verify: " + "; ".join(inv_list) + ".")
        if fail_list:
            parts.append("Avoid prior failure modes: " + "; ".join(fail_list) + ".")
        if ev_list:
            parts.append("Key files: " + ", ".join(ev_list) + ".")
        parts.append(guardrail)
        return " ".join(parts)

    inv_cur = list(invariants[:6])
    fail_cur = list(sanitized_failures[:4])
    ev_cur = list(evidence[:4])

    result = _assemble(inv_cur, fail_cur, ev_cur)
    while len(result) > limit and ev_cur:
        ev_cur.pop()
        result = _assemble(inv_cur, fail_cur, ev_cur)
    while len(result) > limit and len(fail_cur) > 1:
        fail_cur.pop()
        result = _assemble(inv_cur, fail_cur, ev_cur)
    while len(result) > limit and len(inv_cur) > 2:
        inv_cur.pop()
        result = _assemble(inv_cur, fail_cur, ev_cur)
    while len(result) > limit and fail_cur:
        fail_cur.pop()
        result = _assemble(inv_cur, fail_cur, ev_cur)
    while len(result) > limit and len(inv_cur) > 1:
        inv_cur.pop()
        result = _assemble(inv_cur, fail_cur, ev_cur)

    # Defensive sanitization so the forbidden token can never leak.
    result = _FORBIDDEN_REWORK_RE.sub("", result)
    result = re.sub(r"\s+", " ", result).strip()

    if len(result) > limit:
        # Preserve the opening header and safety rail when tight limits are requested.
        short_guard = "Stay in owned globs; no secrets or bypassed approvals."
        compact = f"{header} {short_guard}"
        if len(compact) <= limit:
            result = compact
        else:
            result = compact[: limit - 1].rstrip(" ;,") + "."

    if len(result) < 100:
        additions = (
            " Attach concrete verification receipts for every claim before reporting completion.",
            " Attach verification receipts for every claim.",
            " Verify all changes before completion.",
            " Follow repository conventions.",
            " Keep diffs minimal and verified.",
        )
        for phrase in additions:
            if len(result) >= 100:
                break
            if len(result) + len(phrase) <= limit:
                result = result + phrase
        if len(result) < 100:
            # Pad to exact lower bound with clean prose slice ending at limit.
            extra = " Verify changes, keep diffs minimal, and attach receipts."
            combined = f"{result}{extra}"
            result = combined[:limit]
            if len(result) == limit and not result.endswith("."):
                result = result[:-1] + "."

    return result
