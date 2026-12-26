"""Polyglot AST Merge & Semantic Gate Gauntlet (real git repos, zero mock-git).

Covers:
1. 20-pair polyglot disjoint 3-way conflict gauntlet (6 Python, 5 TS, 5 Rust, 4 Go),
   verifying >= 85% (target 20/20) clean semantic merges with real ``git merge``
   conflicts, balanced/valid output, zero conflict markers, and staged index state.
2. Silent semantic clobber block gauntlet across all 4 languages (arity drift,
   renamed/deleted callee, duplicate symbol, cross-branch declaration/method clobber).
3. Real Stage-3 ``incremental_ci.py`` cone test execution (no mock pytest runner),
   including failing Stage-3 byte-exact rollback, 2-hop transitive selection, and
   ``include_always_on_invariants=True`` on the real repository root.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
from typing import Mapping

import pytest

from fractalpus.autopilot.phase4_semantic_gate import (
    _select_cone_tests,
    resolve_git_conflicts_semantically,
)
from fractalpus.incremental_ci import (
    ALWAYS_ON_INVARIANT_TESTS,
    select_affected_tests,
)

_CONFLICT_MARKERS = ("<<<<<<<", "=======", ">>>>>>>")
_TEST_GITIGNORE = "__pycache__/\n.pytest_cache/\n*.pyc\n"


# ---------------------------------------------------------------------------
# Real git & file helpers (zero mocks, zero monkeypatching)
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed (rc={proc.returncode})\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Fractalpus Gauntlet")
    _git(repo, "config", "user.email", "gauntlet@fractalpus.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "core.autocrlf", "false")
    _write_files(repo, {".gitignore": _TEST_GITIGNORE})


def _write_files(repo: Path, files: Mapping[str, str]) -> None:
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


def _setup_three_way_merge(
    repo: Path,
    *,
    base_files: Mapping[str, str],
    ours_files: Mapping[str, str],
    theirs_files: Mapping[str, str],
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Create base -> feat/ours & feat/theirs, checkout feat/ours, run real git merge."""
    _init_repo(repo)
    _write_files(repo, base_files)
    _commit_all(repo, "base")

    _git(repo, "checkout", "-b", "feat/ours", "main")
    _write_files(repo, ours_files)
    _commit_all(repo, "ours")

    _git(repo, "checkout", "-b", "feat/theirs", "main")
    _write_files(repo, theirs_files)
    _commit_all(repo, "theirs")

    _git(repo, "checkout", "feat/ours")
    merge_proc = _git(repo, "merge", "--no-commit", "--no-ff", "feat/theirs", check=False)
    unmerged_proc = _git(repo, "diff", "--name-only", "--diff-filter=U")
    unmerged = [line.strip() for line in unmerged_proc.stdout.splitlines() if line.strip()]
    return merge_proc, unmerged


def _balanced_delimiters(text: str) -> bool:
    """Quick structural sanity check for (), [], {} balance outside simple strings."""
    pairs = {")": "(", "]": "[", "}": "{"}
    stack: list[str] = []
    in_str: str | None = None
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            continue
        if in_str is not None:
            if ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ("'", '"'):
            in_str = ch
        elif ch in "([{":
            stack.append(ch)
        elif ch in pairs:
            if not stack or stack[-1] != pairs[ch]:
                return False
            stack.pop()
    return not stack


def _assert_no_conflict_markers(text: str, label: str) -> None:
    for line in text.splitlines():
        stripped = line.lstrip()
        for marker in _CONFLICT_MARKERS:
            assert not stripped.startswith(marker), f"Conflict marker {marker!r} left in {label}:\n{text}"


# ---------------------------------------------------------------------------
# 1. 20-Pair Polyglot Disjoint 3-Way Conflict Gauntlet
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GauntletCase:
    case_id: str
    lang: str
    target_file: str
    base_files: dict[str, str]
    ours_files: dict[str, str]
    theirs_files: dict[str, str]
    expected_tokens: tuple[str, ...]


