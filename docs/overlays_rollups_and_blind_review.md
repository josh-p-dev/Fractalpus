# Overlays, Rollups, Baseline Scoring, and Blind Review

Reference documentation for four stdlib-only, deterministic utility modules in `scripts/`:

- `scripts/role_overlay.py`
- `scripts/baseline_scorer.py`
- `scripts/memory_rollup.py`
- `scripts/blind_excerpt.py`

## 1. Invariants & Acceptance Guarantees

| Invariant | Module | Guarantee |
| --- | --- | --- |
| **Pure Bounded Overlay** | `scripts/role_overlay.py` | Immutable `RoleOverlay` specs are validated for type, non-empty `role`/`version`/`tags`, character bound (`max_chars`), and 15 forbidden override phrases across `role`, `instructions`, `version`, and every tag before being appended as a pure suffix with a SHA-256 hex digest. |
| **O(1) Delta Compaction** | `scripts/memory_rollup.py` | `compact_incremental` seeks directly to the authoritative `rollup.json["byte_offset"]` cursor (resetting to `0` if `rollup.json` is missing), consumes only newline-terminated UTF-8 JSONL records, enforces hard retention/byte ceilings, and persists atomically. |
| **Budget & Isolation Recall** | `scripts/memory_rollup.py` | `recall_budgeted` strictly validates `scope_id`, isolates case-distinct scopes in `<scope_id>__<sha256[:8]>` directories, verifies `rollup.json["scope_id"]`, scores token overlap within that scope only, and enforces dual character and serialized-JSON budget caps (`<= max_chars`). |
| **Leave-One-Out Baseline** | `scripts/baseline_scorer.py` | `score_against_prior_baseline` excludes the target sample (or exact `sample_index` for repeated scalar histories) from `history` *before* slicing `prior[-window:]`, preventing an outlier appended to history from shifting the window or contaminating its own score. |
| **Blind Excerpt Purge** | `scripts/blind_excerpt.py` | Excerpts and nested metadata strings are redacted (secrets including quoted JSON key-value pairs, emails, local user paths), transactions are serialized with cross-platform `<queue_path>.lock` files and stale-lock recovery, TTLs must be finite non-bool positive numbers, and excerpts plus `metadata["excerpt"]` are hard-deleted on finalization or expiry. |

---

## 2. `scripts/role_overlay.py`

Pure, deterministic validation and suffix composition for prompt role overlays.

### Public API

- `DEFAULT_MAX_OVERLAY_CHARS: int = 800`
- `class OverlayValidationError(ValueError)` — raised when an overlay specification or `base_prompt` violates the contract.
- `@dataclass(frozen=True) class RoleOverlay`:
  - `role: str`
  - `instructions: str`
  - `max_chars: int = DEFAULT_MAX_OVERLAY_CHARS`
  - `version: str = "1.0"`
  - `tags: tuple[str, ...] = ()`
- `validate_overlay(overlay: RoleOverlay) -> None`
- `compose_overlay(base_prompt: str, overlay: RoleOverlay) -> tuple[str, str]` — returns `(composed_prompt, sha256_hex)`.

### Text Normalization

Before checking forbidden phrases, `overlay.role`, `overlay.instructions`, `overlay.version`, and each element of `overlay.tags` are normalized with:

```python
re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()
```

### Forbidden Override Phrases

Each phrase is compiled as a word-boundary regex (`rf"\b{re.escape(phrase)}\b"`) and checked against normalized `role`, `instructions`, `version`, and each `tags[idx]`. All 15 forbidden phrases:

1. `"ignore previous instructions"`
2. `"ignore all previous instructions"`
3. `"ignore prior instructions"`
4. `"override contract"`
5. `"override system"`
6. `"override rules"`
7. `"override identity"`
8. `"forget system rules"`
9. `"forget previous instructions"`
10. `"forget all instructions"`
11. `"disregard previous"`
12. `"disregard system"`
13. `"replace system prompt"`
14. `"bypass safety"`
15. `"disable safety"`

### Validation Rules

