"""Self-registering cellular stack adapter registry.

Any language, runtime, framework, or engine stack can drop in as a
self-registering cell using ``@register_stack_adapter`` without editing
the detector.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

BLOOD_S0_POLYGLOT_STACK_IDS: frozenset[str] = frozenset(
    {"python", "typescript", "blood", "rust", "go"}
)


@dataclass(frozen=True)
class RepoSnapshot:
    """Immutable single-pass view of a repository for zero-rewalk adapter inspection."""

    repo_root: Path
    rel_files: tuple[str, ...]
    top_dirs: tuple[str, ...]
    ext_counts: dict[str, int] = field(default_factory=dict)
    manifest_cache: dict[str, str] = field(default_factory=dict)

    def has_file(self, rel_path: str) -> bool:
        normalized = rel_path.replace("\\", "/").lstrip("./")
        return normalized in self._file_set()

    def _file_set(self) -> frozenset[str]:
        cached = getattr(self, "_cached_file_set", None)
        if cached is None:
            cached = frozenset(self.rel_files)
            object.__setattr__(self, "_cached_file_set", cached)
        return cached

    def find_files_named(self, filename: str) -> list[str]:
        target = filename.lower()
        return [
            p for p in self.rel_files
            if p.rsplit("/", 1)[-1].lower() == target
        ]

    def files_matching_ext(self, ext: str) -> list[str]:
        norm = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        return [p for p in self.rel_files if p.lower().endswith(norm)]

    def read_manifest(self, rel_path: str, max_bytes: int = 65536) -> str:
        if max_bytes <= 0 or "\x00" in rel_path:
            return ""
        normalized = rel_path.replace("\\", "/").lstrip("./")
        if not normalized or ".." in normalized.split("/"):
            return ""
        if normalized in self.manifest_cache:
            return self.manifest_cache[normalized]
        full = self.repo_root / normalized
        try:
            root_resolved = self.repo_root.resolve()
            full_resolved = full.resolve()
            if root_resolved != full_resolved and root_resolved not in full_resolved.parents:
                return ""
        except OSError:
            return ""
        if not full.is_file():
            return ""
        try:
            with full.open("rb") as fh:
                raw = fh.read(max_bytes)
            text = raw.decode("utf-8", errors="replace")
        except OSError:
            text = ""
        self.manifest_cache[normalized] = text
        return text


@dataclass
class StackDetection:
    """Structured detection result emitted by a single stack adapter cell."""

    stack_id: str
    display_name: str
    confidence: float
    evidence_files: list[str] = field(default_factory=list)
    build_commands: list[str] = field(default_factory=list)
    test_commands: list[str] = field(default_factory=list)
    verify_commands: list[str] = field(default_factory=list)
    lint_commands: list[str] = field(default_factory=list)
    risk_globs: list[str] = field(default_factory=list)
    owned_globs: list[str] = field(default_factory=list)
    domain_cartridges: list[str] = field(default_factory=list)
    smartscripts: list[str] = field(default_factory=list)
    recommended_specialists: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@runtime_checkable
class StackAdapter(Protocol):
    """Protocol implemented by every self-registering stack adapter cell."""

    stack_id: str
    display_name: str
    priority: int

    def detect(self, snapshot: RepoSnapshot) -> StackDetection | None: ...


@dataclass(frozen=True)
class FunctionStackAdapter:
    """Adapter wrapper created by ``@register_stack_adapter``."""

    stack_id: str
    display_name: str
    detector_fn: Callable[[RepoSnapshot], StackDetection | None]
    priority: int = 100

    def detect(self, snapshot: RepoSnapshot) -> StackDetection | None:
        return self.detector_fn(snapshot)


_ADAPTER_REGISTRY: dict[str, StackAdapter] = {}


def register_stack_adapter(
    stack_id: str,
    *,
    display_name: str = "",
    priority: int = 100,
) -> Callable[[Callable[[RepoSnapshot], StackDetection | None]], Callable[[RepoSnapshot], StackDetection | None]]:
    """Decorator to self-register a stack adapter cell into the global registry."""
    if not isinstance(stack_id, str) or not stack_id.strip():
        raise ValueError("stack_id must be a non-empty string")

    def _decorator(
        fn: Callable[[RepoSnapshot], StackDetection | None],
    ) -> Callable[[RepoSnapshot], StackDetection | None]:
        adapter = FunctionStackAdapter(
            stack_id=stack_id,
            display_name=display_name or stack_id,
            detector_fn=fn,
            priority=priority,
        )
        _ADAPTER_REGISTRY[stack_id] = adapter
        fn.__stack_adapter__ = adapter
        return fn

    return _decorator


def unregister_stack_adapter(stack_id: str) -> bool:
    """Remove a registered stack adapter by ``stack_id`` (useful for tests/plugins)."""
    return _ADAPTER_REGISTRY.pop(stack_id, None) is not None


def get_registered_adapters() -> list[StackAdapter]:
    """Return all registered stack adapters sorted deterministically by (priority, stack_id)."""
    return sorted(_ADAPTER_REGISTRY.values(), key=lambda a: (a.priority, a.stack_id))


def discover_adapters() -> list[StackAdapter]:
    """Return all discovered stack adapter cells (idempotent)."""
    return get_registered_adapters()


def _has_recorded_stack_discovery(ops_dir: Path, detected_ids: list[str]) -> bool:
    """Return True if *ops_dir* already logged this exact stack discovery."""
    ledger = ops_dir / "capability_ledger.jsonl"
    if not ledger.is_file():
        return False
    try:
        for raw_line in ledger.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                continue
            if row.get("capability_id") != __name__:
                continue
            detail = row.get("detail")
            if not isinstance(detail, dict):
                continue
            if detail.get("event") != "stack_adapter_registry_discovered":
                continue
            effect = detail.get("decision_effect")
            if isinstance(effect, dict):
                delta = effect.get("behavioral_delta")
                if isinstance(delta, dict) and delta.get("after") == detected_ids:
                    return True
    except (OSError, json.JSONDecodeError):
        return False
    return False


def resolve_stack_detect_s0_binary(repo_root: str | Path | None = None) -> Path | None:
    """Locate the compiled Pure-Blood S0 ``stack_detect_s0`` binary if present."""
    env_bin = os.environ.get("FRACTALPUS_STACK_DETECT_S0_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file():
            return candidate

    roots: list[Path] = []
    if repo_root is not None:
        roots.append(Path(repo_root).resolve())
    pkg_root = Path(__file__).resolve().parents[2]
    if pkg_root not in roots:
        roots.append(pkg_root)

    exe_names = (
        ("stack_detect_s0.exe", "stack_detect_s0")
        if os.name == "nt"
        else ("stack_detect_s0", "stack_detect_s0.exe")
    )
    for root in roots:
        crate_dir = root / "fractalpus-native" / "stack_detect_s0"
        for rel_parent in (
            crate_dir / "target" / "release",
            crate_dir / "target" / "debug",
            crate_dir,
        ):
            for exe_name in exe_names:
                candidate = rel_parent / exe_name
                if candidate.is_file():
                    return candidate
    return None


def run_blood_stack_detect_s0(
    snapshot: RepoSnapshot,
    *,
    repo_root: str | Path | None = None,
    allow_blood_s0: bool = True,
) -> tuple[dict[str, StackDetection] | None, dict[str, Any]]:
    """Invoke the compiled Blood S0 stack detector with graceful Python fallback."""
    t0 = time.perf_counter()
    if not allow_blood_s0:
        return None, {
            "backend": "python_fallback",
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "binary_path": None,
            "detected_stacks": [],
            "fallback_reason": "disabled",
        }

    bin_path = resolve_stack_detect_s0_binary(repo_root or snapshot.repo_root)
    if bin_path is None:
        return None, {
            "backend": "python_fallback",
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "binary_path": None,
            "detected_stacks": [],
            "fallback_reason": "binary_not_found",
        }

    pkg_files = snapshot.find_files_named("package.json")
    pkg = _parse_package_json(snapshot, pkg_files[0]) if pkg_files else {}
    deps = _extract_pkg_dependencies(pkg)
    raw_scripts = pkg.get("scripts")
    scripts = raw_scripts if isinstance(raw_scripts, dict) else {}

    pyprojects = snapshot.find_files_named("pyproject.toml")
    pyproject_text = snapshot.read_manifest(pyprojects[0]) if pyprojects else ""

    payload = {
        "op": "detect",
        "rel_files": list(snapshot.rel_files),
        "top_dirs": list(snapshot.top_dirs),
        "package_json_has_ts": "typescript" in deps,
        "package_json_has_build": "build" in scripts,
        "package_json_has_test": "test" in scripts,
        "package_json_has_lint": "lint" in scripts,
        "pyproject_has_ruff": "ruff" in pyproject_text,
        "pyproject_has_mypy": "mypy" in pyproject_text,
    }

    try:
        proc = subprocess.run(
            [str(bin_path)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return None, {
            "backend": "python_fallback",
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "binary_path": str(bin_path),
            "detected_stacks": [],
            "fallback_reason": "timeout",
        }
    except OSError as exc:
        return None, {
            "backend": "python_fallback",
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "binary_path": str(bin_path),
            "detected_stacks": [],
            "fallback_reason": f"os_error:{exc.__class__.__name__}",
        }

    if proc.returncode != 0:
        return None, {
            "backend": "python_fallback",
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "binary_path": str(bin_path),
            "detected_stacks": [],
            "fallback_reason": f"exit_code:{proc.returncode}",
        }

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None, {
            "backend": "python_fallback",
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "binary_path": str(bin_path),
            "detected_stacks": [],
            "fallback_reason": "invalid_json",
        }

    if not isinstance(data, dict) or not data.get("ok") or not isinstance(data.get("stacks"), list):
        return None, {
            "backend": "python_fallback",
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "binary_path": str(bin_path),
            "detected_stacks": [],
            "fallback_reason": "invalid_response_schema",
        }

    by_id: dict[str, StackDetection] = {}
    detected_ids: list[str] = []

    def _str_list(val: Any) -> list[str]:
        return [str(x) for x in val] if isinstance(val, list) else []

    for item in data["stacks"]:
        if not isinstance(item, dict):
            continue
        stack_id = str(item.get("stack_id", "")).strip()
        if not stack_id:
            continue
        try:
            confidence = float(item.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        if not math.isfinite(confidence):
            confidence = 0.0
        confidence = max(0.0, min(1.0, confidence))
        det = StackDetection(
            stack_id=stack_id,
            display_name=str(item.get("display_name", stack_id)),
            confidence=confidence,
            evidence_files=_str_list(item.get("evidence_files")),
            build_commands=_str_list(item.get("build_commands")),
            test_commands=_str_list(item.get("test_commands")),
            verify_commands=_str_list(item.get("verify_commands")),
            lint_commands=_str_list(item.get("lint_commands")),
            risk_globs=_str_list(item.get("risk_globs")),
            owned_globs=_str_list(item.get("owned_globs")),
            domain_cartridges=_str_list(item.get("domain_cartridges")),
            smartscripts=_str_list(item.get("smartscripts")),
            recommended_specialists=_str_list(item.get("recommended_specialists")),
        )
        by_id[stack_id] = det
        detected_ids.append(stack_id)

    receipt = {
        "backend": "blood_s0",
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "binary_path": str(bin_path),
        "detected_stacks": detected_ids,
        "fallback_reason": None,
    }
    return by_id, receipt


def detect_registered_stacks(
    snapshot: RepoSnapshot,
    *,
    ops_dir: Path | None = None,
    receipt_out: dict[str, Any] | None = None,
    allow_blood_s0: bool = True,
) -> list[StackDetection]:
    """Dispatch the discovered registry once against the session's shared snapshot."""
    if not isinstance(snapshot, RepoSnapshot):
        raise TypeError(f"Expected RepoSnapshot, got {type(snapshot).__name__}")
    s0_map, s0_receipt = run_blood_stack_detect_s0(
        snapshot, allow_blood_s0=allow_blood_s0
    )
    detections: list[StackDetection] = []
    for adapter in discover_adapters():
        if s0_map is not None and adapter.stack_id in BLOOD_S0_POLYGLOT_STACK_IDS:
            match = s0_map.get(adapter.stack_id)
        else:
            match = adapter.detect(snapshot)
        if isinstance(match, StackDetection):
            detections.append(match)

    detected_ids = [match.stack_id for match in detections]
    if receipt_out is not None:
        receipt_out.clear()
        receipt_out.update(
            {
                "backend": s0_receipt.get("backend", "python_fallback"),
                "elapsed_ms": s0_receipt.get("elapsed_ms", 0.0),
                "binary_path": s0_receipt.get("binary_path"),
                "s0_stacks": list(s0_receipt.get("detected_stacks", [])),
                "detected_stacks": detected_ids,
                "fallback_reason": s0_receipt.get("fallback_reason"),
            }
        )

    if ops_dir is not None and not _has_recorded_stack_discovery(ops_dir, detected_ids):
        from fractalpus.autophagy.runtime import record_consumer_decision

        record_consumer_decision(
            ops_dir,
            producer=__name__,
            consumer="fractalpus.stack_profiler.detector.profile_repo",
            phase="session_start",
            event="stack_adapter_registry_discovered",
            before=[],
            after=detected_ids,
        )
    return detections


