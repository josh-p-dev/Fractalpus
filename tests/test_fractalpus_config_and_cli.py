"""Comprehensive test suite for Fractalpus config loading, propagation, CLI, and public repo hygiene."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
HOOKS_DIR = REPO_ROOT / "hooks"

for _p in (str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config_loader  # noqa: E402
import fractalpus_cli  # noqa: E402
import pcp_engine  # noqa: E402
import session_start  # noqa: E402
import shift_staleness_guard  # noqa: E402

# Public hygiene regexes: catch accidental machine-local user paths, credentials, and private keys.
_HYGIENE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("windows_user_path", re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+", re.IGNORECASE)),
    ("macos_user_path", re.compile(r"/Users/[A-Za-z0-9._-]+")),
    ("linux_home_path", re.compile(r"/home/[A-Za-z0-9._-]+")),
    ("openai_like_key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIzaSy[A-Za-z0-9_-]{30,}\b")),
    ("hf_token", re.compile(r"\bhf_[A-Za-z0-9]{20,}\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("rfc1918_ip", re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b")),
)


def _run_cli(*args: str, env_extra: dict[str, str] | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["FRACTALPUS_ROOT"] = str(REPO_ROOT)
    env["PLUGIN_ROOT"] = str(REPO_ROOT)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "fractalpus_cli.py"), *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_default_config_loads_cleanly() -> None:
    cfg = config_loader.load_config(cwd=REPO_ROOT, plugin_root=REPO_ROOT)
    assert isinstance(cfg, dict)
    models = cfg.get("models")
    assert isinstance(models, dict)
    for tier in ("l0", "l1", "l2", "worker", "subagent", "peer_sniper"):
        assert isinstance(models.get(tier), str) and models[tier].strip(), f"missing model tier: {tier}"
    sb = config_loader.resolve_shift_budgets(cwd=REPO_ROOT, cfg=cfg)
    assert sb["yellow_steps"] > 0
    assert sb["red_steps"] > sb["yellow_steps"]
    assert sb["pcp_rotation_compactions"] >= 1
    assert cfg.get("peer_swarms") == []


def test_single_source_config_propagates_to_runtime_modules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "custom_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)

    custom_cfg = {
        "org_name": "AcmeSwarm",
        "models": {
            "l0": "custom-l0-model",
            "l1": "custom-l1-model",
            "l2": "custom-l2-model",
            "worker": "custom-worker-model",
            "subagent": "custom-subagent-model",
            "peer_sniper": "custom-sniper-model",
        },
        "banned_models": {
            "universal_substrings": ["legacy-bad-model"],
            "child_only_substrings": ["custom-l0-model"],
        },
        "shift_budgets": {
            "yellow_steps": 42,
            "red_steps": 84,
            "pcp_rotation_compactions": 3,
            "red_compactions": 6,
        },
    }
    (ops / "fractalpus.json").write_text(json.dumps(custom_cfg, indent=2), encoding="utf-8")

    mission = {
        "status": "active",
        "revision": 1,
        "scope_repo": str(repo),
        "superseded_by": None,
        "authorized_by": "tester",
        "updated_utc": "2026-12-18T00:00:00Z",
    }
    (ops / "MISSION.json").write_text(json.dumps(mission, indent=2), encoding="utf-8")
    (ops / "CURRENT.md").write_text("# Test Board\nAll green.\n", encoding="utf-8")

    monkeypatch.setenv("PLUGIN_ROOT", str(REPO_ROOT))

    # 1. config_loader
    loaded = config_loader.load_config(cwd=repo, plugin_root=REPO_ROOT)
    assert config_loader.resolve_model("l0", cfg=loaded) == "custom-l0-model"
    assert config_loader.resolve_model("l1", cfg=loaded) == "custom-l1-model"
    assert config_loader.resolve_model("l2", cfg=loaded) == "custom-l2-model"
    assert config_loader.resolve_model("worker", cfg=loaded) == "custom-worker-model"
    assert config_loader.is_model_banned("legacy-bad-model", allow_l0=True, cfg=loaded)[0] is True
    assert config_loader.is_model_banned("custom-l0-model", allow_l0=False, cfg=loaded)[0] is True

    # 2. pcp_engine template rendering & config loading
    rendered = config_loader.render_template_vars(
        "L0={{MODEL_L0}} L1={{MODEL_L1}} L2={{MODEL_L2}} W={{MODEL_WORKER}} BAN={{BANNED_MODELS}}",
        cwd=repo,
        cfg=loaded,
    )
    assert "custom-l0-model" in rendered
    assert "custom-l1-model" in rendered
    assert "custom-l2-model" in rendered
    assert "custom-worker-model" in rendered
    assert "legacy-bad-model" in rendered
    pcp_cfg = pcp_engine.load_org_config(repo)
    assert pcp_cfg["models"]["l1"] == "custom-l1-model"

    # 3. session_start hook injection
    inj = session_start.build_session_injection({"cwd": str(repo), "workspacePaths": [str(repo)]})
    assert "injectSteps" in inj
    text = inj["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "ACMESWARM" in text
    assert "custom-l0-model" in text
    assert "custom-l1-model" in text
    assert "custom-l2-model" in text
    assert "custom-worker-model" in text
    assert "legacy-bad-model" in text

    # 4. shift_staleness_guard thresholds
    thresholds = shift_staleness_guard._load_thresholds(str(repo))
    assert thresholds["yellow_steps"] == 42.0
    assert thresholds["red_steps"] == 84.0
    assert thresholds["red_compactions"] == 6.0

    # 5. org_bus (reads config_loader / resolves custom models & enforces custom bans)
    import org_bus  # noqa: E402
    assert org_bus.resolve_default_model("l0", cwd=repo) == "custom-l0-model"
    assert org_bus.resolve_default_model("l1", cwd=repo) == "custom-l1-model"
    assert org_bus.resolve_default_model("l2", cwd=repo) == "custom-l2-model"
    assert org_bus.resolve_default_model("worker", cwd=repo) == "custom-worker-model"
    org_bus.validate_child_model("custom-l1-model", allow_l0=False, cwd=repo)
    with pytest.raises(ValueError):
        org_bus.validate_child_model("legacy-bad-model", allow_l0=True, cwd=repo)


def test_cli_init_adapts_brand_new_repo(tmp_path: Path) -> None:
    new_repo = tmp_path / "fresh_project"
    proc = _run_cli(
        "init",
        str(new_repo),
        "--project",
        "FreshApp",
        "--mission",
        "Build something reliable.",
        "--codex-hooks",
    )
    assert proc.returncode == 0, proc.stderr

    assert (new_repo / ".ops" / "fractalpus.json").is_file()
    assert (new_repo / ".ops" / "MISSION.json").is_file()
    assert (new_repo / ".ops" / "CURRENT.md").is_file()
    assert (new_repo / "AGENTS.md").is_file()
    assert (new_repo / ".codex" / "hooks.json").is_file()
    assert (new_repo / ".codex" / "run_hook.py").is_file()

    # Verify stamped MISSION.json passes fail-closed session_start validation!
    mission = json.loads((new_repo / ".ops" / "MISSION.json").read_text(encoding="utf-8"))
    ok, reason = pcp_engine.validate_mission_authority(mission, new_repo)
    assert ok is True, f"MISSION.json failed validation: {reason}"

    # Verify session_start injects the new repo's mission & board
    inj = session_start.build_session_injection({"cwd": str(new_repo), "workspacePaths": [str(new_repo)]})
    msg = inj["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "FreshApp" in msg
    assert "Build something reliable." in msg


def test_cli_models_set_updates_atomically(tmp_path: Path) -> None:
    repo = tmp_path / "models_repo"
    init_proc = _run_cli("init", str(repo))
    assert init_proc.returncode == 0, init_proc.stderr

    cfg_path = repo / ".ops" / "fractalpus.json"
    before = json.loads(cfg_path.read_text(encoding="utf-8"))
    orig_shift_budgets = before["shift_budgets"]

    set_proc = _run_cli(
        "models",
        "set",
        "--repo",
        str(repo),
        "--l0",
        "model-alpha-high",
        "--l1",
        "model-alpha-med",
        "--l2",
        "model-beta-high",
        "--worker",
        "model-beta-med",
        "--ban",
        "deprecated-x,deprecated-y",
    )
    assert set_proc.returncode == 0, set_proc.stderr

    after = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert after["models"]["l0"] == "model-alpha-high"
    assert after["models"]["l1"] == "model-alpha-med"
    assert after["models"]["l2"] == "model-beta-high"
    assert after["models"]["worker"] == "model-beta-med"
    assert after["banned_models"]["universal_substrings"] == ["deprecated-x", "deprecated-y"]
    # Unrelated keys preserved
    assert after["shift_budgets"] == orig_shift_budgets

    # Confirm no leftover .tmp files
    tmp_leftovers = list((repo / ".ops").glob("*.tmp"))
    assert tmp_leftovers == []


def test_cli_preset_list_and_apply(tmp_path: Path) -> None:
    list_proc = _run_cli("preset", "--list")
    assert list_proc.returncode == 0, list_proc.stderr
    assert "balanced" in list_proc.stdout
    assert "budget-fast" in list_proc.stdout
    assert "frontier-heavy" in list_proc.stdout

    for preset_name in ("balanced", "budget-fast", "frontier-heavy"):
        repo = tmp_path / f"preset_repo_{preset_name}"
        init_proc = _run_cli("init", str(repo))
        assert init_proc.returncode == 0, init_proc.stderr

        apply_proc = _run_cli("preset", preset_name, "--repo", str(repo))
        assert apply_proc.returncode == 0, apply_proc.stderr

        cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
        assert isinstance(cfg.get("models"), dict) and cfg["models"].get("worker")
        assert isinstance(cfg.get("banned_models"), dict)
        assert isinstance(cfg["banned_models"].get("universal_substrings"), list)
        assert isinstance(cfg["banned_models"].get("child_only_substrings"), list)

        # Ensure config_loader reads the applied preset without crashing!
        loaded = config_loader.load_config(cwd=repo, plugin_root=REPO_ROOT)
        banned = config_loader.resolve_banned_substrings(allow_l0=True, cfg=loaded)
        assert isinstance(banned, tuple)
        assert config_loader.is_model_banned("carbon-test", allow_l0=True, cfg=loaded)[0] is True


def test_cli_doctor_json(tmp_path: Path) -> None:
    repo = tmp_path / "doc_repo"
    assert _run_cli("init", str(repo)).returncode == 0
    proc = _run_cli("doctor", "--repo", str(repo), "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    names = {c["name"] for c in data["checks"]}
    assert {"plugin_config", "repo_config", "git", "hooks_json"} <= names


def test_public_repo_hygiene_scanner() -> None:
    skip_dirs = {".git", "__pycache__", ".pytest_cache", ".venv"}
    text_exts = {
        ".py",
        ".json",
        ".md",
        ".tmpl",
        ".toml",
        ".svg",
        ".txt",
        ".yaml",
        ".yml",
        ".sh",
        ".ps1",
        ".cfg",
        ".ini",
    }
    this_file = Path(__file__).resolve()
    hits: list[str] = []
    for path in sorted(REPO_ROOT.rglob("*")):
        if not path.is_file():
            continue
        if path.resolve() == this_file:
            continue
        if any(part in skip_dirs for part in path.parts):
            continue
        if path.name.startswith(".") and path.name != ".gitignore":
            continue
        if path.suffix.lower() not in text_exts and path.name not in {"LICENSE", ".gitignore"}:
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = path.relative_to(REPO_ROOT)
        for label, pat in _HYGIENE_PATTERNS:
            for match in pat.finditer(content):
                line_no = content.count("\n", 0, match.start()) + 1
                hits.append(f"{rel}:{line_no}: matched {label}")
    assert hits == [], "Public repo hygiene scanner found issues:\n" + "\n".join(hits)