def _build_gauntlet_cases() -> list[GauntletCase]:
    return [
        # ---- Python (6) ----
        GauntletCase(
            case_id="py_adjacent_sibling_functions",
            lang="python",
            target_file="service.py",
            base_files={
                "service.py": (
                    "def base_value(x: int) -> int:\n"
                    "    return x + 1\n"
                ),
            },
            ours_files={
                "service.py": (
                    "def base_value(x: int) -> int:\n"
                    "    return x + 1\n\n\n"
                    "def alpha_fn(a: int) -> int:\n"
                    "    return a * 2\n"
                ),
            },
            theirs_files={
                "service.py": (
                    "def base_value(x: int) -> int:\n"
                    "    return x + 1\n\n\n"
                    "def beta_fn(b: int) -> int:\n"
                    "    return b * 3\n"
                ),
            },
            expected_tokens=("def base_value(", "def alpha_fn(", "def beta_fn("),
        ),
        GauntletCase(
            case_id="py_adjacent_imports_and_functions",
            lang="python",
            target_file="pkg/mod.py",
            base_files={
                "pkg/__init__.py": "",
                "pkg/mod.py": (
                    "import math\n\n\n"
                    "def root(x: float) -> float:\n"
                    "    return math.sqrt(x)\n"
                ),
            },
            ours_files={
                "pkg/mod.py": (
                    "import math\n"
                    "import os\n\n\n"
                    "def root(x: float) -> float:\n"
                    "    return math.sqrt(x)\n\n\n"
                    "def file_name(path: str) -> str:\n"
                    "    return os.path.basename(path)\n"
                ),
            },
            theirs_files={
                "pkg/mod.py": (
                    "import math\n"
                    "import json\n\n\n"
                    "def root(x: float) -> float:\n"
                    "    return math.sqrt(x)\n\n\n"
                    "def to_json(val: int) -> str:\n"
                    "    return json.dumps({'v': val})\n"
                ),
            },
            expected_tokens=("import os", "import json", "def file_name(", "def to_json("),
        ),
        GauntletCase(
            case_id="py_grouped_from_import",
            lang="python",
            target_file="app.py",
            base_files={
                "pkg/__init__.py": (
                    "def a(x: int) -> int:\n    return x\n\n"
                    "def b(x: int) -> int:\n    return x + 1\n\n"
                    "def c(x: int) -> int:\n    return x + 2\n"
                ),
                "app.py": (
                    "from pkg import a\n\n\n"
                    "def run_a(x: int) -> int:\n"
                    "    return a(x)\n"
                ),
            },
            ours_files={
                "app.py": (
                    "from pkg import a, b\n\n\n"
                    "def run_a(x: int) -> int:\n"
                    "    return a(x)\n\n\n"
                    "def run_b(x: int) -> int:\n"
                    "    return b(x)\n"
                ),
            },
            theirs_files={
                "app.py": (
                    "from pkg import a, c\n\n\n"
                    "def run_a(x: int) -> int:\n"
                    "    return a(x)\n\n\n"
                    "def run_c(x: int) -> int:\n"
                    "    return c(x)\n"
                ),
            },
            expected_tokens=("from pkg import", "b", "c", "def run_b(", "def run_c("),
        ),
        GauntletCase(
            case_id="py_intra_class_methods",
            lang="python",
            target_file="svc.py",
            base_files={
                "svc.py": (
                    "class Service:\n"
                    "    def base(self, x: int) -> int:\n"
                    "        return x\n"
                ),
            },
            ours_files={
                "svc.py": (
                    "class Service:\n"
                    "    def base(self, x: int) -> int:\n"
                    "        return x\n\n"
                    "    def plus_one(self, x: int) -> int:\n"
                    "        return x + 1\n"
                ),
            },
            theirs_files={
                "svc.py": (
                    "class Service:\n"
                    "    def base(self, x: int) -> int:\n"
                    "        return x\n\n"
                    "    def times_two(self, x: int) -> int:\n"
                    "        return x * 2\n"
                ),
            },
            expected_tokens=("class Service:", "def base(", "def plus_one(", "def times_two("),
        ),
        GauntletCase(
            case_id="py_decorated_functions",
            lang="python",
            target_file="dec.py",
            base_files={
                "dec.py": (
                    "from dataclasses import dataclass\n\n\n"
                    "def mark(fn):\n"
                    "    return fn\n\n\n"
                    "@dataclass\n"
                    "class BaseItem:\n"
                    "    name: str\n"
                ),
            },
            ours_files={
                "dec.py": (
                    "from dataclasses import dataclass\n\n\n"
                    "def mark(fn):\n"
                    "    return fn\n\n\n"
                    "@dataclass\n"
                    "class BaseItem:\n"
                    "    name: str\n\n\n"
                    "@mark\n"
                    "def alpha_task(item: BaseItem) -> str:\n"
                    "    return item.name.upper()\n"
                ),
            },
            theirs_files={
                "dec.py": (
                    "from dataclasses import dataclass\n\n\n"
                    "def mark(fn):\n"
                    "    return fn\n\n\n"
                    "@dataclass\n"
                    "class BaseItem:\n"
                    "    name: str\n\n\n"
                    "@mark\n"
                    "def beta_task(item: BaseItem) -> str:\n"
                    "    return item.name.lower()\n"
                ),
            },
            expected_tokens=("class BaseItem:", "def alpha_task(", "def beta_task("),
        ),
        GauntletCase(
            case_id="py_module_constants_and_functions",
            lang="python",
            target_file="constants.py",
            base_files={
                "constants.py": (
                    "BASE_LIMIT: int = 10\n\n\n"
                    "def get_base_limit() -> int:\n"
                    "    return BASE_LIMIT\n"
                ),
            },
            ours_files={
                "constants.py": (
                    "BASE_LIMIT: int = 10\n"
                    "MAX_RETRIES: int = 3\n\n\n"
                    "def get_base_limit() -> int:\n"
                    "    return BASE_LIMIT\n\n\n"
                    "def get_max_retries() -> int:\n"
                    "    return MAX_RETRIES\n"
                ),
            },
            theirs_files={
                "constants.py": (
                    "BASE_LIMIT: int = 10\n"
                    "DEFAULT_TIMEOUT: float = 5.0\n\n\n"
                    "def get_base_limit() -> int:\n"
                    "    return BASE_LIMIT\n\n\n"
                    "def get_default_timeout() -> float:\n"
                    "    return DEFAULT_TIMEOUT\n"
                ),
            },
            expected_tokens=(
                "MAX_RETRIES",
                "DEFAULT_TIMEOUT",
                "def get_max_retries(",
                "def get_default_timeout(",
            ),
        ),
        # ---- TypeScript (5) ----
        GauntletCase(
            case_id="ts_adjacent_export_functions",
            lang="typescript",
            target_file="lib.ts",
            base_files={
                "lib.ts": (
                    "export function baseFn(x: number): number {\n"
                    "  return x + 1;\n"
                    "}\n"
                ),
            },
            ours_files={
                "lib.ts": (
                    "export function baseFn(x: number): number {\n"
                    "  return x + 1;\n"
                    "}\n\n"
                    "export function alpha(a: string): string {\n"
                    "  return a.trim();\n"
                    "}\n"
                ),
            },
            theirs_files={
                "lib.ts": (
                    "export function baseFn(x: number): number {\n"
                    "  return x + 1;\n"
                    "}\n\n"
                    "export function beta(b: number): number {\n"
                    "  return b * 2;\n"
                    "}\n"
                ),
            },
            expected_tokens=("export function baseFn(", "export function alpha(", "export function beta("),
        ),
        GauntletCase(
            case_id="ts_grouped_named_imports",
            lang="typescript",
            target_file="consumer.ts",
            base_files={
                "util.ts": (
                    "export function a(x: number): number { return x; }\n"
                    "export function b(x: number): number { return x + 1; }\n"
                    "export function c(x: number): number { return x + 2; }\n"
                ),
                "consumer.ts": (
                    "import { a } from './util';\n\n"
                    "export function runA(x: number): number {\n"
                    "  return a(x);\n"
                    "}\n"
                ),
            },
            ours_files={
                "consumer.ts": (
                    "import { a, b } from './util';\n\n"
                    "export function runA(x: number): number {\n"
                    "  return a(x);\n"
                    "}\n\n"
                    "export function runB(x: number): number {\n"
                    "  return b(x);\n"
                    "}\n"
                ),
            },
            theirs_files={
                "consumer.ts": (
                    "import { a, c } from './util';\n\n"
                    "export function runA(x: number): number {\n"
                    "  return a(x);\n"
                    "}\n\n"
                    "export function runC(x: number): number {\n"
                    "  return c(x);\n"
                    "}\n"
                ),
            },
            expected_tokens=("from './util'", "b", "c", "export function runB(", "export function runC("),
        ),
        GauntletCase(
            case_id="ts_intra_class_methods",
            lang="typescript",
            target_file="store.ts",
            base_files={
                "store.ts": (
                    "export class Store {\n"
                    "  base(x: number): number {\n"
                    "    return x;\n"
                    "  }\n"
                    "}\n"
                ),
            },
            ours_files={
                "store.ts": (
                    "export class Store {\n"
                    "  base(x: number): number {\n"
                    "    return x;\n"
                    "  }\n"
                    "  inc(x: number): number {\n"
                    "    return x + 1;\n"
                    "  }\n"
                    "}\n"
                ),
            },
            theirs_files={
                "store.ts": (
                    "export class Store {\n"
                    "  base(x: number): number {\n"
                    "    return x;\n"
                    "  }\n"
                    "  dbl(x: number): number {\n"
                    "    return x * 2;\n"
                    "  }\n"
                    "}\n"
                ),
            },
            expected_tokens=("export class Store", "base(", "inc(", "dbl("),
        ),
        GauntletCase(
            case_id="ts_interface_fields",
            lang="typescript",
            target_file="options.ts",
            base_files={
                "options.ts": (
                    "export interface Options {\n"
                    "  host: string;\n"
                    "}\n"
                ),
            },
            ours_files={
                "options.ts": (
                    "export interface Options {\n"
                    "  host: string;\n"
                    "  port?: number;\n"
                    "}\n"
                ),
            },
            theirs_files={
                "options.ts": (
                    "export interface Options {\n"
                    "  host: string;\n"
                    "  timeoutMs?: number;\n"
                    "}\n"
                ),
            },
            expected_tokens=("export interface Options", "host: string", "port?: number", "timeoutMs?: number"),
        ),
        GauntletCase(
            case_id="ts_type_and_arrow_const",
            lang="typescript",
            target_file="arrows.ts",
            base_files={
                "arrows.ts": (
                    "export type BaseId = string;\n\n"
                    "export const identity = (id: BaseId): BaseId => id;\n"
                ),
            },
            ours_files={
                "arrows.ts": (
                    "export type BaseId = string;\n\n"
                    "export const identity = (id: BaseId): BaseId => id;\n\n"
                    "export type AlphaMode = 'fast' | 'safe';\n\n"
                    "export const formatAlpha = (m: AlphaMode): string => m.toUpperCase();\n"
                ),
            },
            theirs_files={
                "arrows.ts": (
                    "export type BaseId = string;\n\n"
                    "export const identity = (id: BaseId): BaseId => id;\n\n"
                    "export type BetaLevel = 1 | 2;\n\n"
                    "export const formatBeta = (lvl: BetaLevel): string => String(lvl);\n"
                ),
            },
            expected_tokens=("export type AlphaMode", "export type BetaLevel", "formatAlpha", "formatBeta"),
        ),
        # ---- Rust (5) ----
        GauntletCase(
            case_id="rs_adjacent_pub_fn",
            lang="rust",
            target_file="src/lib.rs",
            base_files={
                "src/lib.rs": (
                    "pub fn base_fn(x: i32) -> i32 {\n"
                    "    x + 1\n"
                    "}\n"
                ),
            },
            ours_files={
                "src/lib.rs": (
                    "pub fn base_fn(x: i32) -> i32 {\n"
                    "    x + 1\n"
                    "}\n\n"
                    "pub fn rs_alpha(a: i32) -> i32 {\n"
                    "    a * 2\n"
                    "}\n"
                ),
            },
            theirs_files={
                "src/lib.rs": (
                    "pub fn base_fn(x: i32) -> i32 {\n"
                    "    x + 1\n"
                    "}\n\n"
                    "pub fn rs_beta(b: i32) -> i32 {\n"
                    "    b * 3\n"
                    "}\n"
                ),
            },
            expected_tokens=("pub fn base_fn(", "pub fn rs_alpha(", "pub fn rs_beta("),
        ),
        GauntletCase(
            case_id="rs_grouped_use_imports",
            lang="rust",
            target_file="src/runner.rs",
            base_files={
                "src/lib.rs": "pub mod util;\npub mod runner;\n",
                "src/util.rs": (
                    "pub fn a(x: i32) -> i32 { x }\n"
                    "pub fn b(x: i32) -> i32 { x + 1 }\n"
                    "pub fn c(x: i32) -> i32 { x + 2 }\n"
                ),
                "src/runner.rs": (
                    "use crate::util::{a};\n\n"
                    "pub fn run_a(x: i32) -> i32 {\n"
                    "    a(x)\n"
                    "}\n"
                ),
            },
            ours_files={
                "src/runner.rs": (
                    "use crate::util::{a, b};\n\n"
                    "pub fn run_a(x: i32) -> i32 {\n"
                    "    a(x)\n"
                    "}\n\n"
                    "pub fn run_b(x: i32) -> i32 {\n"
                    "    b(x)\n"
                    "}\n"
                ),
            },
            theirs_files={
                "src/runner.rs": (
                    "use crate::util::{a, c};\n\n"
                    "pub fn run_a(x: i32) -> i32 {\n"
                    "    a(x)\n"
                    "}\n\n"
                    "pub fn run_c(x: i32) -> i32 {\n"
                    "    c(x)\n"
                    "}\n"
                ),
            },
            expected_tokens=("use crate::util::", "b", "c", "pub fn run_b(", "pub fn run_c("),
        ),
        GauntletCase(
            case_id="rs_impl_engine_methods",
            lang="rust",
            target_file="src/engine.rs",
            base_files={
                "src/engine.rs": (
                    "pub struct Engine;\n\n"
                    "impl Engine {\n"
                    "    pub fn base(&self, x: i32) -> i32 {\n"
                    "        x\n"
                    "    }\n"
                    "}\n"
                ),
            },
            ours_files={
                "src/engine.rs": (
                    "pub struct Engine;\n\n"
                    "impl Engine {\n"
                    "    pub fn base(&self, x: i32) -> i32 {\n"
                    "        x\n"
                    "    }\n\n"
                    "    pub fn inc(&self, x: i32) -> i32 {\n"
                    "        x + 1\n"
                    "    }\n"
                    "}\n"
                ),
            },
            theirs_files={
                "src/engine.rs": (
                    "pub struct Engine;\n\n"
                    "impl Engine {\n"
                    "    pub fn base(&self, x: i32) -> i32 {\n"
                    "        x\n"
                    "    }\n\n"
                    "    pub fn dbl(&self, x: i32) -> i32 {\n"
                    "        x * 2\n"
                    "    }\n"
                    "}\n"
                ),
            },
            expected_tokens=("impl Engine", "pub fn base(", "pub fn inc(", "pub fn dbl("),
        ),
        GauntletCase(
            case_id="rs_struct_fields",
            lang="rust",
            target_file="src/config.rs",
            base_files={
                "src/config.rs": (
                    "#[derive(Debug)]\n"
                    "pub struct Config {\n"
                    "    pub host: String,\n"
                    "}\n"
                ),
            },
            ours_files={
                "src/config.rs": (
                    "#[derive(Debug)]\n"
                    "pub struct Config {\n"
                    "    pub host: String,\n"
                    "    pub port: u16,\n"
                    "}\n"
                ),
            },
            theirs_files={
                "src/config.rs": (
                    "#[derive(Debug)]\n"
                    "pub struct Config {\n"
                    "    pub host: String,\n"
                    "    pub retries: u8,\n"
                    "}\n"
                ),
            },
            expected_tokens=("pub struct Config", "pub host:", "pub port:", "pub retries:"),
        ),
        GauntletCase(
            case_id="rs_attributed_struct_and_impl",
            lang="rust",
            target_file="src/models.rs",
            base_files={
                "src/models.rs": (
                    "#[derive(Debug, Clone)]\n"
                    "pub struct BaseModel {\n"
                    "    pub id: u64,\n"
                    "}\n"
                ),
            },
            ours_files={
                "src/models.rs": (
                    "#[derive(Debug, Clone)]\n"
                    "pub struct BaseModel {\n"
                    "    pub id: u64,\n"
                    "}\n\n"
                    "#[derive(Debug, Clone)]\n"
                    "pub struct AlphaRecord {\n"
                    "    pub code: String,\n"
                    "}\n\n"
                    "impl AlphaRecord {\n"
                    "    pub fn is_empty(&self) -> bool {\n"
                    "        self.code.is_empty()\n"
                    "    }\n"
                    "}\n"
                ),
            },
            theirs_files={
                "src/models.rs": (
                    "#[derive(Debug, Clone)]\n"
                    "pub struct BaseModel {\n"
                    "    pub id: u64,\n"
                    "}\n\n"
                    "#[derive(Debug, Clone)]\n"
                    "pub struct BetaRecord {\n"
                    "    pub value: i64,\n"
                    "}\n\n"
                    "impl BetaRecord {\n"
                    "    pub fn is_positive(&self) -> bool {\n"
                    "        self.value > 0\n"
                    "    }\n"
                    "}\n"
                ),
            },
            expected_tokens=(
                "pub struct AlphaRecord",
                "impl AlphaRecord",
                "pub struct BetaRecord",
                "impl BetaRecord",
            ),
        ),
        # ---- Go (4) ----
        GauntletCase(
            case_id="go_adjacent_funcs",
            lang="go",
            target_file="demo.go",
            base_files={
                "go.mod": "module example.com/demo\n\ngo 1.22\n",
                "demo.go": (
                    "package demo\n\n"
                    "func BaseFn(x int) int {\n"
                    "\treturn x + 1\n"
                    "}\n"
                ),
            },
            ours_files={
                "demo.go": (
                    "package demo\n\n"
                    "func BaseFn(x int) int {\n"
                    "\treturn x + 1\n"
                    "}\n\n"
                    "func GoAlpha(a int) int {\n"
                    "\treturn a * 2\n"
                    "}\n"
                ),
            },
            theirs_files={
                "demo.go": (
                    "package demo\n\n"
                    "func BaseFn(x int) int {\n"
                    "\treturn x + 1\n"
                    "}\n\n"
                    "func GoBeta(b int) int {\n"
                    "\treturn b * 3\n"
                    "}\n"
                ),
            },
            expected_tokens=("func BaseFn(", "func GoAlpha(", "func GoBeta("),
        ),
        GauntletCase(
            case_id="go_multiline_import_block",
            lang="go",
            target_file="fmtutil.go",
            base_files={
                "go.mod": "module example.com/demo\n\ngo 1.22\n",
                "fmtutil.go": (
                    "package demo\n\n"
                    "import (\n"
                    '\t"fmt"\n'
                    ")\n\n"
                    "func FormatInt(x int) string {\n"
                    '\treturn fmt.Sprintf("%d", x)\n'
                    "}\n"
                ),
            },
            ours_files={
                "fmtutil.go": (
                    "package demo\n\n"
                    "import (\n"
                    '\t"fmt"\n'
                    '\t"strings"\n'
                    ")\n\n"
                    "func FormatInt(x int) string {\n"
                    '\treturn fmt.Sprintf("%d", x)\n'
                    "}\n\n"
                    "func TrimText(s string) string {\n"
                    "\treturn strings.TrimSpace(s)\n"
                    "}\n"
                ),
            },
            theirs_files={
                "fmtutil.go": (
                    "package demo\n\n"
                    "import (\n"
                    '\t"fmt"\n'
                    '\t"strconv"\n'
                    ")\n\n"
                    "func FormatInt(x int) string {\n"
                    '\treturn fmt.Sprintf("%d", x)\n'
                    "}\n\n"
                    "func ItoaVal(n int) string {\n"
                    "\treturn strconv.Itoa(n)\n"
                    "}\n"
                ),
            },
            expected_tokens=('"strings"', '"strconv"', "func TrimText(", "func ItoaVal("),
        ),
        GauntletCase(
            case_id="go_struct_fields",
            lang="go",
            target_file="config.go",
            base_files={
                "go.mod": "module example.com/demo\n\ngo 1.22\n",
                "config.go": (
                    "package demo\n\n"
                    "type Config struct {\n"
                    "\tHost string\n"
                    "}\n"
                ),
            },
            ours_files={
                "config.go": (
                    "package demo\n\n"
                    "type Config struct {\n"
                    "\tHost string\n"
                    "\tPort int\n"
                    "}\n"
                ),
            },
            theirs_files={
                "config.go": (
                    "package demo\n\n"
                    "type Config struct {\n"
                    "\tHost string\n"
                    "\tRetries int\n"
                    "}\n"
                ),
            },
            expected_tokens=("type Config struct", "Host string", "Port int", "Retries int"),
        ),
        GauntletCase(
            case_id="go_receiver_methods_and_const_block",
            lang="go",
            target_file="worker.go",
            base_files={
                "go.mod": "module example.com/demo\n\ngo 1.22\n",
                "worker.go": (
                    "package demo\n\n"
                    "const (\n"
                    "\tDefaultBatch = 10\n"
                    ")\n\n"
                    "type Worker struct {\n"
                    "\tID int\n"
                    "}\n\n"
                    "func (w Worker) Base() int {\n"
                    "\treturn w.ID\n"
                    "}\n"
                ),
            },
            ours_files={
                "worker.go": (
                    "package demo\n\n"
                    "const (\n"
                    "\tDefaultBatch = 10\n"
                    "\tMaxBatch = 100\n"
                    ")\n\n"
                    "type Worker struct {\n"
                    "\tID int\n"
                    "}\n\n"
                    "func (w Worker) Base() int {\n"
                    "\treturn w.ID\n"
                    "}\n\n"
                    "func (w Worker) Next() int {\n"
                    "\treturn w.ID + 1\n"
                    "}\n"
                ),
            },
            theirs_files={
                "worker.go": (
                    "package demo\n\n"
                    "const (\n"
                    "\tDefaultBatch = 10\n"
                    "\tMinBatch = 1\n"
                    ")\n\n"
                    "type Worker struct {\n"
                    "\tID int\n"
                    "}\n\n"
                    "func (w Worker) Base() int {\n"
                    "\treturn w.ID\n"
                    "}\n\n"
                    "func (w Worker) Prev() int {\n"
                    "\treturn w.ID - 1\n"
                    "}\n"
                ),
            },
            expected_tokens=("MaxBatch", "MinBatch", "func (w Worker) Next(", "func (w Worker) Prev("),
        ),
    ]


