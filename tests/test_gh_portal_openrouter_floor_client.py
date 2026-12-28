"""Behavioral-delta tests verifying gh-portal routes Gear-2A calls via OpenRouterClient :floor."""

from __future__ import annotations

import ast
import io
import json
from pathlib import Path
from typing import Any
from urllib import request as urllib_request

import pytest

from fractalpus.board.gh_portal import plan_mega_epic, validate_mega_epic_plan
from fractalpus.intel.openrouter_client import OpenRouterClient

REPO_ROOT = Path(__file__).resolve().parents[1]
GH_PORTAL_PATH = REPO_ROOT / "fractalpus" / "board" / "gh_portal.py"


class _FakeHTTPResponse(io.BytesIO):
    """Minimal context-manager HTTP response stub for the urllib boundary."""

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


def _valid_plan_payload() -> dict[str, Any]:
    return {
        "epic_title": "[MEGA] Unify OpenRouter Floor Routing",
        "epic_body": "## Strategic Objective\nRoute gh-portal Gear-2A via OpenRouterClient.",
        "labels": ["type:mega-epic", "level:L0", "status:ready"],
        "sub_issues": [
            {
                "title": "Route gh-portal planner through OpenRouterClient",
                "body": "Ensure provider.sort='price' and SHA-256 caching with zero artificial caps.",
                "labels": ["type:feature", "priority:P1", "gear:S2"],
                "priority": "p1",
                "disjoint_files": ["fractalpus/board/gh_portal.py"],
                "gear_tag": "S2",
            }
        ],
    }


def test_gh_portal_has_zero_raw_urllib_request_imports_or_calls() -> None:
    source = GH_PORTAL_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(GH_PORTAL_PATH))

    forbidden: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "urllib" or alias.name.startswith("urllib."):
                    forbidden.append(f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "urllib" or mod.startswith("urllib."):
                names = ", ".join(alias.name for alias in node.names)
                forbidden.append(f"from {mod} import {names}")
        elif isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in ("urllib", "urllib_request"):
                forbidden.append(f"{node.value.id}.{node.attr}")
            elif (
                isinstance(node.value, ast.Attribute)
                and isinstance(node.value.value, ast.Name)
                and node.value.value.id == "urllib"
                and node.value.attr == "request"
            ):
                forbidden.append(f"urllib.request.{node.attr}")

    assert forbidden == [], f"Found forbidden raw urllib usage in gh_portal.py: {forbidden}"


def test_plan_mega_epic_uses_openrouter_floor_uncapped_and_sha256_disk_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_payloads: list[dict[str, Any]] = []
    plan_json = json.dumps(_valid_plan_payload(), ensure_ascii=False)

    def fake_urlopen(req: Any, timeout: float = 30.0) -> _FakeHTTPResponse:
        del timeout
        raw_body = req.data.decode("utf-8") if isinstance(req.data, (bytes, bytearray)) else str(req.data)
        captured_payloads.append(json.loads(raw_body))
        response_body = {
            "model": "deepseek/deepseek-v4.1-flash-1214",
            "choices": [{"message": {"content": plan_json}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 90},
        }
        return _FakeHTTPResponse(json.dumps(response_body).encode("utf-8"))

    monkeypatch.setattr(urllib_request, "urlopen", fake_urlopen)

    cache_db = tmp_path / "intel_cache.sqlite"
    client = OpenRouterClient(
        api_key="test-key-not-real",
        cache_path=cache_db,
        cache_enabled=True,
        daily_budget_usd=None,
        auto_provider_routing=True,
        fail_open=False,
    )

    first = plan_mega_epic("Unify OpenRouter floor routing", client=client)
    assert first.gear_used == "S2_deepseek"
    assert validate_mega_epic_plan(first) == []
    assert len(captured_payloads) == 1

    outbound = captured_payloads[0]
    assert outbound.get("provider", {}).get("sort") == "price"
    assert "max_tokens" not in outbound
    reasoning = outbound.get("reasoning")
    assert reasoning is None or reasoning.get("effort") != "none"
    assert client.daily_budget_usd is None
    assert client.usage_summary()["uncapped"] is True

    # Identical call must hit SHA-256 disk cache without a second HTTP transport call.
    second = plan_mega_epic("Unify OpenRouter floor routing", client=client)
    assert second.gear_used == "S2_deepseek"
    assert second.epic_title == first.epic_title
    assert len(captured_payloads) == 1
    assert client.cache_stats()["entries"] == 1
    assert client.cache_stats()["total_hits"] == 1
    assert client.usage_summary()["cache_hits"] == 1

    # Fresh OpenRouterClient pointed at the same SQLite cache DB also gets a disk cache hit.
    fresh_client = OpenRouterClient(
        api_key="test-key-not-real",
        cache_path=cache_db,
        cache_enabled=True,
        daily_budget_usd=None,
        auto_provider_routing=True,
        fail_open=False,
    )
    third = plan_mega_epic("Unify OpenRouter floor routing", client=fresh_client)
    assert third.gear_used == "S2_deepseek"
    assert third.epic_title == first.epic_title
    assert len(captured_payloads) == 1
    assert fresh_client.usage_summary()["cache_hits"] == 1
