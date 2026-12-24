# WAVE2-DELETE-SHIM: redirect to scripts.graveyard_graph
import pathlib
import sys

_ROOT = str(pathlib.Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from scripts.graveyard_graph import (  # noqa: E402,F401
    DEFAULT_MAX_CHARS, DEFAULT_MAX_ITEMS, GRAVEYARD_JSONL_RELPATH,
    build_recall_parser as build_parser, classify_graveyard_entry,
    discover_graveyard_paths, load_astra_scars, load_graveyard_entries,
    query_graveyard_recall, recall_main as main, render_graveyard_recall,
    seed_graveyard_entry,
)

if __name__ == "__main__":
    raise SystemExit(main())