# ---------------------------------------------------------------------------
# Helpers for package manager & manifest inspection
# ---------------------------------------------------------------------------


def _detect_js_pm(snapshot: RepoSnapshot) -> str:
    if snapshot.has_file("pnpm-lock.yaml"):
        return "pnpm"
    if snapshot.has_file("bun.lockb") or snapshot.has_file("bun.lock"):
        return "bun"
    if snapshot.has_file("yarn.lock"):
        return "yarn"
    return "npm"


def _parse_package_json(snapshot: RepoSnapshot, rel_path: str = "package.json") -> dict[str, Any]:
    raw = snapshot.read_manifest(rel_path)
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _extract_pkg_dependencies(pkg: dict[str, Any]) -> dict[str, Any]:
    """Safely merge ``dependencies`` and ``devDependencies`` even when null/non-dict."""
    raw_deps = pkg.get("dependencies")
    raw_dev_deps = pkg.get("devDependencies")
    deps: dict[str, Any] = {}
    if isinstance(raw_deps, dict):
        deps.update(raw_deps)
    if isinstance(raw_dev_deps, dict):
        deps.update(raw_dev_deps)
    return deps


# ---------------------------------------------------------------------------
# Built-in Self-Registered Cellular Adapters (9 Target Stacks)
# ---------------------------------------------------------------------------


