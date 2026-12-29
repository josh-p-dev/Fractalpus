"""Airgap, secret scrubbing, repo boundary, and atomic write helpers."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import re
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from typing import Any

DEFAULT_EXCLUDE_PATTERNS: tuple[str, ...] = (
    ".ops/smartscripts_hunter/",
    ".ops/smartscripts/composable_registry.json",
    ".ops/smartscripts/jev_tuning/",
    ".ops/smartscripts/synthesized/",
    ".ops/smartscripts/packs/",
    ".ops/smartscripts/history/",
    ".ops/smartscripts/registry.json",
    ".ops/smartscripts/public_staging/",
    ".ops/smartscripts_consent.json",
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b")),
    ("github_pat", re.compile(r"\bghp_[A-Za-z0-9]{16,}\b")),
    ("github_fine_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")),
    ("private_key_header", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    (
        "env_secret_assignment",
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD)[A-Z0-9_]*)\s*=\s*(['\"]?)([^\s'\"]{4,})\2"
        ),
    ),
    (
        "cli_secret_flag",
        re.compile(
            r"(?i)(--(?:password|passwd|secret|token|api[-_]?key|access[-_]?token|auth[-_]?token|private[-_]?key)(?:\s+|=))(['\"]?)([^\s'\"]{4,})\2"
        ),
    ),
)

_USER_HOME_RE = re.compile(
    r"(?:[A-Za-z]:[/\\]Users[/\\][^/\\\s'\"]+|/(?:Users|home)/[^/\s'\"]+)",
    re.IGNORECASE,
)


def scrub_secrets(text: str) -> tuple[str, int]:
    """Scrub secret-like values from ``text``. Returns ``(scrubbed_text, count)``."""
    if not text:
        return text, 0
    total = 0
    out = text
    for name, pattern in _SECRET_PATTERNS:
        if name == "env_secret_assignment":
            def _sub_env(m: re.Match[str], _name: str = name) -> str:
                nonlocal total
                val = m.group(3)
                if val.startswith("[REDACTED:"):
                    return m.group(0)
                total += 1
                return f"{m.group(1)}={m.group(2)}[REDACTED:{_name}]{m.group(2)}"

            out = pattern.sub(_sub_env, out)
        elif name == "cli_secret_flag":
            def _sub_cli(m: re.Match[str], _name: str = name) -> str:
                nonlocal total
                val = m.group(3)
                if val.startswith("[REDACTED:"):
                    return m.group(0)
                total += 1
                return f"{m.group(1)}{m.group(2)}[REDACTED:{_name}]{m.group(2)}"

            out = pattern.sub(_sub_cli, out)
        else:
            out, n = pattern.subn(f"[REDACTED:{name}]", out)
            total += n
    return out, total


def scrub_structure(value: Any) -> tuple[Any, int]:
    """Recursively scrub secrets from strings inside JSON-like structures."""
    if isinstance(value, str):
        return scrub_secrets(value)
    if isinstance(value, list):
        total = 0
        out = []
        for item in value:
            cleaned, n = scrub_structure(item)
            out.append(cleaned)
            total += n
        return out, total
    if isinstance(value, dict):
        total = 0
        out_dict: dict[str, Any] = {}
        for k, v in value.items():
            ck, nk = scrub_secrets(str(k)) if isinstance(k, str) else (k, 0)
            cv, nv = scrub_structure(v)
            out_dict[ck] = cv
            total += nk + nv
        return out_dict, total
    return value, 0


def redact_user_home(text: str) -> str:
    """Replace machine-local user home prefixes with a portable placeholder."""
    return _USER_HOME_RE.sub("<USER_HOME>", text)


def is_within_repo(candidate: Path, repo_root: Path) -> bool:
    """Return True iff ``candidate`` resolves inside ``repo_root``."""
    try:
        candidate.resolve().relative_to(repo_root.resolve())
        return True
    except ValueError:
        return False


def _resolve_git_dir(repo_root: Path) -> Path | None:
    """Resolve the real ``.git`` directory (supports regular repos and worktrees)."""
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        content = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        if content.startswith("gitdir:"):
            raw = content.split(":", 1)[1].strip()
            git_dir = Path(raw)
            if not git_dir.is_absolute():
                git_dir = (repo_root / git_dir).resolve()
            # Worktree gitdirs live under <common>/worktrees/<name>; check common dir too.
            commondir_file = git_dir / "commondir"
            if commondir_file.is_file():
                rel_common = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                common_dir = (git_dir / rel_common).resolve()
                if common_dir.is_dir():
                    return common_dir
            return git_dir if git_dir.is_dir() else None
    return None


def ensure_git_info_exclude(
    repo_root: Path,
    patterns: Sequence[str] = DEFAULT_EXCLUDE_PATTERNS,
) -> Path | None:
    """Idempotently add hunter artifact patterns to ``.git/info/exclude``.

    Never modifies tracked ``.gitignore``. Returns the exclude file path if the
    directory is a git repository, else ``None``.
    """
    git_dir = _resolve_git_dir(repo_root)
    if git_dir is None:
        return None
    exclude_path = git_dir / "info" / "exclude"
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_path.read_text(encoding="utf-8", errors="replace") if exclude_path.is_file() else ""
    existing_lines = {line.strip() for line in existing.splitlines()}
    to_add = [p for p in patterns if p.strip() and p.strip() not in existing_lines]
    if to_add:
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        block = prefix + "\n".join(to_add) + "\n"
        exclude_path.write_text(existing + block, encoding="utf-8")
    return exclude_path


_RETRYABLE_WINERRORS = frozenset({5, 32})
_REPLACE_MAX_ATTEMPTS = 6
_REPLACE_BASE_DELAY_SECONDS = 0.02


def _is_retryable_replace_error(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    winerror = getattr(exc, "winerror", None)
    if winerror in _RETRYABLE_WINERRORS:
        return True
    return exc.errno == errno.EACCES


def _target_fingerprint(target: Path) -> tuple[int, int, int] | str | None:
    try:
        st = target.stat()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


@contextmanager
def _atomic_write_lock(target: Path) -> Iterator[None]:
    """Serialize cooperating writers via an OS-managed file lock (auto-released on close/crash)."""
    lock_path = target.with_name(f".{target.name}.lock")
    lock_fh = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt

            lock_fh.seek(0)
            for attempt in range(_REPLACE_MAX_ATTEMPTS):
                try:
                    msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if attempt + 1 >= _REPLACE_MAX_ATTEMPTS:
                        raise PermissionError(errno.EACCES, f"Concurrent write lock busy: {lock_path}")
                    time.sleep(_REPLACE_BASE_DELAY_SECONDS * (2**attempt))
            try:
                yield
            finally:
                try:
                    lock_fh.seek(0)
                    msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            for attempt in range(_REPLACE_MAX_ATTEMPTS):
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if attempt + 1 >= _REPLACE_MAX_ATTEMPTS:
                        raise PermissionError(errno.EACCES, f"Concurrent write lock busy: {lock_path}")
                    time.sleep(_REPLACE_BASE_DELAY_SECONDS * (2**attempt))
            try:
                yield
            finally:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        lock_fh.close()


def safe_write_json(
    path: Path,
    payload: Any,
    *,
    repo_root: Path | None = None,
    scrub: bool = True,
    acquire_lock: bool = True,
) -> tuple[Path, int]:
    """Atomically write JSON after optional secret scrubbing and boundary check."""
    target = path.resolve()
    if repo_root is not None and not is_within_repo(target, repo_root):
        raise ValueError(f"Refusing to write outside repo_root ({repo_root}): {target}")
    redacted_count = 0
    clean_payload = payload
    if scrub:
        clean_payload, redacted_count = scrub_structure(payload)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(clean_payload, indent=2, sort_keys=True) + "\n"
    initial_fingerprint = _target_fingerprint(target)
    lock_cm = _atomic_write_lock(target) if acquire_lock else nullcontext()
    with lock_cm:
        current_fingerprint = _target_fingerprint(target)
        if (
            initial_fingerprint is None
            or current_fingerprint is None
            or current_fingerprint != initial_fingerprint
        ):
            raise PermissionError(errno.EACCES, f"Target modified concurrently before write: {target}")
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(serialized)
            for attempt in range(_REPLACE_MAX_ATTEMPTS):
                try:
                    os.replace(tmp_name, target)
                    break
                except OSError as exc:
                    if not _is_retryable_replace_error(exc) or attempt + 1 >= _REPLACE_MAX_ATTEMPTS:
                        raise
                    time.sleep(_REPLACE_BASE_DELAY_SECONDS * (2**attempt))
                    current_fingerprint = _target_fingerprint(target)
                    if (
                        initial_fingerprint is None
                        or current_fingerprint is None
                        or current_fingerprint != initial_fingerprint
                    ):
                        raise
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    return target, redacted_count
