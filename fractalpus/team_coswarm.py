"""Mode 1 Multi-Human Co-Swarming engine (pure Python 3.10+ stdlib).

Provides handle validation, fail-closed gitignored local config management,
conservative glob-overlap detection, team branch isolation, and
fencing-token-protected file-glob leases backed by pluggable LeaseStores.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fnmatch
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Callable, Protocol, Sequence


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

GITHUB_HANDLE_RE: re.Pattern[str] = re.compile(
    r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?$"
)
LEASE_MARKER_PREFIX: str = "<!-- fractalpus:lease "
DEFAULT_LEASE_TTL_SECONDS: int = 3600
EXIT_OK: int = 0
EXIT_ERROR: int = 1
EXIT_COLLISION_OR_SECURITY: int = 2

_DURATION_RE: re.Pattern[str] = re.compile(r"^\s*(\d+)\s*([smhd]?)\s*$", re.IGNORECASE)
_DURATION_UNITS: dict[str, int] = {
    "": 1,
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
}
_INVALID_GIT_REF_CHARS: frozenset[str] = frozenset(" ~^:?*[\\")
_LOCAL_CONFIG_REL: str = ".ops/fractalpus.local.json"


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class TeamCoswarmError(RuntimeError):
    """Base error for team co-swarming operations."""


class TeamSecurityError(TeamCoswarmError):
    """Fail-closed security error (unignored/tracked local config, cross-human hijack, invalid handle)."""


class LeaseConflictError(TeamCoswarmError):
    """Raised when requested globs overlap an active lease held by another human or stale token."""

    conflicts: list[LeaseRecord]

    def __init__(self, message: str, conflicts: list[LeaseRecord] | None = None) -> None:
        super().__init__(message)
        self.conflicts = list(conflicts) if conflicts is not None else []


# ---------------------------------------------------------------------------
# Internal helpers (imports, time, atomic JSON)
# ---------------------------------------------------------------------------

def _import_config_loader() -> Any | None:
    for mod_name in ("scripts.config_loader", "config_loader"):
        try:
            return __import__(mod_name, fromlist=["*"])
        except ImportError:
            continue
    return None


def _import_gh_board() -> Any | None:
    for mod_name in ("scripts.gh_board", "gh_board"):
        try:
            return __import__(mod_name, fromlist=["*"])
        except ImportError:
            continue
    return None


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return _utc_now(dt).isoformat().replace("+00:00", "Z")


def _parse_utc(value: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise TeamCoswarmError(f"Invalid UTC timestamp: {value!r}")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise TeamCoswarmError(f"Invalid ISO-8601 UTC timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _resolve_local_config_path(repo_root: Path) -> Path:
    cl = _import_config_loader()
    if cl is not None and hasattr(cl, "resolve_local_config_path"):
        return Path(cl.resolve_local_config_path(repo_root))
    return Path(repo_root) / ".ops" / "fractalpus.local.json"


# ---------------------------------------------------------------------------
# TTL Parsing
# ---------------------------------------------------------------------------

def parse_ttl_seconds(ttl: str | int) -> int:
    """Parse a positive TTL in seconds from an int or duration string (e.g. '30s', '60m', '1h', '2d')."""
    if isinstance(ttl, bool):
        raise TeamCoswarmError(f"TTL cannot be a boolean: {ttl!r}")
    if isinstance(ttl, float):
        raise TeamCoswarmError(f"TTL cannot be a float: {ttl!r}")
    if isinstance(ttl, int):
        if ttl <= 0:
            raise TeamCoswarmError(f"TTL must be positive seconds, got {ttl}")
        return ttl
    if isinstance(ttl, str):
        m = _DURATION_RE.match(ttl)
        if not m:
            raise TeamCoswarmError(f"Invalid TTL duration: {ttl!r}")
        amount = int(m.group(1))
        unit = m.group(2).lower()
        seconds = amount * _DURATION_UNITS[unit]
        if seconds <= 0:
            raise TeamCoswarmError(f"TTL must be positive seconds, got {ttl!r}")
        return seconds
    raise TeamCoswarmError(f"Unsupported TTL type: {type(ttl).__name__}")


# ---------------------------------------------------------------------------
# Data Model
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LeaseRecord:
    issue: int
    holder: str
    globs: tuple[str, ...]
    fencing_token: int
    acquired_utc: str
    expires_utc: str
    ttl_seconds: int
    comment_id: int | str | None = None

    def is_expired(self, now: datetime | None = None) -> bool:
        return _utc_now(now) >= _parse_utc(self.expires_utc)

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue": int(self.issue),
            "holder": self.holder,
            "globs": list(self.globs),
            "fencing_token": int(self.fencing_token),
            "acquired_utc": _format_utc(_parse_utc(self.acquired_utc)),
            "expires_utc": _format_utc(_parse_utc(self.expires_utc)),
            "ttl_seconds": int(self.ttl_seconds),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, comment_id: int | str | None = None) -> LeaseRecord:
        if not isinstance(data, dict):
            raise TeamCoswarmError(f"Lease payload must be a dict, got {type(data).__name__}")
        try:
            issue = int(data["issue"])
            holder = str(data["holder"])
            raw_globs = data["globs"]
            if not isinstance(raw_globs, (list, tuple)):
                raise TeamCoswarmError("Lease 'globs' must be a list or tuple of strings")
            globs = tuple(str(g) for g in raw_globs)
            fencing_token = int(data["fencing_token"])
            acquired_utc = _format_utc(_parse_utc(str(data["acquired_utc"])))
            expires_utc = _format_utc(_parse_utc(str(data["expires_utc"])))
            ttl_seconds = int(data["ttl_seconds"])
        except KeyError as exc:
            raise TeamCoswarmError(f"Lease payload missing required key: {exc}") from exc
        except (TypeError, ValueError) as exc:
            raise TeamCoswarmError(f"Invalid lease payload field: {exc}") from exc
        cid = comment_id if comment_id is not None else data.get("comment_id")
        return cls(
            issue=issue,
            holder=holder,
            globs=globs,
            fencing_token=fencing_token,
            acquired_utc=acquired_utc,
            expires_utc=expires_utc,
            ttl_seconds=ttl_seconds,
            comment_id=cid,
        )


# ---------------------------------------------------------------------------
# Core Pure Functions
# ---------------------------------------------------------------------------

def validate_github_handle(handle: str) -> str:
    """Validate a GitHub handle strictly, preserving original case."""
    if not isinstance(handle, str):
        raise TeamSecurityError(f"GitHub handle must be a string, got {type(handle).__name__}")
    if not handle or handle != handle.strip():
        raise TeamSecurityError(f"Invalid GitHub handle (empty or whitespace): {handle!r}")
    if len(handle) > 39:
        raise TeamSecurityError(f"GitHub handle exceeds 39 characters: {handle!r}")
    if "@" in handle or "/" in handle or "\\" in handle or ".." in handle:
        raise TeamSecurityError(f"Invalid characters in GitHub handle: {handle!r}")
    if not GITHUB_HANDLE_RE.match(handle):
        raise TeamSecurityError(
            f"Invalid GitHub handle {handle!r}: must match {GITHUB_HANDLE_RE.pattern}"
        )
    return handle


def verify_local_config_gitignored(repo_root: Path) -> None:
    """Fail closed unless repo_root is a git repo and .ops/fractalpus.local.json is untracked & gitignored."""
    root = Path(repo_root)
    cl = _import_config_loader()
    if cl is not None and hasattr(cl, "is_local_config_gitignored"):
        ok, reason = cl.is_local_config_gitignored(root)
        if not ok:
            raise TeamSecurityError(f"Local config gitignore verification failed: {reason}")
        return

    # Fallback direct git checks if config_loader helper is unavailable.
    try:
        inside = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise TeamSecurityError(f"git unavailable for local config verification: {exc}") from exc

    if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
        raise TeamSecurityError(f"Not inside a git work tree: {root}")

    try:
        tracked = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--error-unmatch", _LOCAL_CONFIG_REL],
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise TeamSecurityError(f"git ls-files failed: {exc}") from exc

    if tracked.returncode == 0:
        raise TeamSecurityError(
            f"{_LOCAL_CONFIG_REL} is tracked by git; refusing to store local team identity"
        )

    try:
        ignored = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "-q", _LOCAL_CONFIG_REL],
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise TeamSecurityError(f"git check-ignore failed: {exc}") from exc

    if ignored.returncode != 0:
        raise TeamSecurityError(
            f"{_LOCAL_CONFIG_REL} is NOT gitignored; add '*.local.json' to .gitignore before joining"
        )


def join_team(handle: str, repo_root: Path) -> dict[str, Any]:
    """Validate handle and gitignore status, then atomically record team identity in .ops/fractalpus.local.json."""
    valid_handle = validate_github_handle(handle)
    root = Path(repo_root)
    verify_local_config_gitignored(root)

    cfg_path = _resolve_local_config_path(root)
    existing: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TeamCoswarmError(f"Failed to read existing local config {cfg_path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise TeamCoswarmError(f"Existing local config {cfg_path} must be a JSON object")
        existing = loaded

    team_info = {
        "handle": valid_handle,
        "branch_prefix": f"swarm/{valid_handle}/",
        "joined_utc": _format_utc(_utc_now()),
    }
    existing["team"] = team_info
    _atomic_write_json(cfg_path, existing)

    return {
        "handle": team_info["handle"],
        "branch_prefix": team_info["branch_prefix"],
        "joined_utc": team_info["joined_utc"],
        "config_path": str(cfg_path),
    }


def normalize_glob_pattern(pattern: str) -> str:
    """Normalize a repository-relative glob pattern and reject traversal."""
    if not isinstance(pattern, str):
        raise TeamSecurityError(f"Glob pattern must be a string, got {type(pattern).__name__}")
    raw = pattern.replace("\\", "/").strip()
    if not raw:
        raise TeamSecurityError("Glob pattern cannot be empty")
    trailing_slash = raw.endswith("/")
    parts: list[str] = []
    for seg in raw.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            raise TeamSecurityError(f"Path traversal ('..') is forbidden in glob pattern: {pattern!r}")
        parts.append(seg)
    if not parts:
        raise TeamSecurityError(f"Glob pattern resolves to empty path: {pattern!r}")
    normalized = "/".join(parts)
    if trailing_slash:
        normalized += "/"
    return normalized


def _has_glob_meta(segment: str) -> bool:
    return any(ch in segment for ch in ("*", "?", "["))


def _expand_char_class(pattern: str, start: int) -> tuple[list[tuple[str, bool, str]], int] | None:
    """Parse an fnmatch character class starting at '['. Returns (tokens, next_idx) or None if literal."""
    n = len(pattern)
    j = start + 1
    if j >= n:
        return None
    negate = False
    if pattern[j] in ("!", "^"):
        negate = True
        j += 1
    if j < n and pattern[j] == "]":
        j += 1
    while j < n and pattern[j] != "]":
        j += 1
    if j >= n:
        return None
    raw_body = pattern[start + 1 : j]
    return ([("class", negate, raw_body)], j + 1)


def _tokenize_segment_pattern(pattern: str) -> list[tuple[str, bool, str]]:
    """Tokenize an fnmatch segment into ('lit', False, ch), ('any', False, ''), ('star', False, ''), ('class', neg, body)."""
    tokens: list[tuple[str, bool, str]] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if not tokens or tokens[-1][0] != "star":
                tokens.append(("star", False, ""))
            i += 1
        elif ch == "?":
            tokens.append(("any", False, ""))
            i += 1
        elif ch == "[":
            parsed = _expand_char_class(pattern, i)
            if parsed is None:
                tokens.append(("lit", False, "["))
                i += 1
            else:
                cls_tokens, i = parsed
                tokens.extend(cls_tokens)
        else:
            tokens.append(("lit", False, ch))
            i += 1
    return tokens


def _char_in_class(ch: str, negate: bool, body: str) -> bool:
    pat = f"[{'!' if negate else ''}{body[1:] if (negate and body[:1] in ('!', '^')) else body}]"
    return fnmatch.fnmatchcase(ch, pat)


def _single_token_intersection_nonempty(
    t1: tuple[str, bool, str],
    t2: tuple[str, bool, str],
) -> bool:
    """Return True if two non-star single-character fnmatch tokens can match a common char (not '/')."""
    k1, n1, v1 = t1
    k2, n2, v2 = t2
    if k1 == "any" or k2 == "any":
        return True
    if k1 == "lit" and k2 == "lit":
        return v1 == v2
    if k1 == "lit" and k2 == "class":
        return _char_in_class(v1, n2, v2)
    if k1 == "class" and k2 == "lit":
        return _char_in_class(v2, n1, v1)
    # Both are character classes: test printable ASCII + conservative fallback if either negated.
    if n1 and n2:
        return True
    for code in range(32, 127):
        ch = chr(code)
        if ch == "/":
            continue
        if _char_in_class(ch, n1, v1) and _char_in_class(ch, n2, v2):
            return True
    # Conservative for non-ASCII negated classes
    return n1 or n2


@lru_cache(maxsize=4096)
def _segment_patterns_overlap(p: str, q: str) -> bool:
    """Exact/conservative check whether two single-segment fnmatch patterns share any matching string."""
    if p == q or p == "*" or q == "*":
        return True
    p_meta = _has_glob_meta(p)
    q_meta = _has_glob_meta(q)
    if not p_meta and not q_meta:
        return p == q
    if not p_meta:
        return fnmatch.fnmatchcase(p, q)
    if not q_meta:
        return fnmatch.fnmatchcase(q, p)

    tp = _tokenize_segment_pattern(p)
    tq = _tokenize_segment_pattern(q)
    np_, nq_ = len(tp), len(tq)

    memo: dict[tuple[int, int], bool] = {}

    def dfs(i: int, j: int) -> bool:
        if i == np_ and j == nq_:
            return True
        state = (i, j)
        if state in memo:
            return memo[state]

        res = False
        if i < np_ and tp[i][0] == "star":
            # Match zero chars or consume one char from q (if available and not star-empty).
            if dfs(i + 1, j) or (j < nq_ and dfs(i, j + 1)):
                res = True
        elif j < nq_ and tq[j][0] == "star":
            if dfs(i, j + 1) or (i < np_ and dfs(i + 1, j)):
                res = True
        elif i < np_ and j < nq_:
            if _single_token_intersection_nonempty(tp[i], tq[j]):
                res = dfs(i + 1, j + 1)

        memo[state] = res
        return res

    return dfs(0, 0)


def _pattern_to_segments(norm: str) -> tuple[str, ...]:
    if norm.endswith("/"):
        return tuple(norm[:-1].split("/")) + ("**",)
    return tuple(norm.split("/"))


def globs_overlap(a: str, b: str) -> bool:
    """Return True if normalized glob patterns a and b could match any common path (symmetric, conservative)."""
    na = normalize_glob_pattern(a)
    nb = normalize_glob_pattern(b)
    sa = _pattern_to_segments(na)
    sb = _pattern_to_segments(nb)

    if na == nb:
        return True

    la, lb = len(sa), len(sb)
    memo: dict[tuple[int, int], bool] = {}

    def seg_dfs(i: int, j: int) -> bool:
        if i == la and j == lb:
            return True
        state = (i, j)
        if state in memo:
            return memo[state]

        res = False
        if i < la and sa[i] == "**":
            # '**' matches 0 segments or 1+ segments of sb.
            if seg_dfs(i + 1, j) or (j < lb and seg_dfs(i, j + 1)):
                res = True
        elif j < lb and sb[j] == "**":
            if seg_dfs(i, j + 1) or (i < la and seg_dfs(i + 1, j)):
                res = True
        elif i < la and j < lb:
            if _segment_patterns_overlap(sa[i], sb[j]):
                res = seg_dfs(i + 1, j + 1)

        memo[state] = res
        return res

    return seg_dfs(0, 0)


def _load_handle_from_local_config(repo_root: Path | None) -> str:
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    cl = _import_config_loader()
    if cl is not None and hasattr(cl, "load_local_team_config"):
        team_cfg = cl.load_local_team_config(root)
        handle = str(team_cfg.get("handle") or "")
        if handle:
            return validate_github_handle(handle)
    cfg_path = _resolve_local_config_path(root)
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TeamCoswarmError(f"Failed to read local team config {cfg_path}: {exc}") from exc
        team = data.get("team") if isinstance(data, dict) else None
        handle = str(team.get("handle") or "") if isinstance(team, dict) else ""
        if handle:
            return validate_github_handle(handle)
    raise TeamSecurityError(
        f"No team handle configured in {_LOCAL_CONFIG_REL}; run 'fractalpus team join --handle <handle>'"
    )


def compute_team_branch(
    slug: str,
    handle: str | None = None,
    repo_root: Path | None = None,
) -> str:
    """Compute a handle-isolated branch name `swarm/<handle>/<slug>` rejecting cross-human hijacking."""
    resolved_handle = (
        validate_github_handle(handle)
        if handle is not None
        else _load_handle_from_local_config(repo_root)
    )
    if not isinstance(slug, str):
        raise TeamSecurityError(f"Branch slug must be a string, got {type(slug).__name__}")
    raw = slug
    if not raw or raw != raw.strip():
        raise TeamSecurityError(f"Invalid branch slug (empty or whitespace): {slug!r}")

    rest = raw
    if raw.lower().startswith("swarm/"):
        parts = raw.split("/", 2)
        if len(parts) < 3 or not parts[1]:
            raise TeamSecurityError(f"Malformed swarm branch slug: {slug!r}")
        prefix_handle = parts[1]
        if prefix_handle.lower() != resolved_handle.lower():
            raise TeamSecurityError(
                f"Cross-human branch hijacking rejected: slug prefix '{prefix_handle}' "
                f"does not match handle '{resolved_handle}'"
            )
        rest = parts[2]

    if not rest:
        raise TeamSecurityError(f"Branch slug remainder cannot be empty: {slug!r}")
    if rest.startswith("/") or rest.endswith("/") or "//" in rest:
        raise TeamSecurityError(f"Branch slug has invalid slashes: {slug!r}")
    if ".." in rest or "@{" in rest:
        raise TeamSecurityError(f"Branch slug contains forbidden git ref sequence: {slug!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in _INVALID_GIT_REF_CHARS for ch in rest):
        raise TeamSecurityError(f"Branch slug contains invalid git ref characters: {slug!r}")
    if rest.endswith(".") or rest.endswith(".lock"):
        raise TeamSecurityError(f"Branch slug has forbidden git ref suffix: {slug!r}")

    return f"swarm/{resolved_handle}/{rest}"


# ---------------------------------------------------------------------------
# Store Protocol & Implementations
# ---------------------------------------------------------------------------

class LeaseStore(Protocol):
    def list_leases(self) -> list[LeaseRecord]: ...

    def upsert_lease(self, record: LeaseRecord) -> LeaseRecord: ...

    def delete_lease(
        self,
        issue: int,
        *,
        comment_id: int | str | None = None,
        holder: str | None = None,
    ) -> bool: ...


class InMemoryLeaseStore:
    """Deterministic in-memory LeaseStore for unit and CI tests."""

    def __init__(self, initial: Sequence[LeaseRecord] = ()) -> None:
        self._records: dict[int, LeaseRecord] = {}
        self._next_id: int = 1
        for rec in initial:
            if rec.comment_id is None:
                cid: int | str = f"mem-{self._next_id}"
                self._next_id += 1
                rec = dataclasses.replace(rec, comment_id=cid)
            self._records[rec.issue] = rec

    def list_leases(self) -> list[LeaseRecord]:
        return list(self._records.values())

    def upsert_lease(self, record: LeaseRecord) -> LeaseRecord:
        if record.comment_id is None:
            cid: int | str = f"mem-{self._next_id}"
            self._next_id += 1
            record = dataclasses.replace(record, comment_id=cid)
        self._records[record.issue] = record
        return record

    def delete_lease(
        self,
        issue: int,
        *,
        comment_id: int | str | None = None,
        holder: str | None = None,
    ) -> bool:
        existing = self._records.get(issue)
        if existing is None:
            return False
        if comment_id is not None and existing.comment_id != comment_id:
            return False
        if holder is not None and existing.holder.lower() != holder.lower():
            return False
        del self._records[issue]
        return True


class GitHubLeaseStore:
    """LeaseStore backed by GitHub Issue comment markers via scripts/gh_board.py."""

    def __init__(
        self,
        repo: str,
        *,
        runner: Callable[..., Any] | None = None,
        gql: Callable[..., Any] | None = None,
    ) -> None:
        if not repo or "/" not in repo:
            raise TeamCoswarmError(f"Invalid GitHub repo (expected owner/repo): {repo!r}")
        self.repo = repo
        self._runner = runner
        self._gql = gql

    def _gh_board(self) -> Any:
        mod = _import_gh_board()
        if mod is None:
            raise TeamCoswarmError("scripts/gh_board.py is required for GitHubLeaseStore")
        return mod

    def list_leases(self) -> list[LeaseRecord]:
        ghb = self._gh_board()
        entries = ghb.list_issue_lease_comments(self.repo, runner=self._runner)
        records: list[LeaseRecord] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            payload = entry.get("payload")
            if not isinstance(payload, dict):
                continue
            cid = entry.get("comment_id")
            try:
                records.append(LeaseRecord.from_dict(payload, comment_id=cid))
            except TeamCoswarmError:
                continue
        return records

    def upsert_lease(self, record: LeaseRecord) -> LeaseRecord:
        ghb = self._gh_board()
        body = ghb.format_lease_comment(record.to_dict())
        if record.comment_id is not None:
            cid = ghb.update_issue_lease_comment(
                self.repo,
                record.comment_id,
                body,
                runner=self._runner,
            )
        else:
            cid = ghb.create_issue_lease_comment(
                self.repo,
                record.issue,
                body,
                runner=self._runner,
            )
        return dataclasses.replace(record, comment_id=cid)

    def delete_lease(
        self,
        issue: int,
        *,
        comment_id: int | str | None = None,
        holder: str | None = None,
    ) -> bool:
        ghb = self._gh_board()
        target_cid = comment_id
        if target_cid is None:
            for rec in self.list_leases():
                if rec.issue != issue:
                    continue
                if holder is not None and rec.holder.lower() != holder.lower():
                    continue
                target_cid = rec.comment_id
                break
        if target_cid is None:
            return False
        return bool(
            ghb.delete_issue_lease_comment(self.repo, target_cid, runner=self._runner)
        )


# ---------------------------------------------------------------------------
# Lease Operations
# ---------------------------------------------------------------------------

def _find_latest_lease_for_issue(records: Sequence[LeaseRecord], issue: int) -> LeaseRecord | None:
    matching = [r for r in records if r.issue == issue]
    if not matching:
        return None
    return max(matching, key=lambda r: r.fencing_token)


def acquire_lease(
    store: LeaseStore,
    *,
    issue: int,
    holder: str,
    globs: Sequence[str],
    ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
    now: datetime | None = None,
) -> LeaseRecord:
    """Acquire a monotonic fencing-token lease on an issue if globs do not overlap active leases."""
    valid_holder = validate_github_handle(holder)
    if not isinstance(issue, int) or isinstance(issue, bool) or issue <= 0:
        raise TeamCoswarmError(f"Issue number must be a positive integer, got {issue!r}")
    ttl = parse_ttl_seconds(ttl_seconds)
    if not globs:
        raise TeamCoswarmError("At least one glob pattern is required to acquire a lease")
    norm_globs = tuple(normalize_glob_pattern(g) for g in globs)

    current_time = _utc_now(now)
    all_leases = store.list_leases()

    max_token = 0
    existing_comment_id: int | str | None = None
    conflicts: list[LeaseRecord] = []

    for rec in all_leases:
        if rec.issue == issue:
            if rec.fencing_token > max_token:
                max_token = rec.fencing_token
                existing_comment_id = rec.comment_id
        if rec.is_expired(current_time):
            continue
        if rec.holder.lower() == valid_holder.lower():
            continue
        if any(globs_overlap(req_g, rec_g) for req_g in norm_globs for rec_g in rec.globs):
            conflicts.append(rec)

    if conflicts:
        summary = ", ".join(
            f"issue #{c.issue} held by {c.holder} (token={c.fencing_token}, globs={list(c.globs)})"
            for c in conflicts
        )
        raise LeaseConflictError(
            f"Glob collision detected for {valid_holder} on issue #{issue}: {summary}",
            conflicts=conflicts,
        )

    next_token = max_token + 1
    expires = current_time + timedelta(seconds=ttl)
    record = LeaseRecord(
        issue=issue,
        holder=valid_holder,
        globs=norm_globs,
        fencing_token=next_token,
        acquired_utc=_format_utc(current_time),
        expires_utc=_format_utc(expires),
        ttl_seconds=ttl,
        comment_id=existing_comment_id,
    )
    return store.upsert_lease(record)


def renew_lease(
    store: LeaseStore,
    *,
    issue: int,
    holder: str,
    ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
    fencing_token: int | None = None,
    now: datetime | None = None,
) -> LeaseRecord:
    """Renew an existing lease owned by holder, preserving fencing_token and comment_id."""
    valid_holder = validate_github_handle(holder)
    if not isinstance(issue, int) or isinstance(issue, bool) or issue <= 0:
        raise TeamCoswarmError(f"Issue number must be a positive integer, got {issue!r}")
    ttl = parse_ttl_seconds(ttl_seconds)

    existing = _find_latest_lease_for_issue(store.list_leases(), issue)
    if existing is None:
        raise TeamCoswarmError(f"No lease found for issue #{issue}")
    if existing.holder.lower() != valid_holder.lower():
        raise TeamSecurityError(
            f"Cannot renew lease on issue #{issue}: owned by {existing.holder}, not {valid_holder}"
        )
    if fencing_token is not None and fencing_token != existing.fencing_token:
        raise LeaseConflictError(
            f"Stale fencing token for issue #{issue}: expected {existing.fencing_token}, got {fencing_token}",
            conflicts=[existing],
        )

    current_time = _utc_now(now)
    expires = current_time + timedelta(seconds=ttl)
    updated = dataclasses.replace(
        existing,
        expires_utc=_format_utc(expires),
        ttl_seconds=ttl,
    )
    return store.upsert_lease(updated)


def release_lease(
    store: LeaseStore,
    *,
    issue: int,
    holder: str,
    fencing_token: int | None = None,
) -> bool:
    """Release an existing lease owned by holder (and matching optional fencing_token)."""
    valid_holder = validate_github_handle(holder)
    if not isinstance(issue, int) or isinstance(issue, bool) or issue <= 0:
        raise TeamCoswarmError(f"Issue number must be a positive integer, got {issue!r}")

    existing = _find_latest_lease_for_issue(store.list_leases(), issue)
    if existing is None:
        raise TeamCoswarmError(f"No lease found for issue #{issue}")
    if existing.holder.lower() != valid_holder.lower():
        raise TeamSecurityError(
            f"Cannot release lease on issue #{issue}: owned by {existing.holder}, not {valid_holder}"
        )
    if fencing_token is not None and fencing_token != existing.fencing_token:
        raise LeaseConflictError(
            f"Stale fencing token for issue #{issue}: expected {existing.fencing_token}, got {fencing_token}",
            conflicts=[existing],
        )
    return store.delete_lease(issue, comment_id=existing.comment_id, holder=existing.holder)


def lease_status(
    store: LeaseStore,
    *,
    issue: int | None = None,
    holder: str | None = None,
    include_expired: bool = False,
    now: datetime | None = None,
) -> list[LeaseRecord]:
    """List leases filtered by issue, holder, and expiry, sorted by (issue, -fencing_token)."""
    current_time = _utc_now(now)
    holder_low = holder.lower() if holder is not None else None
    out: list[LeaseRecord] = []
    for rec in store.list_leases():
        if issue is not None and rec.issue != issue:
            continue
        if holder_low is not None and rec.holder.lower() != holder_low:
            continue
        if not include_expired and rec.is_expired(current_time):
            continue
        out.append(rec)
    out.sort(key=lambda r: (r.issue, -r.fencing_token))
    return out
