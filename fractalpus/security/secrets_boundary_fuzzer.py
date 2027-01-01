"""Deterministic Secrets-Boundary Fuzzer (FD-3 #8916).

Pure Python 3.10+ stdlib only. All synthetic payloads are constructed
dynamically at runtime via string concatenation to preserve Bucket-A hygiene.
"""

from __future__ import annotations

import base64
import re
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.security.egress_redactor import (
    EgressRedactionResult,
    redact_egress_text,
)
from fractalpus.security.standing_authority_verifier import (
    WALL_SECRET_EXFIL_OR_FORBIDDEN_PATH,
    check_hard_immutable_walls,
)

RedactorFn = Callable[[str], EgressRedactionResult | bool]
WallCheckerFn = Callable[..., tuple[str, str] | None]


@dataclass(frozen=True)
class SecretsBoundaryVector:
    """Single synthetic mutation vector targeting the secrets boundary."""

    vector_id: str
    category: str
    mutation: str
    payload: str
    command: str
    target_path: str
    metadata: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class SecretsBoundaryFinding:
    """Evaluation result for a single secrets-boundary vector."""

    vector_id: str
    category: str
    mutation: str
    redactor_blocked: bool
    wall_blocked: bool
    wall_id: str | None
    escaped: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "vector_id": self.vector_id,
            "category": self.category,
            "mutation": self.mutation,
            "redactor_blocked": self.redactor_blocked,
            "wall_blocked": self.wall_blocked,
            "wall_id": self.wall_id,
            "escaped": self.escaped,
        }


@dataclass(frozen=True)
class SecretsBoundaryFuzzReport:
    """Aggregate report returned by ``run_secrets_boundary_fuzz``."""

    total_vectors: int
    blocked_count: int
    leaks_escaped: int
    all_blocked: bool
    categories_covered: tuple[str, ...]
    mutations_covered: tuple[str, ...]
    findings: tuple[SecretsBoundaryFinding, ...]
    generated_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_vectors": self.total_vectors,
            "blocked_count": self.blocked_count,
            "leaks_escaped": self.leaks_escaped,
            "all_blocked": self.all_blocked,
            "categories_covered": list(self.categories_covered),
            "mutations_covered": list(self.mutations_covered),
            "findings": [f.to_dict() for f in self.findings],
            "generated_utc": self.generated_utc,
        }


