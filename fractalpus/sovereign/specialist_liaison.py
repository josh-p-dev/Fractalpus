"""Portable Specialist Investigator & Manager-Liaison Runtime (#2700).

Pure Python 3.10+ standard library only.

Composes ``IndividualCartridge``, ``EphemeralMindSpec``, and ``run_ephemeral_mind``
from ``fractalpus.sovereign`` into a read-only sandboxed Specialist Investigator
paired with a Manager-Liaison that translates open cross-cone questions into
bounded repo probes:
  - ``read_file_slice``
  - ``grep_symbol``
  - ``git_log_path``

Enforces a strict sandbox jail inside ``repo_root``, rejecting ``..`` traversal,
outside-repo symlinks, and secret/credential files, and returns cited evidence
capsules (``file:line`` citations, digest, probe receipts) standalone outside
any IDE harness.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from fractalpus.sovereign.ephemeral_mind import (
    EphemeralMindReceipt,
    EphemeralMindSpec,
    IndividualCartridge,
    run_ephemeral_mind,
)
from fractalpus.sovereign.yin_yang_portal import redact_egress_payload

ALLOWED_SPECIALIST_PROBES: tuple[str, ...] = (
    "read_file_slice",
    "grep_symbol",
    "git_log_path",
)

_SECRET_BASENAME_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "*secret*",
    "*credential*",
    ".npmrc",
    ".netrc",
    ".pypirc",
)

_SKIP_DIRS: frozenset[str] = frozenset({".git", "__pycache__", ".pytest_cache", "node_modules", ".venv"})
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")


class SandboxViolationError(ValueError):
    """Raised when a specialist probe attempts to escape the repo sandbox or read secrets."""


def _canonical_digest(obj: Any) -> str:
    encoded = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _is_secret_path(path: Path) -> bool:
    """Return True if any path segment matches a secret/credential file pattern."""
    for part in path.parts:
        lower = part.lower()
        for pattern in _SECRET_BASENAME_PATTERNS:
            if fnmatch.fnmatch(lower, pattern):
                return True
    return False


class RepoSandboxJail:
    """Strict read-only filesystem jail rooted at ``repo_root``."""

    def __init__(self, repo_root: str | os.PathLike[str]) -> None:
        root = Path(repo_root).resolve(strict=True)
        if not root.is_dir():
            raise ValueError(f"repo_root must be an existing directory: {repo_root}")
        self.repo_root: Path = root

    def resolve_path(self, raw_path: str, *, allow_dir: bool = False) -> Path:
        """Resolve *raw_path* inside ``repo_root`` or raise :class:`SandboxViolationError`."""
        if not isinstance(raw_path, str) or "\x00" in raw_path:
            raise SandboxViolationError("invalid_path_input")

        cleaned = raw_path.strip()
        if not cleaned:
            if allow_dir:
                return self.repo_root
            raise SandboxViolationError("empty_path_not_allowed")

        rel = Path(cleaned)
        if rel.is_absolute():
            raise SandboxViolationError(f"absolute_path_rejected:{cleaned}")
        if ".." in rel.parts:
            raise SandboxViolationError(f"path_traversal_rejected:{cleaned}")
        if _is_secret_path(rel):
            raise SandboxViolationError(f"secret_file_access_denied:{cleaned}")

        # Walk segments to catch symlinks pointing outside repo_root
        cursor = self.repo_root
        for part in rel.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                target = cursor.resolve(strict=False)
                try:
                    target.relative_to(self.repo_root)
                except ValueError as exc:
                    raise SandboxViolationError(f"outside_repo_symlink_rejected:{cleaned}") from exc
                if _is_secret_path(target.relative_to(self.repo_root)):
                    raise SandboxViolationError(f"secret_symlink_access_denied:{cleaned}")

        resolved = (self.repo_root / rel).resolve(strict=False)
        try:
            rel_resolved = resolved.relative_to(self.repo_root)
        except ValueError as exc:
            raise SandboxViolationError(f"path_escape_outside_repo:{cleaned}") from exc

        if _is_secret_path(rel_resolved):
            raise SandboxViolationError(f"secret_file_access_denied:{cleaned}")

        if not resolved.exists():
            raise FileNotFoundError(f"jailed_path_missing:{cleaned}")
        if not allow_dir and not resolved.is_file():
            raise SandboxViolationError(f"jailed_path_not_file:{cleaned}")
        return resolved

    def read_file_slice(
        self,
        path: str,
        start_line: int = 1,
        end_line: int = 80,
    ) -> dict[str, Any]:
        """Read a bounded 1-indexed line slice from a jailed file."""
        resolved = self.resolve_path(path, allow_dir=False)
        start = max(1, int(start_line))
        end = max(start, int(end_line))
        rel_posix = resolved.relative_to(self.repo_root).as_posix()

        lines_out: list[dict[str, Any]] = []
        citations: list[str] = []
        with open(resolved, "r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh, start=1):
                if idx < start:
                    continue
                if idx > end:
                    break
                text = line.rstrip("\r\n")
                lines_out.append({"line": idx, "text": text})
                citations.append(f"{rel_posix}:{idx}")

        payload = {
            "probe": "read_file_slice",
            "file": rel_posix,
            "start_line": start,
            "end_line": end,
            "lines": lines_out,
            "citations": citations,
        }
        payload["digest"] = _canonical_digest(payload)
        return payload

    def grep_symbol(
        self,
        symbol: str,
        path_prefix: str = "",
        max_matches: int = 50,
    ) -> dict[str, Any]:
        """Search for *symbol* across jailed text files under *path_prefix*."""
        needle = str(symbol).strip()
        if not needle:
            raise ValueError("symbol must be non-empty")

        base_dir = self.resolve_path(path_prefix, allow_dir=True) if path_prefix.strip() else self.repo_root
        limit = max(1, int(max_matches))
        matches: list[dict[str, Any]] = []
        citations: list[str] = []

        candidates: list[Path] = []
        if base_dir.is_file():
            candidates = [base_dir]
        else:
            for root_str, dirnames, filenames in os.walk(base_dir, followlinks=False):
                dirnames[:] = sorted(
                    d for d in dirnames if d not in _SKIP_DIRS and not (Path(root_str) / d).is_symlink()
                )
                for fname in sorted(filenames):
                    fpath = Path(root_str) / fname
                    if fpath.is_symlink():
                        continue
                    rel = fpath.relative_to(self.repo_root)
                    if _is_secret_path(rel):
                        continue
                    candidates.append(fpath)

        for fpath in candidates:
            if len(matches) >= limit:
                break
            rel_posix = fpath.relative_to(self.repo_root).as_posix()
            try:
                with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
                    for idx, line in enumerate(fh, start=1):
                        if needle in line:
                            matches.append(
                                {
                                    "file": rel_posix,
                                    "line": idx,
                                    "snippet": line.strip()[:240],
                                }
                            )
                            citations.append(f"{rel_posix}:{idx}")
                            if len(matches) >= limit:
                                break
            except OSError:
                continue

        payload = {
            "probe": "grep_symbol",
            "symbol": needle,
            "path_prefix": path_prefix,
            "matches": matches,
            "citations": citations,
        }
        payload["digest"] = _canonical_digest(payload)
        return payload

    def git_log_path(
        self,
        path: str,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Return recent git commit history for a jailed repo path."""
        resolved = self.resolve_path(path, allow_dir=True)
        rel_posix = resolved.relative_to(self.repo_root).as_posix()
        n_commits = max(1, int(limit))

        proc = subprocess.run(
            [
                "git",
                "-C",
                str(self.repo_root),
                "log",
                "-n",
                str(n_commits),
                "--format=%H|%aI|%s",
                "--",
                rel_posix,
            ],
            shell=False,
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        entries: list[dict[str, str]] = []
        citations: list[str] = []
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                parts = line.split("|", 2)
                if len(parts) == 3:
                    entries.append({"sha": parts[0], "date": parts[1], "subject": parts[2]})
                    citations.append(f"{rel_posix}@{parts[0][:12]}")

        payload = {
            "probe": "git_log_path",
            "path": rel_posix,
            "entries": entries,
            "citations": citations,
            "returncode": proc.returncode,
        }
        payload["digest"] = _canonical_digest(payload)
        return payload

    def build_tool_registry(self) -> dict[str, Callable[..., Any]]:
        """Return the allowlisted read-only tool registry for an ephemeral specialist mind."""
        return {
            "read_file_slice": self.read_file_slice,
            "grep_symbol": self.grep_symbol,
            "git_log_path": self.git_log_path,
        }


@dataclass(frozen=True)
class ProbeReceipt:
    """Immutable receipt for one bounded specialist repo probe."""

    probe_name: str
    args: dict[str, Any]
    ok: bool
    citations: tuple[str, ...]
    digest: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "probe_name": self.probe_name,
            "args": self.args,
            "ok": self.ok,
            "citations": list(self.citations),
            "digest": self.digest,
            "error": self.error,
        }


