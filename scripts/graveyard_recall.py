# WAVE2-DELETE-SHIM: redirect to scripts.graveyard_graph
import importlib.util
import pathlib
import sys

_TARGET = pathlib.Path(__file__).resolve().parent / "graveyard_graph.py"
_MOD_NAME = "scripts.graveyard_graph"
_mod = sys.modules.get(_MOD_NAME)
if _mod is None:
    _spec = importlib.util.spec_from_file_location(_MOD_NAME, _TARGET)
    assert _spec is not None and _spec.loader is not None
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules[_MOD_NAME] = _mod
    _spec.loader.exec_module(_mod)

DEFAULT_MAX_CHARS = _mod.DEFAULT_MAX_CHARS
DEFAULT_MAX_ITEMS = _mod.DEFAULT_MAX_ITEMS
GRAVEYARD_JSONL_RELPATH = _mod.GRAVEYARD_JSONL_RELPATH
build_parser = _mod.build_recall_parser
classify_graveyard_entry = _mod.classify_graveyard_entry
discover_graveyard_paths = _mod.discover_graveyard_paths
load_astra_scars = _mod.load_astra_scars
load_graveyard_entries = _mod.load_graveyard_entries
query_graveyard_recall = _mod.query_graveyard_recall
main = _mod.recall_main
render_graveyard_recall = _mod.render_graveyard_recall
seed_graveyard_entry = _mod.seed_graveyard_entry

if __name__ == "__main__":
    raise SystemExit(main())
