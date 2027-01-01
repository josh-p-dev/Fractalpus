"""OURO05 Ghost Studio UI Arena (``ghost_studio_ui``).

Materializes 6 interactive HTML + CSS + JS studio UI repair challenges, runs
automatic GUI-to-``$0``-Cerebellum trajectory demotion via
:func:`fractalpus.smartscripts.cerebellum_compiler.demote_gui_trajectory`,
packages the compiled deterministic repair portals into a signed
``GeniusCapsuleV1``, and scores all 5 benchmark arms using real deterministic QA
(:func:`fractalpus.multimodal_qa.inspect_html_text` plus CSS/JS consistency and
accessibility checks).

Pure Python 3.10+ stdlib + internal ``fractalpus`` imports (``python -I`` safe).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fractalpus.multimodal_qa import inspect_html_text
from fractalpus.smartscripts.cerebellum_compiler import demote_gui_trajectory
from fractalpus.smartscripts.dag import compile_dag
from fractalpus.smartscripts.trajectory_cerebellum import (
    ActionTrajectory,
    DesktopAnchor,
    TrajectoryStep,
)

if TYPE_CHECKING:
    from fractalpus.tablets_federated.genius_capsule import GeniusCapsuleV1
    from fractalpus.tablets_federated.signing import TabletKeyring, TabletTrustPolicy

ARENA_ID = "ghost_studio_ui"
ARM_IDS: tuple[str, ...] = (
    "A_cold_single_shot",
    "B_fractalpus_full",
    "C_static_prompt",
    "D_genius_capsule_transplant",
    "E_wiped_baseline",
)
DEFAULT_KEY_ID = "ouro05-ghost"
_VALID_PROVENANCES: frozenset[str] = frozenset(
    {"synthetic_test", "dry_run", "live_execution"}
)
_FIXED_PX_WIDTH_RE = re.compile(
    r"(?i)(?:^|[;\s])(min-width|width)\s*:\s*(\d+(?:\.\d+)?)\s*px"
)
_OVERFLOW_VISIBLE_RE = re.compile(r"(?i)\boverflow(?:-[xy])?\s*:\s*visible\b")
_ARIA_LABEL_RE = re.compile(r"""(?i)\baria-label\s*=\s*["'][^"']+["']""")
_DOM_SELECTOR_RE = re.compile(
    r"\bdocument\.(?:querySelector|querySelectorAll|getElementById)\s*\("
)
_EVENT_LISTENER_RE = re.compile(r"\baddEventListener\s*\(")
_HANDLER_FN_RE = re.compile(r"(?:\bfunction(?:\s+[A-Za-z_]\w*)?\s*\(|=>)")
_JS_REGEX_PRECEDING_KEYWORDS: frozenset[str] = frozenset(
    {
        "return",
        "throw",
        "case",
        "in",
        "of",
        "typeof",
        "void",
        "delete",
        "new",
        "else",
        "await",
        "yield",
    }
)
_JS_REGEX_PRECEDING_CHARS: frozenset[str] = frozenset("=(,[{:;!?&|~^+-*%<>")
_DOM_MUTATION_RE = re.compile(
    r"(?:"
    r"\.(?:textContent|innerHTML|value|hidden)\s*=(?!=)"
    r"|\.(?:dataset|style)\.[A-Za-z_$][\w$]*\s*=(?!=)"
    r"|\.classList\.(?:add|remove|toggle)\s*\("
    r"|\.setAttribute\s*\("
    r")"
)
_PASSING_PORTAL_STATUSES: frozenset[str] = frozenset({"ok", "verified_noop"})
_STYLE_LINK_RE = re.compile(r"""(?i)<link\b[^>]*href\s*=\s*["']styles\.css["']""")
_SCRIPT_LINK_RE = re.compile(r"""(?i)<script\b[^>]*src\s*=\s*["']app\.js["']""")
_LOW_CONTRAST_HEX_RE = re.compile(r"(?i)color\s*:\s*#(?:999999|aaaaaa|bbbbbb|cccccc|9ca3af)\b")

_GUI_COST_NAIVE_USD: dict[str, float] = {
    "ghost_01_timeline_toolbar": 0.018,
    "ghost_02_asset_inspector": 0.020,
    "ghost_03_gallery_modal": 0.022,
    "ghost_04_filter_panel": 0.019,
    "ghost_05_command_palette": 0.025,
    "ghost_06_render_dashboard": 0.024,
}
_GUI_COST_STATIC_PROMPT_USD: dict[str, float] = {
    "ghost_01_timeline_toolbar": 0.013,
    "ghost_02_asset_inspector": 0.014,
    "ghost_03_gallery_modal": 0.016,
    "ghost_04_filter_panel": 0.013,
    "ghost_05_command_palette": 0.017,
    "ghost_06_render_dashboard": 0.016,
}

_CANON_LAW_1_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bpy_shortcut", re.compile(r"(?i)\bbpy\b")),
    ("blender_background", re.compile(r"(?i)\bblender\b[^\n]*--background\b")),
    ("fluidsynth_cli", re.compile(r"(?i)\bfluidsynth\b")),
    ("reaper_renderproject", re.compile(r"(?i)\breaper\b[^\n]*-renderproject\b")),
    ("cdp_runtime_evaluate", re.compile(r"(?i)\bRuntime\.evaluate\b")),
    ("cdp_evaluate_shortcut", re.compile(r"(?i)\bcdp_evaluate\b")),
    ("wm_settext", re.compile(r"(?i)\bWM_SETTEXT\b")),
)
_ARTIFACT_PATH_KEYS: frozenset[str] = frozenset(
    {"screenshot_path", "visual_artifacts", "pixel_artifacts", "ledger_path"}
)
_GENUINE_OS_INPUT_ACTIONS: frozenset[str] = frozenset(
    {
        "mouse",
        "mouse_move",
        "move",
        "click",
        "left_click",
        "right_click",
        "double_click",
        "drag",
        "scroll",
        "wheel",
        "key",
        "key_down",
        "key_up",
        "key_press",
        "keyboard",
        "type",
        "hotkey",
        "press",
    }
)

__all__ = [
    "ARENA_ID",
    "ARM_IDS",
    "DEFAULT_KEY_ID",
    "build_ghost_studio_capsule",
    "run_arena",
    "score_ghost_studio_run",
    "validate_canon_law_1_receipt",
]


@dataclass(frozen=True)
class _ChallengeSpec:
    task_id: str
    title: str
    summary: str
    control_id: str
    input_id: str
    input_label: str
    img_alt: str
    preview_url: str
    mutant_old: str
    mutant_new: str
    initial_html: str
    initial_css: str
    initial_js: str
    naive_html: str
    naive_css: str
    naive_js: str
    static_prompt_html: str
    static_prompt_css: str
    static_prompt_js: str
    repaired_html: str
    repaired_css: str
    repaired_js: str


