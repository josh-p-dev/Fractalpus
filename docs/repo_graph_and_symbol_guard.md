# Repository Code Graph, Symbol Guard, and Fact Cards

This document specifies the three pure-stdlib modules that provide local AST indexing, weighted BM25F symbol search, target path/symbol validation, and prose grounding verification:

- `scripts/repo_graph.py` — SQLite WAL + FTS5 code graph with incremental updates, call/import resolution, reverse-dependency impact traversal, and BM25F search.
- `scripts/symbol_guard.py` — Symlink-loop-safe path containment, AST symbol definition checks, line-range validation, and deterministic Levenshtein suggestions.
- `scripts/fact_card.py` — Canonical AST fact-card extraction, sparsity guardrail, semantic-role classification, and prose ownership grounding checks.

## 1. Architecture Overview

All three modules rely exclusively on the Python standard library (`argparse`, `ast`, `collections`, `dataclasses`, `hashlib`, `json`, `math`, `os`, `pathlib`, `re`, `sqlite3`, `stat`, `sys`, `typing`). There are no external vector databases and no third-party dependencies.

### Per-Repository Isolation

By default, `RepoGraph.for_repo(repo_root)` stores index state at:

```text
<repo_root>/.ops/cache/code_graph.db
```

Each repository maintains an isolated SQLite database under its own `.ops/cache/` directory. When `RepoGraph(db_path, repo_root=None)` is called directly:

- If `db_path.parent.name == "cache"` and `db_path.parent.parent.name == ".ops"`, `repo_root` defaults to `db_path.parent.parent.parent.resolve()`.
- Otherwise, `repo_root` defaults to `db_path.parent.resolve()`.

Directory traversal skips `IGNORED_DIRS`:

```python
IGNORED_DIRS: frozenset[str] = frozenset(
    {".git", ".ops", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache"}
)
```

### Indexed Symbol and Edge Model

- Qualified symbol IDs use the format `<rel_path>::<symbol>`, e.g. `scripts/repo_graph.py::RepoGraph.search_bm25f`, with module-level scope represented as `<rel_path>::<module>`.
- `repo_graph.py` indexes top-level `function`, `async_function`, `class`, `constant` (matching `^[A-Z][A-Z0-9_]*$`), `variable` (skipping dunder names starting and ending with `__`), and class body `method` and `async_method`.
- Signatures are collapsed to a single line and truncated at `_MAX_SIGNATURE_LEN = 160` characters.
- Edge resolution covers `self`/`cls` method calls, same-file symbols, imported aliases/modules (including relative imports), and unique repo-wide bare symbol names.
- `update_incremental(changed_paths, repo_root=None)` skips files whose `(mtime_ns, content_sha256)` are unchanged, removes deleted files, and re-resolves edges for touched files, unresolved edges (`resolved == 0`), edges targeting touched files or matching changed module stems/symbol names, and outgoing calls from files whose import edges were affected.

## 2. SQLite WAL and FTS5 Schema

On connection initialization, `RepoGraph.__init__` configures write-ahead logging and normal synchronization:

```sql
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
```

The schema created by `RepoGraph._init_schema` is:

```sql
CREATE TABLE IF NOT EXISTS files (
    rel_path TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL,
    ast_sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS symbols (
    qual_id TEXT PRIMARY KEY,
    rel_path TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    ast_hash TEXT NOT NULL,
    signature TEXT NOT NULL,
    semantic_role TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS edges (
    from_qual TEXT NOT NULL,
    to_name TEXT NOT NULL,
    to_qual TEXT,
    kind TEXT NOT NULL,
    line INTEGER NOT NULL,
    resolved INTEGER NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(
    name,
    rel_path,
    signature,
    kind,
    tokenize="unicode61 tokenchars '_'"
);
```

- `symbols_fts` shares `rowid` with `symbols` so inserts and deletes stay synchronized.
- Setting `tokenize="unicode61 tokenchars '_'"` keeps snake_case identifiers intact as single tokens.

## 3. BM25F Scoring and Clarity Math

`RepoGraph.search_bm25f(query, limit=10)` extracts query tokens using `_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")`, quotes each token, and runs an FTS5 `MATCH` query with an implicit `AND` first. If `AND` returns no rows and there are multiple tokens, it falls back to an `OR` query.

### Field Weights

The SQLite `bm25()` column weights match the `symbols_fts` column order:

