"""Package CLI entrypoint for ``python -m fractalpus.board_cells``."""
from __future__ import annotations

from collections.abc import Sequence

from fractalpus import gh_board


def main(argv: Sequence[str] | None = None) -> int:
    """Delegate ``python -m fractalpus.board_cells`` to ``fractalpus.gh_board.main``."""
    return int(gh_board.main(list(argv) if argv is not None else None))


if __name__ == "__main__":
    raise SystemExit(main())
