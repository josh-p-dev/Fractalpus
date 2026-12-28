"""AmbitionMaxxing Planner Council engine producing sealed PlanContractV1 artifacts.

Composes:
  - ``fractalpus.specialization.personas`` (``PersonaPromptCompiler``, ``BigFiveVector``)
  - ``fractalpus.intel.openrouter_client`` (uncapped ``:floor`` OpenRouter client)
  - ``scripts/invoke_astra_portable.py`` (cross-family red-team when core/hooks/bus/security
    rails are in scope)
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

from fractalpus._paths import get_scripts_dir
from fractalpus.intel.openrouter_client import OpenRouterClient, openrouter_pricing_info
from fractalpus.planner_council.contract import (
    PlanContractV1,
    normalize_repo_path,
    requires_cross_family_redteam,
    seal_plan_contract,
)
from fractalpus.specialization.personas import BigFiveVector, PersonaPromptCompiler

# Canonical AmbitionMaxxing council dyad vectors (zero duplicated BigFive math)
A1_BOLD_PROPOSER = BigFiveVector(E=1.0, A=1.0, C=1.0, N=-1.0, O=1.0)
A2_ANTAGONISTIC_SKEPTIC = BigFiveVector(E=1.0, A=-1.0, C=1.0, N=-1.0, O=1.0)

_FLOOR_PROVIDER_POLICY: dict[str, Any] = {
    "sort": "price",
    "allow_fallbacks": True,
}

_A1_CRAFT_LENS = (
    "Role: AmbitionMaxxing Bold Proposer (a_1). Output STRICT JSON with keys: "
    "intent (str), alternatives_rejected (list[str], >=1 concrete alternative + why rejected), "
    "invariants (list[str], >=1 hard behavioral invariant), "
    "verification (list[str], >=1 live/behavioral verification command), "
    "consumer_wiring_proof ({producer_paths: list[str], runtime_callers: list[str], autonomic_trigger: str}). "
    "Refuse toy proxies and shelfware."
)

_A2_CRAFT_LENS = (
    "Role: AmbitionMaxxing Antagonistic Skeptic (a_2). Stress-test a_1's proposal for "
    "premise breaks, unwired shelfware, proxy substitution, missing edge cases, and weak verification. "
    "Taste & Root-Collapse Ambition Mandate: before sealing any PlanContractV1, do NOT act as a timid "
    "safety reviewer — explicitly challenge whether 80-90% of the proposed scope is cargo-culting or "
    "symptom-chasing, and test whether a single deeper root architectural unlock eliminates multiple "
    "items at once. Capture rejected symptom-level patches in alternatives_rejected and sharpen the "
    "collapsed root objective in intent without adding bloat. "
    "Output STRICT JSON with keys: "
    "verdict ('SEALED' or 'CONTESTED'), "
    "critique (str), "
    "intent (str), "
    "alternatives_rejected (list[str]), "
    "invariants (list[str]), "
    "verification (list[str]), "
    "consumer_wiring_proof ({producer_paths: list[str], runtime_callers: list[str], autonomic_trigger: str}). "
    "Emit 'CONTESTED' if any P0 flaw remains unresolved."
)

LLMRunner = Callable[[str, str, str], Mapping[str, Any]]
AstraRunner = Callable[[dict[str, Any]], Mapping[str, Any]]


def _resolve_default_model() -> str:
    """Resolve OpenRouter default model from SSOT pricing/config metadata (no hardcoded slugs)."""
    return str(openrouter_pricing_info()["default_model"])


def _resolve_invoke_astra_script(repo_root: Path) -> Path | None:
    """Resolve invoke_astra_portable.py from installed plugin/package root first, then repo fallback."""
    candidates: list[Path] = []
    try:
        candidates.append(get_scripts_dir() / "invoke_astra_portable.py")
    except Exception:
        pass
    candidates.append(repo_root / "scripts" / "invoke_astra_portable.py")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _resolve_peer_sniper_label(repo_root: Path) -> str:
    """Resolve configured peer sniper model label dynamically."""
    try:
        from scripts import config_loader

        resolved = config_loader.resolve_model("peer_sniper", cwd=repo_root)
        if isinstance(resolved, str) and resolved.strip():
            return resolved.strip()
    except Exception:
        pass
    return "peer_sniper"


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _extract_str_list(raw: Any, fallback: Sequence[str] = ()) -> list[str]:
    if isinstance(raw, (list, tuple)):
        cleaned = [str(x).strip() for x in raw if isinstance(x, str) and x.strip()]
        if cleaned:
            return cleaned
    return [str(x).strip() for x in fallback if str(x).strip()]


def _extract_cwp(raw: Any, fallback: Mapping[str, Any] | None = None) -> dict[str, Any]:
    src = raw if isinstance(raw, Mapping) else {}
    fb = fallback if isinstance(fallback, Mapping) else {}
    return {
        "producer_paths": _extract_str_list(src.get("producer_paths"), fb.get("producer_paths", ())),
        "runtime_callers": _extract_str_list(src.get("runtime_callers"), fb.get("runtime_callers", ())),
        "autonomic_trigger": str(src.get("autonomic_trigger") or fb.get("autonomic_trigger") or "").strip(),
    }


@dataclass(frozen=True)
class CouncilRunResult:
    """Result from executing the AmbitionMaxxing Planner Council."""

    ok: bool
    contract: PlanContractV1 | None
    a1_proposal: dict[str, Any] = field(default_factory=dict)
    a2_critique: dict[str, Any] = field(default_factory=dict)
    cross_family_report: dict[str, Any] | None = None
    cross_family_sha256: str | None = None
    requires_cross_family: bool = False
    saved_path: str | None = None
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "contract": self.contract.to_dict() if self.contract is not None else None,
            "a1_proposal": self.a1_proposal,
            "a2_critique": self.a2_critique,
            "cross_family_report": self.cross_family_report,
            "cross_family_sha256": self.cross_family_sha256,
            "requires_cross_family": self.requires_cross_family,
            "saved_path": self.saved_path,
            "errors": list(self.errors),
        }


class PlannerCouncilEngine:
    """Runs a_1 Bold Proposer vs a_2 Antagonistic Skeptic (+ optional Astra red-team)."""

    def __init__(
        self,
        *,
        repo_root: str | Path = ".",
        llm_runner: LLMRunner | None = None,
        astra_runner: AstraRunner | None = None,
        openrouter_client: OpenRouterClient | None = None,
        model: str | None = None,
        allow_live_clients: str | bool = "auto",
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.model = model or _resolve_default_model()
        self.allow_live_clients = allow_live_clients
        self._llm_runner = llm_runner
        self._astra_runner = astra_runner
        self._openrouter_client = openrouter_client

    def _default_llm_runner(self, seat: str, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        if self.allow_live_clients is False:
            raise RuntimeError(f"live_llm_disabled_for_seat:{seat}")
        client = self._openrouter_client or OpenRouterClient(
            daily_budget_usd=None,
            auto_provider_routing=True,
            fail_open=True,
        )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        # Uncapped :floor routing: NO max_tokens, NO reasoning.effort="none", NO USD cap.
        result, _raw = client._execute_completion(
            messages,
            model=self.model,
            temperature=0.35 if seat == "a_1" else 0.1,
            max_tokens=None,
            response_format={"type": "json_object"},
            provider=dict(_FLOOR_PROVIDER_POLICY),
            reasoning=None,
        )
        if not result.ok:
            raise RuntimeError(f"openrouter_seat_{seat}_failed:{result.error or 'unknown'}")
        parsed = json.loads(result.text)
        if not isinstance(parsed, dict):
            raise ValueError(f"openrouter_seat_{seat}_non_object_json")
        return parsed

    def _default_astra_runner(self, context: dict[str, Any]) -> dict[str, Any]:
        if self.allow_live_clients is False:
            raise RuntimeError("live_astra_disabled")
        script_path = _resolve_invoke_astra_script(self.repo_root)
        if script_path is None:
            return {
                "verdict": "UNAVAILABLE",
                "status": "UNAVAILABLE",
                "findings": [
                    f"invoke_astra_portable.py not found in package root or {self.repo_root / 'scripts'}"
                ],
            }
        prompt = (
            "Red-team this proposed PlanContractV1 covering core/hooks/bus/security rails. "
            "Identify P0 flaws, scope-laundering vectors, or bypass paths. "
            "Reply with concise JSON containing keys: verdict ('SEALED'|'CONTESTED'), findings (list[str]).\n\n"
            + json.dumps(context, indent=2, sort_keys=True)
        )
        with tempfile.TemporaryDirectory(prefix="plan_council_astra_") as tmp_dir:
            out_path = Path(tmp_dir) / "astra_redteam.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(script_path),
                    "--mode",
                    "audit",
                    "--cwd",
                    str(self.repo_root),
                    "--prompt",
                    prompt,
                    "--output",
                    str(out_path),
                ],
                cwd=str(self.repo_root),
                capture_output=True,
                text=True,
                check=False,
                timeout=300,
            )
            if proc.returncode != 0 or not out_path.is_file():
                err_detail = proc.stderr.strip()[:240]
                if not err_detail and proc.stdout.strip():
                    try:
                        stdout_obj = json.loads(proc.stdout.strip().splitlines()[-1])
                        if isinstance(stdout_obj, dict) and stdout_obj.get("error"):
                            err_detail = str(stdout_obj["error"])[:240]
                    except (json.JSONDecodeError, ValueError, TypeError):
                        err_detail = proc.stdout.strip()[:240]
                raise RuntimeError(
                    f"astra_redteam_failed:rc={proc.returncode}:{err_detail}"
                )
            text = out_path.read_text(encoding="utf-8").strip()
            try:
                decoded = json.loads(text)
            except json.JSONDecodeError:
                decoded = {"verdict": "CONTESTED", "raw_report": text}
            if not isinstance(decoded, dict):
                return {"verdict": "CONTESTED", "raw_report": text}
            return decoded

    def run_council(
        self,
        *,
        work_id: str,
        repo: str,
        base_sha: str,
        owned_globs: Sequence[str],
        intent: str,
        context_summary: str = "",
        expiry_hours: float = 72.0,
        output_path: str | Path | None = None,
        now_utc: datetime | None = None,
    ) -> CouncilRunResult:
        """Execute a_1 -> a_2 (+ Astra when triggered) and return a sealed PlanContractV1."""
        norm_globs = sorted({normalize_repo_path(g) for g in owned_globs})
        needs_cf = requires_cross_family_redteam(norm_globs)
        llm_fn = self._llm_runner or self._default_llm_runner
        astra_fn = self._astra_runner or self._default_astra_runner

        a1_system = PersonaPromptCompiler.compile(
            A1_BOLD_PROPOSER,
            seat="a_1",
            regime="divergent",
            craft_lens=_A1_CRAFT_LENS,
        )
        a1_prompt = json.dumps(
            {
                "work_id": work_id,
                "repo": repo,
                "base_sha": base_sha,
                "owned_globs": norm_globs,
                "intent": intent,
                "context_summary": context_summary,
            },
            indent=2,
            sort_keys=True,
        )
        try:
            a1_out = dict(llm_fn("a_1", a1_system, a1_prompt))
        except Exception as exc:
            return CouncilRunResult(
                ok=False,
                contract=None,
                requires_cross_family=needs_cf,
                errors=(f"a1_failed:{exc}",),
            )

        a2_system = PersonaPromptCompiler.compile(
            A2_ANTAGONISTIC_SKEPTIC,
            seat="a_2",
            regime="divergent",
            craft_lens=_A2_CRAFT_LENS,
        )
        a2_prompt = json.dumps(
            {
                "work_id": work_id,
                "repo": repo,
                "base_sha": base_sha,
                "owned_globs": norm_globs,
                "intent": intent,
                "context_summary": context_summary,
                "a1_proposal": a1_out,
            },
            indent=2,
            sort_keys=True,
        )
        try:
            a2_out = dict(llm_fn("a_2", a2_system, a2_prompt))
        except Exception as exc:
            return CouncilRunResult(
                ok=False,
                contract=None,
                a1_proposal=a1_out,
                requires_cross_family=needs_cf,
                errors=(f"a2_failed:{exc}",),
            )

        a2_verdict = str(a2_out.get("verdict") or "CONTESTED").strip().upper()
        council_seats = [
            f"a_1:{A1_BOLD_PROPOSER.pole_code}",
            f"a_2:{A2_ANTAGONISTIC_SKEPTIC.pole_code}",
        ]

        cf_report: dict[str, Any] | None = None
        cf_sha: str | None = None
        if needs_cf:
            try:
                cf_report = dict(
                    astra_fn(
                        {
                            "work_id": work_id,
                            "repo": repo,
                            "base_sha": base_sha,
                            "owned_globs": norm_globs,
                            "a1_proposal": a1_out,
                            "a2_critique": a2_out,
                        }
                    )
                )
            except Exception as exc:
                return CouncilRunResult(
                    ok=False,
                    contract=None,
                    a1_proposal=a1_out,
                    a2_critique=a2_out,
                    requires_cross_family=True,
                    errors=(f"cross_family_failed:{exc}",),
                )
            cf_verdict = str(cf_report.get("verdict") or "CONTESTED").strip().upper()
            cf_sha = _sha256_canonical(cf_report)
            peer_label = _resolve_peer_sniper_label(self.repo_root)
            council_seats.append(f"cross_family:{peer_label}")
            if cf_verdict != "SEALED":
                return CouncilRunResult(
                    ok=False,
                    contract=None,
                    a1_proposal=a1_out,
                    a2_critique=a2_out,
                    cross_family_report=cf_report,
                    cross_family_sha256=cf_sha,
                    requires_cross_family=True,
                    errors=(f"cross_family_not_sealed:{cf_verdict}",),
                )

        if a2_verdict != "SEALED":
            return CouncilRunResult(
                ok=False,
                contract=None,
                a1_proposal=a1_out,
                a2_critique=a2_out,
                cross_family_report=cf_report,
                cross_family_sha256=cf_sha,
                requires_cross_family=needs_cf,
                errors=(f"a2_skeptic_not_sealed:{a2_verdict}",),
            )

        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        expiry_ts = (now + timedelta(hours=float(expiry_hours))).isoformat().replace("+00:00", "Z")
        final_intent = str(a2_out.get("intent") or a1_out.get("intent") or intent).strip()
        alternatives = _extract_str_list(
            a2_out.get("alternatives_rejected"),
            a1_out.get("alternatives_rejected", ()),
        )
        invariants = _extract_str_list(
            a2_out.get("invariants"),
            a1_out.get("invariants", ()),
        )
        verification = _extract_str_list(
            a2_out.get("verification"),
            a1_out.get("verification", ()),
        )
        cwp = _extract_cwp(
            a2_out.get("consumer_wiring_proof"),
            a1_out.get("consumer_wiring_proof"),
        )

        try:
            contract = seal_plan_contract(
                work_id=work_id,
                repo=repo,
                base_sha=base_sha,
                owned_globs=norm_globs,
                intent=final_intent,
                alternatives_rejected=alternatives,
                invariants=invariants,
                verification=verification,
                consumer_wiring_proof=cwp,
                council_seats=council_seats,
                independent_verifier=f"a_2:{A2_ANTAGONISTIC_SKEPTIC.pole_code}",
                a2_skeptic_verdict=a2_verdict,
                cross_family_sha256=cf_sha,
                sealed_utc=now.isoformat().replace("+00:00", "Z"),
                expiry=expiry_ts,
            )
        except ValueError as exc:
            return CouncilRunResult(
                ok=False,
                contract=None,
                a1_proposal=a1_out,
                a2_critique=a2_out,
                cross_family_report=cf_report,
                cross_family_sha256=cf_sha,
                requires_cross_family=needs_cf,
                errors=(f"seal_failed:{exc}",),
            )

        saved_path: str | None = None
        if output_path is not None:
            saved_path = str(contract.save_atomic(output_path))

        return CouncilRunResult(
            ok=True,
            contract=contract,
            a1_proposal=a1_out,
            a2_critique=a2_out,
            cross_family_report=cf_report,
            cross_family_sha256=cf_sha,
            requires_cross_family=needs_cf,
            saved_path=saved_path,
        )


def run_planner_council(**kwargs: Any) -> CouncilRunResult:
    """Convenience wrapper instantiating PlannerCouncilEngine and running the council."""
    engine_keys = {
        "repo_root",
        "llm_runner",
        "astra_runner",
        "openrouter_client",
        "model",
        "allow_live_clients",
    }
    engine_kwargs = {k: v for k, v in kwargs.items() if k in engine_keys}
    run_kwargs = {k: v for k, v in kwargs.items() if k not in engine_keys}
    return PlannerCouncilEngine(**engine_kwargs).run_council(**run_kwargs)


__all__ = [
    "A1_BOLD_PROPOSER",
    "A2_ANTAGONISTIC_SKEPTIC",
    "AstraRunner",
    "CouncilRunResult",
    "LLMRunner",
    "PlannerCouncilEngine",
    "run_planner_council",
]