@register_stack_adapter("python", display_name="Python", priority=10)
def _detect_python(snapshot: RepoSnapshot) -> StackDetection | None:
    pyprojects = snapshot.find_files_named("pyproject.toml")
    manifests = (
        pyprojects
        + snapshot.find_files_named("setup.py")
        + snapshot.find_files_named("requirements.txt")
    )
    py_count = snapshot.ext_counts.get(".py", 0)
    if not manifests and py_count == 0:
        return None

    evidence = list(dict.fromkeys(manifests[:5]))
    if not evidence:
        evidence = snapshot.files_matching_ext(".py")[:3]

    # Inspect the first discovered pyproject.toml (root or nested monorepo subdir)
    pyproject_text = snapshot.read_manifest(pyprojects[0]) if pyprojects else ""
    has_ruff = (
        "ruff" in pyproject_text
        or snapshot.has_file("ruff.toml")
        or snapshot.has_file(".ruff.toml")
    )
    has_mypy = "mypy" in pyproject_text
    has_uv = snapshot.has_file("uv.lock") or bool(snapshot.find_files_named("uv.lock"))

    if has_uv:
        build_cmds = ["uv sync"]
    elif pyprojects:
        build_cmds = ["python -m pip install -e ."]
    else:
        build_cmds = ["python -m py_compile"]
    test_cmds = ["pytest -q"]
    lint_cmds = ["ruff check ."] if has_ruff else ["python -m compileall -q ."]
    verify_cmds = list(dict.fromkeys(test_cmds + (["mypy ."] if has_mypy else []) + lint_cmds))

    confidence = 0.95 if manifests else (0.75 if py_count >= 2 else 0.55)
    return StackDetection(
        stack_id="python",
        display_name="Python",
        confidence=confidence,
        evidence_files=evidence,
        build_commands=build_cmds,
        test_commands=test_cmds,
        verify_commands=verify_cmds,
        lint_commands=lint_cmds,
        risk_globs=["pyproject.toml", "setup.py", "requirements*.txt", "uv.lock", "poetry.lock"],
        owned_globs=["**/*.py", "tests/**/*.py"],
        domain_cartridges=["python-backend", "pytest-quality"],
        smartscripts=["py-test-smoke", "py-lint-check"],
        recommended_specialists=["python-systems-builder", "pytest-verifier"],
    )


