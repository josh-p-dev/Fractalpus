"""Self-Healing GitHub Actions Bridge for downstream consumer repositories.

Pure-stdlib generator producing ready-to-drop-in ``.github/workflows/fractalpus-guard.yml``
with deterministic output, YAML sanity validation, and zero embedded secrets.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_WORKFLOW_REL_PATH = ".github/workflows/fractalpus-guard.yml"

_RAW_SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z\-_]{35}"),
    re.compile(r"sk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)

_BEARER_TOKEN_RE = re.compile(r"(?i)\b(authorization\s*:\s*bearer\s+)[A-Za-z0-9._\-+/=]{8,}")
_TOKEN_ASSIGN_RE = re.compile(
    r"(?i)\b((?:github_token|gh_token|api_key|secret_key|access_token|auth_token|password|token)\s*[:=]\s*['\"]?)"
    r"([A-Za-z0-9._\-+/=]{8,})(['\"]?)"
)
_WIN_HOST_PATH_RE = re.compile(r"[A-Za-z]:[\\/][Uu]sers[\\/][^\s\"',;:)>\]]+")
_POSIX_HOST_PATH_RE = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+(?:/[^\s\"',;:)>\]]*)?")
_CI_SEVERITY_ALIASES: dict[str, str] = {
    "p0": "critical",
    "crit": "critical",
    "critical": "critical",
    "sev0": "critical",
    "sev1": "critical",
    "p1": "high",
    "high": "high",
    "error": "high",
    "failure": "high",
    "failed": "high",
    "sev2": "high",
    "p2": "medium",
    "med": "medium",
    "medium": "medium",
    "warn": "medium",
    "warning": "medium",
    "sev3": "medium",
    "p3": "low",
    "low": "low",
    "info": "low",
}
_CI_SEVERITY_RANK: dict[str, int] = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}
_REPO_REL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.(?:py|json|jsonl|yml|yaml|toml|md|rs|ts|js)\b"
)

_SAFE_PYTHON_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)*(?:-[A-Za-z0-9.]+)?$")
_SAFE_INSTALL_SPEC_RE = re.compile(r"^[A-Za-z0-9._\-\[\],=<>!~+@:/]+$")
_WIN_DRIVE_RELATIVE_RE = re.compile(r"^[A-Za-z]:(?![\\/])")
_WIN_DRIVE_ABSOLUTE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _is_posix_host() -> bool:
    return os.name != "nt"
_YAML_MAPPING_RE = re.compile(r"^(?:[A-Za-z0-9_.\-]+|\"[^\"]+\"|'[^']+'):(?:\s+(.*)|\s*)$")
_YAML_BLOCK_SCALAR_RE = re.compile(r"^[|>][+-]?$")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _validate_yaml_structure_stdlib(content: str) -> list[str]:
    """Pure-stdlib YAML structural validator catching injected/mis-indented lines."""
    errors: list[str] = []
    for lineno, ch_line in enumerate(content.splitlines(), start=1):
        for ch in ch_line:
            code = ord(ch)
            if ch != "\t" and (code < 0x20 or code == 0x7F):
                errors.append(f"Line {lineno}: contains forbidden ASCII control character (0x{code:02x}).")
                break

    indent_stack: list[int] = [0]
    block_indent: int | None = None
    prev_was_scalar_mapping = False
    prev_indent = 0

    for lineno, raw_line in enumerate(content.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "\t" in raw_line[: len(raw_line) - len(raw_line.lstrip())]:
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" "))

        if block_indent is not None:
            if indent > block_indent:
                continue
            block_indent = None

        if prev_was_scalar_mapping and indent > prev_indent:
            errors.append(f"Line {lineno}: unexpected indentation under scalar mapping.")
            continue

        if indent > indent_stack[-1]:
            indent_stack.append(indent)
        elif indent < indent_stack[-1]:
            while indent_stack and indent_stack[-1] > indent:
                indent_stack.pop()
            if not indent_stack or indent_stack[-1] != indent:
                errors.append(f"Line {lineno}: mis-indented YAML line (indent={indent}).")
                continue

        if stripped.startswith("- ") or stripped == "-":
            if indent == 0:
                errors.append(f"Line {lineno}: invalid top-level list item.")
                continue
            item_body = stripped[2:].strip() if stripped.startswith("- ") else ""
            item_indent = indent + 2
            if not item_body:
                prev_was_scalar_mapping = False
                prev_indent = indent
                continue
            m_item = _YAML_MAPPING_RE.match(item_body)
            if m_item:
                val = (m_item.group(1) or "").strip()
                if _YAML_BLOCK_SCALAR_RE.match(val):
                    block_indent = indent
                    prev_was_scalar_mapping = False
                elif val == "":
                    prev_was_scalar_mapping = False
                else:
                    prev_was_scalar_mapping = True
                    prev_indent = item_indent
                if indent_stack[-1] < item_indent:
                    indent_stack.append(item_indent)
            else:
                prev_was_scalar_mapping = True
                prev_indent = item_indent
            continue

        m_map = _YAML_MAPPING_RE.match(stripped)
        if m_map:
            val = (m_map.group(1) or "").strip()
            if _YAML_BLOCK_SCALAR_RE.match(val):
                block_indent = indent
                prev_was_scalar_mapping = False
            elif val == "":
                prev_was_scalar_mapping = False
            else:
                prev_was_scalar_mapping = True
                prev_indent = indent
            continue

        if indent == 0:
            errors.append(f"Line {lineno}: invalid top-level YAML entry.")
        else:
            errors.append(f"Line {lineno}: unexpected non-mapping YAML line.")

    return errors


def _validate_workflow_config(cfg: WorkflowGenConfig) -> None:
    if _has_control_chars(cfg.workflow_name):
        raise ValueError("workflow_name must not contain newlines or null bytes.")
    if not cfg.workflow_name.strip():
        raise ValueError("workflow_name must not be empty.")
    if _has_control_chars(cfg.python_version) or not _SAFE_PYTHON_VERSION_RE.match(cfg.python_version):
        raise ValueError(f"Invalid python_version for workflow YAML: {cfg.python_version!r}.")
    if _has_control_chars(cfg.install_spec) or not _SAFE_INSTALL_SPEC_RE.match(cfg.install_spec):
        raise ValueError(f"Invalid install_spec for workflow YAML: {cfg.install_spec!r}.")
    for stack in cfg.stacks:
        if _has_control_chars(str(stack)):
            raise ValueError(f"Stack entry must not contain newlines or null bytes: {stack!r}.")


def _format_yaml_scalar(value: str) -> str:
    """Quote a YAML scalar only when needed to prevent YAML syntax breakage."""
    needs_quote = (
        ": " in value
        or value.endswith(":")
        or " #" in value
        or value.startswith(("#", '"', "'", "[", "]", "{", "}", "!", "*", "|", ">", "%", "@", "`"))
    )
    return json.dumps(value) if needs_quote else value


@dataclass(frozen=True)
class WorkflowGenConfig:
    """Configuration for generating a Fractalpus GitHub Actions guard workflow."""

    python_version: str = "3.11"
    stacks: tuple[str, ...] = field(default_factory=lambda: ("python",))
    enable_self_heal: bool = True
    fail_on_warn: bool = False
    install_spec: str = "fractalpus"
    workflow_name: str = "Fractalpus Guard & Self-Healing Triage"
    verify_proof_capsules: bool = False


def generate_gh_actions_workflow(config: WorkflowGenConfig | None = None) -> str:
    """Generate a deterministic, ready-to-drop-in GitHub Actions YAML workflow."""
    cfg = config or WorkflowGenConfig()
    _validate_workflow_config(cfg)
    strict_flag = " --strict" if cfg.fail_on_warn else ""
    stacks_comment = ", ".join(cfg.stacks) if cfg.stacks else "python"

    lines: list[str] = [
        f"name: {_format_yaml_scalar(cfg.workflow_name)}",
        "",
        f"# Generated by Fractalpus GitHub Actions Bridge (stacks: {stacks_comment})",
        "on:",
        "  pull_request:",
        "    branches: [main]",
        "  push:",
        "    branches: [main]",
    ]
    if cfg.enable_self_heal:
        lines.extend(
            [
                "  workflow_run:",
                '    workflows: ["CI"]',
                "    types: [completed]",
            ]
        )

    lines.extend(
        [
            "",
            "permissions:",
            "  contents: read",
            "  pull-requests: write",
            "",
            "jobs:",
            "  fractalpus-guard:",
            "    name: Organism Doctor, Capabilities & Hygiene Guard",
            "    runs-on: ubuntu-latest",
            "    env:",
            "      JEV_API_KEY: ${{ secrets.JEV_API_KEY }}",
            "    steps:",
            "      - name: Checkout repository",
            "        uses: actions/checkout@v4",
            "        with:",
            "          fetch-depth: 0",
            "",
            "      - name: Set up Python",
            "        uses: actions/setup-python@v5",
            "        with:",
            f'          python-version: "{cfg.python_version}"',
            "",
            "      - name: Install Fractalpus",
            "        run: |",
            "          python -m pip install --upgrade pip",
            f"          pip install {cfg.install_spec}",
            "",
            "      - name: Run Fractalpus Doctor (JSON)",
            "        run: |",
            f"          fractalpus doctor --json{strict_flag} > fractalpus-doctor.json",
            "",
            "      - name: Run Fractalpus Capabilities Discovery",
            "        run: |",
            "          fractalpus capabilities",
            "",
            "      - name: Run Anti-Theater Guard",
            "        run: |",
            "          if [ -f scripts/anti_theater_guard.py ]; then",
            "            python scripts/anti_theater_guard.py --diff origin/main",
            "          else",
            '            echo "anti_theater_guard.py not present in consumer repo; skipping local script"',
            "          fi",
            "",
            "      - name: Run Public Hygiene Check",
            "        run: |",
            "          if [ -f scripts/check_public_hygiene.py ]; then",
            "            python scripts/check_public_hygiene.py",
            "          else",
            '            echo "check_public_hygiene.py not present in consumer repo; skipping local script"',
            "          fi",
        ]
    )

    if cfg.verify_proof_capsules:
        lines.extend(
            [
                "",
                "      - name: Verify Proof-Carrying Capsules, Cartridges & Release SHA256SUMS",
                "        run: |",
                "          set -euo pipefail",
                "          if [ -f SHA256SUMS.txt ]; then",
                "            sha256sum -c SHA256SUMS.txt",
                "          fi",
                "          while IFS= read -r -d '' bundle; do",
                '            python -B -m fractalpus.cartridges verify "$bundle" --max-ms 50',
                "          done < <(find . -maxdepth 4 -type f -name '*.fractalpus-cartridge.json' -print0 | sort -z)",
                "          python -B -c \"import json, pathlib, sys; from fractalpus.federated_tablets import verify_downstream_activation_gate; paths = sorted(set(list(pathlib.Path('.').glob('release-proof-capsule*.json')) + list(pathlib.Path('.ops/proof_capsules').glob('*.json')))); failed = [str(p) for p in paths if not (lambda r: bool(r.get('allowed', False)) if isinstance(r, dict) else bool(getattr(r, 'allowed', False)))(verify_downstream_activation_gate(json.loads(p.read_text(encoding='utf-8'))))]; sys.exit(1 if failed else 0)\"",
            ]
        )

    lines.extend(
        [
            "",
            "      - name: Upload Doctor Report Artifact",
            "        if: always()",
            "        uses: actions/upload-artifact@v4",
            "        with:",
            "          name: fractalpus-doctor-report",
            "          path: fractalpus-doctor.json",
            "          if-no-files-found: ignore",
        ]
    )

    if cfg.enable_self_heal:
        lines.extend(
            [
                "",
                "  self-healing-triage:",
                "    name: Self-Healing CI Failure Triage",
                "    runs-on: ubuntu-latest",
                "    needs: [fractalpus-guard]",
                "    if: always() && (needs.fractalpus-guard.result == 'failure' || github.event.workflow_run.conclusion == 'failure')",
                "    env:",
                "      JEV_API_KEY: ${{ secrets.JEV_API_KEY }}",
                "    steps:",
                "      - name: Checkout repository",
                "        uses: actions/checkout@v4",
                "",
                "      - name: Set up Python",
                "        uses: actions/setup-python@v5",
                "        with:",
                f'          python-version: "{cfg.python_version}"',
                "",
                "      - name: Install Fractalpus",
                "        run: |",
                "          python -m pip install --upgrade pip",
                f"          pip install {cfg.install_spec}",
                "",
                "      - name: Diagnose Isolated Failure & Emit Triage Report",
                "        run: |",
                "          fractalpus mcp call fractalpus_vitals --args-json '{\"fast_local_only\": true}' > triage-vitals.json || true",
                "          fractalpus mcp call fractalpus_architect_scan --args-json '{\"top_n\": 5}' > triage-hotspots.json || true",
                "          python -c \"import json, pathlib; report={'status': 'triaged', 'jev_configured': bool(__import__('os').environ.get('JEV_API_KEY'))}; pathlib.Path('triage-report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')\"",
                "",
                "      - name: Upload Self-Healing Triage Report",
                "        if: always()",
                "        uses: actions/upload-artifact@v4",
                "        with:",
                "          name: fractalpus-self-healing-triage",
                "          path: |",
                "            triage-report.json",
                "            triage-vitals.json",
                "            triage-hotspots.json",
                "          if-no-files-found: ignore",
            ]
        )

    return "\n".join(lines) + "\n"


def validate_workflow_yaml(content: str) -> dict[str, Any]:
    """Pure-stdlib YAML sanity & secret-hygiene validator for generated workflows."""
    errors: list[str] = []
    if not content or not content.strip():
        errors.append("Workflow YAML is empty.")
        return {"valid": False, "errors": errors}

    if "\t" in content:
        errors.append("Workflow YAML contains forbidden tab indentation.")

    for required_key in ("name:", "on:", "jobs:"):
        if not re.search(rf"(?m)^{re.escape(required_key)}", content):
            errors.append(f"Missing top-level YAML key '{required_key}'.")

    for pattern in _RAW_SECRET_PATTERNS:
        if pattern.search(content):
            errors.append("Detected potential raw secret literal in workflow YAML.")

    errors.extend(_validate_yaml_structure_stdlib(content))

    # Optional PyYAML parse if installed, without requiring it.
    parsed_with_pyyaml = False
    yaml_mod: Any = None
    try:
        import yaml  # type: ignore[import-untyped]

        yaml_mod = yaml
    except ImportError:
        yaml_mod = None
    if yaml_mod is not None:
        try:
            parsed = yaml_mod.safe_load(content)
            parsed_with_pyyaml = True
            if not isinstance(parsed, dict) or "jobs" not in parsed:
                errors.append("PyYAML parse did not produce a valid workflow mapping with 'jobs'.")
        except (yaml_mod.YAMLError, ValueError, TypeError) as exc:
            errors.append(f"PyYAML parse error: {exc}")

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "parsed_with_pyyaml": parsed_with_pyyaml,
    }


def write_gh_actions_workflow(
    repo_root: str | Path,
    *,
    out_path: str | Path | None = None,
    config: WorkflowGenConfig | None = None,
) -> dict[str, Any]:
    """Generate, validate, and write the GitHub Actions workflow to disk."""
    root = Path(repo_root).resolve()
    if out_path is None:
        target = (root / DEFAULT_WORKFLOW_REL_PATH).resolve()
    else:
        raw_out = str(out_path)
        if not raw_out.strip():
            raise ValueError("Invalid out_path: empty path rejected.")
        if "\x00" in raw_out:
            raise ValueError("Invalid out_path: null byte rejected.")
        if _WIN_DRIVE_RELATIVE_RE.match(raw_out):
            raise ValueError(f"Invalid out_path: drive-relative path rejected '{raw_out}'.")
        if raw_out.startswith(("\\\\", "//")):
            raise ValueError(f"Invalid out_path: UNC/network path rejected '{raw_out}'.")
        is_posix = _is_posix_host()
        if is_posix and _WIN_DRIVE_ABSOLUTE_RE.match(raw_out):
            raise ValueError(
                f"Invalid out_path: Windows drive path rejected on POSIX '{raw_out}'."
            )
        posix_raw = raw_out.replace("\\", "/")
        if any(part == ".." for part in posix_raw.split("/")):
            raise ValueError(
                f"Path traversal rejected: '{raw_out}' contains '..' segment."
            )
        cand = Path(raw_out)
        if cand.is_absolute():
            target = cand.resolve()
        else:
            rel_cand = Path(posix_raw) if is_posix else cand
            target = (root / rel_cand).resolve()

    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError(
            f"Path traversal rejected: '{target}' escapes repository root '{root}'."
        ) from exc

    content = generate_gh_actions_workflow(config)
    validation = validate_workflow_yaml(content)
    if not validation["valid"]:
        raise ValueError(f"Generated workflow failed validation: {validation['errors']}")

    from fractalpus.autophagy.runtime import record_consumer_decision

    payload = content.encode("utf-8")
    previous = target.read_bytes() if target.is_file() else None
    changed = previous != payload
    if changed:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    installed = target.read_bytes()
    if installed != payload:
        raise OSError(f"Workflow readback failed: {target}")

    record_consumer_decision(
        root / ".ops",
        producer=__name__,
        consumer="fractalpus.bridges.gh_actions_bridge.write_gh_actions_workflow",
        phase="runtime",
        event="gh_actions_workflow_installed",
        before=hashlib.sha256(previous).hexdigest() if previous is not None else None,
        after=hashlib.sha256(installed).hexdigest(),
    )
    return {
        "written": True,
        "changed": changed,
        "path": str(target),
        "bytes": len(installed),
        "validation": validation,
    }


def _redact_ci_text(text: str) -> str:
    """Redact secrets, tokens, and machine-local host paths from CI failure text."""
    redacted = str(text)
    for pattern in _RAW_SECRET_PATTERNS:
        redacted = pattern.sub("<REDACTED_SECRET>", redacted)
    redacted = _BEARER_TOKEN_RE.sub(r"\1<REDACTED_SECRET>", redacted)
    redacted = _TOKEN_ASSIGN_RE.sub(r"\1<REDACTED_SECRET>\3", redacted)
    redacted = _WIN_HOST_PATH_RE.sub("<REDACTED_HOST_PATH>", redacted)
    redacted = _POSIX_HOST_PATH_RE.sub("<REDACTED_HOST_PATH>", redacted)
    return " ".join(redacted.split())


def _normalize_ci_severity(raw: Any, default_severity: str) -> str:
    if raw not in (None, ""):
        mapped = _CI_SEVERITY_ALIASES.get(str(raw).strip().lower())
        if mapped:
            return mapped
    return _CI_SEVERITY_ALIASES.get(default_severity.strip().lower(), "high")


def _sanitize_ci_target_path(raw_target: Any, fallback_text: str) -> str:
    if raw_target not in (None, ""):
        candidate = str(raw_target).strip()
        if (
            _WIN_HOST_PATH_RE.search(candidate)
            or _POSIX_HOST_PATH_RE.search(candidate)
            or _WIN_DRIVE_ABSOLUTE_RE.match(candidate)
            or _WIN_DRIVE_RELATIVE_RE.match(candidate)
            or candidate.startswith("\\\\")
        ):
            return ""
        redacted = _redact_ci_text(candidate).replace("\\", "/")
        if "<REDACTED_HOST_PATH>" in redacted or "<REDACTED_SECRET>" in redacted:
            return ""
        return redacted
    match = _REPO_REL_PATH_RE.search(fallback_text)
    return match.group(0) if match else ""


def _extract_ci_entries(digest: Any) -> list[Any]:
    if digest is None:
        return []
    if isinstance(digest, str):
        stripped = digest.strip()
        if not stripped:
            return []
        if stripped.startswith(("[", "{")):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                parsed = None
            if parsed is not None:
                return _extract_ci_entries(parsed)
        return [line.strip() for line in stripped.splitlines() if line.strip() and not line.strip().startswith("#")]
    if isinstance(digest, Mapping):
        for container_key in ("failures", "errors", "failed_steps", "scars", "items"):
            container = digest.get(container_key)
            if isinstance(container, list):
                return list(container)
        jobs = digest.get("jobs")
        if isinstance(jobs, list):
            extracted: list[Any] = []
            for job in jobs:
                if not isinstance(job, Mapping):
                    extracted.append(job)
                    continue
                conclusion = str(job.get("conclusion") or job.get("status") or "").strip().lower()
                steps = job.get("failed_steps") or job.get("steps")
                if isinstance(steps, list) and steps:
                    for step in steps:
                        if isinstance(step, Mapping):
                            step_conc = str(step.get("conclusion") or step.get("status") or "").strip().lower()
                            if step_conc in ("", "failure", "failed", "error", "timed_out", "cancelled"):
                                enriched = dict(step)
                                if "job" not in enriched and job.get("name"):
                                    enriched["job"] = job["name"]
                                extracted.append(enriched)
                        elif step:
                            extracted.append(step)
                elif conclusion in ("", "failure", "failed", "error", "timed_out"):
                    extracted.append(job)
            return extracted
        return [digest]
    if isinstance(digest, Iterable):
        return list(digest)
    raise TypeError(f"Unsupported CI failure digest type: {type(digest).__name__}")


def _coerce_ci_hit_count(entry: Mapping[str, Any]) -> int:
    raw_hits = entry.get("hit_count", entry.get("count", entry.get("occurrences", 1)))
    try:
        hit_count = int(raw_hits)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid CI failure hit_count: {raw_hits!r}") from exc
    if hit_count < 1:
        raise ValueError(f"CI failure hit_count must be >= 1, got {hit_count}")
    return hit_count


def build_ci_failure_scar_records(
    digest: Any,
    *,
    default_severity: str = "high",
) -> list[dict[str, Any]]:
    """Normalize a GitHub Actions CI failure digest into Bucket-A-safe ScarRecord dicts.

    Accepts a raw log/JSON string, a digest mapping (with ``failures`` / ``errors`` /
    ``failed_steps`` / ``jobs`` or a single failure object), or an iterable of failure
    entries. Secrets, tokens, and machine-local host paths are deterministically redacted,
    and identical redacted signatures are aggregated with summed ``hit_count``.
    """
    entries = _extract_ci_entries(digest)
    aggregated: dict[tuple[str, str, str], dict[str, Any]] = {}

    for entry in entries:
        if isinstance(entry, str):
            text = _redact_ci_text(entry)
            if not text:
                continue
            category = ""
            severity = _normalize_ci_severity(None, default_severity)
            target_path = _sanitize_ci_target_path("", text)
            hit_count = 1
            explicit_id = ""
        elif isinstance(entry, Mapping):
            parts: list[str] = []
            for key in ("workflow", "job", "step", "name"):
                val = entry.get(key)
                if val not in (None, ""):
                    cleaned = _redact_ci_text(str(val))
                    if cleaned and cleaned not in parts:
                        parts.append(cleaned)
            for key in ("title", "summary", "message", "error", "description", "log", "text"):
                val = entry.get(key)
                if val not in (None, ""):
                    cleaned = _redact_ci_text(str(val))
                    if cleaned and cleaned not in parts:
                        parts.append(cleaned)
            text = " — ".join(parts) if parts else _redact_ci_text(json.dumps(dict(entry), sort_keys=True))
            if not text:
                continue
            raw_cat = entry.get("family_id") or entry.get("family") or entry.get("category") or entry.get("kind") or ""
            category = _redact_ci_text(str(raw_cat)) if raw_cat not in (None, "") else ""
            raw_sev = entry.get("severity") or entry.get("priority") or entry.get("level") or entry.get("conclusion")
            severity = _normalize_ci_severity(raw_sev, default_severity)
            raw_target = entry.get("target_path") or entry.get("target") or entry.get("file") or entry.get("path") or ""
            target_path = _sanitize_ci_target_path(raw_target, text)
            hit_count = _coerce_ci_hit_count(entry)
            raw_id = entry.get("scar_id") or entry.get("id")
            explicit_id = _redact_ci_text(str(raw_id)) if raw_id not in (None, "") else ""
        else:
            raise TypeError(f"Unsupported CI failure entry type: {type(entry).__name__}")

        sig_key = (text, category, target_path)
        existing = aggregated.get(sig_key)
        if existing is not None:
            existing["hit_count"] += hit_count
            if _CI_SEVERITY_RANK.get(severity, 0) > _CI_SEVERITY_RANK.get(existing["severity"], 0):
                existing["severity"] = severity
            continue

        if explicit_id:
            scar_id = explicit_id
        else:
            digest_hex = hashlib.sha256(f"{category}|{target_path}|{text}".encode()).hexdigest()[:12]
            scar_id = f"ci-scar-{digest_hex}"

        aggregated[sig_key] = {
            "scar_id": scar_id,
            "text": text,
            "category": category,
            "severity": severity,
            "target_path": target_path,
            "hit_count": hit_count,
        }

    records = list(aggregated.values())
    records.sort(key=lambda rec: (-int(rec["hit_count"]), str(rec["scar_id"])))
    return records