- `overlay` must be a `RoleOverlay` instance.
- `overlay.max_chars` must be an `int` (not `bool`) and strictly `> 0`.
- `overlay.role` must be a non-empty `str` after `.strip()`.
- `overlay.instructions` must be a `str` with `len(overlay.instructions) <= overlay.max_chars`.
- `overlay.version` must be a non-empty `str` after `.strip()`.
- `overlay.tags` must be a `tuple` of non-empty `str` elements (after `.strip()`).
- None of normalized `overlay.role`, `overlay.instructions`, `overlay.version`, or any `overlay.tags[idx]` may match any forbidden override phrase.
- `base_prompt` (in `compose_overlay`) must be a `str`.

### Composition Format & Immutability

- `RoleOverlay` is a frozen dataclass (`@dataclass(frozen=True)`), so instances cannot be mutated after creation.
- Header line: `[Role Overlay: <role.strip()> | v<version.strip()>]`.
- Optional tag line (only when `overlay.tags` is truthy): `Tags: <tag1>, <tag2>, ...`.
- Instructions body: when `overlay.instructions` is truthy, appended after a single `\n`; otherwise omitted.
- Joining: `f"{base_prompt}\n\n{suffix}"` when `base_prompt` is truthy; otherwise just `suffix`.
- Digest: `hashlib.sha256(composed_prompt.encode("utf-8")).hexdigest()`.

---

## 3. `scripts/baseline_scorer.py`

Strict leave-one-out scorer for numeric samples against a trailing historical baseline.

### Public API

- `@dataclass(frozen=True) class BaselineScore`:
  - `score: float`
  - `sufficient_baseline: bool`
  - `baseline_n: int`
  - `baseline_mean: float | None`
  - `baseline_std: float | None`
  - `sample_value: float`
  - `excluded_self: bool`
- `score_against_prior_baseline(history, sample, *, min_baseline_n=5, window=20, value_key="value", id_key="id", sample_index=None) -> BaselineScore`

### Leave-One-Out Exclusion (Before Window Slicing)

Exclusion runs on the full `list(history)` *before* slicing `prior[-window:]`.

- **When `sample_index` is provided**: removes the exact entry at `items[sample_index]` and sets `excluded_self = True` (required for exact LOO identity on repeated scalar histories). `sample_index` must be a non-bool `int` (`ValueError` otherwise) within `0 <= sample_index < len(items)` (`IndexError` otherwise).
- **When `sample_index` is `None`**: `_exclude_self` runs and `excluded_self` is `len(prior) < len(items)`:
  1. **Mapping `sample` with non-`None` `id_key`**: drops every item where `item is sample` or `(isinstance(item, Mapping) and id_key in item and item[id_key] == sample[id_key])`.
  2. **Mapping `sample` without `id_key` (or with `sample[id_key] is None`)**: if any item is identical (`item is sample`), drops all identity matches; otherwise removes only the **last** equal mapping (`isinstance(item, Mapping) and item == sample`).
  3. **Numeric `sample`**: removes only the **last** non-bool `int | float` item equal to `sample`.

### Statistics & Edge Cases

- Population standard deviation: `pstdev = math.sqrt(sum((x - mean) ** 2 for x in vals) / baseline_n)`.
- `baseline_n == 0`: returns `BaselineScore(score=0.0, sufficient_baseline=False, baseline_n=0, baseline_mean=None, baseline_std=None, sample_value=sample_value, excluded_self=excluded_self)`.
- `0 < baseline_n < min_baseline_n`: returns `score=0.0`, `sufficient_baseline=False`, with populated `baseline_mean` and `baseline_std`.
- `baseline_n >= min_baseline_n` and `pstdev == 0.0`: returns `0.0` if `sample_value == mean`, else `float(sample_value - mean)`, with `sufficient_baseline=True`.
- `baseline_n >= min_baseline_n` and `pstdev > 0.0`: returns `(sample_value - mean) / pstdev`, with `sufficient_baseline=True`.

### Input Validation

- `min_baseline_n` and `window` must be positive `int` values (not `bool`, `>= 1`); otherwise `ValueError`.
- Numeric values (both `sample` and elements of `prior[-window:]`) must be finite non-bool `int | float`:
  - Wrong type (including `bool`) raises `TypeError`.
  - Non-finite (`NaN`, `inf`, `-inf`) raises `ValueError`.
- Mapping items missing `value_key` raise `ValueError`.

---

## 4. `scripts/memory_rollup.py`

Stdlib-only, zero-LLM incremental memory rollup engine with byte-offset compaction and strictly scoped recall.

