"""Behavioral regression tests for Wave 11 monolith surgery and ops hygiene."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import types
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"


def _load_script_module(name: str, path: Path) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. #2025 SSOT check (scripts/jev_adapter.py)
# ---------------------------------------------------------------------------


def test_jev_adapter_default_model_matches_config_loader_ssot() -> None:
    cfg_mod = _load_script_module("config_loader_ssot_test", SCRIPTS_DIR / "config_loader.py")
    jev_mod = _load_script_module("jev_adapter_ssot_test", SCRIPTS_DIR / "jev_adapter.py")

    canonical_model = cfg_mod._FALLBACK_DEFAULTS["jev"]["model"]
    assert canonical_model == "jev-1.16.0"
    assert jev_mod._load_default_jev_model() == canonical_model
    assert jev_mod.DEFAULT_MODEL == canonical_model == "jev-1.16.0"

    # Verify _extract_jev_model_from_config_module prefers MODEL_SLUG_JEV_1_16_0
    # and falls back to _FALLBACK_DEFAULTS["jev"]["model"].
    slug_ns = types.SimpleNamespace(MODEL_SLUG_JEV_1_16_0="jev-test-slug")
    assert jev_mod._extract_jev_model_from_config_module(slug_ns) == "jev-test-slug"
    assert jev_mod._extract_jev_model_from_config_module(cfg_mod) == canonical_model


def test_jev_adapter_standalone_import_does_not_mutate_sys_path() -> None:
    adapter_path = str((SCRIPTS_DIR / "jev_adapter.py").resolve())
    probe = (
        "import importlib.util, json, sys\n"
        "before = list(sys.path)\n"
        f"spec = importlib.util.spec_from_file_location('jev_adapter_standalone', {adapter_path!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules['jev_adapter_standalone'] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "after = list(sys.path)\n"
        "print(json.dumps({'same_path': before == after, 'default_model': mod.DEFAULT_MODEL}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["same_path"] is True, f"sys.path mutated on import of jev_adapter.py"
    assert payload["default_model"] == "jev-1.16.0"


# ---------------------------------------------------------------------------
# 2. fractalpus/bus/rebind.py manifest filter & invalid card guard
# ---------------------------------------------------------------------------


def _make_stub_org_bus(
    *,
    shifts_dir: Path,
    sent_messages: list[tuple[str, str]],
    conv_states: dict[str, str] | None = None,
) -> types.SimpleNamespace:
    from fractalpus.supervisor import cards as sup_cards
    from fractalpus.supervisor.common import _atomic_write_json

    states = conv_states or {}

    def _warn_non_uuid(cid: str, context: str = "") -> str | None:
        return None

    def _resolve_shifts_dir(manifest: dict[str, Any], *, shifts_dir: str = "", repo_root: str = "") -> Path:
        return Path(shifts_dir) if shifts_dir else Path(repo_root) / ".ops" / "shifts"

    def _send_msg(cid: str, text: str) -> dict[str, Any]:
        sent_messages.append((cid, text))
        return {
            "sent": True,
            "transport": "rpc:SendMessage",
            "http_status": 200,
            "fallback_used": False,
            "queued": False,
        }

    def _get_state(cid: str) -> str:
        return states.get(cid, "RUNNING")

    def _enrich(result: Any, receipts: dict[str, Any]) -> Any:
        if isinstance(result, dict):
            result["receipts"] = dict(receipts)
        return result

    return types.SimpleNamespace(
        _warn_non_uuid_cid=_warn_non_uuid,
        _resolve_shifts_dir_for_manifest=_resolve_shifts_dir,
        _check_matching_done_sentinel=lambda _dp, expected_cid="", expected_slot="": (False, "no_done"),
        _is_retired_card=lambda card: bool(card.get("retired")),
        _atomic_write_json=_atomic_write_json,
        _parse_http_status=lambda _s: None,
        _enrich_rebind_receipts=_enrich,
        get_conv_state=_get_state,
        send_conversation_message=_send_msg,
        normalize_bus_level=lambda lvl, default="": str(lvl or default).strip().lower(),
        resolve_project_id=lambda **_kw: "test-proj",
        org_bus_supervisor=sup_cards,
    )


def test_rebind_skips_manifests_and_invalid_cards_and_rebinds_valid_uuid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.bus import rebind as rebind_mod

    old_parent = "11111111-1111-4111-8111-111111111111"
    new_parent = "22222222-2222-4222-8222-222222222222"
    valid_child_cid = "33333333-3333-4333-8333-333333333333"

    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()

    # Manifests that must be skipped untouched.
    m1_path = shifts_dir / "l0_shift14_live_manifest.json"
    m1_bytes = json.dumps(
        {
            "parent_conversation_id": old_parent,
            "conversations": [{"conversation_id": valid_child_cid, "slot": "L1-A"}],
        },
        indent=2,
    ).encode("utf-8")
    m1_path.write_bytes(m1_bytes)

    m2_path = shifts_dir / "wave10_manifest.json"
    m2_bytes = json.dumps(
        {
            "parent_conversation_id": old_parent,
            "conversations": [{"conversation_id": "44444444-4444-4444-8444-444444444444"}],
        },
        indent=2,
    ).encode("utf-8")
    m2_path.write_bytes(m2_bytes)

    # Corrupt JSON and non-UUID card that must be skipped untouched.
    corrupt_path = shifts_dir / "corrupt_card.json"
    corrupt_bytes = b"{not valid json"
    corrupt_path.write_bytes(corrupt_bytes)

    non_uuid_path = shifts_dir / "non_uuid_card.json"
    non_uuid_bytes = json.dumps(
        {
            "conversation_id": "not-a-uuid-slot-name",
            "parent_conversation_id": old_parent,
            "level": "L2",
            "status": "active",
        }
    ).encode("utf-8")
    non_uuid_path.write_bytes(non_uuid_bytes)

    # Valid UUID shift card that MUST be rebound.
    valid_card_path = shifts_dir / f"{valid_child_cid}.json"
    valid_card_path.write_text(
        json.dumps(
            {
                "conversation_id": valid_child_cid,
                "parent_conversation_id": old_parent,
                "level": "L2",
                "slot": "L2-valid",
                "title": "Valid L2 Worker",
                "status": "active",
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    sent_messages: list[tuple[str, str]] = []
    stub_ob = _make_stub_org_bus(
        shifts_dir=shifts_dir,
        sent_messages=sent_messages,
        conv_states={valid_child_cid: "RUNNING"},
    )
    monkeypatch.setattr(rebind_mod, "resolve_org_bus", lambda *_a, **_kw: stub_ob)

    result, rc = rebind_mod.rebind_children(
        from_parent_cid=old_parent,
        new_parent_cid=new_parent,
        shifts_dir=str(shifts_dir),
        dry_run=False,
        no_notify=False,
    )

    assert rc == 0
    assert "l0_shift14_live_manifest.json" in result["skipped_manifests"]
    assert "wave10_manifest.json" in result["skipped_manifests"]

    invalid_files = {entry["file"] for entry in result["skipped_invalid_cards"]}
    assert "corrupt_card.json" in invalid_files
    assert "non_uuid_card.json" in invalid_files

    # Skipped files must be byte-for-byte unchanged on disk.
    assert m1_path.read_bytes() == m1_bytes
    assert m2_path.read_bytes() == m2_bytes
    assert corrupt_path.read_bytes() == corrupt_bytes
    assert non_uuid_path.read_bytes() == non_uuid_bytes

    # Only the valid UUID conversation received a notification.
    sent_cids = [cid for cid, _ in sent_messages]
    assert sent_cids == [valid_child_cid]

    # Valid UUID card parent updated to new_parent.
    updated_card = json.loads(valid_card_path.read_text(encoding="utf-8"))
    assert updated_card["parent_conversation_id"] == new_parent


# ---------------------------------------------------------------------------
# 3. fractalpus/bus/reap_orphans.py --prune-retired-cards
# ---------------------------------------------------------------------------


def test_reap_orphans_prune_retired_cards_dry_run_and_apply(tmp_path: Path) -> None:
    from fractalpus.bus import reap_orphans

    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()

    old_ts = (datetime.now(timezone.utc) - timedelta(hours=72)).isoformat().replace("+00:00", "Z")
    old_epoch = (datetime.now(timezone.utc) - timedelta(hours=72)).timestamp()

    # Stale retired card -> ONLY file eligible for pruning.
    stale_path = shifts_dir / "aaaa1111-1111-4111-8111-111111111111.json"
    stale_path.write_text(
        json.dumps(
            {
                "conversation_id": "aaaa1111-1111-4111-8111-111111111111",
                "level": "L2",
                "status": "retired",
                "retired": True,
                "archived": True,
                "retired_utc": old_ts,
            }
        ),
        encoding="utf-8",
    )
    os.utime(stale_path, (old_epoch, old_epoch))

    # Live active L0, L1, L2, L3 cards -> must remain untouched.
    live_paths: list[Path] = []
    for idx, lvl in enumerate(("L0", "L1", "L2", "L3"), start=1):
        cid = f"bbbb{idx:04d}-2222-4222-8222-22222222222{idx}"
        p = shifts_dir / f"{cid}.json"
        p.write_text(
            json.dumps(
                {
                    "conversation_id": cid,
                    "level": lvl,
                    "status": "active",
                    "retired": False,
                    "archived": False,
                }
            ),
            encoding="utf-8",
        )
        os.utime(p, (old_epoch, old_epoch))
        live_paths.append(p)

    # Manifest JSON -> must remain untouched.
    manifest_path = shifts_dir / "wave11_manifest.json"
    manifest_path.write_text(
        json.dumps({"conversations": [{"conversation_id": "cccc3333-3333-4333-8333-333333333333"}]}),
        encoding="utf-8",
    )
    os.utime(manifest_path, (old_epoch, old_epoch))

    # DONE.json receipt -> must remain untouched.
    done_path = shifts_dir / "DONE.json"
    done_path.write_text(json.dumps({"status": "completed", "retired": True}), encoding="utf-8")
    os.utime(done_path, (old_epoch, old_epoch))

    stub_ob = types.SimpleNamespace(
        _resolve_shifts_dirs=lambda shifts_dir="", repo_root="": [Path(shifts_dir)],
        _apply_conversation_pin=lambda *_a, **_kw: None,
    )

    dry_res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        dry_run=True,
        prune_retired_cards=True,
        max_age_hours=24.0,
        org_bus_mod=stub_ob,
    )
    assert dry_res["ok"] is True
    assert dry_res["dry_run"] is True
    would_prune_names = [Path(rec["file"]).name for rec in dry_res["would_prune_cards"]]
    assert would_prune_names == [stale_path.name]
    assert stale_path.exists()
    assert not (shifts_dir / "archived").exists()

    apply_res = reap_orphans.sweep_orphans(
        shifts_dir=str(shifts_dir),
        dry_run=False,
        prune_retired_cards=True,
        max_age_hours=24.0,
        org_bus_mod=stub_ob,
    )
    assert apply_res["ok"] is True
    assert apply_res["dry_run"] is False
    pruned_names = [Path(rec["file"]).name for rec in apply_res["pruned_cards"]]
    assert pruned_names == [stale_path.name]

    archived_stale = shifts_dir / "archived" / stale_path.name
    assert not stale_path.exists()
    assert archived_stale.is_file()

    # Live cards, manifest, and DONE.json remain in place untouched.
    for p in (*live_paths, manifest_path, done_path):
        assert p.is_file(), f"Protected file was unexpectedly moved: {p}"
        assert not (shifts_dir / "archived" / p.name).exists()


# ---------------------------------------------------------------------------
# 4. fractalpus/architect/__main__.py positional path UX (C1-F3)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_explicit_flag", [False, True])
def test_architect_scan_accepts_positional_and_repo_flag(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    use_explicit_flag: bool,
) -> None:
    from fractalpus.architect import __main__ as architect_main

    (tmp_path / "sample.py").write_text("def hello() -> int:\n    return 1\n", encoding="utf-8")

    if use_explicit_flag:
        rc = architect_main.main(["scan", "--repo", "."])
    else:
        rc = architect_main.main(["scan", "."])
    assert rc == 0

    rc_tmp = architect_main.main(["scan", str(tmp_path)])
    assert rc_tmp == 0
    captured = capsys.readouterr()
    assert captured.out.strip()


# ---------------------------------------------------------------------------
# 5. Lightweight dynamic import / public-symbol sanity checks
# ---------------------------------------------------------------------------


def test_supervisor_and_vitals_facades_expose_callable_public_symbols() -> None:
    import fractalpus.supervisor as sup_pkg
    import fractalpus.vitals as vitals_pkg

    sup_facade = _load_script_module("org_bus_supervisor_sanity", SCRIPTS_DIR / "org_bus_supervisor.py")
    vitals_facade = _load_script_module("org_vitals_sanity", SCRIPTS_DIR / "org_vitals.py")

    assert callable(sup_pkg.rebind_children)
    assert callable(sup_facade.rebind_children)
    assert sup_facade.rebind_children is sup_pkg.rebind_children

    assert callable(vitals_pkg.run_vitals)
    assert callable(vitals_facade.run_vitals)
    assert vitals_facade.run_vitals is vitals_pkg.run_vitals
