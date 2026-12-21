# Fractalpus v2 Public API, Schema v2.0 Migration, and Cold Onboarding

This document describes the Fractalpus v2 programmatic Python API (`fractalpus/public_api.py`), the `v1.0` -> `v2.0` expand-contract schema migration, and cold repository onboarding.

---

## 1. API Versioning & Stability Tiers

The public API surface is defined in `fractalpus/public_api.py` and re-exported from `fractalpus/__init__.py`.

- **`API_VERSION`**: `"2.0"` (`str`)
- **`PUBLIC_API_SYMBOLS`**: `dict[str, dict[str, str]]` mapping each exported symbol name to its metadata (`stability`, `since`, `kind`). `__all__` is derived directly from `list(PUBLIC_API_SYMBOLS.keys())`.

### Stability Tiers

Fractalpus uses three stability tiers for public API symbols:

| Tier | Meaning |
| :--- | :--- |
| `stable` | Backwards-compatible within the `2.x` major version; breaking changes require a major version bump. |
| `beta` | Functional and available for early adoption; signature or behavior may evolve in minor `2.x` releases. |
| `deprecated` | Scheduled for removal in a future major release; avoid in new integrations. |

### Exported Symbols (`API_VERSION = "2.0"`)

| Symbol | Kind | Stability | Since |
| :--- | :--- | :--- | :--- |
| `API_VERSION` | `constant` | `stable` | `2.0` |
| `PUBLIC_API_SYMBOLS` | `constant` | `stable` | `2.0` |
| `OrgHealthSnapshot` | `dataclass` | `stable` | `2.0` |
| `MigrationReport` | `dataclass` | `stable` | `2.0` |
| `OnboardingReport` | `dataclass` | `stable` | `2.0` |
| `FractalpusOrg` | `class` | `stable` | `2.0` |
| `quick_onboard` | `function` | `stable` | `2.0` |
| `migrate_repo_schema` | `function` | `stable` | `2.0` |

---

## 2. Core Data Models & Classes

All report dataclasses implement `.to_dict() -> dict[str, Any]` via `dataclasses.asdict`.

### `OrgHealthSnapshot`

Returned by `FractalpusOrg.doctor()`.

- `repo_root: str`
- `ok: bool` — `True` when all 9 structural and schema checks pass
- `schema_version: str` — detected schema version (`"1.0"`, `"2.0"`, or `"unknown"`)
- `checks: dict[str, bool]` — individual check results (`repo_root_exists`, `ops_dir_exists`, `fractalpus_json_exists`, `fractalpus_json_valid`, `schema_supported`, `mission_json_exists`, `mission_json_valid`, `current_md_exists`, `agents_md_exists`)
- `warnings: list[str]`
- `details: dict[str, Any]` — includes `checks_passed`, `checks_total`, and `mission_status` (when `.ops/MISSION.json` is valid)

### `MigrationReport`

Returned by `FractalpusOrg.migrate(...)` and `migrate_repo_schema(...)`.

- `repo_root: str`
- `ok: bool`
- `dry_run: bool`
- `changed: bool`
- `from_schema: str`
- `to_schema: str`
- `backup_path: str | None = None`
- `rolled_back: bool = False`
- `warnings: list[str]`

### `OnboardingReport`

Returned by `FractalpusOrg.onboard(...)` and `quick_onboard(...)`.

- `repo_root: str`
- `ok: bool`
- `elapsed_ms: float`
- `airgap: bool`
- `schema_version: str`
- `created_files: list[str]`
- `doctor_ok: bool = False`
- `warnings: list[str]`

### `FractalpusOrg`

High-level programmatic interface for a Fractalpus-managed repository:

```python
from fractalpus.public_api import FractalpusOrg

org = FractalpusOrg("/path/to/repo")

# Read .ops/fractalpus.json, .ops/MISSION.json, .ops/CURRENT.md, AGENTS.md
status = org.status()

# Run structural and schema validation
health = org.doctor()
if not health.ok:
    print("Warnings:", health.warnings)

# Export API manifest
manifest = org.export_api_manifest()
```

