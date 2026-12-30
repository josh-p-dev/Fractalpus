"""Model slug constants resolved from the bundled `config_loader` script (stdlib only)."""

from __future__ import annotations

from fractalpus._paths import load_plugin_script

_config_loader = load_plugin_script("config_loader")

MODEL_SLUG_JEV_1_16_0: str = str(_config_loader.MODEL_SLUG_JEV_1_16_0)
MODEL_SLUG_GEMINI_4_NEON_HIGH: str = str(_config_loader.MODEL_SLUG_GEMINI_4_NEON_HIGH)

__all__ = [
    "MODEL_SLUG_GEMINI_4_NEON_HIGH",
    "MODEL_SLUG_JEV_1_16_0",
]
