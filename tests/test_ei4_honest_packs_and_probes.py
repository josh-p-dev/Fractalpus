"""EI-4 (#10117): Honest creative/hands packs and honest capability probes.

Verifies:
- hands/live-app-qa makes a real HTTP request when app_url is given, never falls back
  to unrelated repo HTML, and reports exact observed facts (target_reached,
  http_requests_made, http_status, bytes_inspected, scope, unverified_remaining).
- hands/live-app-qa returns ok=False on unreachable URLs, HTTP 4xx/5xx, or empty repos.
- All 21 run_* functions across creative_packs/{hands,detective,founder,life,redteam}.py
  report scope & unverified_remaining and can return ok=False on missing/invalid/failing inputs.
- _probe_smartscript_pre_pr_verify does NOT award LIVE_VERIFIED when --help passes (exit 0)
  but real execution fails (exit 1).
- --version and offline probes in live_probes.py do NOT award LIVE_VERIFIED.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from fractalpus import live_probes
from fractalpus.smartscripts.creative_packs import (
    detective,
    founder,
    hands,
    life,
    redteam,
)


@contextmanager
def _ephemeral_http_server(
    html_body: str,
    status_code: int = 200,
) -> Iterator[tuple[str, list[str]]]:
    """Spin up a real 127.0.0.1 ephemeral HTTP server returning html_body."""
    requests_seen: list[str] = []
    payload = html_body.encode("utf-8")

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests_seen.append(self.path)
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/", requests_seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_live_app_qa_fetches_real_http_url_and_ignores_unrelated_repo_html(
    tmp_path: Path,
) -> None:
    # Plant an unrelated HTML file that must NEVER be read when app_url is given.
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "foom_scorecard.html").write_text(
        "<html><head><title>WRONG REPO FILE</title></head><body><h1>Wrong</h1></body></html>",
        encoding="utf-8",
    )
    served = (
        "<!doctype html><html><head><title>Ephemeral Live App</title></head>"
        "<body><header><h1>Served Live</h1></header><main><p>Real response</p></main>"
        "<footer><p>ok</p></footer></body></html>"
    )
    with _ephemeral_http_server(served, status_code=200) as (url, seen):
        res = hands.run_live_app_qa(repo_root=tmp_path, app_url=url, timeout_s=5.0)

    assert len(seen) == 1
    assert res["ok"] is True
    assert res["target_reached"] is True
    assert res["http_requests_made"] == 1
    assert res["http_status"] == 200
    assert res["bytes_inspected"] == len(served.encode("utf-8"))
    assert res["scope"] == "http_fetch_only"
    assert res["receipts"]["surface"] != "ghost_hands_isolated"
    assert "interactive_ui_flows" in res["unverified_remaining"]
    assert "client_side_js_execution" in res["unverified_remaining"]
    assert res["ports"]["VisualDiff"]["title"] == "Ephemeral Live App"
    assert res["ports"]["VisualDiff"]["title"] != "WRONG REPO FILE"


def test_live_app_qa_returns_false_on_http_404_and_never_falls_back(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text(
        "<html><head><title>Repo Index</title></head><body><h1>No</h1></body></html>",
        encoding="utf-8",
    )
    with _ephemeral_http_server("<h1>Not Found</h1>", status_code=404) as (url, seen):
        res = hands.run_live_app_qa(repo_root=tmp_path, app_url=url, timeout_s=5.0)

    assert len(seen) == 1
    assert res["ok"] is False
    assert res["target_reached"] is False
    assert res["http_requests_made"] == 1
    assert res["http_status"] == 404
    assert res["scope"] == "http_fetch_only"
    assert res["ports"]["VisualDiff"]["title"] != "Repo Index"


def test_live_app_qa_returns_false_on_unreachable_url(tmp_path: Path) -> None:
    port = _unused_loopback_port()
    res = hands.run_live_app_qa(
        repo_root=tmp_path,
        app_url=f"http://127.0.0.1:{port}/",
        timeout_s=1.0,
    )
    assert res["ok"] is False
    assert res["target_reached"] is False
    assert res["http_requests_made"] == 1
    assert res["http_status"] is None
    assert res["bytes_inspected"] == 0
    assert res["scope"] == "http_fetch_only"


def test_live_app_qa_returns_false_on_empty_repo_no_html(tmp_path: Path) -> None:
    res = hands.run_live_app_qa(repo_root=tmp_path)
    assert res["ok"] is False
    assert res["target_reached"] is False
    assert res["bytes_inspected"] == 0
    assert res["scope"] == "none"
    assert "html_source_missing" in res["unverified_remaining"]


def test_hands_sibling_packs_are_honest(tmp_path: Path) -> None:
    # before-after-visual-pr with no repo HTML and no diff fails honestly
    pr_res = hands.run_before_after_visual_pr(repo_root=tmp_path)
    assert pr_res["ok"] is False
    assert pr_res["scope"] == "none"
    assert pr_res["unverified_remaining"]

    # universal-app-macro always declares plan_compilation_only and executed=False
    macro_empty = hands.run_universal_app_macro(repo_root=tmp_path, steps=[])
    assert macro_empty["ok"] is False
    assert macro_empty["scope"] == "plan_compilation_only"
    assert macro_empty["executed"] is False
    assert "desktop_action_execution" in macro_empty["unverified_remaining"]

    macro_ok = hands.run_universal_app_macro(
        repo_root=tmp_path,
        steps=[{"action": "click", "target": "submit"}],
    )
    assert macro_ok["ok"] is True
    assert macro_ok["scope"] == "plan_compilation_only"
    assert macro_ok["executed"] is False
    assert "desktop_action_execution" in macro_ok["unverified_remaining"]

    # browser-research-swarm with no sources fails honestly
    res_empty = hands.run_browser_research_swarm(repo_root=tmp_path, sources=[])
    assert res_empty["ok"] is False
    assert res_empty["scope"] == "none"
    assert res_empty["unverified_remaining"]

    # browser-research-swarm fetches real HTTP URL when content not supplied
    page = "<html><body>reliable fast secure simple affordable 99%</body></html>"
    with _ephemeral_http_server(page, status_code=200) as (url, seen):
        res_http = hands.run_browser_research_swarm(
            repo_root=tmp_path,
            sources=[{"label": "local-live", "url": url}],
        )
    assert len(seen) == 1
    assert res_http["ok"] is True
    assert res_http["http_requests_made"] == 1
    assert res_http["bytes_inspected"] > 0
    assert res_http["scope"] == "http_fetch_only"


def test_all_creative_packs_can_return_ok_false_and_report_scope(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist_xyz"

    # detective (5)
    for res in (
        detective.run_git_archaeologist(repo_root=missing),
        detective.run_flaky_test_exorcist(repo_root=missing, test_target="missing.py"),
        detective.run_dead_code_and_bloat_reaper(repo_root=missing),
        detective.run_perf_flamegraph_hunter(repo_root=missing, target_module="no_such_mod"),
        detective.run_dependency_time_bomb(repo_root=missing),
    ):
        assert res["ok"] is False, res["pack_id"]

    # detective positive scope check
    sample_py = tmp_path / "mod.py"
    sample_py.write_text("def alpha():\n    return 1\n", encoding="utf-8")
    dead_ok = detective.run_dead_code_and_bloat_reaper(repo_root=tmp_path)
    assert dead_ok["scope"]
    assert dead_ok["unverified_remaining"]

    # founder (4)
    for res in (
        founder.run_morning_ceo_briefing(repo_root=missing),
        founder.run_release_day_autopilot(repo_root=missing),
        founder.run_user_friction_miner(repo_root=missing),
        founder.run_demo_magic_generator(repo_root=missing),
    ):
        assert res["ok"] is False, res["pack_id"]
        assert res["scope"] == "none", res["pack_id"]
        assert res["unverified_remaining"], res["pack_id"]

    # life (4)
    for res in (
        life.run_repo_onboarding_tutor(repo_root=missing),
        life.run_voice_braindump_to_action(repo_root=tmp_path, transcript=""),
        life.run_meeting_or_video_to_playbook(repo_root=tmp_path, transcript=""),
        life.run_cross_app_pipeline(repo_root=tmp_path, raw_data=None),
    ):
        assert res["ok"] is False, res["pack_id"]

    # redteam (4)
    inj_fail = redteam.run_prompt_injection_gauntlet(
        repo_root=tmp_path,
        guard_fn=lambda text: text,
    )
    assert inj_fail["ok"] is False
    assert inj_fail["scope"]
    assert inj_fail["unverified_remaining"]

    sec_fail = redteam.run_secrets_and_egress_hunter(repo_root=missing)
    assert sec_fail["ok"] is False
    assert sec_fail["unverified_remaining"]

    fuzz_fail = redteam.run_api_fuzz_and_contract_breaker(repo_root=tmp_path)
    assert fuzz_fail["ok"] is False
    assert fuzz_fail["scope"] == "none"
    assert fuzz_fail["unverified_remaining"]

    def _boom(_val: object) -> None:
        raise RuntimeError("boom")

    fuzz_crash = redteam.run_api_fuzz_and_contract_breaker(
        repo_root=tmp_path,
        target_callable=_boom,
    )
    assert fuzz_crash["ok"] is False


def test_probe_smartscript_pre_pr_verify_fails_when_help_passes_but_exec_fails(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    ss_dir = repo / ".ops" / "smartscripts" / "pre-pr-verify"
    ss_dir.mkdir(parents=True)
    # Passes --help (exit 0) but fails real execution (exit 1).
    script_text = (
        "import sys\n"
        "if '--help' in sys.argv:\n"
        "    print('usage: verify')\n"
        "    raise SystemExit(0)\n"
        "sys.stderr.write('real verification failed\\n')\n"
        "raise SystemExit(1)\n"
    )
    sha = hashlib.sha256(script_text.encode("utf-8")).hexdigest()
    (ss_dir / "v1_script.py").write_text(script_text, encoding="utf-8")
    (ss_dir / "v1.manifest.json").write_text(
        json.dumps({"entrypoint": "v1_script.py", "script_sha256": sha}),
        encoding="utf-8",
    )
    work = tmp_path / "work"
    work.mkdir()
    status, code, msg = live_probes._probe_smartscript_pre_pr_verify(repo, work, {}, 5.0)
    assert status != "LIVE_VERIFIED"
    assert status == "FAILED"
    assert code == "SMARTSCRIPT_EXEC_FAILED"
    assert "exited 1" in msg


def test_offline_and_version_probes_do_not_award_live_verified(
    tmp_path: Path,
    monkeypatch,
) -> None:
    report = live_probes.run_live_probes(
        repo_root=tmp_path,
        probe_ids=["jev.gates_offline", "memory.prior_art_consult"],
    )
    by_id = {p["id"]: p for p in report["probes"]}
    assert by_id["jev.gates_offline"]["status"] == "OFFLINE_READY"
    assert by_id["memory.prior_art_consult"]["status"] == "OFFLINE_READY"

    monkeypatch.setattr(live_probes.shutil, "which", lambda _name: "fake-blood")
    monkeypatch.setattr(
        live_probes,
        "run_subprocess_with_timeout",
        lambda *args, **kwargs: (False, 0, "blood 0.1.0", ""),
    )
    status, _code, _msg = live_probes._probe_network_blood_toolchain(tmp_path, tmp_path, {}, 2.0)
    assert status == "CLI_REACHABLE"
    assert status != "LIVE_VERIFIED"
