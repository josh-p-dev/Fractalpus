"""Deterministic unit tests for Astra Pass-1 receipt surfacing in hooks and org_bus."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, rel_path: str) -> Any:
    module_path = _REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {name} from {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


session_start = _load_module("test_session_start_astra_mod", "hooks/session_start.py")
org_bus = _load_module("test_org_bus_astra_mod", "scripts/org_bus.py")


def _setup_fake_repo(root: Path, branch: str, changed_files: list[str] | None = None) -> Path:
    git_dir = root / ".git"
    git_dir.mkdir(parents=True, exist_ok=True)
    (git_dir / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
    ops_dir = root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    if changed_files is not None:
        (ops_dir / "astra_pass1_status.json").write_text(
            json.dumps({"changed_files": changed_files}),
            encoding="utf-8",
        )
    return ops_dir


def _write_minimal_done(path: Path, extra: dict[str, Any]) -> None:
    deliverable = path.parent / "deliverable.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    deliverable.write_text("# deliverable\n", encoding="utf-8")
    payload: dict[str, Any] = {
        "slot": "L3_test",
        "status": "DONE",
        "conversation_id": "11111111-1111-1111-1111-111111111111",
        "deliverable_path": str(deliverable),
        "completed_utc": "2026-01-01T00:00:00Z",
    }
    payload.update(extra)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_build_astra_pass1_banner_non_docs_without_receipt(tmp_path: Path) -> None:
    _setup_fake_repo(tmp_path, "feat/astra-check", ["scripts/org_bus.py", "README.md"])
    banner = session_start.build_astra_pass1_banner(tmp_path)
    assert "ASTRA PASS-1 REMINDER" in banner
    assert "max_astra_audits_per_pr=1" in banner
    assert "feat/astra-check" in banner


def test_build_astra_pass1_banner_docs_only(tmp_path: Path) -> None:
    _setup_fake_repo(tmp_path, "feat/docs-update", ["README.md", "docs/guide.md"])
    assert session_start.build_astra_pass1_banner(tmp_path) == ""


def test_build_astra_pass1_banner_with_receipt_present(tmp_path: Path) -> None:
    ops_dir = _setup_fake_repo(tmp_path, "feat/astra-audited", ["scripts/org_bus.py"])
    (ops_dir / "astra_pass1_receipt.json").write_text(
        json.dumps({"verdict": "pass"}), encoding="utf-8"
    )
    assert session_start.build_astra_pass1_banner(tmp_path) == ""


def test_build_astra_pass1_banner_on_main_branch(tmp_path: Path) -> None:
    _setup_fake_repo(tmp_path, "main", ["scripts/org_bus.py"])
    assert session_start.build_astra_pass1_banner(tmp_path) == ""


def test_validate_done_sentinel_non_docs_missing_receipt_non_blocking(
    tmp_path: Path,
) -> None:
    done_path = tmp_path / "DONE.json"
    _write_minimal_done(done_path, {"files_changed": ["scripts/org_bus.py"]})
    res = org_bus.validate_done_sentinel(done_path)
    assert res["valid"] is True
    assert res["astra_pass1"]["status"] == "missing_non_blocking"
    assert any("max_astra_audits_per_pr=1" in w for w in res["warnings"])


def test_validate_done_sentinel_non_docs_with_receipt_present(tmp_path: Path) -> None:
    done_path = tmp_path / "DONE.json"
    _write_minimal_done(
        done_path,
        {
            "files_changed": ["scripts/org_bus.py"],
            "astra_pass1_receipt": ".ops/astra_pass1_receipt.json",
        },
    )
    res = org_bus.validate_done_sentinel(done_path)
    assert res["valid"] is True
    assert res["astra_pass1"]["status"] == "present"
    assert not any("astra_pass1" in w for w in res["warnings"])


def test_validate_done_sentinel_docs_only_not_required(tmp_path: Path) -> None:
    done_path = tmp_path / "DONE.json"
    _write_minimal_done(
        done_path,
        {"files_changed": ["README.md", "docs/guide.md"]},
    )
    res = org_bus.validate_done_sentinel(done_path)
    assert res["valid"] is True
    assert res["astra_pass1"]["status"] == "not_required"
    assert not any("astra_pass1" in w for w in res["warnings"])


def test_build_astra_pass1_banner_with_done_dict_and_sniper_meta(tmp_path: Path) -> None:
    ops_dir = _setup_fake_repo(tmp_path, "feat/astra-dict", ["scripts/org_bus.py"])
    done_path = ops_dir / "DONE.json"
    done_path.write_text(
        json.dumps(
            {"astra_pass1": {"verdict": "pass", "meta_path": "sniper_audit.meta.json"}}
        ),
        encoding="utf-8",
    )
    assert session_start.build_astra_pass1_banner(tmp_path) == ""

    done_path.unlink()
    (ops_dir / "sniper_audit.meta.json").write_text("{}", encoding="utf-8")
    assert session_start.build_astra_pass1_banner(tmp_path) == ""


def test_validate_done_sentinel_non_docs_with_astra_pass1_dict(tmp_path: Path) -> None:
    done_path = tmp_path / "DONE.json"
    _write_minimal_done(
        done_path,
        {
            "files_changed": ["scripts/org_bus.py"],
            "astra_pass1": {"verdict": "pass", "meta_path": "sniper_audit.meta.json"},
        },
    )
    res = org_bus.validate_done_sentinel(done_path)
    assert res["valid"] is True
    assert res["astra_pass1"]["status"] == "present"
    assert not any("astra_pass1" in w for w in res["warnings"])
