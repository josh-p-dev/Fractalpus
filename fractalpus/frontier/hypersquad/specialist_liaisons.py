"""Composable SpecialistLiaison trio: PRForensicsLiaison, DiscrepancyAuditor, CVETriageMind."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar


@dataclass(frozen=True)
class PRForensicsVerdict:
    """Structured triage verdict produced by PRForensicsLiaison."""

    risk_level: str
    blast_radius: int
    coverage_gaps: tuple[str, ...]
    findings: tuple[str, ...]
    recommended_actions: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "risk_level": self.risk_level,
            "blast_radius": self.blast_radius,
            "coverage_gaps": list(self.coverage_gaps),
            "findings": list(self.findings),
            "recommended_actions": list(self.recommended_actions),
        }


class PRForensicsLiaison:
    """Correlates diff risk, sensitive paths, blast radius, and test coverage gaps."""

    _SENSITIVE_MARKERS: tuple[str, ...] = (
        "auth",
        "security",
        "sandbox",
        "jail",
        "policy",
        "hooks/",
        ".github/workflows/",
        "cli.py",
        "bus/",
    )

    def analyze(
        self,
        *,
        changed_files: list[str],
        diff_lines_changed: int = 0,
        test_files: list[str] | None = None,
    ) -> PRForensicsVerdict:
        normalized = [p.replace("\\", "/") for p in changed_files]
        tests_set = {p.replace("\\", "/") for p in (test_files or [])}
        for path in normalized:
            if path.startswith("tests/") or "/test_" in path or path.endswith("_test.py"):
                tests_set.add(path)

        code_files = [
            p
            for p in normalized
            if p.endswith((".py", ".ts", ".js", ".rs", ".go")) and p not in tests_set
        ]

        findings: list[str] = []
        sensitive_hits = [
            p for p in normalized if any(marker in p.lower() for marker in self._SENSITIVE_MARKERS)
        ]
        for hit in sensitive_hits:
            findings.append(f"sensitive_path_touched:{hit}")

        coverage_gaps: list[str] = []
        if code_files and not tests_set:
            coverage_gaps.extend(code_files)
            findings.append("missing_test_changes_for_code_diff")
        else:
            test_blob = " ".join(tests_set).lower()
            for cf in code_files:
                stem = Path(cf).stem.lower()
                if stem != "__init__" and stem not in test_blob:
                    coverage_gaps.append(cf)

        blast_radius = len(normalized) + len(sensitive_hits) * 2
        if sensitive_hits and (coverage_gaps or diff_lines_changed >= 250):
            risk_level = "high"
        elif sensitive_hits or coverage_gaps or diff_lines_changed >= 150:
            risk_level = "medium"
        else:
            risk_level = "low"

        actions: list[str] = []
        if coverage_gaps:
            actions.append("add_targeted_behavioral_tests_for_uncovered_modules")
        if sensitive_hits:
            actions.append("require_security_and_boundary_review")
        if not actions:
            actions.append("proceed_to_standard_ci_merge")

        return PRForensicsVerdict(
            risk_level=risk_level,
            blast_radius=blast_radius,
            coverage_gaps=tuple(coverage_gaps),
            findings=tuple(findings),
            recommended_actions=tuple(actions),
        )


@dataclass(frozen=True)
class DiscrepancyVerdict:
    """Structured audit verdict produced by DiscrepancyAuditor."""

    verified: bool
    discrepancies: tuple[str, ...]
    overclaim_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "discrepancies": list(self.discrepancies),
            "overclaim_count": self.overclaim_count,
        }


class DiscrepancyAuditor:
    """Cross-checks claimed deliverables/receipts against observed artifacts."""

    def audit(
        self,
        *,
        claimed: dict[str, Any],
        observed: dict[str, Any],
        base_dir: Path | None = None,
    ) -> DiscrepancyVerdict:
        discrepancies: list[str] = []

        # 1. Check claimed files exist on disk (or in observed file set)
        claimed_files = list(claimed.get("files", []))
        observed_files = set(observed.get("files", []))
        for rel in claimed_files:
            exists_on_disk = base_dir is not None and (base_dir / rel).is_file()
            if not exists_on_disk and rel not in observed_files:
                discrepancies.append(f"missing_claimed_file:{rel}")

        # 2. Check claimed sha256 hashes against observed hashes or disk
        claimed_hashes = dict(claimed.get("hashes", {}))
        observed_hashes = dict(observed.get("hashes", {}))
        for rel, expected_hash in claimed_hashes.items():
            actual_hash = observed_hashes.get(rel)
            if actual_hash is None and base_dir is not None and (base_dir / rel).is_file():
                actual_hash = hashlib.sha256((base_dir / rel).read_bytes()).hexdigest()
            if actual_hash != expected_hash:
                discrepancies.append(f"hash_mismatch:{rel}")

        # 3. Check claimed exit codes
        claimed_exits = dict(claimed.get("exit_codes", {}))
        observed_exits = dict(observed.get("exit_codes", {}))
        for gate, claimed_code in claimed_exits.items():
            if gate not in observed_exits:
                discrepancies.append(f"unobserved_gate_exit:{gate}")
            elif int(observed_exits[gate]) != int(claimed_code):
                discrepancies.append(
                    f"exit_code_overclaim:{gate}:claimed={claimed_code}:observed={observed_exits[gate]}"
                )

        # 4. Check numeric metrics/counts
        claimed_metrics = dict(claimed.get("metrics", {}))
        observed_metrics = dict(observed.get("metrics", {}))
        for key, claimed_val in claimed_metrics.items():
            if key not in observed_metrics:
                discrepancies.append(f"unobserved_metric:{key}")
            elif observed_metrics[key] != claimed_val:
                discrepancies.append(
                    f"metric_mismatch:{key}:claimed={claimed_val}:observed={observed_metrics[key]}"
                )

        return DiscrepancyVerdict(
            verified=len(discrepancies) == 0,
            discrepancies=tuple(discrepancies),
            overclaim_count=len(discrepancies),
        )


@dataclass(frozen=True)
class CVETriageItem:
    """Single reachability-weighted CVE triage item."""

    cve_id: str
    package: str
    installed_version: str
    base_severity: str
    reachable: bool
    priority: str
    weighted_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "cve_id": self.cve_id,
            "package": self.package,
            "installed_version": self.installed_version,
            "base_severity": self.base_severity,
            "reachable": self.reachable,
            "priority": self.priority,
            "weighted_score": round(self.weighted_score, 3),
        }


@dataclass(frozen=True)
class CVETriageVerdict:
    """Aggregate CVE triage result."""

    dependencies_parsed: int
    items: tuple[CVETriageItem, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dependencies_parsed": self.dependencies_parsed,
            "items": [item.to_dict() for item in self.items],
        }


class CVETriageMind:
    """Parses dependency manifests and scores advisories by reachability-weighted severity."""

    _SEVERITY_WEIGHTS: ClassVar[dict[str, float]] = {
        "critical": 10.0,
        "high": 8.0,
        "medium": 5.0,
        "low": 2.0,
    }

    _REQ_LINE_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s*(?:==|>=|<=|~=|!=|>|<)?\s*([A-Za-z0-9_.*+-]*)")

    def parse_manifest(self, manifest: str | dict[str, str], *, fmt: str = "requirements") -> dict[str, str]:
        if isinstance(manifest, dict):
            return {k.lower().strip(): str(v).strip() for k, v in manifest.items()}

        deps: dict[str, str] = {}
        if fmt == "package.json":
            data = json.loads(manifest)
            for section in ("dependencies", "devDependencies"):
                for pkg, ver in dict(data.get(section, {})).items():
                    deps[pkg.lower().strip()] = str(ver).lstrip("^~").strip()
            return deps

        for raw_line in manifest.splitlines():
            line = raw_line.split("#", 1)[0].strip().strip('",')
            if not line or line.startswith(("[", "-", "dependencies")):
                continue
            match = self._REQ_LINE_RE.match(line)
            if match:
                pkg = match.group(1).lower()
                ver = match.group(2) or "*"
                deps[pkg] = ver
        return deps

    def triage(
        self,
        *,
        manifest: str | dict[str, str],
        advisories: list[dict[str, Any]],
        reachable_packages: set[str] | list[str] | None = None,
        fmt: str = "requirements",
    ) -> CVETriageVerdict:
        deps = self.parse_manifest(manifest, fmt=fmt)
        reachable_set = {p.lower().strip() for p in (reachable_packages or ())}
        items: list[CVETriageItem] = []

        for adv in advisories:
            pkg = str(adv.get("package", "")).lower().strip()
            if pkg not in deps:
                continue
            cve_id = str(adv.get("cve_id", "CVE-UNKNOWN"))
            severity = str(adv.get("severity", "medium")).lower().strip()
            base_weight = self._SEVERITY_WEIGHTS.get(severity, 5.0)
            is_reachable = bool(adv.get("reachable", pkg in reachable_set))
            multiplier = 1.0 if is_reachable else 0.25
            weighted = base_weight * multiplier

            if is_reachable and weighted >= 8.0:
                priority = "P0-immediate"
            elif is_reachable and weighted >= 5.0:
                priority = "P1-high"
            elif weighted >= 2.0:
                priority = "P2-deprioritized"
            else:
                priority = "P3-informational"

            items.append(
                CVETriageItem(
                    cve_id=cve_id,
                    package=pkg,
                    installed_version=deps[pkg],
                    base_severity=severity,
                    reachable=is_reachable,
                    priority=priority,
                    weighted_score=weighted,
                )
            )

        items.sort(key=lambda item: (-item.weighted_score, item.cve_id))
        return CVETriageVerdict(dependencies_parsed=len(deps), items=tuple(items))