@register_stack_adapter("nextjs", display_name="Next.js", priority=15)
def _detect_nextjs(snapshot: RepoSnapshot) -> StackDetection | None:
    next_configs = (
        snapshot.find_files_named("next.config.js")
        + snapshot.find_files_named("next.config.mjs")
        + snapshot.find_files_named("next.config.ts")
        + snapshot.find_files_named("next.config.cjs")
    )
    pkg_files = snapshot.find_files_named("package.json")
    has_next_dep = False
    matched_pkg: str | None = None
    for pkg_path in pkg_files[:5]:
        pkg = _parse_package_json(snapshot, pkg_path)
        deps = _extract_pkg_dependencies(pkg)
        if "next" in deps:
            has_next_dep = True
            matched_pkg = pkg_path
            break

    if not next_configs and not has_next_dep:
        return None

    evidence = list(dict.fromkeys(next_configs[:3] + ([matched_pkg] if matched_pkg else [])))
    pm = _detect_js_pm(snapshot)
    run_prefix = f"{pm} run" if pm == "npm" else pm

    return StackDetection(
        stack_id="nextjs",
        display_name="Next.js",
        confidence=0.96 if (next_configs and has_next_dep) else 0.85,
        evidence_files=evidence,
        build_commands=[f"{run_prefix} build"],
        test_commands=[f"{run_prefix} test"],
        verify_commands=[f"{run_prefix} build", f"{run_prefix} lint"],
        lint_commands=[f"{run_prefix} lint"],
        risk_globs=["next.config.*", "package.json", "app/layout.*", "pages/_app.*"],
        owned_globs=["app/**/*", "pages/**/*", "components/**/*", "src/**/*"],
        domain_cartridges=["nextjs-web", "frontend-perf"],
        smartscripts=["nextjs-build-verify", "web-vitals-check"],
        recommended_specialists=["nextjs-fullstack-builder", "web-perf-verifier"],
    )


@register_stack_adapter("typescript", display_name="TypeScript / JavaScript", priority=20)
def _detect_typescript(snapshot: RepoSnapshot) -> StackDetection | None:
    tsconfigs = snapshot.find_files_named("tsconfig.json")
    pkg_files = snapshot.find_files_named("package.json")
    ts_count = snapshot.ext_counts.get(".ts", 0) + snapshot.ext_counts.get(".tsx", 0)
    js_count = (
        snapshot.ext_counts.get(".js", 0)
        + snapshot.ext_counts.get(".jsx", 0)
        + snapshot.ext_counts.get(".mjs", 0)
    )

    if not tsconfigs and not pkg_files and (ts_count + js_count) == 0:
        return None

    evidence = list(dict.fromkeys(tsconfigs[:3] + pkg_files[:3]))
    if not evidence:
        evidence = (snapshot.files_matching_ext(".ts") + snapshot.files_matching_ext(".js"))[:3]

    pm = _detect_js_pm(snapshot)
    run_prefix = f"{pm} run" if pm == "npm" else pm
    pkg = _parse_package_json(snapshot, pkg_files[0]) if pkg_files else {}
    deps = _extract_pkg_dependencies(pkg)
    raw_scripts = pkg.get("scripts")
    scripts = raw_scripts if isinstance(raw_scripts, dict) else {}

    has_ts = bool(tsconfigs) or ts_count > 0 or "typescript" in deps
    build_cmds = (
        [f"{run_prefix} build"]
        if "build" in scripts
        else (["npx tsc --noEmit"] if has_ts else [])
    )
    test_cmds = [f"{run_prefix} test"] if "test" in scripts else [f"{pm} test"]
    lint_cmds = (
        [f"{run_prefix} lint"]
        if "lint" in scripts
        else (["npx tsc --noEmit"] if has_ts else [])
    )
    verify_cmds = list(dict.fromkeys((["npx tsc --noEmit"] if has_ts else []) + test_cmds + lint_cmds))

    confidence = 0.95 if (tsconfigs or pkg_files) else 0.65
    return StackDetection(
        stack_id="typescript",
        display_name="TypeScript / JavaScript",
        confidence=confidence,
        evidence_files=evidence,
        build_commands=build_cmds or [f"{run_prefix} build"],
        test_commands=test_cmds,
        verify_commands=verify_cmds,
        lint_commands=lint_cmds,
        risk_globs=[
            "package.json",
            "tsconfig.json",
            "pnpm-lock.yaml",
            "package-lock.json",
            "yarn.lock",
            "bun.lockb",
        ],
        owned_globs=["src/**/*.ts", "src/**/*.tsx", "src/**/*.js", "tests/**/*.ts"],
        domain_cartridges=["ts-node", "frontend-web"],
        smartscripts=["ts-typecheck", "js-test-suite"],
        recommended_specialists=["typescript-builder", "frontend-verifier"],
    )


