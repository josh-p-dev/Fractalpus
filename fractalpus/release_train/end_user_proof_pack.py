# cli-only-intentional: reason=p0-zero-flash-touched-legacy expiry=2027-06-30
"""Downstream end-user zero-touch release proof pack & clean-room acceptance report.

Implements Issue #4958: generates a signed, auditable proof pack verifying CLI,
SmartScript Depot contract, native runtime availability, and zero source-tree or
author-local path leakage.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.release_train.receipts import _atomic_write_json
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

DEFAULT_OUTPUT_DIR = Path(".ops") / "receipts" / "end_user_proof"
SCHEMA_VERSION = "1.0"
SMARTSCRIPT_DEPOT_CONTRACT_VERSION = "0.4.0"

_SIGNATURE_EXCLUDED_KEYS = frozenset(
    {"signature_sha256", "json_report_path", "markdown_report_path"}
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_EXCERPT_LIMIT = 1000

_DEFAULT_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("repo_path_d_fractalpus", re.compile(r"[dD]:[/\\][fF]ractalpus")),
    ("windows_user_profile", re.compile(r"[cC]:[/\\][uU]sers[/\\][^/\\\s\"']+")),
    ("macos_user_home", re.compile(r"/Users/[^/\s\"']+/")),
    ("linux_user_home", re.compile(r"/home/[^/\s\"']+/")),
)


@dataclass
class CommandReceipt:
    """Receipt for a single executed command during proof-pack generation."""

    name: str
    argv: list[str]
    cwd: str
    returncode: int
    duration_ms: float
    stdout_excerpt: str
    stderr_excerpt: str
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "argv": list(self.argv),
            "cwd": self.cwd,
            "returncode": self.returncode,
            "duration_ms": self.duration_ms,
            "stdout_excerpt": self.stdout_excerpt,
            "stderr_excerpt": self.stderr_excerpt,
            "sha256": self.sha256,
        }


@dataclass
class LeakageFinding:
    """A single source-tree or author-local path leakage finding."""

    source: str
    pattern: str
    excerpt: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "pattern": self.pattern,
            "excerpt": self.excerpt,
        }


@dataclass
class EndUserProofReport:
    """Signed end-user proof pack acceptance report."""

    schema_version: str
    generated_utc: str
    overall_passed: bool
    mode: str
    sterile_repo_dir: str
    wheel_path: str | None
    checks: dict[str, dict[str, Any]]
    commands: list[CommandReceipt] = field(default_factory=list)
    leakage_findings: list[LeakageFinding] = field(default_factory=list)
    signature_sha256: str = ""
    json_report_path: str | None = None
    markdown_report_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_utc": self.generated_utc,
            "overall_passed": self.overall_passed,
            "mode": self.mode,
            "sterile_repo_dir": self.sterile_repo_dir,
            "wheel_path": self.wheel_path,
            "checks": self.checks,
            "commands": [cmd.to_dict() for cmd in self.commands],
            "leakage_findings": [f.to_dict() for f in self.leakage_findings],
            "signature_sha256": self.signature_sha256,
            "json_report_path": self.json_report_path,
            "markdown_report_path": self.markdown_report_path,
        }


def compute_report_signature(payload: dict[str, Any]) -> str:
    """Return 64-char lowercase hex SHA-256 of canonical JSON payload."""
    filtered = {k: v for k, v in payload.items() if k not in _SIGNATURE_EXCLUDED_KEYS}
    canonical = json.dumps(filtered, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(canonical).hexdigest()


def verify_end_user_proof_report(
    report_or_path: dict[str, Any] | str | Path,
) -> tuple[bool, str]:
    """Fail-closed verification of an end-user proof report's SHA-256 signature."""
    if isinstance(report_or_path, (str, Path)):
        path = Path(report_or_path)
        if not path.is_file():
            return False, "report_file_not_found"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return False, "report_invalid_json"
    elif isinstance(report_or_path, dict):
        data = report_or_path
    else:
        return False, "report_invalid_type"

    if not isinstance(data, dict):
        return False, "report_not_object"

    provided = data.get("signature_sha256")
    if not isinstance(provided, str) or not _HEX64_RE.match(provided):
        return False, "signature_missing_or_malformed"

    expected = compute_report_signature(data)
    if not hmac.compare_digest(provided, expected):
        return False, "signature_mismatch"

    return True, "ok"


