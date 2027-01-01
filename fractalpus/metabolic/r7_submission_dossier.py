"""R7 submission dossier builder gated by the triple-lock verifier."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.metabolic.sandbox_solver import SandboxReceipt
from fractalpus.metabolic.triple_lock_gate import (
    TierBConsentToken,
    TripleLockVerdict,
    evaluate_triple_lock,
)

_EXCERPT_LIMIT = 1200


class BucketAAirlockBlockedError(RuntimeError):
    """Raised when Bucket-A airlock scanning blocks dossier generation."""

    def __init__(self, findings: list[str], message: str | None = None) -> None:
        self.findings: list[str] = list(findings)
        detail = message or (
            f"Bucket-A airlock blocked dossier generation ({len(self.findings)} finding(s))"
        )
        super().__init__(detail)


@dataclass(frozen=True)
class SubmissionDossier:
    """Immutable R7 candidate submission dossier."""

    verdict: TripleLockVerdict
    markdown: str
    payload: dict[str, Any]
    markdown_path: str | None = None
    json_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the dossier to a plain dictionary."""
        return {
            "verdict": {
                "status": self.verdict.status,
                "ready_for_human_submit": self.verdict.ready_for_human_submit,
                "locks": dict(self.verdict.locks),
                "missing_locks": list(self.verdict.missing_locks),
            },
            "markdown": self.markdown,
            "payload": dict(self.payload),
            "markdown_path": self.markdown_path,
            "json_path": self.json_path,
        }


def _excerpt(text: str, limit: int = _EXCERPT_LIMIT) -> str:
    """Return a bounded excerpt of text for dossier summaries."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n... [truncated {len(text) - limit} chars]"


def _build_scan_target(receipt: SandboxReceipt | None, patch_diff: str) -> str:
    """Combine candidate diff and receipt outputs for airlock scanning."""
    parts = [patch_diff]
    if receipt is not None:
        parts.extend([receipt.patch_diff, receipt.stdout, receipt.stderr])
    return "\n".join(part for part in parts if part)


def _extract_findings(verdict: TripleLockVerdict) -> list[str]:
    """Extract airlock finding strings from a triple-lock verdict."""
    raw = getattr(verdict, "findings", None)
    if raw is None:
        raw = getattr(verdict, "airlock_findings", ())
    return [str(item) for item in raw]


def _build_receipt_summary(receipt: SandboxReceipt | None) -> dict[str, Any] | None:
    """Build a JSON-serializable summary of a sandbox receipt."""
    if receipt is None:
        return None
    return {
        "exit_code": receipt.exit_code,
        "passed": receipt.passed,
        "command": list(receipt.command),
        "network_disabled": receipt.network_disabled,
        "stdout_excerpt": _excerpt(receipt.stdout),
        "stderr_excerpt": _excerpt(receipt.stderr),
    }


def _manual_submission_instructions() -> str:
    """Return prose-only instructions for manual human-operator submission."""
    return (
        "This dossier is ready for human review only. Automated publishing is disabled. "
        "Review the triple-lock verdict, receipt summary, and candidate diff below. "
        "If every lock is satisfied and the diff is approved, apply the candidate diff "
        "in a clean branch, run the repository verification suite, commit the changes, "
        "and manually submit the branch and pull request through your standard review "
        "workflow after confirming no secrets or local paths are present."
    )


def _render_markdown(
    *,
    title: str,
    verdict_summary: dict[str, Any],
    receipt_summary: dict[str, Any] | None,
    candidate_diff: str,
    instructions: str,
) -> str:
    """Render the submission dossier as concise Markdown."""
    locks_lines = [
        f"- `{name}`: `{passed}`" for name, passed in verdict_summary["locks"].items()
    ]
    missing = verdict_summary["missing_locks"]
    missing_text = ", ".join(f"`{name}`" for name in missing) if missing else "None"

    sections = [
        f"# {title}",
        "",
        "## Triple-Lock Verdict",
        f"- **Status:** `{verdict_summary['status']}`",
        f"- **Missing Locks:** {missing_text}",
        *locks_lines,
        "",
        "## Sandbox Receipt Summary",
    ]

    if receipt_summary is None:
        sections.append("No sandbox receipt provided.")
    else:
        command_text = " ".join(receipt_summary["command"])
        sections.extend(
            [
                f"- **Passed:** `{receipt_summary['passed']}`",
                f"- **Exit Code:** `{receipt_summary['exit_code']}`",
                f"- **Network Disabled:** `{receipt_summary['network_disabled']}`",
                f"- **Command:** `{command_text}`",
                "",
                "### Stdout Excerpt",
                "```text",
                receipt_summary["stdout_excerpt"] or "(empty)",
                "```",
                "",
                "### Stderr Excerpt",
                "```text",
                receipt_summary["stderr_excerpt"] or "(empty)",
                "```",
            ]
        )

    sections.extend(
        [
            "",
            "## Candidate Diff",
            "```diff",
            candidate_diff or "(empty)",
            "```",
            "",
            "## Manual Submission Instructions",
            instructions,
            "",
        ]
    )
    return "\n".join(sections)


def build_dossier(
    *,
    receipt: SandboxReceipt | None,
    patch_diff: str = "",
    consent: TierBConsentToken | str | None = None,
    title: str = "R7 Candidate Submission",
    output_dir: str | Path | None = None,
    filename_stem: str = "r7_submission_dossier",
) -> SubmissionDossier:
    """Evaluate the triple lock and build an R7 candidate submission dossier."""
    scan_target = _build_scan_target(receipt, patch_diff)
    verdict = evaluate_triple_lock(receipt=receipt, content=scan_target, consent=consent)

    if not verdict.locks["bucket_a_airlock_clean"]:
        raise BucketAAirlockBlockedError(_extract_findings(verdict))

    candidate_diff = patch_diff or (receipt.patch_diff if receipt is not None else "")
    verdict_summary: dict[str, Any] = {
        "status": verdict.status,
        "ready_for_human_submit": verdict.ready_for_human_submit,
        "locks": dict(verdict.locks),
        "missing_locks": list(verdict.missing_locks),
    }
    receipt_summary = _build_receipt_summary(receipt)
    instructions = _manual_submission_instructions()

    payload: dict[str, Any] = {
        "title": title,
        "verdict": verdict_summary,
        "receipt": receipt_summary,
        "candidate_diff": candidate_diff,
        "manual_submission_instructions": instructions,
    }
    markdown = _render_markdown(
        title=title,
        verdict_summary=verdict_summary,
        receipt_summary=receipt_summary,
        candidate_diff=candidate_diff,
        instructions=instructions,
    )

    markdown_path: str | None = None
    json_path: str | None = None
    if output_dir is not None:
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        md_file = out_dir / f"{filename_stem}.md"
        js_file = out_dir / f"{filename_stem}.json"
        md_file.write_text(markdown, encoding="utf-8")
        js_file.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        markdown_path = str(md_file)
        json_path = str(js_file)

    return SubmissionDossier(
        verdict=verdict,
        markdown=markdown,
        payload=payload,
        markdown_path=markdown_path,
        json_path=json_path,
    )