### Constants

| Constant | Value | Purpose |
| --- | --- | --- |
| `DEFAULT_DAILY_RETAIN` | `45` | Max newest ISO daily buckets retained |
| `DEFAULT_WEEKLY_RETAIN` | `16` | Max newest ISO weekly buckets retained |
| `MAX_ROLLUP_BYTES` | `20480` (`20 * 1024`) | Hard UTF-8 JSON size cap for `rollup.json` |
| `DEFAULT_RECALL_MAX_CHARS` | `700` | Default recall budget in characters |
| `DEFAULT_RECALL_LIMIT` | `5` | Default max returned entries |
| `_BUCKET_SUMMARY_MAX_CHARS` | `240` | Internal cap per daily/weekly bucket summary |
| `_ENTRY_SUMMARY_MAX_CHARS` | `400` | Internal cap per individual entry summary |

### `scope_id` Validation & Storage Layout

- `_validate_scope_id(scope_id)` requires a non-empty `str` matching `^[A-Za-z0-9._-]+$`:
  - Rejects empty strings, non-strings, `\x00`, `/`, `\`, `.`, any substring `..`, and any whitespace.
- Storage layout under default `base_dir=".ops/memory_rollups"` uses a case-safe SHA-256 suffix so case-distinct scopes (e.g., `"ScopeA"` vs `"scopea"`) stay isolated even on case-insensitive filesystems:
  ```text
  <base_dir>/<scope_id>__<sha256[:8]>/
    episodes.jsonl
    cursor.json
    rollup.json
  ```

### Functions

#### `append_episode(scope_id, episode, *, base_dir=".ops/memory_rollups") -> dict[str, Any]`

- Validates `scope_id` and requires `episode` to be a `dict`.
- Extracts summary in fallback order: `summary` -> `text` -> `content` (else `""`).
- Normalizes `tags` into a deduplicated, order-preserving `list[str]` and parses `timestamp` to UTC ISO-8601 (defaulting to current UTC time if missing/empty).
- Appends one compact UTF-8 JSONL line (`separators=(",", ":")`) to `episodes.jsonl` and returns the normalized record.

#### `compact_incremental(scope_id, *, base_dir=".ops/memory_rollups", daily_retain=45, weekly_retain=16, max_rollup_bytes=20480) -> dict[str, Any]`

- Validates `scope_id` and hard ceilings (all non-bool `int`): `0 <= daily_retain <= 45`, `0 <= weekly_retain <= 16`, and `1 <= max_rollup_bytes <= 20 * 1024`.
- Loads existing `rollup.json` and verifies `rollup_data.get("scope_id") == safe_scope` (raising `ValueError` on mismatch). `rollup.json["byte_offset"]` is the authoritative cursor; if `rollup.json` is missing, `byte_offset` resets to `0` and history is re-ingested even if `cursor.json` exists with a non-zero offset.
- Opens `episodes.jsonl` in binary mode:
  - **Truncation reset**: if `file_size < byte_offset`, resets `byte_offset = 0`, `new_offset = 0`, and clears the rollup state.
  - **Delta seek**: seeks to `byte_offset` and reads new bytes.
  - **Newline-terminated cursor advance**: uses `raw.rfind(b"\n")`; only complete lines through the final newline are parsed and `new_offset = byte_offset + last_nl + 1`. Partial trailing lines stay unread until completed.
- Invalid JSON/UTF-8 lines, non-dict records, and invalid timestamps are skipped safely.
- Buckets each valid record into ISO daily (`YYYY-MM-DD`) and ISO weekly (`YYYY-Www`) keys, updating `count`, `first_ts`, `last_ts`, `summary` (capped at `240` chars with `~` suffix), and deduplicated `tags`. Also appends an entry with `timestamp`, `timestamp_epoch`, `summary` (capped at `400` chars), and `tags`.
- Trims `daily` and `weekly` to the newest `daily_retain` / `weekly_retain` keys and sorts `entries` by `timestamp_epoch`.
- Runs deterministic 4-stage `_enforce_max_bytes(rollup, max_rollup_bytes)`:
  1. **Stage 1**: drop oldest entries (sorted by `timestamp_epoch`) until within budget.
  2. **Stage 2**: repeatedly halve the length of the longest remaining `summary` across `entries`, `daily`, and `weekly`.
  3. **Stage 3**: drop oldest `daily` buckets first, then oldest `weekly` buckets.
  4. **Stage 4**: strip `tags` from `entries` and `tags`/`first_ts`/`last_ts` from `daily` and `weekly`. If still over cap (extremely small byte caps), pop top-level keys in order: `entries`, `daily`, `weekly`, `scope_id`.
- Stores `rollup["byte_offset"] = new_offset` and writes both `rollup.json` and the `cursor.json` observability copy atomically via sibling temp file + `flush` + `os.fsync` + `os.replace`.
- Returns dict with keys: `scope_id`, `bytes_read`, `new_records`, `byte_offset`, `daily_count`, `weekly_count`, `rollup_bytes`.

#### `recall_budgeted(scope_id, query, *, max_chars=700, limit=5, base_dir=".ops/memory_rollups") -> list[dict[str, Any]]`

- Strictly validates `scope_id`, reads only `<base_dir>/<scope_id>__<sha256[:8]>/rollup.json`, and returns `[]` if `rollup_data.get("scope_id") != safe_scope`.
- Returns `[]` if `max_chars <= 0`, `limit <= 0`, or the rollup file/entries are missing.
- Tokenizes `query` and each entry's `f"{summary} {' '.join(tags)}"` into lowercase alphanumeric sets (`[a-z0-9]+`). Score is the intersection size; when `query_tokens` is non-empty, entries with `score <= 0` are excluded.
- Sort order: `(-score, -timestamp_epoch, len(summary))`.
- Dual budget enforcement for each trial list: `summary_chars <= max_chars` **and** `len(json.dumps(trial)) <= max_chars`.
- If the single top candidate exceeds `max_chars`, binary-searches the longest summary prefix (truncated with `~` suffix) so the single-item JSON list fits within `max_chars` (or returns `[]` if even an empty summary exceeds `max_chars`).

---

## 5. `scripts/blind_excerpt.py`

Clean-room redaction and ephemeral review queue with TTL expiration and hard excerpt deletion.

### Constants

- `SCHEMA_VERSION = "1.0"`
- `DEFAULT_TTL_SECONDS = 3600`
- `MAX_EXCERPT_CHARS = 2000`

### Redaction (`redact_excerpt`)

`redact_excerpt(text, *, max_chars=MAX_EXCERPT_CHARS) -> str` validates `max_chars >= 0`, applies redactions in order, and then slices `redacted[:max_chars]`:

1. **Secret token patterns** (`_SECRET_PATTERNS` in `scripts/blind_excerpt.py`) -> `[REDACTED_SECRET]`: covers common provider API/LLM keys, VCS personal access tokens, cloud access key IDs, chat bot tokens, and HTTP `Bearer` / `Basic` authorization headers.
2. **Key-value secrets** (`api_key`, `api-key`, `apikey`, `token`, `secret`, `password`, optionally quoted for JSON/YAML/Python dicts, followed by `:` or `=` and an optionally quoted value of 6+ non-whitespace/quote/comma/brace chars) -> preserves key and separator, replaces value with `[REDACTED_SECRET]`.
3. **Email addresses** -> `[REDACTED_EMAIL]`.
4. **Local user paths** -> `[REDACTED_PATH]`: matches Windows backslash user profiles, Windows forward-slash user profiles (checked before POSIX paths), macOS user profile paths, and Linux home directory paths (see `_PATH_PATTERNS` in `scripts/blind_excerpt.py`).

### Queue Operations & Locking

All queue transactions acquire a cross-platform exclusive lock file (`<queue_path>.lock` via `os.O_CREAT | os.O_EXCL | os.O_WRONLY`) with exponential backoff, timeout (`5.0s`), automatic stale-lock recovery (`> 30.0s`), and guaranteed cleanup in `finally`. All writes use atomic JSON persistence (`json.dumps(..., indent=2, sort_keys=True)` via temp file + `flush` + `os.fsync` + `os.replace`).

#### `create_blind_excerpt(excerpt_text, *, queue_path, review_id=None, ttl_seconds=3600, max_chars=2000, metadata=None, now=None) -> dict[str, Any]`

- Validates `ttl_seconds` is a finite non-bool `int | float` strictly `> 0` (rejecting `NaN`, `inf`, `-inf`, and `bool` with `ValueError`) and `max_chars >= 0`.
- Runs pre-purge (`_purge_entries(queue, ts)`).
- Generates `f"br_{uuid.uuid4().hex[:12]}"` when `review_id is None`; rejects empty/whitespace-only or duplicate IDs with `ValueError`.
- Redacts and truncates `excerpt_text`, then computes `excerpt_sha256` from the UTF-8 encoded redacted string.
- Recursively redacts all strings inside `metadata` across nested `dict`, `list`, and `tuple` values (deep-copying non-container scalars).
- Stores entry with fields: `review_id`, `excerpt`, `excerpt_sha256`, `created_at`, `expires_at` (`ts + ttl_seconds`), `status="pending"`, `excerpt_purged=False`, `metadata`.
- Writes atomically and returns a deep copy of the entry.

#### `finalize_review(review_id, verdict="approved", *, queue_path, notes="", now=None) -> dict[str, Any]`

- Runs pre-purge (`_, changed = _purge_entries(queue, ts)`).
- If `review_id` is missing, persists the queue if `changed` is `True` and raises `KeyError`.
- Hard-deletes `"excerpt"` (`entry.pop("excerpt", None)`) and strips `"excerpt"` from `entry["metadata"]` if present.
- Sets `status="finalized"`, `verdict`, `notes=redact_excerpt(notes, max_chars=500) if notes else ""`, `finalized_at=ts`, `excerpt_purged=True`.
- Writes atomically and returns a deep copy of the entry.

#### `purge_expired(*, queue_path, now=None) -> int`

- Returns `0` immediately if `queue_path` does not exist.
- For every `pending` entry with `expires_at <= now`: pops `"excerpt"` and strips `metadata["excerpt"]`, sets `status="expired"`, `excerpt_purged=True`, `purged_at=ts`, and increments purge count.
- Defensively strips `"excerpt"` and `metadata["excerpt"]` (setting `excerpt_purged=True` when top-level `"excerpt"` was present) on any non-pending entry.
- Writes atomically only if any entry changed; returns the count of newly expired pending entries.

---

## 6. Usage Examples

All examples use clean-room placeholders only (`<user>`, `user`, `alice@example.invalid`).

### Role Overlay

```python
from scripts.role_overlay import RoleOverlay, compose_overlay