def _strip_allowed_prefixes(text: str, allowed_prefixes: Sequence[str]) -> str:
    """Remove normalized allowed prefixes (case-insensitive) from ``text``."""
    result = text
    for prefix in allowed_prefixes:
        if not prefix:
            continue
        norm_bs = prefix.replace("/", "\\").rstrip("\\")
        norm_fs = prefix.replace("\\", "/").rstrip("/")
        for variant in {prefix, norm_bs, norm_fs}:
            if not variant:
                continue
            pattern = re.compile(re.escape(variant), re.IGNORECASE)
            result = pattern.sub("<ALLOWED_PREFIX>", result)
    return result


def scan_for_source_tree_leakage(
    artifacts: dict[str, str],
    *,
    allowed_prefixes: Sequence[str] | None = None,
    extra_forbidden_patterns: Sequence[str] | None = None,
) -> list[LeakageFinding]:
    """Scan ``artifacts`` for hardcoded source-tree or author-local paths."""
    prefixes = tuple(allowed_prefixes or ())
    patterns: list[tuple[str, re.Pattern[str]]] = list(_DEFAULT_FORBIDDEN_PATTERNS)
    if extra_forbidden_patterns:
        for idx, raw in enumerate(extra_forbidden_patterns):
            patterns.append((f"extra_pattern_{idx}", re.compile(re.escape(raw), re.IGNORECASE)))

    findings: list[LeakageFinding] = []
    for source, text in artifacts.items():
        if not isinstance(text, str) or not text:
            continue
        cleaned = _strip_allowed_prefixes(text, prefixes)
        for name, compiled in patterns:
            match = compiled.search(cleaned)
            if match:
                start = max(0, match.start() - 20)
                end = min(len(cleaned), match.end() + 20)
                excerpt = cleaned[start:end].replace("\n", " ").replace("\r", " ")
                findings.append(
                    LeakageFinding(
                        source=source,
                        pattern=name,
                        excerpt=excerpt,
                    )
                )
    return findings


def render_markdown_report(report: dict[str, Any]) -> str:
    """Render a concise Markdown acceptance report from ``report`` dict."""
    lines: list[str] = [
        "# End-User Zero-Touch Proof Pack Report",
        "",
        f"- **Schema Version:** `{report.get('schema_version', '')}`",
        f"- **Generated (UTC):** `{report.get('generated_utc', '')}`",
        f"- **Mode:** `{report.get('mode', '')}`",
        f"- **Overall Passed:** `{report.get('overall_passed', False)}`",
        f"- **Sterile Repo Dir:** `{report.get('sterile_repo_dir', '')}`",
        f"- **Wheel Path:** `{report.get('wheel_path') or 'none'}`",
        f"- **SHA-256 Signature:** `{report.get('signature_sha256', '')}`",
        "",
        "## Checks",
        "",
        "| Check | Passed | Detail |",
        "| --- | --- | --- |",
    ]
    checks = report.get("checks") or {}
    if isinstance(checks, dict):
        for name, info in checks.items():
            if isinstance(info, dict):
                passed = info.get("passed", False)
                detail = str(info.get("detail", "")).replace("|", "\\|")
            else:
                passed = bool(info)
                detail = ""
            lines.append(f"| `{name}` | `{passed}` | {detail} |")

    lines.extend(["", "## Command Receipts", ""])
    commands = report.get("commands") or []
    if commands:
        lines.extend(
            [
                "| Name | Return Code | Duration (ms) | SHA-256 |",
                "| --- | --- | --- | --- |",
            ]
        )
        for cmd in commands:
            if isinstance(cmd, dict):
                lines.append(
                    f"| `{cmd.get('name', '')}` | `{cmd.get('returncode', '')}` "
                    f"| `{cmd.get('duration_ms', 0)}` | `{str(cmd.get('sha256', ''))[:16]}...` |"
                )
    else:
        lines.append("_No commands recorded._")

    lines.extend(["", "## Leakage Findings", ""])
    findings = report.get("leakage_findings") or []
    if findings:
        for finding in findings:
            if isinstance(finding, dict):
                lines.append(
                    f"- **`{finding.get('source', '')}`** (`{finding.get('pattern', '')}`): "
                    f"`{finding.get('excerpt', '')}`"
                )
    else:
        lines.append("No source-tree or author-local path leakage detected.")

    lines.append("")
    return "\n".join(lines)


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _invoke_runner(
    runner: Callable[..., Any],
    argv: list[str],
    *,
    cwd: Path,
    timeout: int,
) -> Any:
    try:
        return runner(argv, cwd=cwd, timeout=timeout)
    except TypeError:
        return runner(argv)


