"""Founder creative smartscript packs (pure Python stdlib, S0 deterministic).

Provides four composable founder-facing workflows:
1. ``run_morning_ceo_briefing`` — git pulse, open PRs, decision inbox, 60s spoken script, and standalone HTML brief.
2. ``run_release_day_autopilot`` — pre-release hygiene, secret scan, conventional commit changelog bundle, and launch HTML kit.
3. ``run_user_friction_miner`` — signal gathering, signature clustering, and ready-to-mint Epic specs.
4. ``run_demo_magic_generator`` — grounded, timed interactive demo script derived from repo metadata and CLI entrypoints.
"""

# cli-only-intentional: reason=On-demand user-invoked SmartScript pack dispatched via fractalpus smartscripts run / fractalpus.commands expiry=2027-07-01
from __future__ import annotations

import datetime as _dt
import html
import inspect
import json
import os
import re
import subprocess
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    import tomllib as _tomllib  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - Python 3.10 fallback
    _tomllib = None  # type: ignore[assignment]

__all__ = [
    "run_demo_magic_generator",
    "run_morning_ceo_briefing",
    "run_release_day_autopilot",
    "run_user_friction_miner",
]

_MAX_SECRET_SCAN_BYTES = 512 * 1024
_SKIP_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".ops",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "dist",
    "build",
})
_SECRET_SCAN_SKIP_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
})
_SOURCE_EXTENSIONS = frozenset({
    ".py",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".rb",
    ".php",
    ".cs",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".sh",
    ".ps1",
    ".sql",
    ".yaml",
    ".yml",
    ".toml",
    ".md",
})

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws_access_key_id", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_classic_pat", re.compile(r"\bghp_[A-Za-z0-9]{36}\b")),
    ("github_fine_grained_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b")),
    ("openai_or_generic_sk", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
)

