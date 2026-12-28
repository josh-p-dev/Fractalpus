---
name: bloodshot
description: >-
  Author, audit, sync, verify, render, and measure portable Bloodshot 3D/2D
  films across Windows/Linux WGSL and macOS MetalRT using fractalpus bloodshot.
---

# `/bloodshot` — Portable Bloodshot Film Toolchain

Use `fractalpus bloodshot` to scaffold, audit, sync, verify, render, and QA portable Bloodshot (`.blood`) films on Windows/Linux WGSL and macOS MetalRT.

## 1. CLI Commands & Engine Selection

```bash
fractalpus bloodshot doctor [--repo <path>] [--json]
fractalpus bloodshot audit <file-or-film-dir> [--target portable|windows|linux|macos] [--json]
fractalpus bloodshot parity [all|parity|materials|cli|optics|dials|lighting|windows|friction|workflow] [--json]
fractalpus bloodshot scaffold --name <film> [--kind 2d|3d|multifile] [--out <dir>] [--dry-run] [--json]
fractalpus bloodshot sync --repo <path> [--film <name>]
fractalpus bloodshot verify <film>
fractalpus bloodshot frame <film> <frame_idx> [--require-gpu]
fractalpus bloodshot render <film> [--require-gpu]
fractalpus bloodshot measure <subcommand> [args...]
fractalpus bloodshot probe [args...]
fractalpus bloodshot qa [args...]
fractalpus bloodshot review [args...]
fractalpus bloodshot sheet [args...]
fractalpus bloodshot budget [args...]
fractalpus bloodshot run [args...]
fractalpus bloodshot health [--json]
fractalpus bloodshot --version
```

- **Engine selection (`--engine auto|native|python`):** Defaults to `auto`, which invokes the compiled native Blood binary (`fractalpus-native bloodshot`) when present and falls back to the pure-stdlib Python runtime.
- **Recommended loop:** `doctor` -> `scaffold` -> `audit` -> `sync` -> `verify` -> `frame --require-gpu` -> `measure` -> `render` -> `qa`.

## 2. Windows/Linux WGSL vs. MetalRT Parity

### Hard Fails (`BS001`–`BS002`)
- `Material3D.alpha_map` (`BS001`) and `Material3D.holdout` (`BS002`) abort scene load on Windows/Linux WGSL with `"alpha_map and holdout require MetalRT"`.

### Silent No-Ops & Unavailable Features (`BS003`–`BS008`)
- `MaterialMasks3D` / `.masks` (`BS003`)
- `Weathering` / `.weather` (`BS004`)
- `triplanar_scale` (`BS005`)
- `Vol3D` / `.medium` (`BS006`)
- `matte_group`, `SphereCloud3D`, `PassReveal3D` (`BS007`)
- `linear_filter`, `transmission_roughness`, `BLOODSHOT_DENOISE=oidn`, `BLOODSHOT_AOV_DIR`, `--pick` (`BS008`)
- **True scissor `--crop`:** On Windows/Linux, `--crop` renders the full frame and then slices — avoid `--crop --scale 2` (it renders full 4K before slicing).
- **`bloodshot frames`:** Unavailable on Windows/Linux.

### Portable Replacements
- Geometry cutouts instead of `alpha_map` (`perforated_plate`, `extrude_polygon`, `ring`, real 3D needles).
- `bake_mesh_wear()` + standard 11 UV PBR texture slots (`albedo_map`, `normal_map`, `roughness_map`, `metallic_map`, `ao_map`, etc.).
- `Grain3D` (`.Enamel`, `.Tarnish`, `.WeaveTwill`) + scalar `weathering`.
- `Scene3D.contact_shadows` for crevice grounding; `Trace3D.air` with bounded `AirBox3D` or `Trace3D.fog` for atmosphere.
- `Pane3D.slope_rms_deg` + `residue` for frosted glass; `bake_physical_sky` at `1024x512` or `2048x1024`.
- `Trace3D.denoise_passes` (`2..3`) + higher SPP; `ffmpeg`/`ffprobe` + `bloodshot qa` / `review` / `sheet`.

## 3. Optics, Shader & Motion Traps (`BS009`–`BS018`)

- **`Pane3D` + `push_scrim` (`BS009`):** `Pane3D` hardcodes `reflection_set: 0u32`; never pair it with `push_scrim(..., reflection_set: 1u32)` or reflections break silently.
- **Opaque emission (`BS013`):** On opaque meshes (`ior <= 1`), `emission > 0` requires a paired `emissive_map` so only intended markings glow.
- **Sun vector & sky disc (`BS012`):** `Scene3D.directional` points FROM sun TOWARD scene (`-toward_sun`). Set `sun_disc: false` in `bake_physical_sky` when paired with `directional` to prevent double-sun glare.
- **`optical_shell` axis:** Rotate lathed glass `+Y -> +Z` at mesh build (`Transform3D {}.pitch(PI * 0.5)`).
- **Non-`Copy` `Material3D`:** Derive variants with `..base.clone()`.
- **Motion anti-pattern (`BS010`):** Never use `Smoothstep` / `smoother` for camera, position, or scale glides; use damped spring, ease-out, or ballistic kinematics.
- **Bounded atmosphere (`BS011`):** `Air3D` requires `AirBox3D` bounds or it attenuates exterior directional sunlight across 40 m.
- **Blood `0.0.23` closures (`BS018`):** Use `{ x => ... }`, not Rust-style `|x|`.

## 4. Windows Toolchain & Hygiene Rules

- **`std-store` probing:** Check BOTH `%LOCALAPPDATA%\Programs\Blood\share\blood\std-store` AND `%LOCALAPPDATA%\Programs\Blood\std-store`.
- **Never run `blood doctor` on Windows (`BS017`):** It exits `2`. Use `fractalpus bloodshot doctor` instead.
- **Process-only env:** Load `target/win/env.{ps1,sh}` for the current process only; never mutate persistent `PATH`, registry, or global git config.
- **Isolated DB & cache hygiene:** Pass isolated `--db` paths for parallel builds and run `blood cache prune`.
- **LF line endings (`BS014`):** Keep `.blood` and shell scripts strictly LF (`\n`); `fractalpus bloodshot sync` normalizes automatically.
- **`measure` routing on Windows:** Route `measure` directly to `vendor/bloodshot/scripts/measure` via Git Bash with process-only env loaded (the `scripts/bloodshot measure` wrapper exits `1` on Windows).
- **Flat layout (`BS015`) & submodule cleanliness:** Author flat `films/<name>/main.blood` + sibling `*.blood` files only (no nested subdirs). Sync into `vendor/bloodshot/src/examples/studies/` using `.git/modules/vendor/bloodshot/info/exclude` to keep upstream clean.
- **Anti-theater GPU check:** Run `frame`/`render` with `--require-gpu` (sets `BLOODSHOT_GPU_INFO=1` and verifies `trace: wgpu` / `compute: Vulkan` / `Metal`), failing closed on silent CPU fallback.
- **Optional shader tools:** `glslc.exe` and `dxcompiler.dll` are not needed for 3D WGSL path tracing on Vulkan (WGSL is `#embed`ded).

## 5. Look-Dev & Privacy Rail

- Prefer native Antigravity `image-generator` (Nano Banana) for look-dev moodboards over standalone paid Gemini API scripts unless explicitly requested.
- Never commit `renders/`, `moodboards/`, `assets/generated/`, `*.mp4`, `*.exr`, `*.wav`, PDFs, or local reference photos.
- Keep verification claims aligned with the Honesty Ladder (`UNIT_VERIFIED` != `LIVE_VERIFIED`).