def _run_command(
    name: str,
    argv: list[str],
    *,
    cwd: Path,
    runner: Callable[..., Any] | None,
    timeout_seconds: int,
) -> tuple[CommandReceipt, str, str]:
    start = time.monotonic()
    stdout = ""
    stderr = ""
    returncode = 127

    try:
        if runner is not None:
            proc = _invoke_runner(runner, argv, cwd=cwd, timeout=timeout_seconds)
        else:
            proc = subprocess.run(
                argv,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        returncode = int(getattr(proc, "returncode", 1))
        stdout = str(getattr(proc, "stdout", "") or "")
        stderr = str(getattr(proc, "stderr", "") or "")
    except FileNotFoundError as exc:
        returncode = 127
        stderr = f"command_not_found: {exc}"
    except subprocess.TimeoutExpired as exc:
        returncode = 124
        stdout = str(getattr(exc, "stdout", "") or "")
        stderr = f"timeout_expired: {exc}"
    except Exception as exc:  # noqa: BLE001  # pragma: no cover - defensive fail-closed
        returncode = 1
        stderr = f"{type(exc).__name__}: {exc}"

    duration_ms = round((time.monotonic() - start) * 1000.0, 2)
    digest_payload = json.dumps(
        {
            "name": name,
            "argv": argv,
            "cwd": str(cwd),
            "returncode": returncode,
            "stdout": stdout,
            "stderr": stderr,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(digest_payload).hexdigest()

    receipt = CommandReceipt(
        name=name,
        argv=list(argv),
        cwd=str(cwd),
        returncode=returncode,
        duration_ms=duration_ms,
        stdout_excerpt=stdout[:_EXCERPT_LIMIT],
        stderr_excerpt=stderr[:_EXCERPT_LIMIT],
        sha256=digest,
    )
    return receipt, stdout, stderr


def generate_cyclonedx_sbom(
    version: str,
    *,
    artifacts: Sequence[Path | str] = (),
    toolchain_versions: dict[str, str] | None = None,
    repo: str = "",
) -> dict[str, Any]:
    """Generate a deterministic CycloneDX 1.5 JSON SBOM using pure stdlib."""
    properties: list[dict[str, str]] = [
        {"name": "fractalpus:runtime_dependencies", "value": "[]"},
    ]
    if toolchain_versions:
        for key in sorted(toolchain_versions):
            properties.append(
                {
                    "name": f"fractalpus:toolchain:{key}",
                    "value": str(toolchain_versions[key]),
                }
            )

    components: list[dict[str, Any]] = []
    for item in sorted((Path(a) for a in artifacts), key=lambda p: p.name):
        comp: dict[str, Any] = {
            "name": item.name,
            "type": "file",
            "version": version,
        }
        if item.is_file():
            data = item.read_bytes()
            comp["hashes"] = [
                {"alg": "SHA-256", "content": hashlib.sha256(data).hexdigest().lower()},
                {"alg": "SHA-384", "content": hashlib.sha384(data).hexdigest().lower()},
            ]
        components.append(comp)

    return {
        "$schema": "http://cyclonedx.org/schema/bom-1.5.schema.json",
        "bomFormat": "CycloneDX",
        "components": components,
        "dependencies": [{"dependsOn": [], "ref": f"fractalpus@{version}"}],
        "metadata": {
            "component": {
                "bom-ref": f"fractalpus@{version}",
                "description": "Fractalpus zero-dependency Python package and native binaries",
                "name": "fractalpus",
                "properties": properties,
                "purl": f"pkg:pypi/fractalpus@{version}",
                "type": "application",
                "version": version,
            },
            "tools": [
                {
                    "name": "fractalpus-stdlib-sbom-generator",
                    "vendor": repo or "josh-p-dev/Fractalpus",
                    "version": version,
                }
            ],
        },
        "specVersion": "1.5",
        "version": 1,
    }


def validate_supply_chain_companions(
    dist_dir: Path | str,
    *,
    version: str | None = None,
    artifacts: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Fail-closed validation for CycloneDX SBOM (.cdx.json) and Sigstore (.sigstore.json) companions."""
    root = Path(dist_dir)
    if not root.is_dir():
        missing_name = f"fractalpus-{version}.cdx.json" if version else "fractalpus-*.cdx.json"
        return {
            "passed": False,
            "sbom_files": [],
            "sigstore_bundles": [],
            "sha256sums_present": False,
            "sha384sums_present": False,
            "missing": [missing_name],
            "detail": f"missing supply-chain directory: {root} ({missing_name})",
        }

    sbom_files = sorted(p.name for p in root.glob("*.cdx.json") if p.is_file())
    sigstore_bundles = sorted(p.name for p in root.glob("*.sigstore.json") if p.is_file())
    missing: list[str] = []

    if version is not None:
        expected_sbom = f"fractalpus-{version}.cdx.json"
        if not (root / expected_sbom).is_file():
            missing.append(expected_sbom)
    elif not sbom_files:
        missing.append("fractalpus-<version>.cdx.json")

    if artifacts is not None:
        target_names = sorted(artifacts)
    else:
        target_names = sorted(
            p.name
            for p in root.iterdir()
            if p.is_file()
            and not p.name.endswith((".sigstore.json", "-provenance.json"))
            and p.name not in {"SHA256SUMS.txt", "SHA384SUMS"}
        )

    for name in target_names:
        bundle_name = f"{name}.sigstore.json"
        if not (root / bundle_name).is_file():
            missing.append(bundle_name)

    passed = len(missing) == 0
    return {
        "passed": passed,
        "sbom_files": sbom_files,
        "sigstore_bundles": sigstore_bundles,
        "sha256sums_present": (root / "SHA256SUMS.txt").is_file(),
        "sha384sums_present": (root / "SHA384SUMS").is_file(),
        "missing": missing,
        "detail": (
            "ok"
            if passed
            else f"missing supply-chain artifact(s): {', '.join(missing)}"
        ),
    }


def run_end_user_proof_pack(
    *,
    output_dir: Path | str | None = None,
    wheel_path: Path | str | None = None,
    supply_chain_dir: Path | str | None = None,
    probe_only: bool = False,
    runner: Callable[..., Any] | None = None,
    timeout_seconds: int = 120,
) -> EndUserProofReport:
    """Execute the end-user proof pack and write signed JSON + Markdown reports."""
    out_dir = Path(output_dir) if output_dir is not None else DEFAULT_OUTPUT_DIR
    resolved_wheel = str(Path(wheel_path)) if wheel_path is not None else None
    mode = "probe_only" if probe_only else "full"
    generated_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()

    commands: list[CommandReceipt] = []
    artifacts: dict[str, str] = {}
    checks: dict[str, dict[str, Any]] = {}

    def _exec(name: str, argv: list[str], cwd: Path) -> CommandReceipt:
        receipt, stdout, stderr = _run_command(
            name,
            argv,
            cwd=cwd,
            runner=runner,
            timeout_seconds=timeout_seconds,
        )
        commands.append(receipt)
        if stdout:
            artifacts[f"{name}.stdout"] = stdout
        if stderr:
            artifacts[f"{name}.stderr"] = stderr
        return receipt

    with tempfile.TemporaryDirectory(prefix="fractalpus_end_user_proof_") as tmp_dir:
        sterile_dir = Path(tmp_dir)
        sterile_dir_str = str(sterile_dir)

        if not probe_only:
            _exec("git_init", ["git", "init"], sterile_dir)

        # 1. wheel_and_cli
        wheel_ok = True
        wheel_detail = "no_wheel_specified"
        if resolved_wheel is not None:
            wheel_file = Path(resolved_wheel)
            wheel_ok = wheel_file.is_file()
            wheel_detail = "wheel_exists" if wheel_ok else "wheel_not_found"

        if probe_only:
            ver_rc = _exec("cli_version", ["fractalpus", "--version"], sterile_dir)
            cli_ok = ver_rc.returncode == 0
            checks["wheel_and_cli"] = {
                "passed": bool(wheel_ok and cli_ok),
                "detail": f"probe_only; {wheel_detail}; version_rc={ver_rc.returncode}",
            }
        else:
            ver_rc = _exec("cli_version", ["fractalpus", "--version"], sterile_dir)
            doc_rc = _exec("cli_doctor", ["fractalpus", "doctor"], sterile_dir)
            sta_rc = _exec("cli_status", ["fractalpus", "status"], sterile_dir)
            cli_ok = (
                ver_rc.returncode == 0
                and doc_rc.returncode == 0
                and sta_rc.returncode == 0
            )
            checks["wheel_and_cli"] = {
                "passed": bool(wheel_ok and cli_ok),
                "detail": (
                    f"{wheel_detail}; version_rc={ver_rc.returncode}; "
                    f"doctor_rc={doc_rc.returncode}; status_rc={sta_rc.returncode}"
                ),
            }

        # 2. smartscript_depot
        ssd_rc = _exec("smartscript_depot", ["smartscript-depot", "--version"], sterile_dir)
        ssd_ok = ssd_rc.returncode == 0
        checks["smartscript_depot"] = {
            "passed": ssd_ok,
            "contract_version": SMARTSCRIPT_DEPOT_CONTRACT_VERSION,
            "detail": (
                f"available (contract {SMARTSCRIPT_DEPOT_CONTRACT_VERSION})"
                if ssd_ok
                else f"unavailable (rc={ssd_rc.returncode}, contract {SMARTSCRIPT_DEPOT_CONTRACT_VERSION})"
            ),
        }

        # 3. fractalpus_native
        native_rc = _exec("fractalpus_native", ["fractalpus-native", "--version"], sterile_dir)
        native_ok = native_rc.returncode == 0
        checks["fractalpus_native"] = {
            "passed": native_ok,
            "detail": (
                "available" if native_ok else f"unavailable (rc={native_rc.returncode})"
            ),
        }

        # 4. source_tree_leakage
        allowed = [sterile_dir_str, tempfile.gettempdir()]
        leakage_findings = scan_for_source_tree_leakage(
            artifacts, allowed_prefixes=allowed
        )
        leakage_ok = len(leakage_findings) == 0
        checks["source_tree_leakage"] = {
            "passed": leakage_ok,
            "detail": (
                "clean (0 findings)"
                if leakage_ok
                else f"{len(leakage_findings)} finding(s) detected"
            ),
        }

        if supply_chain_dir is not None:
            checks["supply_chain_companions"] = validate_supply_chain_companions(
                supply_chain_dir
            )

    sc_ok = (
        bool(checks["supply_chain_companions"]["passed"])
        if "supply_chain_companions" in checks
        else True
    )
    if probe_only:
        overall_passed = bool(
            checks["wheel_and_cli"]["passed"]
            and checks["source_tree_leakage"]["passed"]
            and sc_ok
        )
    else:
        overall_passed = bool(
            checks["wheel_and_cli"]["passed"]
            and checks["smartscript_depot"]["passed"]
            and checks["fractalpus_native"]["passed"]
            and checks["source_tree_leakage"]["passed"]
            and sc_ok
        )

    report = EndUserProofReport(
        schema_version=SCHEMA_VERSION,
        generated_utc=generated_utc,
        overall_passed=overall_passed,
        mode=mode,
        sterile_repo_dir=sterile_dir_str,
        wheel_path=resolved_wheel,
        checks=checks,
        commands=commands,
        leakage_findings=leakage_findings,
    )
    report.signature_sha256 = compute_report_signature(report.to_dict())

    json_path = out_dir / "end_user_proof_report.json"
    md_path = out_dir / "end_user_proof_report.md"
    report.json_report_path = str(json_path)
    report.markdown_report_path = str(md_path)

    payload = report.to_dict()
    _atomic_write_json(json_path, payload)
    _atomic_write_text(md_path, render_markdown_report(payload))

    return report
