"""CLI entry point for Fractalpus (`fractalpus = fractalpus.cli:main`)."""
from __future__ import annotations

from typing import Any

from ._paths import load_plugin_script

_cli_mod = load_plugin_script("fractalpus_cli")

build_parser = _cli_mod.build_parser
find_plugin_root = _cli_mod.find_plugin_root
get_plugin_version = _cli_mod.get_plugin_version


def main(argv: list[str] | None = None) -> int:
    return int(_cli_mod.main(argv))


def __getattr__(name: str) -> Any:
    return getattr(_cli_mod, name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(dir(_cli_mod)))


if __name__ == "__main__":
    raise SystemExit(main())
