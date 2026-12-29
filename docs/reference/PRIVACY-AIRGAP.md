# Privacy & Airgap Mode

Fractalpus supports **airgap mode** for repositories where artifacts, telemetry, and federated tablets must remain strictly local and isolated.

## Quick Start

Initialize a repository with the airgap profile:

```bash
fractalpus init --airgap
```

This writes `.ops/fractalpus.json` with:

- **`privacy.airgap_mode: true`** — blocks any outbound or cross-repo tablet export.
- **`federated_tablets.export_enabled: false`** — tablet export is **default-off** even outside airgap mode.
- **Helium `eco` gear default** — sets `gear_state.default` to `"eco"` (envelope `min_gear: "eco"`, `max_gear: "cruise"`) and configures Helium tier models (`gemini-4-neon-high` for L0, `gemini-helium-medium` for L1, `gemini-helium-low` for L2/L3/worker/subagent/chief_of_staff).
- **Repo-isolated paths** — sets `paths.ops_runtime_dir` to `".ops"` and `paths.shifts_dir` to `".ops/shifts"`.

## Default-Off Tablet Export

`fractalpus.federated_tablets.export_bundle(...)` enforces `assert_tablet_export_allowed(cfg, repo_root=...)` before writing any bundle:

- Raises `AirgapExportBlockedError` if `privacy.airgap_mode` is `true`.
- Raises `AirgapExportBlockedError` if `federated_tablets.export_enabled` is not `true`.

To explicitly enable tablet export in a non-airgapped repository, set:

```json
{
  "privacy": {
    "airgap_mode": false
  },
  "federated_tablets": {
    "export_enabled": true
  }
}
```

## Private Denylist

To prevent proprietary terms, internal hostnames, or sensitive identifiers from leaking into public commits or bundles, configure a private denylist:

- **Default file:** `~/.config/fractalpus/private_denylist.txt` (one pattern per line; `#` comments and blank lines ignored).
- **Environment override:** `FRACTALPUS_PRIVATE_DENYLIST` pointing to a custom denylist file path.

## Hard Privacy Rail

Real desktop and browser captures stay strictly local/private outside git (`.ops/`, `.ops/captures/`, `*.ghost-hands-capture.png`, and `*.ghost-hands-capture.mp4` are excluded via `.gitignore`). The public repository contains approved synthetic artwork and SVGs only—never real PC screenshots or recordings.