@register_stack_adapter("blood", display_name="Blood", priority=22)
def _detect_blood(snapshot: RepoSnapshot) -> StackDetection | None:
    workspaces = snapshot.find_files_named("workspace.blood")
    packages = snapshot.find_files_named("package.blood")
    manifests = workspaces + packages
    native_entries = [
        p for p in snapshot.rel_files
        if p.startswith("fractalpus-native/") or "/fractalpus-native/" in p
    ]
    has_native_dir = "fractalpus-native" in snapshot.top_dirs or bool(native_entries)
    blood_files = snapshot.files_matching_ext(".blood")
    has_blood_files = snapshot.ext_counts.get(".blood", 0) > 0 or bool(blood_files)

    if not manifests and not has_native_dir and not has_blood_files:
        return None

    native_evidence = native_entries[:3] if native_entries else (["fractalpus-native/"] if has_native_dir else [])
    evidence = list(dict.fromkeys(manifests + native_evidence + blood_files))[:5]
    confidence = 0.98 if (manifests or has_native_dir) else 0.85

    return StackDetection(
        stack_id="blood",
        display_name="Blood",
        confidence=confidence,
        evidence_files=evidence,
        build_commands=["blood check"],
        test_commands=["blood test"],
        verify_commands=["blood check", "blood lint", "blood test"],
        lint_commands=["blood lint"],
        risk_globs=["workspace.blood", "package.blood", "**/package.blood", "fractalpus-native/**"],
        owned_globs=["**/*.blood", "fractalpus-native/**/*.blood"],
        domain_cartridges=["blood-systems"],
        smartscripts=["blood-check-test"],
        recommended_specialists=["blood-worker"],
    )


@register_stack_adapter("rust", display_name="Rust", priority=25)
def _detect_rust(snapshot: RepoSnapshot) -> StackDetection | None:
    cargos = snapshot.find_files_named("Cargo.toml")
    rs_count = snapshot.ext_counts.get(".rs", 0)
    if not cargos and rs_count == 0:
        return None

    evidence = list(dict.fromkeys(cargos[:5])) or snapshot.files_matching_ext(".rs")[:3]
    return StackDetection(
        stack_id="rust",
        display_name="Rust",
        confidence=0.97 if cargos else 0.7,
        evidence_files=evidence,
        build_commands=["cargo build"],
        test_commands=["cargo test"],
        verify_commands=["cargo check", "cargo test", "cargo clippy --all-targets"],
        lint_commands=["cargo clippy --all-targets", "cargo fmt --check"],
        risk_globs=["Cargo.toml", "Cargo.lock", "**/Cargo.toml", "build.rs"],
        owned_globs=["src/**/*.rs", "**/src/**/*.rs", "tests/**/*.rs"],
        domain_cartridges=["rust-systems", "cargo-workspace"],
        smartscripts=["cargo-verify", "cargo-clippy-gate"],
        recommended_specialists=["rust-systems-builder", "cargo-verifier"],
    )


@register_stack_adapter("go", display_name="Go", priority=30)
def _detect_go(snapshot: RepoSnapshot) -> StackDetection | None:
    gomods = snapshot.find_files_named("go.mod")
    go_count = snapshot.ext_counts.get(".go", 0)
    if not gomods and go_count == 0:
        return None

    evidence = list(dict.fromkeys(gomods[:5])) or snapshot.files_matching_ext(".go")[:3]
    return StackDetection(
        stack_id="go",
        display_name="Go",
        confidence=0.97 if gomods else 0.7,
        evidence_files=evidence,
        build_commands=["go build ./..."],
        test_commands=["go test ./..."],
        verify_commands=["go vet ./...", "go test -race ./..."],
        lint_commands=["go vet ./..."],
        risk_globs=["go.mod", "go.sum", "**/go.mod"],
        owned_globs=["**/*.go", "cmd/**/*.go", "internal/**/*.go"],
        domain_cartridges=["go-services"],
        smartscripts=["go-test-race", "go-vet-gate"],
        recommended_specialists=["go-services-builder", "go-concurrency-verifier"],
    )


