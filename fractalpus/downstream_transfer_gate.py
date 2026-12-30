"""Automated clean-repo Downstream Transferability Gate (pure Python 3.10+ stdlib).

Verifies four end-to-end invariants proving Fractalpus transfers cleanly to
external downstream repositories without Fractalpus-internal leaks, Rust
toolchain prerequisites on Windows, bloated docs payloads, or fail-open binary
downloads:

1. ``stack_adaptive_profiler``: profiles synthetic external TS/Next.js, Python,
   Rust, Go, and polyglot repos and confirms project-native ``pre_pr_verify``
   commands, ``is_fractalpus_self is False``, and zero forbidden leaks.
2. ``build_backend_core_docs_and_payload``: confirms all 4 ``CORE_DOCS`` and
   core payload prefixes (``skills/``, ``pcp/``, ``hooks/``, ``templates/``)
   are bundled while non-core ``docs/`` files are excluded.
3. ``binary_installer_fail_closed_security``: exercises atomic valid install,
   tampered SHA-256 rejection, zip-slip / absolute-path rejection, and
   non-HTTPS / non-GitHub URL rejection offline using in-memory archives.
4. ``release_workflow_windows_binaries_parity``: validates ``release.yml``
   structural hygiene and required Windows binary build, provenance, core-doc,
   and transfer-gate wiring.

CLI usage:
    python -B -m fractalpus.downstream_transfer_gate [--repo-root PATH] [--json]
"""
from __future__ import annotations

import argparse
from collections.abc import Sequence
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any
import zipfile

SCHEMA_VERSION = "1.0"
FORBIDDEN_DOWNSTREAM_LEAKS: tuple[str, ...] = (
    "D:\\Fractalpus",
    "D:/Fractalpus",
    "scripts/org_bus.py",
    "borax_stub_audit.py",
    "anti_theater_guard.py",
)

_REQUIRED_CORE_DOCS: tuple[str, ...] = (
    "docs/AGENT-SETUP.md",
    "docs/CAPABILITIES-AND-ROADMAP.md",
    "docs/ARCHITECTURE.md",
    "docs/GHOST-HANDS.md",
)
_REQUIRED_PAYLOAD_PREFIXES: tuple[str, ...] = (
    "skills/",
    "pcp/",
    "hooks/",
    "templates/",
)
_PROFILER_MODULE_NAME = "_fractalpus_downstream_repo_profiler"
URL_HTTPS_SLSA_DEV_PROVENANCE_V1 = "https://slsa.dev/provenance/v1"
_WINDOWS_ZIP_NAME = "fractalpus-ghost-hands-windows-x86_64.zip"
_WINDOWS_BINARIES: tuple[str, ...] = ("ghost-hands-cli.exe", "ghost-handsd.exe")
_MACOS_TAR_NAME = "fractalpus-ghost-hands-macos-arm64.tar.gz"
_MACOS_STANDALONE_NAMES: tuple[str, ...] = (
    "ghost-hands-cli-macos-arm64",
    "ghost-handsd-macos-arm64",
)
_LINUX_TAR_NAME = "fractalpus-ghost-hands-linux-x86_64.tar.gz"
_LINUX_STANDALONE_NAMES: tuple[str, ...] = (
    "ghost-hands-cli-linux-x86_64",
    "ghost-handsd-linux-x86_64",
)
_CHECKSUMS_NAME = "SHA256SUMS.txt"


def _make_check(
    name: str,
    ok: bool,
    detail: str,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "ok": bool(ok),
        "detail": detail,
        "evidence": evidence if evidence is not None else {},
    }


def _resolve_repo_root(repo_root: str | Path | None) -> Path:
    if repo_root is not None:
        return Path(repo_root).expanduser().resolve()
    candidate = Path(__file__).resolve().parent.parent
    if (candidate / "scripts" / "repo_profiler.py").is_file() or (
        candidate / ".github" / "workflows" / "release.yml"
    ).is_file():
        return candidate
    import fractalpus

    return fractalpus.get_plugin_root().resolve()


def _find_forbidden_leaks(text: str) -> list[str]:
    lowered = text.lower()
    return [token for token in FORBIDDEN_DOWNSTREAM_LEAKS if token.lower() in lowered]


