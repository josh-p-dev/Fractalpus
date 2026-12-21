# W26-D: `web_asset_contract` Proof-Carrying Capsule

**Epic:** `#365` | **Ticket:** `#693` | **Sub-Issues:** `#697` (Contract + Capsule), `#698` (Tests + Live Cockpit v2 Dogfood + Docs)

`web_asset_contract` is a pure Python 3.10+ stdlib-only contract verifier and W24-A Proof-Carrying Capsule for validating static web assets, MIME types, and route allowlists across HTML/CSS entrypoints and localhost servers.

---

## 1. Architecture & Contract Overview

Implemented in `fractalpus/contracts/web_asset_contract.py` (re-exported via `fractalpus/contracts/__init__.py`) with zero third-party dependencies.

### Constants

- `WEB_ASSET_CONTRACT_CAPSULE_NAME = "web_asset_contract"`
- `DEFAULT_EXPECTED_MIME_TYPES: dict[str, tuple[str, ...]]`
  - `.css`: `("text/css",)`
  - `.js`, `.mjs`: `("text/javascript", "application/javascript")` (checked via `"javascript" in media_type`)
  - `.svg`: `("image/svg+xml",)`
  - `.png`: `("image/png",)`
  - `.jpg`, `.jpeg`: `("image/jpeg",)`
  - `.webp`: `("image/webp",)`
  - `.wasm`: `("application/wasm",)`
  - `.json`: `("application/json",)`
  - `.html`, `.htm`: `("text/html",)`
- `LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "[::1]", "localhost"})`

### Dataclasses

- `AssetReference(raw_ref: str, normalized_path: str, tag: str, attr: str)`
  Represents a single extracted static asset reference from HTML or CSS.
- `WebAssetContractReport(ok: bool, checked_count: int, missing_assets: list[str], allowlist_violations: list[str], mime_mismatches: list[dict[str, str]], http_errors: list[dict[str, Any]], findings: list[dict[str, Any]], extracted_assets: list[str])`
  Includes `.to_dict() -> dict[str, Any]` for structured JSON receipts.

### Core Functions

- `extract_asset_references(source: str, *, base_path: str = "/") -> list[AssetReference]`
  Parses `<link href>`, `<script src>`, `<img src>`, and CSS `url(...)`. Ignores `http://`, `https://`, `//`, `data:`, `blob:`, `javascript:`, `mailto:`, and `#` fragment-only references. Strips `?query` and `#fragment` cleanly when normalizing `normalized_path`.
- `check_mime_contract(asset_path: str, content_type: str | None) -> tuple[bool, str]`
  Fail-closed MIME validation: `.css` requires `text/css`; `.js`/`.mjs` requires `javascript` in media type; `.svg` requires `image/svg+xml`; `.png`/`.jpg`/`.jpeg`/`.webp`/`.wasm`/`.json` must match their expected media type.
- `check_static_route_allowlist(asset_path: str, *, allowed_routes: Sequence[str] = (), static_root: Path | str | None = None) -> tuple[bool, str]`
  Rejects path traversal (`..`). Verifies prefix/exact match against `allowed_routes` (when provided) and file existence under `static_root` (when provided).
- `verify_web_asset_contract(*, html_sources: Sequence[str] = (), html_paths: Sequence[Path | str] = (), allowed_routes: Sequence[str] = (), static_root: Path | str | None = None, served_responses: Mapping[str, tuple[int, str]] | None = None) -> WebAssetContractReport`
  Runs offline/in-memory contract verification against HTML sources/files, optional `static_root`, `allowed_routes`, and `served_responses`.
- `probe_localhost_assets(base_url: str, *, entry_paths: Sequence[str] = ("/",), allowed_routes: Sequence[str] = (), timeout_s: float = 5.0) -> WebAssetContractReport`
  Pure-stdlib `urllib.request` live probe against a local server. Strictly rejects non-loopback hosts (`ValueError` / SSRF-safe).

### W24-A Proof-Carrying Capsule Integration

- `WEB_ASSET_CONTRACT_GOLDEN_VECTORS: list[dict[str, Any]]`
  Includes both a clean asset map (`ACCEPTED` / `ok: true`) and a planted regression (`.css -> application/json` + unallowlisted `.js`, `REJECTED` / `ok: false`).
- `build_web_asset_contract_capsule(*, publisher_id: str = "fractalpus.builtin", expiry_utc: str = "2099-01-01T00:00:00Z", keyring: CapsuleKeyring | None = None, key_id: str | None = None) -> ProofCarryingCapsule`
- `verify_web_asset_contract_capsule(capsule_or_path: Any, trust_policy: CapsuleTrustPolicy, *, keyring: CapsuleKeyring | None = None, now_utc: str | None = None) -> CapsuleVerificationReceipt`
- `run_web_asset_contract_capsule(capsule_or_path: Any = None, trust_policy: CapsuleTrustPolicy | None = None, *, keyring: CapsuleKeyring | None = None, html_sources: Sequence[str] = (), allowed_routes: Sequence[str] = (), static_root: Path | str | None = None, served_responses: Mapping[str, tuple[int, str]] | None = None, base_url: str | None = None, entry_paths: Sequence[str] = ("/",)) -> dict[str, Any]`

### `federated_tablets` Exports

`fractalpus/federated_tablets.py` exports the following in `__all__`, wired live to `fractalpus.contracts.web_asset_contract` and `fractalpus.proof_carrying_capsules`:

- `export_web_asset_contract_capsule`
- `verify_web_asset_contract_capsule`
- `run_web_asset_contract_capsule`

---

## 2. Live Fractalpus Cockpit v2 Receipt

Executed `run_web_asset_contract_capsule(html_sources=[render_cockpit_html()])` against Fractalpus Cockpit v2:

```json
{
  "capsule_receipt": null,
  "ok": true,
  "report": {
    "allowlist_violations": [],
    "checked_count": 0,
    "extracted_assets": [],
    "findings": [],
    "http_errors": [],
    "mime_mismatches": [],
    "missing_assets": [],
    "ok": true
  }
}
```

---

## 3. Drop-In `verifier` Brief Snippet for PRs

Any repository's `verifier` agent can invoke `web_asset_contract` on PRs using the following snippet:

```python
import json
from fractalpus.federated_tablets import run_web_asset_contract_capsule

receipt = run_web_asset_contract_capsule(
    base_url="http://127.0.0.1:8000",
    entry_paths=("/",),
    allowed_routes=("/static/", "/assets/"),
)
print(json.dumps(receipt, indent=2))
assert receipt["report"]["ok"], f"web_asset_contract failed: {receipt['report']['findings']}"
```

Or via CLI / one-liner in a `verifier` brief:

```bash
python -c "import json; from fractalpus.federated_tablets import run_web_asset_contract_capsule; r = run_web_asset_contract_capsule(base_url='http://127.0.0.1:8000', entry_paths=('/',), allowed_routes=('/static/', '/assets/')); print(json.dumps(r, indent=2)); assert r['report']['ok']"
```