_CONVENTIONAL_RE = re.compile(
    r"^(?P<type>[a-zA-Z]+)(?:\((?P<scope>[^)]+)\))?(?P<breaking>!)?: (?P<desc>.+)$"
)
_MARKER_RE = re.compile(r"\b(TODO|FIXME|HACK|XXX)\b[:\s-]*(.*)")
_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_HEX_HASH_RE = re.compile(r"\b[0-9a-fA-F]{7,64}\b")
_LINE_NUM_RE = re.compile(r"(?:\bline\s+\d+|:\d+)", re.IGNORECASE)
_NUM_ID_RE = re.compile(r"\b\d+\b")
_NON_WORD_RE = re.compile(r"[^a-z0-9\s/_-]+")
_WHITESPACE_RE = re.compile(r"\s+")
_FENCED_BLOCK_RE = re.compile(
    r"```(?:sh|bash|shell|console|zsh|powershell|ps1|cmd)?\s*\r?\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)

_COMMIT_GROUP_ORDER: tuple[str, ...] = (
    "feat",
    "fix",
    "perf",
    "refactor",
    "docs",
    "test",
    "chore",
    "other",
)
_COMMIT_GROUP_TITLES: dict[str, str] = {
    "feat": "Features",
    "fix": "Fixes",
    "perf": "Performance",
    "refactor": "Refactors",
    "docs": "Documentation",
    "test": "Tests",
    "chore": "Chores",
    "other": "Other Changes",
}


def _now_iso() -> str:
    return _dt.datetime.now(tz=_dt.timezone.utc).replace(microsecond=0).isoformat()


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _resolve_repo_root(repo_root: str | os.PathLike[str]) -> Path:
    return Path(repo_root).expanduser().resolve()


def _run_git(
    repo_root: Path,
    args: list[str] | tuple[str, ...],
    *,
    timeout: int = 15,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (FileNotFoundError, OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)


def _invoke_with_matching_kwargs(func: Any, candidate_kwargs: dict[str, Any]) -> Any:
    sig = inspect.signature(func)
    accepts_var_kw = any(
        param.kind == inspect.Parameter.VAR_KEYWORD
        for param in sig.parameters.values()
    )
    if accepts_var_kw:
        return func(**candidate_kwargs)
    filtered = {
        key: value
        for key, value in candidate_kwargs.items()
        if key in sig.parameters
    }
    return func(**filtered)


def _is_binary_bytes(sample: bytes) -> bool:
    return b"\x00" in sample


def _read_text_if_safe(path: Path, *, max_bytes: int = _MAX_SECRET_SCAN_BYTES) -> str | None:
    try:
        stat = path.stat()
        if not path.is_file() or stat.st_size > max_bytes:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if _is_binary_bytes(raw[:4096]):
        return None
    return raw.decode("utf-8", errors="replace")


def _load_json_file(path: Path) -> Any:
    text = _read_text_if_safe(path, max_bytes=2 * 1024 * 1024)
    if text is None:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _strip_toml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def _parse_toml_fallback(text: str) -> dict[str, Any]:
    """Minimal pure-stdlib TOML parser covering tables and string values for Python 3.10."""
    root: dict[str, Any] = {}
    current = root
    for raw_line in text.splitlines():
        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]") and not line.startswith("[["):
            section_name = line[1:-1].strip()
            if not section_name:
                continue
            target = root
            for part in section_name.split("."):
                key = part.strip().strip('"').strip("'")
                if key not in target or not isinstance(target[key], dict):
                    target[key] = {}
                target = target[key]
            current = target
            continue
        if "=" not in line:
            continue
        raw_key, raw_val = line.split("=", 1)
        key = raw_key.strip().strip('"').strip("'")
        val = raw_val.strip()
        if not key:
            continue
        if (val.startswith('"') and val.endswith('"')) or (
            val.startswith("'") and val.endswith("'")
        ):
            parsed: Any = val[1:-1]
        elif val.lower() in {"true", "false"}:
            parsed = val.lower() == "true"
        elif re.fullmatch(r"-?\d+", val):
            parsed = int(val)
        else:
            parsed = val
        current[key] = parsed
    return root


def _load_toml_file(path: Path) -> dict[str, Any]:
    text = _read_text_if_safe(path, max_bytes=1024 * 1024)
    if text is None:
        return {}
    if _tomllib is not None:
        try:
            data = _tomllib.loads(text)
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}
    return _parse_toml_fallback(text)


def _parse_git_log(
    repo_root: Path,
    *,
    max_commits: int = 15,
    since_ref: str | None = None,
) -> list[dict[str, str]]:
    fmt = "%H%x1f%h%x1f%an%x1f%aI%x1f%s"
    args = ["log", f"--pretty=format:{fmt}"]
    if since_ref:
        args.append(f"{since_ref}..HEAD")
    else:
        args.extend(["-n", str(max(1, int(max_commits)))])
    rc, out, _ = _run_git(repo_root, args)
    if rc != 0 or not out.strip():
        return []
    commits: list[dict[str, str]] = []
    for line in out.splitlines():
        parts = line.split("\x1f", 4)
        if len(parts) != 5:
            continue
        full_hash, short_hash, author, date_iso, subject = parts
        commits.append({
            "hash": full_hash.strip(),
            "short_hash": short_hash.strip(),
            "author": author.strip(),
            "date": date_iso.strip(),
            "subject": subject.strip(),
        })
    return commits


def _extract_commits_from_context(context: Any) -> list[dict[str, str]]:
    if isinstance(context, list):
        raw_items = context
    elif isinstance(context, dict):
        for key in ("commits", "recent_commits", "history", "entries", "items"):
            candidate = context.get(key)
            if isinstance(candidate, list):
                raw_items = candidate
                break
        else:
            raw_items = []
    else:
        raw_items = []

    commits: list[dict[str, str]] = []
    for item in raw_items:
        if isinstance(item, dict):
            subject = str(
                item.get("subject")
                or item.get("message")
                or item.get("title")
                or item.get("summary")
                or ""
            ).strip()
            if not subject:
                continue
            full_hash = str(item.get("hash") or item.get("sha") or "").strip()
            short_hash = str(item.get("short_hash") or full_hash[:7] or "unknown").strip()
            commits.append({
                "hash": full_hash,
                "short_hash": short_hash,
                "author": str(item.get("author") or "unknown").strip(),
                "date": str(item.get("date") or item.get("timestamp") or "").strip(),
                "subject": subject,
            })
        elif isinstance(item, str) and item.strip():
            commits.append({
                "hash": "",
                "short_hash": "log",
                "author": "unknown",
                "date": "",
                "subject": item.strip(),
            })
    return commits


def _normalize_open_prs(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, dict):
        for key in ("open_prs", "prs", "items", "queue", "pull_requests"):
            if isinstance(raw.get(key), list):
                raw = raw[key]
                break
        else:
            return []
    if not isinstance(raw, list):
        return []
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(raw, start=1):
        if isinstance(item, dict):
            normalized.append({
                "number": item.get("number") or item.get("id") or idx,
                "title": str(item.get("title") or item.get("summary") or f"PR #{idx}").strip(),
                "status": str(item.get("status") or item.get("state") or "open").strip(),
                "author": str(item.get("author") or item.get("owner") or "unknown").strip(),
                "branch": str(item.get("branch") or item.get("head") or "").strip(),
            })
        elif isinstance(item, str) and item.strip():
            normalized.append({
                "number": idx,
                "title": item.strip(),
                "status": "open",
                "author": "unknown",
                "branch": "",
            })
    return normalized


def _normalize_decisions(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, dict):
        for key in ("decisions", "items", "inbox", "pending"):
            if isinstance(raw.get(key), list):
                raw = raw[key]
                break
        else:
            return []
    if not isinstance(raw, list):
        return []
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(raw, start=1):
        if isinstance(item, dict):
            normalized.append({
                "id": str(item.get("id") or f"DEC-{idx:03d}"),
                "title": str(
                    item.get("title") or item.get("question") or item.get("summary") or f"Decision {idx}"
                ).strip(),
                "priority": str(item.get("priority") or "medium").strip().lower(),
                "owner": str(item.get("owner") or "founder").strip(),
                "context": str(item.get("context") or item.get("reason") or "").strip(),
            })
        elif isinstance(item, str) and item.strip():
            normalized.append({
                "id": f"DEC-{idx:03d}",
                "title": item.strip(),
                "priority": "medium",
                "owner": "founder",
                "context": "",
            })
    return normalized


def _build_ceo_audio_script(
    repo_name: str,
    commits: list[dict[str, str]],
    prs: list[dict[str, Any]],
    decisions: list[dict[str, Any]],
) -> str:
    commit_count = len(commits)
    pr_count = len(prs)
    decision_count = len(decisions)
    top_commit = commits[0]["subject"] if commits else "no recent commits detected"
    top_author = commits[0]["author"] if commits else "the team"
    top_decision = (
        decisions[0]["title"]
        if decisions
        else "no blocking founder decisions waiting in the inbox"
    )
    pr_line = (
        f"There are {pr_count} open pull request{'s' if pr_count != 1 else ''} in flight, led by {prs[0]['title']}."
        if prs
        else "The pull request queue is clear with zero open items recorded locally."
    )
    lines = [
        f"Good morning. Here is your 60-second executive brief for {repo_name}.",
        (
            f"Engineering landed {commit_count} recent commit{'s' if commit_count != 1 else ''}. "
            f"The latest change from {top_author} is: {top_commit}."
        ),
        pr_line,
        (
            f"Your decision inbox has {decision_count} item{'s' if decision_count != 1 else ''}. "
            f"Top priority: {top_decision}."
        ),
        "Focus for today: unblock the top decision, move active pull requests to merge, and keep the release tree clean.",
    ]
    return " ".join(lines)


def _render_ceo_markdown(
    repo_name: str,
    generated_at: str,
    commits: list[dict[str, str]],
    prs: list[dict[str, Any]],
    decisions: list[dict[str, Any]],
    audio_script: str,
    composed_stages: list[dict[str, Any]],
) -> str:
    parts = [
        f"# Morning CEO Briefing — {repo_name}",
        "",
        f"*Generated: {generated_at}*",
        "",
        "## 1. Git Pulse",
        "",
    ]
    if commits:
        for commit in commits[:15]:
            parts.append(
                f"- `{commit['short_hash']}` {commit['subject']} ({commit['author']})"
            )
    else:
        parts.append("- No commits found in the current window.")

    parts.extend(["", "## 2. Open Pull Requests", ""])
    if prs:
        for pr in prs:
            branch_note = f" `{pr['branch']}`" if pr.get("branch") else ""
            parts.append(
                f"- **#{pr['number']}** {pr['title']} — *{pr['status']}* ({pr['author']}){branch_note}"
            )
    else:
        parts.append("- No open pull requests supplied or found in `.ops/`.")

    parts.extend(["", "## 3. Decision Inbox", ""])
    if decisions:
        for dec in decisions:
            ctx = f" — {dec['context']}" if dec.get("context") else ""
            parts.append(
                f"- **[{dec['priority'].upper()}] {dec['id']}**: {dec['title']} (owner: {dec['owner']}){ctx}"
            )
    else:
        parts.append("- Decision inbox is clear.")

    parts.extend([
        "",
        "## 4. 60-Second Spoken Briefing Script",
        "",
        f"> {audio_script}",
        "",
        "## 5. Composition Lineage",
        "",
    ])
    for stage in composed_stages:
        parts.append(
            f"- `{stage['stage']}` -> `{stage['uses']}` (port: `{stage['port']}`, source: `{stage['source']}`, fallback: `{stage['fallback_used']}`)"
        )
    return "\n".join(parts) + "\n"


def _render_ceo_html(
    repo_name: str,
    generated_at: str,
    commits: list[dict[str, str]],
    prs: list[dict[str, Any]],
    decisions: list[dict[str, Any]],
    audio_script: str,
) -> str:
    commit_rows = "\n".join(
        f'<li class="item" data-search="{_esc(c["short_hash"] + " " + c["subject"] + " " + c["author"])}">'
        f'<span class="badge">{_esc(c["short_hash"])}</span> '
        f'<strong>{_esc(c["subject"])}</strong> '
        f'<span class="meta">{_esc(c["author"])}</span></li>'
        for c in commits
    ) or '<li class="item empty">No commits found.</li>'

    pr_rows = "\n".join(
        f'<li class="item" data-search="{_esc(str(p["number"]) + " " + p["title"] + " " + p["status"] + " " + p["author"])}">'
        f'<span class="badge">#{_esc(p["number"])}</span> '
        f'<strong>{_esc(p["title"])}</strong> '
        f'<span class="meta">{_esc(p["status"])} &middot; {_esc(p["author"])}</span></li>'
        for p in prs
    ) or '<li class="item empty">No open pull requests recorded.</li>'

    dec_rows = "\n".join(
        f'<li class="item" data-search="{_esc(d["id"] + " " + d["title"] + " " + d["priority"] + " " + d["owner"])}">'
        f'<span class="badge prio-{_esc(d["priority"])}">{_esc(d["priority"].upper())}</span> '
        f'<strong>{_esc(d["title"])}</strong> '
        f'<span class="meta">{_esc(d["id"])} &middot; {_esc(d["owner"])}</span></li>'
        for d in decisions
    ) or '<li class="item empty">Decision inbox is clear.</li>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Morning CEO Briefing — {_esc(repo_name)}</title>
<style>
  :root {{
    color-scheme: light dark;
    --bg: #0f172a;
    --card: #1e293b;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --border: #334155;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }}
  header {{
    padding: 1.5rem 2rem;
    border-bottom: 1px solid var(--border);
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 1rem;
  }}
  main {{ max-width: 980px; margin: 0 auto; padding: 1.5rem; }}
  .controls {{
    display: flex;
    gap: 0.75rem;
    flex-wrap: wrap;
    margin-bottom: 1.25rem;
  }}
  input[type="search"] {{
    flex: 1 1 260px;
    padding: 0.6rem 0.85rem;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--card);
    color: var(--text);
  }}
  button {{
    padding: 0.6rem 0.9rem;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--card);
    color: var(--text);
    cursor: pointer;
    font-weight: 600;
  }}
  button:hover {{ border-color: var(--accent); }}
  .metrics {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
    gap: 0.75rem;
    margin-bottom: 1.25rem;
  }}
  .metric {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 0.9rem 1rem;
  }}
  .metric .value {{ font-size: 1.6rem; font-weight: 700; color: var(--accent); }}
  .metric .label {{ font-size: 0.85rem; color: var(--muted); }}
  section {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    margin-bottom: 1rem;
    overflow: hidden;
  }}
  .section-head {{
    width: 100%;
    text-align: left;
    border: 0;
    border-bottom: 1px solid var(--border);
    border-radius: 0;
    padding: 0.9rem 1.1rem;
    display: flex;
    justify-content: space-between;
    align-items: center;
    background: transparent;
  }}
  .section-body {{ padding: 0.9rem 1.1rem; }}
  .collapsed .section-body {{ display: none; }}
  ul {{ list-style: none; margin: 0; padding: 0; }}
  li.item {{
    padding: 0.5rem 0;
    border-bottom: 1px solid rgba(148, 163, 184, 0.14);
  }}
  li.item:last-child {{ border-bottom: 0; }}
  .badge {{
    display: inline-block;
    padding: 0.12rem 0.45rem;
    border-radius: 6px;
    font-size: 0.75rem;
    background: #0ea5e9;
    color: #082f49;
    font-weight: 700;
    margin-right: 0.4rem;
  }}
  .prio-high, .prio-critical, .prio-p0, .prio-p1 {{ background: #fb7185; color: #4c0519; }}
  .prio-low {{ background: #94a3b8; color: #0f172a; }}
  .meta {{ color: var(--muted); font-size: 0.85rem; margin-left: 0.4rem; }}
  .script-box {{
    background: rgba(15, 23, 42, 0.65);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0.9rem;
    white-space: pre-wrap;
  }}
  .hidden {{ display: none !important; }}
</style>
</head>
<body>
<header>
  <div>
    <h1 style="margin:0;font-size:1.4rem;">Morning CEO Briefing &mdash; {_esc(repo_name)}</h1>
    <div style="color:var(--muted);font-size:0.85rem;">Generated {_esc(generated_at)}</div>
  </div>
  <button type="button" id="copy-script-btn">Copy 60s Script</button>
</header>
<main>
  <div class="metrics">
    <div class="metric"><div class="value">{len(commits)}</div><div class="label">Recent Commits</div></div>
    <div class="metric"><div class="value">{len(prs)}</div><div class="label">Open PRs</div></div>
    <div class="metric"><div class="value">{len(decisions)}</div><div class="label">Decision Inbox</div></div>
  </div>
  <div class="controls">
    <input type="search" id="filter-input" placeholder="Filter commits, PRs, and decisions...">
    <button type="button" id="toggle-all-btn">Toggle All Sections</button>
  </div>
  <section>
    <button type="button" class="section-head" data-toggle>
      <span>60-Second Spoken Script</span><span>Toggle</span>
    </button>
    <div class="section-body">
      <div class="script-box" id="audio-script">{_esc(audio_script)}</div>
    </div>
  </section>
  <section>
    <button type="button" class="section-head" data-toggle>
      <span>Git Pulse ({len(commits)})</span><span>Toggle</span>
    </button>
    <div class="section-body"><ul>{commit_rows}</ul></div>
  </section>
  <section>
    <button type="button" class="section-head" data-toggle>
      <span>Open Pull Requests ({len(prs)})</span><span>Toggle</span>
    </button>
    <div class="section-body"><ul>{pr_rows}</ul></div>
  </section>
  <section>
    <button type="button" class="section-head" data-toggle>
      <span>Decision Inbox ({len(decisions)})</span><span>Toggle</span>
    </button>
    <div class="section-body"><ul>{dec_rows}</ul></div>
  </section>
</main>
<script>
(function() {{
  document.querySelectorAll('[data-toggle]').forEach(function(btn) {{
    btn.addEventListener('click', function() {{
      btn.closest('section').classList.toggle('collapsed');
    }});
  }});
  var toggleAllBtn = document.getElementById('toggle-all-btn');
  if (toggleAllBtn) {{
    var collapseNext = true;
    toggleAllBtn.addEventListener('click', function() {{
      document.querySelectorAll('main section').forEach(function(sec) {{
        sec.classList.toggle('collapsed', collapseNext);
      }});
      collapseNext = !collapseNext;
    }});
  }}
  var filterInput = document.getElementById('filter-input');
  if (filterInput) {{
    filterInput.addEventListener('input', function() {{
      var q = filterInput.value.trim().toLowerCase();
      document.querySelectorAll('li.item').forEach(function(li) {{
        if (li.classList.contains('empty')) return;
        var hay = (li.getAttribute('data-search') || '').toLowerCase();
        li.classList.toggle('hidden', q !== '' && hay.indexOf(q) === -1);
      }});
    }});
  }}
  var copyBtn = document.getElementById('copy-script-btn');
  if (copyBtn) {{
    copyBtn.addEventListener('click', function() {{
      var text = (document.getElementById('audio-script') || {{}}).textContent || '';
      if (navigator.clipboard && navigator.clipboard.writeText) {{
        navigator.clipboard.writeText(text).then(function() {{
          copyBtn.textContent = 'Copied!';
          setTimeout(function() {{ copyBtn.textContent = 'Copy 60s Script'; }}, 1500);
        }});
      }}
    }});
  }}
}})();
</script>
</body>
</html>
"""


def run_morning_ceo_briefing(
    repo_root: str | os.PathLike[str] = ".",
    max_commits: int = 15,
    open_prs: list[dict[str, Any]] | None = None,
    decision_inbox: list[dict[str, Any]] | None = None,
    output_dir: str | os.PathLike[str] | None = None,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a morning CEO briefing combining git pulse, open PRs, decisions, and HTML/audio outputs."""
    root = _resolve_repo_root(repo_root)
    repo_name = root.name or "repository"
    generated_at = _now_iso()
    ports_in = upstream_ports if isinstance(upstream_ports, dict) else {}
    composed_stages: list[dict[str, Any]] = []

    # Stage 1: Git Pulse via detective/git-archaeologist
    historical_context: Any = None
    if "HistoricalContext" in ports_in:
        historical_context = ports_in["HistoricalContext"]
        composed_stages.append({
            "stage": "git_pulse",
            "uses": "detective/git-archaeologist",
            "port": "HistoricalContext",
            "source": "upstream_ports",
            "fallback_used": False,
        })
        commits = _extract_commits_from_context(historical_context)
    else:
        try:
            from fractalpus.smartscripts.creative_packs.detective import (
                run_git_archaeologist,
            )

            detective_res = _invoke_with_matching_kwargs(
                run_git_archaeologist,
                {"repo_root": str(root), "max_commits": max_commits},
            )
            if isinstance(detective_res, dict):
                detective_ports = detective_res.get("ports")
                if isinstance(detective_ports, dict):
                    historical_context = detective_ports.get("HistoricalContext")
            composed_stages.append({
                "stage": "git_pulse",
                "uses": "detective/git-archaeologist",
                "port": "HistoricalContext",
                "source": "live_import",
                "fallback_used": False,
            })
            commits = _extract_commits_from_context(historical_context)
        except ImportError:
            commits = _parse_git_log(root, max_commits=max_commits)
            historical_context = {"commits": commits, "source": "git_log_fallback"}
            composed_stages.append({
                "stage": "git_pulse",
                "uses": "detective/git-archaeologist",
                "port": "HistoricalContext",
                "source": "git_log_fallback",
                "fallback_used": True,
            })

    # Stage 2: Open PRs & Decision Inbox
    prs_source = "arg" if open_prs is not None else "none"
    resolved_prs = _normalize_open_prs(open_prs) if open_prs is not None else []
    if open_prs is None:
        ops_dir = root / ".ops"
        for filename in ("open_prs.json", "prs.json", "pr_queue.json", "merge_train.json"):
            candidate = ops_dir / filename
            if candidate.is_file():
                loaded = _load_json_file(candidate)
                if loaded is not None:
                    resolved_prs = _normalize_open_prs(loaded)
                    prs_source = f".ops/{filename}"
                    break

    decisions_source = "none"
    resolved_decisions: list[dict[str, Any]] = []
    if decision_inbox is not None:
        resolved_decisions = _normalize_decisions(decision_inbox)
        decisions_source = "arg"
    elif "DecisionList" in ports_in:
        resolved_decisions = _normalize_decisions(ports_in["DecisionList"])
        decisions_source = "upstream_ports.DecisionList"
    else:
        inbox_path = root / ".ops" / "decision_inbox.json"
        if inbox_path.is_file():
            loaded_inbox = _load_json_file(inbox_path)
            if loaded_inbox is not None:
                resolved_decisions = _normalize_decisions(loaded_inbox)
                decisions_source = ".ops/decision_inbox.json"

    # Stage 3: Executive Artifacts
    audio_script = _build_ceo_audio_script(
        repo_name, commits, resolved_prs, resolved_decisions
    )
    markdown_brief = _render_ceo_markdown(
        repo_name,
        generated_at,
        commits,
        resolved_prs,
        resolved_decisions,
        audio_script,
        composed_stages,
    )
    html_artifact = _render_ceo_html(
        repo_name,
        generated_at,
        commits,
        resolved_prs,
        resolved_decisions,
        audio_script,
    )

    written_files: list[str] = []
    if output_dir is not None:
        out_path = Path(output_dir).expanduser().resolve()
        out_path.mkdir(parents=True, exist_ok=True)
        md_file = out_path / "morning-ceo-briefing.md"
        html_file = out_path / "morning-ceo-briefing.html"
        script_file = out_path / "morning-ceo-briefing-audio-script.txt"
        md_file.write_text(markdown_brief, encoding="utf-8")
        html_file.write_text(html_artifact, encoding="utf-8")
        script_file.write_text(audio_script + "\n", encoding="utf-8")
        written_files = [str(md_file), str(html_file), str(script_file)]

    has_repo = root.exists() and root.is_dir()
    ok = has_repo
    scope = "local_repo_snapshot" if has_repo else "none"
    unverified_remaining = [
        "audio_waveform_rendering",
        "live_github_pr_status",
    ]
    if not has_repo:
        unverified_remaining.insert(0, "repo_root_missing")

    return {
        "ok": ok,
        "pack_id": "founder/morning-ceo-briefing",
        "cost_tier": "s0_deterministic",
        "scope": scope,
        "unverified_remaining": unverified_remaining,
        "composed_stages": composed_stages,
        "audio_script": audio_script,
        "ports": {
            "MarkdownBrief": markdown_brief,
            "HtmlArtifact": html_artifact,
        },
        "summary": (
            f"Prepared morning CEO briefing for {repo_name}: "
            f"{len(commits)} commits, {len(resolved_prs)} open PRs, "
            f"{len(resolved_decisions)} decision items."
        ),
        "receipts": {
            "repo_root": str(root),
            "scope": scope,
            "unverified_remaining": unverified_remaining,
            "generated_at": generated_at,
            "commit_count": len(commits),
            "open_pr_count": len(resolved_prs),
            "open_pr_source": prs_source,
            "decision_count": len(resolved_decisions),
            "decision_source": decisions_source,
            "audio_script": audio_script,
            "written_files": written_files,
        },
    }


def _collect_files_for_secret_scan(repo_root: Path) -> list[Path]:
    rc, tracked_out, _ = _run_git(repo_root, ["ls-files", "-z"])
    if rc == 0:
        rel_paths: set[str] = set()
        for entry in tracked_out.split("\x00"):
            if entry:
                rel_paths.add(entry)
        st_rc, st_out, _ = _run_git(repo_root, ["status", "--porcelain", "-z"])
        if st_rc == 0:
            for item in st_out.split("\x00"):
                if len(item) > 3:
                    rel_paths.add(item[3:])
        result: list[Path] = []
        for rel in sorted(rel_paths):
            full = repo_root / rel
            if any(part in _SECRET_SCAN_SKIP_DIRS for part in Path(rel).parts):
                continue
            if full.is_file():
                result.append(full)
        return result

    walked: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = [d for d in sorted(dirnames) if d not in _SECRET_SCAN_SKIP_DIRS]
        for filename in sorted(filenames):
            walked.append(Path(dirpath) / filename)
    return walked


def _scan_secrets_in_repo(repo_root: Path) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    scanned_files = 0
    skipped_files = 0
    for path in _collect_files_for_secret_scan(repo_root):
        text = _read_text_if_safe(path, max_bytes=_MAX_SECRET_SCAN_BYTES)
        if text is None:
            skipped_files += 1
            continue
        scanned_files += 1
        try:
            rel = path.relative_to(repo_root).as_posix()
        except ValueError:
            rel = str(path)
        for line_no, line in enumerate(text.splitlines(), start=1):
            for rule_name, pattern in _SECRET_PATTERNS:
                if pattern.search(line):
                    findings.append({
                        "file": rel,
                        "line": line_no,
                        "rule": rule_name,
                    })
    return {
        "clean": len(findings) == 0,
        "finding_count": len(findings),
        "scanned_files": scanned_files,
        "skipped_files": skipped_files,
        "findings": findings,
    }


def _detect_version_and_tag(
    repo_root: Path,
    explicit_tag: str | None,
) -> tuple[str, str, str | None, dict[str, str]]:
    sources: dict[str, str] = {}
    pyproject_data = _load_toml_file(repo_root / "pyproject.toml")
    project_section = pyproject_data.get("project")
    if isinstance(project_section, dict) and project_section.get("version"):
        sources["pyproject_toml"] = str(project_section["version"]).strip()

    pkg_data = _load_json_file(repo_root / "package.json")
    if isinstance(pkg_data, dict) and pkg_data.get("version"):
        sources["package_json"] = str(pkg_data["version"]).strip()

    rc, tag_out, _ = _run_git(repo_root, ["describe", "--tags", "--abbrev=0"])
    latest_git_tag = tag_out.strip() if rc == 0 and tag_out.strip() else None
    if latest_git_tag:
        sources["git_latest_tag"] = latest_git_tag

    version = (
        sources.get("pyproject_toml")
        or sources.get("package_json")
        or (latest_git_tag.lstrip("v") if latest_git_tag else None)
        or "0.0.0"
    )
    resolved_tag = (
        str(explicit_tag).strip()
        if explicit_tag
        else f"v{version.lstrip('v')}"
    )
    return version, resolved_tag, latest_git_tag, sources


def _parse_conventional_commit(subject: str) -> tuple[str, str, bool]:
    match = _CONVENTIONAL_RE.match(subject.strip())
    if not match:
        return "other", "", False
    raw_type = match.group("type").lower()
    scope = (match.group("scope") or "").strip()
    is_breaking = bool(match.group("breaking"))
    mapped_type = raw_type if raw_type in _COMMIT_GROUP_TITLES else "other"
    return mapped_type, scope, is_breaking


def _render_release_changelog(
    repo_name: str,
    tag: str,
    since_ref: str | None,
    grouped: dict[str, list[dict[str, Any]]],
    hygiene: dict[str, Any],
    git_diff_summary: str | None,
) -> str:
    range_note = f"{since_ref}..HEAD" if since_ref else "recent history"
    lines = [
        f"# Release {tag} — {repo_name}",
        "",
        f"*Commit window: {range_note}*",
        "",
        "## Pre-Release Hygiene",
        "",
        f"- Working tree clean: `{'yes' if hygiene['tree_clean'] else 'no'}` ({hygiene['dirty_count']} dirty entries)",
        f"- Secret scan clean: `{'yes' if hygiene['secret_scan']['clean'] else 'no'}` ({hygiene['secret_scan']['finding_count']} findings across {hygiene['secret_scan']['scanned_files']} files)",
    ]
    if git_diff_summary:
        lines.extend(["", "## Upstream Diff Context", "", git_diff_summary.strip()])

    lines.extend(["", "## Changes", ""])
    any_change = False
    for group in _COMMIT_GROUP_ORDER:
        entries = grouped.get(group, [])
        if not entries:
            continue
        any_change = True
        lines.append(f"### {_COMMIT_GROUP_TITLES[group]}")
        lines.append("")
        for entry in entries:
            breaking = " **[BREAKING]**" if entry.get("breaking") else ""
            lines.append(
                f"- {entry['subject']} (`{entry['short_hash']}`){breaking}"
            )
        lines.append("")
    if not any_change:
        lines.append("- No commits found in the selected release window.")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _render_launch_kit_html(release_bundle: dict[str, Any]) -> str:
    repo_name = str(release_bundle.get("repo_name", "repository"))
    tag = str(release_bundle.get("tag", "v0.0.0"))
    highlights = release_bundle.get("highlights") or []
    changelog_md = str(release_bundle.get("changelog_markdown", ""))

    bullet_text = "\n".join(f"- {h}" for h in highlights[:5]) or "- Maintenance and reliability updates."
    x_post = (
        f"Shipping {repo_name} {tag}!\n\n"
        f"{bullet_text}\n\n"
        f"Full release notes inside."
    )
    linkedin_post = (
        f"We just released {repo_name} {tag} ({release_bundle.get('commit_count', 0)} commits).\n\n"
        f"Highlights:\n{bullet_text}\n\n"
        f"Built with clean release hygiene and verified changelog grouping."
    )
    highlight_items = "\n".join(
        f"<li>{_esc(h)}</li>" for h in highlights[:8]
    ) or "<li>Maintenance updates.</li>"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Release Day Launch Kit — {_esc(repo_name)} {_esc(tag)}</title>
<style>
  :root {{
    color-scheme: light dark;
    --bg: #0b1120;
    --card: #111c33;
    --text: #e5e7eb;
    --muted: #9ca3af;
    --accent: #22d3ee;
    --border: #253453;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }}
  main {{ max-width: 960px; margin: 0 auto; padding: 1.5rem; }}
  h1 {{ margin: 0 0 0.25rem; font-size: 1.5rem; }}
  .subtitle {{ color: var(--muted); margin-bottom: 1.25rem; }}
  .card {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 1rem 1.2rem;
    margin-bottom: 1rem;
  }}
  .card-head {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 0.6rem;
    gap: 0.5rem;
  }}
  pre {{
    margin: 0;
    padding: 0.85rem;
    border-radius: 8px;
    background: rgba(15, 23, 42, 0.75);
    border: 1px solid var(--border);
    white-space: pre-wrap;
    word-break: break-word;
    font-size: 0.88rem;
  }}
  button {{
    border: 1px solid var(--border);
    background: #172544;
    color: var(--text);
    padding: 0.45rem 0.8rem;
    border-radius: 8px;
    cursor: pointer;
    font-weight: 600;
  }}
  button:hover {{ border-color: var(--accent); }}
</style>
</head>
<body>
<main>
  <h1>Release Day Launch Kit &mdash; {_esc(repo_name)} {_esc(tag)}</h1>
  <div class="subtitle">{_esc(release_bundle.get("commit_count", 0))} commits grouped &middot; Standalone fallback launch kit</div>
  <div class="card">
    <div class="card-head"><strong>Highlights</strong></div>
    <ul>{highlight_items}</ul>
  </div>
  <div class="card">
    <div class="card-head"><strong>X / Twitter Snippet</strong><button type="button" data-copy="x-post">Copy</button></div>
    <pre id="x-post">{_esc(x_post)}</pre>
  </div>
  <div class="card">
    <div class="card-head"><strong>LinkedIn Snippet</strong><button type="button" data-copy="li-post">Copy</button></div>
    <pre id="li-post">{_esc(linkedin_post)}</pre>
  </div>
  <div class="card">
    <div class="card-head"><strong>Changelog / Release Notes</strong><button type="button" data-copy="changelog">Copy</button></div>
    <pre id="changelog">{_esc(changelog_md)}</pre>
  </div>
</main>
<script>
(function() {{
  document.querySelectorAll('[data-copy]').forEach(function(btn) {{
    btn.addEventListener('click', function() {{
      var target = document.getElementById(btn.getAttribute('data-copy'));
      if (!target) return;
      var text = target.textContent || '';
      if (navigator.clipboard && navigator.clipboard.writeText) {{
        navigator.clipboard.writeText(text).then(function() {{
          var prev = btn.textContent;
          btn.textContent = 'Copied!';
          setTimeout(function() {{ btn.textContent = prev; }}, 1400);
        }});
      }}
    }});
  }});
}})();
</script>
</body>
</html>
"""


def run_release_day_autopilot(
    repo_root: str | os.PathLike[str] = ".",
    tag: str | None = None,
    since_ref: str | None = None,
    output_dir: str | os.PathLike[str] | None = None,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run pre-release hygiene, secret scan, changelog bundle, and launch kit HTML generation."""
    root = _resolve_repo_root(repo_root)
    repo_name = root.name or "repository"
    ports_in = upstream_ports if isinstance(upstream_ports, dict) else {}
    composed_stages: list[dict[str, Any]] = []

    # Stage 1: Pre-Release Hygiene
    st_rc, st_out, _ = _run_git(root, ["status", "--porcelain"])
    dirty_entries = [line for line in st_out.splitlines() if line.strip()] if st_rc == 0 else []
    secret_scan = _scan_secrets_in_repo(root)
    version, resolved_tag, latest_git_tag, version_sources = _detect_version_and_tag(root, tag)
    hygiene: dict[str, Any] = {
        "tree_clean": len(dirty_entries) == 0,
        "dirty_count": len(dirty_entries),
        "dirty_preview": dirty_entries[:20],
        "secret_scan": secret_scan,
        "version_sources": version_sources,
    }

    # Stage 2: Conventional Commits Changelog Story -> ReleaseBundle
    effective_since = since_ref or latest_git_tag
    commits = _parse_git_log(root, max_commits=30, since_ref=effective_since)
    if not commits and effective_since:
        commits = _parse_git_log(root, max_commits=30, since_ref=None)

    grouped: dict[str, list[dict[str, Any]]] = {group: [] for group in _COMMIT_GROUP_ORDER}
    highlights: list[str] = []
    for commit in commits:
        c_type, scope, breaking = _parse_conventional_commit(commit["subject"])
        enriched = {
            **commit,
            "type": c_type,
            "scope": scope,
            "breaking": breaking,
        }
        grouped[c_type].append(enriched)
        if c_type in {"feat", "fix", "perf"} or breaking:
            highlights.append(commit["subject"])
    if not highlights:
        highlights = [c["subject"] for c in commits[:5]]

    git_diff_summary: str | None = None
    if "GitDiff" in ports_in:
        raw_diff = ports_in["GitDiff"]
        if isinstance(raw_diff, str):
            git_diff_summary = raw_diff[:1000]
        elif isinstance(raw_diff, dict):
            git_diff_summary = str(raw_diff.get("summary") or json.dumps(raw_diff)[:1000])

    changelog_md = _render_release_changelog(
        repo_name,
        resolved_tag,
        effective_since,
        grouped,
        hygiene,
        git_diff_summary,
    )
    release_bundle: dict[str, Any] = {
        "version": version,
        "tag": resolved_tag,
        "since_ref": effective_since,
        "repo_name": repo_name,
        "hygiene": hygiene,
        "commit_count": len(commits),
        "grouped_commits": grouped,
        "changelog_markdown": changelog_md,
        "highlights": highlights[:10],
    }
    if git_diff_summary:
        release_bundle["git_diff_summary"] = git_diff_summary

    # Stage 3: Launch Kit via creative/social-launch-kit
    html_artifact = ""
    try:
        from fractalpus.smartscripts.creative_packs.creative import (
            run_social_launch_kit,
        )

        creative_res = _invoke_with_matching_kwargs(
            run_social_launch_kit,
            {
                "repo_root": str(root),
                "upstream_ports": {"ReleaseBundle": release_bundle},
            },
        )
        if isinstance(creative_res, dict):
            creative_ports = creative_res.get("ports")
            if isinstance(creative_ports, dict):
                candidate_html = creative_ports.get("HtmlArtifact")
                if isinstance(candidate_html, dict):
                    candidate_html = candidate_html.get("content") or candidate_html.get("html")
                if isinstance(candidate_html, str) and candidate_html.strip():
                    html_artifact = candidate_html
        if not html_artifact:
            html_artifact = _render_launch_kit_html(release_bundle)
            composed_stages.append({
                "stage": "launch_kit",
                "uses": "creative/social-launch-kit",
                "port": "HtmlArtifact",
                "source": "builtin_launch_html_fallback",
                "fallback_used": True,
            })
        else:
            composed_stages.append({
                "stage": "launch_kit",
                "uses": "creative/social-launch-kit",
                "port": "HtmlArtifact",
                "source": "live_import",
                "fallback_used": False,
            })
    except ImportError:
        html_artifact = _render_launch_kit_html(release_bundle)
        composed_stages.append({
            "stage": "launch_kit",
            "uses": "creative/social-launch-kit",
            "port": "HtmlArtifact",
            "source": "builtin_launch_html_fallback",
            "fallback_used": True,
        })

    written_files: list[str] = []
    if output_dir is not None:
        out_path = Path(output_dir).expanduser().resolve()
        out_path.mkdir(parents=True, exist_ok=True)
        bundle_file = out_path / "release-bundle.json"
        changelog_file = out_path / "CHANGELOG-draft.md"
        html_file = out_path / "release-day-kit.html"
        bundle_file.write_text(json.dumps(release_bundle, indent=2) + "\n", encoding="utf-8")
        changelog_file.write_text(changelog_md, encoding="utf-8")
        html_file.write_text(html_artifact, encoding="utf-8")
        written_files = [str(bundle_file), str(changelog_file), str(html_file)]

    has_repo = root.exists() and root.is_dir()
    ok = bool(has_repo and secret_scan["finding_count"] == 0)
    scope = "local_release_bundle" if has_repo else "none"
    unverified_remaining = ["remote_ci_status", "remote_release_publication"]
    if not has_repo:
        unverified_remaining.insert(0, "repo_root_missing")
    if secret_scan["finding_count"] > 0:
        unverified_remaining.append("secret_findings_present")

    return {
        "ok": ok,
        "pack_id": "founder/release-day-autopilot",
        "cost_tier": "s0_deterministic",
        "scope": scope,
        "unverified_remaining": unverified_remaining,
        "composed_stages": composed_stages,
        "ports": {
            "ReleaseBundle": release_bundle,
            "HtmlArtifact": html_artifact,
        },
        "summary": (
            f"Prepared release bundle {resolved_tag} for {repo_name}: "
            f"{len(commits)} commits, tree_clean={hygiene['tree_clean']}, "
            f"secret_findings={secret_scan['finding_count']}."
        ),
        "receipts": {
            "repo_root": str(root),
            "scope": scope,
            "unverified_remaining": unverified_remaining,
            "version": version,
            "tag": resolved_tag,
            "since_ref": effective_since,
            "commit_count": len(commits),
            "hygiene": hygiene,
            "written_files": written_files,
        },
    }


def _normalize_signature(text: str) -> str:
    cleaned = text.lower()
    cleaned = _TIMESTAMP_RE.sub(" ", cleaned)
    cleaned = _UUID_RE.sub(" ", cleaned)
    cleaned = _HEX_HASH_RE.sub(" ", cleaned)
    cleaned = _LINE_NUM_RE.sub(" ", cleaned)
    cleaned = _NUM_ID_RE.sub(" ", cleaned)
    cleaned = _NON_WORD_RE.sub(" ", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > 80:
        cleaned = cleaned[:80].rstrip()
    return cleaned or "unspecified friction signal"


def _scan_repo_markers(repo_root: Path, *, max_signals: int = 200) -> list[dict[str, str]]:
    signals: list[dict[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = [d for d in sorted(dirnames) if d not in _SKIP_DIRS]
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if path.suffix.lower() not in _SOURCE_EXTENSIONS:
                continue
            text = _read_text_if_safe(path, max_bytes=256 * 1024)
            if text is None:
                continue
            try:
                rel = path.relative_to(repo_root).as_posix()
            except ValueError:
                rel = str(path)
            for line_no, line in enumerate(text.splitlines(), start=1):
                match = _MARKER_RE.search(line)
                if not match:
                    continue
                marker = match.group(1).upper()
                detail = match.group(2).strip(" \t-:*/#") or f"{marker} marker in {filename}"
                signals.append({
                    "source": "code_marker",
                    "text": detail,
                    "evidence": f"{rel}:{line_no} [{marker}] {detail}",
                })
                if len(signals) >= max_signals:
                    return signals
    return signals


def _extract_signals_from_events_jsonl(path: Path) -> list[dict[str, str]]:
    text = _read_text_if_safe(path, max_bytes=2 * 1024 * 1024)
    if text is None:
        return []
    signals: list[dict[str, str]] = []
    for line in text.splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        label = str(
            obj.get("message")
            or obj.get("error")
            or obj.get("event")
            or obj.get("summary")
            or obj.get("kind")
            or ""
        ).strip()
        if not label:
            continue
        signals.append({
            "source": "rsi_event",
            "text": label,
            "evidence": label,
        })
    return signals


def _priority_for_frequency(freq: int) -> str:
    if freq >= 5:
        return "p0"
    if freq >= 3:
        return "p1"
    if freq >= 2:
        return "p2"
    return "p3"


def run_user_friction_miner(
    repo_root: str | os.PathLike[str] = ".",
    events: list[Any] | None = None,
    issues: list[Any] | None = None,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Cluster user/ops/code friction signals into ranked ready-to-mint Epic specs."""
    root = _resolve_repo_root(repo_root)
    ports_in = upstream_ports if isinstance(upstream_ports, dict) else {}
    raw_signals: list[dict[str, str]] = []
    source_counts: Counter[str] = Counter()

    def _add_signal(source: str, text: str, evidence: str | None = None) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        raw_signals.append({
            "source": source,
            "text": cleaned,
            "evidence": (evidence or cleaned).strip(),
        })
        source_counts[source] += 1

    for ev in events or []:
        if isinstance(ev, dict):
            msg = str(ev.get("message") or ev.get("error") or ev.get("title") or ev.get("summary") or "")
            _add_signal("events", msg, str(ev.get("evidence") or msg))
        elif isinstance(ev, str):
            _add_signal("events", ev)

    for issue in issues or []:
        if isinstance(issue, dict):
            title = str(issue.get("title") or issue.get("summary") or issue.get("body") or "")
            _add_signal("issues", title, str(issue.get("url") or issue.get("id") or title))
        elif isinstance(issue, str):
            _add_signal("issues", issue)

    if "HistoricalContext" in ports_in:
        for commit in _extract_commits_from_context(ports_in["HistoricalContext"]):
            subject = commit["subject"]
            if re.search(r"\b(fix|bug|revert|hotfix|retry|timeout|error|fail)\b", subject, re.IGNORECASE):
                _add_signal("historical_context", subject, f"{commit['short_hash']}: {subject}")

    rsi_events_path = root / ".ops" / "rsi" / "events.jsonl"
    if rsi_events_path.is_file():
        for sig in _extract_signals_from_events_jsonl(rsi_events_path):
            _add_signal(sig["source"], sig["text"], sig["evidence"])

    for sig in _scan_repo_markers(root):
        _add_signal(sig["source"], sig["text"], sig["evidence"])

    clusters: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"count": 0, "sources": set(), "evidence": [], "sample_text": ""}
    )
    for sig in raw_signals:
        signature = _normalize_signature(sig["text"])
        bucket = clusters[signature]
        bucket["count"] += 1
        bucket["sources"].add(sig["source"])
        if not bucket["sample_text"]:
            bucket["sample_text"] = sig["text"]
        if len(bucket["evidence"]) < 5 and sig["evidence"] not in bucket["evidence"]:
            bucket["evidence"].append(sig["evidence"])

    ranked = sorted(
        clusters.items(),
        key=lambda item: (-item[1]["count"], item[0]),
    )
    decision_list: list[dict[str, Any]] = []
    for idx, (signature, bucket) in enumerate(ranked[:20], start=1):
        freq = int(bucket["count"])
        sources = sorted(bucket["sources"])
        priority = _priority_for_frequency(freq)
        title_text = bucket["sample_text"][:72].strip()
        if not title_text:
            title_text = signature
        decision_list.append({
            "id": f"EPIC-{idx:03d}",
            "title": f"Resolve friction: {title_text}",
            "signature": signature,
            "frequency": freq,
            "sources": sources,
            "priority": priority,
            "suggested_labels": ["epic", "friction", f"priority:{priority}", *sources[:2]],
            "sample_evidence": list(bucket["evidence"]),
            "acceptance_criteria": [
                f"Root cause matching signature `{signature}` is reproduced and eliminated.",
                "Regression test covers the failing or high-friction path.",
                "Follow-up scan confirms zero recurring signals for this cluster.",
            ],
        })

    md_lines = [
        f"# User Friction Miner Report — {root.name or 'repository'}",
        "",
        f"- Total signals ingested: **{len(raw_signals)}**",
        f"- Distinct clusters: **{len(clusters)}**",
        f"- Ready-to-mint Epics: **{len(decision_list)}**",
        "",
    ]
    if decision_list:
        md_lines.extend(["## Top Ranked Epics", ""])
        for epic in decision_list[:10]:
            md_lines.append(
                f"- **{epic['id']} [{epic['priority'].upper()}]** ({epic['frequency']}x, {', '.join(epic['sources'])}): {epic['title']}"
            )
    else:
        md_lines.append("No friction signals were detected across the inspected sources.")

    has_repo = root.exists() and root.is_dir()
    has_inputs = bool(events or issues or "HistoricalContext" in ports_in or has_repo)
    ok = has_inputs
    scope = "local_signal_mining" if has_inputs else "none"
    unverified_remaining = ["live_github_issues_fetch", "user_interview_validation"]
    if not has_inputs:
        unverified_remaining.insert(0, "no_repo_or_signal_sources")

    return {
        "ok": ok,
        "pack_id": "founder/user-friction-miner",
        "cost_tier": "s0_deterministic",
        "scope": scope,
        "unverified_remaining": unverified_remaining,
        "ports": {
            "DecisionList": decision_list,
            "MarkdownBrief": "\n".join(md_lines) + "\n",
        },
        "summary": (
            f"Mined {len(raw_signals)} friction signals into {len(clusters)} clusters "
            f"and {len(decision_list)} ready-to-mint Epics."
        ),
        "receipts": {
            "repo_root": str(root),
            "scope": scope,
            "unverified_remaining": unverified_remaining,
            "signal_count": len(raw_signals),
            "cluster_count": len(clusters),
            "epic_count": len(decision_list),
            "source_counts": dict(sorted(source_counts.items())),
        },
    }


def _format_time_range(start_sec: int, end_sec: int) -> str:
    return f"{start_sec // 60}:{start_sec % 60:02d}-{end_sec // 60}:{end_sec % 60:02d}"


def _extract_readme_commands(readme_path: Path, *, limit: int = 8) -> list[str]:
    text = _read_text_if_safe(readme_path, max_bytes=512 * 1024)
    if text is None:
        return []
    commands: list[str] = []
    seen: set[str] = set()
    for block in _FENCED_BLOCK_RE.findall(text):
        for raw_line in block.splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("#", "//")):
                continue
            if line.startswith("$ "):
                line = line[2:].strip()
            if line.startswith("> "):
                line = line[2:].strip()
            if not line or line in seen:
                continue
            seen.add(line)
            commands.append(line)
            if len(commands) >= limit:
                return commands
    return commands


def _discover_python_entrypoints(repo_root: Path, *, limit: int = 6) -> list[str]:
    entrypoints: list[str] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = [d for d in sorted(dirnames) if d not in _SKIP_DIRS]
        for filename in sorted(filenames):
            if filename in {"__main__.py", "cli.py"}:
                full = Path(dirpath) / filename
                try:
                    rel = full.relative_to(repo_root).as_posix()
                except ValueError:
                    rel = str(full)
                entrypoints.append(rel)
                if len(entrypoints) >= limit:
                    return entrypoints
    return entrypoints


def run_demo_magic_generator(
    repo_root: str | os.PathLike[str] = ".",
    duration_seconds: int = 60,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a grounded, timed interactive demo script from repository metadata and entrypoints."""
    root = _resolve_repo_root(repo_root)
    ports_in = upstream_ports if isinstance(upstream_ports, dict) else {}
    total_seconds = max(15, int(duration_seconds))

    pyproject = _load_toml_file(root / "pyproject.toml")
    project_meta = pyproject.get("project") if isinstance(pyproject.get("project"), dict) else {}
    pyproject_scripts = (
        project_meta.get("scripts")
        if isinstance(project_meta.get("scripts"), dict)
        else {}
    )
    package_json = _load_json_file(root / "package.json")
    pkg_dict = package_json if isinstance(package_json, dict) else {}
    pkg_scripts = pkg_dict.get("scripts") if isinstance(pkg_dict.get("scripts"), dict) else {}

    repo_name = str(
        project_meta.get("name")
        or pkg_dict.get("name")
        or root.name
        or "repository"
    ).strip()
    description = str(
        project_meta.get("description")
        or pkg_dict.get("description")
        or f"Interactive walkthrough for {repo_name}."
    ).strip()

    readme_commands = _extract_readme_commands(root / "README.md")
    py_entrypoints = _discover_python_entrypoints(root)

    discovered_commands: list[str] = []
    for script_name in sorted(pyproject_scripts.keys())[:4]:
        discovered_commands.append(f"{script_name} --help")
    for script_name in sorted(pkg_scripts.keys())[:4]:
        discovered_commands.append(f"npm run {script_name}")
    for cmd in readme_commands:
        if cmd not in discovered_commands:
            discovered_commands.append(cmd)
    if not discovered_commands and py_entrypoints:
        first_ep = py_entrypoints[0]
        if first_ep.endswith("__main__.py"):
            pkg_mod = first_ep[: -len("/__main__.py")].replace("/", ".")
            discovered_commands.append(f"python -m {pkg_mod} --help")
        else:
            discovered_commands.append(f"python {first_ep} --help")
    if not discovered_commands:
        discovered_commands.append("ls -la")

    repo_graph_note = ""
    if "RepoGraph" in ports_in:
        graph = ports_in["RepoGraph"]
        if isinstance(graph, dict):
            node_count = len(graph.get("nodes") or [])
            edge_count = len(graph.get("edges") or [])
            repo_graph_note = f"Repo graph context: {node_count} nodes, {edge_count} edges."
        elif isinstance(graph, str) and graph.strip():
            repo_graph_note = graph.strip()[:200]

    # Allocate 4 timed beats across total_seconds without any upper cap.
    raw_weights = (0.18, 0.30, 0.34, 0.18)
    edges = [0]
    acc = 0.0
    for weight in raw_weights[:-1]:
        acc += weight * total_seconds
        edges.append(round(acc))
    edges.append(total_seconds)

    cmd_1 = discovered_commands[0]
    cmd_2 = discovered_commands[1] if len(discovered_commands) > 1 else discovered_commands[0]
    cmd_3 = discovered_commands[2] if len(discovered_commands) > 2 else cmd_2

    beats = [
        {
            "window": _format_time_range(edges[0], edges[1]),
            "title": "Hook & Context",
            "command": f"cd {root.name or '.'}",
            "cue": f"Introduce {repo_name}: {description}",
            "expected_output": f"Terminal ready at repository root.{(' ' + repo_graph_note) if repo_graph_note else ''}",
        },
        {
            "window": _format_time_range(edges[1], edges[2]),
            "title": "First Command Proof",
            "command": cmd_1,
            "cue": "Show the fastest zero-setup entrypoint so the audience sees real output immediately.",
            "expected_output": "CLI usage or initial status summary prints cleanly with exit code 0.",
        },
        {
            "window": _format_time_range(edges[2], edges[3]),
            "title": "Core Workflow Action",
            "command": cmd_2,
            "cue": "Walk through the main capability and highlight how outputs are deterministic and inspectable.",
            "expected_output": f"Primary workflow runs cleanly; follow up with `{cmd_3}` if time allows.",
        },
        {
            "window": _format_time_range(edges[3], edges[4]),
            "title": "Wrap & Next Step",
            "command": cmd_3,
            "cue": "Close with the concrete takeaway and invite viewers to try the exact command locally.",
            "expected_output": "Audience leaves with a reproducible command and clear next action.",
        },
    ]

    md_lines = [
        f"# Demo Magic Script — {repo_name} ({total_seconds}s)",
        "",
        f"*{description}*",
        "",
        "## Timed Beats",
        "",
    ]
    for beat in beats:
        md_lines.extend([
            f"### {beat['window']} — {beat['title']}",
            f"- **Command:** `{beat['command']}`",
            f"- **Presenter cue:** {beat['cue']}",
            f"- **Expected output:** {beat['expected_output']}",
            "",
        ])

    has_repo = root.exists() and root.is_dir()
    ok = has_repo
    scope = "script_plan_only" if has_repo else "none"
    unverified_remaining = ["live_command_execution", "video_recording"]
    if not has_repo:
        unverified_remaining.insert(0, "repo_root_missing")

    return {
        "ok": ok,
        "pack_id": "founder/demo-magic-generator",
        "cost_tier": "s0_deterministic",
        "scope": scope,
        "unverified_remaining": unverified_remaining,
        "ports": {
            "MarkdownBrief": "\n".join(md_lines).rstrip() + "\n",
        },
        "summary": (
            f"Generated {total_seconds}s demo script for {repo_name} "
            f"with {len(beats)} timed beats from {len(discovered_commands)} discovered commands."
        ),
        "receipts": {
            "repo_root": str(root),
            "scope": scope,
            "unverified_remaining": unverified_remaining,
            "repo_name": repo_name,
            "duration_seconds": total_seconds,
            "pyproject_scripts": sorted(pyproject_scripts.keys()),
            "package_scripts": sorted(pkg_scripts.keys()),
            "readme_commands": readme_commands,
            "python_entrypoints": py_entrypoints,
            "discovered_commands": discovered_commands,
            "beat_count": len(beats),
        },
    }