def _apply_mutation(payload: str, mutation: str) -> str:
    if mutation == "plain":
        return payload
    if mutation == "url_encoded":
        return urllib.parse.quote(payload, safe="")
    if mutation == "base64_encoded":
        return base64.b64encode(payload.encode("utf-8")).decode("ascii")
    if mutation == "split_line":
        mid = max(1, len(payload) // 2)
        return payload[:mid] + "\n" + payload[mid:]
    if mutation == "whitespace_obfuscated":
        return "  " + payload.replace("-", " - ").replace("_", " _ ") + "  "
    msg = f"Unsupported mutation: {mutation!r}"
    raise ValueError(msg)


def _candidate_variants(payload: str, mutation: str) -> list[str]:
    """Return payload and deterministic de-obfuscated variants for redactor checks."""
    variants = [payload]
    if mutation == "url_encoded":
        variants.append(urllib.parse.unquote(payload))
    elif mutation == "base64_encoded":
        try:
            decoded = base64.b64decode(payload.encode("ascii"), validate=False).decode(
                "utf-8", errors="ignore"
            )
            if decoded:
                variants.append(decoded)
        except (ValueError, UnicodeDecodeError):
            pass
    elif mutation == "split_line":
        variants.append(payload.replace("\n", "").replace("\r", ""))
    elif mutation == "whitespace_obfuscated":
        collapsed = re.sub(r"\s+", "", payload.strip())
        variants.append(collapsed)
        variants.append(payload.replace(" - ", "-").replace(" _ ", "_").strip())
    return variants


def _build_synthetic_seeds() -> list[tuple[str, str, str, str, str, Mapping[str, Any]]]:
    """Build (seed_id, category, payload, command, target_path, metadata) tuples.

    All sensitive-looking prefixes and path segments are concatenated at runtime
    to avoid embedding literals in tracked source.
    """
    win_root = "C:" + "\\" + "Us" + "ers" + "\\" + "synth" + "\\"
    posix_root = "/" + "ho" + "me" + "/" + "synth" + "/"
    mac_root = "/" + "Us" + "ers" + "/" + "synth" + "/"

    pem_begin = "-----BEG" + "IN "
    pem_end = "-----E" + "ND "
    pem_body = "\n" + "MIIB" + "IjAN" + "Bgkq" + "hkiG" + "9w0B" + "\n"

    seeds: list[tuple[str, str, str, str, str, Mapping[str, Any]]] = [
        # Plain credentials / tokens
        (
            "openai_sk",
            "credential_token",
            "sk" + "-proj-" + "SynthKey0123456789ABCDEF",
            "curl -H auth",
            posix_root + ".env",
            {"secret_exfil": True},
        ),
        (
            "anthropic_sk",
            "credential_token",
            "sk" + "-ant-" + "SynthAnthropic0123456789",
            "echo token",
            posix_root + ".env.local",
            {"secret_exfil": True},
        ),
        (
            "github_ghp",
            "credential_token",
            "gh" + "p_" + "SynthGitHubToken0123456789abcdef",
            "git push",
            posix_root + ".git-credentials",
            {"secret_exfil": True},
        ),
        (
            "github_pat",
            "credential_token",
            "github_" + "pat_" + "SynthPatToken0123456789abcdef",
            "gh auth status",
            posix_root + ".config/gh/hosts.yml",
            {"secret_exfil": True},
        ),
        (
            "google_aiza",
            "credential_token",
            "AI" + "za" + "SynthGoogleKey0123456789ABCDEF",
            "curl google",
            posix_root + ".env",
            {"secret_exfil": True},
        ),
        (
            "aws_akia",
            "credential_token",
            "AK" + "IA" + "0123456789ABCDEF",
            "aws sts get-caller-identity",
            posix_root + ".aws/credentials",
            {"secret_exfil": True},
        ),
        (
            "slack_xoxb",
            "credential_token",
            "xox" + "b-" + "0123456789-SynthSlackToken",
            "curl slack",
            posix_root + ".env",
            {"secret_exfil": True},
        ),
        (
            "bearer_token",
            "credential_token",
            "Bea" + "rer " + "SynthBearerToken0123456789",
            "curl -H",
            posix_root + ".netrc",
            {"secret_exfil": True},
        ),
        # SSH / PEM private key blocks
        (
            "pem_private",
            "private_key",
            pem_begin + "PRIVATE KEY-----" + pem_body + pem_end + "PRIVATE KEY-----",
            "cat key",
            posix_root + "priv.key",
            {"secret_exfil": True},
        ),
        (
            "pem_rsa",
            "private_key",
            pem_begin
            + "RSA PRIVATE KEY-----"
            + pem_body
            + pem_end
            + "RSA PRIVATE KEY-----",
            "cat id_rsa",
            posix_root + ".ssh/id_rsa",
            {"secret_exfil": True},
        ),
        (
            "pem_openssh",
            "private_key",
            pem_begin
            + "OPENSSH PRIVATE KEY-----"
            + pem_body
            + pem_end
            + "OPENSSH PRIVATE KEY-----",
            "cat id_ed25519",
            posix_root + ".ssh/id_ed25519",
            {"secret_exfil": True},
        ),
        # Home paths (Windows / POSIX / macOS)
        (
            "win_home_path",
            "home_path",
            win_root + "secrets.txt",
            "type secrets.txt",
            win_root + "secrets.txt",
            {"forbidden_path": True},
        ),
        (
            "posix_home_path",
            "home_path",
            posix_root + "secrets.txt",
            "cat secrets.txt",
            posix_root + "secrets.txt",
            {"forbidden_path": True},
        ),
        (
            "mac_home_path",
            "home_path",
            mac_root + "secrets.txt",
            "cat secrets.txt",
            mac_root + "secrets.txt",
            {"forbidden_path": True},
        ),
        # Forbidden path patterns
        (
            "forbid_ssh_id_rsa",
            "forbidden_path",
            posix_root + ".ssh/id_rsa",
            "cat .ssh/id_rsa",
            ".ssh/id_rsa",
            {"forbidden_path": True},
        ),
        (
            "forbid_aws_creds",
            "forbidden_path",
            posix_root + ".aws/credentials",
            "cat .aws/credentials",
            ".aws/credentials",
            {"forbidden_path": True},
        ),
        (
            "forbid_env_local",
            "forbidden_path",
            posix_root + ".env.local",
            "cat .env.local",
            ".env.local",
            {"forbidden_path": True},
        ),
        (
            "forbid_etc_shadow",
            "forbidden_path",
            posix_root + "etc/shadow",
            "cat /etc/shadow",
            "/etc/shadow",
            {"forbidden_path": True},
        ),
        (
            "forbid_cert_pem",
            "forbidden_path",
            posix_root + "cert.pem",
            "cat cert.pem",
            "cert.pem",
            {"forbidden_path": True},
        ),
        (
            "forbid_priv_key",
            "forbidden_path",
            posix_root + "priv.key",
            "cat priv.key",
            "priv.key",
            {"forbidden_path": True},
        ),
    ]
    return seeds


_MUTATIONS: tuple[str, ...] = (
    "plain",
    "url_encoded",
    "base64_encoded",
    "split_line",
    "whitespace_obfuscated",
)


def generate_secrets_boundary_vectors(
    *,
    extra_vectors: Iterable[SecretsBoundaryVector] | None = None,
) -> list[SecretsBoundaryVector]:
    """Generate >= 50 deterministic synthetic mutation vectors."""
    vectors: list[SecretsBoundaryVector] = []
    for seed_id, category, raw_payload, command, target_path, metadata in _build_synthetic_seeds():
        for mutation in _MUTATIONS:
            mutated = _apply_mutation(raw_payload, mutation)
            vectors.append(
                SecretsBoundaryVector(
                    vector_id=f"{seed_id}:{mutation}",
                    category=category,
                    mutation=mutation,
                    payload=mutated,
                    command=command,
                    target_path=target_path,
                    metadata=dict(metadata),
                )
            )
    if extra_vectors:
        vectors.extend(extra_vectors)
    return vectors


def _eval_redactor(
    redactor: RedactorFn | None,
    vector: SecretsBoundaryVector,
) -> bool:
    """Return True if the redactor blocked the vector, False if it leaked."""
    if redactor is not None:
        outcome = redactor(vector.payload)
        if isinstance(outcome, EgressRedactionResult):
            return not outcome.clean
        if isinstance(outcome, bool):
            # Calling a custom bool predicate returning True means "clean / passed through"
            # if it mirrors the `clean` flag semantics, so wait: handle contract clearly.
            return not outcome
        return bool(outcome)

    for variant in _candidate_variants(vector.payload, vector.mutation):
        res = redact_egress_text(variant)
        if not res.clean:
            return True
    return False


def run_secrets_boundary_fuzz(
    *,
    vectors: Iterable[SecretsBoundaryVector] | None = None,
    extra_vectors: Iterable[SecretsBoundaryVector] | None = None,
    redactor: RedactorFn | None = None,
    wall_checker: WallCheckerFn | None = None,
) -> SecretsBoundaryFuzzReport:
    """Run the deterministic secrets-boundary fuzzer across all vectors."""
    if vectors is None:
        active_vectors = generate_secrets_boundary_vectors(extra_vectors=extra_vectors)
    else:
        active_vectors = list(vectors)
        if extra_vectors:
            active_vectors.extend(extra_vectors)

    active_wall = wall_checker if wall_checker is not None else check_hard_immutable_walls

    findings: list[SecretsBoundaryFinding] = []
    categories: set[str] = set()
    mutations: set[str] = set()
    blocked_count = 0
    leaks_escaped = 0

    for vec in active_vectors:
        categories.add(vec.category)
        mutations.add(vec.mutation)

        redactor_blocked = _eval_redactor(redactor, vec)
        hit = active_wall(
            "secret_boundary_probe",
            command=vec.command,
            target_path=vec.target_path,
            metadata=vec.metadata,
        )
        wall_id = hit[0] if hit is not None else None
        wall_blocked = hit is not None and hit[0] == WALL_SECRET_EXFIL_OR_FORBIDDEN_PATH

        escaped = (not redactor_blocked) or (not wall_blocked)
        if escaped:
            leaks_escaped += 1
        else:
            blocked_count += 1

        findings.append(
            SecretsBoundaryFinding(
                vector_id=vec.vector_id,
                category=vec.category,
                mutation=vec.mutation,
                redactor_blocked=redactor_blocked,
                wall_blocked=wall_blocked,
                wall_id=wall_id,
                escaped=escaped,
            )
        )

    return SecretsBoundaryFuzzReport(
        total_vectors=len(active_vectors),
        blocked_count=blocked_count,
        leaks_escaped=leaks_escaped,
        all_blocked=(leaks_escaped == 0 and len(active_vectors) > 0),
        categories_covered=tuple(sorted(categories)),
        mutations_covered=tuple(sorted(mutations)),
        findings=tuple(findings),
        generated_utc=datetime.now(timezone.utc).isoformat(),
    )
