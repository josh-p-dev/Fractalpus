# WAVE2-DELETE-SHIM: redirect to scripts.graveyard_graph
import pathlib
import sys

_ROOT = str(pathlib.Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from scripts.graveyard_graph import (  # noqa: E402,F401
    DEFAULT_GH_LIMIT, DEFAULT_GH_TIMEOUT_S, DEFAULT_GRAVEYARD_RELPATH,
    DEFAULT_MAX_MATCHES, GhRunner, build_consult_parser as build_parser,
    consult_main as main, consult_prior_art, normalize_keywords,
    search_graveyard, search_github,
)

if __name__ == "__main__":
    raise SystemExit(main())
