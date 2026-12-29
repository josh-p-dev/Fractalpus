"""Exercise real child processes, report publication, ledger writes and release gating."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import textwrap
import zipfile

import pytest

from fractalpus._paths import load_plugin_script
from fractalpus.astra_pool import AstraMissionSpec, dispatcher, run_astra_pool, validate_disjoint_missions
from fractalpus.cli import main
from fractalpus.smartscripts.dag import resolve_adaptive_concurrency

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def codex(tmp_path, monkeypatch):
    """Swap only the Codex executable for a child that speaks its stdin/-o protocol."""
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no-user-config.json"))
    monkeypatch.setenv("CODEX_CLI_PATH", sys.executable)
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "child.py"
    script.write_text("""
import json, sys, time
from pathlib import Path

prompt = sys.stdin.buffer.read().decode()
assert sys.argv[1] == 'exec' and sys.argv[-1] == '-'
out = Path(sys.argv[sys.argv.index('-o') + 1])
if prompt.startswith('meet '):
    Path(prompt.split()[1] + '.ready').touch()
    deadline = time.monotonic() + 10
    while len(list(Path.cwd().glob('*.ready'))) < 2:
        assert time.monotonic() < deadline, 'other child never started'
        time.sleep(.01)
if prompt == 'timeout':
    time.sleep(60)
if prompt != 'empty':
    out.write_text(json.dumps(dict(prompt=prompt, argv=sys.argv[1:])), encoding='utf-8')
if prompt == 'limit':
    sys.exit('HTTP 429 Too Many Requests')
if prompt == 'fail':
    sys.exit(3)
