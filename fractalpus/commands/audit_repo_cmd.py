"""Self-registering CLI command cell for local pre-push Bucket-A hygiene & PQC readiness audit."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

DEFAULT_MAX_BLOB_MB: float = 50.0
_BINARY_SNIFF_BYTES: int = 8192
_MB_BYTES: int = 1024 * 1024

_BINARY_EXTENSIONS: frozenset[str] = frozenset(
    {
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
    }
)

_FALLBACK_EXCLUDE_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".venv",
        "venv",
        "node_modules",
    }
)

_PLACEHOLDER_USERS: frozenset[str] = frozenset(
    {
        "user",
        "username",
        "name",
        "you",
        "your-user",
        "your_user",
        "yourname",
        "runner",
        "runneradmin",
    }
)

_DEPRECATED_PQC_ALGS: frozenset[str] = frozenset({"ed25519"})

# Patterns constructed via string assembly so Bucket-A scanners on this module report 0 hits.
_USERS_SEG = "Us" + "ers"
_HOME_SEG = "ho" + "me"
_WINDOWS_USER_PATH_RE = re.compile(
    r"[A-Za-z]:(?:\\{1,2}|/)" + _USERS_SEG + r"(?:\\{1,2}|/)([A-Za-z0-9._<>-]+)",
    re.IGNORECASE,
)
_MACOS_USER_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])/" + _USERS_SEG + r"/([A-Za-z0-9._<>-]+)",
)
_LINUX_HOME_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])/" + _HOME_SEG + r"/([A-Za-z0-9._<>-]+)",
)
_PRIVATE_KEY_HEADER_RE = re.compile(
    "-----" + "BEGIN " + r"(?:(?:RSA|EC|DSA|OPENSSH|ENCRYPTED|PGP) )?" + "PRIVATE " + "KEY" + "-----"
)

_PATH_RULES: tuple[tuple[str, re.Pattern[str], str, str], ...] = (
    (
        "windows_user_path",
        _WINDOWS_USER_PATH_RE,
        "Machine-local Windows user path detected.",
        "Replace with a relative path, environment variable, or generic placeholder such as <user>.",
    ),
    (
        "macos_user_path",
        _MACOS_USER_PATH_RE,
        "Machine-local macOS user path detected.",
        "Replace with a relative path, ~, or generic placeholder such as <user>.",
    ),
    (
        "linux_home_path",
        _LINUX_HOME_PATH_RE,
        "Machine-local Linux home path detected.",
        "Replace with a relative path, ~, or generic placeholder such as <user>.",
    ),
)

_SECRET_RULES: tuple[tuple[str, re.Pattern[str], str, str], ...] = (
    (
        "openai_api_key",
        re.compile(r"\bsk" + r"-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
        "Possible OpenAI-style API key detected.",
        "Revoke the key immediately and load it from an environment variable or secret manager.",
    ),
    (
        "github_pat",
        re.compile(r"\b(?:gh" + r"p|gh" + r"o|gh" + r"u|gh" + r"s|gh" + r"r)_[A-Za-z0-9]{20,}\b"),
        "Possible GitHub personal/OAuth token detected.",
        "Revoke the token and inject it via GH_TOKEN or a CI secret.",
    ),
    (
        "github_fine_grained_pat",
        re.compile(r"\bgithub_" + r"pat_[A-Za-z0-9_]{22,}\b"),
        "Possible GitHub fine-grained token detected.",
        "Revoke the token and inject it via GH_TOKEN or a CI secret.",
    ),
    (
        "gitlab_pat",
        re.compile(r"\bgl" + r"pat-[A-Za-z0-9_-]{20,}\b"),
        "Possible GitLab personal access token detected.",
        "Revoke the token and load it from CI/CD variables.",
    ),
    (
        "google_api_key",
        re.compile(r"\bAI" + r"zaSy[A-Za-z0-9_-]{30,}\b"),
        "Possible Google API key detected.",
        "Revoke the key and load it from environment variables.",
    ),
    (
        "huggingface_token",
        re.compile(r"\bhf" + r"_[A-Za-z0-9]{20,}\b"),
        "Possible HuggingFace token detected.",
        "Revoke the token and pass it via HF_TOKEN.",
    ),
    (
        "aws_access_key",
        re.compile(r"\bAK" + r"IA[0-9A-Z]{16}\b"),
        "Possible AWS access key ID detected.",
        "Revoke the key in IAM and use short-lived credentials or environment variables.",
    ),
    (
        "slack_token",
        re.compile(r"\bxo" + r"x[baprs]-[A-Za-z0-9-]{10,}\b"),
        "Possible Slack token detected.",
        "Revoke the token and load it from a secret store.",
    ),
    (
        "private_key_header",
        _PRIVATE_KEY_HEADER_RE,
        "PEM private key header detected.",
        "Remove private key material from the repository and rotate the keypair.",
    ),
)


def _silent_subprocess_kwargs() -> dict[str, Any]:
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


def _is_placeholder_user(username: str) -> bool:
    if username.startswith("<") and username.endswith(">") and len(username) > 2:
        return True
    return username.strip("<>").lower() in _PLACEHOLDER_USERS


def _redact_match(value: str) -> str:
    if len(value) <= 10:
        return "<redacted>"
    return f"{value[:6]}...{value[-4:]}"


def _resolve_default_max_blob_mb(repo_root: Path) -> float:
    cfg_path = repo_root / "fractalpus.config.json"
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            val = raw.get("safety_rails", {}).get("max_staged_blob_mb")
            if isinstance(val, (int, float)) and val > 0:
                return float(val)
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    return DEFAULT_MAX_BLOB_MB


def _collect_repo_files(repo_root: Path) -> list[Path]:
    """Return candidate repository files, skipping ``.git`` internals."""
    git_marker = repo_root / ".git"
    if git_marker.exists():
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                capture_output=True,
                check=False,
                timeout=10,
                **_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0:
                files: list[Path] = []
                for raw_entry in proc.stdout.split(b"\x00"):
                    if not raw_entry:
                        continue
                    rel_text = raw_entry.decode("utf-8", errors="surrogateescape")
                    rel_parts = Path(rel_text).parts
                    if ".git" in rel_parts:
                        continue
                    full_path = repo_root / rel_text
                    if full_path.is_file():
                        files.append(full_path)
                return sorted(set(files))
        except (OSError, subprocess.SubprocessError):
            pass

    discovered: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _FALLBACK_EXCLUDE_DIRS)
        for name in sorted(filenames):
            candidate = Path(dirpath) / name
            if candidate.is_file():
                discovered.append(candidate)
    return discovered


_FILE_PREFILTER_RE = re.compile(
    r"(?:"
    + _USERS_SEG
    + r"|"
    + _HOME_SEG
    + r"|\bsk-|\bgh[pousr]_|\bgithub_pat_|\bglpat-|\bAIzaSy|\bhf_|\bAKIA|\bxox[baprs]-|PRIVATE KEY)",
    re.IGNORECASE,
)


def _scan_text_lines(rel_path: str, text: str) -> list[dict[str, Any]]:
    if not _FILE_PREFILTER_RE.search(text):
        return []
    findings: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not _FILE_PREFILTER_RE.search(line):
            continue
        for rule_id, pattern, message, hint in _PATH_RULES:
            for match in pattern.finditer(line):
                user = match.group(1) if match.lastindex else ""
                if user and _is_placeholder_user(user):
                    continue
                findings.append(
                    {
                        "rule": rule_id,
                        "severity": "error",
                        "path": rel_path,
                        "line": line_no,
                        "location": f"{rel_path}:{line_no}",
                        "match": _redact_match(match.group(0)),
                        "message": message,
                        "hint": hint,
                    }
                )
        for rule_id, pattern, message, hint in _SECRET_RULES:
            for match in pattern.finditer(line):
                findings.append(
                    {
                        "rule": rule_id,
                        "severity": "error",
                        "path": rel_path,
                        "line": line_no,
                        "location": f"{rel_path}:{line_no}",
                        "match": _redact_match(match.group(0)),
                        "message": message,
                        "hint": hint,
                    }
                )
    return findings


def _check_pqc_readiness(repo_root: Path) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    try:
        from fractalpus.security.pqc_crypto import get_pqc_status

        status = get_pqc_status()
        default_alg = str(status.get("default_alg", ""))
        builtin_algs = list(status.get("builtin_algs", []))
        strict_default = bool(status.get("pqc_strict_default", False))
        if builtin_algs and strict_default:
            checks.append(
                {
                    "check": "pqc_runtime",
                    "status": "pass",
                    "path": None,
                    "line": None,
                    "location": None,
                    "message": f"PQC runtime ready (default={default_alg}, pqc_strict_default=True).",
                    "hint": "",
                }
            )
        else:
            checks.append(
                {
                    "check": "pqc_runtime",
                    "status": "warn",
                    "path": None,
                    "line": None,
                    "location": None,
                    "message": "PQC runtime reported missing built-in algorithms or disabled pqc_strict default.",
                    "hint": "Verify fractalpus.security.pqc_crypto exposes FIPS 205 built-in algorithms.",
                }
            )
    except Exception as exc:  # noqa: BLE001
        checks.append(
            {
                "check": "pqc_runtime",
                "status": "warn",
                "path": None,
                "line": None,
                "location": None,
                "message": f"Could not inspect PQC runtime status: {type(exc).__name__}: {exc}",
                "hint": "Ensure fractalpus.security.pqc_crypto is importable.",
            }
        )

    sha384_candidates = [repo_root / "SHA384SUMS.txt", repo_root / "dist" / "SHA384SUMS.txt"]
    sha256_candidates = [repo_root / "SHA256SUMS.txt", repo_root / "dist" / "SHA256SUMS.txt"]
    found_sha384 = next((p for p in sha384_candidates if p.is_file()), None)
    found_sha256 = next((p for p in sha256_candidates if p.is_file()), None)

    if found_sha384 is not None:
        rel = found_sha384.relative_to(repo_root).as_posix()
        checks.append(
            {
                "check": "checksum_manifest",
                "status": "pass",
                "path": rel,
                "line": None,
                "location": rel,
                "message": f"SHA-384 checksum manifest found at {rel}.",
                "hint": "",
            }
        )
    elif found_sha256 is not None:
        rel = found_sha256.relative_to(repo_root).as_posix()
        checks.append(
            {
                "check": "checksum_manifest",
                "status": "warn",
                "path": rel,
                "line": None,
                "location": rel,
                "message": f"Only legacy SHA-256 manifest found at {rel}; no SHA384SUMS.txt present.",
                "hint": "Generate SHA384SUMS.txt (e.g. via `fractalpus pqc-release-verify sign`).",
            }
        )
    else:
        checks.append(
            {
                "check": "checksum_manifest",
                "status": "warn",
                "path": None,
                "line": None,
                "location": None,
                "message": "No SHA384SUMS.txt checksum manifest found in repo root or dist/.",
                "hint": "Generate SHA384SUMS.txt before cutting a release.",
            }
        )

    envelope_candidates: list[Path] = []
    for base in (repo_root, repo_root / "dist"):
        if base.is_dir():
            envelope_candidates.extend(sorted(base.glob("*.sig.json")))
    if envelope_candidates:
        for env_path in envelope_candidates:
            rel = env_path.relative_to(repo_root).as_posix()
            try:
                doc = json.loads(env_path.read_text(encoding="utf-8"))
                version = str(doc.get("version", ""))
                alg = str(doc.get("alg", "")).strip().lower()
                if version != "2":
                    checks.append(
                        {
                            "check": "signature_envelope",
                            "status": "warn",
                            "path": rel,
                            "line": None,
                            "location": rel,
                            "message": f"Signature envelope {rel} has version={version!r} (expected '2').",
                            "hint": "Re-sign with `fractalpus pqc-release-verify sign` to emit SignatureEnvelopeV2.",
                        }
                    )
                elif alg in _DEPRECATED_PQC_ALGS or not alg:
                    checks.append(
                        {
                            "check": "signature_envelope",
                            "status": "warn",
                            "path": rel,
                            "line": None,
                            "location": rel,
                            "message": f"Signature envelope {rel} uses deprecated or missing algorithm {alg!r}.",
                            "hint": "Re-sign using slh-dsa-shake-256f via `fractalpus pqc-release-verify sign`.",
                        }
                    )
                else:
                    checks.append(
                        {
                            "check": "signature_envelope",
                            "status": "pass",
                            "path": rel,
                            "line": None,
                            "location": rel,
                            "message": f"SignatureEnvelopeV2 found at {rel} (alg={alg}).",
                            "hint": "",
                        }
                    )
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                checks.append(
                    {
                        "check": "signature_envelope",
                        "status": "warn",
                        "path": rel,
                        "line": None,
                        "location": rel,
                        "message": f"Could not parse signature envelope {rel}: {exc}",
                        "hint": "Regenerate a valid SignatureEnvelopeV2 JSON file.",
                    }
                )
    else:
        checks.append(
            {
                "check": "signature_envelope",
                "status": "warn",
                "path": None,
                "line": None,
                "location": None,
                "message": "No PQC signature envelope (*.sig.json) found in repo root or dist/.",
                "hint": "Sign release manifests with `fractalpus pqc-release-verify sign`.",
            }
        )

    return checks


def run_audit_repo(
    repo_root: str | Path,
    *,
    strict: bool = False,
    max_blob_mb: float | None = None,
) -> dict[str, Any]:
    """Run local Bucket-A public hygiene and PQC readiness checks on ``repo_root``."""
    started = time.perf_counter()
    root = Path(repo_root).expanduser().resolve()
    effective_max_mb = (
        float(max_blob_mb) if max_blob_mb is not None else _resolve_default_max_blob_mb(root)
    )
    max_blob_bytes = int(effective_max_mb * _MB_BYTES)

    hygiene_findings: list[dict[str, Any]] = []
    files_scanned = 0
    files_skipped_binary = 0

    for file_path in _collect_repo_files(root):
        try:
            rel_path = file_path.relative_to(root).as_posix()
        except ValueError:
            rel_path = file_path.as_posix()

        try:
            size_bytes = file_path.stat().st_size
        except OSError:
            continue

        if size_bytes > max_blob_bytes:
            size_mb = round(size_bytes / _MB_BYTES, 2)
            hygiene_findings.append(
                {
                    "rule": "oversized_blob",
                    "severity": "error",
                    "path": rel_path,
                    "line": 0,
                    "location": rel_path,
                    "match": f"{size_mb} MB",
                    "message": f"File size {size_mb} MB exceeds limit of {effective_max_mb} MB.",
                    "hint": "Remove the large file from git or store it via Git LFS / external artifact storage.",
                }
            )
            files_scanned += 1
            continue

        if file_path.suffix.lower() in _BINARY_EXTENSIONS:
            files_skipped_binary += 1
            continue

        try:
            with file_path.open("rb") as fh:
                head = fh.read(_BINARY_SNIFF_BYTES)
                if b"\x00" in head:
                    files_skipped_binary += 1
                    continue
                tail = fh.read()
            raw_bytes = head + tail
        except OSError:
            continue

        text = raw_bytes.decode("utf-8", errors="replace")
        files_scanned += 1
        hygiene_findings.extend(_scan_text_lines(rel_path, text))

    pqc_checks = _check_pqc_readiness(root)
    pqc_pass = sum(1 for c in pqc_checks if c["status"] == "pass")
    pqc_warn = sum(1 for c in pqc_checks if c["status"] == "warn")
    pqc_error = sum(1 for c in pqc_checks if c["status"] == "error")

    ok = len(hygiene_findings) == 0 and pqc_error == 0 and (not strict or pqc_warn == 0)
    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)

    return {
        "ok": ok,
        "repo_root": str(root),
        "strict": strict,
        "elapsed_ms": elapsed_ms,
        "hygiene_findings": hygiene_findings,
        "pqc_checks": pqc_checks,
        "summary": {
            "files_scanned": files_scanned,
            "files_skipped_binary": files_skipped_binary,
            "hygiene_count": len(hygiene_findings),
            "pqc_pass_count": pqc_pass,
            "pqc_warn_count": pqc_warn,
            "pqc_error_count": pqc_error,
            "max_blob_mb": effective_max_mb,
            "strict": strict,
        },
    }


def _emit_human(report: dict[str, Any]) -> None:
    summary = report["summary"]
    status = "OK" if report["ok"] else "FAIL"
    print(
        f"audit-repo [{status}] ({report['elapsed_ms']} ms): "
        f"files={summary['files_scanned']} skipped_binary={summary['files_skipped_binary']} "
        f"hygiene={summary['hygiene_count']} pqc_warn={summary['pqc_warn_count']} "
        f"pqc_error={summary['pqc_error_count']}"
    )
    for finding in report["hygiene_findings"]:
        print(f"  [ERROR] {finding['location']} ({finding['rule']}): {finding['message']}")
        print(f"          hint: {finding['hint']}")
    for check in report["pqc_checks"]:
        tag = check["status"].upper()
        loc = f" {check['location']}" if check.get("location") else ""
        print(f"  [PQC:{tag}]{loc} ({check['check']}): {check['message']}")
        if check.get("hint"):
            print(f"          hint: {check['hint']}")


def register_parser(subparsers: Any) -> Any:
    """Register the ``audit-repo`` CLI subcommand parser."""
    parser = subparsers.add_parser(
        "audit-repo",
        help="Run fast local pre-push Bucket-A public hygiene and PQC readiness checks.",
    )
    parser.add_argument(
        "--path",
        default=".",
        help="Path to the repository root to audit (default: current directory).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Escalate PQC readiness warnings to exit code 1.",
    )
    parser.add_argument(
        "--max-blob-mb",
        type=float,
        default=None,
        help="Override maximum allowed file size in MB (default: safety_rails.max_staged_blob_mb or 50).",
    )
    parser.set_defaults(func=cmd_audit_repo)
    return parser


def cmd_audit_repo(args: Any) -> int:
    """Execute the ``audit-repo`` CLI command."""
    as_json = bool(getattr(args, "json_output", False))
    strict = bool(getattr(args, "strict", False))
    raw_path = getattr(args, "path", ".")
    max_blob_mb = getattr(args, "max_blob_mb", None)

    target = Path(raw_path).expanduser()
    if not target.exists() or not target.is_dir():
        err = {"ok": False, "error": f"Repository path does not exist or is not a directory: {raw_path}"}
        if as_json:
            print(json.dumps(err, indent=2))
        else:
            print(err["error"], file=sys.stderr)
        return 2

    if max_blob_mb is not None and max_blob_mb <= 0:
        err = {"ok": False, "error": f"--max-blob-mb must be positive, got {max_blob_mb}"}
        if as_json:
            print(json.dumps(err, indent=2))
        else:
            print(err["error"], file=sys.stderr)
        return 2

    report = run_audit_repo(target, strict=strict, max_blob_mb=max_blob_mb)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        _emit_human(report)
    return 0 if report["ok"] else 1


COMMAND_SPEC = CommandSpec(
    name="audit-repo",
    help="Run fast local pre-push Bucket-A public hygiene and PQC readiness checks.",
    register_parser=register_parser,
    handler=cmd_audit_repo,
    group="security",
)
