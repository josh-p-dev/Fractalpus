"""RSI-6C (#9695) receipt: verify dead bench_fast_spawn_50.py is exorcised."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TARGET_STEM = "bench_fast_" + "spawn_50"
SCAN_DIRS = ("fractalpus", "hooks", "tests", ".github", "scripts", "pcp", "skills")
SKIP_PARTS = frozenset({"__pycache__", ".git", ".pytest_cache", ".ruff_cache"})
TEXT_SUFFIXES = frozenset(
    {".py", ".md", ".yml", ".yaml", ".toml", ".json", ".txt", ".sh", ".ps1", ".blood"}
)


def test_dead_script_removed() -> None:
    target = REPO_ROOT / "scripts" / f"{TARGET_STEM}.py"
    assert not target.exists(), f"Expected dead script to be deleted: {target}"


def test_zero_dangling_references() -> None:
    self_path = Path(__file__).resolve()
    hits: list[str] = []
    for rel_dir in SCAN_DIRS:
        base = REPO_ROOT / rel_dir
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file() or path.resolve() == self_path:
                continue
            if any(part in SKIP_PARTS for part in path.parts):
                continue
            if path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if TARGET_STEM in text:
                hits.append(str(path.relative_to(REPO_ROOT)))
    assert not hits, f"Found dangling references to {TARGET_STEM}: {hits}"
