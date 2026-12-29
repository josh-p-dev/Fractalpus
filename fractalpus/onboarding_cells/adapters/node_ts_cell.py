"""Drop-in Node.js / TypeScript polyglot stack adapter cell."""

from __future__ import annotations

import json
from typing import Any

from fractalpus.onboarding_cells.adapters import (
    PolyglotStackDetection,
    RepoFileIndex,
    register_stack_adapter_cell,
)


def _parse_package_json(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


@register_stack_adapter_cell("typescript", display_name="TypeScript / Node.js", priority=30)
def detect_node_ts(index: RepoFileIndex) -> PolyglotStackDetection | None:
    """Detect Node.js and TypeScript repositories from package/tsconfig markers."""
    pkg_jsons = index.find_files_named("package.json")
    tsconfigs = index.find_files_named("tsconfig.json")
    jsconfigs = index.find_files_named("jsconfig.json")
    pnpm_locks = index.find_files_named("pnpm-lock.yaml")
    yarn_locks = index.find_files_named("yarn.lock")
    bun_locks = index.find_files_named("bun.lockb") + index.find_files_named("bun.lock")

    ts_count = index.ext_count(".ts") + index.ext_count(".tsx")
    js_count = index.ext_count(".js") + index.ext_count(".jsx") + index.ext_count(".mjs") + index.ext_count(".cjs")

    manifests = tsconfigs + pkg_jsons + jsconfigs
    if not manifests and ts_count == 0 and js_count == 0:
        return None

    pkg_data = _parse_package_json(index.read_text_safe(pkg_jsons[0])) if pkg_jsons else {}
    scripts = pkg_data.get("scripts") if isinstance(pkg_data.get("scripts"), dict) else {}
    deps: dict[str, Any] = {}
    for dep_key in ("dependencies", "devDependencies", "peerDependencies"):
        block = pkg_data.get(dep_key)
        if isinstance(block, dict):
            deps.update(block)

    is_ts = bool(tsconfigs or ts_count > 0 or "typescript" in deps)

    if pnpm_locks:
        pm = "pnpm"
        run_prefix = "pnpm"
    elif yarn_locks:
        pm = "yarn"
        run_prefix = "yarn"
    elif bun_locks:
        pm = "bun"
        run_prefix = "bun"
    else:
        pm = "npm"
        run_prefix = "npm run"

    tools: list[str] = ["node", pm]
    if is_ts:
        tools.append("tsc")
    for candidate_tool in ("vitest", "jest", "eslint", "biome", "prettier"):
        if candidate_tool in deps:
            tools.append(candidate_tool)

    test_cmds: list[str] = []
    if "test" in scripts:
        test_cmds.append(f"{pm} test" if pm in {"npm", "pnpm", "yarn"} else "bun test")
    else:
        test_cmds.append(f"{pm} test --if-present" if pm == "npm" else f"{pm} test")

    lint_cmds: list[str] = []
    if is_ts:
        if "typecheck" in scripts:
            lint_cmds.append(f"{run_prefix} typecheck")
        else:
            lint_cmds.append("npx tsc --noEmit")
    if "lint" in scripts:
        lint_cmds.append(f"{run_prefix} lint")

    build_cmds: list[str] = []
    if "build" in scripts:
        build_cmds.append(f"{run_prefix} build")
    elif is_ts:
        build_cmds.append("npx tsc")

    if manifests:
        evidence = manifests[:5]
    elif ts_count > 0:
        evidence = (index.files_with_ext(".ts", limit=3) + index.files_with_ext(".tsx", limit=2))[:5]
    else:
        evidence = (index.files_with_ext(".js", limit=3) + index.files_with_ext(".mjs", limit=2))[:5]

    if is_ts:
        stack_id = "typescript"
        display_name = "TypeScript / Node.js"
        confidence = 0.97 if tsconfigs else (0.92 if pkg_jsons else 0.74)
    else:
        stack_id = "node"
        display_name = "Node.js"
        confidence = 0.95 if pkg_jsons else 0.72

    return PolyglotStackDetection(
        stack_id=stack_id,
        display_name=display_name,
        confidence=confidence,
        detected_tools=tools,
        test_commands=test_cmds,
        lint_commands=lint_cmds,
        build_commands=build_cmds,
        marker_evidence=evidence[:5],
        source="onboarding_cell:node_ts_cell",
    )