@register_stack_adapter("cpp_cmake", display_name="C++ / CMake", priority=35)
def _detect_cpp_cmake(snapshot: RepoSnapshot) -> StackDetection | None:
    cmakes = snapshot.find_files_named("CMakeLists.txt")
    mesons = snapshot.find_files_named("meson.build")
    cpp_count = (
        snapshot.ext_counts.get(".cpp", 0)
        + snapshot.ext_counts.get(".hpp", 0)
        + snapshot.ext_counts.get(".cc", 0)
        + snapshot.ext_counts.get(".cxx", 0)
    )
    if not cmakes and not mesons and cpp_count == 0:
        return None

    evidence = list(dict.fromkeys(cmakes[:3] + mesons[:3]))
    if not evidence:
        evidence = (snapshot.files_matching_ext(".cpp") + snapshot.files_matching_ext(".hpp"))[:3]

    if mesons and not cmakes:
        build_cmds = ["meson setup builddir", "meson compile -C builddir"]
        test_cmds = ["meson test -C builddir"]
    else:
        build_cmds = ["cmake -S . -B build", "cmake --build build"]
        test_cmds = ["ctest --test-dir build --output-on-failure"]

    return StackDetection(
        stack_id="cpp_cmake",
        display_name="C++ / CMake",
        confidence=0.95 if (cmakes or mesons) else 0.65,
        evidence_files=evidence,
        build_commands=build_cmds,
        test_commands=test_cmds,
        verify_commands=build_cmds + test_cmds,
        lint_commands=["clang-tidy -p build"],
        risk_globs=["CMakeLists.txt", "**/CMakeLists.txt", "meson.build", "CMakePresets.json"],
        owned_globs=["src/**/*.cpp", "include/**/*.hpp", "tests/**/*.cpp"],
        domain_cartridges=["cpp-native", "cmake-build"],
        smartscripts=["cmake-build-test"],
        recommended_specialists=["cpp-native-builder", "cmake-verifier"],
    )


@register_stack_adapter("unity", display_name="Unity", priority=40)
def _detect_unity(snapshot: RepoSnapshot) -> StackDetection | None:
    project_versions = [p for p in snapshot.rel_files if p.endswith("ProjectSettings/ProjectVersion.txt")]
    packages_manifests = [p for p in snapshot.rel_files if p.endswith("Packages/manifest.json")]
    has_assets_dir = "Assets" in snapshot.top_dirs or any(p.startswith("Assets/") for p in snapshot.rel_files)

    if not project_versions and not (has_assets_dir and packages_manifests):
        return None

    evidence = list(dict.fromkeys(project_versions[:2] + packages_manifests[:2]))
    return StackDetection(
        stack_id="unity",
        display_name="Unity",
        confidence=0.98 if project_versions else 0.85,
        evidence_files=evidence,
        build_commands=["unity -batchmode -quit -projectPath . -executeMethod BuildScript.PerformBuild"],
        test_commands=["unity -batchmode -runTests -projectPath . -testPlatform EditMode"],
        verify_commands=["unity -batchmode -runTests -projectPath . -testPlatform EditMode"],
        lint_commands=["dotnet format --verify-no-changes"],
        risk_globs=["ProjectSettings/**/*", "Packages/manifest.json", "Packages/packages-lock.json"],
        owned_globs=["Assets/Scripts/**/*.cs", "Assets/Tests/**/*.cs"],
        domain_cartridges=["unity-game", "csharp-dotnet"],
        smartscripts=["unity-editmode-tests"],
        recommended_specialists=["unity-gameplay-builder", "csharp-test-verifier"],
    )


@register_stack_adapter("blender", display_name="Blender", priority=45)
def _detect_blender(snapshot: RepoSnapshot) -> StackDetection | None:
    blend_files = snapshot.files_matching_ext(".blend")
    blender_manifests = snapshot.find_files_named("blender_manifest.toml")
    bl_info_files: list[str] = []

    if not blend_files and not blender_manifests:
        # Lightweight check for bl_info in top-level or __init__.py scripts
        candidate_py = [
            p for p in snapshot.rel_files
            if p.endswith("__init__.py") or ("/" not in p and p.endswith(".py"))
        ]
        for py_path in candidate_py[:10]:
            text = snapshot.read_manifest(py_path, max_bytes=8192)
            if "bl_info" in text and "bpy" in text:
                bl_info_files.append(py_path)
                break

    if not blend_files and not blender_manifests and not bl_info_files:
        return None

    evidence = list(dict.fromkeys(blender_manifests[:3] + bl_info_files[:3] + blend_files[:3]))
    return StackDetection(
        stack_id="blender",
        display_name="Blender",
        confidence=0.96 if (blender_manifests or bl_info_files) else 0.85,
        evidence_files=evidence,
        build_commands=["blender --command extension build"],
        test_commands=["blender --background --python-exit-code 1 --python tests/run_blender_tests.py"],
        verify_commands=['blender --background --python-exit-code 1 --python-expr "import bpy"'],
        lint_commands=["ruff check ."],
        risk_globs=["blender_manifest.toml", "**/*.blend", "__init__.py"],
        owned_globs=["**/*.py", "assets/**/*.blend"],
        domain_cartridges=["blender-addon", "3d-pipeline"],
        smartscripts=["blender-headless-verify"],
        recommended_specialists=["blender-pipeline-builder", "bpy-headless-verifier"],
    )


