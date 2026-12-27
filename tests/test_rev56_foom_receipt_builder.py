import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/build_foom_receipt.py"
spec = importlib.util.spec_from_file_location("foom_builder", SCRIPT)
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


def run_builder(tmp_path, *args, success=True):
    md, page = tmp_path / "receipt.md", tmp_path / "scorecard.html"
    result = subprocess.run(
        [
            sys.executable,
            SCRIPT,
            "--strict-privacy",
            "--out-md",
            md,
            "--out-html",
            page,
            *args,
        ],
        cwd=tmp_path,
        capture_output=True,
    )
    if not success:
        assert result.returncode != 0
        assert not md.exists() and not page.exists()
        return
    assert result.returncode == 0, result.stderr
    return md.read_bytes().decode(), page.read_bytes().decode()


def test_pending_and_measured_git(tmp_path):
    md, page = run_builder(tmp_path)
    count = subprocess.check_output(
        ["git", "rev-list", "--count", "--since=2026-12-24T00:00:00Z", "HEAD"],
        cwd=ROOT,
        text=True,
    ).strip()
    for text in (md, page):
        assert "CONFIRMED" not in text
        assert re.search(
            r"#368[^|<]*?(?: \| |</h3><strong>)PENDING / NOT YET MEASURED", text
        )
        assert "Caught Ourselves Lying &" in text
    assert f"2026-12-24T00:00:00Z | {count} |" in md
    assert not re.search(r"<script\b[^>]*\bsrc\s*=", page, re.I)
    assert "<svg" in page
    payload = json.loads(re.search(r'id="receipt">(.*?)</script>', page, re.S)[1])
    shallow_payload = payload | {
        "baseline": builder.PENDING,
        "shallow": True,
        "cards": [card | {"bars": []} for card in payload["cards"]],
    }
    _, shallow_page = builder.render(shallow_payload, builder.OCTOPUS)
    assert "<svg" in shallow_page
    assert run_builder(tmp_path) == (md, page)


def test_receipt_parity(tmp_path):
    art = tmp_path / "octopus"
    art.write_bytes("⠀⣿⠀\r\nFOOM  \r\n".encode())
    args = ["--ascii-file", art]
    for key, data in {
        "releases": {
            "releases": [{"tag_name": "v1.2.3"}, {"tag_name": "v2", "draft": True}],
            "ci_wall_time_seconds": {"before": 121, "after": 0},
        },
        "blood-bench": {
            "hook_latency_ms": {"before": 12.5, "after": 3.2},
            "latency_ms": 500,
            "status": "failed",
            "crate_count": 7,
        },
        "crucible": {
            "passed": False,
            "holdout": {
                "clusters": 24,
                "arms_executed": list("ABCDE"),
                "verdict": "FALSIFIED",
            },
        },
    }.items():
        path = tmp_path / key
        path.write_text(json.dumps(data), encoding="utf-8")
        args.extend([f"--{key}-json", path])
    md, page = run_builder(tmp_path, *args)
    assert md.startswith(art.read_bytes().decode())
    assert "| Releases | 1 |" in md
    assert "| Axis-C consumer gate | FAIL |" in md
    for text in (md, page):
        for value in (
            "v1.2.3",
            "121 s → 0 s",
            "12.5 ms → 3.2 ms",
            "FALSIFIED",
            "failed · 7 crates · 500 ms",
        ):
            assert value in text
    payload = json.loads(re.search(r'id="receipt">(.*?)</script>', page, re.S)[1])
    for card in payload["cards"]:
        assert f"| {card['label']} | {card['value']} |" in md
        assert f"<strong>{card['value']}</strong>" in page


@pytest.mark.parametrize(
    "override",
    [
        {"clusters": 3},
        {"arms_executed": []},
        {"mode": "dry_run"},
        {"confirmatory_valid": False},
        {"effective": 0},
        {"arms": 4},
        {"max_independent_clusters": 3},
    ],
)
def test_pilot_cannot_confirm(override):
    report = dict(clusters=24, arms=5, verdict="CONFIRMED")
    assert builder.holdout_verdict(report) == "CONFIRMED"
    assert builder.holdout_verdict(report | override) == builder.PENDING


@pytest.mark.parametrize(
    "leak",
    [
        "C:\\" + "Users\\alice\\secret",
        "/Use" + "rs/alice",
        "/ho" + "me/alice",
        "ghp_...",
        "github_pat_poison",
        "sk-proj-secret",
        ".ops/captures/private",
        r".ops\captures\private",
        "%2Fhome%2Falice",
        "API_KEY=poison",
        "Bearer secret",
        "local_example_user",
    ],
)
def test_privacy_rail(leak, monkeypatch):
    monkeypatch.setenv("USERNAME", "local_example_user")
    with pytest.raises(ValueError, match="privacy"):
        builder.assert_public_privacy_clean(leak)


@pytest.mark.parametrize("leak", ["C:\\" + "Users\\alice\\secret", "ghp_poison"])
def test_no_partial_publication(tmp_path, leak):
    art = tmp_path / "art.txt"
    art.write_text(leak, encoding="utf-8")
    run_builder(tmp_path, "--ascii-file", art, success=False)


@pytest.mark.parametrize("suffix", ["sh", "ps1"])
def test_reproduction_scripts(suffix):
    path = ROOT / f"scripts/reproduce_foom.{suffix}"
    content = path.read_text(encoding="utf-8")
    for part in ("build_foom_receipt.py", "--verify-native", "--strict-privacy"):
        assert part in content
    if suffix == "sh":
        assert '"$@"' in content and "set -euo pipefail" in content
        git_bash = Path(os.environ.get("ProgramFiles", "")) / "Git/bin/bash.exe"
        shell = str(git_bash) if git_bash.exists() else shutil.which("bash")
        if shell:
            subprocess.run([shell, "-n", path.name], cwd=path.parent, check=True)
    else:
        assert "@args" in content and "exit $LASTEXITCODE" in content
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if shell:
            subprocess.run(
                [
                    shell,
                    "-NoProfile",
                    "-Command",
                    "$e=$null; [void][System.Management.Automation.Language.Parser]::"
                    "ParseFile((Resolve-Path 'reproduce_foom.ps1').Path,[ref]$null,[ref]$e);"
                    "if ($e.Count) {exit 1}",
                ],
                cwd=path.parent,
                check=True,
            )