@dataclass(frozen=True)
class EvidenceCapsule:
    """Cited evidence capsule returned by the Specialist Investigator + Manager-Liaison."""

    question: str
    specialist_id: str
    summary: str
    citations: tuple[str, ...]
    probe_receipts: tuple[ProbeReceipt, ...]
    capsule_digest: str
    mind_receipt: EphemeralMindReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "specialist_id": self.specialist_id,
            "summary": self.summary,
            "citations": list(self.citations),
            "probe_receipts": [r.to_dict() for r in self.probe_receipts],
            "capsule_digest": self.capsule_digest,
            "mind_receipt": self.mind_receipt.to_dict() if self.mind_receipt is not None else None,
        }


def build_specialist_cartridge(
    *,
    cartridge_id: str = "sovereign_repo_specialist",
    specialty: str = "read_only_repo_investigator",
    evolved_scars: Sequence[str] = (),
) -> IndividualCartridge:
    """Build an ``IndividualCartridge`` restricted to the 3 read-only sandboxed probes."""
    return IndividualCartridge(
        cartridge_id=cartridge_id,
        specialty=specialty,
        system_prompt=(
            "You are a read-only sandboxed Specialist Investigator. "
            "Use only read_file_slice, grep_symbol, and git_log_path to gather "
            "cited file:line evidence inside repo_root. Never fabricate citations."
        ),
        allowed_tools=ALLOWED_SPECIALIST_PROBES,
        reasoning_effort="low",
        routing_mode="standard",
        evolved_scars=tuple(evolved_scars),
    )


