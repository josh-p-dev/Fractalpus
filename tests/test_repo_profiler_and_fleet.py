"""Tests for Wave 2 repository profiling, fleet management, packaging, config & docs."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import config_loader  # noqa: E402

try:
    import tomllib as _tomllib  # Python 3.11+
except ModuleNotFoundError:  # Python 3.10 fallback
    _tomllib = None


# === SECTION: L2-C (Packaging, Config & Docs) ===


class TestPackagingAndConfig:
    """Validate PEP 639 packaging, data-files bundling, config defaults, role_overrides, and docs."""

    def test_pyproject_spdx_license_and_data_files(self) -> None:
        pyproject_path = REPO_ROOT / "pyproject.toml"
        text = pyproject_path.read_text(encoding="utf-8")

        if _tomllib is not None:
            data = _tomllib.loads(text)
            assert data["build-system"]["requires"] == ["setuptools>=77.0.3", "wheel"]
            project = data["project"]
            assert project["license"] == "MIT"
            assert project["license-files"] == ["LICENSE"]
            assert "License :: OSI Approved :: MIT License" not in project.get("classifiers", [])
            plugin = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
            assert project["version"] == plugin["version"]

            data_files = data["tool"]["setuptools"]["data-files"]
            assert isinstance(data_files, dict)
            root_entries = data_files.get("share/fractalpus", [])
            for required_root in (
                "plugin.json",
                "fractalpus.config.json",
                "fractalpus.config.schema.json",
                "hooks.json",
            ):
                assert required_root in root_entries, f"Missing {required_root} in share/fractalpus"

            all_targets = "\n".join(data_files.keys())
            for required_dir in ("pcp", "rules", "skills", "templates", "examples"):
                assert f"share/fractalpus/{required_dir}" in all_targets, (
                    f"Missing share/fractalpus/{required_dir} in [tool.setuptools.data-files]"
                )
        else:
            assert 'requires = ["setuptools>=77.0.3", "wheel"]' in text
            assert 'license = "MIT"' in text
            assert 'license-files = ["LICENSE"]' in text
            assert "License :: OSI Approved :: MIT License" not in text
            assert "[tool.setuptools.data-files]" in text
            for required in (
                "plugin.json",
                "fractalpus.config.json",
                "fractalpus.config.schema.json",
                "hooks.json",
                "share/fractalpus/pcp",
                "share/fractalpus/rules",
                "share/fractalpus/skills",
                "share/fractalpus/templates",
                "share/fractalpus/examples",
            ):
                assert required in text, f"Missing {required!r} in pyproject.toml"

    def test_config_and_presets_include_wave2_defaults(self) -> None:
        schema = json.loads((REPO_ROOT / "fractalpus.config.schema.json").read_text(encoding="utf-8"))
        assert "role_overrides" in schema["properties"]["models"]["properties"]
        for section in ("planning", "routing", "chief_of_staff"):
            assert section in schema["properties"], f"Missing {section!r} in schema"
            assert schema["properties"][section]["additionalProperties"] is False

        config_files = [
            REPO_ROOT / "fractalpus.config.json",
            *sorted((REPO_ROOT / "examples").glob("preset-*.json")),
        ]
        assert len(config_files) == 4, config_files

        for path in config_files:
            cfg = json.loads(path.read_text(encoding="utf-8"))
            role_overrides = cfg["models"].get("role_overrides")
            assert isinstance(role_overrides, dict) and role_overrides, f"Missing role_overrides in {path.name}"
            for role in ("chief_of_staff", "researcher", "skeptic", "verifier"):
                assert isinstance(role_overrides.get(role), str) and role_overrides[role].strip(), (
                    f"Missing role_overrides[{role!r}] in {path.name}"
                )

            assert isinstance(cfg.get("planning"), dict), f"Missing planning in {path.name}"
            assert "enabled" in cfg["planning"]
            assert "auto_research_before_plan" in cfg["planning"]
            assert "require_issue_plan" in cfg["planning"]
            assert cfg["planning"]["default_max_l2_per_l1"] >= 1

            assert isinstance(cfg.get("routing"), dict), f"Missing routing in {path.name}"
            assert cfg["routing"]["mode"] in ("balanced", "budget-fast", "frontier-heavy")
            assert isinstance(cfg["routing"]["allow_fallback"], bool)
            assert isinstance(cfg["routing"]["respect_role_overrides"], bool)

            assert isinstance(cfg.get("chief_of_staff"), dict), f"Missing chief_of_staff in {path.name}"
            assert cfg["chief_of_staff"]["role"] == "chief_of_staff"
            assert isinstance(cfg["chief_of_staff"]["default_model_tier"], str)
            assert "L1" in cfg["chief_of_staff"]["allow_at_levels"]

    def test_resolve_model_role_override_and_bans(self) -> None:
        cfg = {
            "models": {
                "l0": "gemini-4-neon-high",
                "l1": "gemini-4-neon-medium",
                "l2": "gemini-helium-high",
                "worker": "gemini-helium-medium",
                "subagent": "gemini-helium-medium",
                "aliases": {"cheap": "gemini-helium-low"},
                "role_overrides": {
                    "chief_of_staff": "worker",
                    "researcher": "cheap",
                    "banned_child": "gemini-4-neon-high",
                    "banned_univ": "claude-sonnet",
                },
            },
            "banned_models": {
                "universal_substrings": ["claude", "carbon", "flash-lite"],
                "child_only_substrings": ["neon-high"],
            },
            "routing": {
                "mode": "balanced",
                "allow_fallback": True,
                "respect_role_overrides": True,
            },
        }

        # Tier alias resolves cleanly to worker tier
        assert config_loader.resolve_model("l1", role="chief_of_staff", cfg=cfg) == "gemini-helium-medium"
        # Model alias resolves cleanly
        assert config_loader.resolve_model("l1", role="researcher", cfg=cfg) == "gemini-helium-low"
        # Explicit model always wins over role_overrides
        assert (
            config_loader.resolve_model("l1", explicit="gemini-helium-high", role="chief_of_staff", cfg=cfg)
            == "gemini-helium-high"
        )
        # Child-banned role override is rejected below L0, falling back to tier model
        assert config_loader.resolve_model("l1", role="banned_child", cfg=cfg) == "gemini-4-neon-medium"
        # Universally banned role override is rejected even at L0
        assert config_loader.resolve_model("l0", role="banned_univ", cfg=cfg) == "gemini-4-neon-high"
        # Backward-compatible callers without role continue to return tier model
        assert config_loader.resolve_model("l1", cfg=cfg) == "gemini-4-neon-medium"
        # Respect routing.respect_role_overrides = False
        cfg_no_override = json.loads(json.dumps(cfg))
        cfg_no_override["routing"]["respect_role_overrides"] = False
        assert (
            config_loader.resolve_model("l1", role="chief_of_staff", cfg=cfg_no_override)
            == "gemini-4-neon-medium"
        )

    def test_resolve_plugin_root_env_and_wheel_fallback(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("FRACTALPUS_ROOT", raising=False)
        monkeypatch.delenv("PLUGIN_ROOT", raising=False)

        # FRACTALPUS_ROOT takes precedence over PLUGIN_ROOT
        fr_root = tmp_path / "fr_root"
        fr_root.mkdir()
        (fr_root / "fractalpus.config.json").write_text("{}", encoding="utf-8")
        pr_root = tmp_path / "pr_root"
        pr_root.mkdir()
        (pr_root / "fractalpus.config.json").write_text("{}", encoding="utf-8")

        monkeypatch.setenv("FRACTALPUS_ROOT", str(fr_root))
        monkeypatch.setenv("PLUGIN_ROOT", str(pr_root))
        assert config_loader.resolve_plugin_root() == fr_root

        # Simulate wheel install where __file__ parent has no config/pcp markers
        monkeypatch.delenv("FRACTALPUS_ROOT", raising=False)
        monkeypatch.delenv("PLUGIN_ROOT", raising=False)
        fake_site = tmp_path / "site-packages" / "scripts" / "config_loader.py"
        fake_site.parent.mkdir(parents=True)
        fake_site.write_text("", encoding="utf-8")
        fake_prefix = tmp_path / "venv"
        wheel_share = fake_prefix / "share" / "fractalpus"
        (wheel_share / "pcp").mkdir(parents=True)

        monkeypatch.setattr(config_loader, "__file__", str(fake_site))
        monkeypatch.setattr(sys, "prefix", str(fake_prefix))
        assert config_loader.resolve_plugin_root() == wheel_share

    def test_docs_synced_with_wave2_terms_and_topology_lock(self) -> None:
        required_terms = (
            "init --auto",
            "upgrade --all-repos",
            "fleet",
            "chief_of_staff",
            "role_overrides",
            "rsi_metrics.py",
            "apply-plan",
            "close-wave",
            "rotate-shift",
            "/ops-delegate",
            "6-layer",
            "fractalpus.local.json",
            "L2 ONLY",
        )
        for doc_name in ("README.md", "llms.txt", "docs/AGENT-SETUP.md"):
            content = (REPO_ROOT / doc_name).read_text(encoding="utf-8")
            low = content.lower()
            assert "4-layer" not in low, f"Stale '4-layer' reference remains in {doc_name}"
            for term in required_terms:
                assert term.lower() in low, f"Missing {term!r} in {doc_name}"
            assert "rsi ethos" in low, f"Missing RSI Ethos reference in {doc_name}"

        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        assert "@grok" not in readme.lower()
        for line in (
            "Friction is a gift.",
            "Hone autonomic reflex.",
            "Improve through the work.",
            "Channel the water.",
            "Up hill is the only way.",
            "Physics, not wishes.",
            "Signal-to-noisemaxx.",
            "Snoop does not roll his own joints.",
            "There's a guy for that.",
            "Go deep, go wide. Do.",
            "Reduce, Reuse, Recycle.",
            "Take the wheel and drive.",
        ):
            assert line in readme, f"Missing RSI Ethos line in README.md: {line!r}"
