"""In-tree PEP 517 build backend for Fractalpus (pure Python 3.10+ stdlib).

Delegates metadata/editable builds to `setuptools.build_meta`, then injects the
canonical plugin payload (root manifests, hooks, scripts, skills, rules, pcp,
templates, examples, assets) into:
  - Wheel: `fractalpus/_plugin_root/<rel_posix>` with regenerated PEP 376 RECORD
  - Sdist: `<top_prefix>/<rel_posix>` with deterministic tar/gzip metadata

Always writes to a fresh sibling temp archive and atomically swaps via
`os.replace()` so repeated builds never append duplicate entries.
"""
from __future__ import annotations

import base64
import csv
import gzip
import hashlib
import io
import os
import shutil
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Any

_setuptools_backend: Any | None = None


def _get_setuptools_backend() -> Any:
    """Lazily import `setuptools.build_meta` so module import stays stdlib-only."""
    global _setuptools_backend
    if _setuptools_backend is None:
        from setuptools import build_meta

        _setuptools_backend = build_meta
    return _setuptools_backend


# Delegate standard PEP 517 hooks lazily to setuptools.
def get_requires_for_build_wheel(config_settings: dict[str, Any] | None = None) -> list[str]:
    return _get_setuptools_backend().get_requires_for_build_wheel(config_settings=config_settings)


def get_requires_for_build_sdist(config_settings: dict[str, Any] | None = None) -> list[str]:
    return _get_setuptools_backend().get_requires_for_build_sdist(config_settings=config_settings)


def get_requires_for_build_editable(config_settings: dict[str, Any] | None = None) -> list[str]:
    return _get_setuptools_backend().get_requires_for_build_editable(config_settings=config_settings)


def prepare_metadata_for_build_wheel(
    metadata_directory: str | os.PathLike[str],
    config_settings: dict[str, Any] | None = None,
) -> str:
    return _get_setuptools_backend().prepare_metadata_for_build_wheel(
        metadata_directory,
        config_settings=config_settings,
    )


def prepare_metadata_for_build_editable(
    metadata_directory: str | os.PathLike[str],
    config_settings: dict[str, Any] | None = None,
) -> str:
    return _get_setuptools_backend().prepare_metadata_for_build_editable(
        metadata_directory,
        config_settings=config_settings,
    )

# Canonical plugin payload bundled into `fractalpus/_plugin_root/` and sdists.
ROOT_FILES: tuple[str, ...] = (
    "LICENSE",
    "plugin.json",
    "mcp_config.json",
    "fractalpus.config.json",
    "fractalpus.config.schema.json",
    "hooks.json",
)
ROOT_DIRS: tuple[str, ...] = (
    "hooks",
    "scripts",
    "skills",
    "rules",
    "pcp",
    "templates",
    "examples",
    "assets",
    "smartscripts",
)
CORE_DOCS: tuple[str, ...] = (
    "docs/AGENT-SETUP.md",
    "docs/CAPABILITIES-AND-ROADMAP.md",
    "docs/ARCHITECTURE.md",
    "docs/GHOST-HANDS.md",
)

EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".ops",
        "__pycache__",
        ".pytest_cache",
        ".venv",
        "venv",
        "dist",
        "build",
        "node_modules",
    }
)
EXCLUDED_SUFFIXES: tuple[str, ...] = (".pyc", ".pyo", ".pyd", ".tmp")

_BUNDLE_PREFIX = "fractalpus/_plugin_root/"
_STALE_TOP_LEVEL_DIRS: tuple[str, ...] = ("scripts", "hooks")
_ALLOWED_TOP_LEVEL_EXACT: frozenset[str] = frozenset({"fractalpus"})
_ALLOWED_TOP_LEVEL_SUFFIXES: tuple[str, ...] = (".dist-info", ".data")
_ZIP_DATE_TIME = (2020, 1, 1, 0, 0, 0)
_TAR_MTIME = 1577836800  # 2020-01-01T00:00:00Z
_REGULAR_FILE_MODE = 0o644
_ZIP_REGULAR_ATTR = (0o100000 | _REGULAR_FILE_MODE) << 16


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _is_excluded_dir(name: str) -> bool:
    return name in EXCLUDED_DIR_NAMES or name.endswith(".egg-info")