Methods:
- `status() -> dict[str, Any]` — inspects `.ops/` and `AGENTS.md`, returning `repo_root`, `initialized`, `schema_version`, `files_present`, `mission_status`, and `warnings`.
- `doctor() -> OrgHealthSnapshot` — validates repository structure and `.ops/fractalpus.json` (`1.0` or `2.0`).
- `migrate(*, target_schema: str = "2.0", dry_run: bool = True, rollback: bool = False) -> MigrationReport` — lazily delegates to `scripts/migrations.py` (`migrate_to_v2` / `rollback_migration`).
- `onboard(*, airgap: bool = False, target_schema: str = "2.0", dry_run: bool = False) -> OnboardingReport` — lazily delegates to `scripts/quick_onboard.py` (`quick_onboard_repo`).
- `export_api_manifest() -> dict[str, Any]` — returns `{"api_version": API_VERSION, "symbols": PUBLIC_API_SYMBOLS, "repo_root": str(self.repo_root)}`.

---

## 3. Schema `v1.0` -> `v2.0` Expand-Contract Migration

Schema migration is invoked programmatically via `migrate_repo_schema(...)` or `FractalpusOrg.migrate(...)` (defaulting to `dry_run=True` for safety).

### Expand-Contract Lifecycle

1. **Expand (`v1.0` -> `v2.0`)**:
   - Existing `v1.0` fields in `.ops/fractalpus.json` are preserved.
   - `schema_version` is updated to `"2.0"`.
   - New `v2.0` configuration sections are added:
     - `v2_api`
     - `release_train`
     - `contributor_economy`
2. **Atomic Backup**:
   - Before writing the migrated `.ops/fractalpus.json`, an atomic backup is created at `.ops/fractalpus.json.v1.bak`, and its path is recorded in `MigrationReport.backup_path`.
3. **Byte-for-Byte Rollback**:
   - Passing `rollback=True` restores `.ops/fractalpus.json` byte-for-byte from `.ops/fractalpus.json.v1.bak` and sets `MigrationReport.rolled_back = True`.

### Usage Example

```python
from fractalpus.public_api import migrate_repo_schema

# 1. Preview migration (dry_run=True is the default)
preview = migrate_repo_schema("/path/to/repo")
print(preview.to_dict())

# 2. Apply migration
applied = migrate_repo_schema("/path/to/repo", dry_run=False)
assert applied.ok and applied.to_schema == "2.0"
print("Backup:", applied.backup_path)

# 3. Roll back byte-for-byte from .ops/fractalpus.json.v1.bak if needed
reverted = migrate_repo_schema("/path/to/repo", dry_run=False, rollback=True)
assert reverted.ok and reverted.rolled_back
```

---

## 4. Cold Onboarding (`scripts/quick_onboard.py` & `quick_onboard`)

Cold onboarding initializes a repository with Fractalpus `v2.0` defaults via `scripts/quick_onboard.py` or `quick_onboard(...)`.

- **Hydrogen `eco` defaults**: Configures lightweight, cost-efficient Hydrogen `eco` model tier defaults for rapid cold-start operation.
- **Airgap mode (`--airgap` / `airgap=True`)**: Skips network-dependent steps so onboarding succeeds in offline or restricted environments.

### CLI Usage (`scripts/quick_onboard.py`)

```bash
python scripts/quick_onboard.py /path/to/repo --airgap
```

### Python Usage (`quick_onboard`)

```python
from fractalpus.public_api import quick_onboard

report = quick_onboard(
    "/path/to/repo",
    airgap=True,
    target_schema="2.0",
    dry_run=False,
)
print(report.ok, report.elapsed_ms, report.created_files, report.doctor_ok)
```
