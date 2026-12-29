"""Aliased GraphQL batch issue/sub-issue minter (``depot://org/board-batch``)."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

NOZZLE_ID = "depot://org/board-batch"
NOZZLE_CLI_NAME = "board-batch"
NOZZLE_SUMMARY = "Batch-mint, label, and link N GitHub sub-issues via aliased GraphQL (<500ms)"

SCHEMA_VERSION = "do.receipt.v1"
DEFAULT_REPO = "josh-p-dev/Fractalpus"
GRAPHQL_ENDPOINT = "https://api.github.com/graphql"
SUB_ISSUES_FEATURE_HEADER = "sub_issues"
DEFAULT_CACHE_TTL_SECONDS = 60.0
_RATE_LIMIT_MAX_RETRIES = 4
_RATE_LIMIT_BASE_DELAY_SECONDS = 1.0
_FALLBACK_HMAC_KEY = "fractalpus-board-batch-local-hmac-key"

try:
    from fractalpus.smartscripts.constitution_kernel import (
        AirlockViolationError,
        _resolve_hmac_key,
        check_airlock,
        sign_receipt,
    )
except ImportError:  # pragma: no cover - standalone fallback
    class AirlockViolationError(RuntimeError):  # type: ignore[no-redef]
        """Fallback error raised when payload fails S0 airlock scan."""

    def check_airlock(payload_text: str) -> None:  # type: ignore[misc]
        if not isinstance(payload_text, str):
            raise AirlockViolationError("payload_text must be a string")

    def _resolve_hmac_key(secret_key: str | None = None) -> str:  # type: ignore[misc]
        if isinstance(secret_key, str) and secret_key.strip():
            return secret_key
        return (
            os.environ.get("FRACTALPUS_CONSTITUTION_HMAC_KEY", "").strip()
            or os.environ.get("SMARTSCRIPT_DEPOT_HMAC_KEY", "").strip()
            or _FALLBACK_HMAC_KEY
        )

    sign_receipt = None  # type: ignore[assignment]

try:
    from smartscript_depot.core.algebra import (
        AlgebraicResult,
        Comb,
        ExecContext,
        FanOut,
        Pipe,
    )
    HAS_SMARTSCRIPT_DEPOT = True
except ImportError:
    HAS_SMARTSCRIPT_DEPOT = False
    AlgebraicResult = None  # type: ignore[assignment,misc]
    Comb = None  # type: ignore[assignment,misc]
    ExecContext = None  # type: ignore[assignment,misc]
    FanOut = None  # type: ignore[assignment,misc]
    Pipe = None  # type: ignore[assignment,misc]

GraphQLTransport = Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]]

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("secret_ghp", re.compile(r"ghp_[A-Za-z0-9_]*")),
    ("secret_github_pat", re.compile(r"github_pat_[A-Za-z0-9_]*")),
    ("secret_sk", re.compile(r"\bsk-[A-Za-z0-9_\-]{4,}")),
    ("secret_aiza", re.compile(r"AIza[A-Za-z0-9_\-]*")),
    ("secret_akia", re.compile(r"AKIA[0-9A-Z]*")),
    ("secret_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
)

_LOCAL_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("local_path_windows_users", re.compile(r"c:\\users\\", re.IGNORECASE)),
    ("local_path_windows_d_drive", re.compile(r"d:\\", re.IGNORECASE)),
    ("local_path_windows_drive", re.compile(r"(?<![A-Za-z])[A-Za-z]:\\")),
    ("local_path_macos_users", re.compile(r"(?:^|[\s'\"(\[])/Users/")),
    ("local_path_linux_home", re.compile(r"(?:^|[\s'\"(\[])/home/")),
)

_SECONDARY_RATE_LIMIT_MARKERS: tuple[str, ...] = (
    "was submitted too quickly",
    "secondary rate limit",
    "abuse detection",
)

_META_CACHE: dict[tuple[str, tuple[str, ...], int | None], tuple[float, dict[str, Any]]] = {}
_CACHED_GH_TOKEN: str | None = None


class GraphQLRequestError(RuntimeError):
    """Structured error raised by GitHub GraphQL transport calls."""

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        retry_after: float | None = None,
        graphql_errors: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.retry_after = retry_after
        self.graphql_errors = list(graphql_errors or [])

    @property
    def is_rate_limited(self) -> bool:
        if self.http_status in (403, 429):
            return True
        if self.retry_after is not None:
            return True
        combined = " ".join(
            [str(self), *(str(err.get("message", "")) for err in self.graphql_errors)]
        ).lower()
        return any(marker in combined for marker in _SECONDARY_RATE_LIMIT_MARKERS)


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sign_payload(receipt: Mapping[str, Any], secret_key: str | None = None) -> dict[str, Any]:
    key = _resolve_hmac_key(secret_key)
    if sign_receipt is not None:
        return dict(sign_receipt(receipt, key))
    unsigned = {k: v for k, v in receipt.items() if k != "signature"}
    mac = hmac.new(key.encode("utf-8"), _canonical_json(unsigned).encode("utf-8"), hashlib.sha256).hexdigest()
    return {**unsigned, "signature": mac}


def clear_metadata_cache() -> None:
    """Clear the in-process GitHub repository/label/epic metadata cache."""
    _META_CACHE.clear()


def _parse_repo(repo: str) -> tuple[str, str]:
    parts = repo.strip().split("/")
    if len(parts) != 2 or not all(p.strip() for p in parts):
        raise ValueError(f"Expected repo in 'owner/name' format, got: {repo!r}")
    return parts[0].strip(), parts[1].strip()


def _normalize_items(items: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    if not items:
        return normalized
    for raw in items:
        title = str(raw.get("title", ""))
        body = str(raw.get("body", ""))
        raw_labels = raw.get("labels", ())
        labels = [str(lbl) for lbl in raw_labels] if isinstance(raw_labels, Sequence) and not isinstance(raw_labels, (str, bytes)) else []
        normalized.append({"title": title, "body": body, "labels": labels})
    return normalized


def _scan_text_airlock(text: str, field_ref: str) -> list[str]:
    violations: list[str] = []
    if not text:
        return violations
    try:
        check_airlock(text)
    except AirlockViolationError as exc:
        violations.append(f"{field_ref}:constitution_airlock:{exc}")
    for code, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            violations.append(f"{field_ref}:{code}")
    for code, pattern in _LOCAL_PATH_PATTERNS:
        if pattern.search(text):
            violations.append(f"{field_ref}:{code}")
    return violations


def check_items_airlock(items: Sequence[Mapping[str, Any]]) -> tuple[bool, list[str]]:
    """Run S0 airlock scans across every item's title, body, and labels."""
    violations: list[str] = []
    for idx, item in enumerate(items):
        violations.extend(_scan_text_airlock(str(item.get("title", "")), f"item[{idx}].title"))
        violations.extend(_scan_text_airlock(str(item.get("body", "")), f"item[{idx}].body"))
        raw_labels = item.get("labels", ())
        if isinstance(raw_labels, Sequence) and not isinstance(raw_labels, (str, bytes)):
            for lidx, label in enumerate(raw_labels):
                violations.extend(_scan_text_airlock(str(label), f"item[{idx}].labels[{lidx}]"))
    deduped = list(dict.fromkeys(violations))
    return (len(deduped) == 0, deduped)