```sql
SELECT s.qual_id, s.rel_path, s.name, s.kind, s.line,
       bm25(symbols_fts, 10.0, 2.0, 3.0, 1.0) AS bm25_raw
FROM symbols_fts
JOIN symbols s ON s.rowid = symbols_fts.rowid
WHERE symbols_fts MATCH ?
```

| FTS5 Column | Weight |
| --- | ---: |
| `name` | `10.0` |
| `rel_path` | `2.0` |
| `signature` | `3.0` |
| `kind` | `1.0` |

### Tie-Break Boosts and Confidence Formula

Because SQLite `bm25()` returns negative values where more negative is a better match, scores are negated and clamped positive before applying boosts:

```python
pos_score = max(1e-9, -raw_val)
if name.lower() == query_lower:
    pos_score *= 1.03
if kind == "class":
    pos_score *= 1.01
```

Results are sorted by `(-pos_score, qual_id)`. With `top1_score = scored[0][0]`:

- `gap_top2`:
  - `1.0` if only one result matched
  - otherwise `max(0.0, (top1_score - top2_score) / top1_score)`
- `clarity`:
  ```python
  clarity = max(0.0, min(30.0, math.sqrt(gap_top2) * 40.0 - 8.0))
  ```
- For each hit in `scored[:limit]`:
  ```python
  normalized = boosted / top1_score
  confidence = round(min(100.0, normalized * 70.0 + clarity), 2)
  ```

Each match is returned as a frozen `SearchHit` dataclass with fields:
`qual_id`, `bm25_raw`, `normalized`, `gap_top2`, `confidence`, `rel_path`, `name`, `kind`, `line`, and `clarity`.

## 4. `symbol_guard.py` Validation and Status Taxonomy

`validate_target(repo_root, rel_path, symbol=None, line=None)` validates that a repository-relative path points to a regular file inside `repo_root`, optionally checks that a symbol is defined in that file (including dotted class methods such as `MyClass.run`), and optionally checks that a 1-based line number is within `1..len(source.splitlines())`.

### `TargetCheck` Dataclass and `ok` Property

```python
@dataclass
class TargetCheck:
    status: str
    rel_path: str
    symbol: str | None = None
    line: int | None = None
    defined_line: int | None = None
    defined_end_line: int | None = None
    suggestions: list[str] = field(default_factory=list)
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == STATUS_VALID
```

### Status Taxonomy

| Constant | String Value | Condition |
| --- | --- | --- |
| `STATUS_VALID` | `"VALID"` | Path is contained and regular, requested symbol (if any) is defined, and requested line (if any) is in range. |
| `STATUS_HALLUCINATED_PATH` | `"HALLUCINATED_PATH"` | Path is empty, non-string, contains NUL, is absolute/UNC/drive-prefixed, contains `..`, escapes `repo_root`, hits a symlink loop or exceeds `_MAX_SYMLINK_HOPS`, is not a regular file, or cannot be stat'd/read. |
| `STATUS_HALLUCINATED_SYMBOL` | `"HALLUCINATED_SYMBOL"` | File fails `ast.parse` (`SyntaxError`) or the requested symbol is neither defined nor imported in the file. |
| `STATUS_IMPORTED_NOT_DEFINED` | `"IMPORTED_NOT_DEFINED"` | Symbol (or the leading segment `head` of a dotted symbol when `head` is not defined) is imported in the module rather than defined there. |
| `STATUS_LINE_OUT_OF_RANGE` | `"LINE_OUT_OF_RANGE"` | Provided `line` is `< 1` or `> num_lines`. Checked both when `symbol is None` and after confirming `symbol` is defined. |

### Top-5 Levenshtein Suggestions

When returning `STATUS_IMPORTED_NOT_DEFINED` or `STATUS_HALLUCINATED_SYMBOL` (except on `SyntaxError`), `top_suggestions(symbol, defined_names, limit=5)` returns up to 5 closest unique defined symbol names sorted deterministically by:

```python
(levenshtein(q_lower, c.lower()), levenshtein(query, c), c)
```

### Symlink Loop and Containment Safety

`_resolve_contained_file` walks path segments incrementally using `os.lstat` and enforces:

- `_MAX_SYMLINK_HOPS = 16` maximum symlink hops per resolution.
- `visited_links` cycle detection to reject symlink loops immediately.
- Containment checks via `os.path.commonpath` (`_is_within_root`) on every step and resolved symlink target, rejecting escapes outside `repo_root`.
- Rejection of absolute paths, Windows drive/UNC prefixes, `..` traversal, NUL bytes, and non-regular files.

## 5. `fact_card.py` Extraction and Prose Grounding

`extract_fact_card(repo_root, rel_path)` uses `_resolve_safe_repo_file` (with the same `_MAX_SYMLINK_HOPS = 16`, cycle detection, and containment rules) and parses the file via `ast.parse` to build a `FactCard`.

### `FactCard`, `SymbolFact`, and `GroundingResult`

```python
@dataclass
class SymbolFact:
    name: str
    kind: str
    line: int
    end_line: int
    signature: str
    semantic_role: str
    ast_hash: str


@dataclass
class FactCard:
    rel_path: str
    ast_sha256: str
    docstring: str
    symbol_count: int
    sparse_mode: bool
    summary_mode: str
    defined_symbols: List[SymbolFact]
    imported_symbols: List[str]


@dataclass
class GroundingResult:
    grounded: bool
    violations: List[str]
    reason: str = ""
```

In `fact_card.py`, top-level `ast.Assign` and `ast.AnnAssign` targets (where `target` is an `ast.Name`) are recorded with `kind="constant"`; class methods are named `<ClassName>.<method_name>` with `kind="method"` or `"async_method"`. `imported_symbols` collects sorted local names from all `ast.Import` and non-wildcard `ast.ImportFrom` statements across `ast.walk(tree)`.

### Canonical `ast_sha256`

Both `fact_card._canonical_ast_hash` and `repo_graph.compute_ast_sha256` hash the canonical AST dump without source line/column attributes:

```python
dumped = ast.dump(node, annotate_fields=True, include_attributes=False)
return hashlib.sha256(dumped.encode("utf-8")).hexdigest()
```

### Sparsity Guardrail

When a module defines fewer than 3 symbols:

```python
symbol_count = len(defined_symbols)
sparse_mode = symbol_count < 3
summary_mode = "docstring_only" if sparse_mode else "full"
```

### 5-Value `semantic_role` Taxonomy

Both `repo_graph.classify_semantic_role(name, kind="")` and `fact_card.classify_semantic_role(name, kind="")` match `name.lower()` against the keyword tuples in priority order and fall back to `"internal"`:

| Role | Keywords (substring match on `name.lower()`, checked in order) |
| --- | --- |
| `"threshold"` | `"threshold"`, `"cutoff"`, `"epsilon"`, `"margin"`, `"min_score"`, `"confidence_min"`, `"gate"` |
| `"limit"` | `"limit"`, `"max_"`, `"min_"`, `"cap"`, `"budget"`, `"timeout"`, `"retries"`, `"depth"`, `"quota"`, `"ttl"` |
| `"config"` | `"config"`, `"cfg"`, `"setting"`, `"option"`, `"default"`, `"env"`, `"flag"`, `"param"`, `"schema"` |
| `"model"` | `"model"`, `"llm"`, `"tier"`, `"embed"`, `"token"`, `"prompt"`, `"weight"`, `"bm25"`, `"rank"`, `"score"` |
| `"internal"` | Fallback when none of the above keywords match. |

### `check_grounding` Ownership Rules

`check_grounding(fact_card, prose)` computes:

```python
defined_names = {sym.name for sym in fact_card.defined_symbols}
foreign_imports = set(fact_card.imported_symbols) - defined_names
```

If `foreign_imports` or `prose` is empty, it returns `GroundingResult(grounded=True, violations=[], reason="ok")`. Otherwise, it flags any foreign imported symbol claimed by:

1. **Active ownership verbs** (`_ACTIVE_VERB_RE`, case-insensitive):
   `defines`, `define`, `implements`, `implement`, `owns`, `own`, `provides`, `provide`, `declares`, `declare`, `contains`, `contain`, `exposes`, `expose`, `exports`, `export`, `introduces`, `introduce`.
   - Symbols are scanned in the clause immediately after the verb until `_CLAUSE_STOP_RE` matches (sentence punctuation `.`, `;`, `!`, `?`, `\n`; contrast words `while`, `but`, `whereas`, `however`, `although`, `though`; `and` followed by an import/call/use verb; or `imports?`, `calls?`, `uses?`, `reuses?`, `delegates?`, `invokes?`, `references?`, `wraps?`, `consumes?`, `depends?`).
   - Word-boundary matching uses `(?<![A-Za-z0-9_.])<sym>(?![A-Za-z0-9_])`.
   - **Negation allowance:** `_is_negated_before` inspects up to 80 characters before the verb (resetting after `_LOOKBACK_BOUNDARY_RE`) and skips the verb if `_NEGATION_RE` matches (`does not`, `doesn't`, `do not`, `don't`, `did not`, `didn't`, `will not`, `won't`, `cannot`, `can't`, `never`, `neither`, `nor`, `not`, `without`).
