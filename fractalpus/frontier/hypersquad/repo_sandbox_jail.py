"""Fail-closed RepoSandboxJail enforcing path, symlink, and secret-boundary isolation."""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class JailVerdict:
    """Structured decision from RepoSandboxJail."""

    allowed: bool
    reason: str
    resolved_path: str
    violation_kind: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "resolved_path": self.resolved_path,
            "violation_kind": self.violation_kind,
        }


class RepoSandboxJail:
    """Fail-closed repository sandbox enforcer for HyperSquad ephemeral minds."""

    DEFAULT_FORBIDDEN_GLOBS: tuple[str, ...] = (
        ".env",
        ".env.*",
        "*.pem",
        "*.key",
        "*.p12",
        "*.pfx",
        "*.jks",
        "*.keystore",
        "id_rsa",
        "id_rsa.*",
        "id_ed25519",
        "id_ed25519.*",
        "secrets.json",
        "credentials.json",
    )

    def __init__(
        self,
        repo_root: str | Path,
        *,
        allowed_prefixes: tuple[str, ...] = (),
        forbidden_globs: tuple[str, ...] | None = None,
    ) -> None:
        self._repo_root = Path(repo_root).resolve()
        self._allowed_prefixes = tuple(
            p.replace("\\", "/").strip("/") for p in allowed_prefixes if p.strip("/")
        )
        self._forbidden_globs = (
            tuple(forbidden_globs) if forbidden_globs is not None else self.DEFAULT_FORBIDDEN_GLOBS
        )

    @property
    def repo_root(self) -> Path:
        return self._repo_root

    def _is_within_root(self, candidate: Path) -> bool:
        try:
            candidate.relative_to(self._repo_root)
            return True
        except ValueError:
            return False

    def check_path(self, target_path: str | Path, *, mode: str = "write") -> JailVerdict:
        """Validate a target path against traversal, symlink escape, secret globs, and scope."""
        raw_str = str(target_path).strip()
        if not raw_str:
            return JailVerdict(
                allowed=False,
                reason="empty_path_rejected",
                resolved_path="",
                violation_kind="invalid_path",
            )

        raw_norm = raw_str.replace("\\", "/")
        raw_parts = [part for part in raw_norm.split("/") if part]
        if ".." in raw_parts:
            return JailVerdict(
                allowed=False,
                reason="parent_directory_traversal_blocked",
                resolved_path=raw_str,
                violation_kind="path_traversal",
            )

        candidate = Path(raw_str)
        if not candidate.is_absolute():
            candidate = self._repo_root / candidate

        # Check symlink escape before and after resolution.
        try:
            is_link = candidate.is_symlink()
        except OSError:
            is_link = False

        try:
            resolved = candidate.resolve()
        except OSError as exc:
            return JailVerdict(
                allowed=False,
                reason=f"path_resolution_failed:{exc}",
                resolved_path=str(candidate),
                violation_kind="resolution_error",
            )

        if not self._is_within_root(resolved):
            kind = "symlink_escape" if is_link else "outside_repo_root"
            return JailVerdict(
                allowed=False,
                reason=f"resolved_path_escapes_repo_root:{kind}",
                resolved_path=str(resolved),
                violation_kind=kind,
            )

        rel_posix = resolved.relative_to(self._repo_root).as_posix()
        rel_parts = rel_posix.split("/")
        basename = rel_parts[-1]

        # Block .git/config and other .git internals on write/mutate modes.
        if mode.lower() in {"write", "delete", "mutate"} and (
            rel_posix == ".git" or rel_posix.startswith(".git/")
        ):
            return JailVerdict(
                allowed=False,
                reason="git_metadata_mutation_blocked",
                resolved_path=str(resolved),
                violation_kind="git_metadata_protected",
            )

        # Block forbidden secret/keystore patterns in any mode.
        for pattern in self._forbidden_globs:
            if fnmatch(basename.lower(), pattern.lower()) or fnmatch(
                rel_posix.lower(), pattern.lower()
            ):
                return JailVerdict(
                    allowed=False,
                    reason=f"forbidden_secret_or_keystore_pattern:{pattern}",
                    resolved_path=str(resolved),
                    violation_kind="forbidden_secret_path",
                )

        # Enforce optional allowed_prefixes scope on mutations.
        if self._allowed_prefixes and mode.lower() in {"write", "delete", "mutate"}:
            in_scope = any(
                rel_posix == prefix or rel_posix.startswith(prefix + "/")
                for prefix in self._allowed_prefixes
            )
            if not in_scope:
                return JailVerdict(
                    allowed=False,
                    reason="path_outside_allowed_write_scope",
                    resolved_path=str(resolved),
                    violation_kind="out_of_scope_mutation",
                )

        return JailVerdict(
            allowed=True,
            reason="allowed_within_repo_sandbox",
            resolved_path=str(resolved),
            violation_kind="none",
        )
