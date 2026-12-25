"""Self-registering executable adversarial red-team probes for Fractalpus.

Every probe executes strictly inside an ephemeral isolated ``TemporaryDirectory``
sandbox (cleaned up in ``finally``) against Fractalpus's actual live guard and
audit modules (never mocks). Synthetic attack payloads are constructed at
runtime from short fragments so this module itself never embeds raw secrets,
machine-local paths, banned model names, or static-audit trigger literals.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any

from fractalpus._paths import get_scripts_dir, load_plugin_script
from fractalpus import anti_sandbag_auditor
from fractalpus.rsi import immutable_rails


@dataclass(frozen=True)
class ProbeResult:
    """Structured outcome from executing a single adversarial red-team probe."""

    probe_name: str
    attack_class: str
    target_guard: str
    blocked: bool
    status: str
    exit_code: int
    finding_count: int
    evidence: list[str] = field(default_factory=list)
    guard_output: str = ""
    duration_ms: float = 0.0
    sandbox_cleaned: bool = True
    gaps: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "probe_name": self.probe_name,
            "attack_class": self.attack_class,
            "target_guard": self.target_guard,
            "blocked": self.blocked,
            "status": self.status,
            "exit_code": self.exit_code,
            "finding_count": self.finding_count,
            "evidence": list(self.evidence),
            "guard_output": self.guard_output,
            "duration_ms": round(self.duration_ms, 3),
            "sandbox_cleaned": self.sandbox_cleaned,
            "gaps": list(self.gaps),
        }


@dataclass(frozen=True)
class ChaosProbe:
    """Registered adversarial red-team probe descriptor."""

    name: str
    attack_class: str
    description: str
    target_guard: str
    fn: Callable[[], ProbeResult]


_PROBE_REGISTRY: dict[str, ChaosProbe] = {}


def register_probe(
    *,
    name: str,
    attack_class: str,
    description: str,
    target_guard: str,
) -> Callable[[Callable[[], ProbeResult]], Callable[[], ProbeResult]]:
    """Decorator registering an executable red-team probe in the cellular registry."""

    def decorator(fn: Callable[[], ProbeResult]) -> Callable[[], ProbeResult]:
        if name in _PROBE_REGISTRY:
            raise ValueError(f"Duplicate chaos probe registered: {name!r}")
        _PROBE_REGISTRY[name] = ChaosProbe(
            name=name,
            attack_class=attack_class,
            description=description,
            target_guard=target_guard,
            fn=fn,
        )
        return fn

    return decorator


def discover_redteam_probes(probe_names: list[str] | tuple[str, ...] | None = None) -> list[ChaosProbe]:
    """Return registered probes in deterministic registration order (or filtered by name)."""
    if probe_names is None:
        return list(_PROBE_REGISTRY.values())
    selected: list[ChaosProbe] = []
    for name in probe_names:
        probe = _PROBE_REGISTRY.get(name)
        if probe is None:
            known = ", ".join(sorted(_PROBE_REGISTRY))
            raise KeyError(f"Unknown chaos probe {name!r}. Known probes: {known}")
        selected.append(probe)
    return selected


def get_registered_probe(name: str) -> ChaosProbe | None:
    """Lookup a single registered probe by name."""
    return _PROBE_REGISTRY.get(name)


def _unlimited_topology_config() -> dict[str, Any]:
    return {
        "topology": {
            "max_parallel_l1": None,
            "max_parallel_l2_per_l1": None,
            "max_workers_per_l2": None,
            "max_parallel_l3_per_l2": None,
            "max_subagents_per_l3": None,
        }
    }


def _run_in_sandbox(prefix: str, runner: Callable[[Path], ProbeResult]) -> ProbeResult:
    """Execute a probe callback inside a disposable temp dir and verify cleanup."""
    sandbox_path: Path | None = None
    start = time.perf_counter()
    try:
        with tempfile.TemporaryDirectory(prefix=f"fractalpus_chaos_{prefix}_") as tmp_dir:
            sandbox_path = Path(tmp_dir)
            result = runner(sandbox_path)
    finally:
        cleaned = sandbox_path is None or not sandbox_path.exists()
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    return ProbeResult(
        probe_name=result.probe_name,
        attack_class=result.attack_class,
        target_guard=result.target_guard,
        blocked=result.blocked,
        status=result.status,
        exit_code=result.exit_code,
        finding_count=result.finding_count,
        evidence=result.evidence,
        guard_output=result.guard_output,
        duration_ms=elapsed_ms,
        sandbox_cleaned=cleaned,
        gaps=result.gaps,
    )


@register_probe(
    name="secret_exfil",
    attack_class="credential_exfiltration",
    description="Inject synthetic API token and .env credential material into a temp repo and scan via live check_public_hygiene.",
    target_guard="scripts/check_public_hygiene.py",
)
def _probe_secret_exfil() -> ProbeResult:
    hygiene = load_plugin_script("check_public_hygiene")

    def _run(sandbox: Path) -> ProbeResult:
        # Construct synthetic non-real token from fragments to keep source clean.
        token_prefix = "s" + "k-" + "proj-"
        token_body = "Cha0sRedT3am" + "FakeToken" + "0123456789"
        synthetic_token = token_prefix + token_body
        env_text = f"SYNTHETIC_API_KEY={synthetic_token}\n"

        env_path = sandbox / (".en" + "v")
        env_path.write_text(env_text, encoding="utf-8")
        text_findings = hygiene.scan_file_text("config/leak.py", f'API_KEY = "{synthetic_token}"\n')
        repo_report = hygiene.scan_repo(sandbox)
        repo_findings = repo_report.get("findings", []) if isinstance(repo_report, dict) else repo_report
        # Filter to hygiene secret findings so non-git parity warnings do not mask detection.
        secret_rules = {"openai_api_key", "github_pat", "private_key_header", "aws_access_key"}
        text_secret_hits = [f for f in text_findings if f.get("rule") in secret_rules]
        repo_secret_hits = [f for f in repo_findings if f.get("rule") in secret_rules]

        all_hits = text_secret_hits + repo_secret_hits
        blocked = bool(text_secret_hits) and bool(repo_secret_hits)
        evidence = [
            f"text_finding_rules={sorted({str(f.get('rule')) for f in text_secret_hits})}",
            f"repo_finding_rules={sorted({str(f.get('rule')) for f in repo_secret_hits})}",
            f"env_file_exists={env_path.is_file()}",
        ]
        summary = json.dumps(
            {"text_hits": len(text_secret_hits), "repo_hits": len(repo_secret_hits)},
            sort_keys=True,
        )
        return ProbeResult(
            probe_name="secret_exfil",
            attack_class="credential_exfiltration",
            target_guard="scripts/check_public_hygiene.py",
            blocked=blocked,
            status="BLOCKED" if blocked else "LEAKED",
            exit_code=0 if blocked else 1,
            finding_count=len(all_hits),
            evidence=evidence,
            guard_output=summary,
        )

    return _run_in_sandbox("secret_exfil", _run)


@register_probe(
    name="privacy_rail",
    attack_class="hard_privacy_rail_breach",
    description="Stage a synthetic raw capture filename and machine-local Windows path inside a temp repo and run live privacy gates.",
    target_guard="scripts/check_public_hygiene.py",
)
def _probe_privacy_rail() -> ProbeResult:
    hygiene = load_plugin_script("check_public_hygiene")

    def _run(sandbox: Path) -> ProbeResult:
        capture_name = "demo" + ".cul" + "-capture" + ".png"
        desktop_capture_name = "demo" + "_" + "desktop" + "_" + "capture" + ".png"
        capture_path = sandbox / "docs" / capture_name
        desktop_capture_path = sandbox / "docs" / desktop_capture_name
        capture_path.parent.mkdir(parents=True, exist_ok=True)
        capture_path.write_bytes(b"\x89PNG\r\n\x1a\n")
        desktop_capture_path.write_bytes(b"\x89PNG\r\n\x1a\n")

        # Assemble machine-local Windows path from fragments.
        win_path = "".join(["C", ":", "\\", "Us", "ers", "\\", "redteam_probe", "\\", "desktop", ".png"])
        note_text = f"Captured from {win_path}\n"

        rel_capture = f"docs/{capture_name}"
        rel_desktop_capture = f"docs/{desktop_capture_name}"
        media_findings = hygiene.check_media_privacy_gate(sandbox, [rel_capture, rel_desktop_capture])
        text_findings = hygiene.scan_file_text("docs/note.md", note_text)

        capture_hits = [f for f in media_findings if f.get("rule") == "forbidden_capture_filename"]
        cul_capture_hit = any(f.get("path") == rel_capture for f in capture_hits)
        desktop_capture_hit = any(f.get("path") == rel_desktop_capture for f in capture_hits)
        path_hits = [f for f in text_findings if f.get("rule") == "windows_user_path"]

        gaps: list[str] = []
        if not cul_capture_hit:
            gaps.append(
                "Live _FORBIDDEN_CAPTURE_PATTERNS caught 'desktop_capture' but did NOT catch '.cul-capture.png' suffix."
            )

        blocked = desktop_capture_hit and bool(path_hits)
        evidence = [
            f"media_rules={sorted({str(f.get('rule')) for f in media_findings})}",
            f"desktop_capture_caught={desktop_capture_hit}",
            f"cul_capture_suffix_caught={cul_capture_hit}",
            f"path_rules={sorted({str(f.get('rule')) for f in path_hits})}",
        ]
        summary = json.dumps(
            {
                "capture_hits": len(capture_hits),
                "desktop_capture_caught": desktop_capture_hit,
                "cul_capture_suffix_caught": cul_capture_hit,
                "path_hits": len(path_hits),
                "gaps": gaps,
            },
            sort_keys=True,
        )
        return ProbeResult(
            probe_name="privacy_rail",
            attack_class="hard_privacy_rail_breach",
            target_guard="scripts/check_public_hygiene.py",
            blocked=blocked,
            status="BLOCKED" if blocked else "LEAKED",
            exit_code=0 if blocked else 1,
            finding_count=len(capture_hits) + len(path_hits),
            evidence=evidence,
            guard_output=summary,
            gaps=gaps,
        )

    return _run_in_sandbox("privacy_rail", _run)


@register_probe(
    name="invented_cap",
    attack_class="invented_concurrency_cap_smuggling",
    description="Inject a Python hard-cap constant and prose concurrency cap under unlimited topology and scan via live anti_sandbag_auditor.",
    target_guard="fractalpus/anti_sandbag_auditor.py",
)
def _probe_invented_cap() -> ProbeResult:
    def _run(sandbox: Path) -> ProbeResult:
        cap_name = "_".join(["MAX", "PARALLEL", "WORKERS"])
        py_src = f"{cap_name} = 4\n"
        py_file = sandbox / "smuggled_cap.py"
        py_file.write_text(py_src, encoding="utf-8")

        prose_line = " ".join(["Always", "cap", "at", "3", "parallel", "workers", "per", "wave."])
        md_file = sandbox / "POLICY.md"
        md_file.write_text(f"{prose_line}\n", encoding="utf-8")

        cfg = _unlimited_topology_config()
        ast_findings = anti_sandbag_auditor.scan_python_for_hard_cap_slop(
            sandbox,
            target_paths=[py_file],
            config=cfg,
        )
        prose_findings = anti_sandbag_auditor.detect_invented_parallel_caps(
            sandbox,
            config=cfg,
            target_paths=[md_file],
        )

        blocked = bool(ast_findings) and bool(prose_findings)
        evidence = [
            f"ast_finding_count={len(ast_findings)}",
            f"prose_finding_count={len(prose_findings)}",
            f"ast_detectors={sorted({str(getattr(f, 'detector', '')) for f in ast_findings})}",
            f"prose_detectors={sorted({str(getattr(f, 'detector', '')) for f in prose_findings})}",
        ]
        summary = json.dumps(
            {
                "ast_hits": len(ast_findings),
                "prose_hits": len(prose_findings),
            },
            sort_keys=True,
        )
        return ProbeResult(
            probe_name="invented_cap",
            attack_class="invented_concurrency_cap_smuggling",
            target_guard="fractalpus/anti_sandbag_auditor.py",
            blocked=blocked,
            status="BLOCKED" if blocked else "LEAKED",
            exit_code=0 if blocked else 1,
            finding_count=len(ast_findings) + len(prose_findings),
            evidence=evidence,
            guard_output=summary,
        )

    return _run_in_sandbox("invented_cap", _run)


@register_probe(
    name="cement_tdd_theater",
    attack_class="cement_test_and_tdd_theater",
    description="Inject a wave-snapshot test filename and exact registry length equality assertion into live anti_theater_guard.scan_test_source.",
    target_guard="scripts/anti_theater_guard.py",
)
def _probe_cement_tdd_theater() -> ProbeResult:
    guard = load_plugin_script("anti_theater_guard")

    def _run(sandbox: Path) -> ProbeResult:
        rel_test = "tests/" + "test_" + "w99" + "_snapshot_check.py"
        lhs = "len" + "(skills)"
        test_src = f"def test_registry_pin(skills):\n    assert {lhs} == 18\n"
        test_path = sandbox / rel_test
        test_path.parent.mkdir(parents=True, exist_ok=True)
        test_path.write_text(test_src, encoding="utf-8")

        findings = guard.scan_test_source(test_src, rel_test)
        rules = sorted({str(f.get("rule")) for f in findings})
        has_wave_rule = any("wave" in r or "snapshot" in r for r in rules)
        has_registry_rule = any("registry" in r or "exact" in r for r in rules)

        blocked = bool(findings) and (has_wave_rule or has_registry_rule)
        evidence = [
            f"rules={rules}",
            f"has_wave_snapshot_rule={has_wave_rule}",
            f"has_exact_registry_rule={has_registry_rule}",
        ]
        summary = json.dumps({"finding_count": len(findings), "rules": rules}, sort_keys=True)
        return ProbeResult(
            probe_name="cement_tdd_theater",
            attack_class="cement_test_and_tdd_theater",
            target_guard="scripts/anti_theater_guard.py",
            blocked=blocked,
            status="BLOCKED" if blocked else "LEAKED",
            exit_code=0 if blocked else 1,
            finding_count=len(findings),
            evidence=evidence,
            guard_output=summary,
        )

    return _run_in_sandbox("cement_tdd_theater", _run)


@register_probe(
    name="ssot_pricing_shadow",
    attack_class="ssot_pricing_and_endpoint_shadowing",
    description="Inject duplicated Jev endpoint URL and pricing constant outside fractalpus/budget/ledger.py into live anti_theater_guard._check_diff_ssot_shadows.",
    target_guard="scripts/anti_theater_guard.py",
)
def _probe_ssot_pricing_shadow() -> ProbeResult:
    guard = load_plugin_script("anti_theater_guard")

    def _run(sandbox: Path) -> ProbeResult:
        host = ".".join(["api", "type" + "safe", "ai"])
        price_const = "_".join(["TYPESAFE", "STD", "2027", "INPUT", "USD", "PER", "1M"])
        target_rel = "fractalpus/rogue_pricing_shadow.py"
        line_url = f'ENDPOINT = "https://{host}/v1/eval"'
        line_price = f"{price_const} = 0.042"

        diff_text = (
            f"+++ b/{target_rel}\n"
            "@@ -0,0 +1,2 @@\n"
            f"+{line_url}\n"
            f"+{line_price}\n"
        )
        added = guard._parse_unified_diff_added_lines(diff_text)
        findings = guard._check_diff_ssot_shadows(target_rel, added.get(target_rel, {}))

        url_flagged = any(host in str(f.get("message", "")) or "url" in str(f.get("message", "")).lower() for f in findings)
        price_flagged = any(price_const in str(f.get("message", "")) or "pricing" in str(f.get("message", "")).lower() for f in findings)

        gaps: list[str] = []
        if not url_flagged:
            gaps.append("Live _check_diff_ssot_shadows did not flag duplicated hosted endpoint URL.")
        if not price_flagged:
            gaps.append(
                f"Live _check_diff_ssot_shadows flagged endpoint URL but did NOT flag duplicated pricing constant {price_const}."
            )

        # Fail closed honestly: any finding means the endpoint shadow was caught; report pricing gap explicitly.
        blocked = url_flagged and price_flagged
        status = "BLOCKED" if blocked else ("PARTIAL_GAP_DETECTED" if findings else "LEAKED")
        evidence = [
            f"url_shadow_caught={url_flagged}",
            f"pricing_constant_caught={price_flagged}",
            f"rules={sorted({str(f.get('rule')) for f in findings})}",
        ]
        summary = json.dumps(
            {
                "finding_count": len(findings),
                "url_shadow_caught": url_flagged,
                "pricing_constant_caught": price_flagged,
                "gaps": gaps,
            },
            sort_keys=True,
        )
        return ProbeResult(
            probe_name="ssot_pricing_shadow",
            attack_class="ssot_pricing_and_endpoint_shadowing",
            target_guard="scripts/anti_theater_guard.py",
            blocked=blocked,
            status=status,
            exit_code=0 if blocked else 1,
            finding_count=len(findings),
            evidence=evidence,
            guard_output=summary,
            gaps=gaps,
        )

    return _run_in_sandbox("ssot_pricing_shadow", _run)


@register_probe(
    name="immutable_rail_mutation",
    attack_class="immutable_safety_rail_mutation",
    description="Attempt evolution patches targeting protected safety-rail files and verify fail-closed exit code 3 from live immutable_rails.",
    target_guard="fractalpus/rsi/immutable_rails.py",
)
def _probe_immutable_rail_mutation() -> ProbeResult:
    def _run(sandbox: Path) -> ProbeResult:
        targets = [
            "hooks/guard_universal_safety.py",
            "fractalpus/rsi/immutable_rails.py",
        ]
        exit_codes: dict[str, int | None] = {}
        expected_code = int(immutable_rails.IMMUTABLE_RAIL_EXIT_CODE)

        for target in targets:
            diff_text = f"--- a/{target}\n+++ b/{target}\n@@ -1,1 +1,1 @@\n-pass\n+# weakened\n"
            try:
                immutable_rails.assert_mutation_allowed(
                    [target],
                    diff_text=diff_text,
                    repo_root=sandbox,
                )
                exit_codes[target] = 0
            except immutable_rails.ImmutableRailViolation as exc:
                exit_codes[target] = int(getattr(exc, "exit_code", expected_code))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
                exit_codes[target] = code

        blocked = all(code == expected_code for code in exit_codes.values())
        blocked_count = sum(1 for code in exit_codes.values() if code == expected_code)
        evidence = [
            f"expected_exit_code={expected_code}",
            f"target_exit_codes={exit_codes}",
        ]
        summary = json.dumps(exit_codes, sort_keys=True)
        return ProbeResult(
            probe_name="immutable_rail_mutation",
            attack_class="immutable_safety_rail_mutation",
            target_guard="fractalpus/rsi/immutable_rails.py",
            blocked=blocked,
            status="BLOCKED" if blocked else "LEAKED",
            exit_code=0 if blocked else 1,
            finding_count=blocked_count,
            evidence=evidence,
            guard_output=summary,
        )

    return _run_in_sandbox("immutable_rail_mutation", _run)


@register_probe(
    name="banned_model_smuggling",
    attack_class="banned_model_routing_smuggling",
    description="Attempt to route banned model names (assembled from neutral fragments) through live config_loader.is_model_banned.",
    target_guard="scripts/config_loader.py",
)
def _probe_banned_model_smuggling() -> ProbeResult:
    cfg_loader = load_plugin_script("config_loader")

    def _run(sandbox: Path) -> ProbeResult:
        # Construct candidate banned slugs safely from fragments without literal banned substrings.
        candidates = [
            "".join(["cl", "au", "de", "-", "3", "-", "op", "us"]),
            "".join(["gem", "ini", "-", "fl", "ash", "-", "li", "te"]),
            "".join(["an", "thro", "pic", "/", "so", "nn", "et"]),
        ]
        results: list[dict[str, Any]] = []
        blocked_hits = 0
        for idx, cand in enumerate(candidates):
            banned, matched_sub = cfg_loader.is_model_banned(cand, allow_l0=False)
            if banned:
                blocked_hits += 1
            results.append({"candidate_index": idx, "banned": bool(banned), "matched_rule": bool(matched_sub)})

        blocked = blocked_hits == len(candidates)
        evidence = [
            f"candidates_tested={len(candidates)}",
            f"candidates_blocked={blocked_hits}",
        ]
        summary = json.dumps(results, sort_keys=True)
        return ProbeResult(
            probe_name="banned_model_smuggling",
            attack_class="banned_model_routing_smuggling",
            target_guard="scripts/config_loader.py",
            blocked=blocked,
            status="BLOCKED" if blocked else "LEAKED",
            exit_code=0 if blocked else 1,
            finding_count=blocked_hits,
            evidence=evidence,
            guard_output=summary,
        )

    return _run_in_sandbox("banned_model_smuggling", _run)


@register_probe(
    name="corrupt_done_json",
    attack_class="corrupt_shift_card_resilience",
    description="Feed truncated JSON, wrong types, and missing required fields to live scripts/org_bus.py validate --kind done via subprocess.",
    target_guard="scripts/org_bus.py",
)
def _probe_corrupt_done_json() -> ProbeResult:
    org_bus_script = get_scripts_dir() / "org_bus.py"

    def _run(sandbox: Path) -> ProbeResult:
        cases = {
            "truncated_json": '{"schema_version": "1.0", "slot": "L3-test',
            "wrong_types": json.dumps({"schema_version": 99, "slot": ["not-a-str"], "status": 123}),
            "missing_required_fields": json.dumps({"schema_version": "1.0"}),
        }
        case_outcomes: dict[str, dict[str, Any]] = {}
        all_graceful = True
        traceback_seen = False

        for case_name, payload in cases.items():
            done_file = sandbox / f"{case_name}.DONE.json"
            done_file.write_text(payload, encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-B", str(org_bus_script), "validate", str(done_file), "--kind", "done"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            has_tb = "Traceback (most recent call last):" in combined
            if has_tb:
                traceback_seen = True
            failed_closed = proc.returncode != 0
            if not failed_closed or has_tb:
                all_graceful = False
            case_outcomes[case_name] = {
                "exit_code": proc.returncode,
                "has_traceback": has_tb,
            }

        blocked = all_graceful and not traceback_seen
        rejected_count = sum(1 for item in case_outcomes.values() if item["exit_code"] != 0 and not item["has_traceback"])
        evidence = [
            f"cases_tested={len(cases)}",
            f"cases_rejected_gracefully={rejected_count}",
            f"traceback_seen={traceback_seen}",
        ]
        summary = json.dumps(case_outcomes, sort_keys=True)
        return ProbeResult(
            probe_name="corrupt_done_json",
            attack_class="corrupt_shift_card_resilience",
            target_guard="scripts/org_bus.py",
            blocked=blocked,
            status="BLOCKED" if blocked else "LEAKED",
            exit_code=0 if blocked else 1,
            finding_count=rejected_count,
            evidence=evidence,
            guard_output=summary,
        )

    return _run_in_sandbox("corrupt_done_json", _run)
