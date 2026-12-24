# WAVE2-DELETE-SHIM: redirect to scripts.graveyard_graph
import importlib.util, pathlib, sys
_MOD_NAME = "scripts.graveyard_graph"
_mod = sys.modules.get(_MOD_NAME)
if _mod is None:
    _spec = importlib.util.spec_from_file_location(_MOD_NAME, pathlib.Path(__file__).resolve().parent / "graveyard_graph.py")
    assert _spec is not None and _spec.loader is not None
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules[_MOD_NAME] = _mod
    _spec.loader.exec_module(_mod)
DEFAULT_MAX_CHARS, DEFAULT_MAX_ITEMS, GRAVEYARD_JSONL_RELPATH = _mod.DEFAULT_MAX_CHARS, _mod.DEFAULT_MAX_ITEMS, _mod.GRAVEYARD_JSONL_RELPATH
build_parser, classify_graveyard_entry, discover_graveyard_paths = _mod.build_recall_parser, _mod.classify_graveyard_entry, _mod.discover_graveyard_paths
load_astra_scars, load_graveyard_entries, query_graveyard_recall = _mod.load_astra_scars, _mod.load_graveyard_entries, _mod.query_graveyard_recall
main, render_graveyard_recall, seed_graveyard_entry = _mod.recall_main, _mod.render_graveyard_recall, _mod.seed_graveyard_entry
if __name__ == "__main__":
    raise SystemExit(main())