def _is_excluded_file(name: str) -> bool:
    low = name.lower()
    return low.endswith(EXCLUDED_SUFFIXES)


def _should_exclude_sdist_member(rel_parts: tuple[str, ...]) -> bool:
    """Exclude runtime/cache leaks from existing sdist members while preserving *.egg-info."""
    if not rel_parts:
        return False
    for part in rel_parts[:-1]:
        if part in (".ops", "__pycache__", ".pytest_cache", ".git"):
            return True
    last = rel_parts[-1]
    if last in (".ops", "__pycache__", ".pytest_cache", ".git"):
        return True
    return _is_excluded_file(last)


def _should_exclude_wheel_member(arcname: str) -> bool:
    parts = [p for p in arcname.replace("\\", "/").split("/") if p]
    if not parts:
        return False
    for part in parts[:-1]:
        if _is_excluded_dir(part):
            return True
    return _is_excluded_file(parts[-1])


def _is_allowed_wheel_member(norm_name: str) -> bool:
    """Allow only `fractalpus/...`, `*.dist-info/...`, and `*.data/...` entries."""
    parts = [p for p in norm_name.split("/") if p]
    if not parts:
        return False
    top = parts[0]
    if top in _ALLOWED_TOP_LEVEL_EXACT:
        return True
    return top.endswith(_ALLOWED_TOP_LEVEL_SUFFIXES)


def _clean_stale_build_lib(repo_root: Path) -> None:
    """Remove stale legacy top-level dirs left in `build/lib/` by older setuptools builds."""
    build_lib = repo_root / "build" / "lib"
    if not build_lib.is_dir():
        return
    for name in _STALE_TOP_LEVEL_DIRS:
        candidate = build_lib / name
        if candidate.is_symlink() or candidate.is_file():
            _cleanup_quietly(candidate)
        elif candidate.is_dir():
            shutil.rmtree(candidate)


def _iter_package_py_files(repo_root: Path) -> list[tuple[str, Path]]:
    """Return sorted ``(rel_posix, abs_path)`` pairs for all ``fractalpus/**/*.py`` files.

    Guarantees that every nested Python package (including all ``fractalpus.*_cells``
    subpackages) is present in built wheels even if setuptools cache or discovery lags.
    """
    pkg_dir = repo_root / "fractalpus"
    if not pkg_dir.is_dir():
        return []
    collected: dict[str, Path] = {}
    for current_root, dirnames, filenames in os.walk(pkg_dir):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not _is_excluded_dir(d) and d != "_plugin_root"
        )
        current_path = Path(current_root)
        for fname in sorted(filenames):
            if not fname.endswith(".py") or _is_excluded_file(fname):
                continue
            abs_file = current_path / fname
            rel_posix = abs_file.relative_to(repo_root).as_posix()
            collected[rel_posix] = abs_file
    return sorted(collected.items(), key=lambda item: item[0])


def _iter_plugin_files(repo_root: Path) -> list[tuple[str, Path]]:
    """Return sorted `(rel_posix, abs_path)` pairs for the canonical plugin bundle."""
    collected: dict[str, Path] = {}

    for rel_name in ROOT_FILES:
        abs_path = repo_root / rel_name
        if abs_path.is_file() and not _is_excluded_file(abs_path.name):
            collected[rel_name] = abs_path

    for root_dir_name in ROOT_DIRS:
        base_dir = repo_root / root_dir_name
        if not base_dir.is_dir():
            continue
        for current_root, dirnames, filenames in os.walk(base_dir):
            dirnames[:] = sorted(d for d in dirnames if not _is_excluded_dir(d))
            current_path = Path(current_root)
            for fname in sorted(filenames):
                if _is_excluded_file(fname):
                    continue
                abs_file = current_path / fname
                rel_posix = abs_file.relative_to(repo_root).as_posix()
                collected[rel_posix] = abs_file

    for rel_doc in CORE_DOCS:
        abs_path = repo_root / rel_doc
        if abs_path.is_file() and not _is_excluded_file(abs_path.name):
            collected[rel_doc] = abs_path

    # Dynamically bundle user-facing guide docs (e.g. docs/guide/EMERGENT-ONBOARDING.md)
    # without hardcoding individual filenames.
    guide_dir = repo_root / "docs" / "guide"
    if guide_dir.is_dir():
        for abs_path in sorted(guide_dir.glob("*.md")):
            if abs_path.is_file() and not _is_excluded_file(abs_path.name):
                rel_posix = abs_path.relative_to(repo_root).as_posix()
                collected[rel_posix] = abs_path

    return sorted(collected.items(), key=lambda item: item[0])