""", encoding="utf-8")
    popen = subprocess.Popen

    def launch(argv, *args, **kwargs):
        if Path(argv[0]).resolve() == Path(sys.executable).resolve() and argv[1] == "exec":
            argv = [sys.executable, "-B", str(script), *argv[1:]]
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch)
    return tmp_path


def _events(root):
    path = root / ".ops/capability_ledger.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _job(slot, prompt="inspect", **kwargs):
    return AstraMissionSpec(slot, "audit", ".", prompt, **kwargs)


@pytest.mark.parametrize("left,right", [
    ("src/**", "src/sub/file.py"), ("src", "src/main.rs"),
    (r".\SRC\A.py", "src/./a.py"), ("src/a*.py", "src/*b.py"),
    ("src/**/a?.py", "src/a1.py"), ("docs/[ab]*.md", "docs/b*.md"),
])
def test_preflight_rejects_overlapping_future_files(codex, left, right):
    jobs = [_job("a", owned_globs=[left]), _job("b", owned_globs=[right])]
    with pytest.raises(ValueError, match="overlap"):
        run_astra_pool(jobs, repo_root=codex)
    assert not (codex / ".ops").exists()


def test_fail_closed_writes_and_report_aliases(codex):
    job = AstraMissionSpec("one", "challenger", ".", "fix", owned_globs=["src/a/**"])
    validate_disjoint_missions([job, _job("two", owned_globs=["src/ab/**"])])
    for invalid in ([], ["../escape"], [""], "not-an-array", ["/abs"]):
        with pytest.raises(ValueError):
            validate_disjoint_missions([replace(job, owned_globs=invalid)])
    for second in (_job("ONE"), _job("two", output_path="src/a/log"),
                   _job("two", output_path=codex / ".ops/astra_pool/one.md"),
                   _job("two", output_path=".ops/capability_ledger.jsonl")):
        with pytest.raises(ValueError):
            run_astra_pool([job, second], repo_root=codex)
    assert not (codex / ".ops").exists()


def test_nested_working_directories_cannot_alias(codex):
    (codex / "src").mkdir()
    outer = _job("one", owned_globs=["src/pkg/a*.py"])
    inner = replace(_job("two", owned_globs=["pkg/*b.py"]), cwd="src")
    with pytest.raises(ValueError, match="overlap"):
        run_astra_pool([outer, inner], repo_root=codex)
    assert not (codex / ".ops").exists()


def test_parallel_children_and_linked_atomic_receipts(codex, monkeypatch):
    monkeypatch.setattr(dispatcher, "resolve_adaptive_concurrency",
                        lambda: {"effective_concurrency": 2})
    report = run_astra_pool([_job("a", "meet a"), _job("b", "meet b")], repo_root=codex)
    assert report["ok"], report
    assert [m["slot"] for m in report["missions"]] == ["a", "b"]
    events = _events(codex)
    assert len(events) == 4
    for m in report["missions"]:
        invoked, effective = [e for e in events if e["execution_id"] == m["execution_id"]]
        assert (invoked["state"], effective["state"]) == ("invoked", "effective")
        assert effective["parent_event_id"] == invoked["event_id"]
        raw = Path(m["output_path"]).read_bytes()
        assert effective["detail"]["output_sha256"] == hashlib.sha256(raw).hexdigest()
        assert json.loads(raw)["prompt"] == "meet " + m["slot"]
        assert m["effort"] != "auto"


@pytest.mark.parametrize("prompt,error", [
    ("empty", "empty_output"), ("fail", "codex_failed"), ("timeout", "timeout"),
])
def test_stale_output_never_counts_as_effective(codex, prompt, error):
    out = codex / "last.md"
    out.write_bytes(b"previous good report")
    job = _job("a", prompt, output_path=out, effort="low", timeout_s=1 if prompt == "timeout" else 30)
    report = run_astra_pool([job], repo_root=codex)
    assert not report["ok"]
    assert report["missions"][0]["error"] == error
    assert out.read_bytes() == b"previous good report"
    assert [e["state"] for e in _events(codex)] == ["invoked", "terminal_run"]


@pytest.mark.parametrize("cpus,ram_slots,requested", [(1, 100, 3), (100, 1, None), (100, 100, 1)])
def test_429_stops_admission_at_actual_resource_or_operator_limit(
    codex, monkeypatch, cpus, ram_slots, requested,
):
    monkeypatch.setattr(dispatcher, "resolve_adaptive_concurrency", lambda: resolve_adaptive_concurrency(
        headroom_probe=lambda: dict(cpu_count=cpus, ram_available_bytes=ram_slots * 256 * 1024**2)
    ))
    report = run_astra_pool([_job("a", "limit"), _job("b")], repo_root=codex, max_concurrency=requested)
    assert [m["error"] for m in report["missions"]] == ["rate_limited", "deferred_after_429"]
    assert {event["detail"]["slot"] for event in _events(codex)} == {"a"}


@pytest.mark.parametrize("flags,strict", [([], False), (["--strict-config"], True),
                                           (["--no-strict-config"], False)])
def test_portable_actual_child_flags(codex, flags, strict):
    portable = load_plugin_script("invoke_astra_portable")
    out = codex / "report"
    assert portable.main(["--prompt", "check", "--effort", "medium", "--cwd", str(codex),
                          "--pass-index", "2", "-o", str(out), *flags]) == 0
    argv = json.loads(out.read_bytes())["argv"]
    assert ("--strict-config" in argv) is strict
    assert "--no-strict-config" not in argv


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
                   cwd=cwd, check=True, capture_output=True)


def test_discovered_cli_status_manifest_and_pr(codex, capsys):
    def cli(*args):
        assert main(["astra-pool", *args, "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    assert cli("status")["codex_available"]
    manifest = codex / "missions.json"
    manifest.write_text(json.dumps({"missions": [
        dict(slot="edit", cwd=".", mode="challenger", owned_globs=["pkg/**"], prompt="fix"),
    ]}), encoding="utf-8")
    args = ("run", "--manifest", str(manifest))
    assert cli(*args, "--dry-run")["dry_run"]
    assert not (codex / ".ops").exists()
    edit = json.loads(Path(cli(*args)["missions"][0]["output_path"]).read_bytes())
    assert "pkg/**" in edit["prompt"]
    assert "workspace-write" in edit["argv"] and "--worktree" in edit["argv"]
    _git(codex, "init")
    _git(codex, "commit", "--allow-empty", "-m", "base")
    assert main(["astra-pool", "audit-pr", "--cwd", str(codex), "--json"]) != 0
    assert not json.loads(capsys.readouterr().out)["ok"]
    astra_events = [e for e in _events(codex) if e.get("capability_id") == "astra-pool"]
    assert [(e["state"], e["detail"]["slot"]) for e in astra_events] == [
        ("invoked", "edit"),
        ("effective", "edit"),
    ]
    _git(codex, "branch", "origin/topic")
    audit = cli("audit-pr", "--cwd", str(codex), "--base", "origin/topic", "--effort", "medium")
    child = json.loads(Path(audit["missions"][0]["output_path"]).read_bytes())
    assert "origin/topic...HEAD" in child["prompt"]
    assert "read-only" in child["argv"] and 'model_reasoning_effort="medium"' in child["argv"]


@pytest.fixture(scope="module")
def release_history(tmp_path_factory):
    root = tmp_path_factory.mktemp("history")
    _git(root, "init")
    code = root / "crates/fractalpus-ghost-hands/lib.rs"
    code.parent.mkdir(parents=True)
    code.write_bytes(b"original")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "first")
    _git(root, "tag", "v1")
    (root / "README.md").write_bytes(b"docs")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "next")
    _git(root, "tag", "v2")
    return root


@pytest.mark.parametrize("case", [
    "success", "changed", "download_error", "missing", "bad_cli", "bad_daemon", "bad_archive",
    "bad_manifest", "bad_zip", "smoke_error", "smoke_array",
])
def test_release_reuse_runs_embedded_step(tmp_path, monkeypatch, case, release_history):
    workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    step = workflow.split("id: ghost_hands_reuse", 1)[1].split("<<'PY'\n", 1)[1]
    source = textwrap.dedent(step.split("\n          PY\n", 1)[0])
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GH_TOKEN", "test-only")

    shutil.copytree(release_history, tmp_path, dirs_exist_ok=True)
    if case == "changed":
        Path("crates/fractalpus-ghost-hands/lib.rs").write_bytes(b"new")
        _git(tmp_path, "commit", "-am", "CUL changed")
        _git(tmp_path, "tag", "v3")

    cli = "ghost-hands-cli-windows-x86_64.exe"
    daemon = "ghost-handsd-windows-x86_64.exe"
    archive = "fractalpus-ghost-hands-windows-x86_64.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("ghost-hands-cli.exe", b"old" if case == "bad_zip" else b"cli")
        z.writestr("ghost-handsd.exe", b"daemon")
    assets = {cli: b"cli", daemon: b"daemon", archive: buf.getvalue()}
    calls = []
    run = subprocess.run

    def external(argv, **kwargs):
        if argv[0] == "git":
            return run(argv, **kwargs)
        if argv[0] == "gh":
            calls.append("download")
            assert argv[1:4] == ["release", "download", "v1"]
            dest = Path(argv[argv.index("--dir") + 1])
            files = dict(assets)
            sums = "".join(f"{hashlib.sha256(b).hexdigest()}  {k}\n" for k, b in assets.items())
            files["SHA256SUMS.txt"] = (sums + sums if case == "bad_manifest" else sums).encode()
            if case == "missing":
                del files[daemon]
            for name, failure in zip(assets, ("bad_cli", "bad_daemon", "bad_archive")):
                if case == failure:
                    files[name] += b"corrupt"
            for name, data in files.items():
                if name in argv:
                    (dest / name).write_bytes(data)
            if case == "download_error":
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 0)
        calls.append("smoke")
        assert Path(argv[0]).read_bytes() == assets[cli]
        assert argv[1:] == ["status", "--json"]
        if case == "smoke_error":
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0, stdout="[]" if case == "smoke_array" else "{}")

    monkeypatch.setattr(subprocess, "run", external)
    exec(compile(source, "ghost_hands_reuse", "exec"), {})
    expected = case == "success"
    assert output.read_text().strip() == f"reused={str(expected).lower()}"
    assert calls == ([] if case == "changed" else ["download"] + (
        ["smoke"] if case in {"success", "smoke_error", "smoke_array"} else []
    ))
    assert {p.name: p.read_bytes() for p in Path("dist-win").glob("*")} == (assets if expected else {})