GAUNTLET_CASES = _build_gauntlet_cases()


def _run_single_gauntlet_case(tmp_dir: Path, case: GauntletCase) -> tuple[bool, str]:
    repo = tmp_dir / case.case_id
    merge_proc, unmerged = _setup_three_way_merge(
        repo,
        base_files=case.base_files,
        ours_files=case.ours_files,
        theirs_files=case.theirs_files,
    )
    if merge_proc.returncode == 0 or not unmerged:
        return (
            False,
            f"Expected real git conflict for {case.case_id}, got rc={merge_proc.returncode}, unmerged={unmerged}",
        )
    if case.target_file not in unmerged:
        return False, f"Expected {case.target_file} in unmerged={unmerged}"

    res = resolve_git_conflicts_semantically(
        repo,
        driver="auto",
        stage_resolved=True,
        run_lint_type=False,
        run_cone_tests=False,
    )
    if not res.ok or res.verdict != "MERGED_VERIFIED":
        return False, f"verdict={res.verdict}, error={res.error}, violations={res.phase4_result.violations if res.phase4_result else None}"

    merged_text = (repo / case.target_file).read_text(encoding="utf-8")
    for line in merged_text.splitlines():
        if line.lstrip().startswith(_CONFLICT_MARKERS):
            return False, f"Conflict marker left in {case.target_file}"
    if not _balanced_delimiters(merged_text):
        return False, f"Unbalanced delimiters in {case.target_file}:\n{merged_text}"
    for token in case.expected_tokens:
        if token not in merged_text:
            return False, f"Missing expected token {token!r} in {case.target_file}:\n{merged_text}"

    remaining = _git(repo, "diff", "--name-only", "--diff-filter=U").stdout.strip()
    if remaining:
        return False, f"Unmerged index entries remain: {remaining!r}"
    staged = [ln.strip() for ln in _git(repo, "diff", "--cached", "--name-only").stdout.splitlines() if ln.strip()]
    if case.target_file not in staged:
        return False, f"{case.target_file} not staged after stage_resolved=True (staged={staged})"

    return True, "ok"


