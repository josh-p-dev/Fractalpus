"""Module entry point for the repository's scripts/anti_theater_guard.py."""

from ._paths import load_plugin_script

if __name__ == "__main__":
    raise SystemExit(load_plugin_script("anti_theater_guard").main())
