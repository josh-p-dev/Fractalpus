"""Standalone zero-leak public hygiene scanner, version/schema parity, and doc-sync gate.

Pure Python 3.10+ standard library, zero external dependencies, cross-OS.

CLI usage:
    python -B scripts/check_public_hygiene.py [--repo PATH] [--json] [--only-violations] [--summary] [--strict-docs]

Exit codes:
    0  All hygiene, version/schema parity, and doc-sync checks passed.
    1  One or more hygiene violations, parity mismatches, or doc-sync errors detected.
    2  Invalid CLI arguments or repository path error.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path = [str(_REPO_ROOT), *sys.path]

try:
    from scripts import _quality_gate_cli
except ImportError:
    import _quality_gate_cli  # type: ignore[no-redef]

def windows_silent_subprocess_kwargs() -> dict[str, Any]:
    """Return pure-stdlib subprocess kwargs that prevent console popups on Windows."""
    if sys.platform != "win32":
        return {}
    kwargs: dict[str, Any] = {
        "creationflags": int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)),
    }
    if hasattr(subprocess, "STARTUPINFO"):
        si = subprocess.STARTUPINFO()
        si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
        si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
        kwargs["startupinfo"] = si
    return kwargs


def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    try:
        import _sibling_loader as _sl  # type: ignore[import-not-found]
        return _sl
    except ImportError:
        existing = sys.modules.get("_sibling_loader")
        if existing is not None:
            return existing
        import importlib.util as _importlib_util

        loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        spec = _importlib_util.spec_from_file_location("_sibling_loader", str(loader_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load _sibling_loader from {loader_path}")
        module = _importlib_util.module_from_spec(spec)
        sys.modules["_sibling_loader"] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop("_sibling_loader", None)
            raise
        return module


try:
    from scripts.summary_emitter import emit_summary as _emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary as _emit_summary
    except ImportError:
        _se_mod = _load_sibling_loader().load_sibling_module(
            "summary_emitter",
            base_dir=Path(__file__).resolve().parent,
        )
        _emit_summary = _se_mod.emit_summary

try:
    import tomllib as _tomllib  # Python 3.11+
except ModuleNotFoundError:  # Python 3.10 fallback
    _tomllib = None

# Known binary file extensions skipped before UTF-8 decoding.
_BINARY_EXTENSIONS: frozenset[str] = frozenset({
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".webp",
    ".bmp",
    ".tiff",
    ".pdf",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".eot",
    ".zip",
    ".whl",
    ".tar",
    ".gz",
    ".tgz",
    ".bz2",
    ".xz",
    ".7z",
    ".pyc",
    ".pyo",
    ".pyd",
    ".so",
    ".dll",
    ".dylib",
    ".exe",
    ".bin",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".mp3",
    ".mp4",
    ".mov",
    ".mkv",
    ".avi",
    ".webm",
    ".wav",
})

# In the fallback, only protected artifacts are included below these directories.
_FALLBACK_EXCLUDE_DIRS: frozenset[str] = frozenset({
    "__pycache__",
    ".pytest_cache",
    "dist",
    "build",
    ".venv",
    "node_modules",
})

# Generic doc placeholder usernames allowed in example paths.
_PLACEHOLDER_USERS: frozenset[str] = frozenset({
    "user",
    "username",
    "name",
    "you",
    "your-user",
    "your_user",
    "yourname",
    "runner",
    "runneradmin",
})

# Strict SemVer 2.0.0 pattern.
_SEMVER_RE = re.compile(
    r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:-(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)

# Hygiene patterns: constructed without embedding literal secret headers or sample leaks.
_WINDOWS_USER_PATH_RE = re.compile(
    r"[A-Za-z]:(?:\\{1,2}|/)Users(?:\\{1,2}|/)([A-Za-z0-9._<>-]+)",
    re.IGNORECASE,
)
_MACOS_USER_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])/Users/([A-Za-z0-9._<>-]+)",
)
_LINUX_HOME_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])/home/([A-Za-z0-9._<>-]+)",
)
_RFC1918_IP_RE = re.compile(
    r"(?<![0-9.])("
    r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r")(?![0-9.])"
)
_PRIVATE_KEY_HEADER_RE = re.compile(
    "-----" + "BEGIN " + r"(?:(?:RSA|EC|DSA|OPENSSH|ENCRYPTED|PGP) )?" + "PRIVATE " + "KEY" + "-----"
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "openai_api_key",
        re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
        "Possible OpenAI-style API key detected.",
    ),
    (
        "github_pat",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
        "Possible GitHub personal/OAuth token detected.",
    ),
    (
        "github_fine_grained_pat",
        re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"),
        "Possible GitHub fine-grained PAT detected.",
    ),
    (
        "gitlab_pat",
        re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"),
        "Possible GitLab personal access token detected.",
    ),
    (
        "google_api_key",
        re.compile(r"\bAIzaSy[A-Za-z0-9_-]{30,}\b"),
        "Possible Google API key detected.",
    ),
    (
        "huggingface_token",
        re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
        "Possible HuggingFace token detected.",
    ),
    (
        "aws_access_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "Possible AWS access key ID detected.",
    ),
    (
        "slack_token",
        re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
        "Possible Slack token detected.",
    ),
    (
        "private_key_header",
        _PRIVATE_KEY_HEADER_RE,
        "PEM private key header detected.",
    ),
)

_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("windows_user_path", _WINDOWS_USER_PATH_RE, "Machine-local Windows user path detected."),
    ("macos_user_path", _MACOS_USER_PATH_RE, "Machine-local macOS user path detected."),
    ("linux_home_path", _LINUX_HOME_PATH_RE, "Machine-local Linux home path detected."),
)

# Combined single-pass prefilter across all hygiene regexes so clean files skip
# per-line splitting and 13 separate regex scans with zero false negatives.
_COMBINED_HYGIENE_RE = re.compile(
    "|".join(
        f"(?:{pattern.pattern})"
        for _, pattern, _ in (*_PATH_PATTERNS, *_SECRET_PATTERNS)
    )
    + f"|(?:{_RFC1918_IP_RE.pattern})",
    re.IGNORECASE,
)


def _load_hygiene_native_bridge() -> Any | None:
    """Import fractalpus.native_cutover.hygiene_native_bridge when available."""
    try:
        from fractalpus.native_cutover import hygiene_native_bridge as _bridge
        return _bridge
    except ImportError:
        return None


def _is_placeholder_user(username: str) -> bool:
    """Return True only for unmistakable generic documentation placeholders."""
    if username.startswith("<") and username.endswith(">") and len(username) > 2:
        return True
    stripped = username.strip("<>").lower()
    return stripped in _PLACEHOLDER_USERS


def _is_valid_ipv4_octets(ip_text: str) -> bool:
    parts = ip_text.split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        try:
            octet = int(part)
        except ValueError:
            return False
        if not (0 <= octet <= 255):
            return False
    return True


def _redact_secret(value: str) -> str:
    """Redact credential-like matches so CI logs never echo secret material."""
    if len(value) <= 10:
        return "<redacted>"
    return f"{value[:6]}...{value[-4:]}"


def _load_private_denylist() -> list[re.Pattern[str]]:
    """Load optional local denylist patterns from FRACTALPUS_PRIVATE_DENYLIST or ~/.config/fractalpus/private_denylist.txt."""
    env_path = os.environ.get("FRACTALPUS_PRIVATE_DENYLIST", "").strip()
    denylist_path = (
        Path(env_path).expanduser()
        if env_path
        else Path.home() / ".config" / "fractalpus" / "private_denylist.txt"
    )
    if not denylist_path.is_file():
        return []
    patterns: list[re.Pattern[str]] = []
    for raw_line in denylist_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("re:"):
            expr = line[3:]
            if expr:
                patterns.append(re.compile(expr))
        else:
            patterns.append(re.compile(re.escape(line)))
    return patterns


def _scan_text_for_denylist(
    rel_path: str,
    text: str,
    patterns: list[re.Pattern[str]],
) -> list[dict[str, Any]]:
    """Scan decoded text line-by-line against optional local private denylist patterns."""
    if not patterns:
        return []
    findings: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for pattern in patterns:
            for match in pattern.finditer(line):
                findings.append({
                    "kind": "hygiene",
                    "rule": "private_denylist",
                    "path": rel_path,
                    "line": line_no,
                    "column": match.start() + 1,
                    "match": _redact_secret(match.group(0)),
                    "message": "Private denylist term detected.",
                })
    return findings


def _scan_filename_for_denylist(
    rel_path: str,
    patterns: list[re.Pattern[str]],
) -> list[dict[str, Any]]:
    """Scan a repo-relative path against optional local private denylist patterns."""
    if not patterns:
        return []
    findings: list[dict[str, Any]] = []
    for pattern in patterns:
        for match in pattern.finditer(rel_path):
            findings.append({
                "kind": "hygiene",
                "rule": "private_denylist",
                "path": rel_path,
                "line": None,
                "column": None,
                "match": _redact_secret(match.group(0)),
                "message": "Private denylist term detected in filename.",
            })
    return findings


def _scan_staged_diff_for_denylist(
    repo_root: Path,
    patterns: list[re.Pattern[str]],
) -> list[dict[str, Any]]:
    """Scan `git diff --cached` output against optional local private denylist patterns."""
    if not patterns or not (repo_root / ".git").exists():
        return []
    proc = subprocess.run(
        ["git", "diff", "--cached", "--no-color", "-U0"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0 or not proc.stdout:
        return []
    return _scan_text_for_denylist("<staged-diff>", proc.stdout, patterns)


def _is_known_binary_path(rel_path: str) -> bool:
    lower = rel_path.lower()
    if lower.endswith(".tar.gz"):
        return True
    return Path(lower).suffix in _BINARY_EXTENSIONS


def scan_file_text(rel_path: str, text: str) -> list[dict[str, Any]]:
    """Scan decoded UTF-8 file text line-by-line for public hygiene leaks."""
    if not text or _COMBINED_HYGIENE_RE.search(text) is None:
        return []
    findings: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        # 1. Machine-local personal user paths
        for rule, pattern, message in _PATH_PATTERNS:
            for match in pattern.finditer(line):
                user_part = match.group(1)
                if _is_placeholder_user(user_part.rstrip(".,;:!?)")):
                    continue
                findings.append({
                    "kind": "hygiene",
                    "rule": rule,
                    "path": rel_path,
                    "line": line_no,
                    "column": match.start() + 1,
                    "match": match.group(0).rstrip(".,;:!?)"),
                    "message": message,
                })

        # 2. Credentials, tokens, and PEM private key headers
        for rule, pattern, message in _SECRET_PATTERNS:
            for match in pattern.finditer(line):
                findings.append({
                    "kind": "hygiene",
                    "rule": rule,
                    "path": rel_path,
                    "line": line_no,
                    "column": match.start() + 1,
                    "match": _redact_secret(match.group(0)),
                    "message": message,
                })

        # 3. RFC1918 private IPv4 addresses (validated 0-255 octets)
        for match in _RFC1918_IP_RE.finditer(line):
            ip_text = match.group(1)
            if not _is_valid_ipv4_octets(ip_text):
                continue
            findings.append({
                "kind": "hygiene",
                "rule": "rfc1918_ip",
                "path": rel_path,
                "line": line_no,
                "column": match.start() + 1,
                "match": ip_text,
                "message": "RFC1918 private IPv4 address detected.",
            })

    if rel_path.replace("\\", "/").startswith("tests/") and findings:
        hint = ' Hint: construct synthetic test fixtures via string concat, e.g. "ghp_" + "...".'
        for finding in findings:
            finding["message"] = f"{finding['message']}{hint}"

    return findings


_EXCLUDED_REPO_DIRS: frozenset[str] = frozenset({
    ".ops",
    "scratch",
    ".tmp",
})


def _is_hard_privacy_rail_path(rel_path: str) -> bool:
    """Return True if path violates the Hard Privacy Rail (.ops/captures/**, *.cul-capture.*, DevToolsActivePort, browser-profile/)."""
    norm = rel_path.replace("\\", "/")
    parts = [p.lower() for p in norm.split("/") if p]
    if not parts:
        return False
    for idx in range(len(parts) - 1):
        if parts[idx] == ".ops" and parts[idx + 1] == "captures":
            return True
    if ".cul-capture." in parts[-1] or ".ghost_hands-capture." in parts[-1]:
        return True
    if any(part == "devtoolsactiveport" for part in parts):
        return True
    if any(part == "browser-profile" or part.startswith("browser-profile-") for part in parts[:-1]):
        return True
    if parts[-1] == "browser-profile":
        return True
    return False


def _is_fractalpus_self_repo(repo_root: Path) -> bool:
    """Return True when repo_root is the Fractalpus self-repo rather than a downstream repo.

    Priority:
    1. Explicit boolean in `.ops/fractalpus.json` (`repo_profile.pre_pr_verify.is_fractalpus_self`,
       `repo_profile.is_fractalpus_self`, or top-level `is_fractalpus_self`).
    2. Presence of Fractalpus self-repo markers (`plugin.json` + `fractalpus.config.schema.json`,
       or `fractalpus/__init__.py` alongside `plugin.json` or `fractalpus.config.schema.json`).
    """
    ops_cfg_path = repo_root / ".ops" / "fractalpus.json"
    if ops_cfg_path.is_file():
        try:
            ops_cfg = json.loads(ops_cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            ops_cfg = None
        if isinstance(ops_cfg, dict):
            rp = ops_cfg.get("repo_profile")
            if isinstance(rp, dict):
                pre_pr = rp.get("pre_pr_verify")
                if isinstance(pre_pr, dict) and isinstance(pre_pr.get("is_fractalpus_self"), bool):
                    return pre_pr["is_fractalpus_self"]
                if isinstance(rp.get("is_fractalpus_self"), bool):
                    return rp["is_fractalpus_self"]
            if isinstance(ops_cfg.get("is_fractalpus_self"), bool):
                return ops_cfg["is_fractalpus_self"]

    has_plugin = (repo_root / "plugin.json").is_file()
    has_schema = (repo_root / "fractalpus.config.schema.json").is_file()
    has_pkg = (repo_root / "fractalpus" / "__init__.py").is_file()
    if has_plugin and has_schema:
        return True
    if has_pkg and (has_plugin or has_schema):
        return True
    return False


def _is_excluded_repo_path(rel_path: str) -> bool:
    """Return True if repo-relative POSIX path is inside an excluded directory."""
    parts = rel_path.split("/")
    return any(part in _EXCLUDED_REPO_DIRS for part in parts[:-1])


def _discover_repo_files(repo_root: Path) -> list[str]:
    """Return sorted repo-relative POSIX paths (tracked + untracked non-ignored) with safe fallback."""
    if (repo_root / ".git").exists():
        try:
            raw = subprocess.check_output(
                [
                    "git",
                    "-C",
                    str(repo_root),
                    "ls-files",
                    "--cached",
                    "--others",
                    "--exclude-standard",
                    "-z",
                ],
                stderr=subprocess.DEVNULL,
                timeout=15,
                **windows_silent_subprocess_kwargs(),
            )
            paths = [
                entry.decode("utf-8", errors="surrogateescape").replace("\\", "/")
                for entry in raw.split(b"\x00")
                if entry
            ]
            return sorted(
                p for p in paths
                if not _is_excluded_repo_path(p) or _is_hard_privacy_rail_path(p)
            )
        except (OSError, subprocess.SubprocessError):
            pass

    excluded_dirs = _FALLBACK_EXCLUDE_DIRS | _EXCLUDED_REPO_DIRS
    discovered: list[str] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        # Any subtree can contain a protected basename. Prune only Git internals,
        # then filter ordinary files before opening or even statting them.
        dirnames[:] = [d for d in dirnames if d.lower() != ".git"]
        base = Path(dirpath)
        rel_base = base.relative_to(repo_root)
        protected_only = any(
            part in excluded_dirs or part.endswith(".egg-info") for part in rel_base.parts
        )
        for name in filenames:
            rel = (rel_base / name).as_posix()
            if protected_only and not _is_hard_privacy_rail_path(rel):
                continue
            if (base / name).is_file():
                discovered.append(rel)
    return sorted(set(discovered))


def _looks_like_decoded_text(text: str) -> bool:
    """Return True if decoded text has no embedded NULs and is mostly printable/whitespace."""
    if "\x00" in text:
        return False
    if not text:
        return True
    printable = sum(1 for ch in text if ch.isprintable() or ch in "\r\n\t")
    return (printable / len(text)) >= 0.85


def _read_text_if_utf8(file_path: Path) -> str | None:
    """Return decoded UTF-8 or UTF-16 text if file appears non-binary, otherwise None."""
    try:
        raw = file_path.read_bytes()
    except OSError:
        return None
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return None
    if raw.startswith(b"\xff\xfe"):
        payload = raw[2:]
        if len(payload) % 2 != 0:
            return None
        try:
            text = payload.decode("utf-16-le")
        except UnicodeDecodeError:
            return None
        return text if _looks_like_decoded_text(text) else None
    if raw.startswith(b"\xfe\xff"):
        payload = raw[2:]
        if len(payload) % 2 != 0:
            return None
        try:
            text = payload.decode("utf-16-be")
        except UnicodeDecodeError:
            return None
        return text if _looks_like_decoded_text(text) else None
    if b"\x00" not in raw:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if len(raw) < 4 or len(raw) % 2 != 0:
        return None
    even_bytes = raw[0::2]
    odd_bytes = raw[1::2]
    half = len(even_bytes)
    even_nul_ratio = even_bytes.count(0) / half
    odd_nul_ratio = odd_bytes.count(0) / half
    if odd_nul_ratio >= 0.70 and even_nul_ratio <= 0.10:
        try:
            text = raw.decode("utf-16-le")
        except UnicodeDecodeError:
            return None
        return text if _looks_like_decoded_text(text) else None
    if even_nul_ratio >= 0.70 and odd_nul_ratio <= 0.10:
        try:
            text = raw.decode("utf-16-be")
        except UnicodeDecodeError:
            return None
        return text if _looks_like_decoded_text(text) else None
    return None


def _parse_pyproject_version_fallback(text: str) -> str | None:
    """Stdlib Python 3.10 fallback to extract [project].version from pyproject.toml."""
    section_re = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
    version_re = re.compile(r'^\s*version\s*=\s*(?:"([^"]+)"|\'([^\']+)\')\s*(?:#.*)?$')
    in_project = False
    for line in text.splitlines():
        sec_match = section_re.match(line)
        if sec_match:
            in_project = sec_match.group(1).strip() == "project"
            continue
        if in_project:
            ver_match = version_re.match(line)
            if ver_match:
                return ver_match.group(1) if ver_match.group(1) is not None else ver_match.group(2)
    return None


def _read_pyproject_version(path: Path) -> tuple[str | None, str | None]:
    """Return (version, error_message) from pyproject.toml."""
    if not path.is_file():
        return None, "Missing pyproject.toml."
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, f"Failed to read pyproject.toml: {exc}"

    if _tomllib is not None:
        try:
            data = _tomllib.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            return None, f"Invalid TOML in pyproject.toml: {exc}"
        project = data.get("project")
        if not isinstance(project, dict):
            return None, "Missing [project] table in pyproject.toml."
        version = project.get("version")
        if not isinstance(version, str) or not version.strip():
            return None, "Missing or invalid [project].version in pyproject.toml."
        return version.strip(), None

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return None, f"Invalid UTF-8 in pyproject.toml: {exc}"
    version = _parse_pyproject_version_fallback(text)
    if not version or not version.strip():
        return None, "Missing or invalid [project].version in pyproject.toml."
    return version.strip(), None


def _read_json_object(path: Path, rel_path: str) -> tuple[dict[str, Any] | None, str | None]:
    """Read and validate that a JSON file exists and parses to a JSON object."""
    if not path.is_file():
        return None, f"Missing {rel_path}."
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"Invalid JSON in {rel_path}: {exc}"
    if not isinstance(data, dict):
        return None, f"{rel_path} must be a JSON object."
    return data, None


def _matches_json_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def _json_equal(a: Any, b: Any) -> bool:
    """Compare JSON values without treating bool as equal to int (True != 1)."""
    if type(a) is not type(b):
        return False
    return bool(a == b)


def _parity_finding(rule: str, rel_path: str, message: str) -> dict[str, Any]:
    return {
        "kind": "parity",
        "rule": rule,
        "path": rel_path,
        "line": None,
        "column": None,
        "match": None,
        "message": message,
    }


def _validate_against_schema(
    value: Any,
    schema: dict[str, Any],
    json_path: str,
    rel_path: str,
    findings: list[dict[str, Any]],
) -> None:
    """Validate a decoded JSON value against a subset of JSON Schema Draft 2020-12."""
    expected_type = schema.get("type")
    if expected_type is not None:
        allowed_types = expected_type if isinstance(expected_type, list) else [expected_type]
        if not any(_matches_json_type(value, t) for t in allowed_types):
            findings.append(_parity_finding(
                "schema_type_mismatch",
                rel_path,
                f"{json_path}: expected type {expected_type}, got {type(value).__name__}.",
            ))
            return

    if "enum" in schema:
        enum_values = schema["enum"]
        if isinstance(enum_values, list) and not any(_json_equal(value, item) for item in enum_values):
            findings.append(_parity_finding(
                "schema_enum_mismatch",
                rel_path,
                f"{json_path}: value {value!r} not in enum {enum_values!r}.",
            ))

    if "minimum" in schema and isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = schema["minimum"]
        if value < minimum:
            findings.append(_parity_finding(
                "schema_minimum_violation",
                rel_path,
                f"{json_path}: value {value!r} is below minimum {minimum!r}.",
            ))

    if isinstance(value, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for key in required:
                if key not in value:
                    findings.append(_parity_finding(
                        "schema_missing_required",
                        rel_path,
                        f"{json_path}: missing required key {key!r}.",
                    ))

        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        additional = schema.get("additionalProperties", True)

        for key, child_val in value.items():
            child_path = f"{json_path}.{key}"
            if key in props:
                if isinstance(props[key], dict):
                    _validate_against_schema(child_val, props[key], child_path, rel_path, findings)
            elif additional is False:
                findings.append(_parity_finding(
                    "schema_additional_property",
                    rel_path,
                    f"{json_path}: unexpected key {key!r} (additionalProperties is false).",
                ))
            elif isinstance(additional, dict):
                _validate_against_schema(child_val, additional, child_path, rel_path, findings)

    if isinstance(value, list):
        items_schema = schema.get("items")
        if isinstance(items_schema, dict):
            for idx, item in enumerate(value):
                _validate_against_schema(item, items_schema, f"{json_path}[{idx}]", rel_path, findings)


def _evaluate_parity(repo_root: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Evaluate version parity and config/preset schema parity; return (summary, findings)."""
    findings: list[dict[str, Any]] = []

    # 1. plugin.json <-> pyproject.toml version parity & SemVer
    plugin_data, plugin_err = _read_json_object(repo_root / "plugin.json", "plugin.json")
    plugin_version: str | None = None
    if plugin_err:
        findings.append(_parity_finding("missing_or_invalid_plugin_json", "plugin.json", plugin_err))
    else:
        assert plugin_data is not None
        raw_pv = plugin_data.get("version")
        if not isinstance(raw_pv, str) or not raw_pv.strip():
            findings.append(_parity_finding(
                "missing_plugin_version",
                "plugin.json",
                "Missing or invalid 'version' string in plugin.json.",
            ))
        else:
            plugin_version = raw_pv.strip()
            if not _SEMVER_RE.match(plugin_version):
                findings.append(_parity_finding(
                    "invalid_semver",
                    "plugin.json",
                    f"plugin.json version {plugin_version!r} is not valid SemVer.",
                ))

    pyproject_version, pyproject_err = _read_pyproject_version(repo_root / "pyproject.toml")
    if pyproject_err:
        findings.append(_parity_finding("missing_or_invalid_pyproject", "pyproject.toml", pyproject_err))
    elif pyproject_version is not None and not _SEMVER_RE.match(pyproject_version):
        findings.append(_parity_finding(
            "invalid_semver",
            "pyproject.toml",
            f"pyproject.toml version {pyproject_version!r} is not valid SemVer.",
        ))

    version_match = bool(
        plugin_version is not None
        and pyproject_version is not None
        and plugin_version == pyproject_version
    )
    if plugin_version is not None and pyproject_version is not None and not version_match:
        findings.append(_parity_finding(
            "version_mismatch",
            "plugin.json",
            f"Version mismatch: plugin.json has {plugin_version!r}, pyproject.toml has {pyproject_version!r}.",
        ))

    # 2. Schema, default config, and presets parity
    schema_data, schema_err = _read_json_object(
        repo_root / "fractalpus.config.schema.json",
        "fractalpus.config.schema.json",
    )
    schema_version: str | None = None
    if schema_err:
        findings.append(_parity_finding(
            "missing_or_invalid_schema",
            "fractalpus.config.schema.json",
            schema_err,
        ))
    else:
        assert schema_data is not None
        props = schema_data.get("properties")
        sv_prop = props.get("schema_version") if isinstance(props, dict) else None
        raw_sv = sv_prop.get("default") if isinstance(sv_prop, dict) else None
        if not isinstance(raw_sv, str) or not raw_sv.strip():
            findings.append(_parity_finding(
                "missing_schema_version",
                "fractalpus.config.schema.json",
                "Missing properties.schema_version.default string in fractalpus.config.schema.json.",
            ))
        else:
            schema_version = raw_sv.strip()

    config_data, config_err = _read_json_object(
        repo_root / "fractalpus.config.json",
        "fractalpus.config.json",
    )
    config_schema_version: str | None = None
    schema_version_match = schema_version is not None
    if config_err:
        schema_version_match = False
        findings.append(_parity_finding(
            "missing_or_invalid_config",
            "fractalpus.config.json",
            config_err,
        ))
    else:
        assert config_data is not None
        raw_csv = config_data.get("schema_version")
        if not isinstance(raw_csv, str) or not raw_csv.strip():
            schema_version_match = False
            findings.append(_parity_finding(
                "missing_config_schema_version",
                "fractalpus.config.json",
                "Missing or invalid 'schema_version' in fractalpus.config.json.",
            ))
        else:
            config_schema_version = raw_csv.strip()
            if schema_version is not None and config_schema_version != schema_version:
                schema_version_match = False
                findings.append(_parity_finding(
                    "schema_version_mismatch",
                    "fractalpus.config.json",
                    f"schema_version mismatch: fractalpus.config.json has {config_schema_version!r}, "
                    f"schema default is {schema_version!r}.",
                ))
        if schema_data is not None:
            _validate_against_schema(config_data, schema_data, "$", "fractalpus.config.json", findings)

    examples_dir = repo_root / "examples"
    preset_paths = sorted(examples_dir.glob("preset-*.json")) if examples_dir.is_dir() else []
    presets_checked: list[str] = []
    if not preset_paths:
        schema_version_match = False
        findings.append(_parity_finding(
            "missing_presets",
            "examples",
            "No examples/preset-*.json files found.",
        ))

    for preset_path in preset_paths:
        rel_preset = f"examples/{preset_path.name}"
        presets_checked.append(rel_preset)
        preset_data, preset_err = _read_json_object(preset_path, rel_preset)
        if preset_err:
            schema_version_match = False
            findings.append(_parity_finding("missing_or_invalid_preset", rel_preset, preset_err))
            continue
        assert preset_data is not None
        raw_psv = preset_data.get("schema_version")
        if not isinstance(raw_psv, str) or not raw_psv.strip():
            schema_version_match = False
            findings.append(_parity_finding(
                "missing_preset_schema_version",
                rel_preset,
                f"Missing or invalid 'schema_version' in {rel_preset}.",
            ))
        elif schema_version is not None and raw_psv.strip() != schema_version:
            schema_version_match = False
            findings.append(_parity_finding(
                "schema_version_mismatch",
                rel_preset,
                f"schema_version mismatch: {rel_preset} has {raw_psv.strip()!r}, "
                f"schema default is {schema_version!r}.",
            ))
        if schema_data is not None:
            _validate_against_schema(preset_data, schema_data, "$", rel_preset, findings)

    parity_summary = {
        "plugin_version": plugin_version,
        "pyproject_version": pyproject_version,
        "schema_version": schema_version,
        "config_schema_version": config_schema_version,
        "presets_checked": presets_checked,
        "version_match": version_match,
        "schema_version_match": schema_version_match,
        "ok": len(findings) == 0,
    }
    return parity_summary, findings


_CORE_DOCS: tuple[str, ...] = ("README.md", "llms.txt", "docs/AGENT-SETUP.md")
_CLI_INDEX_DOCS: frozenset[str] = frozenset({"llms.txt", "docs/AGENT-SETUP.md"})
_CHANGELOG_DOC = "CHANGELOG.md"
_DOC_SYNC_SURFACE_PATHS: tuple[str, ...] = (
    *_CORE_DOCS,
    _CHANGELOG_DOC,
    "scripts/fractalpus_cli.py",
    "pcp/roles",
    "pcp/levels",
    "skills",
)
_ROLE_REGISTRY_SOURCES: tuple[tuple[str, str], ...] = (
    ("scripts/pcp_engine.py", "VALID_ROLES"),
    ("scripts/org_bus.py", "COMPOSABLE_ROLES"),
)
_ROLE_REGISTRY_REL_PATH = "pcp/roles/registry.json"
_SPECIALIZATION_OVERLAYS_REL_PATH = ".ops/specialization/overlays.jsonl"
_OVERLAY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_DEFAULT_ALLOWED_OVERLAY_STATES: frozenset[str] = frozenset({
    "PROPOSED",
    "SHADOW_EVAL",
    "QUALIFIED",
    "ACTIVE",
    "REFINED",
    "MERGED",
    "RETIRED",
})
_LEVEL_REGISTRY_SOURCES: tuple[tuple[str, str], ...] = (
    ("scripts/pcp_engine.py", "VALID_LEVELS"),
)


def _is_strict_doc_parity(strict: bool = False) -> bool:
    """Return True when doc/prose drift findings must fail closed (--strict-docs / --strict / FRACTALPUS_STRICT_DOC_PARITY=1)."""
    return strict or os.environ.get("FRACTALPUS_STRICT_DOC_PARITY") == "1"


def _doc_sync_finding(
    rule: str,
    rel_path: str,
    message: str,
    *,
    severity: str = "error",
) -> dict[str, Any]:
    finding: dict[str, Any] = {
        "kind": "doc_sync",
        "rule": rule,
        "path": rel_path,
        "line": None,
        "column": None,
        "match": None,
        "message": message,
    }
    if severity != "error":
        finding["severity"] = severity
    return finding


def _load_sync_living_docs_module() -> Any:
    """Load sibling ``scripts/sync_living_docs.py`` without mutating ``sys.path``."""
    return _load_sibling_loader().load_sibling_module(
        "sync_living_docs",
        base_dir=Path(__file__).resolve().parent,
    )


def _discover_cli_cell_subcommands_ast(repo_root: Path) -> set[str]:
    """Dynamically scan ``fractalpus/commands/cli_cells/*.py`` for CLI subcommands via AST."""
    commands: set[str] = set()
    cell_dir = repo_root / "fractalpus" / "commands" / "cli_cells"
    if not cell_dir.is_dir():
        return commands
    for cell_file in sorted(cell_dir.glob("*.py")):
        if cell_file.name.startswith("_"):
            continue
        try:
            cell_tree = ast.parse(
                cell_file.read_text(encoding="utf-8"),
                filename=str(cell_file),
            )
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        for top_node in cell_tree.body:
            if isinstance(top_node, ast.FunctionDef) and top_node.name == "register_parser":
                if not top_node.args.args:
                    continue
                sub_param = top_node.args.args[0].arg
                for sub_node in ast.walk(top_node):
                    if (
                        isinstance(sub_node, ast.Call)
                        and isinstance(sub_node.func, ast.Attribute)
                        and sub_node.func.attr == "add_parser"
                        and isinstance(sub_node.func.value, ast.Name)
                        and sub_node.func.value.id == sub_param
                        and sub_node.args
                    ):
                        first_arg = sub_node.args[0]
                        if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                            cmd = first_arg.value
                            if cmd and not cmd.startswith("_"):
                                commands.add(cmd)
        for sub_node in ast.walk(cell_tree):
            if isinstance(sub_node, ast.Call):
                func = sub_node.func
                func_name = (
                    func.id
                    if isinstance(func, ast.Name)
                    else (func.attr if isinstance(func, ast.Attribute) else "")
                )
                if func_name in ("CommandSpec", "register_cli_cell", "register_command"):
                    cmd_val: str | None = None
                    if (
                        sub_node.args
                        and isinstance(sub_node.args[0], ast.Constant)
                        and isinstance(sub_node.args[0].value, str)
                    ):
                        cmd_val = sub_node.args[0].value
                    else:
                        for kw in sub_node.keywords:
                            if (
                                kw.arg == "name"
                                and isinstance(kw.value, ast.Constant)
                                and isinstance(kw.value.value, str)
                            ):
                                cmd_val = kw.value.value
                                break
                    if cmd_val and not cmd_val.startswith("_"):
                        commands.add(cmd_val)
    return commands


def _discover_cli_subcommands(repo_root: Path) -> tuple[list[str], str | None]:
    """Discover top-level CLI subcommands via ``sync_living_docs`` plus ``cli_cells``."""
    cli_path = repo_root / "scripts" / "fractalpus_cli.py"
    if not cli_path.is_file():
        return [], f"Missing {cli_path.name}."
    try:
        sync_mod = _load_sync_living_docs_module()
    except Exception as exc:
        return [], f"Failed to import sync_living_docs: {exc}"
    discover_fn = getattr(sync_mod, "discover_top_level_cli_commands", None)
    if not callable(discover_fn):
        return [], "sync_living_docs.discover_top_level_cli_commands is unavailable."
    try:
        commands = discover_fn(repo_root)
    except Exception as exc:
        return [], f"Failed to discover CLI subcommands from {cli_path.name}: {exc}"
    all_commands = set(commands) | _discover_cli_cell_subcommands_ast(repo_root)
    cleaned = sorted({
        cmd
        for cmd in all_commands
        if isinstance(cmd, str) and cmd and not cmd.startswith("_")
    })
    if not cleaned:
        return [], f"No CLI subcommands found in build_parser() of {cli_path.name}."
    return cleaned, None


def _extract_cli_subcommands_ast(cli_path: Path) -> tuple[list[str], str | None]:
    """Compatibility wrapper delegating CLI discovery to ``sync_living_docs``."""
    if not cli_path.is_file():
        return [], f"Missing {cli_path.name}."
    return _discover_cli_subcommands(cli_path.resolve().parent.parent)


def _extract_tuple_constant_ast(py_path: Path, name: str) -> tuple[list[str] | None, str | None]:
    """Extract a module-level string tuple/list/set constant using stdlib AST."""
    if not py_path.is_file():
        return None, None
    try:
        source = py_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_path))
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        return None, f"Failed to parse {py_path.name}: {exc}"

    for node in tree.body:
        val: ast.expr | None = None
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
                val = node.value
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == name and node.value is not None:
                val = node.value
        if val is None:
            continue
        if isinstance(val, (ast.Tuple, ast.List, ast.Set)):
            items: list[str] = []
            for elt in val.elts:
                if not (isinstance(elt, ast.Constant) and isinstance(elt.value, str)):
                    return None, f"{name} in {py_path.name} contains non-string literals."
                items.append(elt.value)
            return sorted(set(items)), None
        return None, f"{name} in {py_path.name} is not a literal tuple/list/set."

    return None, None


def _validate_emergent_overlay_entry(
    entry: Any,
    core_roles: set[str] | None,
    allowed_states: frozenset[str],
) -> tuple[str | None, list[str]]:
    """Validate one emergent role overlay registry entry against structural invariants."""
    if not isinstance(entry, dict):
        return None, ["entry must be a JSON object"]

    errors: list[str] = []

    overlay_id = entry.get("overlay_id")
    if not isinstance(overlay_id, str) or not overlay_id or not _OVERLAY_ID_RE.fullmatch(overlay_id):
        errors.append("overlay_id must be a non-empty string matching ^[a-z0-9][a-z0-9_-]*$")

    base_role_affinity = entry.get("base_role_affinity")
    if not isinstance(base_role_affinity, str) or not base_role_affinity:
        errors.append("base_role_affinity must be a non-empty string")
    elif core_roles is not None and base_role_affinity not in core_roles:
        errors.append(f"base_role_affinity {base_role_affinity!r} is not in core_roles")

    state = entry.get("state")
    if not isinstance(state, str) or not state or state not in allowed_states:
        errors.append(f"state must be one of {sorted(allowed_states)}")

    instructions_sha256 = entry.get("instructions_sha256")
    if not isinstance(instructions_sha256, str) or not _SHA256_HEX_RE.fullmatch(instructions_sha256):
        errors.append("instructions_sha256 must be a 64-character lowercase hex SHA-256 digest")

    boundary_receipt = entry.get("boundary_firewall_receipt_sha256")
    if not isinstance(boundary_receipt, str) or not _SHA256_HEX_RE.fullmatch(boundary_receipt):
        errors.append("boundary_firewall_receipt_sha256 must be a 64-character lowercase hex SHA-256 digest")

    if errors:
        return None, errors
    return overlay_id, []


def _load_role_registry(repo_root: Path) -> tuple[dict[str, Any] | None, set[str], list[dict[str, Any]]]:
    """Load pcp/roles/registry.json and optional .ops/specialization/overlays.jsonl."""
    registry_data: dict[str, Any] | None = None
    overlay_ids: set[str] = set()
    findings: list[dict[str, Any]] = []
    core_roles_set: set[str] | None = None
    allowed_states: frozenset[str] = _DEFAULT_ALLOWED_OVERLAY_STATES

    registry_path = repo_root / _ROLE_REGISTRY_REL_PATH
    if registry_path.is_file():
        try:
            parsed = json.loads(registry_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            findings.append(_doc_sync_finding(
                "invalid_emergent_overlay_registry",
                _ROLE_REGISTRY_REL_PATH,
                f"Invalid JSON in {_ROLE_REGISTRY_REL_PATH}: {exc}",
            ))
        else:
            if not isinstance(parsed, dict):
                findings.append(_doc_sync_finding(
                    "invalid_emergent_overlay_registry",
                    _ROLE_REGISTRY_REL_PATH,
                    f"{_ROLE_REGISTRY_REL_PATH} must be a JSON object.",
                ))
            else:
                registry_data = parsed
                if "core_roles" in registry_data:
                    raw_core_roles = registry_data["core_roles"]
                    if (
                        isinstance(raw_core_roles, list)
                        and all(isinstance(r, str) and r for r in raw_core_roles)
                    ):
                        core_roles_set = set(raw_core_roles)
                    else:
                        findings.append(_doc_sync_finding(
                            "invalid_emergent_overlay_registry",
                            _ROLE_REGISTRY_REL_PATH,
                            "core_roles must be a list of non-empty strings.",
                        ))

                raw_schema = registry_data.get("emergent_overlay_schema")
                if isinstance(raw_schema, dict):
                    raw_states = raw_schema.get("allowed_states")
                    if (
                        isinstance(raw_states, list)
                        and raw_states
                        and all(isinstance(s, str) and s for s in raw_states)
                    ):
                        allowed_states = frozenset(raw_states)

                if "emergent_overlays" in registry_data:
                    raw_overlays = registry_data["emergent_overlays"]
                    if not isinstance(raw_overlays, list):
                        findings.append(_doc_sync_finding(
                            "invalid_emergent_overlay_registry",
                            _ROLE_REGISTRY_REL_PATH,
                            "emergent_overlays must be a list.",
                        ))
                    else:
                        for idx, entry in enumerate(raw_overlays):
                            overlay_id, errs = _validate_emergent_overlay_entry(
                                entry,
                                core_roles_set,
                                allowed_states,
                            )
                            if errs:
                                findings.append(_doc_sync_finding(
                                    "invalid_emergent_overlay_registry",
                                    _ROLE_REGISTRY_REL_PATH,
                                    f"emergent_overlays[{idx}] invalid: {'; '.join(errs)}.",
                                ))
                            elif overlay_id is not None:
                                overlay_ids.add(overlay_id)

    overlays_jsonl_path = repo_root / _SPECIALIZATION_OVERLAYS_REL_PATH
    if overlays_jsonl_path.is_file():
        try:
            jsonl_text = overlays_jsonl_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            jsonl_text = ""
        for raw_line in jsonl_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            overlay_id, errs = _validate_emergent_overlay_entry(
                entry,
                core_roles_set,
                allowed_states,
            )
            if not errs and overlay_id is not None:
                overlay_ids.add(overlay_id)

    return registry_data, overlay_ids, findings


def _discover_pcp_roles(repo_root: Path) -> tuple[list[str], str | None]:
    """Return sorted role stems from pcp/roles/*.md."""
    roles_dir = repo_root / "pcp" / "roles"
    if not roles_dir.is_dir():
        return [], "Missing pcp/roles directory."
    roles = sorted({p.stem for p in roles_dir.glob("*.md") if p.is_file()})
    if not roles:
        return [], "No pcp/roles/*.md files found."
    return roles, None


def _discover_pcp_levels(repo_root: Path) -> tuple[list[str], str | None]:
    """Return sorted level stems from pcp/levels/*.md."""
    levels_dir = repo_root / "pcp" / "levels"
    if not levels_dir.is_dir():
        return [], "Missing pcp/levels directory."
    levels = sorted({p.stem for p in levels_dir.glob("*.md") if p.is_file()})
    if not levels:
        return [], "No pcp/levels/*.md files found."
    return levels, None


def _discover_skills(repo_root: Path) -> tuple[list[str], str | None]:
    """Return sorted skill directory names from skills/*/SKILL.md."""
    skills_dir = repo_root / "skills"
    if not skills_dir.is_dir():
        return [], "Missing skills directory."
    skills = sorted({p.parent.name for p in skills_dir.glob("*/SKILL.md") if p.is_file()})
    if not skills:
        return [], "No skills/*/SKILL.md files found."
    return skills, None


def _has_doc_sync_surface(repo_root: Path) -> bool:
    """Return True when any doc-sync surface path exists in repo_root."""
    return any((repo_root / rel).exists() for rel in _DOC_SYNC_SURFACE_PATHS)


def _evaluate_doc_sync(
    repo_root: Path,
    version: str | None,
    *,
    strict_doc_parity: bool | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Evaluate CLI/role/skill/version parity across core docs and CHANGELOG.md."""
    if strict_doc_parity is None:
        strict_doc_parity = _is_strict_doc_parity(False)
    doc_severity = "error" if strict_doc_parity else "warning"
    findings: list[dict[str, Any]] = []
    docs_checked: list[str] = []

    cli_rel = "scripts/fractalpus_cli.py"
    cli_commands, cli_err = _discover_cli_subcommands(repo_root)
    if cli_err:
        findings.append(_doc_sync_finding("missing_or_invalid_cli_source", cli_rel, cli_err))

    _registry_data, emergent_overlay_ids, registry_findings = _load_role_registry(repo_root)
    findings.extend(registry_findings)

    all_pcp_roles, roles_err = _discover_pcp_roles(repo_root)
    emergent_roles: list[str] = []
    if roles_err:
        pcp_roles: list[str] = []
        findings.append(_doc_sync_finding("missing_or_empty_pcp_roles", "pcp/roles", roles_err))
    else:
        emergent_roles = sorted(r for r in all_pcp_roles if r in emergent_overlay_ids)
        pcp_roles = sorted(r for r in all_pcp_roles if r not in emergent_overlay_ids)
        roles_set = set(pcp_roles)
        for rel_src, const_name in _ROLE_REGISTRY_SOURCES:
            src_path = repo_root / rel_src
            if not src_path.is_file():
                continue
            const_roles, const_err = _extract_tuple_constant_ast(src_path, const_name)
            if const_err:
                findings.append(_doc_sync_finding("role_registry_mismatch", rel_src, const_err))
                continue
            if const_roles is not None and set(const_roles) != roles_set:
                missing_in_code = sorted(roles_set - set(const_roles))
                extra_in_code = sorted(set(const_roles) - roles_set)
                details: list[str] = []
                if missing_in_code:
                    details.append(f"missing={missing_in_code}")
                if extra_in_code:
                    details.append(f"extra={extra_in_code}")
                findings.append(_doc_sync_finding(
                    "role_registry_mismatch",
                    rel_src,
                    f"{const_name} in {rel_src} does not match pcp/roles/*.md ({', '.join(details)}).",
                ))

    pcp_levels, levels_err = _discover_pcp_levels(repo_root)
    if levels_err:
        findings.append(_doc_sync_finding("missing_or_empty_pcp_levels", "pcp/levels", levels_err))
    else:
        levels_set = set(pcp_levels)
        for rel_src, const_name in _LEVEL_REGISTRY_SOURCES:
            src_path = repo_root / rel_src
            if not src_path.is_file():
                continue
            const_levels, const_err = _extract_tuple_constant_ast(src_path, const_name)
            if const_err:
                findings.append(_doc_sync_finding("level_registry_mismatch", rel_src, const_err))
                continue
            if const_levels is not None and set(const_levels) != levels_set:
                missing_in_code = sorted(levels_set - set(const_levels))
                extra_in_code = sorted(set(const_levels) - levels_set)
                details = []
                if missing_in_code:
                    details.append(f"missing={missing_in_code}")
                if extra_in_code:
                    details.append(f"extra={extra_in_code}")
                findings.append(_doc_sync_finding(
                    "level_registry_mismatch",
                    rel_src,
                    f"{const_name} in {rel_src} does not match pcp/levels/*.md ({', '.join(details)}).",
                ))

    skills, skills_err = _discover_skills(repo_root)
    if skills_err:
        findings.append(_doc_sync_finding("missing_or_empty_skills", "skills", skills_err))

    for rel_doc in _CORE_DOCS:
        doc_path = repo_root / rel_doc
        if not doc_path.is_file():
            findings.append(_doc_sync_finding(
                "missing_doc_file",
                rel_doc,
                f"Missing required documentation file {rel_doc}.",
                severity=doc_severity,
            ))
            continue
        try:
            text = doc_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            findings.append(_doc_sync_finding(
                "missing_doc_file",
                rel_doc,
                f"Failed to read documentation file {rel_doc}: {exc}",
                severity=doc_severity,
            ))
            continue
        docs_checked.append(rel_doc)

        if rel_doc in _CLI_INDEX_DOCS:
            for cmd in cli_commands:
                if not re.search(rf"fractalpus\s+{re.escape(cmd)}\b", text):
                    findings.append(_doc_sync_finding(
                        "doc_missing_cli_command",
                        rel_doc,
                        f"{rel_doc} is missing CLI subcommand 'fractalpus {cmd}'.",
                        severity=doc_severity,
                    ))
        for role in pcp_roles:
            if not re.search(rf"(?<![A-Za-z0-9_-]){re.escape(role)}(?![A-Za-z0-9_-])", text):
                findings.append(_doc_sync_finding(
                    "doc_missing_pcp_role",
                    rel_doc,
                    f"{rel_doc} is missing PCP role '{role}'.",
                    severity=doc_severity,
                ))
        for skill in skills:
            if not re.search(rf"(?<![A-Za-z0-9_-]){re.escape(skill)}(?![A-Za-z0-9_-])", text):
                findings.append(_doc_sync_finding(
                    "doc_missing_skill",
                    rel_doc,
                    f"{rel_doc} is missing skill '{skill}'.",
                    severity=doc_severity,
                ))
        if version and version not in text:
            findings.append(_doc_sync_finding(
                "doc_missing_version",
                rel_doc,
                f"{rel_doc} is missing live SemVer version '{version}'.",
                severity=doc_severity,
            ))

    changelog_path = repo_root / _CHANGELOG_DOC
    if not changelog_path.is_file():
        findings.append(_doc_sync_finding(
            "missing_doc_file",
            _CHANGELOG_DOC,
            f"Missing required documentation file {_CHANGELOG_DOC}.",
            severity=doc_severity,
        ))
    else:
        try:
            changelog_text = changelog_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            findings.append(_doc_sync_finding(
                "missing_doc_file",
                _CHANGELOG_DOC,
                f"Failed to read documentation file {_CHANGELOG_DOC}: {exc}",
                severity=doc_severity,
            ))
        else:
            docs_checked.append(_CHANGELOG_DOC)
            if version and f"## [{version}]" not in changelog_text:
                findings.append(_doc_sync_finding(
                    "changelog_missing_version",
                    _CHANGELOG_DOC,
                    f"CHANGELOG.md is missing release heading '## [{version}]' for live version '{version}'.",
                    severity=doc_severity,
                ))

    blocking_doc_sync = [f for f in findings if f.get("severity") != "warning"]
    doc_sync_summary = {
        "checked": True,
        "ok": len(blocking_doc_sync) == 0,
        "strict_doc_parity": strict_doc_parity,
        "cli_commands": cli_commands,
        "pcp_roles": pcp_roles,
        "emergent_roles": emergent_roles,
        "pcp_levels": pcp_levels,
        "skills": skills,
        "version": version,
        "docs_checked": docs_checked,
    }
    return doc_sync_summary, findings


def check_doc_sync_parity(repo_root: Path) -> list[dict[str, Any]]:
    """Validate CLI/role/skill/version doc-sync parity across core docs and CHANGELOG.md."""
    root = Path(repo_root)
    version, _ = _read_pyproject_version(root / "pyproject.toml")
    if version is None:
        plugin_data, plugin_err = _read_json_object(root / "plugin.json", "plugin.json")
        if not plugin_err and plugin_data is not None:
            raw_pv = plugin_data.get("version")
            if isinstance(raw_pv, str) and raw_pv.strip():
                version = raw_pv.strip()
    _, findings = _evaluate_doc_sync(root, version)
    return findings


def check_version_and_schema_parity(repo_root: Path) -> list[dict[str, Any]]:
    """Validate version and JSON schema parity across package manifests, config, and presets."""
    _, findings = _evaluate_parity(Path(repo_root))
    return findings


_FORBIDDEN_COCKPIT_PREFIXES: tuple[str, ...] = (
    "web/cockpit/",
    "fractalpus/cockpit/",
)
_FORBIDDEN_UI_EXTENSIONS: frozenset[str] = frozenset({
    ".html",
    ".htm",
    ".css",
    ".scss",
    ".sass",
    ".less",
    ".jsx",
    ".tsx",
    ".svelte",
    ".vue",
})
_FORBIDDEN_SCRIPT_EXTENSIONS: frozenset[str] = frozenset({
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".mts",
    ".cts",
})
_FORBIDDEN_SCRIPT_PREFIXES: tuple[str, ...] = (
    "web/",
    "cockpit/",
    "ui/",
    "dashboard/",
    "frontend/",
    "static/",
)
_UI_ASSET_ALLOWLIST: frozenset[str] = frozenset({
    "docs/ghost-hands/Fractalpus-Ghost-Hands-Lab.html",
    "docs/foom_scorecard.html",
})


def _check_web_cockpit_ui_bloat(rel_path: str) -> list[dict[str, Any]]:
    """Flag disallowed web cockpit / dashboard UI assets (AG-6.3 / NC-6.4)."""
    norm = rel_path.replace("\\", "/")
    if norm in _UI_ASSET_ALLOWLIST:
        return []
    lower = norm.lower()
    suffix = Path(lower).suffix
    if (
        lower.startswith(_FORBIDDEN_COCKPIT_PREFIXES)
        or suffix in _FORBIDDEN_UI_EXTENSIONS
        or (suffix in _FORBIDDEN_SCRIPT_EXTENSIONS and lower.startswith(_FORBIDDEN_SCRIPT_PREFIXES))
    ):
        return [{
            "kind": "web_cockpit_ui_bloat",
            "rule": "AG-6.3",
            "path": norm,
            "line": None,
            "column": None,
            "match": norm,
            "message": "Disallowed web cockpit / dashboard UI asset (AG-6.3 / NC-6.4).",
        }]
    return []


_MEDIA_EXTENSIONS: frozenset[str] = frozenset({
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".tiff",
    ".mp4",
    ".mov",
    ".mkv",
    ".avi",
    ".webm",
})
_MEDIA_ALLOWLIST_REL_PATH = "assets/approved_media_allowlist.json"
_MEDIA_ALLOWLIST_SCHEMA_VERSION = "1.0"
_ALLOWED_MEDIA_KINDS: frozenset[str] = frozenset({
    "synthetic_artwork",
    "brand_diagram",
})
_FORBIDDEN_CAPTURE_PATTERNS: tuple[str, ...] = (
    "screenshot",
    "screen_capture",
    "desktop_capture",
    ".cul-capture.",
    ".ghost_hands-capture.",
)

_JEV_HONESTY_SELF_EXEMPT_PATHS: frozenset[str] = frozenset({
    "scripts/check_public_hygiene.py",
    "tests/test_truth_privacy_hygiene_gate.py",
    "tests/test_w6_crucible_v310_fixes.py",
})
# Reason: pre-v3.0 Wave-24B historical archive outside W7-Immune owned globs; Expiry: remove once W24B doc/roadmap is archived or rewritten
_JEV_HONESTY_LEGACY_EXEMPT_PATHS: frozenset[str] = frozenset({
    "docs/W24B_ROUTING_ECONOMY.md",
    "docs/ROADMAP.md",
})
_JEV_NEGATION_RE = re.compile(
    r"\b(?:"
    r"never|not|don['’]t|do\s+not|cannot|can['’]t|avoid|"
    r"forbid|forbidden|ban|banned|block|blocked|reject|"
    r"prohibit|prohibited|disallow|dishonest|false|wrong|myth"
    r")\b",
    re.IGNORECASE,
)
_JEV_DISHONEST_CLAIM_RE = re.compile(
    r"(?:"
    r"`?\$0`?(?:[-\s]+cost)?(?:\s+local)?\s+jev\b"
    r"|\bzero[-\s]+cost(?:\s+local)?\s+jev\b"
    r"|\bfree\s+local\s+jev\b"
    r"|\bruns?\s+jev\s+locally\b"
    r"|\blocal\s+jev\b(?!\s+(?:config|cache|key|token|file|path|env|module|adapter|fallback|stub|mock)\b)"
    r"|\boffline\s+jev\b(?!\s+(?:fallback|heuristic|heuristics|mode|stub|mock|cache)\b)"
    r")",
    re.IGNORECASE,
)


def _privacy_media_finding(rule: str, rel_path: str, message: str, match: str | None = None) -> dict[str, Any]:
    return {
        "kind": "privacy_media",
        "rule": rule,
        "path": rel_path,
        "line": None,
        "column": None,
        "match": match,
        "message": message,
    }


def _has_forbidden_capture_name(rel_path: str) -> bool:
    """Return True if basename or any path segment contains a forbidden raw capture pattern."""
    norm = rel_path.replace("\\", "/")
    for part in norm.split("/"):
        lower_part = part.lower()
        if any(pat in lower_part for pat in _FORBIDDEN_CAPTURE_PATTERNS):
            return True
    return False


def _is_capture_fixture_exempt(rel_path: str) -> bool:
    """Return True for explicit test fixtures or Python test modules."""
    norm = rel_path.replace("\\", "/")
    if norm.startswith("tests/fixtures/"):
        return True
    if norm.startswith("tests/") and Path(norm).name.startswith("test_") and norm.endswith(".py"):
        return True
    return False


def _validate_media_allowlist_path(raw_path: Any) -> tuple[str | None, str | None]:
    """Validate and return a normalized relative POSIX allowlist entry path."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, "path must be a non-empty string."
    if raw_path != raw_path.strip():
        return None, f"path {raw_path!r} must not have leading or trailing whitespace."
    if "\\" in raw_path:
        return None, f"path {raw_path!r} must use POSIX '/' separators (no backslashes)."
    if raw_path.startswith("/"):
        return None, f"path {raw_path!r} must be relative (no leading '/')."
    if re.match(r"^[A-Za-z]:", raw_path):
        return None, f"path {raw_path!r} must be relative (no drive prefix)."
    parts = raw_path.split("/")
    if any(part == "" for part in parts):
        return None, f"path {raw_path!r} must not contain empty path segments."
    if any(part == ".." for part in parts):
        return None, f"path {raw_path!r} must not contain '..' traversal segments."
    if any(part == "." for part in parts):
        return None, f"path {raw_path!r} must not contain '.' segments."
    if _has_forbidden_capture_name(raw_path):
        return None, f"path {raw_path!r} matches a forbidden raw capture filename pattern."
    return raw_path, None


def _load_and_validate_media_allowlist(
    allowlist_path: Path,
) -> tuple[set[str], list[dict[str, Any]]]:
    """Parse and strictly validate assets/approved_media_allowlist.json."""
    findings: list[dict[str, Any]] = []
    valid_paths: set[str] = set()
    try:
        data = json.loads(allowlist_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        findings.append(_privacy_media_finding(
            "invalid_media_allowlist",
            _MEDIA_ALLOWLIST_REL_PATH,
            f"Failed to parse {_MEDIA_ALLOWLIST_REL_PATH}: {exc}",
        ))
        return valid_paths, findings

    if not isinstance(data, dict):
        findings.append(_privacy_media_finding(
            "invalid_media_allowlist",
            _MEDIA_ALLOWLIST_REL_PATH,
            f"{_MEDIA_ALLOWLIST_REL_PATH} top-level value must be a JSON object.",
        ))
        return valid_paths, findings

    schema_version = data.get("schema_version")
    if type(schema_version) is not str or schema_version != _MEDIA_ALLOWLIST_SCHEMA_VERSION:
        findings.append(_privacy_media_finding(
            "invalid_media_allowlist",
            _MEDIA_ALLOWLIST_REL_PATH,
            f"schema_version must be {_MEDIA_ALLOWLIST_SCHEMA_VERSION!r}, got {schema_version!r}.",
        ))

    declared_allowed_kinds: set[str] = set()
    raw_allowed_kinds = data.get("allowed_kinds")
    if not isinstance(raw_allowed_kinds, list) or not raw_allowed_kinds:
        findings.append(_privacy_media_finding(
            "invalid_media_allowlist",
            _MEDIA_ALLOWLIST_REL_PATH,
            "allowed_kinds must be a non-empty list of strings.",
        ))
    else:
        for idx, item in enumerate(raw_allowed_kinds):
            if type(item) is not str or item not in _ALLOWED_MEDIA_KINDS:
                findings.append(_privacy_media_finding(
                    "invalid_media_allowlist",
                    _MEDIA_ALLOWLIST_REL_PATH,
                    f"allowed_kinds[{idx}] invalid value {item!r}; allowed: {sorted(_ALLOWED_MEDIA_KINDS)}.",
                ))
            else:
                declared_allowed_kinds.add(item)

    entries = data.get("entries")
    if not isinstance(entries, list):
        findings.append(_privacy_media_finding(
            "invalid_media_allowlist",
            _MEDIA_ALLOWLIST_REL_PATH,
            "entries must be a JSON list.",
        ))
        return valid_paths, findings

    seen_paths: set[str] = set()
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            findings.append(_privacy_media_finding(
                "invalid_media_allowlist",
                _MEDIA_ALLOWLIST_REL_PATH,
                f"entries[{idx}] must be a JSON object.",
            ))
            continue

        entry_errors: list[str] = []
        norm_path, path_err = _validate_media_allowlist_path(entry.get("path"))
        if path_err is not None:
            entry_errors.append(path_err)
        elif norm_path in seen_paths:
            entry_errors.append(f"duplicate path {norm_path!r}.")

        kind = entry.get("kind")
        if type(kind) is not str or not kind.strip():
            entry_errors.append("kind must be a non-empty string.")
        elif kind != kind.strip():
            entry_errors.append(f"kind {kind!r} must not have leading or trailing whitespace.")
        elif kind not in _ALLOWED_MEDIA_KINDS:
            entry_errors.append(f"kind {kind!r} is not in allowed kinds {sorted(_ALLOWED_MEDIA_KINDS)}.")
        elif declared_allowed_kinds and kind not in declared_allowed_kinds:
            entry_errors.append(f"kind {kind!r} is not declared in allowed_kinds {sorted(declared_allowed_kinds)}.")

        approved_by = entry.get("approved_by")
        if type(approved_by) is not str or not approved_by.strip():
            entry_errors.append("approved_by must be a non-empty string.")

        reason = entry.get("reason")
        if type(reason) is not str or not reason.strip():
            entry_errors.append("reason must be a non-empty string.")

        if entry_errors:
            findings.append(_privacy_media_finding(
                "invalid_media_allowlist",
                _MEDIA_ALLOWLIST_REL_PATH,
                f"entries[{idx}] invalid: {'; '.join(entry_errors)}",
                match=norm_path if norm_path is not None else None,
            ))
            continue

        assert norm_path is not None
        seen_paths.add(norm_path)
        valid_paths.add(norm_path)

    return valid_paths, findings


def check_media_privacy_gate(
    repo_root: Path,
    discovered_files: list[str] | None = None,
    *,
    downstream: bool | None = None,
) -> list[dict[str, Any]]:
    """Enforce raw capture & Hard Privacy Rail blocking and (on self-repo) media allowlist invariants."""
    root = Path(repo_root).resolve()
    is_downstream = bool(downstream) if downstream is not None else (not _is_fractalpus_self_repo(root))
    raw_files = _discover_repo_files(root) if discovered_files is None else discovered_files
    norm_files = sorted({p.replace("\\", "/") for p in raw_files})
    findings: list[dict[str, Any]] = []

    # 1. Protected paths are always violations. Keep the existing filename
    # diagnostic when both rules apply, without double-counting the file.
    for norm_path in norm_files:
        protected = _is_hard_privacy_rail_path(norm_path)
        capture = _has_forbidden_capture_name(norm_path) and not _is_capture_fixture_exempt(norm_path)
        if capture:
            findings.append(_privacy_media_finding(
                "forbidden_capture_filename",
                norm_path,
                f"Forbidden raw capture filename '{norm_path}' outside tests/fixtures/** or tests/test_*.py.",
                match=norm_path,
            ))
        elif protected:
            findings.append(_privacy_media_finding(
                "forbidden_privacy_rail_artifact",
                norm_path,
                (
                    f"Forbidden Hard Privacy Rail artifact '{norm_path}' "
                    "(.ops/captures/**, *.cul-capture.*, DevToolsActivePort, or browser-profile/)."
                ),
                match=norm_path,
            ))

    # 2. Fractalpus-self media allowlist enforcement is skipped for downstream repos.
    if is_downstream:
        return findings

    allowlist_path = root / _MEDIA_ALLOWLIST_REL_PATH
    allowlist_active = (root / ".git").exists() or allowlist_path.is_file()
    if not allowlist_active:
        return findings

    media_files = [
        norm_path
        for norm_path in norm_files
        if Path(norm_path.lower()).suffix in _MEDIA_EXTENSIONS
    ]

    if not allowlist_path.is_file():
        if media_files:
            findings.append(_privacy_media_finding(
                "missing_media_allowlist",
                _MEDIA_ALLOWLIST_REL_PATH,
                f"Missing {_MEDIA_ALLOWLIST_REL_PATH} while media files are present ({len(media_files)} found).",
                match=media_files[0],
            ))
        return findings

    valid_allowlist_paths, allowlist_findings = _load_and_validate_media_allowlist(allowlist_path)
    findings.extend(allowlist_findings)

    for norm_path in media_files:
        if norm_path not in valid_allowlist_paths:
            findings.append(_privacy_media_finding(
                "unallowlisted_media_asset",
                norm_path,
                f"Media asset '{norm_path}' is not listed as a valid entry in {_MEDIA_ALLOWLIST_REL_PATH}.",
                match=norm_path,
            ))

    return findings


_RELEASE_NOTES_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_RELEASE_NOTES_BARE_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.+-])@([A-Za-z0-9][A-Za-z0-9_-]*)")


def _mask_inline_code_spans(line: str) -> str:
    """Replace Markdown inline code spans (`...`, ``...``, etc.) with spaces, preserving column offsets."""
    out: list[str] = []
    idx = 0
    n = len(line)
    while idx < n:
        if line[idx] == "`":
            end_ticks = idx
            while end_ticks < n and line[end_ticks] == "`":
                end_ticks += 1
            ticks = line[idx:end_ticks]
            close_idx = line.find(ticks, end_ticks)
            if close_idx != -1:
                span_end = close_idx + len(ticks)
                out.append(" " * (span_end - idx))
                idx = span_end
                continue
            out.append(ticks)
            idx = end_ticks
            continue
        out.append(line[idx])
        idx += 1
    return "".join(out)


def scan_release_notes_text(rel_path: str, text: str) -> list[dict[str, Any]]:
    """Fail-closed System-0 sanitizer for CHANGELOG.md and extracted GitHub release notes.

    Rejects:
    1. Raw ASCII control characters (ord(ch) < 32) except \\n, \\r, \\t (even inside code spans/blocks).
    2. Bare GitHub @mentions outside fenced code blocks and inline code spans.
    """
    norm_path = rel_path.replace("\\", "/")
    findings: list[dict[str, Any]] = []
    # Split strictly on \n so \x0b (\v) and \x0c (\f) are NOT silently swallowed by str.splitlines().
    raw_lines = text.split("\n")
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line_no, raw_line in enumerate(raw_lines, start=1):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line

        # 1. Raw ASCII control characters (even inside code blocks/spans)
        for col_idx, ch in enumerate(line, start=1):
            code = ord(ch)
            if code < 32 and ch not in ("\t", "\n", "\r"):
                findings.append({
                    "kind": "hygiene",
                    "rule": "release_notes_control_char",
                    "path": norm_path,
                    "line": line_no,
                    "column": col_idx,
                    "match": f"0x{code:02x}",
                    "message": (
                        f"Raw ASCII control character 0x{code:02x} ({ch!r}) detected in release notes; "
                        "escape or remove control characters."
                    ),
                })

        # Track fenced code blocks (``` or ~~~)
        fence_match = _RELEASE_NOTES_FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0
                continue

        if in_fence:
            continue

        # 2. Bare @mentions outside inline code spans
        masked = _mask_inline_code_spans(line)
        for match in _RELEASE_NOTES_BARE_MENTION_RE.finditer(masked):
            findings.append({
                "kind": "hygiene",
                "rule": "release_notes_bare_mention",
                "path": norm_path,
                "line": line_no,
                "column": match.start() + 1,
                "match": match.group(0),
                "message": (
                    f"Bare GitHub mention {match.group(0)!r} outside backticks in release notes; "
                    f"wrap in backticks like `{match.group(0)}`."
                ),
            })

    return findings


def check_release_notes_text(text: str, *, source: str = "CHANGELOG.md") -> list[str]:
    """Return human-readable System-0 sanitizer violations for CHANGELOG/release notes text."""
    violations: list[str] = []
    for item in scan_release_notes_text(source, text):
        loc = f"{item['path']}:{item['line']}:{item['column']}"
        violations.append(f"[{item['rule']}] {loc}: {item['message']} [{item['match']}]")
    return violations


def scan_jev_honesty_text(rel_path: str, text: str) -> list[dict[str, Any]]:
    """Flag dishonest claims describing hosted Jev API as local, $0, zero-cost, free-local, or offline."""
    norm_path = rel_path.replace("\\", "/")
    if (
        not text
        or norm_path.startswith("tests/")
        or norm_path in _JEV_HONESTY_SELF_EXEMPT_PATHS
        or norm_path in _JEV_HONESTY_LEGACY_EXEMPT_PATHS
        or _JEV_DISHONEST_CLAIM_RE.search(text) is None
    ):
        return []

    findings: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if _JEV_NEGATION_RE.search(line):
            continue
        for match in _JEV_DISHONEST_CLAIM_RE.finditer(line):
            findings.append({
                "kind": "jev_honesty",
                "rule": "dishonest_jev_claim",
                "path": norm_path,
                "line": line_no,
                "column": match.start() + 1,
                "match": match.group(0),
                "message": (
                    "Dishonest claim describing hosted Jev API (jev-1.16.0 @ "
                    "https://api.typesafe.ai/v1/systemone) as local, $0, zero-cost, free-local, or offline."
                ),
            })
    return findings


def _normalize_scoped_path(root: Path, raw_path: str) -> str | None:
    """Normalize a scoped path to a repo-relative POSIX string, or None if invalid/outside/missing."""
    if not raw_path or not raw_path.strip():
        return None
    candidate = Path(raw_path)
    try:
        resolved = candidate.resolve() if candidate.is_absolute() else (root / raw_path).resolve()
        rel = resolved.relative_to(root).as_posix()
    except (OSError, ValueError):
        return None
    if rel == "." or not resolved.is_file():
        return None
    return rel


def _resolve_git_diff_files(root: Path, git_diff: str) -> tuple[list[str], dict[str, Any] | None]:
    """Run `git diff --name-only --diff-filter=ACMR <spec>` inside root; return (files, error_finding)."""
    try:
        proc = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=ACMR", git_diff],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], {
            "kind": "hygiene",
            "rule": "git_diff_error",
            "path": "<git-diff>",
            "line": None,
            "column": None,
            "match": git_diff,
            "message": f"git diff failed for {git_diff!r}: {exc}",
        }
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip() or f"exit code {proc.returncode}"
        return [], {
            "kind": "hygiene",
            "rule": "git_diff_error",
            "path": "<git-diff>",
            "line": None,
            "column": None,
            "match": git_diff,
            "message": f"git diff failed for {git_diff!r} (exit {proc.returncode}): {detail}",
        }
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()], None


def scan_repo(
    repo_root: Path,
    *,
    strict: bool = False,
    downstream: bool | None = None,
    files: Sequence[str] | None = None,
    git_diff: str | None = None,
) -> dict[str, Any]:
    """Run tracked-file hygiene scanning, plus Fractalpus-self parity & doc-sync checks when applicable."""
    root = Path(repo_root).resolve()
    is_downstream = bool(downstream) if downstream is not None else (not _is_fractalpus_self_repo(root))
    is_scoped = files is not None or git_diff is not None
    strict_doc_parity = _is_strict_doc_parity(strict)
    findings: list[dict[str, Any]] = []
    files_scanned = 0
    denylist_patterns = _load_private_denylist()

    if is_scoped:
        raw_scoped: list[str] = []
        if files is not None:
            raw_scoped.extend(files)
        if git_diff is not None:
            diff_files, diff_err = _resolve_git_diff_files(root, git_diff)
            if diff_err is not None:
                findings.append(diff_err)
            else:
                raw_scoped.extend(diff_files)
        scoped_set: set[str] = set()
        for raw_p in raw_scoped:
            norm_p = _normalize_scoped_path(root, raw_p)
            if norm_p is not None:
                scoped_set.add(norm_p)
        discovered_files = sorted(scoped_set)
    else:
        discovered_files = _discover_repo_files(root)

    if discovered_files or not is_scoped:
        findings.extend(check_media_privacy_gate(root, discovered_files, downstream=is_downstream))

    for rel_path in discovered_files:
        if not is_downstream:
            findings.extend(_check_web_cockpit_ui_bloat(rel_path))
        findings.extend(_scan_filename_for_denylist(rel_path, denylist_patterns))
        if _is_known_binary_path(rel_path):
            continue
        file_path = root / rel_path
        if not file_path.is_file():
            continue
        text = _read_text_if_utf8(file_path)
        if text is None:
            continue
        files_scanned += 1
        findings.extend(scan_file_text(rel_path, text))
        findings.extend(scan_jev_honesty_text(rel_path, text))
        if rel_path.replace("\\", "/") == "CHANGELOG.md":
            findings.extend(scan_release_notes_text(rel_path, text))
        findings.extend(_scan_text_for_denylist(rel_path, text, denylist_patterns))

    if not is_scoped:
        findings.extend(_scan_staged_diff_for_denylist(root, denylist_patterns))

    if is_downstream or is_scoped:
        parity_summary = {
            "checked": False,
            "plugin_version": None,
            "pyproject_version": None,
            "schema_version": None,
            "config_schema_version": None,
            "presets_checked": [],
            "version_match": True,
            "schema_version_match": True,
            "ok": True,
        }
        doc_sync_summary = {
            "checked": False,
            "ok": True,
            "cli_commands": [],
            "pcp_roles": [],
            "emergent_roles": [],
            "pcp_levels": [],
            "skills": [],
            "version": None,
            "docs_checked": [],
        }
    else:
        parity_summary, parity_findings = _evaluate_parity(root)
        findings.extend(parity_findings)

        version = parity_summary.get("pyproject_version") or parity_summary.get("plugin_version")
        if _has_doc_sync_surface(root):
            doc_sync_summary, doc_sync_findings = _evaluate_doc_sync(
                root,
                version,
                strict_doc_parity=strict_doc_parity,
            )
            findings.extend(doc_sync_findings)
        else:
            doc_sync_summary = {
                "checked": False,
                "ok": True,
                "cli_commands": [],
                "pcp_roles": [],
                "emergent_roles": [],
                "pcp_levels": [],
                "skills": [],
                "version": version,
                "docs_checked": [],
            }

    blocking_findings = [f for f in findings if f.get("severity") != "warning"]
    warnings = [f for f in findings if f.get("severity") == "warning"]
    return {
        "ok": len(blocking_findings) == 0,
        "repo": str(root),
        "downstream": is_downstream,
        "scoped": is_scoped,
        "files_scanned": files_scanned,
        "findings": findings,
        "warnings": warnings,
        "parity": parity_summary,
        "doc_sync": doc_sync_summary,
    }


def _format_human_report(report: dict[str, Any]) -> str:
    parity = report["parity"]
    status = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"Public Hygiene & Parity Check: {status}",
        f"  repo: {report['repo']}",
        f"  files_scanned: {report['files_scanned']}",
        f"  version: plugin.json={parity['plugin_version']} pyproject.toml={parity['pyproject_version']}",
        f"  schema_version: schema={parity['schema_version']} config={parity['config_schema_version']} "
        f"presets={len(parity['presets_checked'])}",
    ]
    doc_sync = report.get("doc_sync")
    if isinstance(doc_sync, dict) and doc_sync.get("checked"):
        lines.append(
            f"  doc_sync: cli={len(doc_sync['cli_commands'])} roles={len(doc_sync['pcp_roles'])} "
            f"skills={len(doc_sync['skills'])} docs={len(doc_sync['docs_checked'])} "
            f"levels={len(doc_sync.get('pcp_levels', []))}"
        )
    findings = report["findings"]
    warnings = report.get("warnings")
    if not isinstance(warnings, list):
        warnings = [f for f in findings if f.get("severity") == "warning"]
    if findings:
        header = f"  findings ({len(findings)}"
        if warnings:
            header += f", warnings={len(warnings)}"
        header += "):"
        lines.append(header)
        for item in findings:
            loc = item["path"]
            if item.get("line") is not None:
                loc = f"{loc}:{item['line']}"
                if item.get("column") is not None:
                    loc = f"{loc}:{item['column']}"
            detail = f" [{item['match']}]" if item.get("match") else ""
            prefix = "[WARNING] " if item.get("severity") == "warning" else ""
            lines.append(f"    - {prefix}[{item['kind']}:{item['rule']}] {loc}: {item['message']}{detail}")
    return "\n".join(lines)


def _build_summary_payload(report: dict[str, Any]) -> dict[str, Any]:
    findings = report.get("findings") if isinstance(report.get("findings"), list) else []
    warnings = report.get("warnings") if isinstance(report.get("warnings"), list) else [
        f for f in findings if f.get("severity") == "warning"
    ]
    by_kind: dict[str, int] = {}
    for item in findings:
        kind = str(item.get("kind", "unknown"))
        by_kind[kind] = by_kind.get(kind, 0) + 1
    parity = report.get("parity") if isinstance(report.get("parity"), dict) else {}
    doc_sync = report.get("doc_sync") if isinstance(report.get("doc_sync"), dict) else {}
    return {
        "ok": bool(report.get("ok")),
        "files_scanned": report.get("files_scanned", 0),
        "findings_count": len(findings),
        "warnings_count": len(warnings),
        "by_kind": dict(sorted(by_kind.items())),
        "parity_ok": bool(parity.get("ok")),
        "version_match": bool(parity.get("version_match")),
        "schema_version_match": bool(parity.get("schema_version_match")),
        "doc_sync_checked": bool(doc_sync.get("checked")),
        "doc_sync_ok": bool(doc_sync.get("ok")),
    }


def _format_summary_report(report: dict[str, Any]) -> str:
    summary = _build_summary_payload(report)
    by_kind = summary["by_kind"]
    status = "PASS" if summary["ok"] else "FAIL"
    return (
        f"[check_public_hygiene] status={status} "
        f"files_scanned={summary['files_scanned']} "
        f"findings={summary['findings_count']} "
        f"warnings={summary['warnings_count']} "
        f"hygiene={by_kind.get('hygiene', 0)} "
        f"parity={by_kind.get('parity', 0)} "
        f"doc_sync={by_kind.get('doc_sync', 0)} "
        f"parity_ok={summary['parity_ok']} "
        f"doc_sync_ok={summary['doc_sync_ok']}"
    )


def _format_only_violations_report(report: dict[str, Any]) -> str:
    findings = [f for f in report["findings"] if f.get("severity") != "warning"]
    if not findings:
        return ""
    lines: list[str] = []
    for item in findings:
        loc = item["path"]
        if item.get("line") is not None:
            loc = f"{loc}:{item['line']}"
            if item.get("column") is not None:
                loc = f"{loc}:{item['column']}"
        detail = f" [{item['match']}]" if item.get("match") else ""
        lines.append(f"[{item['kind']}:{item['rule']}] {loc}: {item['message']}{detail}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    default_repo = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Scan tracked repository files for leaks and validate version/schema parity.",
    )
    _quality_gate_cli.add_common_gate_args(
        parser,
        default_repo_root=default_repo,
        repo_root_type=Path,
        repo_root_dest="repo",
        json_dest="json",
    )
    parser.add_argument(
        "--only-violations",
        action="store_true",
        help="Emit only actionable violations (compact output; silent in text mode when clean).",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact single-line summary output.",
    )
    parser.add_argument(
        "--strict-docs",
        "--strict",
        dest="strict_docs",
        action="store_true",
        help="Fail closed on doc/prose drift findings (also enabled when FRACTALPUS_STRICT_DOC_PARITY=1).",
    )
    parser.add_argument(
        "--downstream",
        action="store_true",
        help="Run downstream-repo mode: enforce fail-closed secret/PII/privacy checks while skipping Fractalpus-self parity, doc-sync, cockpit UI, and media allowlist checks.",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        default=None,
        help="Scan only the specified repo-relative (or absolute inside repo) file paths (skips full-repo discovery, parity, and doc-sync).",
    )
    parser.add_argument(
        "--git-diff",
        default=None,
        help="Git diff spec (e.g. origin/main...HEAD); scans only files reported by `git diff --name-only --diff-filter=ACMR <spec>`.",
    )
    parser.add_argument(
        "--changed-only",
        nargs="?",
        const="HEAD",
        default=None,
        metavar="BASE_REF",
        help="Scan only git-modified/staged files (optionally compared against BASE_REF, default HEAD) for fast pre-push/release-bump checks.",
    )
    return parser


def _resolve_changed_only_files(root: Path, base_ref: str) -> list[str]:
    """Return sorted repo-relative modified/staged/untracked files relative to base_ref."""
    changed: set[str] = set()
    commands = (
        ["git", "diff", "--name-only", "--diff-filter=ACMR", base_ref],
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
        ["git", "diff", "--name-only", "--diff-filter=ACMR"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    )
    for cmd in commands:
        try:
            proc = subprocess.run(
                cmd,
                cwd=root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=15,
                **windows_silent_subprocess_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0 and proc.stdout:
            for line in proc.stdout.splitlines():
                item = line.strip()
                if item:
                    changed.add(item)
    return sorted(changed)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return code

    repo_root = args.repo.resolve()
    if not repo_root.exists() or not repo_root.is_dir():
        print(f"error: repository path does not exist or is not a directory: {repo_root}", file=sys.stderr)
        return 2

    target_files: list[str] | None = None
    if args.changed_only is not None:
        target_files = _resolve_changed_only_files(repo_root, args.changed_only)
    if args.changed_files is not None or args.files is not None:
        extra_files = _quality_gate_cli.resolve_target_files(args, args.files or [])
        if target_files is None:
            target_files = extra_files
        else:
            target_files = sorted(set(target_files) | set(extra_files))

    report = scan_repo(
        repo_root,
        strict=args.strict_docs,
        downstream=True if args.downstream else None,
        files=target_files,
        git_diff=args.git_diff,
    )
    if args.json:
        if args.summary:
            _emit_summary(_build_summary_payload(report))
        elif args.only_violations:
            blocking = [f for f in report["findings"] if f.get("severity") != "warning"]
            payload = {"ok": report["ok"], "findings": blocking}
            print(json.dumps(payload, indent=2))
        else:
            print(json.dumps(report, indent=2))
    elif args.summary:
        print(_format_summary_report(report))
    elif args.only_violations:
        text = _format_only_violations_report(report)
        if text:
            print(text)
    else:
        print(_format_human_report(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
