"""P0 Security Tests (#5947): MCP federation_publish & CLI depot/federation-hub consent lock."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from fractalpus.commands.depot_cmd import cmd_depot
from fractalpus.commands.federation_hub_cmd import cmd_federation_hub
from fractalpus.mcp_server.federation_tools import call_federation_tool
from fractalpus.mcp_server.tools import MCPToolError


def _canonical_sha256(obj: dict[str, Any]) -> str:
    canonical = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _valid_receipt(source_repo_name: str, target_repo: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_repo_name": source_repo_name,
        "target_repo": target_repo,
        "pack_sha256": _canonical_sha256(payload),
        "preview_shown": True,
        "bucket_a_redacted": True,
        "typed_phrase": f"I CONSENT TO SHARE SMARTSCRIPTS FROM {source_repo_name} TO {target_repo}",
    }


class TestMcpFederationPublishConsentLock:
    def test_blocks_unconsented_publish(self, tmp_path: Path) -> None:
        with pytest.raises(MCPToolError, match="consent receipt"):
            call_federation_tool(
                "federation_publish",
                {
                    "upstream_repo": "demo-repo",
                    "topic": "#smartscript",
                    "payload": {"name": "pack-1"},
                },
                repo_root=tmp_path,
            )

    @pytest.mark.parametrize("bypass_key", ["federation_opt_in", "yes", "force", "auto_approve", "skip_consent"])
    def test_blocks_bypass_flags(self, tmp_path: Path, bypass_key: str) -> None:
        payload = {"name": "pack-1"}
        with pytest.raises(MCPToolError, match="forbidden"):
            call_federation_tool(
                "federation_publish",
                {
                    "upstream_repo": "demo-repo",
                    "topic": "#smartscript",
                    "payload": payload,
                    bypass_key: True,
                    "consent_receipt": _valid_receipt("demo-repo", "Smartscript-Depot", payload),
                },
                repo_root=tmp_path,
            )

    def test_blocks_wrong_source_repo(self, tmp_path: Path) -> None:
        payload = {"name": "pack-1"}
        receipt = _valid_receipt("other-repo", "Smartscript-Depot", payload)
        with pytest.raises(MCPToolError, match="source_repo_name"):
            call_federation_tool(
                "federation_publish",
                {
                    "upstream_repo": "demo-repo",
                    "topic": "#smartscript",
                    "payload": payload,
                    "target_repo": "Smartscript-Depot",
                    "consent_receipt": receipt,
                },
                repo_root=tmp_path,
            )

    def test_blocks_mismatched_sha256(self, tmp_path: Path) -> None:
        payload = {"name": "pack-1"}
        receipt = _valid_receipt("demo-repo", "Smartscript-Depot", {"name": "tampered"})
        with pytest.raises(MCPToolError, match="pack_sha256"):
            call_federation_tool(
                "federation_publish",
                {
                    "upstream_repo": "demo-repo",
                    "topic": "#smartscript",
                    "payload": payload,
                    "target_repo": "Smartscript-Depot",
                    "consent_receipt": receipt,
                },
                repo_root=tmp_path,
            )

    @pytest.mark.parametrize("flag", ["preview_shown", "bucket_a_redacted"])
    def test_blocks_missing_preview_or_redaction(self, tmp_path: Path, flag: str) -> None:
        payload = {"name": "pack-1"}
        receipt = _valid_receipt("demo-repo", "Smartscript-Depot", payload)
        receipt[flag] = False
        with pytest.raises(MCPToolError, match=flag):
            call_federation_tool(
                "federation_publish",
                {
                    "upstream_repo": "demo-repo",
                    "topic": "#smartscript",
                    "payload": payload,
                    "target_repo": "Smartscript-Depot",
                    "consent_receipt": receipt,
                },
                repo_root=tmp_path,
            )

    def test_blocks_bucket_a_win_path_and_secret(self, tmp_path: Path) -> None:
        win_path = "C:" + "\\" + "Users" + "\\" + "alice" + "\\" + "secret.txt"
        payload_win = {"note": win_path}
        with pytest.raises(MCPToolError, match="Bucket-A"):
            call_federation_tool(
                "federation_publish",
                {
                    "upstream_repo": "demo-repo",
                    "topic": "#smartscript",
                    "payload": payload_win,
                    "target_repo": "Smartscript-Depot",
                    "consent_receipt": _valid_receipt("demo-repo", "Smartscript-Depot", payload_win),
                },
                repo_root=tmp_path,
            )

        fake_key = "sk-" + "a" * 24
        payload_key = {"token": fake_key}
        with pytest.raises(MCPToolError, match="Bucket-A"):
            call_federation_tool(
                "federation_publish",
                {
                    "upstream_repo": "demo-repo",
                    "topic": "#smartscript",
                    "payload": payload_key,
                    "target_repo": "Smartscript-Depot",
                    "consent_receipt": _valid_receipt("demo-repo", "Smartscript-Depot", payload_key),
                },
                repo_root=tmp_path,
            )

    def test_allows_valid_verbatim_receipt(self, tmp_path: Path) -> None:
        payload = {"name": "pack-clean", "version": "1.0.0"}
        receipt = _valid_receipt("demo-repo", "Smartscript-Depot", payload)
        with patch(
            "fractalpus.comms.federation.publish_federated_event",
            return_value={"ok": True, "published": True},
        ) as mock_pub:
            res = call_federation_tool(
                "federation_publish",
                {
                    "upstream_repo": "demo-repo",
                    "topic": "#smartscript",
                    "payload": payload,
                    "target_repo": "Smartscript-Depot",
                    "consent_receipt": receipt,
                },
                repo_root=tmp_path,
            )
        assert res["ok"] is True
        mock_pub.assert_called_once()


class TestFederationHubCliConsentLock:
    def _base_args(self, repo_dir: Path, **overrides: Any) -> argparse.Namespace:
        defaults: dict[str, Any] = {
            "hub_action": "publish",
            "hub_dir": str(repo_dir / "hub"),
            "signing_key": None,
            "json": True,
            "repo": str(repo_dir),
            "pack_file": None,
            "kind": "smartscript",
            "name": "demo-pack",
            "summary": "Demo",
            "payload_json": '{"hello": "world"}',
            "tags": "demo",
            "strict_no_redact": False,
            "target_repo": "Smartscript-Depot",
            "consent_receipt": None,
        }
        defaults.update(overrides)
        return argparse.Namespace(**defaults)

    def test_blocks_unconsented_publish(self, tmp_path: Path) -> None:
        repo_dir = tmp_path / "source-repo"
        repo_dir.mkdir()
        args = self._base_args(repo_dir)
        with patch("fractalpus.commands.federation_hub_cmd.CrossRepoCompoundingHub") as mock_cls:
            rc = cmd_federation_hub(args)
            assert rc == 1
            mock_cls.return_value.publish_pack.assert_not_called()

    def test_blocks_bypass_flag(self, tmp_path: Path) -> None:
        repo_dir = tmp_path / "source-repo"
        repo_dir.mkdir()
        args = self._base_args(repo_dir, force=True)
        with patch("fractalpus.commands.federation_hub_cmd.CrossRepoCompoundingHub") as mock_cls:
            rc = cmd_federation_hub(args)
            assert rc == 1
            mock_cls.return_value.publish_pack.assert_not_called()

    def test_allows_valid_receipt(self, tmp_path: Path) -> None:
        repo_dir = tmp_path / "source-repo"
        repo_dir.mkdir()
        pack_input = {
            "kind": "smartscript",
            "name": "demo-pack",
            "summary": "Demo",
            "payload": {"hello": "world"},
            "tags": ["demo"],
        }
        receipt = _valid_receipt("source-repo", "Smartscript-Depot", pack_input)
        args = self._base_args(repo_dir, consent_receipt=json.dumps(receipt))
        fake_receipt = MagicMock()
        fake_receipt.to_dict.return_value = {"ok": True, "pack_id": "p1"}
        with patch("fractalpus.commands.federation_hub_cmd.CrossRepoCompoundingHub") as mock_cls:
            mock_cls.return_value.publish_pack.return_value = fake_receipt
            rc = cmd_federation_hub(args)
            assert rc == 0
            mock_cls.return_value.publish_pack.assert_called_once()


class TestDepotCliConsentLock:
    @pytest.mark.parametrize("action", ["publish", "contribute", "upload", "share", "sync", "push"])
    def test_blocks_outbound_depot_actions(self, action: str) -> None:
        args = argparse.Namespace(depot_command=action, json=True)
        assert cmd_depot(args) == 1

    @pytest.mark.parametrize("flag", ["yes", "force", "auto_approve", "federation_opt_in"])
    def test_blocks_bypass_flags_on_depot(self, flag: str) -> None:
        args = argparse.Namespace(depot_command="status", json=True, **{flag: True})
        assert cmd_depot(args) == 1