@pytest.mark.parametrize("case", GAUNTLET_CASES, ids=lambda c: c.case_id)
def test_polyglot_disjoint_3way_conflict_gauntlet_case(tmp_path: Path, case: GauntletCase) -> None:
    ok, detail = _run_single_gauntlet_case(tmp_path, case)
    assert ok, f"[{case.lang}/{case.case_id}] {detail}"


def test_polyglot_disjoint_3way_conflict_gauntlet_aggregate(tmp_path: Path) -> None:
    assert len(GAUNTLET_CASES) >= 20
    assert {"python", "typescript", "rust", "go"}.issubset({c.lang for c in GAUNTLET_CASES})
    passed = 0
    failures: list[str] = []
    for case in GAUNTLET_CASES:
        ok, detail = _run_single_gauntlet_case(tmp_path, case)
        if ok:
            passed += 1
        else:
            failures.append(f"{case.case_id}: {detail}")
    rate = passed / len(GAUNTLET_CASES)
    print(f"POLYGLOT_GAUNTLET_SCORE={passed}/{len(GAUNTLET_CASES)} ({rate * 100:.1f}%)")
    assert passed >= 17, (
        f"Gauntlet score {passed}/{len(GAUNTLET_CASES)} below 85% threshold:\n"
        + "\n".join(failures)
    )


