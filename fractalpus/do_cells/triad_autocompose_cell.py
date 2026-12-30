"""Drop-in post_route cell for S0 crystallized & dynamic triad auto-composition."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

CELL_META: dict[str, Any] = {
    "name": "triad_autocompose_cell",
    "phase": "post_route",
    "priority": 20,
}

_AUTO_COMPOSE_STOPWORDS: frozenset[str] = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "do", "for", "from",
    "in", "into", "is", "it", "my", "of", "on", "or", "our", "run", "that",
    "the", "then", "this", "to", "with",
})
_AUTO_COMPOSE_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_CRYSTALLIZED_EXT_PRIORITY: dict[str, int] = {
    ".smartscript.json": 4,
    ".json": 3,
    ".yaml": 2,
    ".yml": 2,
    ".py": 1,
}


def _tokenize_intent(text: str) -> set[str]:
    return {
        tok
        for tok in _AUTO_COMPOSE_TOKEN_RE.findall(text.lower())
        if len(tok) >= 2 and tok not in _AUTO_COMPOSE_STOPWORDS
    }


def _collect_text_fields(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            out.append(stripped)
    elif isinstance(value, list):
        for item in value:
            _collect_text_fields(item, out)


def _crystallized_file_priority(path: Path) -> int:
    name_lower = path.name.lower()
    if name_lower.endswith(".pin.json"):
        return 0
    if name_lower.endswith(".smartscript.json"):
        return _CRYSTALLIZED_EXT_PRIORITY[".smartscript.json"]
    return _CRYSTALLIZED_EXT_PRIORITY.get(path.suffix.lower(), 0)


def lookup_crystallized_smartscript(intent: str, repo_root: Path) -> dict[str, Any] | None:
    """Fast deterministic S0 lookup across .ops/smartscripts/ and compositions/."""
    intent_lower = intent.strip().lower()
    intent_tokens = _tokenize_intent(intent_lower)
    if not intent_tokens:
        return None

    candidate_dirs = [
        repo_root / ".ops" / "smartscripts",
        repo_root / ".ops" / "smartscripts" / "compositions",
    ]
    seen_paths: set[Path] = set()
    best: tuple[tuple[int, int, str], dict[str, Any]] | None = None

    for base_dir in candidate_dirs:
        if not base_dir.is_dir():
            continue
        try:
            entries = sorted(base_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for path in entries:
            if not path.is_file() or path in seen_paths:
                continue
            prio = _crystallized_file_priority(path)
            if prio <= 0:
                continue
            seen_paths.add(path)

            manifest: dict[str, Any] = {}
            text_parts: list[str] = [path.stem.replace("-", " ").replace("_", " ")]
            if path.suffix.lower() == ".json":
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        manifest = raw
                except (OSError, json.JSONDecodeError, ValueError):
                    manifest = {}

            for key in (
                "skill_id", "id", "name", "intent", "goal",
                "summary", "triggers", "keywords", "description", "pack_ids",
            ):
                if key in manifest:
                    _collect_text_fields(manifest.get(key), text_parts)

            candidate_tokens = _tokenize_intent(" ".join(text_parts))
            overlap = len(intent_tokens & candidate_tokens)
            skill_id = str(manifest.get("skill_id") or manifest.get("id") or path.stem)
            exact_hit = any(
                needle and len(needle) >= 3 and needle in intent_lower
                for needle in (
                    skill_id.lower(),
                    path.stem.lower(),
                    str(manifest.get("name") or "").strip().lower(),
                )
            )
            if overlap < 2 and not (overlap >= 1 and exact_hit):
                continue

            pack_ids_raw = manifest.get("pack_ids")
            pack_ids = [str(p) for p in pack_ids_raw if p] if isinstance(pack_ids_raw, list) else []
            summary = str(
                manifest.get("summary")
                or manifest.get("description")
                or f"Crystallized SmartScript: {skill_id}"
            )
            score_key = (overlap + (2 if exact_hit else 0), prio, path.as_posix())
            plan = {
                "matched": True,
                "source": "crystallized",
                "matched_script": str(path),
                "skill_id": skill_id,
                "pack_ids": pack_ids,
                "summary": summary,
                "tier_used": "s0",
            }
            if best is None or score_key > best[0]:
                best = (score_key, plan)

    return best[1] if best is not None else None


def resolve_auto_compose(
    intent: str,
    *,
    repo_root: Path,
) -> dict[str, Any] | None:
    """Fail-open S0 auto-compose resolution: crystallized first, then dynamic port-graph."""
    try:
        crystallized = lookup_crystallized_smartscript(intent, repo_root)
        if crystallized is not None:
            result: dict[str, Any] = {
                "route": "AUTO_COMPOSE_CRYSTALLIZED",
                "auto_compose": crystallized,
                "matched_script": crystallized["matched_script"],
                "smartscript_plan": crystallized,
            }
            if crystallized.get("pack_ids"):
                result["pack_ids"] = list(crystallized["pack_ids"])
            return result
    except Exception:  # noqa: BLE001, S110
        pass

    try:
        from fractalpus.smartscripts.autonomic_compose_hook import suggest_composition

        suggestion = suggest_composition(intent, repo_root=repo_root)
        if isinstance(suggestion, dict) and suggestion.get("matched"):
            pack_ids = list(suggestion.get("pack_ids") or [])
            return {
                "route": "AUTO_COMPOSE_DYNAMIC",
                "auto_compose": {
                    "matched": True,
                    "source": "dynamic",
                    "tier_used": suggestion.get("tier_used", "s0"),
                    "pack_ids": pack_ids,
                    "summary": suggestion.get("summary", ""),
                    "command": suggestion.get("command", ""),
                },
                "smartscript_plan": suggestion,
                "pack_ids": pack_ids,
            }
    except Exception:  # noqa: BLE001, S110
        pass

    return None


def _is_calibrated_s1_pass_through(ctx: dict[str, Any], route_outcome: dict[str, Any]) -> bool:
    """Return True when S1 explicitly produced a calibrated PASS_THROUGH decision."""
    if route_outcome.get("route") != "PASS_THROUGH":
        return False
    return (
        ctx.get("ask_fn") is not None
        or "answers" in route_outcome
        or "scores" in route_outcome
    )


def handle(ctx: dict[str, Any]) -> dict[str, Any]:
    """Post-route cell: enrich fallback routes with crystallized or dynamic compositions."""
    constraints = ctx.get("constraints") or {}
    if not constraints.get("allow_auto_compose", True):
        return {}

    route_outcome = ctx.get("route_outcome")
    if not isinstance(route_outcome, dict):
        return {}

    route = route_outcome.get("route")
    if route not in {"PASS_THROUGH", "INTELLIGENCE_UNAVAILABLE"}:
        return {}

    if _is_calibrated_s1_pass_through(ctx, route_outcome):
        return {}

    raw_repo_root = ctx.get("repo_root")
    if raw_repo_root is not None:
        resolved_repo_root = Path(raw_repo_root)
    else:
        ops_dir = ctx.get("ops_dir")
        resolved_repo_root = Path(ops_dir).parent if ops_dir is not None else Path.cwd()

    auto_composed = resolve_auto_compose(
        str(ctx.get("intent") or ""),
        repo_root=resolved_repo_root,
    )
    if auto_composed is not None:
        route_outcome.update(auto_composed)
        route_outcome["status"] = "ok"
        return auto_composed
    return {}
