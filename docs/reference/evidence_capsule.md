# Evidence Capsule Extractor

`scripts/evidence_capsule.py` is a pure-stdlib utility for compressing raw research snippets into deterministic, citation-preserving evidence capsules for `plan.md`.

## Python API

- `EvidenceCapsule`: frozen dataclass with `claim`, `source`, `citation`, `summary`, `counter_examples`, and `tags`, plus `to_dict()`.
- `build_capsule(snippet, *, source, citation="", max_chars=280, counter_examples=None, claim="", tags=None) -> dict`:
  normalizes whitespace, splits sentences, detects inline caveat/counter-example markers (`however`, `caveat`, `except`, `limitation`, `warning`, `note:`, `but `, `although`), merges explicit `counter_examples` (deduplicated, order-preserving), derives a claim if omitted, and truncates `summary` deterministically to `max_chars`.
- `format_capsule_markdown(capsule) -> str`: renders one capsule as a compact Markdown block.
- `format_capsules_markdown(capsules) -> str`: renders a numbered Markdown section (or an empty-state note when no capsules are given).

## CLI Usage

```bash
# From a file as Markdown (default)
python scripts/evidence_capsule.py --input snippet.txt --source docs/arch.md --citation L10-L24

# From stdin as JSON
cat snippet.txt | python scripts/evidence_capsule.py --source scout-report --format json --max-chars 200
```
