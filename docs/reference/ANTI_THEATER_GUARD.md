# Anti-Theater Guard (`scripts/anti_theater_guard.py`)

A pure-stdlib, `PYTHONPATH=""`-safe AST static scanner that checks `scripts/` and `benchmarks/` (skipping test files) for three defect classes discovered during `#368`, `#1227`, `#1419`, and `#1421`.

## Rules

1. **`sys_modules_clobber`** (`#1227`, `#1421`)
   - Flags `spec_from_file_location(...)` paired with `sys.modules[...] = ...` in the same function or module scope without first checking `sys.modules.get(...)` or `... in sys.modules`.
   - Clobbering an already-loaded module breaks identity checks and causes race conditions during dynamic imports.

2. **`hardcoded_ablation_stub`** (`#368`, `#1419`)
   - Flags functions whose name contains `ablat` (case-insensitive) that return a literal dict containing `"passed": False` and `"score": 0` (or `0.0`) without executing a subprocess or callable call in the function body.

3. **`hardcoded_zero_safety_metric`** (`#368`)
   - Flags dict literals hardcoding `"focus_theft_events": 0` or `"token_savings_pct": 100` (or `100.0`) in non-test production scripts.

## CLI Usage

```bash
python scripts/anti_theater_guard.py [--repo-root .] [--format json|text] [--strict]
```

- Exits `0` when clean or when `--strict` is not set.
- Exits `1` when findings are detected and `--strict` is set.

## CI Integration

`scripts/anti_theater_guard.py --repo-root . --format text --strict` (with `PYTHONPATH=""`) runs in the `Fast gate` job of `.github/workflows/ci.yml` on every pull request and push to `main`.
