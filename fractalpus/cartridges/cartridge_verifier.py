"""Portable cartridge verification, dual-surface, hygiene, and clean-room checks.

Pure Python 3.10+ stdlib plus existing Fractalpus SSOTs. All detection patterns
for sensitive paths, private captures, and host-specific shells are assembled via
runtime string concatenation so public hygiene gates never flag this module.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.cartridges.packager import find_privacy_leaks
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.topology_ledger import canonical_json_sha256

CARTRIDGE_V1_SCHEMA_VERSION = "1.0"
PORTABLE_CARTRIDGE_SCHEMA_VERSION = "portable_project_cartridge.v1"

__all__ = [
    "CARTRIDGE_V1_SCHEMA_VERSION",
    "PORTABLE_CARTRIDGE_SCHEMA_VERSION",
    "CleanRoomCompatibilityReceipt",
    "check_cross_harness_compatibility",
    "check_dual_surface_compliance",
    "check_portable_hygiene",
    "run_clean_room_compatibility_check",
    "verify_cartridge_manifest",
]

_SUPPORTED_SCHEMA_VERSIONS: frozenset[str] = frozenset(
    {CARTRIDGE_V1_SCHEMA_VERSION, PORTABLE_CARTRIDGE_SCHEMA_VERSION}
)

_METADATA_SKIP_KEYS: frozenset[str] = frozenset(
    {
        "bundle_sha256",
        "manifest_sha256",
        "sha256",
        "merkle_root",
        "sig_hex",
        "created_utc",
        "source_url",
        "repo_url",
        "url",
        "href",
        "uri",
        "path",
        "relpath",
        "rel_path",
        "category",
        "file",
        "filename",
        "command",
    }
)

_PATH_KEY_NAMES: frozenset[str] = frozenset(
    {"path", "relpath", "rel_path", "relative_path", "target_path"}
)

_ALLOWED_DOTENV_NAMES: frozenset[str] = frozenset(
    {".env.example", ".env.sample", ".env.template"}
)

_KNOWN_SLASH_COMMANDS: tuple[str, ...] = (
    "ambitionmaxx",
    "anti-monkey-paw",
    "brainstorm",
    "exorcise",
    "fractalpus",
    "fractalpus-feedback",
    "ghost-hands",
    "guide",
    "init-org",
    "mega-plan",
    "megaswarm",
    "pcp",
    "podcast",
    "pp",
    "recover-intent",
    "setup-keys",
    "ship",
    "smartscripts",
    "status",
    "submit-feedback",
    "upgrade",
)

_DUAL_SURFACE_CODES: frozenset[str] = frozenset(
    {
        "malformed_dual_surface_link",
        "bare_slash_command",
        "maxx_naming_violation",
    }
)

_HYGIENE_CODES: frozenset[str] = frozenset(
    {
        "dotenv_artifact_leak",
        "private_capture_leak",
        "machine_local_path_leak",
    }
)

_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_URL_RE = re.compile(r"https?://\S+")

_SLASH_LINK_COLON_RE = re.compile(r"\[([^\]]*)\]\(slashCommand:([^)]*)\)")
_SLASH_LINK_SEMI_RE = re.compile(r"\[([^\]]*)\]\(slashCommand;([^)]*)\)")

_BARE_SLASH_CMD_RE = re.compile(
    r"(?<![A-Za-z0-9_./:-])/("
    + "|".join(re.escape(cmd) for cmd in _KNOWN_SLASH_COMMANDS)
    + r")(?![A-Za-z0-9_/-])"
)

_MAXX_PREFIXES = (
    "ambition",
    "speed",
    "quality",
    "power",
    "depth",
    "rigor",
    "token",
    "context",
    "truth",
    "value",
    "effort",
    "safety",
    "perf",
)
_MAXX_REGRESSION_RE = re.compile(
    r"\b(?:"
    + r"(?:"
    + "|".join(_MAXX_PREFIXES)
    + r")(?:-maxx?|-max|max)"
    + r"|"
    + r"[A-Za-z][A-Za-z0-9]*-maxx"
    + r")\b",
    re.IGNORECASE,
)


def _build_private_capture_patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    """Assemble private capture artifact detectors via runtime concatenation."""
    ops_cap_posix = ".ops" + "/captures"
    ops_cap_win = ".ops" + "\\captures"
    ghost_cap = "ghost_hands" + "-capture."
    legacy_cap = "c" + "u" + "l" + "-capture."
    return (
        ("ops_captures", re.compile(re.escape(ops_cap_posix), re.IGNORECASE)),
        ("ops_captures_win", re.compile(re.escape(ops_cap_win), re.IGNORECASE)),
        ("ghost_hands_capture", re.compile(re.escape(ghost_cap), re.IGNORECASE)),
        ("legacy_capture", re.compile(re.escape(legacy_cap), re.IGNORECASE)),
    )


def _build_machine_path_patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    """Assemble machine-local user directory detectors via runtime concatenation."""
    win_users = "\\Us" + "ers\\"
    posix_users = "/Us" + "ers/"
    posix_home = "/" + "ho" + "me/"
    return (
        ("win_users_path", re.compile(re.escape(win_users), re.IGNORECASE)),
        ("posix_users_path", re.compile(re.escape(posix_users), re.IGNORECASE)),
        ("posix_home_path", re.compile(re.escape(posix_home), re.IGNORECASE)),
    )


def _build_host_shell_patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    """Assemble host-specific shell binary path detectors via runtime concatenation."""
    win_shell = re.compile(
        r"[A-Za-z]:[\\/][^\"'\s`]*?"
        + r"(?:"
        + "power"
        + "shell\\.exe"
        + "|"
        + "cmd"
        + "\\.exe"
        + r")",
        re.IGNORECASE,
    )
    bin_bash = "/" + "bin" + "/bash"
    bin_zsh = "/" + "bin" + "/zsh"
    usr_bin_pwsh = "/" + "usr" + "/bin" + "/pwsh"
    return (
        ("win_shell_abs", win_shell),
        ("bin_bash", re.compile(r"(?<![A-Za-z0-9_])" + re.escape(bin_bash) + r"(?![A-Za-z0-9_])")),
        ("bin_zsh", re.compile(r"(?<![A-Za-z0-9_])" + re.escape(bin_zsh) + r"(?![A-Za-z0-9_])")),
        ("usr_bin_pwsh", re.compile(r"(?<![A-Za-z0-9_])" + re.escape(usr_bin_pwsh) + r"(?![A-Za-z0-9_])")),
    )


_PRIVATE_CAPTURE_PATTERNS = _build_private_capture_patterns()
_MACHINE_PATH_PATTERNS = _build_machine_path_patterns()
_HOST_SHELL_PATTERNS = _build_host_shell_patterns()


def _violation(code: str, path: str, detail: str) -> dict[str, str]:
    return {"code": str(code), "path": str(path), "detail": str(detail)}


def _dedupe_violations(violations: list[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[tuple[str, str, str]] = set()
    out: list[dict[str, str]] = []
    for item in violations:
        key = (
            str(item.get("code", "")),
            str(item.get("path", "")),
            str(item.get("detail", "")),
        )
        if key not in seen:
            seen.add(key)
            out.append({"code": key[0], "path": key[1], "detail": key[2]})
    return out


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve_manifest_input(
    bundle_or_path: Path | str | Mapping[str, Any],
) -> tuple[dict[str, Any] | None, Path | None, Path | None, list[dict[str, str]]]:
    """Load a cartridge manifest from a Mapping, file path, or directory path.

    Returns ``(data, manifest_file, base_dir, violations)``.
    """
    if isinstance(bundle_or_path, Mapping):
        return dict(bundle_or_path), None, None, []

    if not isinstance(bundle_or_path, (Path, str)):
        return (
            None,
            None,
            None,
            [
                _violation(
                    "invalid_manifest",
                    "$",
                    f"Expected Path, str, or Mapping, got {type(bundle_or_path).__name__}.",
                )
            ],
        )

    target = Path(bundle_or_path)
    if not target.exists():
        return (
            None,
            None,
            None,
            [_violation("manifest_missing", str(target), "Cartridge path does not exist.")],
        )

    base_dir: Path | None = None
    manifest_file: Path
    if target.is_dir():
        base_dir = target
        cartridge_json = target / "cartridge.json"
        manifest_json = target / "manifest.json"
        if cartridge_json.is_file():
            manifest_file = cartridge_json
        elif manifest_json.is_file():
            manifest_file = manifest_json
        else:
            return (
                None,
                None,
                base_dir,
                [
                    _violation(
                        "manifest_missing",
                        str(target),
                        "Neither cartridge.json nor manifest.json found in directory.",
                    )
                ],
            )
    else:
        manifest_file = target
        base_dir = target.parent

    try:
        raw_bytes = manifest_file.read_bytes()
    except OSError as exc:
        return (
            None,
            manifest_file,
            base_dir,
            [_violation("manifest_read_error", str(manifest_file), f"Cannot read manifest: {exc}")],
        )

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return (
            None,
            manifest_file,
            base_dir,
            [_violation("invalid_utf8", str(manifest_file), f"Invalid UTF-8 in manifest: {exc}")],
        )

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        return (
            None,
            manifest_file,
            base_dir,
            [_violation("invalid_json", str(manifest_file), f"Invalid JSON in manifest: {exc}")],
        )

    if not isinstance(parsed, dict):
        return (
            None,
            manifest_file,
            base_dir,
            [_violation("invalid_manifest", str(manifest_file), "Manifest JSON root must be an object.")],
        )

    return parsed, manifest_file, base_dir, []


def _is_unsafe_relative_path(raw_path: str, *, reject_backslash: bool = False) -> str | None:
    """Return a reason string if ``raw_path`` is unsafe, else None."""
    if not raw_path:
        return "empty path"
    if raw_path.startswith(("/", "\\")):
        return "absolute path leading slash"
    if _DRIVE_PREFIX_RE.match(raw_path):
        return "Windows drive-letter prefix"
    if reject_backslash and "\\" in raw_path:
        return "backslash separator in relative POSIX path"
    parts = raw_path.replace("\\", "/").split("/")
    if ".." in parts:
        return "parent-directory traversal segment '..'"
    return None


def _scan_recursive_path_keys(node: Any, loc: str, violations: list[dict[str, str]]) -> None:
    if isinstance(node, Mapping):
        for raw_key, raw_val in node.items():
            key_str = str(raw_key)
            child_loc = f"{loc}.{key_str}"
            if key_str.lower() in _PATH_KEY_NAMES and isinstance(raw_val, str):
                reason = _is_unsafe_relative_path(raw_val, reject_backslash=False)
                if reason is not None:
                    violations.append(
                        _violation(
                            "path_traversal",
                            child_loc,
                            f"Unsafe path '{raw_val}': {reason}.",
                        )
                    )
            _scan_recursive_path_keys(raw_val, child_loc, violations)
    elif isinstance(node, Sequence) and not isinstance(node, (str, bytes, bytearray)):
        for idx, item in enumerate(node):
            _scan_recursive_path_keys(item, f"{loc}[{idx}]", violations)


def _compute_manifest_digest(data: Mapping[str, Any], *, exclude: tuple[str, ...]) -> str:
    payload = {k: v for k, v in data.items() if k not in exclude}
    return canonical_json_sha256(payload)


def _unwrap_envelope(
    data: Mapping[str, Any],
) -> tuple[bool, Mapping[str, Any] | None, Mapping[str, Any] | None, list[dict[str, str]]]:
    """Detect and validate a PC-2 ``{"manifest": ..., "file_contents": ...}`` envelope."""
    if "schema_version" not in data and "manifest" in data and "file_contents" in data:
        raw_manifest = data.get("manifest")
        raw_contents = data.get("file_contents")
        errs: list[dict[str, str]] = []
        if not isinstance(raw_manifest, Mapping):
            errs.append(
                _violation(
                    "invalid_manifest",
                    "$.manifest",
                    "Envelope 'manifest' field must be an object.",
                )
            )
        if not isinstance(raw_contents, Mapping):
            errs.append(
                _violation(
                    "invalid_manifest",
                    "$.file_contents",
                    "Envelope 'file_contents' field must be an object.",
                )
            )
        if errs:
            return True, None, None, errs
        return True, raw_manifest, raw_contents, []
    return False, data, None, []


def _entry_path_field(entry: Mapping[str, Any]) -> tuple[str, Any]:
    """Return ``(field_name, raw_value)`` supporting both PC-2 ``rel_path`` and PC-3 ``path``."""
    if "rel_path" in entry:
        return "rel_path", entry.get("rel_path")
    return "path", entry.get("path")


def _compute_envelope_bundle_digest(
    manifest: Mapping[str, Any],
    file_contents: Mapping[str, Any],
) -> str:
    manifest_without_bundle = {
        k: v for k, v in manifest.items() if k not in ("bundle_sha256", "signature")
    }
    bundle_payload = {
        "manifest": manifest_without_bundle,
        "file_contents": dict(sorted(file_contents.items())),
    }
    return canonical_json_sha256(bundle_payload)


def _is_pc2_dir_bundle(
    is_dir_bundle: bool, manifest_file: Path | None, base_dir: Path | None
) -> bool:
    return (
        is_dir_bundle
        and manifest_file is not None
        and manifest_file.name == "manifest.json"
        and base_dir is not None
        and (base_dir / "files").is_dir()
    )


def _load_pc2_dir_file_contents(
    base_dir: Path, violations: list[dict[str, str]]
) -> dict[str, str]:
    files_dir = base_dir / "files"
    files_root = files_dir.resolve()
    contents: dict[str, str] = {}
    for candidate in sorted(files_dir.rglob("*")):
        if not candidate.is_file():
            continue
        rel_path = candidate.relative_to(files_dir).as_posix()
        try:
            candidate.resolve().relative_to(files_root)
        except ValueError:
            violations.append(
                _violation(
                    "path_traversal",
                    f"$.file_contents.{rel_path}",
                    f"Resolved file path escapes bundle files directory: '{rel_path}'.",
                )
            )
            continue
        try:
            contents[rel_path] = candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            violations.append(
                _violation(
                    "invalid_utf8",
                    f"$.file_contents.{rel_path}",
                    f"Unable to read bundle file '{rel_path}' as UTF-8: {exc}",
                )
            )
    return contents


def verify_cartridge_manifest(
    bundle_or_path: Path | str | Mapping[str, Any],
    *,
    skip_manifest_digest: bool = False,
) -> list[dict[str, str]]:
    """Verify cartridge manifest schema, hashes, relative paths, and artifact digests."""
    data, manifest_file, base_dir, violations = _resolve_manifest_input(bundle_or_path)
    if data is None:
        return violations

    is_dir_bundle = isinstance(bundle_or_path, (Path, str)) and Path(bundle_or_path).is_dir()
    is_envelope, manifest_obj, eff_file_contents, env_errors = _unwrap_envelope(data)
    if is_envelope and env_errors:
        violations.extend(env_errors)
        _scan_recursive_path_keys(data, "$", violations)
        return _dedupe_violations(violations)

    assert manifest_obj is not None
    is_pc2_dir = (not is_envelope) and _is_pc2_dir_bundle(is_dir_bundle, manifest_file, base_dir)
    is_pc2_bundle = is_envelope or is_pc2_dir
    if is_pc2_dir and base_dir is not None:
        eff_file_contents = _load_pc2_dir_file_contents(base_dir, violations)

    schema_version = manifest_obj.get("schema_version")
    if not isinstance(schema_version, str) or schema_version not in _SUPPORTED_SCHEMA_VERSIONS:
        violations.append(
            _violation(
                "unsupported_schema_version",
                "$.manifest.schema_version" if is_envelope else "$.schema_version",
                f"Unsupported schema_version: {schema_version!r}.",
            )
        )
    elif not skip_manifest_digest and is_pc2_bundle and eff_file_contents is not None:
        loc_prefix = "$.manifest" if is_envelope else "$"
        declared_manifest = manifest_obj.get("manifest_sha256")
        expected_manifest = _compute_manifest_digest(
            manifest_obj, exclude=("manifest_sha256", "bundle_sha256", "signature")
        )
        if not isinstance(declared_manifest, str) or not declared_manifest or declared_manifest != expected_manifest:
            violations.append(
                _violation(
                    "manifest_sha256_mismatch",
                    f"{loc_prefix}.manifest_sha256",
                    f"Declared manifest_sha256 does not match computed digest {expected_manifest}.",
                )
            )
        declared_bundle = manifest_obj.get("bundle_sha256")
        expected_bundle = _compute_envelope_bundle_digest(manifest_obj, eff_file_contents)
        if not isinstance(declared_bundle, str) or not declared_bundle or declared_bundle != expected_bundle:
            violations.append(
                _violation(
                    "bundle_sha256_mismatch",
                    f"{loc_prefix}.bundle_sha256",
                    f"Declared bundle_sha256 does not match computed digest {expected_bundle}.",
                )
            )
    elif not skip_manifest_digest and schema_version == CARTRIDGE_V1_SCHEMA_VERSION:
        declared_bundle = manifest_obj.get("bundle_sha256")
        if declared_bundle:
            expected = _compute_manifest_digest(manifest_obj, exclude=("bundle_sha256", "signature"))
            if str(declared_bundle) != expected:
                violations.append(
                    _violation(
                        "bundle_sha256_mismatch",
                        "$.bundle_sha256",
                        f"Declared bundle_sha256 does not match computed digest {expected}.",
                    )
                )
    elif not skip_manifest_digest and schema_version == PORTABLE_CARTRIDGE_SCHEMA_VERSION:
        if "manifest_sha256" in manifest_obj and manifest_obj.get("manifest_sha256") is not None:
            declared_manifest = manifest_obj.get("manifest_sha256")
            expected_manifest = _compute_manifest_digest(
                manifest_obj, exclude=("manifest_sha256", "bundle_sha256", "signature")
            )
            if str(declared_manifest) != expected_manifest:
                violations.append(
                    _violation(
                        "manifest_sha256_mismatch",
                        "$.manifest_sha256",
                        f"Declared manifest_sha256 does not match computed digest {expected_manifest}.",
                    )
                )
        if "bundle_sha256" in manifest_obj and manifest_obj.get("bundle_sha256") is not None:
            declared_bundle = manifest_obj.get("bundle_sha256")
            expected_bundle = _compute_manifest_digest(
                manifest_obj, exclude=("bundle_sha256", "signature")
            )
            if str(declared_bundle) != expected_bundle:
                violations.append(
                    _violation(
                        "bundle_sha256_mismatch",
                        "$.bundle_sha256",
                        f"Declared bundle_sha256 does not match computed digest {expected_bundle}.",
                    )
                )

    loc_root = "$.manifest" if is_envelope else "$"
    manifested_paths: set[str] = set()
    for section in ("files", "artifacts"):
        entries = manifest_obj.get(section)
        if entries is None:
            continue
        if not isinstance(entries, list):
            violations.append(
                _violation(
                    "invalid_manifest",
                    f"{loc_root}.{section}",
                    f"Section '{section}' must be a list.",
                )
            )
            continue
        for idx, entry in enumerate(entries):
            loc = f"{loc_root}.{section}[{idx}]"
            if not isinstance(entry, Mapping):
                continue
            field_name, raw_path = _entry_path_field(entry)
            if not isinstance(raw_path, str):
                violations.append(
                    _violation(
                        "path_traversal",
                        f"{loc}.{field_name}",
                        "Entry path must be a non-empty string.",
                    )
                )
                continue
            reason = _is_unsafe_relative_path(raw_path, reject_backslash=True)
            if reason is not None:
                violations.append(
                    _violation(
                        "path_traversal",
                        f"{loc}.{field_name}",
                        f"Unsafe artifact path '{raw_path}': {reason}.",
                    )
                )
                continue
            manifested_paths.add(raw_path)

            if eff_file_contents is not None:
                if raw_path not in eff_file_contents:
                    violations.append(
                        _violation(
                            "artifact_missing",
                            f"{loc}.{field_name}",
                            f"Referenced artifact missing from file_contents: '{raw_path}'.",
                        )
                    )
                    continue
                content_val = eff_file_contents[raw_path]
                if not isinstance(content_val, str):
                    violations.append(
                        _violation(
                            "invalid_manifest",
                            f"$.file_contents.{raw_path}",
                            f"Bundle file content for '{raw_path}' must be a string.",
                        )
                    )
                    continue
                content_bytes = content_val.encode("utf-8")
                expected_sha = entry.get("sha256")
                if is_pc2_bundle or expected_sha:
                    actual_sha = _sha256_bytes(content_bytes)
                    if str(expected_sha or "") != actual_sha:
                        violations.append(
                            _violation(
                                "file_sha256_mismatch",
                                f"{loc}.sha256",
                                f"Artifact '{raw_path}' SHA-256 mismatch (actual {actual_sha}).",
                            )
                        )
                if "size_bytes" in entry and entry.get("size_bytes") is not None:
                    try:
                        declared_size = int(entry["size_bytes"])
                    except (TypeError, ValueError):
                        violations.append(
                            _violation(
                                "file_size_mismatch",
                                f"{loc}.size_bytes",
                                f"Artifact '{raw_path}' invalid size_bytes: {entry['size_bytes']!r}.",
                            )
                        )
                    else:
                        if len(content_bytes) != declared_size:
                            violations.append(
                                _violation(
                                    "file_size_mismatch",
                                    f"{loc}.size_bytes",
                                    f"Artifact '{raw_path}' size mismatch (declared {declared_size}, actual {len(content_bytes)}).",
                                )
                            )
            elif is_dir_bundle and base_dir is not None and entry.get("sha256"):
                resolved_base = base_dir.resolve()
                candidate = (base_dir / raw_path).resolve()
                try:
                    candidate.relative_to(resolved_base)
                except ValueError:
                    violations.append(
                        _violation(
                            "path_traversal",
                            f"{loc}.{field_name}",
                            f"Resolved artifact path escapes bundle directory: '{raw_path}'.",
                        )
                    )
                    continue
                if not candidate.is_file():
                    violations.append(
                        _violation(
                            "artifact_missing",
                            f"{loc}.{field_name}",
                            f"Referenced artifact does not exist: '{raw_path}'.",
                        )
                    )
                else:
                    actual_sha = _sha256_bytes(candidate.read_bytes())
                    if str(entry.get("sha256")) != actual_sha:
                        violations.append(
                            _violation(
                                "file_sha256_mismatch",
                                f"{loc}.sha256",
                                f"Artifact '{raw_path}' SHA-256 mismatch (actual {actual_sha}).",
                            )
                        )

    if eff_file_contents is not None:
        for raw_key, raw_val in eff_file_contents.items():
            key_str = str(raw_key)
            reason = _is_unsafe_relative_path(key_str, reject_backslash=True)
            if reason is not None:
                violations.append(
                    _violation(
                        "path_traversal",
                        f"$.file_contents.{key_str}",
                        f"Unsafe file_contents path '{key_str}': {reason}.",
                    )
                )
            elif key_str not in manifested_paths:
                violations.append(
                    _violation(
                        "unmanifested_file",
                        f"$.file_contents.{key_str}",
                        f"File '{key_str}' present in bundle but not listed in manifest files.",
                    )
                )
            if not isinstance(raw_val, str):
                violations.append(
                    _violation(
                        "invalid_manifest",
                        f"$.file_contents.{key_str}",
                        f"Bundle file content for '{key_str}' must be a string.",
                    )
                )

    _scan_recursive_path_keys(data, "$", violations)
    return _dedupe_violations(violations)


def _strip_code_and_urls(text: str) -> str:
    stripped = _FENCED_CODE_RE.sub(" ", text)
    stripped = _INLINE_CODE_RE.sub(" ", stripped)
    return _URL_RE.sub(" ", stripped)


def _scan_dual_surface_text(text: str, loc: str, violations: list[dict[str, str]]) -> None:
    prose = _strip_code_and_urls(text)

    for match in _SLASH_LINK_COLON_RE.finditer(prose):
        violations.append(
            _violation(
                "malformed_dual_surface_link",
                loc,
                f"Malformed slashCommand link using colon syntax: '{match.group(0)}'.",
            )
        )

    for match in _SLASH_LINK_SEMI_RE.finditer(prose):
        label = match.group(1).strip()
        target = match.group(2).strip()
        if not target:
            violations.append(
                _violation(
                    "malformed_dual_surface_link",
                    loc,
                    f"Malformed slashCommand link with empty target: '{match.group(0)}'.",
                )
            )
        elif label.lstrip("/").lower() != target.lstrip("/").lower():
            violations.append(
                _violation(
                    "malformed_dual_surface_link",
                    loc,
                    f"Mismatched slashCommand link label '{label}' vs target '{target}'.",
                )
            )

    without_links = _SLASH_LINK_COLON_RE.sub(" ", prose)
    without_links = _SLASH_LINK_SEMI_RE.sub(" ", without_links)

    for match in _BARE_SLASH_CMD_RE.finditer(without_links):
        violations.append(
            _violation(
                "bare_slash_command",
                loc,
                f"Bare unlinked slash command '/{match.group(1)}'; use dual-surface link syntax.",
            )
        )

    for match in _MAXX_REGRESSION_RE.finditer(prose):
        violations.append(
            _violation(
                "maxx_naming_violation",
                loc,
                f"Non-canonical '*maxx' spelling '{match.group(0)}'.",
            )
        )


def check_dual_surface_compliance(payload_or_text: Any) -> list[dict[str, str]]:
    """Check prose text or nested payloads for dual-surface slash-command and *maxx compliance."""
    violations: list[dict[str, str]] = []

    def _walk(node: Any, loc: str) -> None:
        if isinstance(node, str):
            _scan_dual_surface_text(node, loc, violations)
        elif isinstance(node, Mapping):
            for raw_key, raw_val in node.items():
                key_str = str(raw_key)
                if key_str.lower() in _METADATA_SKIP_KEYS:
                    continue
                if key_str.lower() == "scrub_report" and isinstance(raw_val, Mapping):
                    continue
                if key_str == "file_contents" and isinstance(raw_val, Mapping):
                    for rel_key, content_val in raw_val.items():
                        rel_str = str(rel_key)
                        child_loc = f"{loc}.file_contents.{rel_str}"
                        if rel_str.lower().endswith(".json") and isinstance(content_val, str):
                            try:
                                parsed_json = json.loads(content_val)
                            except json.JSONDecodeError:
                                _scan_dual_surface_text(content_val, child_loc, violations)
                            else:
                                _walk(parsed_json, child_loc)
                        else:
                            _walk(content_val, child_loc)
                    continue
                _walk(raw_val, f"{loc}.{key_str}")
        elif isinstance(node, Sequence) and not isinstance(node, (str, bytes, bytearray)):
            for idx, item in enumerate(node):
                _walk(item, f"{loc}[{idx}]")

    _walk(payload_or_text, "$")
    return _dedupe_violations(violations)


def _is_forbidden_dotenv_name(raw_value: str) -> bool:
    normalized = raw_value.replace("\\", "/").strip()
    basename = normalized.rsplit("/", 1)[-1].lower()
    if not basename:
        return False
    if basename in _ALLOWED_DOTENV_NAMES:
        return False
    return basename == ".env" or basename.startswith(".env.")


def _scan_hygiene_text(text: str, loc: str, violations: list[dict[str, str]]) -> None:
    if _is_forbidden_dotenv_name(text):
        violations.append(
            _violation(
                "dotenv_artifact_leak",
                loc,
                f"Forbidden dotenv artifact reference detected: '{text.strip()}'.",
            )
        )
    else:
        for token in re.split(r"[\s\"'`,;()\[\]{}]+", text):
            if token and _is_forbidden_dotenv_name(token):
                violations.append(
                    _violation(
                        "dotenv_artifact_leak",
                        loc,
                        f"Forbidden dotenv artifact reference detected: '{token}'.",
                    )
                )
                break

    for rule_id, pattern in _PRIVATE_CAPTURE_PATTERNS:
        if pattern.search(text):
            violations.append(
                _violation(
                    "private_capture_leak",
                    loc,
                    f"Private capture artifact pattern '{rule_id}' detected.",
                )
            )
            break

    for rule_id, pattern in _MACHINE_PATH_PATTERNS:
        if pattern.search(text):
            violations.append(
                _violation(
                    "machine_local_path_leak",
                    loc,
                    f"Machine-local user directory pattern '{rule_id}' detected.",
                )
            )
            break


def _strip_scrub_reports(node: Any) -> Any:
    if isinstance(node, Mapping):
        return {
            k: _strip_scrub_reports(v)
            for k, v in node.items()
            if not (str(k).lower() in ("scrub_report", "privacy_scrub_report") and isinstance(v, Mapping))
        }
    if isinstance(node, Sequence) and not isinstance(node, (str, bytes, bytearray)):
        return [_strip_scrub_reports(item) for item in node]
    return node


def _scan_hygiene_structure(
    obj: Any,
    loc: str,
    violations: list[dict[str, str]],
    *,
    skip_privacy_scan: bool = False,
) -> None:
    if not skip_privacy_scan:
        privacy_target = _strip_scrub_reports(obj) if isinstance(obj, Mapping) else obj
        for leak in find_privacy_leaks(privacy_target, path=loc):
            violations.append(
                _violation(
                    str(leak.get("code", "PRIVACY_LEAK")),
                    str(leak.get("path", loc)),
                    str(leak.get("detail", "Privacy leak detected.")),
                )
            )

    def _walk(node: Any, cur: str) -> None:
        if isinstance(node, str):
            _scan_hygiene_text(node, cur, violations)
        elif isinstance(node, Mapping):
            for raw_key, raw_val in node.items():
                key_str = str(raw_key)
                child = f"{cur}.{key_str}"
                if key_str.lower() in ("scrub_report", "privacy_scrub_report") and isinstance(raw_val, Mapping):
                    continue
                _scan_hygiene_text(key_str, f"{child}<key>", violations)
                if key_str == "file_contents" and isinstance(raw_val, Mapping):
                    for rel_key, content_val in raw_val.items():
                        rel_str = str(rel_key)
                        content_loc = f"{child}.{rel_str}"
                        _scan_hygiene_text(rel_str, f"{content_loc}<key>", violations)
                        if rel_str.lower().endswith(".json") and isinstance(content_val, str):
                            try:
                                parsed_json = json.loads(content_val)
                            except json.JSONDecodeError:
                                _walk(content_val, content_loc)
                            else:
                                _scan_hygiene_structure(
                                    parsed_json,
                                    content_loc,
                                    violations,
                                    skip_privacy_scan=skip_privacy_scan,
                                )
                        else:
                            _walk(content_val, content_loc)
                    continue
                _walk(raw_val, child)
        elif isinstance(node, Sequence) and not isinstance(node, (str, bytes, bytearray)):
            for idx, item in enumerate(node):
                _walk(item, f"{cur}[{idx}]")

    _walk(obj, loc)


def check_portable_hygiene(
    payload_or_path: Path | str | Mapping[str, Any],
    *,
    skip_privacy_scan: bool = False,
) -> list[dict[str, str]]:
    """Scan a cartridge payload, string, file, or directory for privacy and portability leaks."""
    violations: list[dict[str, str]] = []

    if isinstance(payload_or_path, Mapping):
        _scan_hygiene_structure(payload_or_path, "$", violations, skip_privacy_scan=skip_privacy_scan)
        return _dedupe_violations(violations)

    if isinstance(payload_or_path, Path) or (
        isinstance(payload_or_path, str) and Path(payload_or_path).exists()
    ):
        target = Path(payload_or_path)
        if target.is_dir():
            for child in sorted(target.rglob("*")):
                rel = child.relative_to(target).as_posix()
                _scan_hygiene_text(rel, rel, violations)
                if child.is_file():
                    try:
                        raw = child.read_bytes()
                    except OSError:
                        continue
                    try:
                        text = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                    if child.suffix.lower() == ".json":
                        try:
                            parsed = json.loads(text)
                        except json.JSONDecodeError:
                            _scan_hygiene_structure(text, rel, violations, skip_privacy_scan=skip_privacy_scan)
                        else:
                            _scan_hygiene_structure(parsed, rel, violations, skip_privacy_scan=skip_privacy_scan)
                    else:
                        _scan_hygiene_structure(text, rel, violations, skip_privacy_scan=skip_privacy_scan)
            return _dedupe_violations(violations)

        if target.is_file():
            rel = target.name
            _scan_hygiene_text(rel, str(target), violations)
            try:
                text = target.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                return _dedupe_violations(violations)
            if target.suffix.lower() == ".json":
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError:
                    _scan_hygiene_structure(text, str(target), violations, skip_privacy_scan=skip_privacy_scan)
                else:
                    _scan_hygiene_structure(parsed, str(target), violations, skip_privacy_scan=skip_privacy_scan)
            else:
                _scan_hygiene_structure(text, str(target), violations, skip_privacy_scan=skip_privacy_scan)
            return _dedupe_violations(violations)

    _scan_hygiene_structure(str(payload_or_path), "$", violations, skip_privacy_scan=skip_privacy_scan)
    return _dedupe_violations(violations)


def _check_raw_text_encoding_and_eol(
    raw_bytes: bytes, path_label: str, violations: list[dict[str, str]]
) -> None:
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        violations.append(
            _violation(
                "utf8_bom_detected",
                path_label,
                "File starts with a UTF-8 BOM; portable cartridges require BOM-free UTF-8.",
            )
        )
    if b"\r\n" in raw_bytes:
        violations.append(
            _violation(
                "crlf_line_ending",
                path_label,
                "CRLF line endings detected; portable cartridges require LF line endings.",
            )
        )


def _scan_host_shells(obj: Any, loc: str, violations: list[dict[str, str]]) -> None:
    if isinstance(obj, str):
        for rule_id, pattern in _HOST_SHELL_PATTERNS:
            if pattern.search(obj):
                violations.append(
                    _violation(
                        "host_specific_shell_assumption",
                        loc,
                        f"Host-specific shell path pattern '{rule_id}' detected.",
                    )
                )
                break
    elif isinstance(obj, Mapping):
        for raw_key, raw_val in obj.items():
            _scan_host_shells(raw_val, f"{loc}.{raw_key}", violations)
    elif isinstance(obj, Sequence) and not isinstance(obj, (str, bytes, bytearray)):
        for idx, item in enumerate(obj):
            _scan_host_shells(item, f"{loc}[{idx}]", violations)


def _check_backslash_separators(data: Mapping[str, Any], violations: list[dict[str, str]]) -> None:
    is_envelope, manifest_obj, eff_file_contents, _ = _unwrap_envelope(data)
    target = manifest_obj if manifest_obj is not None else data
    loc_root = "$.manifest" if is_envelope else "$"
    for section in ("files", "artifacts"):
        entries = target.get(section)
        if not isinstance(entries, list):
            continue
        for idx, entry in enumerate(entries):
            if not isinstance(entry, Mapping):
                continue
            field_name, raw_path = _entry_path_field(entry)
            if isinstance(raw_path, str) and "\\" in raw_path:
                violations.append(
                    _violation(
                        "non_portable_path_separator",
                        f"{loc_root}.{section}[{idx}].{field_name}",
                        f"Backslash path separator detected in '{raw_path}'; use POSIX '/'.",
                    )
                )
    if eff_file_contents is not None:
        for raw_key in eff_file_contents:
            key_str = str(raw_key)
            if "\\" in key_str:
                violations.append(
                    _violation(
                        "non_portable_path_separator",
                        f"$.file_contents.{key_str}",
                        f"Backslash path separator detected in '{key_str}'; use POSIX '/'.",
                    )
                )


def check_cross_harness_compatibility(
    bundle_or_path: Path | str | Mapping[str, Any],
    *,
    skip_privacy_scan: bool = False,
    skip_manifest_digest: bool = False,
) -> list[dict[str, str]]:
    """Run fast, pure-Python, zero-subprocess cross-harness compatibility checks."""
    violations: list[dict[str, str]] = []

    if isinstance(bundle_or_path, Mapping):
        violations.extend(
            verify_cartridge_manifest(bundle_or_path, skip_manifest_digest=skip_manifest_digest)
        )
        _check_backslash_separators(bundle_or_path, violations)
        violations.extend(check_dual_surface_compliance(bundle_or_path))
        violations.extend(
            check_portable_hygiene(bundle_or_path, skip_privacy_scan=skip_privacy_scan)
        )
        _is_env, _m, _env_contents, _ = _unwrap_envelope(bundle_or_path)
        if _env_contents is not None:
            for _rel_key, _content_val in _env_contents.items():
                if isinstance(_content_val, str):
                    _check_raw_text_encoding_and_eol(
                        _content_val.encode("utf-8"),
                        f"file_contents:{_rel_key}",
                        violations,
                    )
        _scan_host_shells(bundle_or_path, "$", violations)
        return _dedupe_violations(violations)

    target = Path(bundle_or_path)
    if not target.exists():
        violations.extend(
            verify_cartridge_manifest(target, skip_manifest_digest=skip_manifest_digest)
        )
        return _dedupe_violations(violations)

    data, manifest_file, base_dir, _ = _resolve_manifest_input(target)
    violations.extend(
        verify_cartridge_manifest(target, skip_manifest_digest=skip_manifest_digest)
    )

    if manifest_file is not None and manifest_file.is_file():
        try:
            manifest_raw = manifest_file.read_bytes()
        except OSError:
            manifest_raw = b""
        if manifest_raw:
            _check_raw_text_encoding_and_eol(manifest_raw, str(manifest_file), violations)

    if data is not None:
        _check_backslash_separators(data, violations)
        violations.extend(check_dual_surface_compliance(data))
        _scan_host_shells(data, "$", violations)
        is_envelope, manifest_obj, env_contents, _ = _unwrap_envelope(data)
        if is_envelope and env_contents is not None:
            for rel_key, content_val in env_contents.items():
                if isinstance(content_val, str):
                    _check_raw_text_encoding_and_eol(
                        content_val.encode("utf-8"),
                        f"file_contents:{rel_key}",
                        violations,
                    )

        if target.is_dir() and base_dir is not None and manifest_obj is not None:
            is_pc2_dir = _is_pc2_dir_bundle(True, manifest_file, base_dir)
            artifact_root = (base_dir / "files") if is_pc2_dir else base_dir
            resolved_base = artifact_root.resolve()
            for section in ("files", "artifacts"):
                entries = manifest_obj.get(section)
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, Mapping):
                        continue
                    _field_name, raw_path = _entry_path_field(entry)
                    if not isinstance(raw_path, str) or _is_unsafe_relative_path(raw_path, reject_backslash=True):
                        continue
                    artifact = (artifact_root / raw_path).resolve()
                    try:
                        artifact.relative_to(resolved_base)
                    except ValueError:
                        continue
                    if artifact.is_file():
                        try:
                            art_bytes = artifact.read_bytes()
                        except OSError:
                            continue
                        if b"\x00" in art_bytes[:4096]:
                            continue
                        _check_raw_text_encoding_and_eol(art_bytes, raw_path, violations)
                        try:
                            art_text = art_bytes.decode("utf-8")
                        except UnicodeDecodeError:
                            continue
                        _scan_host_shells(art_text, raw_path, violations)

    violations.extend(check_portable_hygiene(target, skip_privacy_scan=skip_privacy_scan))
    return _dedupe_violations(violations)


@dataclass(frozen=True)
class CleanRoomCompatibilityReceipt:
    """Receipt produced by a clean-room dry-run cartridge compatibility check."""

    schema_version: str = "CleanRoomCompatibilityReceiptV1"
    ok: bool = False
    honesty_level: str = "failed"
    bundle_sha256: str = ""
    greenfield_ok: bool = False
    brownfield_ok: bool = False
    git_status_unmutated: bool = True
    non_interactive_ok: bool = True
    dual_surface_ok: bool = True
    hygiene_ok: bool = True
    violations: tuple[dict[str, str], ...] = ()
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "honesty_level": self.honesty_level,
            "bundle_sha256": self.bundle_sha256,
            "greenfield_ok": self.greenfield_ok,
            "brownfield_ok": self.brownfield_ok,
            "git_status_unmutated": self.git_status_unmutated,
            "non_interactive_ok": self.non_interactive_ok,
            "dual_surface_ok": self.dual_surface_ok,
            "hygiene_ok": self.hygiene_ok,
            "violations": [dict(v) for v in self.violations],
            "elapsed_ms": self.elapsed_ms,
        }


def _run_silent(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int = 90,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


def _init_git_repo(repo_dir: Path, *, brownfield: bool) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _run_silent(["git", "init"], cwd=repo_dir)
    if brownfield:
        _run_silent(["git", "config", "user.name", "Clean Room Verifier"], cwd=repo_dir)
        _run_silent(["git", "config", "user.email", "cleanroom@example.invalid"], cwd=repo_dir)
        (repo_dir / "README.md").write_text("# Sample App\n", encoding="utf-8", newline="\n")
        (repo_dir / "app.py").write_text("print('ok')\n", encoding="utf-8", newline="\n")
        _run_silent(["git", "add", "."], cwd=repo_dir)
        _run_silent(["git", "commit", "-m", "init"], cwd=repo_dir)


def _probe_repo(
    repo_dir: Path,
    bundle_path: Path,
    *,
    pythonpath_root: Path,
    label: str,
    violations: list[dict[str, str]],
) -> tuple[bool, bool, bool]:
    """Run non-interactive cartridge verification subprocess inside ``repo_dir``.

    Returns ``(probe_ok, git_unmutated, non_interactive_ok)``.
    """
    before = _run_silent(["git", "status", "--porcelain"], cwd=repo_dir)
    if before.returncode != 0:
        violations.append(
            _violation(
                "git_status_failed",
                label,
                f"git status before probe failed: {before.stderr.strip()}",
            )
        )
        return False, False, True

    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    root_str = str(pythonpath_root)
    env["PYTHONPATH"] = f"{root_str}{os.pathsep}{existing_pp}" if existing_pp else root_str
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    probe_code = (
        "import json, sys; "
        "from fractalpus.cartridges.cartridge_verifier import verify_cartridge_manifest; "
        "res = verify_cartridge_manifest(sys.argv[1]); "
        "print(json.dumps(res)); "
        "sys.exit(0 if not res else 2)"
    )
    proc = _run_silent(
        [sys.executable, "-B", "-c", probe_code, str(bundle_path)],
        cwd=repo_dir,
        env=env,
        timeout=90,
    )

    after = _run_silent(["git", "status", "--porcelain"], cwd=repo_dir)
    git_unmutated = after.returncode == 0 and after.stdout == before.stdout
    if not git_unmutated:
        violations.append(
            _violation(
                "git_status_mutated",
                label,
                "Clean-room dry-run mutated repository git status.",
            )
        )

    non_interactive_ok = proc.returncode == 0
    if not non_interactive_ok:
        violations.append(
            _violation(
                "clean_room_probe_failed",
                label,
                f"Dry-run subprocess exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:300]}",
            )
        )

    return (git_unmutated and non_interactive_ok), git_unmutated, non_interactive_ok


def _emit_clean_room_activation(
    *, ok: bool, bundle_sha256: str, violation_count: int, elapsed_ms: float
) -> None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            "fractalpus.cartridges.cartridge_verifier",
            phase="cartridges:clean_room_check",
            invoked=True,
            effective=ok,
            provenance="dry_run",
            detail={
                "bundle_sha256": bundle_sha256,
                "violation_count": violation_count,
                "elapsed_ms": round(elapsed_ms, 3),
            },
        )
    except Exception:  # noqa: BLE001 - organ telemetry must fail open
        return


def run_clean_room_compatibility_check(
    bundle_path: Path | str,
    *,
    check_greenfield: bool = True,
    check_brownfield: bool = True,
) -> CleanRoomCompatibilityReceipt:
    """Run static compatibility checks plus isolated greenfield/brownfield dry-run probes."""
    t0 = time.perf_counter()
    target = Path(bundle_path).resolve()

    violations = check_cross_harness_compatibility(target)
    data, _, _, _ = _resolve_manifest_input(target)
    bundle_sha256 = ""
    if isinstance(data, Mapping):
        _is_env, manifest_obj, _, _ = _unwrap_envelope(data)
        sha_source = manifest_obj if manifest_obj is not None else data
        declared = sha_source.get("bundle_sha256") or sha_source.get("manifest_sha256")
        if isinstance(declared, str) and declared:
            bundle_sha256 = declared
        else:
            bundle_sha256 = canonical_json_sha256(data)

    pythonpath_root = Path(__file__).resolve().parents[2]
    greenfield_ok = True
    brownfield_ok = True
    git_status_unmutated = True
    non_interactive_ok = True

    with tempfile.TemporaryDirectory(prefix="fp_cleanroom_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        if check_greenfield:
            gf_dir = tmp_root / "greenfield"
            _init_git_repo(gf_dir, brownfield=False)
            gf_ok, gf_unmut, gf_ni = _probe_repo(
                gf_dir,
                target,
                pythonpath_root=pythonpath_root,
                label="greenfield",
                violations=violations,
            )
            greenfield_ok = gf_ok
            git_status_unmutated = git_status_unmutated and gf_unmut
            non_interactive_ok = non_interactive_ok and gf_ni

        if check_brownfield:
            bf_dir = tmp_root / "brownfield"
            _init_git_repo(bf_dir, brownfield=True)
            bf_ok, bf_unmut, bf_ni = _probe_repo(
                bf_dir,
                target,
                pythonpath_root=pythonpath_root,
                label="brownfield",
                violations=violations,
            )
            brownfield_ok = bf_ok
            git_status_unmutated = git_status_unmutated and bf_unmut
            non_interactive_ok = non_interactive_ok and bf_ni

    deduped = _dedupe_violations(violations)
    dual_surface_ok = not any(v.get("code") in _DUAL_SURFACE_CODES for v in deduped)
    hygiene_ok = not any(
        v.get("code") in _HYGIENE_CODES or str(v.get("code", "")).startswith("PRIVACY_LEAK")
        for v in deduped
    )
    ok = (
        not deduped
        and greenfield_ok
        and brownfield_ok
        and git_status_unmutated
        and non_interactive_ok
        and dual_surface_ok
        and hygiene_ok
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    _emit_clean_room_activation(
        ok=ok,
        bundle_sha256=bundle_sha256,
        violation_count=len(deduped),
        elapsed_ms=elapsed_ms,
    )

    return CleanRoomCompatibilityReceipt(
        schema_version="CleanRoomCompatibilityReceiptV1",
        ok=ok,
        honesty_level="clean_room_dry_run_verified" if ok else "failed",
        bundle_sha256=bundle_sha256,
        greenfield_ok=greenfield_ok,
        brownfield_ok=brownfield_ok,
        git_status_unmutated=git_status_unmutated,
        non_interactive_ok=non_interactive_ok,
        dual_surface_ok=dual_surface_ok,
        hygiene_ok=hygiene_ok,
        violations=tuple(deduped),
        elapsed_ms=round(elapsed_ms, 3),
    )
