"""On-disk regressions for Octopus MCP containment and credential rejection."""

from pathlib import Path

import pytest

from fractalpus.mcp_server.octopus_mesh_tools import call_octopus_mesh_tool
from fractalpus.mcp_server.tools import MCPToolError


@pytest.mark.parametrize(
    "tool,wrapper,field,directory,options",
    [
        ("arena_eval", "eval_spec", "state_dir", "arena", {}),
        ("live_probes", "probe_spec", "ops_dir", "probes", {"skip_live": True, "lightweight": True}),
    ],
)
@pytest.mark.parametrize("wrapped", [True, False])
def test_relative_writes_stay_under_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool, wrapper, field, directory, options, wrapped
):
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    spec = {field: directory, **options}
    args = {wrapper: spec} if wrapped else spec
    call_octopus_mesh_tool("octopus_" + tool, args, repo_root=root)
    assert (root / directory).is_dir()
    assert not (outside / directory).exists()
    assert spec[field] == directory


@pytest.mark.parametrize("alias", ["gh_actions", "github_actions", "ci_event"])
@pytest.mark.parametrize("wrapped", [True, False])
def test_ci_paths_block_secret_overwrite(tmp_path: Path, alias, wrapped):
    protected = tmp_path / ".env"
    protected.write_text("untouched", encoding="utf-8")
    spec = {alias: {"write": True, "out_path": ".env"}}
    args = {"event_spec": spec} if wrapped else spec
    with pytest.raises(MCPToolError, match="Hard Privacy Rail"):
        call_octopus_mesh_tool("octopus_wire_dispatch", args, repo_root=tmp_path)
    assert protected.read_text(encoding="utf-8") == "untouched"
    assert not (tmp_path / ".ops").exists()


def test_ci_alias_conflicts_fail_closed_and_safe_alias_still_writes(tmp_path: Path):
    args = {"github_actions": {"write": True, "out_path": "ci/guard.yml"}}
    with pytest.raises(MCPToolError, match="only one CI event"):
        call_octopus_mesh_tool(
            "octopus_wire_dispatch", {**args, "ci_event": {"write": False}}, repo_root=tmp_path
        )
    workflow = tmp_path / "ci" / "guard.yml"
    assert not workflow.exists()
    result = call_octopus_mesh_tool("octopus_wire_dispatch", args, repo_root=tmp_path)
    assert result["gh_bridge_result"]["validation"]["valid"] is True
    assert "fractalpus-guard:" in workflow.read_text(encoding="utf-8")


def test_outer_dry_run_overrides_nested_write(tmp_path: Path):
    args = {
        "dry_run": True,
        "event_spec": {
            "dry_run": False, "state_delta": {"status": "merged"},
            "gh_actions": {"write": True, "out_path": "ci.yml"},
        },
    }
    result = call_octopus_mesh_tool("octopus_wire_dispatch", args, repo_root=tmp_path)
    assert result["roundtrip_verified"] is True
    assert result["gh_bridge_result"]["written_result"] is None
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "tool,wrapper,required",
    [
        ("route_task", "task_spec", {}),
        ("wire_dispatch", "event_spec", {}),
        ("quorum_decide", "proposal", {"votes": []}),
        ("arena_eval", "eval_spec", {}),
        ("polyglot_onboard", "options", {"target_repo": "."}),
        ("live_probes", "probe_spec", {}),
    ],
)
@pytest.mark.parametrize("field", ["api_key", "accessToken"])
def test_credential_keys_never_reach_any_organ(tmp_path: Path, tool, wrapper, required, field):
    sentinel = "discard-me-493"
    args = {**required, wrapper: {field: sentinel}}
    with pytest.raises(MCPToolError, match="Hard Privacy Rail") as denied:
        call_octopus_mesh_tool("octopus_" + tool, args, repo_root=tmp_path)
    assert sentinel not in str(denied.value)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("prefix", ["Bearer ", "token=", "sk-", "ghp_"])
def test_secrets_in_proposal_ids_and_votes_are_not_echoed(tmp_path: Path, prefix):
    sentinel = prefix + "x" * 36
    for args in (
        {"proposal": {"proposal_id": "review-" + sentinel}, "votes": []},
        {"proposal": {"proposal_id": "review"}, "votes": [{"rationale": sentinel}]},
    ):
        with pytest.raises(MCPToolError, match="Hard Privacy Rail") as denied:
            call_octopus_mesh_tool("octopus_quorum_decide", args, repo_root=tmp_path)
        assert sentinel not in str(denied.value)
        assert not list(tmp_path.iterdir())
