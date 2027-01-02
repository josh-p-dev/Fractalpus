"""Detective creative pack: deterministic repo archaeology, flake checks, dead code, perf, and dependency audits."""
# cli-only-intentional: reason=On-demand user-invoked SmartScript pack dispatched via fractalpus smartscripts run / fractalpus.commands expiry=2027-07-01

from __future__ import annotations

import ast
import cProfile
import importlib.util
import io
import json
import os
import pstats
import re
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None

__all__ = [
    "run_dead_code_and_bloat_reaper",
    "run_dependency_time_bomb",
    "run_flaky_test_exorcist",
    "run_git_archaeologist",
    "run_perf_flamegraph_hunter",
]

_SKIP_DIRS = frozenset(
    {
        ".git",
        ".ops",
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        "dist",
        "build",
        ".tox",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
)

_ISSUE_REF_RE = re.compile(r"#(\d+)\b")
_IMPORT_TIME_RE = re.compile(r"^\s*import time:\s*(\d+)\s*\|\s*(\d+)\s*\|\s*(.+?)\s*$")
_MODULE_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*")
_PEP503_RE = re.compile(r"[-_.]+")
_REQ_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")
_VCS_PREFIXES = ("git+", "hg+", "svn+", "bzr+", "http://", "https://", "ssh://", "file:")


def _norm_repo_root(repo_root: str | Path) -> Path:
    return Path(repo_root).expanduser().resolve()


def _error_result(
    pack_id: str,
    summary: str,
    port_key: str | None = None,
    receipts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ports: dict[str, Any] = {}
    if port_key:
        ports[port_key] = {}
    return {
        "ok": False,
        "pack_id": pack_id,
        "cost_tier": "s0_deterministic",
        "ports": ports,
        "summary": summary,
        "receipts": receipts or {},
    }


def _safe_tail(text: str, limit: int = 800) -> str:
    if len(text) <= limit:
        return text
    return text[-limit:]


def _resolve_within_root(root: Path, rel_path: str) -> Path | None:
    candidate = (root / rel_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


# ---------------------------------------------------------------------------
# 1. detective/git-archaeologist
# ---------------------------------------------------------------------------


def _parse_shortstat(text: str) -> tuple[int, int, int]:
    files = 0
    insertions = 0
    deletions = 0
    m_files = re.search(r"(\d+)\s+files?\s+changed", text)
    if m_files:
        files = int(m_files.group(1))
    m_ins = re.search(r"(\d+)\s+insertions?\(\+\)", text)
    if m_ins:
        insertions = int(m_ins.group(1))
    m_del = re.search(r"(\d+)\s+deletions?\(-\)", text)
    if m_del:
        deletions = int(m_del.group(1))
    return files, insertions, deletions


def run_git_archaeologist(
    repo_root: str | Path = ".",
    target_path: str | None = None,
    symbol: str | None = None,
    max_commits: int = 25,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Inspect git history, churn hotspots, authors, and issue references."""
    pack_id = "detective/git-archaeologist"
    _ = upstream_ports if isinstance(upstream_ports, dict) else {}
    t0 = time.perf_counter()

    if isinstance(max_commits, bool) or not isinstance(max_commits, int) or max_commits < 1:
        return _error_result(
            pack_id,
            f"Invalid max_commits={max_commits!r}; expected integer >= 1.",
            port_key="HistoricalContext",
            receipts={"max_commits": max_commits},
        )

    root = _norm_repo_root(repo_root)
    if not root.exists():
        return _error_result(
            pack_id,
            f"Repository root does not exist: {root}",
            port_key="HistoricalContext",
            receipts={"repo_root": str(root)},
        )

    rel_target: str | None = None
    if target_path is not None and str(target_path).strip():
        resolved = _resolve_within_root(root, str(target_path).strip())
        if resolved is None:
            return _error_result(
                pack_id,
                f"target_path escapes repo_root: {target_path}",
                port_key="HistoricalContext",
                receipts={"repo_root": str(root), "target_path": str(target_path)},
            )
        rel_target = resolved.relative_to(root).as_posix()

    cmd = [
        "git",
        "log",
        f"-n{max_commits}",
        "--shortstat",
        "--pretty=format:%x1e%H%x1f%an%x1f%aI%x1f%s%x1f%b%x1f",
    ]
    if symbol is not None and str(symbol).strip():
        cmd.extend(["-S", str(symbol).strip()])
    if rel_target is not None:
        cmd.append("--follow")
        cmd.extend(["--", rel_target])

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            **windows_silent_subprocess_kwargs(),
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        return _error_result(
            pack_id,
            f"Failed to run git log: {exc}",
            port_key="HistoricalContext",
            receipts={
                "repo_root": str(root),
                "command": cmd,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            },
        )

    if proc.returncode != 0:
        return _error_result(
            pack_id,
            f"git log failed (exit {proc.returncode}): {_safe_tail(proc.stderr.strip(), 300)}",
            port_key="HistoricalContext",
            receipts={
                "repo_root": str(root),
                "command": cmd,
                "exit_code": proc.returncode,
                "stderr": _safe_tail(proc.stderr.strip(), 800),
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            },
        )

    commits: list[dict[str, Any]] = []
    author_counts: Counter[str] = Counter()
    issue_refs: set[str] = set()
    total_insertions = 0
    total_deletions = 0

    for raw_record in proc.stdout.split("\x1e"):
        record = raw_record.strip()
        if not record:
            continue
        fields = record.split("\x1f", 5)
        if len(fields) < 4:
            continue
        sha = fields[0].strip()
        if not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
            continue
        author = fields[1].strip()
        date_iso = fields[2].strip()
        subject = fields[3].strip()
        body = fields[4].strip() if len(fields) > 4 else ""
        stat_text = fields[5] if len(fields) > 5 else ""

        files_changed, ins, dels = _parse_shortstat(stat_text)
        total_insertions += ins
        total_deletions += dels
        author_counts[author] += 1

        combined_text = f"{subject}\n{body}"
        refs = sorted({f"#{m}" for m in _ISSUE_REF_RE.findall(combined_text)}, key=lambda r: int(r[1:]))
        issue_refs.update(refs)

        commits.append(
            {
                "sha": sha,
                "short_sha": sha[:12],
                "author": author,
                "date": date_iso,
                "subject": subject,
                "issue_refs": refs,
                "files_changed": files_changed,
                "insertions": ins,
                "deletions": dels,
            }
        )

    # Churn / hotspot extraction via --numstat
    numstat_cmd = ["git", "log", f"-n{max_commits}", "--numstat", "--pretty=format:"]
    if symbol is not None and str(symbol).strip():
        numstat_cmd.extend(["-S", str(symbol).strip()])
    if rel_target is not None:
        numstat_cmd.extend(["--follow", "--", rel_target])

    file_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"touches": 0, "insertions": 0, "deletions": 0})
    numstat_exit = 0
    try:
        ns_proc = subprocess.run(
            numstat_cmd,
            cwd=str(root),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            **windows_silent_subprocess_kwargs(),
        )
        numstat_exit = ns_proc.returncode
        if ns_proc.returncode == 0:
            for line in ns_proc.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) < 3:
                    continue
                add_s, del_s, fpath = parts[0], parts[1], parts[2].strip()
                if not fpath:
                    continue
                entry = file_stats[fpath]
                entry["touches"] += 1
                if add_s.isdigit():
                    entry["insertions"] += int(add_s)
                if del_s.isdigit():
                    entry["deletions"] += int(del_s)
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        numstat_exit = -1

    hotspots = [
        {
            "path": path,
            "touches": data["touches"],
            "insertions": data["insertions"],
            "deletions": data["deletions"],
            "churn": data["insertions"] + data["deletions"],
        }
        for path, data in sorted(
            file_stats.items(),
            key=lambda kv: (-(kv[1]["insertions"] + kv[1]["deletions"]), -kv[1]["touches"], kv[0]),
        )[:15]
    ]

    timeline = [
        {
            "order": idx + 1,
            "short_sha": c["short_sha"],
            "date": c["date"],
            "author": c["author"],
            "subject": c["subject"],
            "churn": c["insertions"] + c["deletions"],
        }
        for idx, c in enumerate(reversed(commits))
    ]

    sorted_authors = dict(sorted(author_counts.items(), key=lambda kv: (-kv[1], kv[0])))
    sorted_refs = sorted(issue_refs, key=lambda r: int(r[1:]))

    md_lines = [
        "# Git Archaeologist Brief",
        "",
        f"- **Repository:** `{root}`",
        f"- **Target path:** `{rel_target or '(all)'}`",
        f"- **Symbol:** `{symbol or '(none)'}`",
        f"- **Commits inspected:** {len(commits)} (limit {max_commits})",
        f"- **Total churn:** +{total_insertions} / -{total_deletions}",
        f"- **Authors:** {len(sorted_authors)}",
        f"- **Issue/PR refs:** {', '.join(sorted_refs) if sorted_refs else 'none'}",
    ]
    if hotspots:
        md_lines.extend(["", "## Top Hotspots", ""])
        for h in hotspots[:10]:
            md_lines.append(
                f"- `{h['path']}` — {h['touches']} touches, +{h['insertions']}/-{h['deletions']} (churn {h['churn']})"
            )
    if commits:
        md_lines.extend(["", "## Recent Commits", ""])
        for c in commits[:10]:
            md_lines.append(f"- `{c['short_sha']}` ({c['date'][:10]}) {c['author']}: {c['subject']}")

    duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": True,
        "pack_id": pack_id,
        "cost_tier": "s0_deterministic",
        "scope": "local_git_history",
        "unverified_remaining": ["remote_git_history_beyond_clone"],
        "ports": {
            "HistoricalContext": {
                "commits": commits,
                "authors": sorted_authors,
                "issue_refs": sorted_refs,
                "hotspots": hotspots,
                "total_commits": len(commits),
                "total_insertions": total_insertions,
                "total_deletions": total_deletions,
                "target_path": rel_target,
                "symbol": symbol,
                "timeline": timeline,
                "order": "oldest_to_newest",
            },
            "MarkdownBrief": "\n".join(md_lines),
        },
        "summary": (
            f"Inspected {len(commits)} commits across {len(sorted_authors)} author(s); "
            f"churn +{total_insertions}/-{total_deletions}, {len(hotspots)} hotspot(s), "
            f"{len(sorted_refs)} issue/PR ref(s)."
        ),
        "receipts": {
            "scope": "local_git_history",
            "unverified_remaining": ["remote_git_history_beyond_clone"],
            "repo_root": str(root),
            "command": cmd,
            "exit_code": proc.returncode,
            "numstat_exit_code": numstat_exit,
            "max_commits": max_commits,
            "duration_ms": duration_ms,
        },
    }


# ---------------------------------------------------------------------------
# 2. detective/flaky-test-exorcist
# ---------------------------------------------------------------------------

_SELF_PROBE_SCRIPT = r"""
import os, random, sys, unittest

seed = int(os.environ.get("PYTHONHASHSEED", "0"))
rng = random.Random(seed)

class _ProbeSuite(unittest.TestCase):
    def test_hash_seed_present(self):
        self.assertIsNotNone(os.environ.get("PYTHONHASHSEED"))

    def test_dict_order_consistency(self):
        keys = [f"k{i}" for i in range(12)]
        rng.shuffle(keys)
        mapping = {k: idx for idx, k in enumerate(keys)}
        self.assertEqual(list(mapping.keys()), keys)

    def test_set_membership_invariant(self):
        items = list(range(50))
        rng.shuffle(items)
        s = set(items)
        self.assertEqual(len(s), 50)
        self.assertTrue(all(x in s for x in items))

loader = unittest.defaultTestLoader
cases = list(loader.loadTestsFromTestCase(_ProbeSuite))
rng.shuffle(cases)
order_hint = ",".join(c._testMethodName for c in cases)
print("ORDER_HINT:" + order_hint)
suite = unittest.TestSuite(cases)
res = unittest.TextTestRunner(verbosity=0).run(suite)
sys.exit(0 if res.wasSuccessful() else 1)
"""


def _build_unittest_shuffle_script(target_rel: str, seed: int) -> str:
    return (
        "import importlib.util, pathlib, random, sys, unittest\n"
        f"p = pathlib.Path({target_rel!r}).resolve()\n"
        "spec = importlib.util.spec_from_file_location('_detective_target', str(p))\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "loader = unittest.defaultTestLoader\n"
        "suite = loader.loadTestsFromModule(mod)\n"
        "def _flatten(s):\n"
        "    out = []\n"
        "    for item in s:\n"
        "        if isinstance(item, unittest.TestSuite):\n"
        "            out.extend(_flatten(item))\n"
        "        else:\n"
        "            out.append(item)\n"
        "    return out\n"
        "cases = _flatten(suite)\n"
        f"random.Random({seed}).shuffle(cases)\n"
        "print('ORDER_HINT:' + ','.join(getattr(c, '_testMethodName', str(c)) for c in cases))\n"
        "res = unittest.TextTestRunner(verbosity=0).run(unittest.TestSuite(cases))\n"
        "sys.exit(0 if res.wasSuccessful() else 1)\n"
    )


def run_flaky_test_exorcist(
    repo_root: str | Path = ".",
    test_target: str | None = None,
    runs: int = 3,
    seeds: list[int] | None = None,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Repeat a test target (or deterministic self-probe) across distinct hash seeds."""
    pack_id = "detective/flaky-test-exorcist"
    upstream = upstream_ports if isinstance(upstream_ports, dict) else {}
    t0 = time.perf_counter()

    if isinstance(runs, bool) or not isinstance(runs, int) or runs < 1:
        return _error_result(
            pack_id,
            f"Invalid runs={runs!r}; expected integer >= 1.",
            port_key="BugRepro",
            receipts={"runs": runs},
        )

    root = _norm_repo_root(repo_root)
    if not root.exists():
        return _error_result(
            pack_id,
            f"Repository root does not exist: {root}",
            port_key="BugRepro",
            receipts={"repo_root": str(root)},
        )

    effective_target = test_target
    upstream_context: dict[str, Any] = {}
    if effective_target is None and isinstance(upstream.get("BugRepro"), dict):
        bug_repro = upstream["BugRepro"]
        candidate = bug_repro.get("test_target") or bug_repro.get("target")
        if isinstance(candidate, str) and candidate.strip():
            effective_target = candidate.strip()
            upstream_context = {"source_port": "BugRepro", "inherited_target": effective_target}

    if seeds and len(seeds) > 0:
        clean_seeds = [int(s) for s in seeds]
        run_seeds = [clean_seeds[i % len(clean_seeds)] for i in range(runs)]
    else:
        run_seeds = [1009 + i * 7919 for i in range(runs)]

    has_pytest = importlib.util.find_spec("pytest") is not None
    mode = "target" if effective_target else "self_probe"
    run_results: list[dict[str, Any]] = []
    repro_command: list[str] = []

    for idx, seed in enumerate(run_seeds):
        env = os.environ.copy()
        env["PYTHONHASHSEED"] = str(seed)

        if mode == "self_probe":
            cmd = [sys.executable, "-c", _SELF_PROBE_SCRIPT]
        elif has_pytest:
            cmd = [sys.executable, "-m", "pytest", "-q", "--no-header", str(effective_target)]
        elif str(effective_target).endswith(".py"):
            cmd = [sys.executable, "-c", _build_unittest_shuffle_script(str(effective_target), seed)]
        else:
            cmd = [sys.executable, "-m", "unittest", str(effective_target)]

        if idx == 0:
            repro_command = cmd

        rt0 = time.perf_counter()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(root),
                check=False,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                **windows_silent_subprocess_kwargs(),
            )
            exit_code = proc.returncode
            stdout_text = proc.stdout
            stderr_text = proc.stderr
        except (OSError, subprocess.TimeoutExpired) as exc:
            exit_code = -1
            stdout_text = ""
            stderr_text = str(exc)

        dur_ms = round((time.perf_counter() - rt0) * 1000.0, 2)
        order_hint = ""
        for line in stdout_text.splitlines():
            if line.startswith("ORDER_HINT:"):
                order_hint = line.split("ORDER_HINT:", 1)[1].strip()
                break

        run_results.append(
            {
                "run_index": idx,
                "seed": seed,
                "exit_code": exit_code,
                "passed": exit_code == 0,
                "duration_ms": dur_ms,
                "order_hint": order_hint,
                "stdout_tail": _safe_tail(stdout_text.strip(), 500),
                "stderr_tail": _safe_tail(stderr_text.strip(), 500),
            }
        )

    pass_count = sum(1 for r in run_results if r["passed"])
    fail_count = len(run_results) - pass_count
    flaky_detected = 0 < pass_count < len(run_results)
    deterministic_failure = fail_count == len(run_results)

    if flaky_detected:
        classification = "flaky"
    elif deterministic_failure:
        classification = "deterministic_fail"
    else:
        classification = "deterministic_pass"

    durations = [r["duration_ms"] for r in run_results]
    d_min = min(durations)
    d_max = max(durations)
    d_mean = round(statistics.mean(durations), 2)
    d_stdev = round(statistics.stdev(durations), 2) if len(durations) > 1 else 0.0
    jitter_ratio = round((d_max - d_min) / d_mean, 4) if d_mean > 0 else 0.0

    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": True,
        "pack_id": pack_id,
        "cost_tier": "s0_deterministic",
        "scope": "local_repeated_test_execution",
        "unverified_remaining": ["ci_matrix_variance"],
        "ports": {
            "BugRepro": {
                "target": effective_target or "self_probe",
                "mode": mode,
                "classification": classification,
                "flaky_detected": flaky_detected,
                "deterministic_failure": deterministic_failure,
                "runs": runs,
                "seeds": run_seeds,
                "pass_count": pass_count,
                "fail_count": fail_count,
                "timing": {
                    "duration_min_ms": d_min,
                    "duration_max_ms": d_max,
                    "duration_mean_ms": d_mean,
                    "duration_stdev_ms": d_stdev,
                    "jitter_ratio": jitter_ratio,
                },
                "run_results": run_results,
                "repro_command": repro_command,
                "upstream_context": upstream_context,
            }
        },
        "summary": (
            f"Executed {runs} {mode} run(s) across {len(set(run_seeds))} seed(s): "
            f"{pass_count} passed, {fail_count} failed -> {classification} (jitter={jitter_ratio})."
        ),
        "receipts": {
            "repo_root": str(root),
            "mode": mode,
            "pytest_available": has_pytest,
            "runs": runs,
            "seeds": run_seeds,
            "duration_ms": total_ms,
        },
    }


# ---------------------------------------------------------------------------
# 3. detective/dead-code-and-bloat-reaper
# ---------------------------------------------------------------------------


def _discover_python_files(root: Path, max_files: int, upstream_files: list[str] | None = None) -> list[Path]:
    if upstream_files:
        selected: list[Path] = []
        for entry in sorted(set(upstream_files)):
            if not str(entry).endswith(".py"):
                continue
            resolved = _resolve_within_root(root, str(entry))
            if resolved is not None and resolved.is_file():
                selected.append(resolved)
            if len(selected) >= max_files:
                break
        if selected:
            return selected

    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for fname in sorted(filenames):
            if fname.endswith(".py"):
                found.append(Path(dirpath) / fname)
                if len(found) >= max_files:
                    return found
    return found


def _extract_all_names(tree: ast.Module) -> set[str]:
    exported: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "__all__"
                    and isinstance(node.value, (ast.List, ast.Tuple, ast.Set))
                ):
                    for elt in node.value.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            exported.add(elt.value)
    return exported


def _cyclomatic_complexity(tree: ast.AST) -> int:
    complexity = 1
    match_case_type = getattr(ast, "match_case", None)
    for node in ast.walk(tree):
        if isinstance(
            node,
            (
                ast.If,
                ast.For,
                ast.AsyncFor,
                ast.While,
                ast.ExceptHandler,
                ast.With,
                ast.AsyncWith,
                ast.IfExp,
                ast.comprehension,
            ),
        ):
            complexity += 1
        elif isinstance(node, ast.BoolOp):
            complexity += max(0, len(node.values) - 1)
        elif match_case_type is not None and isinstance(node, match_case_type):
            complexity += 1
    return complexity


def _is_excluded_symbol(name: str, kind: str, has_decorators: bool, exported: set[str]) -> bool:
    if name in exported:
        return True
    if name.startswith("__") and name.endswith("__"):
        return True
    if name.startswith("test_") or (kind == "class" and name.startswith("Test")):
        return True
    if name in {"main", "app"} or name.startswith(("run_", "cmd_")):
        return True
    return bool(has_decorators)


def run_dead_code_and_bloat_reaper(
    repo_root: str | Path = ".",
    max_files: int = 200,
    god_file_lines: int = 500,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Scan Python files for unreferenced module-level definitions and god-files."""
    pack_id = "detective/dead-code-and-bloat-reaper"
    upstream = upstream_ports if isinstance(upstream_ports, dict) else {}
    t0 = time.perf_counter()

    if isinstance(max_files, bool) or not isinstance(max_files, int) or max_files < 1:
        return _error_result(
            pack_id,
            f"Invalid max_files={max_files!r}; expected integer >= 1.",
            port_key="RefactorPlan",
            receipts={"max_files": max_files},
        )
    if isinstance(god_file_lines, bool) or not isinstance(god_file_lines, int) or god_file_lines < 1:
        return _error_result(
            pack_id,
            f"Invalid god_file_lines={god_file_lines!r}; expected integer >= 1.",
            port_key="RefactorPlan",
            receipts={"god_file_lines": god_file_lines},
        )

    root = _norm_repo_root(repo_root)
    if not root.exists():
        return _error_result(
            pack_id,
            f"Repository root does not exist: {root}",
            port_key="RefactorPlan",
            receipts={"repo_root": str(root)},
        )

    upstream_files: list[str] | None = None
    upstream_graph_used = False
    repo_graph = upstream.get("RepoGraph")
    if isinstance(repo_graph, dict):
        files_val = repo_graph.get("files") or repo_graph.get("python_files")
        if isinstance(files_val, list) and all(isinstance(x, str) for x in files_val):
            upstream_files = files_val
            upstream_graph_used = True

    py_files = _discover_python_files(root, max_files=max_files, upstream_files=upstream_files)
    parse_errors: list[dict[str, str]] = []
    definitions: list[dict[str, Any]] = []
    references: set[str] = set()
    god_files: list[dict[str, Any]] = []

    for fpath in py_files:
        rel = fpath.relative_to(root).as_posix()
        try:
            source = fpath.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=rel)
        except (OSError, SyntaxError) as exc:
            parse_errors.append({"file": rel, "error": f"{type(exc).__name__}: {exc}"})
            continue

        lines = source.splitlines()
        line_count = len(lines)
        code_lines = sum(1 for ln in lines if ln.strip() and not ln.strip().startswith("#"))
        exported = _extract_all_names(tree)
        references.update(exported)

        func_count = 0
        class_count = 0
        import_count = 0
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                func_count += 1
            elif isinstance(node, ast.ClassDef):
                class_count += 1
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                import_count += 1

            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                references.add(node.id)
            elif isinstance(node, ast.Attribute):
                references.add(node.attr)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    references.add(alias.name)

        if line_count > god_file_lines:
            god_files.append(
                {
                    "file": rel,
                    "line_count": line_count,
                    "code_lines": code_lines,
                    "function_count": func_count,
                    "class_count": class_count,
                    "import_count": import_count,
                    "cyclomatic_complexity": _cyclomatic_complexity(tree),
                }
            )

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "function"
                has_dec = bool(node.decorator_list)
            elif isinstance(node, ast.ClassDef):
                kind = "class"
                has_dec = bool(node.decorator_list)
            else:
                continue

            if _is_excluded_symbol(node.name, kind, has_dec, exported):
                continue

            definitions.append(
                {
                    "file": rel,
                    "name": node.name,
                    "kind": kind,
                    "line": getattr(node, "lineno", 0),
                    "is_private": node.name.startswith("_"),
                }
            )

    dead_private_defs: list[dict[str, Any]] = []
    dead_module_defs: list[dict[str, Any]] = []
    for d in definitions:
        if d["name"] in references:
            continue
        item = {
            **d,
            "confidence": "high" if d["is_private"] else "medium",
            "reason": "no AST Name/Attribute/ImportFrom/__all__ references found",
        }
        if d["is_private"]:
            dead_private_defs.append(item)
        else:
            dead_module_defs.append(item)

    god_files.sort(key=lambda g: (-g["line_count"], -g["cyclomatic_complexity"], g["file"]))

    # Build disjoint PR plan grouped strictly by file (lowest risk first)
    by_file_private: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_file_module: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in dead_private_defs:
        by_file_private[item["file"]].append(item)
    for item in dead_module_defs:
        by_file_module[item["file"]].append(item)
    god_by_file = {g["file"]: g for g in god_files}

    all_candidate_files = sorted(set(by_file_private) | set(by_file_module) | set(god_by_file))
    disjoint_pr_plan: list[dict[str, Any]] = []
    for idx, fpath in enumerate(all_candidate_files, start=1):
        priv = by_file_private.get(fpath, [])
        pub = by_file_module.get(fpath, [])
        god = god_by_file.get(fpath)
        if god:
            risk = "high"
            action = "split_god_file_and_prune_dead_defs"
        elif pub:
            risk = "medium"
            action = "verify_public_usage_and_prune"
        else:
            risk = "low"
            action = "delete_dead_private_defs"
        disjoint_pr_plan.append(
            {
                "slice_id": f"refactor-slice-{idx}",
                "owned_files": [fpath],
                "risk": risk,
                "action": action,
                "dead_private_count": len(priv),
                "dead_module_count": len(pub),
                "god_file": bool(god),
            }
        )

    risk_rank = {"low": 0, "medium": 1, "high": 2}
    disjoint_pr_plan.sort(key=lambda s: (risk_rank[s["risk"]], s["owned_files"][0]))

    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": True,
        "pack_id": pack_id,
        "cost_tier": "s0_deterministic",
        "scope": "static_ast_scan",
        "unverified_remaining": ["dynamic_reflection_callers", "runtime_test_suite"],
        "ports": {
            "RefactorPlan": {
                "dead_code_candidates": {
                    "dead_private_defs": dead_private_defs,
                    "dead_module_defs": dead_module_defs,
                },
                "god_files": god_files,
                "disjoint_pr_plan": disjoint_pr_plan,
                "stats": {
                    "files_scanned": len(py_files),
                    "parse_error_count": len(parse_errors),
                    "dead_private_count": len(dead_private_defs),
                    "dead_module_count": len(dead_module_defs),
                    "god_file_count": len(god_files),
                    "pr_slice_count": len(disjoint_pr_plan),
                },
                "upstream_graph_used": upstream_graph_used,
            }
        },
        "summary": (
            f"Scanned {len(py_files)} Python file(s): {len(dead_private_defs)} dead private def(s), "
            f"{len(dead_module_defs)} dead module def(s), {len(god_files)} god-file(s), "
            f"{len(disjoint_pr_plan)} disjoint PR slice(s)."
        ),
        "receipts": {
            "repo_root": str(root),
            "files_scanned": len(py_files),
            "max_files": max_files,
            "god_file_lines": god_file_lines,
            "parse_errors": parse_errors,
            "duration_ms": total_ms,
        },
    }


# ---------------------------------------------------------------------------
# 4. detective/perf-flamegraph-hunter
# ---------------------------------------------------------------------------


def _extract_pstats_report(profile: cProfile.Profile, top_n: int) -> dict[str, Any]:
    stream = io.StringIO()
    stats = pstats.Stats(profile, stream=stream)
    stats.sort_stats("cumtime")
    entries: list[dict[str, Any]] = []
    for (filename, lineno, funcname), (cc, nc, tt, ct, _callers) in stats.stats.items():
        percall_cum = round(ct / nc, 8) if nc else 0.0
        entries.append(
            {
                "file": filename,
                "line": lineno,
                "function": funcname,
                "primitive_calls": cc,
                "ncalls": nc,
                "tottime": round(tt, 6),
                "cumtime": round(ct, 6),
                "percall_cum": percall_cum,
            }
        )
    entries.sort(key=lambda e: (-e["cumtime"], -e["tottime"], e["function"]))
    return {
        "total_time_s": round(stats.total_tt, 6),
        "total_calls": int(stats.total_calls),
        "primitive_calls": int(stats.prim_calls),
        "hot_functions": entries[:top_n],
    }


_SUBPROCESS_PROFILE_SCRIPT = r"""
import cProfile, json, pstats, sys

mode = sys.argv[1]
payload = sys.argv[2]
top_n = int(sys.argv[3])

prof = cProfile.Profile()
ns = {}
prof.enable()
if mode == "module":
    __import__(payload)
else:
    exec(compile(payload, "<detective-snippet>", "exec"), ns)
prof.disable()

stats = pstats.Stats(prof)
entries = []
for (filename, lineno, funcname), (cc, nc, tt, ct, _callers) in stats.stats.items():
    entries.append({
        "file": filename,
        "line": lineno,
        "function": funcname,
        "primitive_calls": cc,
        "ncalls": nc,
        "tottime": round(tt, 6),
        "cumtime": round(ct, 6),
        "percall_cum": round(ct / nc, 8) if nc else 0.0,
    })
entries.sort(key=lambda e: (-e["cumtime"], -e["tottime"], e["function"]))
print(json.dumps({
    "total_time_s": round(stats.total_tt, 6),
    "total_calls": int(stats.total_calls),
    "primitive_calls": int(stats.prim_calls),
    "hot_functions": entries[:top_n],
}))
"""


def _build_optimization_targets(hot_functions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []
    for rank, fn in enumerate(hot_functions[:5], start=1):
        if fn["ncalls"] > 100:
            action = "Consider caching, batching, or hoisting loop-invariant work."
        elif fn["tottime"] > 0.05:
            action = "Inspect inner hotspot for algorithmic or I/O overhead."
        else:
            action = "Profile caller chain to verify whether call frequency can be reduced."
        targets.append(
            {
                "rank": rank,
                "function": fn["function"],
                "file": fn["file"],
                "line": fn["line"],
                "cumtime": fn["cumtime"],
                "tottime": fn["tottime"],
                "ncalls": fn["ncalls"],
                "suggested_action": action,
            }
        )
    return targets


def run_perf_flamegraph_hunter(
    repo_root: str | Path = ".",
    target_module: str | None = None,
    snippet: str | None = None,
    top_n: int = 15,
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Profile an import, snippet, or deterministic stdlib workload using cProfile/pstats."""
    pack_id = "detective/perf-flamegraph-hunter"
    _ = upstream_ports if isinstance(upstream_ports, dict) else {}
    t0 = time.perf_counter()

    if isinstance(top_n, bool) or not isinstance(top_n, int) or top_n < 1:
        return _error_result(
            pack_id,
            f"Invalid top_n={top_n!r}; expected integer >= 1.",
            port_key="PerfReport",
            receipts={"top_n": top_n},
        )

    root = _norm_repo_root(repo_root)
    if not root.exists():
        return _error_result(
            pack_id,
            f"Repository root does not exist: {root}",
            port_key="PerfReport",
            receipts={"repo_root": str(root)},
        )

    import_timings: list[dict[str, Any]] = []
    mode = "stdlib_workload"
    commands: list[list[str]] = []

    if target_module is not None and str(target_module).strip():
        mod = str(target_module).strip()
        if not _MODULE_NAME_RE.fullmatch(mod):
            return _error_result(
                pack_id,
                f"Invalid target_module={mod!r}; expected dotted Python identifier.",
                port_key="PerfReport",
                receipts={"repo_root": str(root), "target_module": mod},
            )
        mode = "module"
        imp_cmd = [sys.executable, "-X", "importtime", "-c", f"import {mod}"]
        commands.append(imp_cmd)
        try:
            imp_proc = subprocess.run(
                imp_cmd,
                cwd=str(root),
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                **windows_silent_subprocess_kwargs(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return _error_result(
                pack_id,
                f"Failed to measure importtime for {mod}: {exc}",
                port_key="PerfReport",
                receipts={"repo_root": str(root), "command": imp_cmd},
            )

        if imp_proc.returncode != 0:
            return _error_result(
                pack_id,
                f"Import failed for {mod} (exit {imp_proc.returncode}): {_safe_tail(imp_proc.stderr.strip(), 300)}",
                port_key="PerfReport",
                receipts={
                    "repo_root": str(root),
                    "command": imp_cmd,
                    "exit_code": imp_proc.returncode,
                    "stderr": _safe_tail(imp_proc.stderr.strip(), 600),
                },
            )

        for line in imp_proc.stderr.splitlines():
            m = _IMPORT_TIME_RE.match(line)
            if m:
                import_timings.append(
                    {
                        "module": m.group(3),
                        "self_us": int(m.group(1)),
                        "cumulative_us": int(m.group(2)),
                    }
                )
        import_timings.sort(key=lambda x: (-x["cumulative_us"], -x["self_us"], x["module"]))
        import_timings = import_timings[:top_n]

        prof_cmd = [sys.executable, "-c", _SUBPROCESS_PROFILE_SCRIPT, "module", mod, str(top_n)]
        commands.append(prof_cmd)
        try:
            prof_proc = subprocess.run(
                prof_cmd,
                cwd=str(root),
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                **windows_silent_subprocess_kwargs(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return _error_result(
                pack_id,
                f"Failed to profile module {mod}: {exc}",
                port_key="PerfReport",
                receipts={"repo_root": str(root), "command": prof_cmd},
            )
        if prof_proc.returncode != 0:
            return _error_result(
                pack_id,
                f"Profiling failed for {mod}: {_safe_tail(prof_proc.stderr.strip(), 300)}",
                port_key="PerfReport",
                receipts={
                    "repo_root": str(root),
                    "command": prof_cmd,
                    "exit_code": prof_proc.returncode,
                    "stderr": _safe_tail(prof_proc.stderr.strip(), 600),
                },
            )
        report = json.loads(prof_proc.stdout)

    elif snippet is not None and str(snippet).strip():
        mode = "snippet"
        prof_cmd = [sys.executable, "-c", _SUBPROCESS_PROFILE_SCRIPT, "snippet", str(snippet), str(top_n)]
        commands.append(prof_cmd)
        try:
            prof_proc = subprocess.run(
                prof_cmd,
                cwd=str(root),
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                **windows_silent_subprocess_kwargs(),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return _error_result(
                pack_id,
                f"Failed to profile snippet: {exc}",
                port_key="PerfReport",
                receipts={"repo_root": str(root), "command": prof_cmd},
            )
        if prof_proc.returncode != 0:
            return _error_result(
                pack_id,
                f"Snippet profiling failed: {_safe_tail(prof_proc.stderr.strip(), 300)}",
                port_key="PerfReport",
                receipts={
                    "repo_root": str(root),
                    "command": prof_cmd,
                    "exit_code": prof_proc.returncode,
                    "stderr": _safe_tail(prof_proc.stderr.strip(), 600),
                },
            )
        report = json.loads(prof_proc.stdout)
    else:
        prof = cProfile.Profile()
        sample_files = _discover_python_files(root, max_files=1)
        prof.enable()
        if sample_files:
            src = sample_files[0].read_text(encoding="utf-8", errors="replace")
            ast.parse(src, filename=sample_files[0].name)
        else:
            data = json.dumps({"items": list(range(200)), "meta": {"ok": True}})
            parsed = json.loads(data)
            _ = Counter(re.findall(r"\d+", json.dumps(parsed)))
        prof.disable()
        report = _extract_pstats_report(prof, top_n=top_n)

    hot_functions = report["hot_functions"]
    optimization_targets = _build_optimization_targets(hot_functions)
    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return {
        "ok": True,
        "pack_id": pack_id,
        "cost_tier": "s0_deterministic",
        "scope": "local_profile_run",
        "unverified_remaining": ["production_load_profile"],
        "ports": {
            "PerfReport": {
                "mode": mode,
                "target_module": target_module,
                "total_time_s": report["total_time_s"],
                "total_calls": report["total_calls"],
                "primitive_calls": report["primitive_calls"],
                "hot_functions": hot_functions,
                "import_timings": import_timings,
                "optimization_targets": optimization_targets,
            }
        },
        "summary": (
            f"Profiled ({mode}) {report['total_calls']} calls in {report['total_time_s']:.6f}s; "
            f"top {len(hot_functions)} hot function(s), {len(import_timings)} import timing(s)."
        ),
        "receipts": {
            "scope": "local_profile_run",
            "unverified_remaining": ["production_load_profile"],
            "repo_root": str(root),
            "mode": mode,
            "top_n": top_n,
            "commands": commands,
            "duration_ms": total_ms,
        },
    }


# ---------------------------------------------------------------------------
# 5. detective/dependency-time-bomb
# ---------------------------------------------------------------------------


def _normalize_py_name(name: str) -> str:
    return _PEP503_RE.sub("-", name.strip()).lower()


def _parse_toml_fallback(text: str) -> dict[str, Any]:
    """Minimal pure-stdlib TOML parser for pyproject.toml on Python 3.10."""
    data: dict[str, Any] = {}
    current_section: dict[str, Any] = data
    pending_key: str | None = None
    pending_list: list[str] | None = None

    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue

        if pending_list is not None and pending_key is not None:
            for m in re.finditer(r'["\']([^"\']+)["\']', line):
                pending_list.append(m.group(1))
            if "]" in line:
                current_section[pending_key] = pending_list
                pending_key = None
                pending_list = None
            continue

        if line.startswith("[") and line.endswith("]"):
            sec_name = line[1:-1].strip()
            parts = [p.strip().strip('"').strip("'") for p in sec_name.split(".")]
            node = data
            for part in parts:
                nxt = node.get(part)
                if not isinstance(nxt, dict):
                    nxt = {}
                    node[part] = nxt
                node = nxt
            current_section = node
            continue

        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip().strip('"').strip("'")
        val = val.strip()

        if val.startswith("[") and val.endswith("]"):
            current_section[key] = [m.group(1) for m in re.finditer(r'["\']([^"\']+)["\']', val)]
        elif val.startswith("["):
            pending_key = key
            pending_list = [m.group(1) for m in re.finditer(r'["\']([^"\']+)["\']', val)]
        elif val.startswith("{") and val.endswith("}"):
            inner: dict[str, str] = {}
            for m in re.finditer(r'([A-Za-z0-9_.-]+)\s*=\s*["\']([^"\']+)["\']', val):
                inner[m.group(1)] = m.group(2)
            current_section[key] = inner
        elif (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            current_section[key] = val[1:-1]
        else:
            current_section[key] = val

    return data


def _parse_pyproject_toml(text: str) -> dict[str, Any]:
    if tomllib is not None:
        return tomllib.loads(text)
    return _parse_toml_fallback(text)


def _classify_py_spec(raw_spec: str) -> tuple[str, str, str]:
    """Return (normalized_name, spec_str, pin_kind)."""
    spec_no_marker = raw_spec.split(";", 1)[0].strip()
    if "@" in spec_no_marker:
        name_part, url_part = spec_no_marker.split("@", 1)
        name = _normalize_py_name(re.sub(r"\[.*\]", "", name_part).strip())
        url = url_part.strip()
        if any(url.startswith(p) for p in ("git+", "hg+", "svn+", "bzr+")):
            return name, url, "vcs_url"
        return name, url, "direct_url"

    if any(spec_no_marker.startswith(p) for p in _VCS_PREFIXES):
        return _normalize_py_name(spec_no_marker.split("/")[-1]), spec_no_marker, "vcs_url"

    m = _REQ_NAME_RE.match(spec_no_marker)
    if not m:
        return _normalize_py_name(spec_no_marker), spec_no_marker, "unknown"
    name = _normalize_py_name(m.group(1))
    rest = re.sub(r"^\[[^\]]*\]", "", spec_no_marker[m.end() :]).strip()
    if not rest:
        return name, "", "unpinned"
    if rest.startswith("=="):
        return name, rest, "exact"
    return name, rest, "range"


def _classify_npm_spec(spec: str) -> str:
    s = spec.strip()
    if s in {"*", "latest", "next", ""}:
        return "unpinned"
    if s.startswith(("git+", "git://", "github:", "http://", "https://", "ssh://")):
        return "vcs_url"
    if s.startswith("file:") or s.endswith((".tgz", ".tar.gz")):
        return "local_or_tarball"
    if s.startswith(("^", "~", ">=", ">", "<=", "<")) or "||" in s or " - " in s:
        return "range"
    return "exact"


def _discover_dependency_files(root: Path, max_files: int = 120) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for fname in sorted(filenames):
            low = fname.lower()
            is_req = low.startswith("requirements") and low.endswith(".txt")
            if low in {"pyproject.toml", "package.json"} or is_req:
                p = Path(dirpath) / fname
                if p not in seen:
                    seen.add(p)
                    found.append(p)
                    if len(found) >= max_files:
                        return found
    return found


def run_dependency_time_bomb(
    repo_root: str | Path = ".",
    upstream_ports: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Audit pyproject.toml, requirements*.txt, and package.json for dependency risks."""
    pack_id = "detective/dependency-time-bomb"
    _ = upstream_ports if isinstance(upstream_ports, dict) else {}
    t0 = time.perf_counter()

    root = _norm_repo_root(repo_root)
    if not root.exists():
        return _error_result(
            pack_id,
            f"Repository root does not exist: {root}",
            port_key="SecurityReport",
            receipts={"repo_root": str(root)},
        )

    dep_files = _discover_dependency_files(root)
    findings: list[dict[str, Any]] = []
    metadata_gaps: list[dict[str, str]] = []
    py_specs_by_name: dict[str, list[dict[str, str]]] = defaultdict(list)
    npm_specs_by_name: dict[str, list[dict[str, str]]] = defaultdict(list)
    total_deps = 0
    files_scanned: list[str] = []

    def _add_finding(severity: str, kind: str, fpath: str, dep: str, detail: str) -> None:
        findings.append(
            {
                "severity": severity,
                "kind": kind,
                "file": fpath,
                "dependency": dep,
                "detail": detail,
            }
        )

    for fpath in dep_files:
        rel = fpath.relative_to(root).as_posix()
        files_scanned.append(rel)
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            _add_finding("low", "read_error", rel, "", str(exc))
            continue

        low = fpath.name.lower()
        if low == "pyproject.toml":
            try:
                data = _parse_pyproject_toml(text)
            except (ValueError, KeyError, TypeError) as exc:  # pragma: no cover - defensive parse guard
                _add_finding("medium", "parse_error", rel, "", f"Failed to parse TOML: {exc}")
                continue

            project = data.get("project") if isinstance(data.get("project"), dict) else {}
            if not project.get("license"):
                metadata_gaps.append({"file": rel, "field": "project.license"})
                _add_finding("low", "metadata_gap", rel, "", "Missing project.license")
            if not project.get("requires-python"):
                metadata_gaps.append({"file": rel, "field": "project.requires-python"})
                _add_finding("low", "metadata_gap", rel, "", "Missing project.requires-python")

            deps: list[str] = []
            if isinstance(project.get("dependencies"), list):
                deps.extend(str(x) for x in project["dependencies"])
            opt_deps = project.get("optional-dependencies")
            if isinstance(opt_deps, dict):
                for group_deps in opt_deps.values():
                    if isinstance(group_deps, list):
                        deps.extend(str(x) for x in group_deps)
            build_sys = data.get("build-system") if isinstance(data.get("build-system"), dict) else {}
            if isinstance(build_sys.get("requires"), list):
                deps.extend(str(x) for x in build_sys["requires"])

            tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
            poetry = tool.get("poetry") if isinstance(tool.get("poetry"), dict) else {}
            poetry_deps = poetry.get("dependencies") if isinstance(poetry.get("dependencies"), dict) else {}
            for pname, pver in poetry_deps.items():
                if str(pname).lower() == "python":
                    continue
                if isinstance(pver, str):
                    deps.append(f"{pname} {pver}" if not pver.startswith(("=", "<", ">", "~", "^")) else f"{pname}{pver}")
                else:
                    deps.append(str(pname))

            for raw_spec in deps:
                name, spec, pin_kind = _classify_py_spec(raw_spec)
                if not name:
                    continue
                total_deps += 1
                py_specs_by_name[name].append({"file": rel, "spec": spec or "(unpinned)"})
                if pin_kind == "vcs_url":
                    _add_finding("high", "vcs_dependency", rel, name, f"Unverified VCS dependency: {spec}")
                elif pin_kind == "direct_url":
                    _add_finding("medium", "direct_url", rel, name, f"Direct URL dependency: {spec}")
                elif pin_kind == "unpinned":
                    _add_finding("medium", "unpinned", rel, name, "No version constraint specified")

        elif low.startswith("requirements") and low.endswith(".txt"):
            joined_lines: list[str] = []
            buf = ""
            for raw_line in text.splitlines():
                stripped = raw_line.strip()
                if stripped.endswith("\\"):
                    buf += stripped[:-1].strip() + " "
                    continue
                joined_lines.append((buf + stripped).strip())
                buf = ""
            if buf:
                joined_lines.append(buf.strip())

            for line in joined_lines:
                line = line.split("#", 1)[0].strip()
                if not line:
                    continue
                if line.startswith(("-r ", "--requirement ")):
                    _add_finding("low", "include_directive", rel, "", f"Includes external file: {line}")
                    continue
                if line.startswith("-"):
                    continue
                name, spec, pin_kind = _classify_py_spec(line)
                if not name:
                    continue
                total_deps += 1
                py_specs_by_name[name].append({"file": rel, "spec": spec or "(unpinned)"})
                if pin_kind == "vcs_url":
                    _add_finding("high", "vcs_dependency", rel, name, f"Unverified VCS dependency: {spec}")
                elif pin_kind == "direct_url":
                    _add_finding("medium", "direct_url", rel, name, f"Direct URL dependency: {spec}")
                elif pin_kind == "unpinned":
                    _add_finding("medium", "unpinned", rel, name, "No version constraint specified")

        elif low == "package.json":
            try:
                pkg = json.loads(text)
            except json.JSONDecodeError as exc:
                _add_finding("medium", "parse_error", rel, "", f"Invalid JSON: {exc}")
                continue
            if not isinstance(pkg, dict):
                continue

            if not pkg.get("license"):
                metadata_gaps.append({"file": rel, "field": "license"})
                _add_finding("low", "metadata_gap", rel, "", "Missing license field")
            engines = pkg.get("engines")
            if not isinstance(engines, dict) or not engines.get("node"):
                metadata_gaps.append({"file": rel, "field": "engines.node"})
                _add_finding("low", "metadata_gap", rel, "", "Missing engines.node constraint")

            for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                sec_map = pkg.get(section)
                if not isinstance(sec_map, dict):
                    continue
                for dep_name, dep_spec in sec_map.items():
                    spec_str = str(dep_spec)
                    total_deps += 1
                    npm_specs_by_name[dep_name].append({"file": rel, "spec": spec_str})
                    pin_kind = _classify_npm_spec(spec_str)
                    if pin_kind == "vcs_url":
                        _add_finding("high", "vcs_dependency", rel, dep_name, f"VCS/URL dependency: {spec_str}")
                    elif pin_kind == "local_or_tarball":
                        _add_finding("medium", "local_or_tarball", rel, dep_name, f"Local/tarball dependency: {spec_str}")
                    elif pin_kind == "unpinned":
                        _add_finding("high", "unpinned", rel, dep_name, f"Wildcard/unpinned spec: {spec_str}")

    duplicates_and_conflicts: list[dict[str, Any]] = []
    for ecosystem, registry in (("python", py_specs_by_name), ("npm", npm_specs_by_name)):
        for name, entries in sorted(registry.items()):
            distinct_specs = sorted({e["spec"] for e in entries})
            if len(distinct_specs) > 1:
                duplicates_and_conflicts.append(
                    {
                        "ecosystem": ecosystem,
                        "dependency": name,
                        "conflict": True,
                        "specs": distinct_specs,
                        "occurrences": entries,
                    }
                )
                _add_finding(
                    "high",
                    "version_conflict",
                    entries[0]["file"],
                    name,
                    f"Conflicting {ecosystem} specs: {', '.join(distinct_specs)}",
                )
            elif len(entries) > 1:
                duplicates_and_conflicts.append(
                    {
                        "ecosystem": ecosystem,
                        "dependency": name,
                        "conflict": False,
                        "specs": distinct_specs,
                        "occurrences": entries,
                    }
                )

    severity_rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    findings.sort(key=lambda f: (severity_rank.get(f["severity"], 9), f["file"], f["dependency"]))

    severity_counts = {
        "critical": sum(1 for f in findings if f["severity"] == "critical"),
        "high": sum(1 for f in findings if f["severity"] == "high"),
        "medium": sum(1 for f in findings if f["severity"] == "medium"),
        "low": sum(1 for f in findings if f["severity"] == "low"),
    }
    raw_score = (
        severity_counts["critical"] * 25
        + severity_counts["high"] * 12
        + severity_counts["medium"] * 5
        + severity_counts["low"] * 2
    )
    risk_score = min(100, raw_score)

    remediation_summary = (
        f"Found {severity_counts['critical']} critical, {severity_counts['high']} high, "
        f"{severity_counts['medium']} medium, and {severity_counts['low']} low issue(s) "
        f"across {len(files_scanned)} manifest file(s). Pin VCS/wildcard dependencies and "
        f"resolve {sum(1 for d in duplicates_and_conflicts if d['conflict'])} version conflict(s)."
    )

    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": True,
        "pack_id": pack_id,
        "cost_tier": "s0_deterministic",
        "scope": "local_manifest_static_audit",
        "unverified_remaining": ["remote_cve_advisory_lookup", "transitive_lockfile_resolution"],
        "ports": {
            "SecurityReport": {
                "files_scanned": files_scanned,
                "total_dependencies": total_deps,
                "findings": findings,
                "duplicates_and_conflicts": duplicates_and_conflicts,
                "metadata_gaps": metadata_gaps,
                "severity_counts": severity_counts,
                "risk_score": risk_score,
                "remediation_summary": remediation_summary,
            }
        },
        "summary": (
            f"Scanned {len(files_scanned)} manifest(s) with {total_deps} dependencies; "
            f"risk_score={risk_score}/100, {len(findings)} finding(s)."
        ),
        "receipts": {
            "scope": "local_manifest_static_audit",
            "unverified_remaining": ["remote_cve_advisory_lookup", "transitive_lockfile_resolution"],
            "repo_root": str(root),
            "files_scanned_count": len(files_scanned),
            "tomllib_available": tomllib is not None,
            "duration_ms": total_ms,
        },
    }
