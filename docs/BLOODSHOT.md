# Bloodshot Operator & Architecture Guide

> **Honesty Ladder:** Claims in this document distinguish `UNIT_VERIFIED` (static/unit tests and CLI smoke checks), `LIVE_VERIFIED` (verified on real hardware/GPU), and known unfinished gaps.

`fractalpus bloodshot` is a cross-OS operator toolchain for authoring, auditing, syncing, verifying, rendering, and measuring portable [Bloodshot](https://github.com/anomalyco/bloodshot) (`.blood`) 2D/3D films across Windows/Linux WGSL and macOS MetalRT.

---

## Architecture

### 1. Native Blood `0.0.23` Crate (`fractalpus-native/bloodshot/`)
Zero-`std.Unsafe` Blood `0.0.23` package (`fractalpus_bloodshot`) providing:
- `package.blood` — entry metadata and capability declarations (`.Clock`, `.Env`, `.Fs`, `.Process`, `.Random`, `.Stdio`).
- `main.blood` — CLI dispatcher (`run_cli_args`), version/health/help output, and subcommand routing.
- `parity.blood` — queryable parity, optics, material, lighting, Windows, and workflow reference catalog.
- `audit.blood` — static cross-platform WGSL parity and anti-trap linter (`BS001`–`BS018`).
- `doctor.blood` — read-only cross-OS diagnostics (never invokes `blood doctor` on Windows).
- `scaffold.blood` — LF-only, flat-layout starter generator (`2d`, `3d`, `multifile`) with zero MetalRT hazards.
- `sync.blood` — manifest-tracked flat-layout sync from `<repo>/films/` to `vendor/bloodshot/src/examples/studies/` with CRLF->LF normalization and safe stale removal.
- `runner.blood` — process-only env dispatcher with auto-sync, preflight audit, `--require-gpu`, stderr forwarding, and Git Bash `measure` routing on Windows.
- `bloodshot_tests.blood` — native Blood unit tests covering parity, audit, scaffold, sync, and runner contracts.

Exposed through the unified `fractalpus-native bloodshot` CLI when compiled.

### 2. Python CLI Cell (`fractalpus bloodshot`)
Provides a portable entry point supporting `--engine auto|native|python`:
- `auto` (default): invokes the compiled native Blood binary when present, falling back to the pure-stdlib Python runtime.
- `native`: requires the compiled `fractalpus-native` binary.
- `python`: forces the pure-stdlib Python runtime.

### Supported Subcommands
| Command | Purpose |
| :--- | :--- |
| `doctor` | Read-only cross-OS toolchain diagnostics (never invokes `blood doctor` on Windows). |
| `audit <path>` | Static linter (`BS001`–`BS018`), supports `--target portable\|windows\|linux\|macos` and `--json`. |
| `parity [topic]` | Queryable parity & recipe catalog (`all`, `parity`, `materials`, `cli`, `optics`, `dials`, `lighting`, `windows`, `friction`, `workflow`). |
| `scaffold` | Generates flat, LF-only starter films (`--name`, `--kind 2d\|3d\|multifile`, `--out`, `--dry-run`, `--json`). |
| `sync` | Manifest-tracked sync from `<repo>/films/<name>` into `vendor/bloodshot/src/examples/studies/` using `.git/modules/vendor/bloodshot/info/exclude`. |
| `verify` | Compiles and validates a synced film. |
| `frame` | Renders a single frame (supports `--require-gpu` anti-theater check). |
| `render` | Renders a full film sequence (supports `--require-gpu`). |
| `measure` | Routes directly to `vendor/bloodshot/scripts/measure` via Git Bash on Windows with process-only env loaded. |
| `probe` / `qa` / `review` / `sheet` / `budget` / `run` | Pass-through workflows for frame inspection, QA, contact sheets, budgets, and execution. |
| `health` / `--version` | Tool health and version reporting. |

---

## Audit Rules (`BS001`–`BS018`)

`audit.blood` strips `//` line comments (preserving string literals) to avoid false positives on doc comments.

| Rule | Severity | Trigger | Portable Fix |
| :--- | :--- | :--- | :--- |
| `BS001` | `error` | `alpha_map` (non-macOS targets) | Model cutouts/needles/perforations as real 3D geometry (`perforated_plate` / `extrude_polygon` / `ring`). |
| `BS002` | `error` | `holdout` (non-macOS targets) | Use layered renders or explicit geometry occlusion instead of `holdout`. |
| `BS003` | `warn` | `MaterialMasks3D` / `.masks` / `masks:` | Use `bake_mesh_wear()` and standard 11 UV PBR slots (`ao_map`, `roughness_map`, `metallic_map`, `normal_map`). |
| `BS004` | `warn` | `Weathering` / `.weather` / `weather:` | Use `bake_mesh_wear()` + `Grain3D` (`.Enamel`, `.Tarnish`, `.WeaveTwill`) + scalar `weathering`. |
| `BS005` | `warn` | `triplanar_scale` | Use explicit UV mapping (`arclen_uv` or `uv_scale`). |
| `BS006` | `warn` | `Vol3D` / `.medium` / `medium:` | Use `Trace3D.air` with bounded `AirBox3D` or `Trace3D.fog`. |
| `BS007` | `warn` | `matte_group`, `SphereCloud3D`, `PassReveal3D` | Use explicit `Mesh3D` instancing and supported compositing. |
| `BS008` | `warn` | `linear_filter`, `transmission_roughness`, `BLOODSHOT_DENOISE=oidn`, `BLOODSHOT_AOV_DIR`, `--pick` | Use `denoise_passes` (`2..3`), `Pane3D.slope_rms_deg` + `residue`, and higher-res sky bakes. |
| `BS009` | `error` | `Pane3D` paired with `push_scrim` using non-zero `reflection_set` | Use `reflection_set: 0u32` or promote thin 3D emissive reticle geometry. |
| `BS010` | `warn` | `Smoothstep` / `smoother` | Use damped spring, ease-out, or ballistic kinematics for camera/position/scale glides. |
| `BS011` | `warn` | `Air3D` without `AirBox3D` | Wrap `Air3D` in `bounds: .Some(AirBox3D { center, half_size, feather })`. |
| `BS012` | `warn` | `bake_physical_sky` + `directional` without `sun_disc: false` | Set `sun_disc: false` in `PhysicalSkyOptions` to avoid double-sun glare. |
| `BS013` | `warn` | `emission` without `emissive_map` | Bind a paired `emissive_map` so only intended luminous markings glow. |
| `BS014` | `error` | CRLF (`\r\n`) or bare CR (`\r`) line endings | Convert to LF (`\n`); `fractalpus bloodshot sync` normalizes automatically. |
| `BS015` | `error` | Nested subdirectory inside a film directory | Keep film folders flat: `<film>/main.blood` plus sibling `*.blood` files only. |
| `BS016` | `error` | `std.Unsafe` | Remove `std.Unsafe` and use safe `std`/Bloodshot APIs. |
| `BS017` | `error` | `blood doctor` | Use `fractalpus bloodshot doctor` (`blood doctor` exits `2` on Windows). |
| `BS018` | `warn` | Rust-style `\|x\|` closure syntax | Rewrite closure as Blood `0.0.23` syntax: `{ x => ... }`. |

---

## Parity & Optics Matrix

| Area | Windows/Linux WGSL | macOS MetalRT | Portable Guidance |
| :--- | :--- | :--- | :--- |
| `alpha_map` / `holdout` | Hard fail at runtime | Supported | Real 3D geometry / explicit occlusion. |
| `MaterialMasks3D` / `Weathering` / `triplanar_scale` / `Vol3D` | Silent no-op | Supported | `bake_mesh_wear()`, 11 UV PBR slots, `Grain3D`, `AirBox3D`/`fog`. |
| `matte_group` / `SphereCloud3D` / `PassReveal3D` | Silent no-op | Supported | Explicit `Mesh3D` instancing and supported compositing. |
| `transmission_roughness` / `linear_filter` | Unavailable | Supported | `Pane3D.slope_rms_deg` + `residue`; `1024x512`–`2048x1024` sky bakes. |
| `OIDN` / `AOV EXR` / `--pick` / `bloodshot frames` | Unavailable | Supported | `Trace3D.denoise_passes` (`2..3`), `ffmpeg`/`ffprobe`, `qa`/`review`/`sheet`. |
| `--crop` | Full-frame render then slice | Scissor crop | Avoid `--crop --scale 2` on Windows/Linux. |
| `Pane3D` + `push_scrim` | Hardcoded `reflection_set: 0u32` | Same API | Keep `reflection_set: 0u32` or use thin 3D emissive reticle geometry. |
| `Scene3D.optical_shell` | Requires `+Z` facing camera | Same API | Rotate lathed glass `+Y -> +Z` at mesh build. |
| `Material3D` | Non-`Copy` | Non-`Copy` | Derive variants via `..base.clone()`. |
| `Scene3D.directional` | Points sun -> scene (`-toward_sun`) | Same API | Pair with `sun_disc: false` in `bake_physical_sky`. |
| `Color2D` + `draw_text` | Native 4x4 supersampled DirectWrite | Native text | Bake `albedo_img` + `emissive_img` pairs and cache `.bmas`. |
| GPU fallback detection | Silent CPU fallback possible | Metal | Pass `--require-gpu` (`BLOODSHOT_GPU_INFO=1`). |

---

## Spitfire Video Lessons Learned

Key friction captured from Spitfire Video cockpit R&D and incorporated into `fractalpus bloodshot`:
1. **`blood doctor` exits `2` on Windows** (Hazard Guard #7) -> replaced by read-only `fractalpus bloodshot doctor`.
2. **`std-store` layout difference** -> Windows installs at `%LOCALAPPDATA%\Programs\Blood\share\blood\std-store`; `doctor` probes both `share/blood/std-store` and `std-store`.
3. **`scripts/bloodshot measure` fails on Windows** -> `fractalpus bloodshot measure` routes directly to `vendor/bloodshot/scripts/measure` via Git Bash with process-only env (`target/win/env.{ps1,sh}`).
4. **CRLF breaks Git Bash wrappers** -> `BS014` flags CRLF and `sync` normalizes to LF.
5. **Parallel `--db` collisions & missing DLLs** -> use isolated `--db` paths, `blood cache prune`, and process-only env loading rather than mutating global `PATH`/registry.
6. **Submodule hygiene** -> flat `<film>/main.blood` + sibling `*.blood` layout synced via `.git/modules/vendor/bloodshot/info/exclude`.
7. **Anti-theater GPU verification** -> `--require-gpu` enforces `BLOODSHOT_GPU_INFO=1` checks for `trace: wgpu` / `compute: Vulkan` / `Metal`.
8. **Look-dev moodboards & privacy** -> prefer native Antigravity `image-generator` (Nano Banana) over standalone paid Gemini API scripts unless requested; never commit `renders/`, `moodboards/`, `assets/generated/`, `*.mp4`, `*.exr`, `*.wav`, PDFs, or local reference photos.

---

## Current Limitations & Known Gaps

- **MetalRT-only features remain unavailable on Windows/Linux WGSL.** Features flagged by `BS001`–`BS008` either hard-fail or silently no-op outside macOS MetalRT and must use the portable replacements above.
- **Optional shader compilers:** `glslc.exe` and `dxcompiler.dll` are **not** required for 3D WGSL path tracing on Vulkan (WGSL is `#embed`ded directly); `doctor` reports them as optional/informational only.
- **Spitfire Video cockpit status (`IN_PROGRESS`):** Research and ColMAD skeptic audit are complete, but there are **zero rendered Spitfire `.blood` films yet** (`LIVE_VERIFIED` end-to-end rendering of the Spitfire film remains pending).
- **Upstream consumer-repo hygiene/CI note:** `hooks/impulse_gate.py` invoking `check_public_hygiene.py` and `ci_local --pre-pr-parity` expecting `scripts/ci_router.py` are tracked separately from this Bloodshot toolchain guide.