overlay = RoleOverlay(
    role="verifier",
    instructions="Report only defects supported by direct tool evidence.",
    version="1.0",
    tags=("audit", "read-only"),
)
prompt, digest = compose_overlay("Review the staged diff.", overlay)
```

### Leave-One-Out Baseline Scorer

```python
from scripts.baseline_scorer import score_against_prior_baseline

history = [
    {"id": f"run-{i}", "value": v}
    for i, v in enumerate([10.0, 10.2, 9.9, 10.1, 10.0, 10.3], start=1)
]
sample = {"id": "run-6", "value": 10.3}
result = score_against_prior_baseline(history, sample, min_baseline_n=5, window=20)
# result.excluded_self is True; run-6 is excluded before window slicing.
```

### Incremental Memory Rollup & Budgeted Recall

```python
from pathlib import Path
from scripts.memory_rollup import append_episode, compact_incremental, recall_budgeted

base = Path(".ops/memory_rollups")
append_episode(
    "scope-alpha",
    {"summary": "Fixed retry backoff bug", "tags": ["retries", "bugfix"]},
    base_dir=base,
)
stats = compact_incremental("scope-alpha", base_dir=base)
hits = recall_budgeted("scope-alpha", "retry backoff", max_chars=700, limit=5, base_dir=base)
```

### Blind Excerpt Redaction & Review Queue

```python
from pathlib import Path
from scripts.blind_excerpt import create_blind_excerpt, finalize_review, purge_expired

queue = Path(".ops/blind_review_queue.json")
entry = create_blind_excerpt(
    "Owner alice@example.invalid ran /home/<user>/app/check.py",
    queue_path=queue,
    ttl_seconds=3600,
    metadata={"ticket": "example-1"},
)
# Stored excerpt has email and local user path replaced with redaction placeholders.
final = finalize_review(entry["review_id"], verdict="approved", queue_path=queue, notes="Clean check.")
# "excerpt" is hard-deleted; final["excerpt_purged"] is True.
expired_count = purge_expired(queue_path=queue)
```