def _record_digest(data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
    return f"sha256={digest}"


def _make_zip_info(arcname: str, *, external_attr: int = _ZIP_REGULAR_ATTR) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(filename=arcname, date_time=_ZIP_DATE_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3  # Unix
    info.external_attr = external_attr
    return info


def _build_record_bytes(entries: list[tuple[str, bytes]], record_path: str) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=",", quotechar='"', lineterminator="\n")
    for arcname, payload in entries:
        writer.writerow([arcname, _record_digest(payload), str(len(payload))])
    writer.writerow([record_path, "", ""])
    return buf.getvalue().encode("utf-8")


def _cleanup_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def build_editable(
    wheel_directory: str | os.PathLike[str],
    config_settings: dict[str, Any] | None = None,
    metadata_directory: str | os.PathLike[str] | None = None,
) -> str:
    """Clean stale `build/lib/` legacy dirs before delegating editable build."""
    _clean_stale_build_lib(_repo_root())
    return _get_setuptools_backend().build_editable(
        wheel_directory,
        config_settings=config_settings,
        metadata_directory=metadata_directory,
    )


def build_wheel(
    wheel_directory: str | os.PathLike[str],
    config_settings: dict[str, Any] | None = None,
    metadata_directory: str | os.PathLike[str] | None = None,
) -> str:
    """Build wheel via setuptools, then repack with `fractalpus/_plugin_root/*`."""
    repo_root = _repo_root()
    _clean_stale_build_lib(repo_root)
    whl_name = _get_setuptools_backend().build_wheel(
        wheel_directory,
        config_settings=config_settings,
        metadata_directory=metadata_directory,
    )
    whl_path = Path(wheel_directory) / whl_name
    plugin_files = _iter_plugin_files(repo_root)

    fd, tmp_name = tempfile.mkstemp(
        prefix=".fractalpus-",
        suffix=".whl.tmp",
        dir=str(whl_path.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        record_path: str | None = None
        dist_info_dir: str | None = None
        top_level_written = False
        recorded_entries: list[tuple[str, bytes]] = []
        written_names: set[str] = set()

        with zipfile.ZipFile(whl_path, "r") as src_zf, zipfile.ZipFile(
            tmp_path, "w", compression=zipfile.ZIP_DEFLATED
        ) as dst_zf:
            for item in src_zf.infolist():
                norm_name = item.filename.replace("\\", "/")
                if norm_name.endswith(".dist-info/RECORD") and norm_name.count("/") == 1:
                    record_path = norm_name
                    dist_info_dir = norm_name.rsplit("/", 1)[0]
                    continue
                if norm_name.startswith(_BUNDLE_PREFIX):
                    continue
                if item.is_dir():
                    continue
                if not _is_allowed_wheel_member(norm_name):
                    continue
                if _should_exclude_wheel_member(norm_name):
                    continue
                if norm_name in written_names:
                    continue

                if norm_name.endswith(".dist-info/top_level.txt") and norm_name.count("/") == 1:
                    payload = b"fractalpus\n"
                    top_level_written = True
                else:
                    payload = src_zf.read(item.filename)
                out_info = zipfile.ZipInfo(filename=norm_name, date_time=_ZIP_DATE_TIME)
                out_info.compress_type = zipfile.ZIP_DEFLATED
                out_info.create_system = item.create_system
                out_info.external_attr = item.external_attr or _ZIP_REGULAR_ATTR
                dst_zf.writestr(out_info, payload)
                written_names.add(norm_name)
                recorded_entries.append((norm_name, payload))

            if record_path is None:
                raise RuntimeError(f"Could not locate *.dist-info/RECORD inside {whl_path}")

            if not top_level_written and dist_info_dir is not None:
                tl_name = f"{dist_info_dir}/top_level.txt"
                tl_payload = b"fractalpus\n"
                dst_zf.writestr(_make_zip_info(tl_name), tl_payload)
                written_names.add(tl_name)
                recorded_entries.append((tl_name, tl_payload))

            for rel_posix, abs_path in _iter_package_py_files(repo_root):
                if rel_posix in written_names:
                    continue
                payload = abs_path.read_bytes()
                out_info = _make_zip_info(rel_posix)
                dst_zf.writestr(out_info, payload)
                written_names.add(rel_posix)
                recorded_entries.append((rel_posix, payload))

            for rel_posix, abs_path in plugin_files:
                arcname = f"{_BUNDLE_PREFIX}{rel_posix}"
                if arcname in written_names:
                    continue
                payload = abs_path.read_bytes()
                out_info = _make_zip_info(arcname)
                dst_zf.writestr(out_info, payload)
                written_names.add(arcname)
                recorded_entries.append((arcname, payload))

            record_bytes = _build_record_bytes(recorded_entries, record_path)
            dst_zf.writestr(_make_zip_info(record_path), record_bytes)

        os.replace(tmp_path, whl_path)
    except Exception:
        _cleanup_quietly(tmp_path)
        raise

    return whl_name


def _normalize_tar_name(name: str) -> str:
    norm = name.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.rstrip("/")


def build_sdist(
    sdist_directory: str | os.PathLike[str],
    config_settings: dict[str, Any] | None = None,
) -> str:
    """Build sdist via setuptools, then repack cleanly with canonical plugin files."""
    sdist_name = _get_setuptools_backend().build_sdist(
        sdist_directory,
        config_settings=config_settings,
    )
    sdist_path = Path(sdist_directory) / sdist_name
    repo_root = _repo_root()
    plugin_files = _iter_plugin_files(repo_root)

    default_prefix = (
        sdist_name[: -len(".tar.gz")]
        if sdist_name.endswith(".tar.gz")
        else Path(sdist_name).stem
    )

    fd, tmp_name = tempfile.mkstemp(
        prefix=".fractalpus-",
        suffix=".tar.gz.tmp",
        dir=str(sdist_path.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        top_prefix: str | None = None
        seen_names: set[str] = set()

        with (
            tarfile.open(sdist_path, "r:gz") as src_tf,
            open(tmp_path, "wb") as raw_out,
            gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz_out,
            tarfile.open(fileobj=gz_out, mode="w", format=tarfile.PAX_FORMAT) as dst_tf,
        ):
            for member in src_tf.getmembers():
                norm_name = _normalize_tar_name(member.name)
                if not norm_name:
                    continue
                parts = tuple(p for p in norm_name.split("/") if p)
                if not parts:
                    continue
                if top_prefix is None:
                    top_prefix = parts[0]
                rel_parts = parts[1:] if parts[0] == top_prefix else parts
                if _should_exclude_sdist_member(rel_parts):
                    continue
                if norm_name in seen_names:
                    continue

                clean_info = tarfile.TarInfo(name=norm_name)
                clean_info.type = member.type
                clean_info.mode = member.mode
                clean_info.uid = 0
                clean_info.gid = 0
                clean_info.uname = ""
                clean_info.gname = ""
                clean_info.mtime = member.mtime
                clean_info.linkname = member.linkname
                clean_info.size = member.size

                if member.isfile():
                    extracted = src_tf.extractfile(member)
                    if extracted is None:
                        continue
                    data = extracted.read()
                    clean_info.size = len(data)
                    dst_tf.addfile(clean_info, io.BytesIO(data))
                elif member.isdir():
                    clean_info.size = 0
                    dst_tf.addfile(clean_info)
                else:
                    dst_tf.addfile(clean_info)

                seen_names.add(norm_name)

            prefix = top_prefix or default_prefix
            for rel_posix, abs_path in plugin_files:
                arcname = f"{prefix}/{rel_posix}"
                if arcname in seen_names:
                    continue
                data = abs_path.read_bytes()
                info = tarfile.TarInfo(name=arcname)
                info.type = tarfile.REGTYPE
                info.mode = _REGULAR_FILE_MODE
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                info.mtime = _TAR_MTIME
                info.size = len(data)
                dst_tf.addfile(info, io.BytesIO(data))
                seen_names.add(arcname)

        os.replace(tmp_path, sdist_path)
    except Exception:
        _cleanup_quietly(tmp_path)
        raise

    return sdist_name