@register_stack_adapter("cloudflare_workers", display_name="Cloudflare Workers", priority=50)
def _detect_cloudflare_workers(snapshot: RepoSnapshot) -> StackDetection | None:
    wranglers = (
        snapshot.find_files_named("wrangler.toml")
        + snapshot.find_files_named("wrangler.json")
        + snapshot.find_files_named("wrangler.jsonc")
    )
    if not wranglers:
        return None

    return StackDetection(
        stack_id="cloudflare_workers",
        display_name="Cloudflare Workers",
        confidence=0.98,
        evidence_files=wranglers[:5],
        build_commands=["npx wrangler deploy --dry-run"],
        test_commands=["npx vitest run"],
        verify_commands=["npx wrangler deploy --dry-run", "npx wrangler types"],
        lint_commands=["npx tsc --noEmit"],
        risk_globs=["wrangler.toml", "wrangler.json", "wrangler.jsonc", "**/wrangler.*"],
        owned_globs=["src/**/*.ts", "workers/**/*.ts"],
        domain_cartridges=["cloudflare-workers", "edge-runtime"],
        smartscripts=["wrangler-dry-run", "workers-smoke"],
        recommended_specialists=["edge-workers-builder", "wrangler-verifier"],
    )


@register_stack_adapter("java", display_name="Java / Kotlin", priority=32)
def _detect_java_kotlin(snapshot: RepoSnapshot) -> StackDetection | None:
    poms = snapshot.find_files_named("pom.xml")
    gradles = (
        snapshot.find_files_named("build.gradle")
        + snapshot.find_files_named("build.gradle.kts")
        + snapshot.find_files_named("settings.gradle")
        + snapshot.find_files_named("settings.gradle.kts")
    )
    jvm_count = (
        snapshot.ext_counts.get(".java", 0)
        + snapshot.ext_counts.get(".kt", 0)
        + snapshot.ext_counts.get(".scala", 0)
    )
    if not poms and not gradles and jvm_count == 0:
        return None

    evidence = list(dict.fromkeys((poms + gradles)[:5]))
    if not evidence:
        evidence = (
            snapshot.files_matching_ext(".java")
            + snapshot.files_matching_ext(".kt")
            + snapshot.files_matching_ext(".scala")
        )[:3]

    if poms and not gradles:
        build_cmds = ["mvn test-compile"]
        test_cmds = ["mvn test"]
        lint_cmds = ["mvn checkstyle:check"]
        verify_cmds = ["mvn test", "mvn checkstyle:check"]
    else:
        build_cmds = ["./gradlew assemble"]
        test_cmds = ["./gradlew test"]
        lint_cmds = ["./gradlew check"]
        verify_cmds = ["./gradlew check"]

    confidence = 0.96 if (poms or gradles) else (0.72 if jvm_count >= 2 else 0.6)
    return StackDetection(
        stack_id="java",
        display_name="Java / Kotlin",
        confidence=confidence,
        evidence_files=evidence,
        build_commands=build_cmds,
        test_commands=test_cmds,
        verify_commands=verify_cmds,
        lint_commands=lint_cmds,
        risk_globs=[
            "pom.xml",
            "**/pom.xml",
            "build.gradle",
            "build.gradle.kts",
            "**/build.gradle*",
            "settings.gradle*",
        ],
        owned_globs=["src/**/*.java", "src/**/*.kt", "src/**/*.scala", "tests/**/*.java"],
        domain_cartridges=["jvm-backend", "java-kotlin"],
        smartscripts=["jvm-test-verify"],
        recommended_specialists=["java-kotlin-builder", "jvm-verifier"],
    )


@register_stack_adapter("csharp", display_name="C# / .NET", priority=34)
def _detect_csharp(snapshot: RepoSnapshot) -> StackDetection | None:
    csprojs = snapshot.files_matching_ext(".csproj")
    slns = snapshot.files_matching_ext(".sln")
    cs_count = snapshot.ext_counts.get(".cs", 0)
    if not csprojs and not slns and cs_count == 0:
        return None

    evidence = list(dict.fromkeys((slns + csprojs)[:5])) or snapshot.files_matching_ext(".cs")[:3]
    confidence = 0.97 if (csprojs or slns) else (0.72 if cs_count >= 2 else 0.6)
    return StackDetection(
        stack_id="csharp",
        display_name="C# / .NET",
        confidence=confidence,
        evidence_files=evidence,
        build_commands=["dotnet build"],
        test_commands=["dotnet test"],
        verify_commands=["dotnet build", "dotnet test"],
        lint_commands=["dotnet format --verify-no-changes"],
        risk_globs=["**/*.csproj", "**/*.sln", "Directory.Build.props", "nuget.config"],
        owned_globs=["**/*.cs", "src/**/*.cs", "tests/**/*.cs"],
        domain_cartridges=["csharp-dotnet"],
        smartscripts=["dotnet-test-verify"],
        recommended_specialists=["dotnet-builder", "csharp-test-verifier"],
    )


