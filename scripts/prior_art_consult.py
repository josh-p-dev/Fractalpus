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

DEFAULT_GH_LIMIT = _mod.DEFAULT_GH_LIMIT
DEFAULT_GH_TIMEOUT_S = _mod.DEFAULT_GH_TIMEOUT_S
DEFAULT_GRAVEYARD_RELPATH = _mod.DEFAULT_GRAVEYARD_RELPATH
DEFAULT_MAX_MATCHES = _mod.DEFAULT_MAX_MATCHES
GhRunner = _mod.GhRunner
build_parser = _mod.build_consult_parser
main = _mod.consult_main
consult_prior_art = _mod.consult_prior_art
normalize_keywords = _mod.normalize_keywords
search_graveyard = _mod.search_graveyard
search_github = _mod.search_github

if __name__ == "__main__":
    raise SystemExit(main())