2. **Passive ownership claims** (`_PASSIVE_CLAIM_RE`, case-insensitive):
   `<sym> is|are [not|never|n't] [also|currently|directly|locally|only] defined|implemented|declared|owned|provided|exposed|exported in|by|here`.
   - Skipped when the optional `neg` group (`not`, `never`, `n't`) is present.
3. **`lives in this file/module` claims** (`_LIVES_CLAIM_RE`, case-insensitive):
   `<sym> [does not|doesn't|do not|don't|never|cannot|can't] lives? in this file|module`.
   - Skipped when the optional `neg` group is present.

If any foreign imported symbols match, `check_grounding` returns `GroundingResult(grounded=False, violations=sorted(offenders), reason="prose claims ownership of foreign imported symbol(s): ...")`.

## 6. CLI Usage (`scripts/repo_graph.py`)

Supported flags defined by `_build_arg_parser`:

| Flag | Default | Description |
| --- | --- | --- |
| `--repo` | `"."` | Repository root path |
| `--db` | `None` | Optional SQLite DB path (default: `<repo>/.ops/cache/code_graph.db`) |
| `--build` | `False` | Perform a clean rebuild |
| `--search` | `None` | BM25F symbol search query |
| `--impact` | `None` | One or more relative file paths for reverse-dependency impact |
| `--callers` | `None` | List callers for a symbol |
| `--callees` | `None` | List callees for a symbol |
| `--limit` | `10` | Search result limit |
| `--max-depth` | `3` | Impact BFS max depth |
| `--json` | `False` | Output results as JSON |

Examples:

```bash
# Clean rebuild using default <repo>/.ops/cache/code_graph.db
python -B scripts/repo_graph.py --repo . --build

# BM25F symbol search with limit and JSON output
python -B scripts/repo_graph.py --repo . --search "validate_target" --limit 5 --json

# Transitive reverse-dependency impact up to 2 hops
python -B scripts/repo_graph.py --repo . --impact scripts/symbol_guard.py --max-depth 2 --json

# Callers and callees for a symbol using a custom DB path
python -B scripts/repo_graph.py --repo . --db .ops/cache/code_graph.db --callers scripts/repo_graph.py::RepoGraph.search_bm25f --callees scripts/repo_graph.py::RepoGraph.search_bm25f --json
```

## 7. Python API Examples

### `repo_graph.py`

```python
from scripts.repo_graph import RepoGraph

with RepoGraph.for_repo(".") as graph:
    built = graph.build()
    hits = graph.search_bm25f("validate_target", limit=5)
    for hit in hits:
        print(hit.qual_id, hit.confidence, hit.clarity, hit.gap_top2)

    callers = graph.callers("validate_target")
    callees = graph.callees("scripts/repo_graph.py::RepoGraph.build")
    impacted = sorted(graph.impact(["scripts/symbol_guard.py"], max_depth=3))

    # Incremental update for changed or deleted files
    updated = graph.update_incremental(["scripts/symbol_guard.py"])
```

### `symbol_guard.py`

```python
from scripts.symbol_guard import STATUS_VALID, validate_target

check = validate_target(".", "scripts/repo_graph.py", symbol="RepoGraph.search_bm25f", line=959)
if check.ok:
    print(check.status, check.defined_line, check.defined_end_line)
else:
    print(check.status, check.reason, check.suggestions)
```

### `fact_card.py`

```python
from scripts.fact_card import check_grounding, extract_fact_card

card = extract_fact_card(".", "scripts/symbol_guard.py")
print(card.symbol_count, card.sparse_mode, card.summary_mode, card.ast_sha256)

prose = "This module defines validate_target and imports ast."
result = check_grounding(card, prose)
print(result.grounded, result.violations, result.reason)
```