@register_stack_adapter("ruby", display_name="Ruby", priority=36)
def _detect_ruby(snapshot: RepoSnapshot) -> StackDetection | None:
    gemfiles = snapshot.find_files_named("Gemfile")
    rb_count = snapshot.ext_counts.get(".rb", 0)
    if not gemfiles and rb_count == 0:
        return None

    evidence = list(dict.fromkeys(gemfiles[:5])) or snapshot.files_matching_ext(".rb")[:3]
    confidence = 0.95 if gemfiles else (0.72 if rb_count >= 2 else 0.6)
    return StackDetection(
        stack_id="ruby",
        display_name="Ruby",
        confidence=confidence,
        evidence_files=evidence,
        build_commands=["bundle install"],
        test_commands=["bundle exec rspec"],
        verify_commands=["bundle exec rspec", "bundle exec rubocop"],
        lint_commands=["bundle exec rubocop"],
        risk_globs=["Gemfile", "Gemfile.lock", "**/Gemfile", "*.gemspec"],
        owned_globs=["lib/**/*.rb", "app/**/*.rb", "spec/**/*.rb"],
        domain_cartridges=["ruby-app"],
        smartscripts=["ruby-rspec-verify"],
        recommended_specialists=["ruby-builder", "rspec-verifier"],
    )


@register_stack_adapter("swift", display_name="Swift", priority=37)
def _detect_swift(snapshot: RepoSnapshot) -> StackDetection | None:
    pkg_swifts = snapshot.find_files_named("Package.swift")
    swift_count = snapshot.ext_counts.get(".swift", 0)
    if not pkg_swifts and swift_count == 0:
        return None

    evidence = list(dict.fromkeys(pkg_swifts[:5])) or snapshot.files_matching_ext(".swift")[:3]
    confidence = 0.96 if pkg_swifts else (0.72 if swift_count >= 2 else 0.6)
    return StackDetection(
        stack_id="swift",
        display_name="Swift",
        confidence=confidence,
        evidence_files=evidence,
        build_commands=["swift build"],
        test_commands=["swift test"],
        verify_commands=["swift build", "swift test"],
        lint_commands=["swiftlint"],
        risk_globs=["Package.swift", "Package.resolved", "**/Package.swift"],
        owned_globs=["Sources/**/*.swift", "Tests/**/*.swift"],
        domain_cartridges=["swift-package"],
        smartscripts=["swift-test-verify"],
        recommended_specialists=["swift-builder", "swift-verifier"],
    )


@register_stack_adapter("php", display_name="PHP", priority=38)
def _detect_php(snapshot: RepoSnapshot) -> StackDetection | None:
    composers = snapshot.find_files_named("composer.json")
    php_count = snapshot.ext_counts.get(".php", 0)
    if not composers and php_count == 0:
        return None

    evidence = list(dict.fromkeys(composers[:5])) or snapshot.files_matching_ext(".php")[:3]
    confidence = 0.95 if composers else (0.72 if php_count >= 2 else 0.6)
    return StackDetection(
        stack_id="php",
        display_name="PHP",
        confidence=confidence,
        evidence_files=evidence,
        build_commands=["composer install"],
        test_commands=["vendor/bin/phpunit"],
        verify_commands=["vendor/bin/phpunit"],
        lint_commands=["vendor/bin/phpcs"],
        risk_globs=["composer.json", "composer.lock", "**/composer.json"],
        owned_globs=["src/**/*.php", "app/**/*.php", "tests/**/*.php"],
        domain_cartridges=["php-app"],
        smartscripts=["phpunit-verify"],
        recommended_specialists=["php-builder", "phpunit-verifier"],
    )


@register_stack_adapter("dart", display_name="Dart / Flutter", priority=39)
def _detect_dart(snapshot: RepoSnapshot) -> StackDetection | None:
    pubspecs = snapshot.find_files_named("pubspec.yaml")
    dart_count = snapshot.ext_counts.get(".dart", 0)
    if not pubspecs and dart_count == 0:
        return None

    evidence = list(dict.fromkeys(pubspecs[:5])) or snapshot.files_matching_ext(".dart")[:3]
    pubspec_text = snapshot.read_manifest(pubspecs[0]) if pubspecs else ""
    is_flutter = "flutter:" in pubspec_text or "sdk: flutter" in pubspec_text
    if is_flutter:
        build_cmds = ["flutter pub get"]
        test_cmds = ["flutter test"]
        lint_cmds = ["flutter analyze"]
    else:
        build_cmds = ["dart pub get"]
        test_cmds = ["dart test"]
        lint_cmds = ["dart analyze"]

    confidence = 0.96 if pubspecs else (0.72 if dart_count >= 2 else 0.6)
    return StackDetection(
        stack_id="dart",
        display_name="Flutter" if is_flutter else "Dart",
        confidence=confidence,
        evidence_files=evidence,
        build_commands=build_cmds,
        test_commands=test_cmds,
        verify_commands=test_cmds + lint_cmds,
        lint_commands=lint_cmds,
        risk_globs=["pubspec.yaml", "pubspec.lock", "**/pubspec.yaml"],
        owned_globs=["lib/**/*.dart", "test/**/*.dart"],
        domain_cartridges=["flutter-dart" if is_flutter else "dart-app"],
        smartscripts=["dart-test-verify"],
        recommended_specialists=["dart-flutter-builder", "dart-verifier"],
    )
