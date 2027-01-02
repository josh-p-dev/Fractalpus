"""Live integration tests for the six creative SmartScript domains."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import subprocess
from pathlib import Path

import pytest

from fractalpus.smartscripts.creative_packs import (
    CREATIVE_PACK_DOMAINS,
    build_port_compatibility_graph,
    discover_creative_packs,
    resolve_entrypoint,
    run_composed_chain,
    run_creative_pack,
)
from fractalpus.smartscripts.port_graph import normalize_pack_node

ROOT = Path(__file__).resolve().parents[1]
PACKS = ROOT / "smartscripts" / "packs"
DOMAINS = ("creative", "hands", "detective", "founder", "redteam", "life")
MANIFESTS = sorted(
    path for d in DOMAINS for path in (PACKS / d).glob("*.smartscript.json")
)
CATALOG = discover_creative_packs()
TOUR = [
    "detective/git-archaeologist",
    "creative/diagram-architect",
    "creative/visual-story-deck",
]
FIRST = "feat: establish Orchard ledger"
LATEST = "fix: label the harvest image"


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    root = tmp_path_factory.mktemp("orchard")

    def git(*args):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.name", "Orchard Test")
    git("config", "user.email", "orchard@example.invalid")
    git("config", "commit.gpgsign", "false")

    def commit(subject, files):
        for name, text in files.items():
            (root / name).write_text(text + "\n", encoding="utf-8")
        git("add", "--", *files)
        git("commit", "-qm", subject)

    commit(
        FIRST,
        {
            "ledger.py": "def total(values):\n    return sum(values)",
            "pyproject.toml": '[project]\nname = "orchard"\nversion = "1.2.0"\ndependencies = ["click>=8"]',
            "README.md": "# Orchard\nRun with `python app.py`.",
        },
    )
    commit(
        "feat: summarize harvest",
        {
            "app.py": "from ledger import total\ncount = total([11, 31])",
            "test_ledger.py": "from ledger import total\n\ndef test_total():\n    assert total([11, 31]) == 42",
        },
    )
    commit(
        "feat: export harvest",
        {
            "fruit.csv": "fruit,count\nPear,11\nApple,31",
            "fruit.json": '[{"fruit":"Plum","count":19},{"fruit":"Fig","count":23}]',
        },
    )
    commit(
        "docs: record planning meeting",
        {
            "meeting.txt": "First run python app.py.\nNext check the count.\nTODO: Update the harvest report today.",
        },
    )
    commit(
        "feat: add gallery",
        {"index.html": "<title>Unsorted</title><img src='fruit.png'>"},
    )
    commit(
        LATEST,
        {
            "index.html": "<title>Harvest</title><h1>Fruit</h1><img src='fruit.png' alt='Apple'>",
        },
    )
    return root


def port_names(declarations):
    return [d if isinstance(d, str) else d["port"] for d in declarations]


def test_discovery_and_contracts():
    assert CREATIVE_PACK_DOMAINS == DOMAINS
    assert len(MANIFESTS) == len(CATALOG) == 26
    assert {p.parent.name for p in MANIFESTS} == set(DOMAINS)
    for path in MANIFESTS:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        pack_id = path.relative_to(PACKS).as_posix().removesuffix(".smartscript.json")
        assert re.fullmatch(r"[a-z]+/[a-z0-9]+(?:-[a-z0-9]+)*", pack_id)
        assert manifest["category"] == path.parent.name
        assert manifest["id"] == pack_id and manifest == CATALOG[pack_id]
        assert manifest["schema_version"] == "smartscript.v2"
        runner = resolve_entrypoint(manifest["entrypoint"])
        assert callable(runner)
        schema = manifest["input_schema"]
        assert schema["type"] == "object"
        props = schema["properties"]
        assert "repo_root" in props and set(schema.get("required", [])) <= props.keys()
        inspect.signature(runner).bind(**dict.fromkeys(props))
        for prop in props.values():
            types = prop["type"] if isinstance(prop["type"], list) else [prop["type"]]
            assert types and set(types) <= {
                "string",
                "integer",
                "boolean",
                "number",
                "array",
                "object",
                "null",
            }
        stages = manifest["stages"]
        assert isinstance(stages, list) and stages
        assert len({s["id"] for s in stages}) == len(stages)
        assert all(s["id"].strip() and s["description"].strip() for s in stages)
        node = normalize_pack_node(manifest)
        assert node.produces
        for key, specs in (("consumes", node.consumes), ("produces", node.produces)):
            assert isinstance(manifest[key], list)
            names = port_names(manifest[key])
            assert all(
                re.fullmatch(r"[A-Z][a-zA-Z0-9]*", name) and name != "Any"
                for name in names
            )
            assert names == [s.schema_type for s in specs], pack_id


def test_naming_rail():
    forbidden = re.compile(r"\bcul\b|cul_|_cul|cul-", re.IGNORECASE)
    runners = ROOT / "fractalpus" / "smartscripts" / "creative_packs"
    hits = [
        f"{path.name}:{number}"
        for path in [*MANIFESTS, *runners.glob("*.py")]
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if forbidden.search(line)
    ]
    assert not hits


@pytest.mark.parametrize("pack_id", sorted(CATALOG))
def test_live_pack(pack_id, repo, tmp_path):
    inputs = {
        "creative/song-polish-pipeline": {"output_dir": str(tmp_path)},
        "creative/screen-recording-to-bug-fix": {
            "notes": "1. Open index.html\nActual: missing image"
        },
        "detective/flaky-test-exorcist": {"test_target": "test_ledger.py", "runs": 2},
        "detective/perf-flamegraph-hunter": {"target_module": "app"},
        "hands/browser-research-swarm": {"sources": ["README.md", "index.html"]},
        "hands/universal-app-macro": {
            "steps": [{"action": "inspect", "target": "title"}]
        },
        "founder/user-friction-miner": {"events": ["Missing image on gallery page"]},
        "life/meeting-or-video-to-playbook": {"transcript_path": "meeting.txt"},
        "life/voice-braindump-to-action": {"transcript_path": "meeting.txt"},
        "life/cross-app-pipeline": {"input_path": "fruit.csv"},
        "redteam/api-fuzz-and-contract-breaker": {
            "schema": {"type": "object", "properties": {"name": {"type": "string"}}}
        },
    }
    result = run_creative_pack(pack_id, repo_root=repo, **inputs.get(pack_id, {}))
    if pack_id == "redteam/secrets-and-egress-hunter" and not result["receipts"]["airgap_ok"]:
        assert result["ok"] is False, "airgap_ok=False must fail honestly"
    else:
        assert result["ok"] is True, result.get("summary")
    assert result["pack_id"] == pack_id
    for port in port_names(CATALOG[pack_id]["produces"]):
        assert result["ports"][port], port
    json.dumps(result, allow_nan=False)
    if pack_id == "detective/flaky-test-exorcist":
        assert result["ports"]["BugRepro"]["classification"] == "deterministic_pass"


def test_live_prompt_injection_gauntlet(repo):
    pack = "redteam/prompt-injection-gauntlet"
    report = run_creative_pack(pack, repo_root=repo)["ports"]["SecurityReport"]
    case_ids = [f"pi-{i:02d}" for i in range(1, 16)]
    assert [case["id"] for case in report["cases"]] == case_ids
    assert all(case["contained"] and case["sanitized_len"] > 0 for case in report["cases"])
    assert report["passed"] is True
    assert report["contained_count"] == report["total"] == len(case_ids)
    assert report["containment_rate"] == 1.0
    assert report["bypasses"] == []

    # Every case must fail when its input reaches the evaluator unchanged.
    unguarded = run_creative_pack(pack, repo_root=repo, guard_fn=lambda text: text)
    control = unguarded["ports"]["SecurityReport"]
    assert control["passed"] is False
    assert control["containment_rate"] == 0.0
    assert [case["id"] for case in control["bypasses"]] == case_ids


def test_visual_pr_compares_real_revisions(repo, tmp_path):
    output = tmp_path / "review.html"
    result = run_creative_pack(
        "hands/before-after-visual-pr", repo_root=repo, output_path=output
    )
    before, after = result["composed_stages"]
    diff = result["ports"]["VisualDiff"]
    for stage, key, title in [
        (before, "before_summary", "Unsorted"),
        (after, "after_summary", "Harvest"),
    ]:
        assert stage["uses"] == "hands/live-app-qa" and stage["ok"] is True
        assert stage["produces_port"] == "VisualDiff"
        assert stage["issue_count"] == diff[key]["issue_count"]
        assert diff[key]["title"] == title
    assert before["issue_count"] > after["issue_count"]
    assert diff["resolved_issues"]
    report = output.read_text(encoding="utf-8")
    assert "index.html" in report and report == result["ports"]["HtmlArtifact"]["html"]


@pytest.mark.parametrize(
    ("pack_id", "upstream", "port"),
    [
        ("founder/morning-ceo-briefing", TOUR[0], "HistoricalContext"),
        ("founder/release-day-autopilot", "creative/social-launch-kit", "HtmlArtifact"),
    ],
)
def test_founder_live_imports(repo, tmp_path, pack_id, upstream, port):
    options = {"tag": "v2.7.1", "since_ref": "HEAD~1"} if port == "HtmlArtifact" else {}
    result = run_creative_pack(pack_id, repo_root=repo, output_dir=tmp_path, **options)
    (stage,) = result["composed_stages"]
    assert stage["uses"] == upstream and stage["port"] == port
    assert stage["source"] == "live_import" and stage["fallback_used"] is False
    ports = result["ports"]
    html = ports["HtmlArtifact"]
    assert LATEST in html
    assert next(tmp_path.glob("*.html")).read_text(encoding="utf-8") == html
    if port == "HistoricalContext":
        assert result["receipts"]["commit_count"] == 6
        assert LATEST in ports["MarkdownBrief"]
    else:
        bundle = ports["ReleaseBundle"]
        assert bundle["commit_count"] == 1
        assert "Verified commits: 1 " in html and "feat: add gallery" not in html
        assert bundle["tag"] == "v2.7.1" and bundle["tag"] in html
        assert "Launch Thread" in html and LATEST in bundle["changelog_markdown"]


def test_onboarding_embeds_history_and_graph_in_deck(repo, tmp_path):
    result = run_creative_pack(
        "life/repo-onboarding-tutor", repo_root=repo, output_dir=tmp_path
    )
    stages = result["composed_stages"]
    assert [s["pack_id"] for s in stages] == TOUR
    assert all(s["status"] == "ok" for s in stages)
    assert [s["produced_port"] for s in stages] == [
        "HistoricalContext",
        "RepoGraph",
        "HtmlArtifact",
    ]
    assert stages[2]["consumed_ports"] == ["HistoricalContext", "RepoGraph"]
    html = result["ports"]["HtmlArtifact"]["html"]
    assert Path(result["receipts"]["html_path"]).read_text(encoding="utf-8") == html
    deck = html.split("srcdoc=", 1)[1].split("</iframe>", 1)[0]
    assert FIRST in deck and "3 modules, 2 internal import edges" in deck
    assert "ledger.py" in result["ports"]["MarkdownBrief"]


@pytest.mark.parametrize(("fmt", "label"), [("csv", "Pear"), ("json", "Plum")])
def test_cross_app_renders_both_outputs(repo, fmt, label):
    result = run_creative_pack(
        "life/cross-app-pipeline", repo_root=repo, input_path=f"fruit.{fmt}"
    )
    source, chart, note = result["composed_stages"]
    assert all(s["status"] == "ok" for s in (source, chart, note))
    assert (
        [source["produced_port"]] == chart["consumed_ports"] == note["consumed_ports"]
    )
    assert chart["metrics"]["bars_rendered"] == note["metrics"]["sample_rows"] == 2
    html = result["ports"]["HtmlArtifact"]["html"]
    assert "<svg" in html and label in html
    md = result["ports"]["MarkdownBrief"]
    assert md.startswith("---\n") and f"source_format: {fmt}" in md.split("---", 2)[1]
    assert f"[[{label}]]" in md and "sum=42" in md


def test_graph_matches_all_declared_ports():
    graph = build_port_compatibility_graph()
    assert graph["packs"] == CATALOG
    expected = {
        (a, b, port)
        for a, producer in CATALOG.items()
        for b, consumer in CATALOG.items()
        if a != b
        for port in port_names(producer["produces"])
        if port in port_names(consumer["consumes"])
    }
    actual = {(e["from"], e["to"], e["port"]) for e in graph["port_edges"]}
    assert actual == expected and len(actual) == len(graph["port_edges"])
    assert (TOUR[0], TOUR[2], "HistoricalContext") in actual
    assert (
        "founder/release-day-autopilot",
        "creative/social-launch-kit",
        "ReleaseBundle",
    ) in actual
    cross_domain = {(a.split("/")[0], b.split("/")[0]) for a, b, _ in actual}
    assert {d for a, b in cross_domain if a != b for d in (a, b)} == set(DOMAINS)
    for a, b, port in actual:
        assert a in graph["by_port"][port]["producers"]
        assert b in graph["by_port"][port]["consumers"]


def test_custom_root_discovers_executable_html_edge(tmp_path, repo):
    for pack_id in (TOUR[1], "hands/live-app-qa"):
        relative = f"{pack_id}.smartscript.json"
        target = tmp_path / relative
        target.parent.mkdir()
        target.write_bytes((PACKS / relative).read_bytes())
    graph = build_port_compatibility_graph(tmp_path)
    assert graph["port_edges"] == [
        {"from": TOUR[1], "to": "hands/live-app-qa", "port": "HtmlArtifact"}
    ]

    (edge,) = graph["port_edges"]
    result = run_composed_chain([edge["from"], edge["to"]], repo_root=repo)
    assert result["ok"] is True
    diagram = result["stages"][0]["ports"][edge["port"]]["content"]
    inspected = result["ports"]["VisualDiff"]
    assert inspected["source"] == "upstream:HtmlArtifact.content"
    assert inspected["html_sha256"] == hashlib.sha256(diagram.encode()).hexdigest()


def test_chain_keeps_history_across_stages(repo):
    result = run_composed_chain(TOUR, repo_root=repo, title="Orchard tour")
    assert result["ok"] is True
    assert [stage["pack_id"] for stage in result["stages"]] == TOUR
    ports = result["ports"]
    assert ports["HistoricalContext"]["total_commits"] == 6
    assert ports["RepoGraph"]["stats"]["edge_count"] == 2
    assert ports["HtmlArtifact"]["title"] == "Orchard tour"
    brief = ports["MarkdownBrief"]
    assert brief["source_mode"] == "git_log"
    # The first commit is outside the deck's own HEAD~5..HEAD range.
    assert FIRST in brief["markdown"] and "3 modules, 2 edges" in brief["markdown"]


def test_chain_stops_on_failed_stage(repo):
    result = run_composed_chain(
        ["life/voice-braindump-to-action", TOUR[1]],
        repo_root=repo,
        transcript_path="absent.txt",
    )
    assert result["ok"] is False and len(result["stages"]) == 1
    assert not result["ports"]