# ---------------------------------------------------------------------------
# 2. 100% Silent Semantic Clobber Block Gauntlet (All 4 Languages)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lang", "base_files", "ours_files", "theirs_files", "expected_symbol"),
    [
        (
            "python",
            {
                "math_mod.py": "def calc(a: int) -> int:\n    return a * 2\n",
                "main.py": "from math_mod import calc\n\ndef run() -> int:\n    return calc(1)\n",
            },
            {"math_mod.py": "def calc(a: int, b: int) -> int:\n    return a + b\n"},
            {"extra.py": "from math_mod import calc\n\ndef invoke() -> int:\n    return calc(1)\n"},
            "calc",
        ),
        (
            "typescript",
            {
                "math.ts": "export function calc(a: number): number {\n  return a * 2;\n}\n",
                "main.ts": "import { calc } from './math';\nexport function run(): number { return calc(1); }\n",
            },
            {"math.ts": "export function calc(a: number, b: number): number {\n  return a + b;\n}\n"},
            {"extra.ts": "import { calc } from './math';\nexport function invoke(): number { return calc(1); }\n"},
            "calc",
        ),
        (
            "rust",
            {
                "src/lib.rs": "pub mod math;\npub mod main_mod;\n",
                "src/math.rs": "pub fn compute(a: i32) -> i32 {\n    a * 2\n}\n",
                "src/main_mod.rs": "use crate::math::compute;\npub fn run() -> i32 {\n    compute(1)\n}\n",
            },
            {"src/math.rs": "pub fn compute(a: i32, b: i32) -> i32 {\n    a + b\n}\n"},
            {"src/extra.rs": "use crate::math::compute;\npub fn invoke() -> i32 {\n    compute(1)\n}\n"},
            "compute",
        ),
        (
            "go",
            {
                "go.mod": "module example.com/app\n\ngo 1.22\n",
                "pkg/math.go": "package pkg\n\nfunc Add(a int) int {\n\treturn a * 2\n}\n",
                "main.go": 'package main\n\nimport "example.com/app/pkg"\n\nfunc Run() int {\n\treturn pkg.Add(1)\n}\n',
            },
            {"pkg/math.go": "package pkg\n\nfunc Add(a int, b int) int {\n\treturn a + b\n}\n"},
            {"extra.go": 'package main\n\nimport "example.com/app/pkg"\n\nfunc Invoke() int {\n\treturn pkg.Add(1)\n}\n'},
            "Add",
        ),
    ],
    ids=["py_arity", "ts_arity", "rs_arity", "go_arity"],
)
def test_silent_arity_drift_blocked_across_all_4_languages(
    tmp_path: Path,
    lang: str,
    base_files: dict[str, str],
    ours_files: dict[str, str],
    theirs_files: dict[str, str],
    expected_symbol: str,
) -> None:
    repo = tmp_path / f"arity_{lang}"
    merge_proc, unmerged = _setup_three_way_merge(
        repo,
        base_files=base_files,
        ours_files=ours_files,
        theirs_files=theirs_files,
    )
    # Real textual auto-merge with zero conflict markers!
    assert merge_proc.returncode == 0
    assert unmerged == []

    res = resolve_git_conflicts_semantically(
        repo,
        driver="auto",
        stage_resolved=False,
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert res.ok is False, f"[{lang}] expected arity drift block, got {res}"
    assert res.verdict == "REJECT_ROUTE_TO_REPAIR"
    assert res.phase4_result is not None
    assert len(res.phase4_result.violations) > 0
    assert res.repair_packet is not None
    assert any(expected_symbol in (v.symbol or "") or expected_symbol in v.message for v in res.phase4_result.violations)


@pytest.mark.parametrize(
    ("lang", "base_files", "ours_files", "theirs_files", "expected_symbol"),
    [
        (
            "python",
            {"api.py": "def legacy(x: int) -> int:\n    return x\n"},
            {"api.py": "def renamed(x: int) -> int:\n    return x\n"},
            {"caller.py": "from api import legacy\n\ndef run() -> int:\n    return legacy(1)\n"},
            "legacy",
        ),
        (
            "typescript",
            {"api.ts": "export function legacy(x: number): number {\n  return x;\n}\n"},
            {"api.ts": "export function renamed(x: number): number {\n  return x;\n}\n"},
            {"caller.ts": "import { legacy } from './api';\nexport function run(): number { return legacy(1); }\n"},
            "legacy",
        ),
        (
            "rust",
            {
                "src/lib.rs": "pub mod api;\n",
                "src/api.rs": "pub fn legacy(x: i32) -> i32 {\n    x\n}\n",
            },
            {"src/api.rs": "pub fn renamed(x: i32) -> i32 {\n    x\n}\n"},
            {"src/caller.rs": "use crate::api::legacy;\npub fn run() -> i32 {\n    legacy(1)\n}\n"},
            "legacy",
        ),
        (
            "go",
            {
                "go.mod": "module example.com/app\n\ngo 1.22\n",
                "pkg/api.go": "package pkg\n\nfunc Legacy(x int) int {\n\treturn x\n}\n",
            },
            {"pkg/api.go": "package pkg\n\nfunc Renamed(x int) int {\n\treturn x\n}\n"},
            {"caller.go": 'package main\n\nimport "example.com/app/pkg"\n\nfunc Run() int {\n\treturn pkg.Legacy(1)\n}\n'},
            "Legacy",
        ),
    ],
    ids=["py_deleted_callee", "ts_deleted_callee", "rs_deleted_callee", "go_deleted_callee"],
)
def test_silent_renamed_or_deleted_callee_blocked_all_4_languages(
    tmp_path: Path,
    lang: str,
    base_files: dict[str, str],
    ours_files: dict[str, str],
    theirs_files: dict[str, str],
    expected_symbol: str,
) -> None:
    repo = tmp_path / f"deleted_{lang}"
    merge_proc, unmerged = _setup_three_way_merge(
        repo,
        base_files=base_files,
        ours_files=ours_files,
        theirs_files=theirs_files,
    )
    assert merge_proc.returncode == 0
    assert unmerged == []

    res = resolve_git_conflicts_semantically(
        repo,
        driver="auto",
        stage_resolved=False,
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert res.ok is False, f"[{lang}] expected deleted callee block, got {res}"
    assert res.verdict == "REJECT_ROUTE_TO_REPAIR"
    assert res.phase4_result is not None
    assert len(res.phase4_result.violations) > 0
    assert res.repair_packet is not None
    assert any(expected_symbol in (v.symbol or "") or expected_symbol in v.message for v in res.phase4_result.violations)


@pytest.mark.parametrize(
    ("lang", "target_file", "base_files", "ours_files", "theirs_files", "dup_symbol"),
    [
        (
            "python",
            "dup.py",
            {"dup.py": "def base_fn() -> int:\n    return 0\n"},
            {"dup.py": "def base_fn() -> int:\n    return 0\n\n\ndef helper() -> int:\n    return 1\n"},
            {"dup.py": "def base_fn() -> int:\n    return 0\n\n\ndef helper() -> int:\n    return 2\n"},
            "helper",
        ),
        (
            "typescript_func",
            "dup.ts",
            {"dup.ts": "export function baseFn(): number { return 0; }\n"},
            {"dup.ts": "export function baseFn(): number { return 0; }\nexport function helper(): number { return 1; }\n"},
            {"dup.ts": "export function baseFn(): number { return 0; }\nexport function helper(): number { return 2; }\n"},
            "helper",
        ),
        (
            "typescript_type",
            "types.ts",
            {"types.ts": "export type BaseId = string;\n"},
            {"types.ts": "export type BaseId = string;\nexport type Payload = { a: number };\n"},
            {"types.ts": "export type BaseId = string;\nexport type Payload = { b: string };\n"},
            "Payload",
        ),
        (
            "rust",
            "src/dup.rs",
            {"src/dup.rs": "pub fn base_fn() -> i32 {\n    0\n}\n"},
            {"src/dup.rs": "pub fn base_fn() -> i32 {\n    0\n}\n\npub fn helper() -> i32 {\n    1\n}\n"},
            {"src/dup.rs": "pub fn base_fn() -> i32 {\n    0\n}\n\npub fn helper() -> i32 {\n    2\n}\n"},
            "helper",
        ),
        (
            "go",
            "dup.go",
            {
                "go.mod": "module example.com/app\n\ngo 1.22\n",
                "dup.go": "package app\n\nfunc BaseFn() int {\n\treturn 0\n}\n",
            },
            {"dup.go": "package app\n\nfunc BaseFn() int {\n\treturn 0\n}\n\nfunc Helper() int {\n\treturn 1\n}\n"},
            {"dup.go": "package app\n\nfunc BaseFn() int {\n\treturn 0\n}\n\nfunc Helper() int {\n\treturn 2\n}\n"},
            "Helper",
        ),
    ],
    ids=["py_dup", "ts_dup_fn", "ts_dup_type", "rs_dup", "go_dup"],
)
def test_duplicate_symbol_conflict_blocked_and_rolls_back_verbatim(
    tmp_path: Path,
    lang: str,
    target_file: str,
    base_files: dict[str, str],
    ours_files: dict[str, str],
    theirs_files: dict[str, str],
    dup_symbol: str,
) -> None:
    repo = tmp_path / f"dup_{lang}"
    merge_proc, unmerged = _setup_three_way_merge(
        repo,
        base_files=base_files,
        ours_files=ours_files,
        theirs_files=theirs_files,
    )
    assert merge_proc.returncode != 0
    assert target_file in unmerged

    target_path = repo / target_file
    original_bytes = target_path.read_bytes()
    assert b"<<<<<<<" in original_bytes

    res = resolve_git_conflicts_semantically(
        repo,
        driver="auto",
        stage_resolved=True,
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert res.ok is False, f"[{lang}] expected duplicate symbol {dup_symbol!r} to be blocked, got {res}"
    assert res.verdict in ("REJECT_MERGE_CONFLICT", "REJECT_ROUTE_TO_REPAIR")
    assert res.repair_packet is not None
    # On-disk bytes with conflict markers MUST be restored verbatim
    assert target_path.read_bytes() == original_bytes


def test_cross_branch_top_level_and_method_clobber_blocked(tmp_path: Path) -> None:
    # Top-level declaration drop via real git conflict that merges cleanly in one side
    repo_top = tmp_path / "clobber_top"
    merge_proc, unmerged = _setup_three_way_merge(
        repo_top,
        base_files={
            "mod.py": (
                "def keep() -> int:\n"
                "    return 1\n\n\n"
                "def vital() -> int:\n"
                "    return 2\n"
            ),
        },
        ours_files={
            "mod.py": (
                "def keep() -> int:\n"
                "    return 1\n"
            ),
        },
        theirs_files={
            "mod.py": (
                "def keep() -> int:\n"
                "    return 1\n\n\n"
                "def vital() -> int:\n"
                "    return 99\n"
            ),
        },
    )
    assert merge_proc.returncode != 0
    assert "mod.py" in unmerged
    orig_top = (repo_top / "mod.py").read_bytes()
    res_top = resolve_git_conflicts_semantically(
        repo_top,
        driver="auto",
        stage_resolved=True,
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert res_top.ok is False
    assert res_top.verdict in ("REJECT_MERGE_CONFLICT", "REJECT_ROUTE_TO_REPAIR")
    assert (repo_top / "mod.py").read_bytes() == orig_top

    # Intra-class method drop across branches
    repo_cls = tmp_path / "clobber_method"
    merge_proc2, unmerged2 = _setup_three_way_merge(
        repo_cls,
        base_files={
            "svc.py": (
                "class Svc:\n"
                "    def base(self) -> int:\n"
                "        return 1\n\n"
                "    def critical(self) -> int:\n"
                "        return 2\n"
            ),
        },
        ours_files={
            "svc.py": (
                "class Svc:\n"
                "    def base(self) -> int:\n"
                "        return 1\n"
            ),
        },
        theirs_files={
            "svc.py": (
                "class Svc:\n"
                "    def base(self) -> int:\n"
                "        return 1\n\n"
                "    def critical(self) -> int:\n"
                "        return 42\n"
            ),
        },
    )
    assert merge_proc2.returncode != 0
    assert "svc.py" in unmerged2
    orig_cls = (repo_cls / "svc.py").read_bytes()
    res_cls = resolve_git_conflicts_semantically(
        repo_cls,
        driver="auto",
        stage_resolved=True,
        run_lint_type=False,
        run_cone_tests=False,
    )
    assert res_cls.ok is False
    assert res_cls.verdict in ("REJECT_MERGE_CONFLICT", "REJECT_ROUTE_TO_REPAIR")
    assert (repo_cls / "svc.py").read_bytes() == orig_cls


# ---------------------------------------------------------------------------
# 3. Real Stage-3 incremental_ci.py Cone Test Execution (NO MOCK RUNNER)
# ---------------------------------------------------------------------------


def test_stage3_real_pytest_failure_rejects_and_rolls_back_verbatim(tmp_path: Path) -> None:
    repo = tmp_path / "stage3_fail"
    base_files = {
        "src/__init__.py": "",
        "src/calc.py": (
            "def compute(x: int) -> int:\n"
            "    return x + 10\n"
        ),
        "tests/__init__.py": "",
        "tests/test_calc.py": (
            "from src.calc import compute\n\n"
            "def test_compute() -> None:\n"
            "    assert compute(2) == 12\n"
        ),
    }
    # Ours changes compute body (breaking test_compute), theirs adds disjoint sibling right after -> real git conflict
    ours_files = {
        "src/calc.py": (
            "def compute(x: int) -> int:\n"
            "    return x + 999\n"
        ),
    }
    theirs_files = {
        "src/calc.py": (
            "def compute(x: int) -> int:\n"
            "    return x + 10\n\n\n"
            "def extra(x: int) -> int:\n"
            "    return x * 2\n"
        ),
    }
    merge_proc, unmerged = _setup_three_way_merge(
        repo,
        base_files=base_files,
        ours_files=ours_files,
        theirs_files=theirs_files,
    )
    assert merge_proc.returncode != 0
    assert "src/calc.py" in unmerged

    calc_path = repo / "src/calc.py"
    original_bytes = calc_path.read_bytes()
    assert b"<<<<<<<" in original_bytes

    res = resolve_git_conflicts_semantically(
        repo,
        driver="auto",
        stage_resolved=True,
        run_lint_type=False,
        run_cone_tests=True,
        include_always_on_invariants=False,
    )
    assert res.ok is False
    assert res.verdict == "REJECT_ROUTE_TO_REPAIR"
    assert res.phase4_result is not None
    assert "tests/test_calc.py" in res.phase4_result.selected_tests
    stage3 = res.phase4_result.stages["stage3_cone_tests"]
    assert stage3["ran"] is True
    assert stage3["ok"] is False
    assert calc_path.read_bytes() == original_bytes


def test_stage3_real_pytest_pass_and_2hop_transitive_selection(tmp_path: Path) -> None:
    repo = tmp_path / "stage3_pass"
    base_files = {
        "src/__init__.py": "",
        "src/core.py": (
            "def core_val(x: int) -> int:\n"
            "    return x * 2\n"
        ),
        "src/service.py": (
            "from src.core import core_val\n\n"
            "def serve(x: int) -> int:\n"
            "    return core_val(x) + 1\n"
        ),
        "tests/__init__.py": "",
        "tests/test_service.py": (
            "from src.service import serve\n\n"
            "def test_serve() -> None:\n"
            "    assert serve(5) == 11\n"
        ),
    }
    ours_files = {
        "src/core.py": (
            "def core_val(x: int) -> int:\n"
            "    return x * 2\n\n\n"
            "def helper_a(x: int) -> int:\n"
            "    return x + 1\n"
        ),
    }
    theirs_files = {
        "src/core.py": (
            "def core_val(x: int) -> int:\n"
            "    return x * 2\n\n\n"
            "def helper_b(x: int) -> int:\n"
            "    return x + 2\n"
        ),
    }
    merge_proc, unmerged = _setup_three_way_merge(
        repo,
        base_files=base_files,
        ours_files=ours_files,
        theirs_files=theirs_files,
    )
    assert merge_proc.returncode != 0
    assert "src/core.py" in unmerged

    res = resolve_git_conflicts_semantically(
        repo,
        driver="auto",
        stage_resolved=True,
        run_lint_type=False,
        run_cone_tests=True,
        include_always_on_invariants=False,
    )
    assert res.ok is True, f"Expected Stage-3 pass, got verdict={res.verdict}, error={res.error}"
    assert res.verdict == "MERGED_VERIFIED"
    assert res.phase4_result is not None
    assert "tests/test_service.py" in res.phase4_result.selected_tests
    stage3 = res.phase4_result.stages["stage3_cone_tests"]
    assert stage3["ran"] is True
    assert stage3["ok"] is True

    merged_core = (repo / "src/core.py").read_text(encoding="utf-8")
    _assert_no_conflict_markers(merged_core, "src/core.py")
    assert "def helper_a(" in merged_core
    assert "def helper_b(" in merged_core
    assert _git(repo, "diff", "--name-only", "--diff-filter=U").stdout.strip() == ""
    staged = [ln.strip() for ln in _git(repo, "diff", "--cached", "--name-only").stdout.splitlines() if ln.strip()]
    assert "src/core.py" in staged


def test_real_repo_always_on_invariants_and_cone_selection() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    changed = ["fractalpus/autopilot/phase4_semantic_gate.py"]

    receipt = select_affected_tests(repo_root, changed)
    assert "tests/test_fm4_phase4_semantic_merge_gate.py" in receipt["selected_tests"]

    cone_selected = _select_cone_tests(
        repo_root,
        changed,
        tuple(changed),
        include_always_on_invariants=True,
    )
    assert "tests/test_fm4_phase4_semantic_merge_gate.py" in cone_selected
    for inv in ALWAYS_ON_INVARIANT_TESTS:
        if (repo_root / inv).is_file():
            assert inv in cone_selected, f"Missing always-on invariant {inv} in {cone_selected}"
