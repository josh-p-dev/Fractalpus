"""Tests for Wave 7 downstream release distribution, binary installer, profiler, and transfer gate.

Covers Contracts A1, A2, B1, B2, C1, D1, and D2 with zero real network calls,
zero bare ``scripts`` imports, and zero ``sys.path`` mutations.
"""

from __future__ import annotations

import base64
import csv
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import types
import urllib.request
import zipfile

import pytest

from fractalpus import _build_backend, release_train
from fractalpus.cul import binary_installer as bi
from fractalpus.train_autopilot import CommandResult

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "release.yml"
PROFILER_PATH = REPO_ROOT / "scripts" / "repo_profiler.py"

CORE_DOCS: tuple[str, ...] = (
    "docs/AGENT-SETUP.md",
    "docs/CAPABILITIES-AND-ROADMAP.md",
    "docs/ARCHITECTURE.md",
    "docs/GHOST-HANDS-CUL.md",
)

FORBIDDEN_DOWNSTREAM_LEAKS: tuple[str, ...] = (
    "D:\\Fractalpus",
    "D:/Fractalpus",
    "scripts/org_bus.py",
    "borax_stub_audit.py",
    "anti_theater_guard.py",
    "scripts/check_public_hygiene.py",
)


def _load_repo_profiler() -> types.ModuleType:
    """Load ``scripts/repo_profiler.py`` safely without mutating ``sys.path``."""
    mod_name = "_fractalpus_test_repo_profiler"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(mod_name, PROFILER_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {PROFILER_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    return mod


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _make_zip_bytes(
    entries: list[tuple[str, bytes, int | None]],
) -> bytes:
    """Build an in-memory zip archive from ``(arcname, payload, external_attr)`` tuples."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, payload, ext_attr in entries:
            info = zipfile.ZipInfo(filename=arcname, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            if ext_attr is not None:
                info.create_system = 3
                info.external_attr = ext_attr
            zf.writestr(info, payload)
    return buf.getvalue()


def _make_valid_bundle(
    cli_bytes: bytes = b"MZ-cul-cli-fake",
    daemon_bytes: bytes = b"MZ-culd-fake",
) -> bytes:
    return _make_zip_bytes(
        [
            ("cul_cli.exe", cli_bytes, 0o100755 << 16),
            ("culd.exe", daemon_bytes, 0o100755 << 16),
        ]
    )


def _worktree_env(*, clear_pythonpath: bool = False) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if clear_pythonpath:
        env["PYTHONPATH"] = ""
    else:
        env["PYTHONPATH"] = str(REPO_ROOT)
    return env


def _write_minimal_wheel(path: Path, version: str) -> None:
    dist_info = f"fractalpus-{version}.dist-info"
    metadata = (
        "Metadata-Version: 2.1\n"
        "Name: fractalpus\n"
        f"Version: {version}\n"
        "\n"
        "Minimal test wheel.\n"
    ).encode("utf-8")
    pkg_init = f'__version__ = "{version}"\n'.encode("utf-8")
    record_path = f"{dist_info}/RECORD"

    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=",", quotechar='"', lineterminator="\n")
    entries = [
        ("fractalpus/__init__.py", pkg_init),
        (f"{dist_info}/METADATA", metadata),
    ]
    for arcname, payload in entries:
        digest = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=").decode("ascii")
        writer.writerow([arcname, f"sha256={digest}", str(len(payload))])
    writer.writerow([record_path, "", ""])
    record_bytes = buf.getvalue().encode("utf-8")

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, payload in entries:
            zf.writestr(arcname, payload)
        zf.writestr(record_path, record_bytes)


def _write_minimal_sdist(path: Path, prefix: str) -> None:
    raw_buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=raw_buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
            payload = b"[project]\nname = 'fractalpus'\n"
            info = tarfile.TarInfo(name=f"{prefix}/pyproject.toml")
            info.size = len(payload)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(payload))
    path.write_bytes(raw_buf.getvalue())


def _create_ext_ts_nextjs_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (root / "tsconfig.json").write_text('{"compilerOptions":{"strict":true}}\n', encoding="utf-8")
    (root / "next.config.ts").write_text("export default {};\n", encoding="utf-8")
    (root / "package.json").write_text(
        json.dumps(
            {
                "name": "sample-next-app",
                "packageManager": "pnpm@9.0.0",
                "dependencies": {"next": "15.0.0", "react": "19.0.0"},
                "devDependencies": {"typescript": "5.6.0", "vitest": "2.0.0", "eslint": "9.0.0"},
                "scripts": {
                    "lint": "eslint .",
                    "typecheck": "tsc --noEmit",
                    "test": "vitest run",
                    "build": "next build",
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (root / "src").mkdir()
    (root / "src" / "app.tsx").write_text("export const ok = true;\n", encoding="utf-8")
    return root


def _create_ext_python_uv_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        "\n".join(
            [
                "[project]",
                'name = "sample-py-app"',
                'version = "0.1.0"',
                'dependencies = ["fastapi>=0.115"]',
                "",
                "[project.optional-dependencies]",
                'dev = ["pytest>=8", "ruff>=0.6", "mypy>=1.11"]',
                "",
                "[build-system]",
                'requires = ["hatchling"]',
                'build-backend = "hatchling.build"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (root / "tests").mkdir()
    (root / "tests" / "test_app.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    return root


def _create_ext_rust_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "Cargo.toml").write_text(
        '[package]\nname = "sample-rust"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (root / "src").mkdir()
    (root / "src" / "lib.rs").write_text("pub fn add(a: i32, b: i32) -> i32 { a + b }\n", encoding="utf-8")
    return root


def _create_ext_go_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "go.mod").write_text("module example.com/sample-go\n\ngo 1.22\n", encoding="utf-8")
    (root / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")
    return root


def _create_ext_java_maven_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pom.xml").write_text("<project><modelVersion>4.0.0</modelVersion></project>\n", encoding="utf-8")
    (root / "src" / "main" / "java").mkdir(parents=True)
    (root / "src" / "main" / "java" / "App.java").write_text("class App {}\n", encoding="utf-8")
    return root


def _create_ext_java_gradle_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "build.gradle").write_text("plugins { id 'java' }\n", encoding="utf-8")
    (root / "src" / "main" / "java").mkdir(parents=True)
    (root / "src" / "main" / "java" / "App.java").write_text("class App {}\n", encoding="utf-8")
    return root


def _create_ext_polyglot_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(
        json.dumps(
            {
                "name": "polyglot-root",
                "workspaces": ["apps/web"],
                "scripts": {"lint": "eslint .", "build": "npm run build --workspaces"},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    web = root / "apps" / "web"
    web.mkdir(parents=True)
    (web / "package.json").write_text(
        json.dumps(
            {
                "name": "web",
                "scripts": {"test": "node --test", "build": "vite build"},
            }
        ),
        encoding="utf-8",
    )
    (web / "tsconfig.json").write_text("{}\n", encoding="utf-8")

    api = root / "services" / "api"
    api.mkdir(parents=True)
    (api / "pyproject.toml").write_text(
        '[project]\nname = "api"\ndependencies = ["fastapi"]\n[project.optional-dependencies]\ndev = ["pytest", "ruff"]\n',
        encoding="utf-8",
    )
    (api / "test_api.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    core = root / "crates" / "core"
    core.mkdir(parents=True)
    (core / "Cargo.toml").write_text(
        '[package]\nname = "core"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    return root


# ---------------------------------------------------------------------------
# 1. fractalpus.cul.binary_installer (Contract B1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/josh-p-dev/Fractalpus/releases/download/v3.4.0/fractalpus-cul-windows-x86_64.zip",
        "https://api.github.com/repos/josh-p-dev/Fractalpus/releases/latest",
        "https://objects.githubusercontent.com/github-production-release-asset-2e65be/12345",
        "https://release-assets.githubusercontent.com/github-production-release-asset/12345",
        "https://github-releases.githubusercontent.com/12345/asset.zip",
    ],
)
def test_validate_download_url_allows_github_https(url: str) -> None:
    assert bi.validate_download_url(url) == url


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://github.com/josh-p-dev/Fractalpus/releases/download/v3.4.0/asset.zip",
        "file:///etc/passwd",
        "ftp://github.com/asset.zip",
        "https://user@github.com/josh-p-dev/Fractalpus/asset.zip",
        "https://192.0.2.1/foo.zip",
        "https://evil.example.com/foo.zip",
        "https://github.com/foo bar.zip",
        "https://github.com/foo\n.zip",
        "https://github.com/foo\x00.zip",
        "",
    ],
)
def test_validate_download_url_rejects_unsafe_urls(bad_url: str) -> None:
    with pytest.raises(bi.UnsafeDownloadURLError):
        bi.validate_download_url(bad_url)


def test_redirect_handler_fails_closed_on_unsafe_targets() -> None:
    handler_cls = next(
        (
            obj
            for obj in vars(bi).values()
            if isinstance(obj, type)
            and issubclass(obj, urllib.request.HTTPRedirectHandler)
            and obj is not urllib.request.HTTPRedirectHandler
        ),
        None,
    )
    assert handler_cls is not None, "Expected HTTTPRedirectHandler subclass in binary_installer"
    handler = handler_cls()
    origin_req = urllib.request.Request(
        "https://github.com/josh-p-dev/Fractalpus/releases/download/v3.4.0/asset.zip"
    )
    for bad_target in (
        "http://github.com/josh-p-dev/Fractalpus/releases/download/v3.4.0/asset.zip",
        "https://evil.example.com/asset.zip",
    ):
        with pytest.raises(bi.UnsafeDownloadURLError):
            handler.redirect_request(
                origin_req,
                io.BytesIO(),
                302,
                "Found",
                {"Location": bad_target},
                bad_target,
            )


def test_parse_sha256sums_valid_formats_and_errors() -> None:
    h1 = "a" * 64
    h2 = "B" * 64
    h3 = "c" * 64
    h4 = "d" * 64
    parsed = bi.parse_sha256sums(
        "\n".join(
            [
                "# comment line",
                "",
                f"{h1}  one.zip",
                f"{h2} two.exe",
                f"{h3}\tthree.exe",
                f"{h4} *four.zip",
            ]
        )
    )
    assert parsed == {
        "one.zip": h1,
        "two.exe": h2.lower(),
        "three.exe": h3,
        "four.zip": h4,
    }

    with pytest.raises(bi.ChecksumVerificationError):
        bi.parse_sha256sums("deadbeef  short.zip\n")
    with pytest.raises(bi.ChecksumVerificationError):
        bi.parse_sha256sums(f"{'z' * 64}  nonhex.zip\n")
    with pytest.raises(bi.ChecksumVerificationError):
        bi.parse_sha256sums(f"{h1}  dup.zip\n{h3}  dup.zip\n")


def test_verify_sha256_bytes_match_mismatch_and_invalid_hex() -> None:
    payload = b"fractalpus-binary-payload"
    expected = _sha256_hex(payload)

    matched, actual = bi.verify_sha256_bytes(payload, expected.upper())
    assert matched is True
    assert actual == expected

    mismatch_ok, mismatch_actual = bi.verify_sha256_bytes(payload, "0" * 64)
    assert mismatch_ok is False
    assert mismatch_actual == expected

    try:
        bad_ok, bad_actual = bi.verify_sha256_bytes(payload, "not-a-digest")
    except (bi.ChecksumVerificationError, ValueError):
        pass
    else:
        assert bad_ok is False
        assert bad_actual == expected


def test_normalize_release_tag() -> None:
    assert bi.normalize_release_tag("3.4.0") == "v3.4.0"
    assert bi.normalize_release_tag("v3.4.0") == "v3.4.0"
    for invalid in ("../v3.4.0", "v3.4", "3.4.0/../../etc", ""):
        with pytest.raises(ValueError):
            bi.normalize_release_tag(invalid)


def test_default_install_dir_windows_and_posix(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    win_local = tmp_path / "localappdata"
    assert (
        bi.default_install_dir(
            os_name="nt", env={"LOCALAPPDATA": str(win_local)}, home=fake_home
        )
        == win_local / "fractalpus" / "bin"
    )
    assert (
        bi.default_install_dir(os_name="nt", env={}, home=fake_home)
        == fake_home / "AppData" / "Local" / "fractalpus" / "bin"
    )
    assert (
        bi.default_install_dir(
            os_name="posix", env={"XDG_DATA_HOME": "/opt/xdg-data"}, home=fake_home
        )
        == Path("/opt/xdg-data") / "fractalpus" / "bin"
    )
    assert (
        bi.default_install_dir(
            os_name="posix", env={"XDG_DATA_HOME": "relative/data"}, home=fake_home
        )
        == fake_home / ".local" / "share" / "fractalpus" / "bin"
    )
    assert (
        bi.default_install_dir(os_name="posix", env={}, home=fake_home)
        == fake_home / ".local" / "share" / "fractalpus" / "bin"
    )


def test_resolve_platform_support_matrix() -> None:
    for arch in ("AMD64", "x86_64"):
        info = bi.resolve_platform_support(sys_platform="win32", machine=arch)
        assert info["supported"] is True
        assert info["status"] == "supported"
        assert info["asset_name"] == bi.WINDOWS_BUNDLE_ASSET

    for plat, arch in (("linux", "x86_64"), ("darwin", "arm64"), ("win32", "ARM64")):
        info = bi.resolve_platform_support(sys_platform=plat, machine=arch)
        assert info["supported"] is False
        assert info["status"] == "unsupported_platform"
        assert info["fallback_hint"]


def test_safe_extract_binaries_valid_and_atomic(tmp_path: Path) -> None:
    cli_data = b"cli-binary-bytes-v1"
    daemon_data = b"daemon-binary-bytes-v1"
    zip_bytes = _make_valid_bundle(cli_data, daemon_data)
    target = tmp_path / "bin"
    extracted = bi.safe_extract_binaries(zip_bytes, target)
    assert [p.name for p in extracted] == list(bi.EXPECTED_WINDOWS_BINARIES)
    assert (target / "cul_cli.exe").read_bytes() == cli_data
    assert (target / "culd.exe").read_bytes() == daemon_data


@pytest.mark.parametrize(
    ("label", "zip_bytes", "max_bytes"),
    [
        ("zip_slip", _make_zip_bytes([("../escape.exe", b"bad", None)]), 1024 * 1024),
        ("posix_abs", _make_zip_bytes([("/abs_escape.exe", b"bad", None)]), 1024 * 1024),
        ("win_drive", _make_zip_bytes([("C:/abs_escape.exe", b"bad", None)]), 1024 * 1024),
        (
            "nested_dir",
            _make_zip_bytes(
                [("sub/cul_cli.exe", b"bad", None), ("culd.exe", b"ok", None)]
            ),
            1024 * 1024,
        ),
        (
            "symlink",
            _make_zip_bytes(
                [
                    ("cul_cli.exe", b"target", 0o120777 << 16),
                    ("culd.exe", b"ok", 0o100755 << 16),
                ]
            ),
            1024 * 1024,
        ),
        (
            "extra_member",
            _make_zip_bytes(
                [
                    ("cul_cli.exe", b"ok", None),
                    ("culd.exe", b"ok", None),
                    ("evil.exe", b"bad", None),
                ]
            ),
            1024 * 1024,
        ),
        (
            "zip_bomb",
            _make_valid_bundle(b"A" * 64, b"B" * 64),
            16,
        ),
        (
            "missing_required",
            _make_zip_bytes([("cul_cli.exe", b"only-one", None)]),
            1024 * 1024,
        ),
        ("corrupt_zip", b"not-a-valid-zip-archive", 1024 * 1024),
    ],
)
def test_safe_extract_binaries_rejects_unsafe_archives(
    tmp_path: Path,
    label: str,
    zip_bytes: bytes,
    max_bytes: int,
) -> None:
    target = tmp_path / f"target_{label}"
    target.mkdir()
    with pytest.raises(bi.UnsafeArchiveError):
        bi.safe_extract_binaries(zip_bytes, target, max_uncompressed_bytes=max_bytes)
    assert list(target.iterdir()) == []
    assert not (tmp_path / "escape.exe").exists()
    assert not (tmp_path / "abs_escape.exe").exists()


def test_install_ghost_hands_binaries_flows(tmp_path: Path) -> None:
    cli_data = b"cli-bytes-3.4.0"
    daemon_data = b"daemon-bytes-3.4.0"
    bundle = _make_valid_bundle(cli_data, daemon_data)
    bundle_sha = _sha256_hex(bundle)
    sums_text = f"{bundle_sha}  {bi.WINDOWS_BUNDLE_ASSET}\n".encode("utf-8")

    asset_url = f"https://github.com/{bi.DEFAULT_GITHUB_REPO}/releases/download/v3.4.0/{bi.WINDOWS_BUNDLE_ASSET}"
    sums_url = f"https://github.com/{bi.DEFAULT_GITHUB_REPO}/releases/download/v3.4.0/{bi.CHECKSUMS_ASSET}"

    # Happy path
    dest = tmp_path / "install_ok"
    result = bi.install_ghost_hands_binaries(
        version="v3.4.0",
        target_dir=dest,
        fetcher=lambda url: {asset_url: bundle, sums_url: sums_text}[url],
        sys_platform="win32",
        machine="AMD64",
    )
    assert result["ok"] is True
    assert result["status"] == "installed"
    assert result["verified_sha256"] is True
    assert (dest / "cul_cli.exe").read_bytes() == cli_data
    assert (dest / "culd.exe").read_bytes() == daemon_data
    assert (dest / "install_receipt.json").is_file()
    status = bi.verify_installed_binaries(dest)
    assert status["ok"] is True

    # Tampered zip bytes -> fail closed, zero files written
    dest_tampered = tmp_path / "install_tampered"
    with pytest.raises(bi.ChecksumVerificationError):
        bi.install_ghost_hands_binaries(
            version="v3.4.0",
            target_dir=dest_tampered,
            fetcher=lambda url: {asset_url: bundle + b"tamper", sums_url: sums_text}[url],
            sys_platform="win32",
            machine="AMD64",
        )
    assert not dest_tampered.exists() or list(dest_tampered.iterdir()) == []

    # Missing asset entry in SHA256SUMS.txt -> fail closed, zero files written
    dest_missing_sum = tmp_path / "install_missing_sum"
    empty_sums = f"{'0' * 64}  other.zip\n".encode("utf-8")
    with pytest.raises(bi.ChecksumVerificationError):
        bi.install_ghost_hands_binaries(
            version="v3.4.0",
            target_dir=dest_missing_sum,
            fetcher=lambda url: {asset_url: bundle, sums_url: empty_sums}[url],
            sys_platform="win32",
            machine="AMD64",
        )
    assert not dest_missing_sum.exists() or list(dest_missing_sum.iterdir()) == []

    # Dry-run -> zero filesystem mutations
    dest_dry = tmp_path / "install_dry"
    dry_res = bi.install_ghost_hands_binaries(
        version="v3.4.0",
        target_dir=dest_dry,
        dry_run=True,
        sys_platform="win32",
        machine="AMD64",
    )
    assert dry_res["ok"] is True
    assert dry_res["status"] == "dry_run"
    assert dry_res["dry_run"] is True
    assert not dest_dry.exists()

    # Unsupported OS
    unsup_res = bi.install_ghost_hands_binaries(
        version="v3.4.0",
        target_dir=tmp_path / "install_linux",
        sys_platform="linux",
        machine="x86_64",
    )
    assert unsup_res["ok"] is True
    assert unsup_res["supported"] is False
    assert unsup_res["status"] == "unsupported_platform"


def test_verify_release_binary_manifest(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty_dist"
    empty_dir.mkdir()
    opt_absent = bi.verify_release_binary_manifest(empty_dir, required=False)
    assert opt_absent["ok"] is True
    assert opt_absent["present"] is False

    req_absent = bi.verify_release_binary_manifest(empty_dir, required=True)
    assert req_absent["ok"] is False
    assert req_absent["present"] is False

    valid_dir = tmp_path / "valid_dist"
    valid_dir.mkdir()
    bundle = _make_valid_bundle()
    (valid_dir / bi.WINDOWS_BUNDLE_ASSET).write_bytes(bundle)
    (valid_dir / bi.CHECKSUMS_ASSET).write_text(
        f"{_sha256_hex(bundle)}  {bi.WINDOWS_BUNDLE_ASSET}\n",
        encoding="utf-8",
    )
    good = bi.verify_release_binary_manifest(valid_dir, required=True)
    assert good["ok"] is True
    assert good["present"] is True
    assert good["verified_in_sha256sums"] is True

    bad_dir = tmp_path / "bad_dist"
    bad_dir.mkdir()
    (bad_dir / bi.WINDOWS_BUNDLE_ASSET).write_bytes(bundle)
    (bad_dir / bi.CHECKSUMS_ASSET).write_text(
        f"{'f' * 64}  {bi.WINDOWS_BUNDLE_ASSET}\n",
        encoding="utf-8",
    )
    bad = bi.verify_release_binary_manifest(bad_dir, required=True)
    assert bad["ok"] is False
    assert bad["present"] is True
    assert bad["errors"]


def test_binary_installer_cli(tmp_path: Path) -> None:
    env = _worktree_env()
    dry_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cul.binary_installer",
            "--install",
            "--version",
            "v3.4.0",
            "--dry-run",
            "--json",
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry_proc.returncode == 0, dry_proc.stderr
    dry_payload = json.loads(dry_proc.stdout)
    assert dry_payload["ok"] is True

    status_dir = tmp_path / "cli_status_bin"
    bundle = _make_valid_bundle()
    bi.safe_extract_binaries(bundle, status_dir)
    status_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cul.binary_installer",
            "--status",
            "--target-dir",
            str(status_dir),
            "--json",
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert status_proc.returncode == 0, status_proc.stderr
    status_payload = json.loads(status_proc.stdout)
    assert status_payload["ok"] is True

    assert bi.main(["--install", "--version", "v3.4.0", "--dry-run", "--json"]) == 0


# ---------------------------------------------------------------------------
# 2. fractalpus._build_backend (Contract A1)
# ---------------------------------------------------------------------------


def test_build_backend_core_docs_and_repack(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert set(_build_backend.CORE_DOCS) == set(CORE_DOCS)

    real_entries = {rel for rel, _ in _build_backend._iter_plugin_files(REPO_ROOT)}
    for doc in CORE_DOCS:
        assert doc in real_entries
    assert "docs/ROADMAP.md" not in real_entries
    non_core = [rel for rel in real_entries if rel.startswith("docs/") and rel not in CORE_DOCS]
    assert non_core == []

    # Minimal synthetic repo missing optional docs must not crash.
    minimal_repo = tmp_path / "minimal_repo"
    minimal_repo.mkdir()
    (minimal_repo / "plugin.json").write_text('{"name":"fractalpus"}\n', encoding="utf-8")
    min_entries = {rel for rel, _ in _build_backend._iter_plugin_files(minimal_repo)}
    assert min_entries == {"plugin.json"}

    # Synthetic wheel + sdist repack test with mocked setuptools backend.
    synth_repo = tmp_path / "synth_repo"
    (synth_repo / "docs").mkdir(parents=True)
    (synth_repo / "plugin.json").write_text('{"name":"fractalpus","version":"9.9.9"}\n', encoding="utf-8")
    for doc in CORE_DOCS:
        (synth_repo / doc).write_text(f"# {doc}\ncontent for {doc}\n", encoding="utf-8")
    (synth_repo / "docs" / "historical.md").write_text("should not be bundled\n", encoding="utf-8")

    class _FakeSetuptoolsBackend:
        @staticmethod
        def build_wheel(wheel_directory: str | os.PathLike[str], config_settings=None, metadata_directory=None) -> str:
            name = "fractalpus-9.9.9-py3-none-any.whl"
            _write_minimal_wheel(Path(wheel_directory) / name, "9.9.9")
            return name

        @staticmethod
        def build_sdist(sdist_directory: str | os.PathLike[str], config_settings=None) -> str:
            name = "fractalpus-9.9.9.tar.gz"
            _write_minimal_sdist(Path(sdist_directory) / name, "fractalpus-9.9.9")
            return name

    out_dir = tmp_path / "dist"
    out_dir.mkdir()
    monkeypatch.setattr(_build_backend, "_repo_root", lambda: synth_repo)
    monkeypatch.setattr(_build_backend, "_get_setuptools_backend", lambda: _FakeSetuptoolsBackend)

    whl_name = _build_backend.build_wheel(out_dir)
    whl_path = out_dir / whl_name
    with zipfile.ZipFile(whl_path, "r") as zf:
        whl_names = set(zf.namelist())
        for doc in CORE_DOCS:
            arcname = f"fractalpus/_plugin_root/{doc}"
            assert arcname in whl_names
        assert "fractalpus/_plugin_root/docs/historical.md" not in whl_names

        record_text = zf.read("fractalpus-9.9.9.dist-info/RECORD").decode("utf-8")
        record_map = {
            row[0]: (row[1], row[2])
            for row in csv.reader(io.StringIO(record_text))
            if row
        }
        for doc in CORE_DOCS:
            arcname = f"fractalpus/_plugin_root/{doc}"
            payload = zf.read(arcname)
            expected_b64 = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=").decode("ascii")
            assert record_map[arcname] == (f"sha256={expected_b64}", str(len(payload)))

    sdist_name = _build_backend.build_sdist(out_dir)
    sdist_path = out_dir / sdist_name
    with tarfile.open(sdist_path, "r:gz") as tf:
        sdist_names = set(tf.getnames())
        for doc in CORE_DOCS:
            assert f"fractalpus-9.9.9/{doc}" in sdist_names
        assert "fractalpus-9.9.9/docs/historical.md" not in sdist_names


# ---------------------------------------------------------------------------
# 3. scripts/repo_profiler.py (Contract C1)
# ---------------------------------------------------------------------------


def test_repo_profiler_stack_adaptive_plans_and_isolation(tmp_path: Path) -> None:
    profiler = _load_repo_profiler()
    assert profiler.is_fractalpus_repo(REPO_ROOT) is True

    repos = {
        "ts_next": _create_ext_ts_nextjs_repo(tmp_path / "ts_next"),
        "python_uv": _create_ext_python_uv_repo(tmp_path / "python_uv"),
        "rust": _create_ext_rust_repo(tmp_path / "rust"),
        "go": _create_ext_go_repo(tmp_path / "go"),
        "java_maven": _create_ext_java_maven_repo(tmp_path / "java_maven"),
        "java_gradle": _create_ext_java_gradle_repo(tmp_path / "java_gradle"),
        "polyglot": _create_ext_polyglot_repo(tmp_path / "polyglot"),
    }
    stage_order = {"lint": 0, "typecheck": 1, "test": 2, "build": 3}

    profiles: dict[str, dict] = {}
    for label, repo_dir in repos.items():
        assert profiler.is_fractalpus_repo(repo_dir) is False
        prof1 = profiler.profile_repo(repo_dir)
        prof2 = profiler.profile_repo(repo_dir)
        assert prof1["is_fractalpus_self"] is False
        assert prof1["pre_pr_verify"] == prof2["pre_pr_verify"]

        plan = prof1["pre_pr_verify"]
        assert plan["is_fractalpus_self"] is False
        assert plan["commands"], f"Expected non-empty commands for {label}"
        ranks = [stage_order[step["stage"]] for step in plan["steps"]]
        assert ranks == sorted(ranks), f"Non-canonical stage ordering for {label}: {plan['steps']}"
        assert len(plan["commands"]) == len(set(plan["commands"]))

        plan_json = json.dumps(plan)
        for leak in FORBIDDEN_DOWNSTREAM_LEAKS:
            assert leak not in plan_json, f"Leak {leak!r} in {label} pre_pr_verify"

        summary = profiler.compact_profile_summary(prof1)
        assert "pre_pr_verify" in summary
        pcp_md = profiler.render_project_pcp_md(prof1)
        agents_md = profiler.render_agents_project_rules(prof1)
        assert "Pre-PR Verify" in pcp_md
        assert "Pre-PR Verify" in agents_md
        profiles[label] = prof1

    ts_cmds = " | ".join(profiles["ts_next"]["pre_pr_verify"]["commands"])
    assert "pnpm" in ts_cmds and "test" in ts_cmds and "build" in ts_cmds
    py_cmds = " | ".join(profiles["python_uv"]["pre_pr_verify"]["commands"])
    assert "ruff" in py_cmds and "mypy" in py_cmds and "pytest" in py_cmds
    rust_cmds = " | ".join(profiles["rust"]["pre_pr_verify"]["commands"])
    assert "cargo clippy" in rust_cmds and "cargo check" in rust_cmds and "cargo test" in rust_cmds and "cargo build" in rust_cmds
    go_cmds = " | ".join(profiles["go"]["pre_pr_verify"]["commands"])
    assert "go vet ./..." in go_cmds and "go test ./..." in go_cmds and "go build ./..." in go_cmds
    mvn_cmds = " | ".join(profiles["java_maven"]["pre_pr_verify"]["commands"])
    assert "mvn" in mvn_cmds
    gradle_cmds = " | ".join(profiles["java_gradle"]["pre_pr_verify"]["commands"])
    assert "gradle" in gradle_cmds
    poly_cmds = " | ".join(profiles["polyglot"]["pre_pr_verify"]["commands"])
    assert "services/api" in poly_cmds and "crates/core" in poly_cmds

    # CLI subprocess under PYTHONPATH="" from external cwd
    ext_repo = repos["rust"]
    proc = subprocess.run(
        [sys.executable, "-B", str(PROFILER_PATH), "--repo", str(ext_repo), "--pre-pr-plan"],
        cwd=str(ext_repo),
        env=_worktree_env(clear_pythonpath=True),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    cli_plan = json.loads(proc.stdout)
    assert cli_plan["is_fractalpus_self"] is False
    assert cli_plan["commands"]


# ---------------------------------------------------------------------------
# 4. fractalpus.release_train (Contract B2)
# ---------------------------------------------------------------------------


def _make_fake_build_runner(dist_dir: Path, version: str):
    def _runner(cmd: list[str], cwd: str | None = None) -> CommandResult:
        if cmd[:3] == ["git", "rev-parse", "HEAD"]:
            return CommandResult(returncode=0, stdout="a" * 40 + "\n", stderr="")
        if "build" in cmd:
            _write_minimal_wheel(dist_dir / f"fractalpus-{version}-py3-none-any.whl", version)
            _write_minimal_sdist(dist_dir / f"fractalpus-{version}.tar.gz", f"fractalpus-{version}")
            return CommandResult(returncode=0, stdout="built\n", stderr="")
        if any("borax_stub_audit.py" in part for part in cmd):
            return CommandResult(returncode=0, stdout='{"ok": true}\n', stderr="")
        return CommandResult(returncode=0, stdout="", stderr="")

    return _runner


def test_release_train_build_and_attest_with_and_without_windows_assets(tmp_path: Path) -> None:
    version = "3.4.0"
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / "README.md").write_text("# Demo\n", encoding="utf-8")
    (repo_root / "CHANGELOG.md").write_text(f"## [{version}]\n- Added feature\n", encoding="utf-8")

    # With Windows binary assets present
    dist_with_win = tmp_path / "dist_with_win"
    dist_with_win.mkdir()
    bundle = _make_valid_bundle()
    (dist_with_win / bi.WINDOWS_BUNDLE_ASSET).write_bytes(bundle)
    for standalone in bi.WINDOWS_STANDALONE_ASSETS:
        (dist_with_win / standalone).write_bytes(f"MZ-{standalone}".encode("utf-8"))

    ctrl_win = release_train.ReleaseTrainController(
        release_train.ReleaseTrainConfig(version=version, repo_root=repo_root, dist_dir=dist_with_win),
        runner=_make_fake_build_runner(dist_with_win, version),
    )
    prov_win = ctrl_win.build_and_attest()
    artifact_names = {Path(p).name for p in ctrl_win.artifacts}
    assert bi.WINDOWS_BUNDLE_ASSET in artifact_names
    for standalone in bi.WINDOWS_STANDALONE_ASSETS:
        assert standalone in artifact_names

    sums = bi.parse_sha256sums((dist_with_win / "SHA256SUMS.txt").read_text(encoding="utf-8"))
    subject_names = {s["name"] for s in prov_win["subject"]}
    assert bi.WINDOWS_BUNDLE_ASSET in sums and bi.WINDOWS_BUNDLE_ASSET in subject_names
    for standalone in bi.WINDOWS_STANDALONE_ASSETS:
        assert standalone in sums and standalone in subject_names
    bin_receipt = prov_win["predicate"]["receipts"]["binary_assets"]
    assert bin_receipt["present"] is True
    assert bin_receipt["ok"] is True

    # Without Windows binary assets (backwards-compatibility)
    dist_py_only = tmp_path / "dist_py_only"
    dist_py_only.mkdir()
    ctrl_py = release_train.ReleaseTrainController(
        release_train.ReleaseTrainConfig(version=version, repo_root=repo_root, dist_dir=dist_py_only),
        runner=_make_fake_build_runner(dist_py_only, version),
    )
    prov_py = ctrl_py.build_and_attest()
    py_receipt = prov_py["predicate"]["receipts"]["binary_assets"]
    assert py_receipt["present"] is False
    assert py_receipt["ok"] is True


def test_collect_release_train_status_binary_assets_and_helpers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "status_repo"
    repo_root.mkdir()
    (repo_root / "pyproject.toml").write_text('[project]\nversion = "3.4.0"\n', encoding="utf-8")

    def _fake_git(_root: Path, args: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["rev-parse", "HEAD^{commit}"]:
            return subprocess.CompletedProcess(args, 0, "b" * 40 + "\n", "")
        if args[:2] == ["branch", "--show-current"]:
            return subprocess.CompletedProcess(args, 0, "main\n", "")
        if args[:2] == ["status", "--porcelain"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[0] == "describe":
            return subprocess.CompletedProcess(args, 0, "v3.4.0\n", "")
        if args[:2] == ["rev-parse", "v3.4.0^{commit}"]:
            return subprocess.CompletedProcess(args, 0, "b" * 40 + "\n", "")
        if args[:2] == ["rev-list", "--count"]:
            return subprocess.CompletedProcess(args, 0, "0\n", "")
        if args[0] == "log":
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(release_train, "_run_git", _fake_git)

    empty_wheels = tmp_path / "empty_wheels"
    empty_wheels.mkdir()
    clean_status = release_train.collect_release_train_status(repo_root, wheel_dir=empty_wheels)
    assert clean_status["binary_assets"]["present"] is False
    assert not any("Binary asset" in b for b in clean_status["readiness_and_blockers"]["blockers"])

    bad_wheels = tmp_path / "bad_wheels"
    bad_wheels.mkdir()
    (bad_wheels / bi.WINDOWS_BUNDLE_ASSET).write_bytes(_make_valid_bundle())
    (bad_wheels / bi.CHECKSUMS_ASSET).write_text(
        f"{'0' * 64}  {bi.WINDOWS_BUNDLE_ASSET}\n",
        encoding="utf-8",
    )
    bad_status = release_train.collect_release_train_status(repo_root, wheel_dir=bad_wheels)
    assert any("Binary asset" in b for b in bad_status["readiness_and_blockers"]["blockers"])

    inspected = release_train.inspect_release_binary_assets(
        bad_wheels,
        version="3.4.0",
        install_dir=tmp_path / "no_install",
    )
    assert inspected["manifest"]["present"] is True
    assert inspected["expected_assets"] == [bi.WINDOWS_BUNDLE_ASSET, *bi.WINDOWS_STANDALONE_ASSETS]
    assert inspected["release_urls"] is not None

    ctrl = release_train.ReleaseTrainController(
        release_train.ReleaseTrainConfig(version="3.4.0", repo_root=REPO_ROOT)
    )
    transfer = ctrl.verify_downstream_transfer()
    assert isinstance(transfer, dict)
    assert transfer["ok"] is True
    assert isinstance(transfer["checks"], list)


# ---------------------------------------------------------------------------
# 5. .github/workflows/release.yml (Contract A2)
# ---------------------------------------------------------------------------


def test_release_workflow_windows_binaries_and_gate_structure() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "\t" not in text
    assert "::warning::" not in text

    for marker in (
        "build-cul-windows:",
        "runs-on: windows-latest",
        "--features windows_live",
        "actions/cache@v4",
        "fractalpus-cul-windows-x86_64.zip",
        "cul_cli-windows-x86_64.exe",
        "culd-windows-x86_64.exe",
        "actions/upload-artifact@v4",
        "needs: [build-cul-windows]",
        "actions/download-artifact@v4",
        "SHA256SUMS.txt",
        "https://slsa.dev/provenance/v1",
        "downstream_transfer_gate",
        "gh release create",
        *CORE_DOCS,
    ):
        assert marker in text, f"Missing expected marker in release.yml: {marker}"


# ---------------------------------------------------------------------------
# 6. fractalpus.downstream_transfer_gate (Contract D1)
# ---------------------------------------------------------------------------


def test_downstream_transfer_gate_api_and_cli(tmp_path: Path) -> None:
    from fractalpus.downstream_transfer_gate import run_downstream_transfer_gate

    report = run_downstream_transfer_gate(REPO_ROOT)
    assert report["schema_version"] == "1.0"
    assert report["ok"] is True
    assert report["passed_checks"] == 4
    assert report["failed_checks"] == 0
    assert report["total_checks"] == 4
    check_names = {c["name"] for c in report["checks"]}
    assert check_names == {
        "stack_adaptive_profiler",
        "build_backend_core_docs_and_payload",
        "binary_installer_fail_closed_security",
        "release_workflow_windows_binaries_parity",
    }

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.downstream_transfer_gate",
            "--repo-root",
            str(REPO_ROOT),
            "--json",
        ],
        cwd=str(tmp_path),
        env=_worktree_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    cli_report = json.loads(proc.stdout)
    assert cli_report["ok"] is True
    assert cli_report["passed_checks"] == 4
