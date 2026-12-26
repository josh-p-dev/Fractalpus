"""Run the repository's anti-theater scanner via ``python -m``."""

from ._paths import load_plugin_script


if __name__ == "__main__":
    raise SystemExit(load_plugin_script("anti_theater_guard").main())