def _load_repo_profiler(repo_root: Path) -> tuple[Any, Path]:
    profiler_path = repo_root / "scripts" / "repo_profiler.py"
    if not profiler_path.is_file():
        import fractalpus

        fallback = fractalpus.get_scripts_dir() / "repo_profiler.py"
        if fallback.is_file():
            profiler_path = fallback
    resolved_path = profiler_path.resolve()
    if not resolved_path.is_file():
        raise FileNotFoundError(f"Could not locate repo_profiler.py under {repo_root}")

    mod_name = _PROFILER_MODULE_NAME
    existing = sys.modules.get(mod_name)
    if existing is not None:
        existing_file = getattr(existing, "__file__", None)
        if existing_file is not None:
            try:
                if Path(existing_file).resolve() == resolved_path:
                    return existing, resolved_path
            except OSError:
                pass

    spec = importlib.util.spec_from_file_location(mod_name, str(resolved_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to build module spec for {resolved_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        if existing is not None:
            sys.modules[mod_name] = existing
        else:
            sys.modules.pop(mod_name, None)
        raise
    return module, resolved_path


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def _create_synthetic_repos(tmp_root: Path) -> dict[str, Path]:
    # 1. TypeScript / Next.js app (pnpm)
    ts_dir = tmp_root / "ts_nextjs_app"
    _write_text(
        ts_dir / "package.json",
        json.dumps(
            {
                "name": "sample-nextjs-app",
                "private": True,
                "scripts": {
                    "lint": "eslint .",
                    "typecheck": "tsc --noEmit",
                    "test": "vitest run",
                    "build": "next build",
                },
                "dependencies": {
                    "next": "15.0.0",
                    "react": "19.0.0",
                },
                "devDependencies": {
                    "typescript": "5.7.0",
                },
            },
            indent=2,
        )
        + "\n",
    )
    _write_text(ts_dir / "tsconfig.json", '{"compilerOptions": {"strict": true}}\n')
    _write_text(ts_dir / "pnpm-lock.yaml", "lockfileVersion: '9.0'\n")
    _write_text(
        ts_dir / "src" / "app" / "page.tsx",
        "export default function Page() { return null; }\n",
    )

    # 2. Python service (uv + pytest + ruff + mypy)
    py_dir = tmp_root / "python_service"
    _write_text(
        py_dir / "pyproject.toml",
        "\n".join(
            [
                "[project]",
                'name = "sample-python-service"',
                'version = "0.1.0"',
                'requires-python = ">=3.10"',
                "",
                "[project.optional-dependencies]",
                'dev = ["pytest", "ruff", "mypy"]',
                "",
                "[tool.pytest.ini_options]",
                'testpaths = ["tests"]',
                "",
            ]
        ),
    )
    _write_text(py_dir / "uv.lock", "version = 1\n")
    _write_text(py_dir / "src" / "app.py", "def ping() -> str:\n    return 'pong'\n")
    _write_text(
        py_dir / "tests" / "test_app.py",
        "def test_ping() -> None:\n    assert True\n",
    )

    # 3. Rust crate
    rust_dir = tmp_root / "rust_crate"
    _write_text(
        rust_dir / "Cargo.toml",
        "\n".join(
            [
                "[package]",
                'name = "sample-crate"',
                'version = "0.1.0"',
                'edition = "2021"',
                "",
            ]
        ),
    )
    _write_text(rust_dir / "src" / "lib.rs", "pub fn add(a: i32, b: i32) -> i32 { a + b }\n")

    # 4. Go service
    go_dir = tmp_root / "go_service"
    _write_text(go_dir / "go.mod", "module example.com/sample-go\n\ngo 1.22\n")
    _write_text(go_dir / "main.go", "package main\n\nfunc main() {}\n")
    _write_text(
        go_dir / "main_test.go",
        'package main\n\nimport "testing"\n\nfunc TestOk(t *testing.T) {}\n',
    )

    # 5. Polyglot monorepo (JS/TS root + Python service + Rust crate)
    poly_dir = tmp_root / "polyglot_mono"
    _write_text(
        poly_dir / "package.json",
        json.dumps(
            {
                "name": "sample-polyglot-mono",
                "private": True,
                "workspaces": ["services/*", "crates/*"],
                "scripts": {
                    "lint": "eslint .",
                    "test": "vitest run",
                    "build": "turbo run build",
                },
            },
            indent=2,
        )
        + "\n",
    )
    _write_text(
        poly_dir / "services" / "api" / "pyproject.toml",
        "\n".join(
            [
                "[project]",
                'name = "api-service"',
                'version = "0.1.0"',
                'dependencies = ["pytest"]',
                "",
                "[tool.pytest.ini_options]",
                'testpaths = ["tests"]',
                "",
            ]
        ),
    )
    _write_text(
        poly_dir / "services" / "api" / "tests" / "test_api.py",
        "def test_api() -> None:\n    assert True\n",
    )
    _write_text(
        poly_dir / "crates" / "core" / "Cargo.toml",
        "\n".join(
            [
                "[package]",
                'name = "core-lib"',
                'version = "0.1.0"',
                'edition = "2021"',
                "",
            ]
        ),
    )
    _write_text(
        poly_dir / "crates" / "core" / "src" / "lib.rs",
        "pub fn ok() -> bool { true }\n",
    )

    return {
        "ts_nextjs_app": ts_dir,
        "python_service": py_dir,
        "rust_crate": rust_dir,
        "go_service": go_dir,
        "polyglot_mono": poly_dir,
    }


def _check_stack_adaptive_profiler(repo_root: Path, tmp_root: Path) -> dict[str, Any]:
    name = "stack_adaptive_profiler"
    try:
        profiler, profiler_path = _load_repo_profiler(repo_root)
        repos = _create_synthetic_repos(tmp_root / "profiler_fixtures")
        errors: list[str] = []
        repo_evidence: dict[str, Any] = {}

        for key, repo_dir in repos.items():
            profile = profiler.profile_repo(repo_dir)
            if profile.get("is_fractalpus_self") is not False:
                errors.append(
                    f"{key}: expected is_fractalpus_self=False, got {profile.get('is_fractalpus_self')!r}"
                )

            pre_pr = profile.get("pre_pr_verify") or {}
            cmds = [c for c in (pre_pr.get("commands") or []) if isinstance(c, str)]
            steps = pre_pr.get("steps") or []
            if not cmds or not steps:
                errors.append(f"{key}: empty pre_pr_verify commands/steps")

            joined_lower = " || ".join(cmds).lower()
            matched_stacks: list[str] = []

            if key == "ts_nextjs_app":
                if not any(
                    tok in joined_lower
                    for tok in ("pnpm test", "npm test", "pnpm run test", "npm run test")
                ):
                    errors.append(f"{key}: missing JS/TS test command in {cmds}")
            elif key == "python_service":
                if "pytest" not in joined_lower:
                    errors.append(f"{key}: missing pytest command in {cmds}")
            elif key == "rust_crate":
                if "cargo test" not in joined_lower:
                    errors.append(f"{key}: missing cargo test command in {cmds}")
            elif key == "go_service":
                if "go test ./..." not in joined_lower:
                    errors.append(f"{key}: missing 'go test ./...' command in {cmds}")
            elif key == "polyglot_mono":
                if any(
                    tok in joined_lower
                    for tok in ("pnpm test", "npm test", "pnpm run test", "npm run test")
                ):
                    matched_stacks.append("js_ts")
                if "pytest" in joined_lower:
                    matched_stacks.append("python")
                if "cargo test" in joined_lower:
                    matched_stacks.append("rust")
                if len(matched_stacks) < 2:
                    errors.append(
                        f"{key}: expected >=2 distinct stacks in commands, got {matched_stacks} from {cmds}"
                    )

            leaks_profile = _find_forbidden_leaks(json.dumps(profile))
            leaks_summary = _find_forbidden_leaks(
                json.dumps(profiler.compact_profile_summary(profile))
            )
            leaks_pcp = _find_forbidden_leaks(profiler.render_project_pcp_md(profile))
            all_leaks = sorted(set(leaks_profile + leaks_summary + leaks_pcp))
            if all_leaks:
                errors.append(f"{key}: forbidden downstream leaks detected: {all_leaks}")

            repo_evidence[key] = {
                "is_fractalpus_self": profile.get("is_fractalpus_self"),
                "commands": cmds,
                "leaks": all_leaks,
                **({"matched_stacks": matched_stacks} if key == "polyglot_mono" else {}),
            }

        subprocess_evidence: dict[str, Any] = {"executed": False}
        if profiler_path.is_file():
            ts_dir = repos["ts_nextjs_app"]
            clean_env = os.environ.copy()
            clean_env["PYTHONPATH"] = ""
            proc = subprocess.run(
                [sys.executable, "-B", str(profiler_path), "--repo", str(ts_dir), "--pre-pr-plan"],
                cwd=str(ts_dir),
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            sub_leaks = _find_forbidden_leaks(proc.stdout)
            subprocess_evidence = {
                "executed": True,
                "returncode": proc.returncode,
                "leaks": sub_leaks,
            }
            if proc.returncode != 0:
                errors.append(
                    f"subprocess --pre-pr-plan exited {proc.returncode}: {proc.stderr.strip()}"
                )
            else:
                try:
                    sub_payload = json.loads(proc.stdout)
                except json.JSONDecodeError as exc:
                    errors.append(f"subprocess --pre-pr-plan emitted invalid JSON: {exc}")
                else:
                    if sub_payload.get("is_fractalpus_self") is not False:
                        errors.append(
                            f"subprocess --pre-pr-plan expected is_fractalpus_self=False, got {sub_payload.get('is_fractalpus_self')!r}"
                        )
                    if not sub_payload.get("commands"):
                        errors.append("subprocess --pre-pr-plan returned empty commands")
                    subprocess_evidence["command_count"] = len(sub_payload.get("commands") or [])
            if sub_leaks:
                errors.append(f"subprocess --pre-pr-plan leaked forbidden tokens: {sub_leaks}")

        ok = not errors
        detail = (
            "All 5 synthetic external repos and CLI subprocess plan passed with zero leaks."
            if ok
            else "; ".join(errors)
        )
        return _make_check(
            name,
            ok,
            detail,
            {"repos": repo_evidence, "subprocess": subprocess_evidence},
        )
    except Exception as exc:
        return _make_check(name, False, f"Unexpected error: {type(exc).__name__}: {exc}")


def _check_build_backend_core_docs_and_payload(repo_root: Path) -> dict[str, Any]:
    name = "build_backend_core_docs_and_payload"
    try:
        from fractalpus import _build_backend as bb

        errors: list[str] = []
        core_docs = tuple(getattr(bb, "CORE_DOCS", ()))
        missing_declared = [d for d in _REQUIRED_CORE_DOCS if d not in core_docs]
        if missing_declared:
            errors.append(f"CORE_DOCS missing required entries: {missing_declared}")

        is_checkout = (repo_root / "plugin.json").is_file() and (
            repo_root / "fractalpus" / "_build_backend.py"
        ).is_file()

        if is_checkout:
            mode = "repo_checkout"
            rel_paths = [rel for rel, _ in bb._iter_plugin_files(repo_root)]
        else:
            import fractalpus

            mode = "installed_wheel"
            plugin_root = fractalpus.get_plugin_root().resolve()
            rel_paths = sorted(
                p.relative_to(plugin_root).as_posix()
                for p in plugin_root.rglob("*")
                if p.is_file()
            )

        rel_set = set(rel_paths)
        missing_docs = [d for d in _REQUIRED_CORE_DOCS if d not in rel_set]
        if missing_docs:
            errors.append(f"Bundled payload missing required CORE_DOCS: {missing_docs}")

        prefix_counts: dict[str, int] = {}
        for prefix in _REQUIRED_PAYLOAD_PREFIXES:
            count = sum(1 for rel in rel_paths if rel.startswith(prefix))
            prefix_counts[prefix] = count
            if count < 1:
                errors.append(f"Bundled payload missing entries under '{prefix}'")

        core_docs_set = set(core_docs) | set(_REQUIRED_CORE_DOCS)
        extra_docs = sorted(
            rel for rel in rel_paths if rel.startswith("docs/") and rel not in core_docs_set
        )
        if extra_docs:
            errors.append(f"Non-core docs leaked into payload: {extra_docs}")

        ok = not errors
        detail = (
            f"Payload ({mode}) contains all {len(_REQUIRED_CORE_DOCS)} CORE_DOCS, "
            f"required prefixes, and zero non-core docs."
            if ok
            else "; ".join(errors)
        )
        return _make_check(
            name,
            ok,
            detail,
            {
                "mode": mode,
                "total_files": len(rel_paths),
                "core_docs_present": [d for d in _REQUIRED_CORE_DOCS if d in rel_set],
                "prefix_counts": prefix_counts,
                "extra_docs": extra_docs,
            },
        )
    except Exception as exc:
        return _make_check(name, False, f"Unexpected error: {type(exc).__name__}: {exc}")


def _build_zip_bytes(entries: Sequence[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, payload in entries:
            zf.writestr(arcname, payload)
    return buf.getvalue()


def _check_binary_installer_fail_closed_security(tmp_root: Path) -> dict[str, Any]:
    name = "binary_installer_fail_closed_security"
    try:
        from fractalpus.ghost_hands import binary_installer as bi

        errors: list[str] = []
        sub_results: dict[str, bool] = {}

        cli_bytes = b"MZ-synthetic-ghost-hands-cli-v3.4.0"
        daemon_bytes = b"MZ-synthetic-ghost-handsd-v3.4.0"
        valid_zip = _build_zip_bytes(
            [("ghost-hands-cli.exe", cli_bytes), ("ghost-handsd.exe", daemon_bytes)]
        )
        valid_sha256 = hashlib.sha256(valid_zip).hexdigest().lower()
        sums_bytes = f"{valid_sha256}  {_WINDOWS_ZIP_NAME}\n".encode("utf-8")

        def valid_fetcher(url: str) -> bytes:
            bi.validate_download_url(url)
            if url.endswith(_CHECKSUMS_NAME):
                return sums_bytes
            if url.endswith(_WINDOWS_ZIP_NAME):
                return valid_zip
            raise AssertionError(f"Unexpected fetch URL: {url}")

        # (a) Valid atomic install
        valid_dir = tmp_root / "installer_valid"
        install_res = bi.install_ghost_hands_binaries(
            version="v3.4.0",
            target_dir=valid_dir,
            fetcher=valid_fetcher,
            sys_platform="win32",
            machine="AMD64",
        )
        verify_res = bi.verify_installed_binaries(
            valid_dir, expected_names=_WINDOWS_BINARIES
        )
        valid_ok = (
            install_res.get("ok") is True
            and install_res.get("status") == "installed"
            and install_res.get("verified_sha256") is True
            and (valid_dir / "ghost-hands-cli.exe").is_file()
            and (valid_dir / "ghost-hands-cli.exe").read_bytes() == cli_bytes
            and (valid_dir / "ghost-handsd.exe").is_file()
            and (valid_dir / "ghost-handsd.exe").read_bytes() == daemon_bytes
            and verify_res.get("ok") is True
        )
        sub_results["valid_atomic_install"] = valid_ok
        if not valid_ok:
            errors.append(
                f"valid_atomic_install failed: install={install_res}, verify={verify_res}"
            )

        # (b) Tampered SHA-256 fail-closed
        tampered_zip = _build_zip_bytes(
            [("ghost-hands-cli.exe", b"TAMPERED-CLI"), ("ghost-handsd.exe", b"TAMPERED-DAEMON")]
        )

        def tampered_fetcher(url: str) -> bytes:
            bi.validate_download_url(url)
            if url.endswith(_CHECKSUMS_NAME):
                return sums_bytes
            if url.endswith(_WINDOWS_ZIP_NAME):
                return tampered_zip
            raise AssertionError(f"Unexpected fetch URL: {url}")

        tampered_dir = tmp_root / "installer_tampered"
        tampered_raised = False
        try:
            bi.install_ghost_hands_binaries(
                version="v3.4.0",
                target_dir=tampered_dir,
                fetcher=tampered_fetcher,
                sys_platform="win32",
                machine="AMD64",
            )
        except bi.BinaryInstallerError:
            tampered_raised = True
        tampered_clean = not tampered_dir.exists() or not any(tampered_dir.iterdir())
        sub_results["tampered_sha256_rejected"] = tampered_raised and tampered_clean
        if not (tampered_raised and tampered_clean):
            errors.append(
                f"tampered_sha256_rejected failed: raised={tampered_raised}, clean={tampered_clean}"
            )

        # (c) Zip-slip & absolute path rejection
        slip_root = tmp_root / "installer_slip"
        slip_cases = {
            "dotdot": "../escape.exe",
            "posix_abs": "/abs_escape.exe",
            "win_drive": "C:/abs_escape.exe",
        }
        slip_ok = True
        for label, bad_name in slip_cases.items():
            slip_dir = slip_root / label
            bad_zip = _build_zip_bytes([(bad_name, b"evil-payload")])
            raised = False
            try:
                bi.safe_extract_binaries(bad_zip, slip_dir)
            except bi.UnsafeArchiveError:
                raised = True
            dir_clean = not slip_dir.exists() or not any(slip_dir.iterdir())
            parent_clean = not (slip_dir.parent / "escape.exe").exists()
            if not (raised and dir_clean and parent_clean):
                slip_ok = False
                errors.append(
                    f"zip_slip[{label}] failed: raised={raised}, dir_clean={dir_clean}, parent_clean={parent_clean}"
                )
        sub_results["zip_slip_and_abs_rejected"] = slip_ok

        # (d) Non-HTTPS & non-GitHub URL rejection
        bad_urls = (
            f"http://github.com/josh-p-dev/Fractalpus/releases/download/v3.4.0/{_WINDOWS_ZIP_NAME}",
            f"https://evil.example.com/{_WINDOWS_ZIP_NAME}",
        )
        urls_ok = True
        for bad_url in bad_urls:
            try:
                bi.validate_download_url(bad_url)
            except bi.UnsafeDownloadURLError:
                continue
            urls_ok = False
            errors.append(f"validate_download_url accepted unsafe URL: {bad_url}")
        sub_results["unsafe_urls_rejected"] = urls_ok

        ok = not errors
        detail = (
            "All 4 offline binary installer security sub-checks passed fail-closed."
            if ok
            else "; ".join(errors)
        )
        return _make_check(name, ok, detail, {"sub_checks": sub_results})
    except Exception as exc:
        return _make_check(name, False, f"Unexpected error: {type(exc).__name__}: {exc}")


def _extract_yaml_section(lines: Sequence[str], header_name: str, expected_indent: int) -> str:
    """Extract a YAML mapping block starting at ``header_name:`` with fixed indentation."""
    header_re = re.compile(rf"^ {{{expected_indent}}}{re.escape(header_name)}\s*:")
    start_idx: int | None = None
    for idx, line in enumerate(lines):
        if header_re.match(line):
            start_idx = idx
            break
    if start_idx is None:
        return ""

    collected: list[str] = [lines[start_idx]]
    for line in lines[start_idx + 1 :]:
        stripped = line.lstrip(" ")
        if not stripped or stripped.startswith("#"):
            collected.append(line)
            continue
        indent = len(line) - len(stripped)
        if indent <= expected_indent:
            break
        collected.append(line)
    return "\n".join(collected)


def _needs_references_job(release_block: str, job_name: str) -> bool:
    lines = release_block.splitlines()
    for idx, line in enumerate(lines):
        match = re.match(r"^\s+needs\s*:\s*(.*)$", line)
        if not match:
            continue
        value = match.group(1).strip()
        if value:
            # Inline scalar or flow sequence: `needs: build-ghost-hands-windows` or `needs: [build-ghost-hands-windows]`
            cleaned = value.split("#", 1)[0].strip()
            if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(job_name)}(?![A-Za-z0-9_-])", cleaned):
                return True
        else:
            # Block sequence under `needs:`
            base_indent = len(line) - len(line.lstrip(" "))
            for sub in lines[idx + 1 :]:
                stripped = sub.lstrip(" ")
                if not stripped or stripped.startswith("#"):
                    continue
                sub_indent = len(sub) - len(stripped)
                if sub_indent <= base_indent:
                    break
                if stripped.startswith("-"):
                    item = stripped[1:].split("#", 1)[0].strip().strip("'\"")
                    if item == job_name:
                        return True
    return False


def _check_release_workflow_windows_binaries_parity(repo_root: Path) -> dict[str, Any]:
    name = "release_workflow_windows_binaries_parity"
    try:
        wf_path = repo_root / ".github" / "workflows" / "release.yml"
        if not wf_path.is_file():
            is_source_checkout = (
                (repo_root / "pyproject.toml").is_file()
                and (repo_root / "fractalpus" / "_build_backend.py").is_file()
            )
            is_site_packages = any(
                part.lower() in {"site-packages", "dist-packages"}
                for part in repo_root.parts
            )
            if is_site_packages or not is_source_checkout:
                return _make_check(
                    name,
                    True,
                    "N/A (source-repo-only check: installed wheel does not ship .github/workflows/release.yml)",
                    {"workflow_exists": False, "skipped": True, "mode": "installed_wheel"},
                )
            return _make_check(
                name,
                False,
                f"Missing release workflow file: {wf_path}",
                {"workflow_exists": False, "mode": "repo_checkout"},
            )

        text = wf_path.read_text(encoding="utf-8")
        lines = text.splitlines()
        errors: list[str] = []

        has_tabs = "\t" in text
        if has_tabs:
            errors.append("release.yml contains literal tab characters")

        has_warning_cmd = "::warning::" in text
        if has_warning_cmd:
            errors.append("release.yml contains forbidden '::warning::' annotation")

        jobs_block = _extract_yaml_section(lines, "jobs", expected_indent=0)
        if not jobs_block:
            errors.append("release.yml is missing top-level 'jobs:' block")

        jobs_lines = jobs_block.splitlines()
        build_block = _extract_yaml_section(jobs_lines, "build-ghost-hands-windows", expected_indent=2)
        release_block = _extract_yaml_section(jobs_lines, "release", expected_indent=2)

        if not build_block:
            errors.append("release.yml is missing 'jobs.build-ghost-hands-windows:' job")
        if not release_block:
            errors.append("release.yml is missing 'jobs.release:' job")

        needs_ok = bool(release_block) and _needs_references_job(release_block, "build-ghost-hands-windows")
        if release_block and not needs_ok:
            errors.append("jobs.release does not declare 'needs' referencing 'build-ghost-hands-windows'")

        build_markers = (
            "runs-on: windows-latest",
            "--features windows_live",
            "actions/cache",
            _WINDOWS_ZIP_NAME,
            "ghost-hands-cli-windows-x86_64.exe",
            "ghost-handsd-windows-x86_64.exe",
            "actions/upload-artifact",
        )
        missing_build_markers = [m for m in build_markers if m not in build_block]
        if build_block and missing_build_markers:
            errors.append(
                f"jobs.build-ghost-hands-windows missing markers: {missing_build_markers}"
            )

        release_markers = (
            "actions/download-artifact",
            _WINDOWS_ZIP_NAME,
            "ghost-hands-cli-windows-x86_64.exe",
            "ghost-handsd-windows-x86_64.exe",
            _CHECKSUMS_NAME,
            URL_HTTPS_SLSA_DEV_PROVENANCE_V1,
            *_REQUIRED_CORE_DOCS,
            "downstream_transfer_gate",
            "gh release create",
        )
        missing_release_markers = [m for m in release_markers if m not in release_block]
        if release_block and missing_release_markers:
            errors.append(
                f"jobs.release missing markers: {missing_release_markers}"
            )

        ok = not errors
        detail = (
            "release.yml passed YAML hygiene, build-ghost-hands-windows wiring, provenance, CORE_DOCS, and transfer-gate parity."
            if ok
            else "; ".join(errors)
        )
        return _make_check(
            name,
            ok,
            detail,
            {
                "workflow_exists": True,
                "has_tabs": has_tabs,
                "has_warning_annotation": has_warning_cmd,
                "has_build_ghost_hands_windows": bool(build_block),
                "has_release_job": bool(release_block),
                "release_needs_build_ghost_hands_windows": needs_ok,
                "missing_build_markers": missing_build_markers,
                "missing_release_markers": missing_release_markers,
            },
        )
    except Exception as exc:
        return _make_check(name, False, f"Unexpected error: {type(exc).__name__}: {exc}")


def _check_release_workflow_posix_binaries_parity(repo_root: Path) -> dict[str, Any]:
    name = "release_workflow_posix_binaries_parity"
    try:
        wf_path = repo_root / ".github" / "workflows" / "release.yml"
        if not wf_path.is_file():
            is_source_checkout = (
                (repo_root / "pyproject.toml").is_file()
                and (repo_root / "fractalpus" / "_build_backend.py").is_file()
            )
            is_site_packages = any(
                part.lower() in {"site-packages", "dist-packages"}
                for part in repo_root.parts
            )
            if is_site_packages or not is_source_checkout:
                return _make_check(
                    name,
                    True,
                    (
                        "N/A (source-repo-only check: installed wheel does not ship "
                        ".github/workflows/release.yml)"
                    ),
                    {
                        "workflow_exists": False,
                        "skipped": True,
                        "mode": "installed_wheel",
                    },
                )
            return _make_check(
                name,
                False,
                f"Missing release workflow file: {wf_path}",
                {"workflow_exists": False, "mode": "repo_checkout"},
            )

        text = wf_path.read_text(encoding="utf-8")
        lines = text.splitlines()
        errors: list[str] = []

        jobs_block = _extract_yaml_section(lines, "jobs", expected_indent=0)
        jobs_lines = jobs_block.splitlines()
        macos_block = _extract_yaml_section(
            jobs_lines, "build-ghost-hands-macos", expected_indent=2
        )
        linux_block = _extract_yaml_section(
            jobs_lines, "build-ghost-hands-linux", expected_indent=2
        )
        release_block = _extract_yaml_section(jobs_lines, "release", expected_indent=2)

        if not macos_block:
            errors.append("release.yml is missing 'jobs.build-ghost-hands-macos:' job")
        if not linux_block:
            errors.append("release.yml is missing 'jobs.build-ghost-hands-linux:' job")
        if not release_block:
            errors.append("release.yml is missing 'jobs.release:' job")

        needs_macos = bool(release_block) and _needs_references_job(
            release_block, "build-ghost-hands-macos"
        )
        needs_linux = bool(release_block) and _needs_references_job(
            release_block, "build-ghost-hands-linux"
        )
        if release_block and not needs_macos:
            errors.append(
                "jobs.release does not declare 'needs' referencing "
                "'build-ghost-hands-macos'"
            )
        if release_block and not needs_linux:
            errors.append(
                "jobs.release does not declare 'needs' referencing "
                "'build-ghost-hands-linux'"
            )

        macos_markers = (
            "runs-on: macos-latest",
            "--features macos_live",
            "actions/cache",
            _MACOS_TAR_NAME,
            *_MACOS_STANDALONE_NAMES,
            "actions/upload-artifact",
        )
        missing_macos = [m for m in macos_markers if m not in macos_block]
        if macos_block and missing_macos:
            errors.append(
                f"jobs.build-ghost-hands-macos missing markers: {missing_macos}"
            )

        linux_markers = (
            "runs-on: ubuntu-latest",
            "--features linux_live",
            "actions/cache",
            _LINUX_TAR_NAME,
            *_LINUX_STANDALONE_NAMES,
            "actions/upload-artifact",
        )
        missing_linux = [m for m in linux_markers if m not in linux_block]
        if linux_block and missing_linux:
            errors.append(
                f"jobs.build-ghost-hands-linux missing markers: {missing_linux}"
            )

        release_markers = (
            _MACOS_TAR_NAME,
            *_MACOS_STANDALONE_NAMES,
            _LINUX_TAR_NAME,
            *_LINUX_STANDALONE_NAMES,
            _CHECKSUMS_NAME,
            URL_HTTPS_SLSA_DEV_PROVENANCE_V1,
        )
        missing_release = [m for m in release_markers if m not in release_block]
        if release_block and missing_release:
            errors.append(
                f"jobs.release missing POSIX Ghost Hands markers: {missing_release}"
            )

        ok = not errors
        detail = (
            "release.yml passed macOS (arm64) and Linux (x86_64) Ghost Hands "
            "build, checksum, and provenance parity."
            if ok
            else "; ".join(errors)
        )
        return _make_check(
            name,
            ok,
            detail,
            {
                "has_build_ghost_hands_macos": bool(macos_block),
                "has_build_ghost_hands_linux": bool(linux_block),
                "release_needs_build_ghost_hands_macos": needs_macos,
                "release_needs_build_ghost_hands_linux": needs_linux,
                "missing_macos_markers": missing_macos,
                "missing_linux_markers": missing_linux,
                "missing_release_markers": missing_release,
            },
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return _make_check(
            name, False, f"Unexpected error: {type(exc).__name__}: {exc}"
        )


def run_downstream_transfer_gate(repo_root: str | Path | None = None) -> dict[str, Any]:
    """Run all 5 deterministic Downstream Transferability Gate checks."""
    started = time.perf_counter()
    resolved_root = _resolve_repo_root(repo_root)

    with tempfile.TemporaryDirectory(prefix="fractalpus-transfer-gate-") as tmp:
        tmp_root = Path(tmp)
        checks = [
            _check_stack_adaptive_profiler(resolved_root, tmp_root),
            _check_build_backend_core_docs_and_payload(resolved_root),
            _check_binary_installer_fail_closed_security(tmp_root),
            _check_release_workflow_windows_binaries_parity(resolved_root),
            _check_release_workflow_posix_binaries_parity(resolved_root),
        ]

    passed_count = sum(1 for c in checks if c.get("ok") is True)
    failed_count = len(checks) - passed_count
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": failed_count == 0,
        "passed_checks": passed_count,
        "failed_checks": failed_count,
        "total_checks": len(checks),
        "elapsed_ms": round(elapsed_ms, 2),
        "checks": checks,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.downstream_transfer_gate",
        description="Run the automated clean-repo Downstream Transferability Gate.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Repository root to inspect (defaults to checkout root or bundled plugin root).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full structured JSON report.",
    )
    return parser


def _format_human(result: dict[str, Any]) -> str:
    status = "PASS" if result["ok"] else "FAIL"
    lines = [
        f"Downstream Transferability Gate: {status} "
        f"({result['passed_checks']}/{result['total_checks']} passed, {result['elapsed_ms']} ms)"
    ]
    for check in result["checks"]:
        mark = "PASS" if check["ok"] else "FAIL"
        lines.append(f"  [{mark}] {check['name']}: {check['detail']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python -m fractalpus.downstream_transfer_gate``."""
    args = _build_parser().parse_args(argv)
    result = run_downstream_transfer_gate(repo_root=args.repo_root)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(_format_human(result))
    return 0 if result["ok"] is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
