---
name: upgrade
description: >-
  Check Fractalpus version/health and upgrade a repo or fleet to latest
  using verified CLI flags (--from-github, --auto-upgrade, --all-repos).
---

# `/upgrade` — Check & Upgrade Fractalpus

Use this skill to inspect the current Fractalpus installation and upgrade a single repository or registered fleet cleanly.

## 1. Check Current State & Preview

Run a non-destructive check first:

```bash
fractalpus status --repo .
fractalpus upgrade --from-github --ref main --auto-upgrade --dry-run --json
```

## 2. Upgrade Current Repository

```bash
fractalpus upgrade --from-github --ref main --auto-upgrade
```

- Pin a specific tag/branch/SHA with `--ref <ref>` (defaults to `main`).
- On Windows without symlink permissions, add `--mode copy`.
- To force reinstall even when the commit SHA is unchanged, add `--force`.
- To migrate a legacy `.ops/ORG_CONFIG.json`, add `--migrate-legacy`.

## 3. Upgrade All Registered Fleet Repositories

```bash
fractalpus fleet list
fractalpus upgrade --all-repos --dry-run --json
fractalpus upgrade --all-repos
```

## 4. Verify After Upgrade

```bash
fractalpus doctor --repo . --fix
fractalpus capabilities --verify-live
```

Confirm `fractalpus doctor` passes and `.ops/fractalpus.lock.json` is up to date. Use `fractalpus init --auto` for fresh repos or `fractalpus config` to inspect/update active settings. If `fractalpus` is not on `PATH`, run `python -m fractalpus.cli <command>`.