def build_resolve_query(
    owner: str,
    repo_name: str,
    labels: Sequence[str] = (),
    epic: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build a single GraphQL query resolving repository ID, label IDs, and optional epic ID."""
    var_decls = ["$owner: String!", "$name: String!"]
    variables: dict[str, Any] = {"owner": owner, "name": repo_name}
    repo_fields = ["id"]

    unique_labels = list(dict.fromkeys(lbl for lbl in labels if lbl))
    for idx, lbl in enumerate(unique_labels):
        var_name = f"label_{idx}"
        var_decls.append(f"${var_name}: String!")
        variables[var_name] = lbl
        repo_fields.append(f"{var_name}: label(name: ${var_name}) {{ id name }}")

    if epic is not None:
        var_decls.append("$epic: Int!")
        variables["epic"] = int(epic)
        repo_fields.append("epic: issue(number: $epic) { id number url }")

    query = f"query ResolveBoardBatch({', '.join(var_decls)}) {{ repository(owner: $owner, name: $name) {{ {' '.join(repo_fields)} }} }}"
    return query, variables


def build_create_issues_mutation(
    repo_id: str,
    items: Sequence[Mapping[str, Any]],
    label_id_map: Mapping[str, str],
) -> tuple[str, dict[str, Any]]:
    """Build a single aliased GraphQL mutation creating all items."""
    var_decls = ["$repoId: ID!"]
    variables: dict[str, Any] = {"repoId": repo_id}
    fields: list[str] = []

    for idx, item in enumerate(items):
        t_var = f"title_{idx}"
        b_var = f"body_{idx}"
        l_var = f"labelIds_{idx}"
        var_decls.extend([f"${t_var}: String!", f"${b_var}: String!", f"${l_var}: [ID!]"])
        variables[t_var] = str(item.get("title", ""))
        variables[b_var] = str(item.get("body", ""))
        raw_labels = item.get("labels", ())
        label_ids = [
            label_id_map[str(lbl)]
            for lbl in (raw_labels if isinstance(raw_labels, Sequence) and not isinstance(raw_labels, (str, bytes)) else ())
            if str(lbl) in label_id_map
        ]
        variables[l_var] = label_ids
        fields.append(
            f"issue_{idx}: createIssue(input: {{repositoryId: $repoId, title: ${t_var}, body: ${b_var}, labelIds: ${l_var}}}) "
            "{ issue { id number url title } }"
        )

    mutation = f"mutation BatchCreateIssues({', '.join(var_decls)}) {{ {' '.join(fields)} }}"
    return mutation, variables


def build_link_sub_issues_mutation(
    epic_id: str,
    sub_issue_ids: Sequence[str],
) -> tuple[str, dict[str, Any]]:
    """Build a single aliased GraphQL mutation linking sub-issues to a parent epic."""
    var_decls = ["$epicId: ID!"]
    variables: dict[str, Any] = {"epicId": epic_id}
    fields: list[str] = []

    for idx, sub_id in enumerate(sub_issue_ids):
        s_var = f"sub_{idx}"
        var_decls.append(f"${s_var}: ID!")
        variables[s_var] = sub_id
        fields.append(
            f"link_{idx}: addSubIssue(input: {{issueId: $epicId, subIssueId: ${s_var}}}) "
            "{ issue { number } subIssue { number } }"
        )

    mutation = f"mutation BatchLinkSubIssues({', '.join(var_decls)}) {{ {' '.join(fields)} }}"
    return mutation, variables


def _subprocess_creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _resolve_github_token() -> str | None:
    global _CACHED_GH_TOKEN
    for env_var in ("GITHUB_TOKEN", "GH_TOKEN"):
        value = os.environ.get(env_var, "").strip()
        if value:
            return value
    if _CACHED_GH_TOKEN:
        return _CACHED_GH_TOKEN
    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            creationflags=_subprocess_creationflags(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    token = proc.stdout.strip()
    if proc.returncode == 0 and token:
        _CACHED_GH_TOKEN = token
        return token
    return None


def _parse_retry_after(raw_value: str | None) -> float | None:
    if not raw_value:
        return None
    try:
        parsed = float(raw_value.strip())
    except ValueError:
        return None
    return max(0.0, parsed)


def _execute_graphql_https(
    query: str,
    variables: dict[str, Any],
    extra_headers: dict[str, str],
    token: str,
) -> dict[str, Any]:
    payload = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "fractalpus-board-batch",
        **extra_headers,
    }
    req = urllib.request.Request(GRAPHQL_ENDPOINT, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = int(getattr(resp, "status", 200))
            raw_body = resp.read().decode("utf-8")
            retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
    except urllib.error.HTTPError as exc:
        retry_after = _parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
        raise GraphQLRequestError(
            f"GitHub GraphQL HTTP {exc.code}",
            http_status=int(exc.code),
            retry_after=retry_after,
        ) from exc
    except urllib.error.URLError as exc:
        raise GraphQLRequestError(f"GitHub GraphQL network error: {exc.reason}") from exc

    body = json.loads(raw_body) if raw_body else {}
    errors = body.get("errors")
    if isinstance(errors, list) and errors:
        msg = "; ".join(str(err.get("message", "graphql_error")) for err in errors if isinstance(err, Mapping))
        raise GraphQLRequestError(
            msg or "GitHub GraphQL returned errors",
            http_status=status,
            retry_after=retry_after,
            graphql_errors=[e for e in errors if isinstance(e, Mapping)],
        )
    return {"data": body.get("data") or {}, "http_status": status}


def _execute_graphql_gh_cli(
    query: str,
    variables: dict[str, Any],
    extra_headers: dict[str, str],
) -> dict[str, Any]:
    cmd = ["gh", "api", "graphql", "--input", "-"]
    for header_name, header_value in extra_headers.items():
        cmd.extend(["-H", f"{header_name}: {header_value}"])
    payload = json.dumps({"query": query, "variables": variables})
    try:
        proc = subprocess.run(
            cmd,
            input=payload,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            creationflags=_subprocess_creationflags(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GraphQLRequestError(f"gh api graphql execution failed: {exc}") from exc

    if proc.returncode != 0:
        err_text = (proc.stderr or proc.stdout or "gh api graphql failed").strip()
        raise GraphQLRequestError(err_text[:400])

    body = json.loads(proc.stdout) if proc.stdout.strip() else {}
    errors = body.get("errors")
    if isinstance(errors, list) and errors:
        msg = "; ".join(str(err.get("message", "graphql_error")) for err in errors if isinstance(err, Mapping))
        raise GraphQLRequestError(
            msg or "GitHub GraphQL returned errors",
            graphql_errors=[e for e in errors if isinstance(e, Mapping)],
        )
    return {"data": body.get("data") or {}, "http_status": 200}


def _execute_graphql(
    query: str,
    variables: dict[str, Any],
    extra_headers: dict[str, str] | None = None,
    *,
    transport: GraphQLTransport | None = None,
) -> dict[str, Any]:
    headers = dict(extra_headers or {})
    if transport is not None:
        raw = transport(query, variables, headers)
        errors = raw.get("errors")
        if isinstance(errors, list) and errors:
            msg = "; ".join(str(err.get("message", "graphql_error")) for err in errors if isinstance(err, Mapping))
            raise GraphQLRequestError(
                msg or "GitHub GraphQL returned errors",
                http_status=raw.get("http_status"),
                retry_after=raw.get("retry_after"),
                graphql_errors=[e for e in errors if isinstance(e, Mapping)],
            )
        return {"data": raw.get("data") if "data" in raw else raw, "http_status": int(raw.get("http_status", 200))}

    token = _resolve_github_token()
    if token:
        return _execute_graphql_https(query, variables, headers, token)
    return _execute_graphql_gh_cli(query, variables, headers)


def _backoff_sleep(attempt: int, retry_after: float | None = None) -> None:
    if retry_after is not None:
        delay = retry_after
    else:
        delay = min(_RATE_LIMIT_BASE_DELAY_SECONDS * (2**attempt), 30.0) + random.uniform(0.0, 0.25)
    time.sleep(delay)


def _execute_create_adaptive(
    repo_id: str,
    items: list[dict[str, Any]],
    label_id_map: Mapping[str, str],
    *,
    transport: GraphQLTransport | None = None,
    attempt: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    if not items:
        return [], 0
    query, variables = build_create_issues_mutation(repo_id, items, label_id_map)
    try:
        resp = _execute_graphql(query, variables, transport=transport)
    except GraphQLRequestError as exc:
        if exc.is_rate_limited and attempt < _RATE_LIMIT_MAX_RETRIES:
            _backoff_sleep(attempt, exc.retry_after)
            if len(items) > 1:
                mid = len(items) // 2
                left, left_rt = _execute_create_adaptive(
                    repo_id, items[:mid], label_id_map, transport=transport, attempt=attempt + 1
                )
                right, right_rt = _execute_create_adaptive(
                    repo_id, items[mid:], label_id_map, transport=transport, attempt=attempt + 1
                )
                return left + right, 1 + left_rt + right_rt
            single, single_rt = _execute_create_adaptive(
                repo_id, items, label_id_map, transport=transport, attempt=attempt + 1
            )
            return single, 1 + single_rt
        raise

    data = resp.get("data") or {}
    created_nodes: list[dict[str, Any]] = []
    for idx in range(len(items)):
        entry = data.get(f"issue_{idx}") or {}
        issue = entry.get("issue") if isinstance(entry, Mapping) else None
        if isinstance(issue, Mapping):
            created_nodes.append(dict(issue))
    return created_nodes, 1


def _execute_link_adaptive(
    epic_id: str,
    sub_issue_ids: list[str],
    *,
    transport: GraphQLTransport | None = None,
    attempt: int = 0,
) -> int:
    if not sub_issue_ids:
        return 0
    query, variables = build_link_sub_issues_mutation(epic_id, sub_issue_ids)
    headers = {"GraphQL-Features": SUB_ISSUES_FEATURE_HEADER}
    try:
        _execute_graphql(query, variables, headers, transport=transport)
        return 1
    except GraphQLRequestError as exc:
        if exc.is_rate_limited and attempt < _RATE_LIMIT_MAX_RETRIES:
            _backoff_sleep(attempt, exc.retry_after)
            if len(sub_issue_ids) > 1:
                mid = len(sub_issue_ids) // 2
                left_rt = _execute_link_adaptive(
                    epic_id, sub_issue_ids[:mid], transport=transport, attempt=attempt + 1
                )
                right_rt = _execute_link_adaptive(
                    epic_id, sub_issue_ids[mid:], transport=transport, attempt=attempt + 1
                )
                return 1 + left_rt + right_rt
            return 1 + _execute_link_adaptive(
                epic_id, sub_issue_ids, transport=transport, attempt=attempt + 1
            )
        raise


def _resolve_metadata(
    repo: str,
    labels: Sequence[str],
    epic: int | None,
    *,
    refresh_cache: bool,
    cache_ttl_seconds: float,
    transport: GraphQLTransport | None,
) -> tuple[dict[str, Any], int, int]:
    unique_labels = tuple(dict.fromkeys(sorted(lbl for lbl in labels if lbl)))
    cache_key = (repo, unique_labels, epic)
    now = time.monotonic()

    if not refresh_cache and cache_ttl_seconds > 0:
        cached = _META_CACHE.get(cache_key)
        if cached and (now - cached[0]) <= cache_ttl_seconds:
            return cached[1], 0, 200

    owner, repo_name = _parse_repo(repo)
    query, variables = build_resolve_query(owner, repo_name, unique_labels, epic)
    resp = _execute_graphql(query, variables, transport=transport)
    repo_node = (resp.get("data") or {}).get("repository") or {}
    if not isinstance(repo_node, Mapping) or not repo_node.get("id"):
        raise GraphQLRequestError(f"Could not resolve repository node ID for {repo}")

    label_id_map: dict[str, str] = {}
    for idx, lbl in enumerate(unique_labels):
        label_node = repo_node.get(f"label_{idx}")
        if isinstance(label_node, Mapping) and label_node.get("id"):
            label_id_map[lbl] = str(label_node["id"])

    epic_node = repo_node.get("epic") if epic is not None else None
    meta = {
        "repo_id": str(repo_node["id"]),
        "label_id_map": label_id_map,
        "epic_id": str(epic_node["id"]) if isinstance(epic_node, Mapping) and epic_node.get("id") else None,
        "epic_url": str(epic_node["url"]) if isinstance(epic_node, Mapping) and epic_node.get("url") else None,
    }
    if cache_ttl_seconds > 0:
        _META_CACHE[cache_key] = (now, meta)
    return meta, 1, int(resp.get("http_status", 200))


def _build_receipt(
    *,
    status: str,
    repo: str,
    epic: int | None,
    dry_run: bool,
    created: list[dict[str, Any]],
    graphql_roundtrips: int,
    elapsed_ms: float,
    airlock_passed: bool,
    secret_key: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "nozzle_id": NOZZLE_ID,
        "status": status,
        "repo": repo,
        "epic": epic,
        "dry_run": bool(dry_run),
        "created": created,
        "graphql_roundtrips": int(graphql_roundtrips),
        "elapsed_ms": round(elapsed_ms, 3),
        "airlock_passed": bool(airlock_passed),
    }
    if extra:
        receipt.update(dict(extra))
    return _sign_payload(receipt, secret_key=secret_key)


def build_board_batch_pipeline(
    *,
    repo: str = DEFAULT_REPO,
    epic: int | None = None,
    dry_run: bool = False,
    benchmark: bool = False,
    refresh_cache: bool = False,
    cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
    secret_key: str | None = None,
    transport: GraphQLTransport | None = None,
) -> Any:
    """Build the 4-stage board-batch pipeline using smartscript_depot algebra or stdlib fallback."""

    def _plan_or_resolve(normalized: list[dict[str, Any]], all_labels: list[str]) -> dict[str, Any]:
        if benchmark:
            try:
                meta, rt, http_status = _resolve_metadata(
                    repo,
                    all_labels,
                    epic,
                    refresh_cache=True,
                    cache_ttl_seconds=0.0,
                    transport=transport,
                )
                return {
                    "terminal": True,
                    "receipt_kwargs": {
                        "status": "ok",
                        "repo": repo,
                        "epic": epic,
                        "dry_run": True,
                        "created": [],
                        "graphql_roundtrips": rt,
                        "airlock_passed": True,
                        "extra": {
                            "benchmark": True,
                            "http_status": http_status,
                            "resolved": {
                                "repo_id_found": bool(meta.get("repo_id")),
                                "labels_resolved": len(meta.get("label_id_map") or {}),
                                "epic_id_found": bool(meta.get("epic_id")),
                            },
                        },
                    },
                }
            except (ValueError, GraphQLRequestError) as exc:
                return {
                    "terminal": True,
                    "receipt_kwargs": {
                        "status": "error",
                        "repo": repo,
                        "epic": epic,
                        "dry_run": True,
                        "created": [],
                        "graphql_roundtrips": 1,
                        "airlock_passed": True,
                        "extra": {"benchmark": True, "error": str(exc)},
                    },
                }

        if dry_run:
            return {
                "terminal": True,
                "receipt_kwargs": {
                    "status": "dry_run",
                    "repo": repo,
                    "epic": epic,
                    "dry_run": True,
                    "created": [],
                    "graphql_roundtrips": 0,
                    "airlock_passed": True,
                    "extra": {"planned_count": len(normalized)},
                },
            }

        if not normalized:
            return {
                "terminal": True,
                "receipt_kwargs": {
                    "status": "ok",
                    "repo": repo,
                    "epic": epic,
                    "dry_run": False,
                    "created": [],
                    "graphql_roundtrips": 0,
                    "airlock_passed": True,
                },
            }

        try:
            meta, resolve_rt, _ = _resolve_metadata(
                repo,
                all_labels,
                epic,
                refresh_cache=refresh_cache,
                cache_ttl_seconds=cache_ttl_seconds,
                transport=transport,
            )
            return {
                "terminal": False,
                "normalized": normalized,
                "meta": meta,
                "roundtrips": resolve_rt,
            }
        except (ValueError, GraphQLRequestError) as exc:
            return {
                "terminal": True,
                "receipt_kwargs": {
                    "status": "error",
                    "repo": repo,
                    "epic": epic,
                    "dry_run": False,
                    "created": [],
                    "graphql_roundtrips": 0,
                    "airlock_passed": True,
                    "extra": {"error": str(exc)},
                },
            }

    def _execute_plan(plan: dict[str, Any]) -> dict[str, Any]:
        if plan.get("terminal"):
            return dict(plan["receipt_kwargs"])

        roundtrips = int(plan["roundtrips"])
        meta = plan["meta"]
        normalized = plan["normalized"]
        try:
            created_nodes, create_rt = _execute_create_adaptive(
                meta["repo_id"],
                normalized,
                meta["label_id_map"],
                transport=transport,
            )
            roundtrips += create_rt

            created_ids = [str(node["id"]) for node in created_nodes if node.get("id")]
            epic_id = meta.get("epic_id")
            if epic is not None and epic_id and created_ids:
                roundtrips += _execute_link_adaptive(epic_id, created_ids, transport=transport)

            created_summary = [
                {
                    "number": node.get("number"),
                    "url": node.get("url"),
                    "epic": epic,
                    "title": node.get("title"),
                }
                for node in created_nodes
            ]
            return {
                "status": "ok",
                "repo": repo,
                "epic": epic,
                "dry_run": False,
                "created": created_summary,
                "graphql_roundtrips": roundtrips,
                "airlock_passed": True,
            }
        except (ValueError, GraphQLRequestError) as exc:
            return {
                "status": "error",
                "repo": repo,
                "epic": epic,
                "dry_run": False,
                "created": [],
                "graphql_roundtrips": roundtrips,
                "airlock_passed": True,
                "extra": {"error": str(exc)},
            }

    if HAS_SMARTSCRIPT_DEPOT and Comb is not None and FanOut is not None and Pipe is not None and AlgebraicResult is not None:
        def _normalize_step(raw_items: Any, _ctx: Any) -> Any:
            return AlgebraicResult(value=_normalize_items(raw_items), provenance="s0_deterministic")

        def _airlock_step(normalized: list[dict[str, Any]], ctx: Any) -> Any:
            airlock_ok, violations = check_items_airlock(normalized)
            if not airlock_ok:
                ctx.bindings["airlock_violations"] = violations
                return AlgebraicResult(
                    value=violations,
                    ok=False,
                    provenance="s0_deterministic",
                    verdict="VIOLATION",
                    error="airlock_blocked",
                )
            return AlgebraicResult(value=[], ok=True, provenance="s0_deterministic", verdict="ALIGNED")

        def _label_prep_step(normalized: list[dict[str, Any]], _ctx: Any) -> Any:
            labels = [lbl for item in normalized for lbl in item.get("labels", ())]
            return AlgebraicResult(value={"normalized": normalized, "labels": labels}, provenance="s0_deterministic")

        def _query_step(pair: tuple[list[str], dict[str, Any]], _ctx: Any) -> Any:
            _, prep = pair
            return AlgebraicResult(
                value=_plan_or_resolve(prep["normalized"], prep["labels"]),
                provenance="s0_deterministic",
            )

        def _execute_step(plan: dict[str, Any], _ctx: Any) -> Any:
            return AlgebraicResult(value=_execute_plan(plan), provenance="s0_deterministic")

        def _audit_step(receipt_kwargs: dict[str, Any], ctx: Any) -> Any:
            t0 = float(ctx.inputs.get("t0", time.perf_counter()))
            receipt = _build_receipt(
                **receipt_kwargs,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                secret_key=secret_key,
            )
            return AlgebraicResult(value=receipt, provenance="s0_deterministic")

        normalize_stage = Comb(_normalize_step, op="board_batch:normalize")
        airlock_stage = Comb(_airlock_step, op="board_batch:airlock")
        label_prep_stage = Comb(_label_prep_step, op="board_batch:prepare_labels")
        query_stage = Comb(_query_step, op="board_batch:query_plan")
        execute_stage = Comb(_execute_step, op="board_batch:execute")
        audit_stage = Comb(_audit_step, op="board_batch:audit_sign")

        return (
            normalize_stage
            >> FanOut(airlock_stage, label_prep_stage)
            >> query_stage
            >> execute_stage
            >> audit_stage
        )

    def _fallback_pipeline(raw_items: Any) -> dict[str, Any]:
        t0 = time.perf_counter()
        normalized = _normalize_items(raw_items)
        airlock_ok, violations = check_items_airlock(normalized)
        if not airlock_ok:
            return _build_receipt(
                status="airlock_blocked",
                repo=repo,
                epic=epic,
                dry_run=dry_run,
                created=[],
                graphql_roundtrips=0,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                airlock_passed=False,
                secret_key=secret_key,
                extra={"airlock_violations": violations},
            )
        labels = [lbl for item in normalized for lbl in item.get("labels", ())]
        receipt_kwargs = _execute_plan(_plan_or_resolve(normalized, labels))
        return _build_receipt(
            **receipt_kwargs,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            secret_key=secret_key,
        )

    return _fallback_pipeline


def run_board_batch(
    items: Sequence[Mapping[str, Any]] | None = None,
    *,
    repo: str = DEFAULT_REPO,
    epic: int | None = None,
    dry_run: bool = False,
    benchmark: bool = False,
    refresh_cache: bool = False,
    cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
    secret_key: str | None = None,
    transport: GraphQLTransport | None = None,
) -> dict[str, Any]:
    """Batch-mint, label, and link GitHub sub-issues via aliased GraphQL with S0 airlock."""
    t0 = time.perf_counter()
    pipeline = build_board_batch_pipeline(
        repo=repo,
        epic=epic,
        dry_run=dry_run,
        benchmark=benchmark,
        refresh_cache=refresh_cache,
        cache_ttl_seconds=cache_ttl_seconds,
        secret_key=secret_key,
        transport=transport,
    )
    if HAS_SMARTSCRIPT_DEPOT and ExecContext is not None:
        ctx = ExecContext(inputs={"t0": t0})
        res = pipeline(items, ctx)
        if not res.ok and res.verdict == "VIOLATION":
            return _build_receipt(
                status="airlock_blocked",
                repo=repo,
                epic=epic,
                dry_run=dry_run,
                created=[],
                graphql_roundtrips=0,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                airlock_passed=False,
                secret_key=secret_key,
                extra={"airlock_violations": ctx.bindings.get("airlock_violations", [])},
            )
        return dict(res.value)
    return dict(pipeline(items))


def register_subparser(subparsers: Any) -> argparse.ArgumentParser:
    """Register the ``board-batch`` CLI subcommand."""
    parser = subparsers.add_parser(NOZZLE_CLI_NAME, help=NOZZLE_SUMMARY)
    parser.add_argument("--epic", type=int, default=None, help="Parent epic issue number to link sub-issues under")
    parser.add_argument("--repo", type=str, default=DEFAULT_REPO, help="Target GitHub repository (owner/name)")
    parser.add_argument("--items-file", type=str, default=None, help="Path to JSON file containing issue item list")
    parser.add_argument("--items-json", type=str, default=None, help="Inline JSON array of issue items")
    parser.add_argument("--dry-run", action="store_true", help="Run airlock and return signed dry-run receipt without mutations")
    parser.add_argument("--benchmark", action="store_true", help="Execute one read-only live GraphQL resolve query and emit timing receipt")
    parser.add_argument("--json", action="store_true", help="Print full JSON receipt")
    return parser


def _load_items_from_args(args: argparse.Namespace) -> list[dict[str, Any]]:
    if getattr(args, "items_file", None):
        raw = json.loads(Path(args.items_file).read_text(encoding="utf-8"))
    elif getattr(args, "items_json", None):
        raw = json.loads(args.items_json)
    else:
        return []
    if not isinstance(raw, list):
        raise ValueError("Items payload must be a JSON array of objects")
    return [item for item in raw if isinstance(item, Mapping)]


def handle_cli(args: argparse.Namespace) -> int:
    """Execute the ``board-batch`` CLI subcommand."""
    try:
        items = _load_items_from_args(args)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        err_receipt = _build_receipt(
            status="error",
            repo=getattr(args, "repo", DEFAULT_REPO),
            epic=getattr(args, "epic", None),
            dry_run=bool(getattr(args, "dry_run", False)),
            created=[],
            graphql_roundtrips=0,
            elapsed_ms=0.0,
            airlock_passed=False,
            extra={"error": str(exc)},
        )
        print(json.dumps(err_receipt, sort_keys=True))
        return 1

    receipt = run_board_batch(
        items,
        repo=getattr(args, "repo", DEFAULT_REPO),
        epic=getattr(args, "epic", None),
        dry_run=bool(getattr(args, "dry_run", False)),
        benchmark=bool(getattr(args, "benchmark", False)),
    )
    if getattr(args, "json", False):
        print(json.dumps(receipt, sort_keys=True))
    else:
        print(
            f"[{receipt['status']}] repo={receipt['repo']} created={len(receipt['created'])} "
            f"roundtrips={receipt['graphql_roundtrips']} elapsed_ms={receipt['elapsed_ms']} "
            f"airlock_passed={receipt['airlock_passed']}"
        )
    if receipt["status"] in ("ok", "dry_run"):
        return 0
    if receipt["status"] == "airlock_blocked":
        return 2
    return 1


__all__ = [
    "DEFAULT_CACHE_TTL_SECONDS",
    "DEFAULT_REPO",
    "HAS_SMARTSCRIPT_DEPOT",
    "NOZZLE_CLI_NAME",
    "NOZZLE_ID",
    "NOZZLE_SUMMARY",
    "SCHEMA_VERSION",
    "GraphQLRequestError",
    "build_board_batch_pipeline",
    "build_create_issues_mutation",
    "build_link_sub_issues_mutation",
    "build_resolve_query",
    "check_items_airlock",
    "clear_metadata_cache",
    "handle_cli",
    "register_subparser",
    "run_board_batch",
]
