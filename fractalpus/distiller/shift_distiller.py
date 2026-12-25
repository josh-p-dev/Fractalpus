"""<500ms Cross-Shift Lossless Context Distillation & Handoff Compressor.

Distills active sub-trees, git SHAs, live PR states, active invariants, and open
blockers into crisp <=4KB lossless shift handoffs (SHIFT_HANDOFF.md +
SHIFT_HANDOFF.json) so L0/L1/L2/L3 rotations complete with zero momentum loss.

Hot path is 100% deterministic pure-stdlib with zero blocking network calls.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Mapping, Sequence

from fractalpus.consolidation.shift_compactor import (
    _ACTIVE_STATUSES,
    _atomic_write_json,
    _replace_with_retry,
    _unique_tmp_path,
    _utc_now_iso,
    classify_shift_card,
)

SCHEMA_VERSION = "1.0"
DEFAULT_MAX_BYTES = 4096

_ISSUE_RE = re.compile(r"#(\d+)\b")
_GIT_TIMEOUT_S = 2.0
_GH_TIMEOUT_S = 3.0


@dataclass(frozen=True)
class LosslessCheckReport:
    """Verification report proving critical structured IDs survived compression."""

    passed: bool
    within_budget: bool
    byte_size: int
    max_bytes: int
    elapsed_ms: float
    compression_tier: int
    required_count: int
    preserved_count: int
    missing_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DistillationResult:
    """Complete output of a cross-shift distillation run."""

    schema_version: str
    generated_utc: str
    repo: str
    git: dict[str, Any]
    subtree: list[dict[str, Any]]
    prs: list[dict[str, Any]]
    invariants: list[dict[str, Any]]
    blockers: list[dict[str, Any]]
    required_ids: list[str]
    markdown: str
    lossless_check: LosslessCheckReport

    @property
    def byte_size(self) -> int:
        return self.lossless_check.byte_size

    @property
    def elapsed_ms(self) -> float:
        return self.lossless_check.elapsed_ms

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_utc": self.generated_utc,
            "repo": self.repo,
            "git": self.git,
            "subtree": self.subtree,
            "prs": self.prs,
            "invariants": self.invariants,
            "blockers": self.blockers,
            "required_ids": self.required_ids,
            "byte_size": self.byte_size,
            "elapsed_ms": self.elapsed_ms,
            "lossless_check": self.lossless_check.to_dict(),
            "markdown": self.markdown,
        }


def _atomic_write_text(target: Path, text: str) -> None:
    """Atomically write UTF-8 text via temp file + fsync + os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _unique_tmp_path(target)
    encoded = text.encode("utf-8")
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(tmp_path, target)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _norm_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _truncate(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    if limit <= 0:
        return ""
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 1:
        return cleaned[:limit]
    return cleaned[: limit - 1].rstrip() + "~"


def _normalize_subtree_node(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    cid = _norm_str(raw.get("conversation_id") or raw.get("cid") or raw.get("id"))
    slot = _norm_str(raw.get("slot") or raw.get("name"))
    if not cid and not slot:
        return None
    status = _norm_str(raw.get("status") or "active").lower()
    if raw.get("retired") is True or raw.get("archived") is True:
        status = "retired"
    level = _norm_str(raw.get("level") or raw.get("tier") or "")
    role = _norm_str(raw.get("role") or "")
    parent = _norm_str(
        raw.get("parent_cid")
        or raw.get("parent_id")
        or raw.get("parent")
        or raw.get("parent_slot")
        or ""
    )
    issue = raw.get("issue") or raw.get("issue_number")
    pr = raw.get("pr") or raw.get("pr_number")
    children_raw = raw.get("children")
    children: list[str] = []
    if isinstance(children_raw, (list, tuple)):
        children = [_norm_str(c) for c in children_raw if _norm_str(c)]
    node: dict[str, Any] = {
        "cid": cid,
        "slot": slot,
        "level": level,
        "role": role,
        "status": status,
        "parent": parent,
        "children": children,
    }
    if issue is not None and _norm_str(issue):
        node["issue"] = _norm_str(issue).lstrip("#")
    if pr is not None and _norm_str(pr):
        node["pr"] = _norm_str(pr).lstrip("#")
    return node


def _extract_nodes_from_payload(payload: Any) -> list[dict[str, Any]]:
    raw_items: list[Any] = []
    if isinstance(payload, list):
        raw_items = payload
    elif isinstance(payload, dict):
        for key in ("active_shifts", "shifts", "nodes", "agents", "workers", "entries"):
            val = payload.get(key)
            if isinstance(val, list):
                raw_items.extend(val)
        slots = payload.get("slots")
        if isinstance(slots, dict):
            for slot_name, entry in slots.items():
                if isinstance(entry, dict):
                    merged = dict(entry)
                    merged.setdefault("slot", slot_name)
                    raw_items.append(merged)
        if not raw_items and (payload.get("conversation_id") or payload.get("cid")):
            raw_items.append(payload)

    nodes: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        node = _normalize_subtree_node(item)
        if node is None:
            continue
        if node["status"] not in _ACTIVE_STATUSES:
            continue
        dedup_key = (node["cid"], node["slot"])
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        nodes.append(node)
    return nodes


def harvest_subtree(
    *,
    repo_dir: Path | None = None,
    registry_path: Path | str | None = None,
    registry_data: Any = None,
) -> list[dict[str, Any]]:
    """Harvest active sub-tree nodes from injectable data, a file, or a shift-card directory."""
    if registry_data is not None:
        return _extract_nodes_from_payload(registry_data)

    target: Path | None = Path(registry_path) if registry_path else None
    if target is None and repo_dir is not None:
        for candidate in (
            repo_dir / ".ops" / "registry.json",
            repo_dir / ".ops" / "bus" / "registry.json",
            repo_dir / ".ops" / "bus",
        ):
            if candidate.exists():
                target = candidate
                break

    if target is None or not target.exists():
        return []

    if target.is_file():
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return []
        return _extract_nodes_from_payload(payload)

    if target.is_dir():
        nodes: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for child in sorted(target.glob("*.json")):
            is_compactable, _reason, meta = classify_shift_card(child)
            if is_compactable or not meta.get("is_shift_card"):
                continue
            try:
                raw = json.loads(child.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                raw = meta
            if not isinstance(raw, Mapping):
                continue
            node = _normalize_subtree_node(raw)
            if node is None or node["status"] not in _ACTIVE_STATUSES:
                continue
            dedup_key = (node["cid"], node["slot"])
            if dedup_key not in seen:
                seen.add(dedup_key)
                nodes.append(node)
        return nodes

    return []


def harvest_git_state(
    *,
    repo_dir: Path | None = None,
    git_state: Mapping[str, Any] | None = None,
    recent_commits_limit: int = 5,
) -> dict[str, Any]:
    """Harvest git HEAD SHA, branch, dirty state, and recent commits."""
    if git_state is not None:
        commits_raw = git_state.get("recent_commits") or []
        commits = [
            _norm_str(c) for c in commits_raw if _norm_str(c)
        ][:recent_commits_limit]
        return {
            "head_sha": _norm_str(git_state.get("head_sha") or git_state.get("sha")),
            "branch": _norm_str(git_state.get("branch")),
            "dirty": bool(git_state.get("dirty", False)),
            "dirty_files": int(git_state.get("dirty_files", 0) or 0),
            "recent_commits": commits,
        }

    result: dict[str, Any] = {
        "head_sha": "",
        "branch": "",
        "dirty": False,
        "dirty_files": 0,
        "recent_commits": [],
    }
    if repo_dir is None or not repo_dir.exists():
        return result

    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain=v2", "--branch"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
        if proc.returncode == 0:
            dirty_count = 0
            for line in proc.stdout.splitlines():
                if line.startswith("# branch.oid "):
                    oid = line[len("# branch.oid ") :].strip()
                    if oid != "(initial)":
                        result["head_sha"] = oid
                elif line.startswith("# branch.head "):
                    result["branch"] = line[len("# branch.head ") :].strip()
                elif line and not line.startswith("#"):
                    dirty_count += 1
            result["dirty_files"] = dirty_count
            result["dirty"] = dirty_count > 0
    except (OSError, subprocess.SubprocessError):
        return result

    if recent_commits_limit > 0:
        try:
            log_proc = subprocess.run(
                ["git", "log", f"-n{int(recent_commits_limit)}", "--pretty=format:%h %s"],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT_S,
                check=False,
            )
            if log_proc.returncode == 0:
                result["recent_commits"] = [
                    line.strip() for line in log_proc.stdout.splitlines() if line.strip()
                ]
        except (OSError, subprocess.SubprocessError):
            pass

    return result


def _normalize_pr(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    number = raw.get("number") or raw.get("pr") or raw.get("id")
    num_str = _norm_str(number).lstrip("#")
    if not num_str:
        return None
    sha = _norm_str(raw.get("headRefOid") or raw.get("head_sha") or raw.get("sha"))
    return {
        "number": num_str,
        "title": _norm_str(raw.get("title")),
        "state": _norm_str(raw.get("state") or "OPEN").upper(),
        "branch": _norm_str(raw.get("headRefName") or raw.get("branch")),
        "head_sha": sha[:12] if sha else "",
        "mergeable": _norm_str(raw.get("mergeable")),
        "is_draft": bool(raw.get("isDraft") or raw.get("draft") or False),
    }


def harvest_prs(
    *,
    repo_dir: Path | None = None,
    prs_json_path: Path | str | None = None,
    prs_data: Any = None,
    fetch_live_prs: bool = False,
) -> list[dict[str, Any]]:
    """Harvest live PR states from injectable snapshot or optional bounded gh call."""
    payload: Any = prs_data
    if payload is None and prs_json_path is not None:
        path = Path(prs_json_path)
        if path.is_file():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                payload = []
    elif payload is None and fetch_live_prs and repo_dir is not None:
        try:
            proc = subprocess.run(
                [
                    "gh",
                    "pr",
                    "list",
                    "--json",
                    "number,title,state,headRefName,headRefOid,mergeable,isDraft",
                ],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                timeout=_GH_TIMEOUT_S,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                payload = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            payload = []

    raw_list: list[Any] = []
    if isinstance(payload, list):
        raw_list = payload
    elif isinstance(payload, dict):
        for key in ("prs", "pull_requests", "items"):
            if isinstance(payload.get(key), list):
                raw_list = payload[key]
                break

    prs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_list:
        if not isinstance(item, Mapping):
            continue
        pr = _normalize_pr(item)
        if pr is None or pr["number"] in seen:
            continue
        seen.add(pr["number"])
        prs.append(pr)
    return prs


def _normalize_item(raw: Any, default_prefix: str, idx: int) -> dict[str, Any] | None:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        return {"id": f"{default_prefix}-{idx}", "summary": text, "severity": ""}
    if isinstance(raw, Mapping):
        item_id = _norm_str(raw.get("id") or raw.get("blocker_id") or raw.get("scar_id"))
        summary = _norm_str(
            raw.get("summary") or raw.get("title") or raw.get("description") or raw.get("rule")
        )
        if not item_id and not summary:
            return None
        return {
            "id": item_id or f"{default_prefix}-{idx}",
            "summary": summary,
            "severity": _norm_str(raw.get("severity") or raw.get("priority")),
        }
    return None


def harvest_invariants(
    *,
    repo_dir: Path | None = None,
    invariants_file: Path | str | None = None,
    invariants_data: Any = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Harvest active invariants/goals/scars and open blockers."""
    payload: Any = invariants_data
    if payload is None and invariants_file is not None:
        path = Path(invariants_file)
        if path.is_file():
            try:
                raw_text = path.read_text(encoding="utf-8")
                if path.suffix.lower() == ".json":
                    payload = json.loads(raw_text)
                else:
                    lines = [
                        ln.lstrip("-* ").strip()
                        for ln in raw_text.splitlines()
                        if ln.strip() and not ln.lstrip().startswith("#")
                    ]
                    payload = {"invariants": lines}
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                payload = {}
    elif payload is None and repo_dir is not None:
        mission_path = repo_dir / ".ops" / "MISSION.json"
        if mission_path.is_file():
            try:
                mission = json.loads(mission_path.read_text(encoding="utf-8"))
                if (
                    isinstance(mission, dict)
                    and _norm_str(mission.get("status")).lower() == "active"
                    and mission.get("superseded_by") is None
                ):
                    payload = mission
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                payload = {}

    invariants: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []

    if isinstance(payload, list):
        for i, item in enumerate(payload, start=1):
            norm = _normalize_item(item, "INV", i)
            if norm:
                invariants.append(norm)
        return invariants, blockers

    if isinstance(payload, Mapping):
        inv_raw: list[Any] = []
        for key in ("invariants", "goals", "scars", "active_invariants"):
            val = payload.get(key)
            if isinstance(val, list):
                inv_raw.extend(val)
            elif isinstance(val, str) and val.strip():
                inv_raw.append(val.strip())
        if isinstance(payload.get("goal"), str) and payload["goal"].strip():
            inv_raw.insert(0, {"id": "GOAL", "summary": payload["goal"].strip()})
        for i, item in enumerate(inv_raw, start=1):
            norm = _normalize_item(item, "INV", i)
            if norm:
                invariants.append(norm)

        blk_raw: list[Any] = []
        for key in ("blockers", "open_blockers"):
            val = payload.get(key)
            if isinstance(val, list):
                blk_raw.extend(val)
        for i, item in enumerate(blk_raw, start=1):
            norm = _normalize_item(item, "BLK", i)
            if norm:
                blockers.append(norm)

    return invariants, blockers


def collect_required_ids(
    git: Mapping[str, Any],
    subtree: Sequence[Mapping[str, Any]],
    prs: Sequence[Mapping[str, Any]],
    invariants: Sequence[Mapping[str, Any]],
    blockers: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Collect all critical structured identifiers that MUST survive compression."""
    required: list[str] = []
    seen: set[str] = set()

    def _add(token: str) -> None:
        cleaned = token.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            required.append(cleaned)

    head_sha = _norm_str(git.get("head_sha"))
    if head_sha:
        _add(head_sha[:12])

    for node in subtree:
        if node.get("cid"):
            _add(str(node["cid"]))
        if node.get("issue"):
            _add(f"#{node['issue']}")
        if node.get("pr"):
            _add(f"#{node['pr']}")

    for pr in prs:
        if pr.get("number"):
            _add(f"#{pr['number']}")

    for blk in blockers:
        if blk.get("id"):
            _add(str(blk["id"]))
        for match in _ISSUE_RE.findall(_norm_str(blk.get("summary"))):
            _add(f"#{match}")

    for inv in invariants:
        for match in _ISSUE_RE.findall(_norm_str(inv.get("summary"))):
            _add(f"#{match}")

    return required


def verify_lossless(
    markdown: str,
    required_ids: Sequence[str],
    *,
    max_bytes: int,
    elapsed_ms: float,
    compression_tier: int,
) -> LosslessCheckReport:
    """Verify every critical structured ID is preserved and byte budget is met."""
    byte_size = len(markdown.encode("utf-8"))
    missing = [rid for rid in required_ids if rid not in markdown]
    within_budget = byte_size <= max_bytes
    passed = within_budget and len(missing) == 0
    return LosslessCheckReport(
        passed=passed,
        within_budget=within_budget,
        byte_size=byte_size,
        max_bytes=max_bytes,
        elapsed_ms=round(elapsed_ms, 3),
        compression_tier=compression_tier,
        required_count=len(required_ids),
        preserved_count=len(required_ids) - len(missing),
        missing_ids=missing,
    )


def _render_tier0(
    generated_utc: str,
    repo: str,
    git: Mapping[str, Any],
    subtree: Sequence[Mapping[str, Any]],
    prs: Sequence[Mapping[str, Any]],
    invariants: Sequence[Mapping[str, Any]],
    blockers: Sequence[Mapping[str, Any]],
) -> str:
    lines: list[str] = [
        "# SHIFT_HANDOFF",
        f"- generated_utc: {generated_utc}",
        f"- repo: {repo}",
        (
            f"- git: branch={git.get('branch') or 'unknown'} "
            f"sha={git.get('head_sha') or 'none'} "
            f"dirty={bool(git.get('dirty'))}({int(git.get('dirty_files', 0))})"
        ),
    ]
    commits = git.get("recent_commits") or []
    if commits:
        lines.append("## Recent Commits")
        for c in commits:
            lines.append(f"- {c}")

    if subtree:
        lines.append("## Active Sub-Tree")
        for n in subtree:
            parts = [f"cid={n['cid']}" if n["cid"] else "cid=none"]
            if n["slot"]:
                parts.append(f"slot={n['slot']}")
            if n["level"]:
                parts.append(f"level={n['level']}")
            if n["role"]:
                parts.append(f"role={n['role']}")
            parts.append(f"status={n['status']}")
            if n["parent"]:
                parts.append(f"parent={n['parent']}")
            if n.get("issue"):
                parts.append(f"issue=#{n['issue']}")
            if n.get("pr"):
                parts.append(f"pr=#{n['pr']}")
            lines.append("- " + " ".join(parts))

    if prs:
        lines.append("## Live PRs")
        for pr in prs:
            draft = " DRAFT" if pr.get("is_draft") else ""
            sha_part = f" sha={pr['head_sha']}" if pr.get("head_sha") else ""
            lines.append(
                f"- #{pr['number']} [{pr['state']}{draft}]{sha_part} "
                f"({pr['branch']}) {pr['title']}"
            )

    if blockers:
        lines.append("## Open Blockers")
        for b in blockers:
            sev = f"[{b['severity']}] " if b.get("severity") else ""
            lines.append(f"- {b['id']}: {sev}{b['summary']}")

    if invariants:
        lines.append("## Active Invariants")
        for inv in invariants:
            lines.append(f"- {inv['id']}: {inv['summary']}")

    return "\n".join(lines) + "\n"


def _render_tier1(
    generated_utc: str,
    repo: str,
    git: Mapping[str, Any],
    subtree: Sequence[Mapping[str, Any]],
    prs: Sequence[Mapping[str, Any]],
    invariants: Sequence[Mapping[str, Any]],
    blockers: Sequence[Mapping[str, Any]],
) -> str:
    sha = _norm_str(git.get("head_sha"))[:12] or "none"
    lines: list[str] = [
        f"# SHIFT_HANDOFF {generated_utc} | {Path(repo).name}",
        f"git: {git.get('branch') or '?'}@{sha} dirty={int(git.get('dirty_files', 0))}",
    ]
    if subtree:
        lines.append("## Tree")
        for n in subtree:
            extra = []
            if n.get("parent"):
                extra.append(f"p={n['parent'][:12]}")
            if n.get("issue"):
                extra.append(f"#{n['issue']}")
            if n.get("pr"):
                extra.append(f"PR#{n['pr']}")
            suffix = (" " + " ".join(extra)) if extra else ""
            lines.append(
                f"- {n['slot'] or '-'}|{n['level'] or '-'}|{n['status']}|{n['cid']}{suffix}"
            )
    if prs:
        lines.append("## PRs")
        for pr in prs:
            lines.append(
                f"- #{pr['number']}|{pr['state']}|{pr.get('head_sha', '')[:7]}|{_truncate(pr['title'], 40)}"
            )
    if blockers:
        lines.append("## Blockers")
        for b in blockers:
            lines.append(f"- {b['id']}: {_truncate(b['summary'], 60)}")
    if invariants:
        lines.append("## Invariants")
        for inv in invariants:
            lines.append(f"- {inv['id']}: {_truncate(inv['summary'], 50)}")
    return "\n".join(lines) + "\n"


def _render_tier2(
    generated_utc: str,
    git: Mapping[str, Any],
    subtree: Sequence[Mapping[str, Any]],
    prs: Sequence[Mapping[str, Any]],
    invariants: Sequence[Mapping[str, Any]],
    blockers: Sequence[Mapping[str, Any]],
) -> str:
    sha = _norm_str(git.get("head_sha"))[:12] or "none"
    lines: list[str] = [
        f"# HANDOFF {generated_utc} {git.get('branch') or '?'}@{sha} d={int(git.get('dirty_files', 0))}"
    ]
    if subtree:
        entries = []
        for n in subtree:
            tag = n["cid"] or n["slot"]
            if n.get("issue"):
                tag += f"(#{n['issue']})"
            if n.get("pr"):
                tag += f"(PR#{n['pr']})"
            entries.append(tag)
        lines.append("TREE: " + " ".join(entries))
    if prs:
        lines.append("PRS: " + " ".join(f"#{pr['number']}:{pr['state'][:1]}" for pr in prs))
    if blockers:
        blk_tokens = []
        for b in blockers:
            refs = " ".join(f"#{m}" for m in _ISSUE_RE.findall(_norm_str(b.get("summary"))))
            blk_tokens.append(f"{b['id']}({refs})" if refs else b["id"])
        lines.append("BLK: " + " ".join(blk_tokens))
    if invariants:
        inv_refs = []
        for inv in invariants:
            for m in _ISSUE_RE.findall(_norm_str(inv.get("summary"))):
                inv_refs.append(f"#{m}")
        if inv_refs:
            lines.append("INV_REFS: " + " ".join(dict.fromkeys(inv_refs)))
    return "\n".join(lines) + "\n"


def _render_tier3_id_floor(
    git: Mapping[str, Any],
    required_ids: Sequence[str],
    max_bytes: int,
) -> str:
    sha = _norm_str(git.get("head_sha"))[:12] or "none"
    header = f"# HANDOFF @{sha}\nIDS:"
    out = header
    for rid in required_ids:
        candidate = f"{out} {rid}"
        if len((candidate + "\n").encode("utf-8")) > max_bytes:
            break
        out = candidate
    return out + "\n"


def _compress_markdown(
    *,
    generated_utc: str,
    repo: str,
    git: Mapping[str, Any],
    subtree: Sequence[Mapping[str, Any]],
    prs: Sequence[Mapping[str, Any]],
    invariants: Sequence[Mapping[str, Any]],
    blockers: Sequence[Mapping[str, Any]],
    required_ids: Sequence[str],
    max_bytes: int,
) -> tuple[str, int]:
    candidates = [
        (0, _render_tier0(generated_utc, repo, git, subtree, prs, invariants, blockers)),
        (1, _render_tier1(generated_utc, repo, git, subtree, prs, invariants, blockers)),
        (2, _render_tier2(generated_utc, git, subtree, prs, invariants, blockers)),
    ]
    for tier, text in candidates:
        if len(text.encode("utf-8")) <= max_bytes:
            return text, tier
    return _render_tier3_id_floor(git, required_ids, max_bytes), 3


def write_handoff_artifacts(
    result: DistillationResult,
    *,
    out_md: Path | str | None = None,
    out_json: Path | str | None = None,
) -> dict[str, str]:
    """Atomically write SHIFT_HANDOFF.md and/or SHIFT_HANDOFF.json."""
    written: dict[str, str] = {}
    if out_md is not None:
        md_path = Path(out_md)
        _atomic_write_text(md_path, result.markdown)
        written["markdown"] = str(md_path)
    if out_json is not None:
        json_path = Path(out_json)
        _atomic_write_json(json_path, result.to_dict())
        written["json"] = str(json_path)
    return written


def distill_shift_context(
    *,
    repo_dir: Path | str | None = None,
    registry_path: Path | str | None = None,
    registry_data: Any = None,
    git_state: Mapping[str, Any] | None = None,
    prs_json_path: Path | str | None = None,
    prs_data: Any = None,
    fetch_live_prs: bool = False,
    invariants_file: Path | str | None = None,
    invariants_data: Any = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    out_md: Path | str | None = None,
    out_json: Path | str | None = None,
) -> DistillationResult:
    """Run deterministic <500ms cross-shift context distillation and lossless compression."""
    t0 = time.perf_counter()
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")

    resolved_repo = Path(repo_dir).expanduser().resolve() if repo_dir else Path.cwd().resolve()
    generated_utc = _utc_now_iso()

    subtree = harvest_subtree(
        repo_dir=resolved_repo,
        registry_path=registry_path,
        registry_data=registry_data,
    )
    git = harvest_git_state(repo_dir=resolved_repo, git_state=git_state)
    prs = harvest_prs(
        repo_dir=resolved_repo,
        prs_json_path=prs_json_path,
        prs_data=prs_data,
        fetch_live_prs=fetch_live_prs,
    )
    invariants, blockers = harvest_invariants(
        repo_dir=resolved_repo,
        invariants_file=invariants_file,
        invariants_data=invariants_data,
    )
    required_ids = collect_required_ids(git, subtree, prs, invariants, blockers)

    markdown, tier = _compress_markdown(
        generated_utc=generated_utc,
        repo=str(resolved_repo),
        git=git,
        subtree=subtree,
        prs=prs,
        invariants=invariants,
        blockers=blockers,
        required_ids=required_ids,
        max_bytes=max_bytes,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    report = verify_lossless(
        markdown,
        required_ids,
        max_bytes=max_bytes,
        elapsed_ms=elapsed_ms,
        compression_tier=tier,
    )
    result = DistillationResult(
        schema_version=SCHEMA_VERSION,
        generated_utc=generated_utc,
        repo=str(resolved_repo),
        git=git,
        subtree=subtree,
        prs=prs,
        invariants=invariants,
        blockers=blockers,
        required_ids=required_ids,
        markdown=markdown,
        lossless_check=report,
    )
    if out_md is not None or out_json is not None:
        write_handoff_artifacts(result, out_md=out_md, out_json=out_json)
    return result