def _make_challenges() -> tuple[_ChallengeSpec, ...]:
    """Construct the 6 interactive Web/UI studio repair challenges."""
    return (
        _ChallengeSpec(
            task_id="ghost_01_timeline_toolbar",
            title="Timeline Toolbar Studio",
            summary="Timeline scrub controls and frame playback toolbar.",
            control_id="play-toggle",
            input_id="scrub-range",
            input_label="Timeline frame scrubber",
            img_alt="Timeline playhead indicator icon",
            preview_url="https://studio.local/timeline-toolbar",
            mutant_old='name="viewport"',
            mutant_new='name="legacy"',
            initial_html=(
                '<!DOCTYPE html><html><head><title>Timeline</title>'
                '<style>.tb-btn{color:#aaaaaa;background-color:#ffffff;}</style>'
                '</head><body><img src="playhead.png">'
                '<button id="play-toggle" class="tb-btn">Play</button>'
                '<input id="scrub-range" type="range" min="0" max="100">'
                '</body></html>\n'
            ),
            initial_css=".tb-btn { color: #aaaaaa; background-color: #ffffff; }\n",
            initial_js="var ready = true;\n",
            naive_html=(
                '<!DOCTYPE html><html><head><title>Timeline</title>'
                '<style>.tb-btn{color:#999999;background-color:#ffffff;}</style>'
                '</head><body><h1>Timeline Toolbar</h1><img src="playhead.png">'
                '<button id="play-toggle" class="tb-btn">Play</button>'
                '<input id="scrub-range" type="range" min="0" max="100">'
                '</body></html>\n'
            ),
            naive_css=".tb-btn { color: #999999; background-color: #ffffff; }\n",
            naive_js="var ready = true;\n",
            static_prompt_html=(
                '<!DOCTYPE html><html lang="en"><head>'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Timeline Toolbar Studio</title>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>.tb-btn{color:#aaaaaa;background-color:#ffffff;}</style>'
                '</head><body><h1>Timeline Toolbar</h1>'
                '<button id="play-toggle" class="tb-btn" aria-label="Toggle playback">Play</button>'
                '<input id="scrub-range" type="range" min="0" max="100">'
                '<script src="app.js"></script></body></html>\n'
            ),
            static_prompt_css=".tb-btn { color: #aaaaaa; background-color: #ffffff; }\n",
            static_prompt_js=(
                "document.addEventListener('DOMContentLoaded', () => {\n"
                "  const btn = document.getElementById('play-toggle');\n"
                "  if (btn) { btn.dataset.state = 'ready'; }\n"
                "});\n"
            ),
            repaired_html=(
                '<!DOCTYPE html><html lang="en"><head>'
                '<meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Timeline Toolbar Studio</title>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>body{color:#111827;background-color:#ffffff;margin:0;}'
                '.tb-btn{color:#ffffff;background-color:#1e3a8a;padding:8px 14px;}</style>'
                '</head><body><main><h1>Timeline Toolbar Studio</h1>'
                '<button id="play-toggle" class="tb-btn" aria-label="Toggle playback">Play</button>'
                '<label for="scrub-range">Timeline frame scrubber</label>'
                '<input id="scrub-range" type="range" min="0" max="100" value="0">'
                '<output id="scrub-readout">Frame 0</output></main>'
                '<script src="app.js"></script></body></html>\n'
            ),
            repaired_css=(
                "body { color: #111827; background-color: #ffffff; margin: 0; }\n"
                "main { max-width: 100%; overflow-x: auto; padding: 12px; }\n"
                ".tb-btn { color: #ffffff; background-color: #1e3a8a; padding: 8px 14px; }\n"
            ),
            repaired_js=(
                "function initTimeline() {\n"
                "  const btn = document.getElementById('play-toggle');\n"
                "  const scrub = document.getElementById('scrub-range');\n"
                "  const out = document.getElementById('scrub-readout');\n"
                "  if (btn) { btn.addEventListener('click', () => { btn.dataset.playing = btn.dataset.playing === '1' ? '0' : '1'; }); }\n"
                "  if (scrub && out) { scrub.addEventListener('input', () => { out.textContent = 'Frame ' + scrub.value; }); }\n"
                "}\n"
                "document.addEventListener('DOMContentLoaded', initTimeline);\n"
            ),
        ),
        _ChallengeSpec(
            task_id="ghost_02_asset_inspector",
            title="Asset Inspector Panel",
            summary="Metadata and transform inspector for studio assets.",
            control_id="apply-asset",
            input_id="asset-name",
            input_label="Asset display name",
            img_alt="Selected asset thumbnail preview",
            preview_url="https://studio.local/asset-inspector",
            mutant_old='lang="en"',
            mutant_new="",
            initial_html=(
                '<!DOCTYPE html><html><head>'
                '<style>.lbl{color:#bbbbbb;background-color:#ffffff;}</style>'
                '</head><body><section class="lbl">Asset Inspector</section>'
                '<input id="asset-name" type="text">'
                '<button id="apply-asset">Apply</button></body></html>\n'
            ),
            initial_css=".lbl { color: #bbbbbb; background-color: #ffffff; }\n",
            initial_js="/* unwired inspector */\n",
            naive_html=(
                '<!DOCTYPE html><html><head>'
                '<title>Inspector</title>'
                '<style>.lbl{color:#bbbbbb;background-color:#ffffff;}</style>'
                '</head><body><section class="lbl">Asset Inspector</section>'
                '<input id="asset-name" type="text">'
                '<button id="apply-asset">Apply</button></body></html>\n'
            ),
            naive_css=".lbl { color: #bbbbbb; background-color: #ffffff; }\n",
            naive_js="/* unwired inspector */\n",
            static_prompt_html=(
                '<!DOCTYPE html><html lang="en"><head>'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Asset Inspector Panel</title>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>.lbl{color:#bbbbbb;background-color:#ffffff;}</style>'
                '</head><body><section class="lbl">Asset Inspector</section>'
                '<input id="asset-name" type="text">'
                '<button id="apply-asset" aria-label="Apply asset changes">Apply</button>'
                '<script src="app.js"></script></body></html>\n'
            ),
            static_prompt_css=".lbl { color: #bbbbbb; background-color: #ffffff; }\n",
            static_prompt_js="function noop() { return true; }\n",
            repaired_html=(
                '<!DOCTYPE html><html lang="en"><head>'
                '<meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Asset Inspector Panel</title>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>body{color:#111827;background-color:#ffffff;}'
                '.lbl{color:#1f2937;background-color:#f3f4f6;padding:8px;}</style>'
                '</head><body><main><h1 class="lbl">Asset Inspector Panel</h1>'
                '<label for="asset-name">Asset display name</label>'
                '<input id="asset-name" type="text" value="scene-01">'
                '<button id="apply-asset" aria-label="Apply asset changes">Apply</button>'
                '<p id="asset-status">Ready</p></main>'
                '<script src="app.js"></script></body></html>\n'
            ),
            repaired_css=(
                "body { color: #111827; background-color: #ffffff; }\n"
                ".lbl { color: #1f2937; background-color: #f3f4f6; padding: 8px; }\n"
                "main { max-width: 100%; padding: 12px; }\n"
            ),
            repaired_js=(
                "function wireInspector() {\n"
                "  const btn = document.getElementById('apply-asset');\n"
                "  const input = document.getElementById('asset-name');\n"
                "  const status = document.getElementById('asset-status');\n"
                "  if (btn && input && status) {\n"
                "    btn.addEventListener('click', () => { status.textContent = 'Applied ' + input.value; });\n"
                "  }\n"
                "}\n"
                "document.addEventListener('DOMContentLoaded', wireInspector);\n"
            ),
        ),
        _ChallengeSpec(
            task_id="ghost_03_gallery_modal",
            title="Gallery Modal Preview",
            summary="Lightbox gallery dialog with responsive preview frame.",
            control_id="close-modal",
            input_id="caption-input",
            input_label="Gallery item caption",
            img_alt="Studio gallery frame preview",
            preview_url="https://studio.local/gallery-modal",
            mutant_old='alt="Studio gallery frame preview"',
            mutant_new="",
            initial_html=(
                '<!DOCTYPE html><html><head>'
                '<title>Gallery Modal</title>'
                '<style>.modal-stage{width:2400px;overflow:visible;color:#aaaaaa;background-color:#ffffff;}</style>'
                '</head><body><div class="modal-stage">'
                '<img src="frame.png">'
                '<button id="close-modal">Close</button></div></body></html>\n'
            ),
            initial_css=".modal-stage { width: 2400px; overflow: visible; color: #aaaaaa; background-color: #ffffff; }\n",
            initial_js="const modalOpen = false;\n",
            naive_html=(
                '<!DOCTYPE html><html><head>'
                '<title>Gallery Modal</title>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>.modal-stage{width:2400px;overflow:visible;color:#aaaaaa;background-color:#ffffff;}</style>'
                '</head><body><div class="modal-stage">'
                '<img src="frame.png">'
                '<button id="close-modal">Close</button></div></body></html>\n'
            ),
            naive_css=".modal-stage { width: 2400px; overflow: visible; color: #aaaaaa; background-color: #ffffff; }\n",
            naive_js="const modalOpen = false;\n",
            static_prompt_html=(
                '<!DOCTYPE html><html lang="en"><head>'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Gallery Modal Preview</title>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>.modal-stage{width:2200px;overflow:visible;color:#111827;background-color:#ffffff;}</style>'
                '</head><body><div class="modal-stage">'
                '<img src="frame.png">'
                '<button id="close-modal" aria-label="Close gallery modal">Close</button>'
                '</div><script src="app.js"></script></body></html>\n'
            ),
            static_prompt_css=".modal-stage { width: 2200px; overflow: visible; color: #111827; background-color: #ffffff; }\n",
            static_prompt_js="function toggleModal() { return false; }\n",
            repaired_html=(
                '<!DOCTYPE html><html lang="en"><head>'
                '<meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Gallery Modal Preview</title>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>body{color:#111827;background-color:#ffffff;margin:0;}'
                '.modal-stage{max-width:100%;overflow:hidden;color:#111827;background-color:#f8fafc;padding:12px;}</style>'
                '</head><body><main class="modal-stage"><h1>Gallery Modal Preview</h1>'
                '<img src="frame.png" alt="Studio gallery frame preview">'
                '<label for="caption-input">Gallery item caption</label>'
                '<input id="caption-input" type="text" value="Key frame">'
                '<button id="close-modal" aria-label="Close gallery modal">Close</button></main>'
                '<script src="app.js"></script></body></html>\n'
            ),
            repaired_css=(
                "body { color: #111827; background-color: #ffffff; margin: 0; }\n"
                ".modal-stage { max-width: 100%; overflow: hidden; color: #111827; background-color: #f8fafc; padding: 12px; }\n"
            ),
            repaired_js=(
                "function wireGalleryModal() {\n"
                "  const closeBtn = document.getElementById('close-modal');\n"
                "  const stage = document.querySelector('.modal-stage');\n"
                "  if (closeBtn && stage) {\n"
                "    closeBtn.addEventListener('click', () => { stage.hidden = true; });\n"
                "  }\n"
                "}\n"
                "document.addEventListener('DOMContentLoaded', wireGalleryModal);\n"
            ),
        ),
        _ChallengeSpec(
            task_id="ghost_04_filter_panel",
            title="Filter Panel Controls",
            summary="Search and facet filtering controls for studio clips.",
            control_id="reset-filters",
            input_id="filter-query",
            input_label="Search studio clips",
            img_alt="Filter status indicator graphic",
            preview_url="https://studio.local/filter-panel",
            mutant_old='for="filter-query"',
            mutant_new="",
            initial_html=(
                '<!DOCTYPE html><html><head><title>Filters</title>'
                '<style>.muted{color:#cccccc;background-color:#ffffff;}</style>'
                '</head><body><p class="muted">Filter Panel</p>'
                '<input id="filter-query" type="search">'
                '<input id="filter-tag" type="text">'
                '<button id="reset-filters">Reset</button></body></html>\n'
            ),
            initial_css=".muted { color: #cccccc; background-color: #ffffff; }\n",
            initial_js="const filters = [];\n",
            naive_html=(
                '<!DOCTYPE html><html><head><title>Filters</title>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>.muted{color:#cccccc;background-color:#ffffff;}</style>'
                '</head><body><p class="muted">Filter Panel</p>'
                '<input id="filter-query" type="search">'
                '<input id="filter-tag" type="text">'
                '<button id="reset-filters">Reset</button></body></html>\n'
            ),
            naive_css=".muted { color: #cccccc; background-color: #ffffff; }\n",
            naive_js="const filters = [];\n",
            static_prompt_html=(
                '<!DOCTYPE html><html lang="en"><head>'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Filter Panel Controls</title>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>.muted{color:#cccccc;background-color:#ffffff;}</style>'
                '</head><body><p class="muted">Filter Panel</p>'
                '<input id="filter-query" type="search" aria-label="Search studio clips">'
                '<input id="filter-tag" type="text">'
                '<button id="reset-filters" aria-label="Reset all filters">Reset</button>'
                '<script src="app.js"></script></body></html>\n'
            ),
            static_prompt_css=".muted { color: #cccccc; background-color: #ffffff; }\n",
            static_prompt_js="function resetAll() { return []; }\n",
            repaired_html=(
                '<!DOCTYPE html><html lang="en"><head>'
                '<meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Filter Panel Controls</title>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>body{color:#111827;background-color:#ffffff;}'
                '.muted{color:#374151;background-color:#f9fafb;padding:8px;}</style>'
                '</head><body><main><h1 class="muted">Filter Panel Controls</h1>'
                '<label for="filter-query">Search studio clips</label>'
                '<input id="filter-query" type="search">'
                '<label for="filter-tag">Tag filter</label>'
                '<input id="filter-tag" type="text">'
                '<button id="reset-filters" aria-label="Reset all filters">Reset</button></main>'
                '<script src="app.js"></script></body></html>\n'
            ),
            repaired_css=(
                "body { color: #111827; background-color: #ffffff; }\n"
                ".muted { color: #374151; background-color: #f9fafb; padding: 8px; }\n"
                "main { max-width: 100%; padding: 12px; }\n"
            ),
            repaired_js=(
                "function wireFilterPanel() {\n"
                "  const q = document.getElementById('filter-query');\n"
                "  const tag = document.getElementById('filter-tag');\n"
                "  const btn = document.getElementById('reset-filters');\n"
                "  if (btn && q && tag) {\n"
                "    btn.addEventListener('click', () => { q.value = ''; tag.value = ''; });\n"
                "  }\n"
                "}\n"
                "document.addEventListener('DOMContentLoaded', wireFilterPanel);\n"
            ),
        ),
        _ChallengeSpec(
            task_id="ghost_05_command_palette",
            title="Command Palette Studio",
            summary="Keyboard-friendly command palette overlay for quick actions.",
            control_id="run-command",
            input_id="command-input",
            input_label="Command query",
            img_alt="Command shortcut hint icon",
            preview_url="https://studio.local/command-palette",
            mutant_old="<title>Command Palette Studio</title>",
            mutant_new="<title></title>",
            initial_html=(
                '<!DOCTYPE html><html><head>'
                '<style>.cmd{color:#aaaaaa;background-color:#ffffff;}</style>'
                '</head><body><input id="command-input" type="text"></body></html>\n'
            ),
            initial_css=".cmd { color: #aaaaaa; background-color: #ffffff; }\n",
            initial_js="/* empty palette handler */\n",
            naive_html=(
                '<!DOCTYPE html><html><head>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>.cmd{color:#aaaaaa;background-color:#ffffff;}</style>'
                '</head><body><input id="command-input" type="text"></body></html>\n'
            ),
            naive_css=".cmd { color: #aaaaaa; background-color: #ffffff; }\n",
            naive_js="/* empty palette handler */\n",
            static_prompt_html=(
                '<!DOCTYPE html><html lang="en"><head>'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Command Palette Studio</title>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>.cmd{color:#111827;background-color:#ffffff;}</style>'
                '</head><body><main class="cmd"><h1>Command Palette</h1>'
                '<input id="command-input" type="text">'
                '<button id="run-command" aria-label="Execute command">Run</button>'
                '</main><script src="app.js"></script></body></html>\n'
            ),
            static_prompt_css=".cmd { color: #111827; background-color: #ffffff; }\n",
            static_prompt_js="function runCommand() { return ''; }\n",
            repaired_html=(
                '<!DOCTYPE html><html lang="en"><head>'
                '<meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Command Palette Studio</title>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>body{color:#111827;background-color:#ffffff;}'
                '.cmd{color:#0f172a;background-color:#f1f5f9;padding:12px;}</style>'
                '</head><body><main class="cmd"><h1>Command Palette Studio</h1>'
                '<label for="command-input">Command query</label>'
                '<input id="command-input" type="text" placeholder="Type studio command">'
                '<button id="run-command" aria-label="Execute command">Run</button>'
                '<output id="command-status">Idle</output></main>'
                '<script src="app.js"></script></body></html>\n'
            ),
            repaired_css=(
                "body { color: #111827; background-color: #ffffff; }\n"
                ".cmd { color: #0f172a; background-color: #f1f5f9; padding: 12px; }\n"
            ),
            repaired_js=(
                "function wireCommandPalette() {\n"
                "  const inp = document.getElementById('command-input');\n"
                "  const btn = document.getElementById('run-command');\n"
                "  const out = document.getElementById('command-status');\n"
                "  if (inp && btn && out) {\n"
                "    btn.addEventListener('click', () => { out.textContent = 'Executed ' + (inp.value || 'noop'); });\n"
                "  }\n"
                "}\n"
                "document.addEventListener('DOMContentLoaded', wireCommandPalette);\n"
            ),
        ),
        _ChallengeSpec(
            task_id="ghost_06_render_dashboard",
            title="Render Queue Dashboard",
            summary="Batch render progress dashboard with preset controls.",
            control_id="start-render",
            input_id="preset-select",
            input_label="Render quality preset",
            img_alt="Render throughput preview chart",
            preview_url="https://studio.local/render-dashboard",
            mutant_old='aria-label="Start render queue"',
            mutant_new="",
            initial_html=(
                '<!DOCTYPE html><html lang="en"><head>'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Render Dashboard</title>'
                '<style>.badge{color:#aaaaaa;background-color:#ffffff;}'
                '.grid{width:2600px;overflow:visible;}</style>'
                '</head><body><span class="badge">Queued</span>'
                '<div class="grid"><img src="chart.png">'
                '<input id="preset-select" type="text">'
                '<button id="start-render">Render</button></div></body></html>\n'
            ),
            initial_css=(
                ".badge { color: #aaaaaa; background-color: #ffffff; }\n"
                ".grid { width: 2600px; overflow: visible; }\n"
            ),
            initial_js="const queueCount = 0;\n",
            naive_html=(
                '<!DOCTYPE html><html lang="en"><head>'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Render Dashboard</title>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>.badge{color:#aaaaaa;background-color:#ffffff;}'
                '.grid{width:2600px;overflow:visible;}</style>'
                '</head><body><span class="badge">Queued</span>'
                '<div class="grid"><img src="chart.png">'
                '<input id="preset-select" type="text">'
                '<button id="start-render">Render</button></div></body></html>\n'
            ),
            naive_css=(
                ".badge { color: #aaaaaa; background-color: #ffffff; }\n"
                ".grid { width: 2600px; overflow: visible; }\n"
            ),
            naive_js="const queueCount = 0;\n",
            static_prompt_html=(
                '<!DOCTYPE html><html lang="en"><head>'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Render Queue Dashboard</title>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>.badge{color:#aaaaaa;background-color:#ffffff;}'
                '.grid{width:2100px;overflow:visible;}</style>'
                '</head><body><span class="badge">Queued</span>'
                '<div class="grid"><img src="chart.png" alt="Render throughput preview chart">'
                '<input id="preset-select" type="text">'
                '<button id="start-render" aria-label="Start render queue">Render</button></div>'
                '<script src="app.js"></script></body></html>\n'
            ),
            static_prompt_css=(
                ".badge { color: #aaaaaa; background-color: #ffffff; }\n"
                ".grid { width: 2100px; overflow: visible; }\n"
            ),
            static_prompt_js="function startQueue() { return 0; }\n",
            repaired_html=(
                '<!DOCTYPE html><html lang="en"><head>'
                '<meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<title>Render Queue Dashboard</title>'
                '<link rel="stylesheet" href="styles.css">'
                '<style>body{color:#111827;background-color:#ffffff;margin:0;}'
                '.badge{color:#ffffff;background-color:#0f766e;padding:4px 8px;}'
                '.grid{max-width:100%;overflow:hidden;padding:12px;}</style>'
                '</head><body><main><h1>Render Queue Dashboard</h1>'
                '<span class="badge" id="render-badge">Queued</span>'
                '<div class="grid"><img src="chart.png" alt="Render throughput preview chart">'
                '<label for="preset-select">Render quality preset</label>'
                '<input id="preset-select" type="text" value="balanced">'
                '<button id="start-render" aria-label="Start render queue">Render</button></div></main>'
                '<script src="app.js"></script></body></html>\n'
            ),
            repaired_css=(
                "body { color: #111827; background-color: #ffffff; margin: 0; }\n"
                ".badge { color: #ffffff; background-color: #0f766e; padding: 4px 8px; }\n"
                ".grid { max-width: 100%; overflow: hidden; padding: 12px; }\n"
            ),
            repaired_js=(
                "function wireRenderDashboard() {\n"
                "  const btn = document.getElementById('start-render');\n"
                "  const badge = document.getElementById('render-badge');\n"
                "  const preset = document.getElementById('preset-select');\n"
                "  if (btn && badge && preset) {\n"
                "    btn.addEventListener('click', () => { badge.textContent = 'Running ' + preset.value; });\n"
                "  }\n"
                "}\n"
                "document.addEventListener('DOMContentLoaded', wireRenderDashboard);\n"
            ),
        ),
    )


_CHALLENGES: tuple[_ChallengeSpec, ...] = _make_challenges()


def _materialize_challenge(task_dir: Path, spec: _ChallengeSpec) -> None:
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "index.html").write_text(spec.initial_html, encoding="utf-8")
    (task_dir / "styles.css").write_text(spec.initial_css, encoding="utf-8")
    (task_dir / "app.js").write_text(spec.initial_js, encoding="utf-8")


def _write_challenge_files(task_dir: Path, html: str, css: str, js: str) -> None:
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "index.html").write_text(html, encoding="utf-8")
    (task_dir / "styles.css").write_text(css, encoding="utf-8")
    (task_dir / "app.js").write_text(js, encoding="utf-8")


def _check_css_consistency(html_text: str, css_text: str) -> tuple[bool, list[str]]:
    issues: list[str] = []
    if not css_text.strip():
        issues.append("css_empty")
    if not _STYLE_LINK_RE.search(html_text):
        issues.append("css_link_missing")
    has_huge_fixed = False
    for prop, px_str in _FIXED_PX_WIDTH_RE.findall(css_text):
        px = float(px_str)
        prop_l = prop.lower()
        if (prop_l == "width" and px > 2000.0) or (
            prop_l == "min-width" and px >= 1920.0
        ):
            has_huge_fixed = True
    if has_huge_fixed:
        issues.append("css_fixed_width_overflow")
    if has_huge_fixed and _OVERFLOW_VISIBLE_RE.search(css_text):
        issues.append("css_overflow_visible")
    if _LOW_CONTRAST_HEX_RE.search(css_text):
        issues.append("css_low_contrast")
    return (len(issues) == 0), issues


def _strip_js_comments_and_literals(js_text: str) -> tuple[str, bool]:
    """Strip JS comments, regex literals, and string contents.

    Returns ``(stripped_code, has_interactive_event_listener)`` where:
    - ``//`` and ``/* ... */`` comments are removed.
    - JS regex literals ``/.../flags`` are replaced with `` / / `` so embedded
      quotes or slashes cannot desynchronize tokenization.
    - String literal contents (``'...'``, ``"..."``, `` `...` ``) are blanked
      to empty delimiters (``''``, ``""``, `` `` ``) so keywords inside dead
      strings cannot satisfy structural JS checks.
    - ``has_interactive_event_listener`` is ``True`` iff at least one
      ``addEventListener(...)`` call passes a first argument other than
      ``"DOMContentLoaded"`` / ``'DOMContentLoaded'``.
    """
    out: list[str] = []
    n = len(js_text)
    i = 0
    can_start_regex = True
    pending_listener = 0  # 0=none, 1=saw addEventListener, 2=saw '('
    has_interactive_listener = False

    while i < n:
        ch = js_text[i]
        nxt = js_text[i + 1] if i + 1 < n else ""

        if ch.isspace():
            out.append(ch)
            i += 1
            continue

        if ch == "/" and nxt == "/":
            i += 2
            while i < n and js_text[i] != "\n":
                i += 1
            continue

        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (js_text[i] == "*" and js_text[i + 1] == "/"):
                i += 1
            i = i + 2 if i + 1 < n else n
            out.append(" ")
            continue

        if ch in {"'", '"', "`"}:
            quote = ch
            i += 1
            content_chars: list[str] = []
            while i < n:
                cur = js_text[i]
                if cur == "\\" and i + 1 < n:
                    content_chars.append(cur)
                    content_chars.append(js_text[i + 1])
                    i += 2
                    continue
                if cur == quote:
                    i += 1
                    break
                content_chars.append(cur)
                i += 1
            if pending_listener == 2:
                lit_value = "".join(content_chars)
                if lit_value != "DOMContentLoaded":
                    has_interactive_listener = True
                pending_listener = 0
            out.append(quote + quote)
            can_start_regex = False
            continue

        if ch == "/" and can_start_regex:
            i += 1
            in_char_class = False
            while i < n:
                cur = js_text[i]
                if cur == "\n":
                    break
                if cur == "\\" and i + 1 < n:
                    i += 2
                    continue
                if cur == "[":
                    in_char_class = True
                    i += 1
                    continue
                if cur == "]":
                    in_char_class = False
                    i += 1
                    continue
                if cur == "/" and not in_char_class:
                    i += 1
                    while i < n and js_text[i].isalpha():
                        i += 1
                    break
                i += 1
            if pending_listener == 2:
                pending_listener = 0
            out.append(" / / ")
            can_start_regex = False
            continue

        if ch.isalpha() or ch in {"_", "$"}:
            start = i
            i += 1
            while i < n and (js_text[i].isalnum() or js_text[i] in {"_", "$"}):
                i += 1
            ident = js_text[start:i]
            out.append(ident)
            if pending_listener == 2:
                has_interactive_listener = True
                pending_listener = 0
            elif ident == "addEventListener":
                pending_listener = 1
            else:
                pending_listener = 0
            can_start_regex = ident in _JS_REGEX_PRECEDING_KEYWORDS
            continue

        if ch == "(" and pending_listener == 1:
            pending_listener = 2
        elif pending_listener != 0:
            if pending_listener == 2 and ch != ")":
                has_interactive_listener = True
            pending_listener = 0

        out.append(ch)
        if ch in _JS_REGEX_PRECEDING_CHARS:
            can_start_regex = True
        elif ch in {")", "]", "}"} or ch.isdigit():
            can_start_regex = False
        i += 1

    return "".join(out), has_interactive_listener


def _check_js_and_aria(html_text: str, js_text: str) -> tuple[bool, list[str]]:
    issues: list[str] = []
    stripped_js, has_interactive_listener = _strip_js_comments_and_literals(js_text)
    if not stripped_js.strip():
        issues.append("js_empty")
    if not _SCRIPT_LINK_RE.search(html_text):
        issues.append("js_script_link_missing")
    if not _DOM_SELECTOR_RE.search(stripped_js):
        issues.append("js_missing_dom_selector")
    if not _EVENT_LISTENER_RE.search(stripped_js) or not has_interactive_listener:
        issues.append("js_missing_event_listener")
    if not _HANDLER_FN_RE.search(stripped_js):
        issues.append("js_missing_handler_fn")
    if not _DOM_MUTATION_RE.search(stripped_js):
        issues.append("js_missing_dom_mutation")
    if not _ARIA_LABEL_RE.search(html_text):
        issues.append("missing_aria_label")
    return (len(issues) == 0), issues


def _evaluate_task_workspace(task_dir: Path) -> dict[str, Any]:
    html_path = task_dir / "index.html"
    css_path = task_dir / "styles.css"
    js_path = task_dir / "app.js"

    html_text = html_path.read_text(encoding="utf-8") if html_path.is_file() else ""
    css_text = css_path.read_text(encoding="utf-8") if css_path.is_file() else ""
    js_text = js_path.read_text(encoding="utf-8") if js_path.is_file() else ""

    qa = inspect_html_text(html_text, min_contrast_ratio=4.5)
    html_checks = dict(qa.get("checks") or {})
    css_ok, css_issues = _check_css_consistency(html_text, css_text)
    js_ok, js_issues = _check_js_and_aria(html_text, js_text)

    check_flags: dict[str, bool] = {
        "has_viewport": bool(html_checks.get("has_viewport")),
        "has_title": bool(html_checks.get("has_title")),
        "has_html_lang": bool(html_checks.get("has_html_lang")),
        "not_blank": bool(html_checks.get("not_blank")),
        "img_alt_ok": int(html_checks.get("images_missing_alt", 0)) == 0,
        "inputs_labeled_ok": int(html_checks.get("unlabeled_inputs", 0)) == 0,
        "contrast_ok": bool(html_checks.get("contrast_ok")),
        "no_overflow_risk": len(html_checks.get("overflow_risks") or []) == 0,
        "css_consistent": css_ok,
        "js_wiring_and_aria": js_ok,
    }
    passed_count = sum(1 for ok in check_flags.values() if ok)
    score = round(passed_count / float(len(check_flags)), 6)
    all_issues = list(qa.get("issues") or []) + css_issues + js_issues
    passed = bool(qa.get("ok")) and css_ok and js_ok and passed_count == len(check_flags)
    return {
        "passed": passed,
        "score": score,
        "html_qa_ok": bool(qa.get("ok")),
        "contrast_ratio": qa.get("contrast_ratio"),
        "checks": check_flags,
        "issues": all_issues,
    }


def _compile_gui_demotion_stats() -> dict[str, Any]:
    """Build a representative GUI repair trajectory and demote it to ``$0`` scripts."""
    steps: list[TrajectoryStep] = []
    idx = 0
    for spec in _CHALLENGES:
        steps.append(
            TrajectoryStep(
                step_index=idx,
                modality="desktop",
                action="click",
                desktop_anchor=DesktopAnchor(
                    window_title_pattern="Studio Editor",
                    uia_name="File Save As dialog",
                ),
                params={"target": "save as", "panel": "file_save"},
                latency_ms=45.0,
                tokens_used=120,
            )
        )
        idx += 1
        steps.append(
            TrajectoryStep(
                step_index=idx,
                modality="desktop",
                action="type",
                params={
                    "text": f"{spec.task_id}/index.html",
                    "source_var": f"{spec.task_id}_html",
                },
                latency_ms=30.0,
                tokens_used=60,
            )
        )
        idx += 1
        steps.append(
            TrajectoryStep(
                step_index=idx,
                modality="desktop",
                action="click",
                desktop_anchor=DesktopAnchor(
                    window_title_pattern="Studio Editor",
                    uia_name="Save",
                ),
                params={"label": "Save"},
                latency_ms=25.0,
                tokens_used=40,
            )
        )
        idx += 1
        steps.append(
            TrajectoryStep(
                step_index=idx,
                modality="desktop",
                action="click",
                desktop_anchor=DesktopAnchor(
                    window_title_pattern="Chrome Studio Preview",
                    process_name="chrome",
                    uia_name="QA Preview",
                ),
                params={
                    "css_selector": f"#{spec.control_id}",
                    "url": spec.preview_url,
                    "x": 320,
                    "y": 180,
                },
                latency_ms=35.0,
                tokens_used=90,
            )
        )
        idx += 1

    trajectory = ActionTrajectory(
        trajectory_id="ghost-studio-gui-repair-v1",
        workflow_name="ghost_studio_ui_repair",
        steps=steps,
        provenance="synthetic_test",
        source_tier="system2_llm",
        total_latency_ms=sum(s.latency_ms for s in steps),
        total_tokens=sum(s.tokens_used for s in steps),
    )
    demoted_traj, report = demote_gui_trajectory(trajectory)
    return {
        "origin_modality": "gui_desktop",
        "target_modality": "local_deterministic_smartscript",
        "demoted_sequences_count": int(report.demoted_sequences_count),
        "demoted_steps_count": int(report.demoted_steps_count),
        "original_gui_steps_count": int(report.original_gui_steps_count),
        "resulting_steps_count": int(report.resulting_steps_count),
        "demotion_ratio": float(report.demotion_ratio),
        "demotion_rules_applied": list(report.demotion_rules_applied),
        "blocked_unsafe_count": len(report.blocked_unsafe_demotions),
        "resulting_tokens": int(demoted_traj.total_tokens),
    }


def _default_keyring(seed: int, key_id: str) -> TabletKeyring:
    from fractalpus.tablets_federated.signing import TabletKeyring

    material = hashlib.sha256(
        f"ouro05-synthetic-{ARENA_ID}-{seed}".encode()
    ).digest()
    return TabletKeyring(hmac_keys={key_id: material})


def build_ghost_studio_capsule(
    keyring: TabletKeyring,
    key_id: str = DEFAULT_KEY_ID,
) -> GeniusCapsuleV1:
    """Compile GUI repair trajectories into a signed ``GeniusCapsuleV1``."""
    from fractalpus.tablets_federated.genius_capsule import (
        GeniusVerifierSpec,
        build_genius_capsule,
    )
    from fractalpus.tablets_federated.schema import DomainPackTablet

    demotion_stats = _compile_gui_demotion_stats()
    tablet = DomainPackTablet.create(
        domain_pack="general",
        title="Ghost Studio UI Cerebellum Capsule",
        publisher_id="fractalpus.ouro05.ghost_studio",
        invariants=(
            "HTML must define viewport, title, html lang, and visible body text.",
            "Form controls require labels and images require alt attributes.",
            "Inline CSS and styles.css must meet WCAG 4.5 contrast and avoid fixed-width overflow.",
            "Interactive controls require aria-label and wired app.js event listeners.",
        ),
        pitfalls=(
            "Fixed widths above 2000px paired with overflow visible cause horizontal clipping.",
            "Muted gray foregrounds on white fail WCAG AA 4.5 contrast.",
        ),
        checklist=(
            "Run deterministic inspect_html_text QA gate.",
            "Verify styles.css consistency and app.js event listener wiring.",
        ),
        verifier_hints=(
            "file_contains checks repaired HTML invariants with counterfactual mutants.",
        ),
        tags=("ouro05", "ghost_studio_ui", "cerebellum"),
        metadata={
            "arena_id": ARENA_ID,
            "cerebellum_demotion": {
                "origin": demotion_stats["origin_modality"],
                "target": demotion_stats["target_modality"],
                "demotion_ratio": demotion_stats["demotion_ratio"],
                "demoted_sequences": demotion_stats["demoted_sequences_count"],
                "blocked_unsafe": demotion_stats["blocked_unsafe_count"],
            },
        },
    )

    executable_portals: list[dict[str, Any]] = []
    verifiers: list[GeniusVerifierSpec] = []

    for spec in _CHALLENGES:
        plan = compile_dag(
            plan_id=f"portal_{spec.task_id}",
            nodes=[
                {
                    "id": f"write_html_{spec.task_id}",
                    "kind": "det",
                    "spec": {
                        "callable": "workspace.write_file",
                        "params": {
                            "path": f"{spec.task_id}/index.html",
                            "content": spec.repaired_html,
                        },
                    },
                },
                {
                    "id": f"write_css_{spec.task_id}",
                    "kind": "det",
                    "depends_on": [f"write_html_{spec.task_id}"],
                    "spec": {
                        "callable": "workspace.write_file",
                        "params": {
                            "path": f"{spec.task_id}/styles.css",
                            "content": spec.repaired_css,
                        },
                    },
                },
                {
                    "id": f"write_js_{spec.task_id}",
                    "kind": "det",
                    "depends_on": [f"write_css_{spec.task_id}"],
                    "spec": {
                        "callable": "workspace.write_file",
                        "params": {
                            "path": f"{spec.task_id}/app.js",
                            "content": spec.repaired_js,
                        },
                    },
                },
            ],
            metadata={
                "task_id": spec.task_id,
                "execution_tier": "local_deterministic_smartscript",
                "cerebellum_demotion": demotion_stats,
            },
        )
        executable_portals.append(plan.to_dict())
        verifiers.append(
            GeniusVerifierSpec(
                verifier_id=f"verify_{spec.task_id}",
                description=f"Verify repaired HTML invariant for {spec.task_id}",
                kind="file_contains",
                target=f"{spec.task_id}/index.html",
                expected=spec.mutant_old,
                counterfactual_mutant={
                    "op": "replace_text",
                    "path": f"{spec.task_id}/index.html",
                    "old": spec.mutant_old,
                    "new": spec.mutant_new,
                },
            )
        )

    return build_genius_capsule(
        tablet,
        executable_portals=executable_portals,
        verifiers=verifiers,
        keyring=keyring,
        key_id=key_id,
        publisher_id="fractalpus.ouro05.ghost_studio",
    )


def _extract_capsule_id(capsule: Any) -> str | None:
    if capsule is None:
        return None
    if isinstance(capsule, Mapping):
        raw = capsule.get("capsule_id")
        return str(raw) if raw else None
    raw = getattr(capsule, "capsule_id", None)
    return str(raw) if raw else None


def _extract_portal_metadata(capsule: Any) -> dict[str, Mapping[str, Any]]:
    """Return ``portal_id -> metadata`` from a capsule object, mapping, or JSON path."""
    raw_portals: Any = None
    if isinstance(capsule, (str, Path)):
        try:
            loaded = json.loads(Path(capsule).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if isinstance(loaded, Mapping):
            raw_portals = loaded.get("executable_portals")
    elif isinstance(capsule, Mapping):
        raw_portals = capsule.get("executable_portals")
    elif capsule is not None:
        raw_portals = getattr(capsule, "executable_portals", None)

    if not isinstance(raw_portals, (list, tuple)):
        return {}

    meta_by_id: dict[str, Mapping[str, Any]] = {}
    for portal in raw_portals:
        if not isinstance(portal, Mapping):
            continue
        portal_id = portal.get("plan_id") or portal.get("portal_id")
        metadata = portal.get("metadata")
        if portal_id and isinstance(metadata, Mapping):
            meta_by_id[str(portal_id)] = metadata
    return meta_by_id


def _is_portal_cerebellum_demoted(metadata: Mapping[str, Any]) -> bool:
    """Return True iff portal metadata proves deterministic ``$0`` Cerebellum demotion."""
    if metadata.get("execution_tier") != "local_deterministic_smartscript":
        return False
    demotion = metadata.get("cerebellum_demotion")
    if not isinstance(demotion, Mapping):
        return False
    raw_steps = demotion.get("demoted_steps_count")
    raw_tokens = demotion.get("resulting_tokens")
    if isinstance(raw_steps, bool) or not isinstance(raw_steps, (int, float)):
        return False
    if isinstance(raw_tokens, bool) or not isinstance(raw_tokens, (int, float)):
        return False
    return int(raw_steps) > 0 and float(raw_tokens) == 0.0


def _summarize_result(
    arm_id: str,
    provenance: str,
    tasks: list[dict[str, Any]],
) -> dict[str, Any]:
    count = len(tasks)
    pass_rate = round(sum(1 for t in tasks if t["passed"]) / float(count), 6) if count else 0.0
    mean_score = round(sum(float(t["score"]) for t in tasks) / float(count), 6) if count else 0.0
    total_cost_usd = round(sum(float(t["cost_usd"]) for t in tasks), 6)
    total_latency_ms = round(sum(float(t["latency_ms"]) for t in tasks), 4)
    demotion_rate = (
        round(sum(1 for t in tasks if t["cerebellum_demoted"]) / float(count), 6)
        if count
        else 0.0
    )
    return {
        "arena_id": ARENA_ID,
        "arm_id": arm_id,
        "provenance": provenance,
        "pass_rate": pass_rate,
        "mean_score": mean_score,
        "total_cost_usd": total_cost_usd,
        "total_latency_ms": total_latency_ms,
        "cerebellum_demotion_rate": demotion_rate,
        "tasks": tasks,
    }


def run_arena(
    arm_id: str,
    *,
    workspace_root: str | Path,
    capsule: GeniusCapsuleV1 | Mapping[str, Any] | str | Path | None = None,
    trust_policy: TabletTrustPolicy | None = None,
    keyring: TabletKeyring | None = None,
    seed: int = 42,
    provenance: str = "synthetic_test",
) -> dict[str, Any]:
    """Execute one benchmark arm of the ``ghost_studio_ui`` arena."""
    if arm_id not in ARM_IDS:
        raise ValueError(f"Unknown arm_id {arm_id!r}; expected one of {ARM_IDS}")
    if provenance not in _VALID_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of {sorted(_VALID_PROVENANCES)}"
        )

    arm_dir = Path(workspace_root) / arm_id
    arm_dir.mkdir(parents=True, exist_ok=True)

    for spec in _CHALLENGES:
        _materialize_challenge(arm_dir / spec.task_id, spec)

    tasks: list[dict[str, Any]] = []

    if arm_id in {"A_cold_single_shot", "E_wiped_baseline"}:
        for spec in _CHALLENGES:
            t0 = time.perf_counter()
            task_dir = arm_dir / spec.task_id
            _write_challenge_files(task_dir, spec.naive_html, spec.naive_css, spec.naive_js)
            evaluation = _evaluate_task_workspace(task_dir)
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 4)
            tasks.append(
                {
                    "task_id": spec.task_id,
                    "passed": evaluation["passed"],
                    "score": evaluation["score"],
                    "cost_usd": _GUI_COST_NAIVE_USD[spec.task_id],
                    "latency_ms": latency_ms,
                    "wave": 1,
                    "cerebellum_demoted": False,
                    "capsule_id": None,
                    "verifier_passed": evaluation["passed"],
                    "details": {
                        "mode": "gui_single_shot",
                        "html_qa_ok": evaluation["html_qa_ok"],
                        "contrast_ratio": evaluation["contrast_ratio"],
                        "checks": evaluation["checks"],
                        "issues": evaluation["issues"],
                    },
                }
            )
        return _summarize_result(arm_id, provenance, tasks)

    if arm_id == "C_static_prompt":
        for spec in _CHALLENGES:
            t0 = time.perf_counter()
            task_dir = arm_dir / spec.task_id
            _write_challenge_files(
                task_dir,
                spec.static_prompt_html,
                spec.static_prompt_css,
                spec.static_prompt_js,
            )
            evaluation = _evaluate_task_workspace(task_dir)
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 4)
            tasks.append(
                {
                    "task_id": spec.task_id,
                    "passed": evaluation["passed"],
                    "score": evaluation["score"],
                    "cost_usd": _GUI_COST_STATIC_PROMPT_USD[spec.task_id],
                    "latency_ms": latency_ms,
                    "wave": 1,
                    "cerebellum_demoted": False,
                    "capsule_id": None,
                    "verifier_passed": evaluation["passed"],
                    "details": {
                        "mode": "gui_static_prompt",
                        "html_qa_ok": evaluation["html_qa_ok"],
                        "contrast_ratio": evaluation["contrast_ratio"],
                        "checks": evaluation["checks"],
                        "issues": evaluation["issues"],
                    },
                }
            )
        return _summarize_result(arm_id, provenance, tasks)

    # B_fractalpus_full / D_genius_capsule_transplant
    from fractalpus.tablets_federated.capsule_runner import GeniusCapsuleRunner
    from fractalpus.tablets_federated.signing import TabletTrustPolicy as _TrustPolicy

    active_keyring = keyring if keyring is not None else _default_keyring(seed, DEFAULT_KEY_ID)
    if trust_policy is not None:
        active_policy = trust_policy
    else:
        active_policy = _TrustPolicy(trusted_key_ids=(DEFAULT_KEY_ID,))

    if capsule is None:
        active_capsule: Any = build_ghost_studio_capsule(
            active_keyring,
            key_id=DEFAULT_KEY_ID,
        )
    else:
        active_capsule = capsule

    t0 = time.perf_counter()
    runner = GeniusCapsuleRunner()
    receipt = runner.run_transplant(
        active_capsule,
        arm_dir,
        trust_policy=active_policy,
        keyring=active_keyring,
        provenance=provenance,
    )
    transplant_latency_ms = round((time.perf_counter() - t0) * 1000.0, 4)
    per_task_latency_ms = (
        round(transplant_latency_ms / float(len(_CHALLENGES)), 4)
        if _CHALLENGES
        else 0.0
    )
    receipt_capsule_id = receipt.capsule_id or _extract_capsule_id(active_capsule)

    # Fail closed if the supplied capsule failed trust verification or transplant execution.
    if not receipt.verified or receipt.status != "PASS":
        for spec in _CHALLENGES:
            tasks.append(
                {
                    "task_id": spec.task_id,
                    "passed": False,
                    "score": 0.0,
                    "cost_usd": 0.0,
                    "latency_ms": per_task_latency_ms,
                    "wave": 1,
                    "cerebellum_demoted": False,
                    "capsule_id": receipt_capsule_id,
                    "verifier_passed": False,
                    "details": {
                        "mode": "capsule_rejected_fail_closed",
                        "receipt_status": receipt.status,
                        "verified": bool(receipt.verified),
                        "verification_reason": receipt.verification_reason,
                    },
                }
            )
        return _summarize_result(arm_id, provenance, tasks)

    verifier_by_id = {v.verifier_id: v for v in receipt.verifier_outcomes}
    portal_by_id = {p.portal_id: p for p in receipt.portal_outcomes}
    portal_meta_by_id = _extract_portal_metadata(active_capsule)
    per_task_cost_usd = (
        round(float(receipt.total_cost_usd) / float(len(_CHALLENGES)), 6)
        if _CHALLENGES
        else 0.0
    )

    for spec in _CHALLENGES:
        task_dir = arm_dir / spec.task_id
        evaluation = _evaluate_task_workspace(task_dir)
        v_outcome = verifier_by_id.get(f"verify_{spec.task_id}")
        capsule_verifier_ok = bool(v_outcome.passed) if v_outcome is not None else False
        task_passed = bool(evaluation["passed"]) and capsule_verifier_ok
        portal_id = f"portal_{spec.task_id}"
        p_outcome = portal_by_id.get(portal_id)
        p_meta = portal_meta_by_id.get(portal_id) or {}
        portal_is_demoted = _is_portal_cerebellum_demoted(p_meta)
        portal_executed_ok = (
            p_outcome is not None
            and p_outcome.status in _PASSING_PORTAL_STATUSES
            and p_outcome.nodes_executed > 0
            and float(p_outcome.cost_usd) == 0.0
        )
        cerebellum_demoted = bool(
            portal_is_demoted
            and portal_executed_ok
            and receipt.verified
            and receipt.status == "PASS"
            and task_passed
            and per_task_cost_usd == 0.0
        )
        tasks.append(
            {
                "task_id": spec.task_id,
                "passed": task_passed,
                "score": evaluation["score"] if capsule_verifier_ok else 0.0,
                "cost_usd": per_task_cost_usd,
                "latency_ms": per_task_latency_ms,
                "wave": 1,
                "cerebellum_demoted": cerebellum_demoted,
                "capsule_id": receipt_capsule_id,
                "verifier_passed": task_passed,
                "details": {
                    "mode": "cerebellum_capsule_transplant",
                    "receipt_status": receipt.status,
                    "verified": bool(receipt.verified),
                    "portal_executed_ok": portal_executed_ok,
                    "portal_is_demoted": portal_is_demoted,
                    "capsule_verifier_ok": capsule_verifier_ok,
                    "counterfactual_failed": (
                        v_outcome.counterfactual_failed if v_outcome is not None else None
                    ),
                    "html_qa_ok": evaluation["html_qa_ok"],
                    "contrast_ratio": evaluation["contrast_ratio"],
                    "checks": evaluation["checks"],
                    "issues": evaluation["issues"],
                },
            }
        )

    return _summarize_result(arm_id, provenance, tasks)


def _iter_receipt_strings(value: Any, *, _skip_keys: frozenset[str] = _ARTIFACT_PATH_KEYS) -> list[str]:
    """Recursively collect non-artifact string values from a receipt mapping."""
    found: list[str] = []
    if isinstance(value, str):
        found.append(value)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            if str(key) in _skip_keys:
                continue
            found.extend(_iter_receipt_strings(item, _skip_keys=_skip_keys))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(_iter_receipt_strings(item, _skip_keys=_skip_keys))
    return found


def _extract_visual_artifact_paths(receipt: Mapping[str, Any]) -> list[str]:
    """Collect declared screenshot/visual/pixel artifact paths from a receipt."""
    paths: list[str] = []
    for key in ("screenshot_path", "visual_artifacts", "pixel_artifacts"):
        raw = receipt.get(key)
        if raw is None:
            continue
        if isinstance(raw, (str, Path)):
            paths.append(str(raw).strip())
        elif isinstance(raw, (list, tuple)):
            for item in raw:
                if item is not None:
                    paths.append(str(item).strip())
    return paths


def _extract_genuine_input_events(receipt: Mapping[str, Any]) -> list[Any]:
    """Return OS hardware input events whose action matches genuine input primitives."""
    raw_events: list[Any] = []
    for key in ("hardware_input_log", "input_events", "os_input_events"):
        val = receipt.get(key)
        if isinstance(val, (list, tuple)):
            raw_events.extend(val)

    genuine: list[Any] = []
    for event in raw_events:
        if isinstance(event, Mapping):
            action = str(
                event.get("action")
                or event.get("type")
                or event.get("kind")
                or event.get("event")
                or ""
            ).strip().lower()
            if action in _GENUINE_OS_INPUT_ACTIONS:
                genuine.append(event)
        elif isinstance(event, str):
            low = event.strip().lower()
            if any(tok in low for tok in _GENUINE_OS_INPUT_ACTIONS):
                genuine.append(event)
    return genuine


def validate_canon_law_1_receipt(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """Validate Canon Law 1 provenance: no headless CLI shortcuts, real pixels, OS input."""
    violations: list[dict[str, str]] = []
    for text in _iter_receipt_strings(receipt):
        for rule_id, pattern in _CANON_LAW_1_FORBIDDEN_PATTERNS:
            match = pattern.search(text)
            if match:
                violations.append({"rule": rule_id, "match": match.group(0)})

    if violations:
        return {
            "ok": False,
            "disqualified": True,
            "reason": "canon_law_1_violation",
            "violations": violations,
        }

    artifact_paths = _extract_visual_artifact_paths(receipt)
    if not artifact_paths:
        return {
            "ok": False,
            "disqualified": True,
            "reason": "missing_visual_artifact",
            "missing_paths": [],
        }

    missing_paths = [p for p in artifact_paths if not p or not Path(p).is_file()]
    if missing_paths:
        return {
            "ok": False,
            "disqualified": True,
            "reason": "missing_visual_artifact",
            "missing_paths": missing_paths,
        }

    genuine_inputs = _extract_genuine_input_events(receipt)
    if not genuine_inputs:
        return {
            "ok": False,
            "disqualified": True,
            "reason": "missing_hardware_input_log",
        }

    return {
        "ok": True,
        "disqualified": False,
        "reason": None,
        "hardware_input_count": len(genuine_inputs),
        "visual_artifact_count": len(artifact_paths),
    }


def score_ghost_studio_run(
    receipt: Mapping[str, Any],
    *,
    base_score: float | None = None,
    ledger_path: Path | str | None = None,
    commit_sha: str = "",
) -> dict[str, Any]:
    """Score a Ghost Studio Arena run under Canon Law 1 and optionally append to ledger."""
    from fractalpus.epistemic.p3_trial_harness import append_league_ledger_entry

    validation = validate_canon_law_1_receipt(receipt)
    resolved_sha = str(commit_sha or receipt.get("commit_sha") or "HEAD").strip()
    provenance = str(receipt.get("provenance") or "live_execution").strip()

    if not validation["ok"]:
        result: dict[str, Any] = {
            "arena_id": ARENA_ID,
            "disqualified": True,
            "reason": validation["reason"],
            "score": 0.0,
            "validation": validation,
        }
        if ledger_path is not None:
            result["ledger_entry"] = append_league_ledger_entry(
                ledger_path,
                arena=ARENA_ID,
                score=0.0,
                commit_sha=resolved_sha,
                disqualified=True,
                reason=validation["reason"],
                provenance=provenance,
                metadata={"validation": validation},
            )
        return result

    if base_score is not None:
        raw_score = float(base_score)
    elif not isinstance(receipt.get("score"), bool) and isinstance(
        receipt.get("score"), (int, float)
    ):
        raw_score = float(receipt["score"])
    elif isinstance(receipt.get("checks"), Mapping) and receipt["checks"]:
        checks = receipt["checks"]
        raw_score = sum(1 for val in checks.values() if bool(val)) / float(len(checks))
    else:
        raw_score = 1.0

    score = round(raw_score, 6) if (math.isfinite(raw_score) and raw_score > 0.0) else 0.01
    result = {
        "arena_id": ARENA_ID,
        "disqualified": False,
        "reason": None,
        "score": score,
        "validation": validation,
    }
    if ledger_path is not None:
        result["ledger_entry"] = append_league_ledger_entry(
            ledger_path,
            arena=ARENA_ID,
            score=score,
            commit_sha=resolved_sha,
            disqualified=False,
            reason=None,
            provenance=provenance,
            metadata={
                "hardware_input_count": validation["hardware_input_count"],
                "visual_artifact_count": validation["visual_artifact_count"],
            },
        )
    return result