class ManagerLiaison:
    """Translates open cross-cone questions into bounded sandboxed specialist probes."""

    def __init__(
        self,
        repo_root: str | os.PathLike[str],
        *,
        cartridge: IndividualCartridge | None = None,
    ) -> None:
        self.jail = RepoSandboxJail(repo_root)
        self.cartridge = cartridge if cartridge is not None else build_specialist_cartridge()

    def plan_probes(
        self,
        question: str,
        *,
        hints: Mapping[str, Any] | None = None,
    ) -> tuple[tuple[str, dict[str, Any]], ...]:
        """Translate a cross-cone question + optional hints into bounded probe calls."""
        plan: list[tuple[str, dict[str, Any]]] = []
        hint_map = hints or {}

        target_file = hint_map.get("path") or hint_map.get("file")
        if isinstance(target_file, str) and target_file.strip():
            plan.append(
                (
                    "read_file_slice",
                    {
                        "path": target_file.strip(),
                        "start_line": int(hint_map.get("start_line", 1)),
                        "end_line": int(hint_map.get("end_line", 80)),
                    },
                )
            )
            if hint_map.get("include_git_log", True):
                plan.append(
                    (
                        "git_log_path",
                        {
                            "path": target_file.strip(),
                            "limit": int(hint_map.get("git_limit", 5)),
                        },
                    )
                )

        symbol = hint_map.get("symbol")
        if not symbol:
            tokens = [t for t in _TOKEN_RE.findall(question) if len(t) >= 4]
            symbol = max(tokens, key=len) if tokens else ""
        if isinstance(symbol, str) and symbol.strip():
            plan.append(
                (
                    "grep_symbol",
                    {
                        "symbol": symbol.strip(),
                        "path_prefix": str(hint_map.get("path_prefix", "")),
                        "max_matches": int(hint_map.get("max_matches", 20)),
                    },
                )
            )

        return tuple(plan)

    def investigate(
        self,
        question: str,
        *,
        hints: Mapping[str, Any] | None = None,
        mind_spec: EphemeralMindSpec | None = None,
    ) -> EvidenceCapsule:
        """Execute bounded sandboxed probes and return a cited :class:`EvidenceCapsule`."""
        registry = self.jail.build_tool_registry()
        planned = self.plan_probes(question, hints=hints)

        receipts: list[ProbeReceipt] = []
        all_citations: list[str] = []

        for probe_name, args in planned:
            fn = registry[probe_name]
            try:
                res = fn(**args)
                cites = tuple(str(c) for c in res.get("citations", ()))
                all_citations.extend(cites)
                receipts.append(
                    ProbeReceipt(
                        probe_name=probe_name,
                        args=dict(args),
                        ok=True,
                        citations=cites,
                        digest=str(res.get("digest", "")),
                        error=None,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                err_msg = f"{type(exc).__name__}: {exc}"
                receipts.append(
                    ProbeReceipt(
                        probe_name=probe_name,
                        args=dict(args),
                        ok=False,
                        citations=(),
                        digest=_canonical_digest({"probe": probe_name, "args": args, "error": err_msg}),
                        error=err_msg,
                    )
                )

        mind_receipt: EphemeralMindReceipt | None = None
        if mind_spec is not None:
            mind_receipt = run_ephemeral_mind(
                mind_spec,
                task_input={"question": question, "planned_probes": [p[0] for p in planned]},
                tool_registry=registry,
            )

        dedup_citations = tuple(dict.fromkeys(all_citations))
        safe_question = redact_egress_payload(question).redacted_text
        raw_summary = (
            f"Executed {len(receipts)} bounded probe(s) with {len(dedup_citations)} citation(s)."
        )
        summary = redact_egress_payload(raw_summary).redacted_text
        capsule_payload = {
            "question": safe_question,
            "specialist_id": self.cartridge.cartridge_id,
            "summary": summary,
            "citations": list(dedup_citations),
            "probe_receipts": [r.to_dict() for r in receipts],
        }
        return EvidenceCapsule(
            question=safe_question,
            specialist_id=self.cartridge.cartridge_id,
            summary=summary,
            citations=dedup_citations,
            probe_receipts=tuple(receipts),
            capsule_digest=_canonical_digest(capsule_payload),
            mind_receipt=mind_receipt,
        )


__all__ = [
    "ALLOWED_SPECIALIST_PROBES",
    "EvidenceCapsule",
    "ManagerLiaison",
    "ProbeReceipt",
    "RepoSandboxJail",
    "SandboxViolationError",
    "build_specialist_cartridge",
]
