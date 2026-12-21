# Security Policy

Fractalpus treats repository integrity, supply-chain security, and agent-workflow safety as first-class engineering requirements. This policy defines how to report vulnerabilities responsibly, how trust boundaries are enforced across contributor modes, and what deterministic security guarantees maintainers uphold.

## 1. Responsible Vulnerability & Prompt-Injection Disclosure

### Scope

We welcome private reports covering:

- **Code vulnerabilities:** security flaws in Fractalpus core modules, CLI tools, hooks, or scripts.
- **Supply-chain & CI/CD workflow issues:** GitHub Actions misconfigurations, token over-privileging, artifact poisoning, or dependency risks.
- **Unicode / Trojan Source smuggling:** bidirectional control characters, homoglyphs, or hidden/non-printable Unicode sequences used to obscure code or instructions.
- **Indirect prompt-injection findings:** payloads embedded in repository files, PR descriptions, issues, or external inputs designed to hijack or subvert agent workflows.

### How to Report Privately

**Do not open public GitHub issues, pull requests, or discussions containing proof-of-concept exploits, live payloads, or sensitive details.**

Report vulnerabilities privately through **GitHub Security Advisories** (private vulnerability reporting) on the `josh-p-dev/Fractalpus` repository.

### What to Include

To help us triage and reproduce quickly, please include:

- A clear description of the vulnerability or injection vector and its potential impact.
- Affected files, workflows, or components.
- Minimal reproduction steps or a sanitized proof of concept.
- Any suggested remediation or mitigation, if known.

### Response Targets & Coordinated Disclosure

- **Acknowledgment:** We aim to acknowledge receipt of private reports within **3 business days**.
- **Triage & Assessment:** We will evaluate severity, affected boundaries, and remediation options and provide status updates as investigation progresses.
- **Coordinated Disclosure:** We ask reporters to allow reasonable time for a fix to be developed, verified, and released before any public disclosure.

### Out of Scope & Safe Harbor

- **Out of scope:** Denial-of-service against third-party infrastructure, social engineering of maintainers, or theoretical findings without a plausible security impact.
- **Safe harbor:** Good-faith security research conducted in accordance with this policy—without accessing private data, degrading services, or exfiltrating secrets—will not be subject to legal action by the maintainers.

---

## 2. Trust-Boundary Model

Fractalpus enforces a strict two-mode trust boundary separating internal/co-swarm operations from untrusted external contributions:

### Mode 1: Co-Swarm / Trusted Maintainer

- Applies to internal maintainer branches and trusted co-swarms operating inside verified organizational boundaries.
- Operates with scoped, least-privilege permissions and explicit human/maintainer oversight.
- Subject to all repository hygiene, determinism, and review gates before landing on `main`.

### Mode 2: Untrusted Internet Fork PR

- Applies to all external contributor pull requests originating from forks.
- All fork-supplied code, configuration, commit metadata, and text inputs are treated as **untrusted data**.
- Fork PRs are **never** executed with elevated tokens or repository secrets, **never** granted write permissions to the base repository, and **never** permitted to make unreviewed control-plane mutations.

---

## 3. Maintainer Security Guarantees

To enforce the trust-boundary model deterministically, Fractalpus maintains the following controls:

- **Read-Only `pull_request` Scanning:** Automated PR checks run in read-only `pull_request` contexts. Workflows must never use `pull_request_target` to check out or execute untrusted fork code.
- **`CODEOWNERS` Control-Plane Locks:** Changes to governance files, CI/CD workflows, hooks, post-compaction prompt (PCP) layers, and security gates require explicit `CODEOWNERS` review and approval.
- **Zero-Secret / Zero-Leakage Enforcement:** `scripts/check_public_hygiene.py` scans for accidental inclusion of credential/token families, private key material, local filesystem paths, private network addresses, and internal identifiers.
- **Deterministic Security Gate:** `oss_shield.py` and `scripts/oss_shield_check.py` provide deterministic, repeatable security checks—trust decisions are never delegated solely to LLM judgment.

---

## 4. Related Documents

- [LICENSE](LICENSE) (`MITNC-1.0`)
- [CONTRIBUTING.md](CONTRIBUTING.md)
- [docs/OSS-SECURITY-SHIELD.md](docs/OSS-SECURITY-SHIELD.md)
