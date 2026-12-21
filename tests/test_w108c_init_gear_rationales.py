"""Targeted tests verifying `init --auto` gear rationales match generated model arrays (#1292)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parent.parent


def test_init_auto_gear_rationales_match_model_arrays(tmp_path: Path) -> None:
    target = tmp_path / "cold-repo"
    target.mkdir()
    (target / "README.md").write_text("# Cold Repo\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "fractalpus_cli.py"), "init", "--auto", str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"init --auto failed: {proc.stdout}\n{proc.stderr}"

    cfg_path = target / ".ops" / "fractalpus.json"
    assert cfg_path.is_file()
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    gears = cfg["gears"]

    stale_phrases = (
        "L0/L1 on helium-medium",
        "upper bucket on L1/L2",
        "Max capability",
    )

    for gear_name in ("eco", "cruise", "high", "overdrive"):
        gdef = gears[gear_name]
        models = gdef["models"]
        rationale = gdef["rationale"]
        assert isinstance(rationale, str) and rationale.strip()

        for phrase in stale_phrases:
            assert phrase not in rationale, f"{gear_name} rationale still contains stale phrase {phrase!r}: {rationale}"

        # Effective primary model for each tier must match rationale text
        l0_model = models["l0"][0]
        child_models = {models[t][0] for t in ("l1", "l2", "l3", "worker")}
        sniper_model = models["peer_sniper"][0]

        assert l0_model in rationale, f"{gear_name} rationale missing l0 model {l0_model!r}: {rationale}"
        for cm in child_models:
            assert cm in rationale, f"{gear_name} rationale missing child model {cm!r}: {rationale}"
        assert sniper_model in rationale, f"{gear_name} rationale missing peer_sniper model {sniper_model!r}: {rationale}"
