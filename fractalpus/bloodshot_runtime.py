"""Pure-stdlib Python fallback runtime for ``fractalpus bloodshot``.

Maintains exact CLI and JSON-schema parity with the native Blood crate
``fractalpus-native/bloodshot/`` when no compiled native binary is present or
when ``--engine python`` is explicitly requested. Zero third-party deps, zero
persistent PATH/registry mutations, and NEVER invokes ``blood doctor`` on Windows.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

VERSION = "0.1.0"
BLOOD_TOOLCHAIN = "0.0.23"

PARITY_ENTRIES: list[dict[str, str]] = [
    {
        "id": "PAR-01",
        "topic": "parity",
        "status": "hard_fail",
        "feature": "Material3D.alpha_map",
        "windows_linux": "HARD FAIL at runtime (src/linux/trace/scene.c:162-163: 'alpha_map and holdout require MetalRT')",
        "replacement": "Model perforated plates, needles, and reticle geometry explicitly with Mesh3D.perforated_plate / extrude_polygon / ring",
        "detail": "Any non-default alpha_map aborts scene load on Windows/Linux WGSL.",
    },
    {
        "id": "PAR-02",
        "topic": "parity",
        "status": "hard_fail",
        "feature": "Material3D.holdout",
        "windows_linux": "HARD FAIL at runtime (src/linux/trace/scene.c:162-163: 'alpha_map and holdout require MetalRT')",
        "replacement": "Use layered renders or explicit geometry occlusion instead of holdout flags",
        "detail": "Holdout masking requires MetalRT and cannot run on Vulkan/D3D12 wgpu.",
    },
    {
        "id": "PAR-03",
        "topic": "materials",
        "status": "silent_noop",
        "feature": "Material3D.masks (MaterialMasks3D)",
        "windows_linux": "SILENT NO-OP on Windows/Linux WGSL (src/linux/unsupported.c:48-80)",
        "replacement": "Standard 11 UV PBR texture slots (albedo_map, normal_map, roughness_map, metallic_map, ao_map, etc.)",
        "detail": "Validates cleanly without error yet renders nothing on Windows/Linux.",
    },
    {
        "id": "PAR-04",
        "topic": "materials",
        "status": "silent_noop",
        "feature": "Material3D.weather (Weathering)",
        "windows_linux": "SILENT NO-OP on Windows/Linux WGSL (src/linux/unsupported.c:48-80)",
        "replacement": "bake_mesh_wear() + Grain3D (.Enamel, .Tarnish, .WeaveTwill) + scalar weathering",
        "detail": "Per-vertex Paint3D + bake_mesh_wear() is the portable edge-wear and cavity-grime engine.",
    },
    {
        "id": "PAR-05",
        "topic": "materials",
        "status": "silent_noop",
        "feature": "triplanar_scale",
        "windows_linux": "SILENT NO-OP on Windows/Linux WGSL",
        "replacement": "Explicit UV mapping (arclen_uv on lathe_profile, uv_scale on extrude_polygon)",
        "detail": "Do not depend on triplanar projection for portable scenes.",
    },
    {
        "id": "PAR-06",
        "topic": "materials",
        "status": "silent_noop",
        "feature": "Material3D.medium (Vol3D)",
        "windows_linux": "SILENT NO-OP on Windows/Linux WGSL",
        "replacement": "Trace3D.air with bounded AirBox3D or closed-form Trace3D.fog",
        "detail": "Per-material volumetric media are MetalRT-only.",
    },
    {
        "id": "PAR-07",
        "topic": "parity",
        "status": "silent_noop",
        "feature": "matte_group, SphereCloud3D, PassReveal3D",
        "windows_linux": "SILENT NO-OP on Windows/Linux WGSL (src/linux/unsupported.c:48-80)",
        "replacement": "Explicit Mesh3D instancing, standard camera cuts, and supported compositing",
        "detail": "These scene features validate cleanly on Windows/Linux but emit nothing.",
    },
    {
        "id": "PAR-08",
        "topic": "materials",
        "status": "unavailable",
        "feature": "transmission_roughness & Environment3D.linear_filter",
        "windows_linux": "Unavailable on Windows/Linux WGSL",
        "replacement": "Pane3D.slope_rms_deg + residue for frosted glass; bake_physical_sky at 1024x512 or 2048x1024",
        "detail": "Use Pane3D physical roughness controls and higher-res sky bakes for clean speculars.",
    },
    {
        "id": "PAR-09",
        "topic": "cli",
        "status": "unavailable",
        "feature": "OIDN, AOV EXRs, --pick x,y, true scissor --crop, bloodshot frames",
        "windows_linux": "Unavailable on Windows/Linux (BLOODSHOT_DENOISE=oidn, BLOODSHOT_AOV_DIR, --pick, bloodshot frames)",
        "replacement": "Trace3D.denoise_passes (2..3) + higher SPP; ffmpeg/ffprobe + bloodshot qa/review/sheet; avoid --crop --scale 2",
        "detail": "On Windows/Linux --crop renders the full frame then slices, so --crop --scale 2 renders full 4K before slicing.",
    },
    {
        "id": "OPT-01",
        "topic": "optics",
        "status": "trap",
        "feature": "Pane3D + push_scrim reflection_set mismatch",
        "windows_linux": "Pane3D hardcodes reflection_set: 0u32 (scene3d.blood:423-475); push_scrim(..., reflection_set: 1u32) silently breaks reflections",
        "replacement": "Use reflection_set: 0u32 on thin beamsplitter or promote thin 3D emissive reticle geometry",
        "detail": "Thick Pane3D (e.g. 6 mm) also emits double-vision front+ghost reflections; a flat card is not collimated to infinity.",
    },
    {
        "id": "OPT-02",
        "topic": "optics",
        "status": "trap",
        "feature": "Scene3D.optical_shell axis convention",
        "windows_linux": "Requires local +Z facing the camera/viewer",
        "replacement": "Rotate lathed geometry +Y -> +Z at mesh build (Transform3D {}.pitch(PI * 0.5))",
        "detail": "Unrotated lathed crystals point vertically and break refraction alignment.",
    },
    {
        "id": "OPT-03",
        "topic": "optics",
        "status": "trap",
        "feature": "Material3D emission without emissive_map",
        "windows_linux": "On opaque surfaces (ior <= 1), emission > 0 without emissive_map turns the whole mesh into an unshaded emitter",
        "replacement": "Bind a paired emissive_map (black background, luminous markings only) for gauges/dials/screens",
        "detail": "Preserves physical daylight reflection on matte dial faces while allowing dimmer-controlled radium/backlight glow.",
    },
    {
        "id": "DIAL-01",
        "topic": "dials",
        "status": "supported",
        "feature": "Procedural dials & brass plates (Color2D + draw_text)",
        "windows_linux": "4x4 supersampled DirectWrite text-to-texture works natively on Windows x64",
        "replacement": "Bake albedo_img + emissive_img Color2D pairs and cache with AssetCache (.bmas)",
        "detail": "Use physical 3D needles 1.5-3.0 mm in front of dial disc (never alpha_map) so needles cast real micro-shadows.",
    },
    {
        "id": "LIT-01",
        "topic": "lighting",
        "status": "trap",
        "feature": "Scene3D.directional direction & bake_physical_sky sun_disc",
        "windows_linux": "directional points FROM sun TOWARD scene (-toward_sun)",
        "replacement": "Set sun_disc: false in bake_physical_sky when paired with Scene3D.directional to avoid double-sun glare",
        "detail": "Check light vector sign if highlights appear opposite the sky dome.",
    },
    {
        "id": "LIT-02",
        "topic": "lighting",
        "status": "trap",
        "feature": "Air3D without AirBox3D bounds",
        "windows_linux": "Unbounded Air3D attenuates exterior directional sunlight across 40 m of air",
        "replacement": "Always set bounds: .Some(AirBox3D { center, half_size, feather }) or use Trace3D.fog for distant aerial haze",
        "detail": "Keep Scene3D.contact_shadows (e.g. 0.045 m) for short-range crevice grounding on Windows WGSL.",
    },
    {
        "id": "WIN-01",
        "topic": "windows",
        "status": "friction",
        "feature": "Blood std-store path on Windows",
        "windows_linux": "Windows installer places std-store at %LOCALAPPDATA%\\Programs\\Blood\\share\\blood\\std-store (not just std-store)",
        "replacement": "Probe BOTH <prefix>/share/blood/std-store AND <prefix>/std-store",
        "detail": "Use fractalpus bloodshot doctor for cross-OS safe toolchain checks.",
    },
    {
        "id": "WIN-02",
        "topic": "windows",
        "status": "hard_fail",
        "feature": "blood doctor on Windows",
        "windows_linux": "Exits 2 on Windows (Blood Hazard Guard #7)",
        "replacement": "Use fractalpus bloodshot doctor (read-only cross-OS diagnostics)",
        "detail": "fractalpus bloodshot runner explicitly blocks 'blood doctor' on Windows.",
    },
    {
        "id": "WIN-03",
        "topic": "windows",
        "status": "friction",
        "feature": "bloodshot measure wrapper on Windows",
        "windows_linux": "scripts/bloodshot measure exits 1 (unsupported); measure is a standalone bash script vendor/bloodshot/scripts/measure",
        "replacement": "Route measure directly to vendor/bloodshot/scripts/measure via Git Bash with process-only env loaded",
        "detail": "Fixes Spitfire ColMAD P0-2 verification failure.",
    },
    {
        "id": "WIN-04",
        "topic": "windows",
        "status": "friction",
        "feature": "CRLF line endings & isolated --db & DLL env",
        "windows_linux": "CRLF breaks Git Bash scripts/bloodshot; shared --db collides in parallel; bare <film>.exe lacks wgpu_native.dll/FFmpeg DLLs",
        "replacement": "Enforce LF on .blood/scripts; pass isolated --db + blood cache prune; load target/win/env.{ps1,sh} process-only",
        "detail": "Never mutate persistent system PATH, registry, or global git config.",
    },
    {
        "id": "WIN-05",
        "topic": "windows",
        "status": "supported",
        "feature": "glslc.exe & dxcompiler.dll optional on Windows 3D WGSL",
        "windows_linux": "Absent glslc/dxcompiler do NOT block 3D WGSL path tracing on Vulkan (WGSL is #embed'd directly)",
        "replacement": "Only install glslc if authoring custom 2D/compute stamps; keep BLOODSHOT_WGPU_BACKEND=auto (prefers Vulkan)",
        "detail": "doctor reports glslc/dxcompiler as optional/info, never as a failure.",
    },
    {
        "id": "FRI-01",
        "topic": "friction",
        "status": "trap",
        "feature": "Anti-theater GPU fallback detection",
        "windows_linux": "Windows WGSL can silently fall back to CPU tracing on adapter failure or >2 GiB VRAM table limit",
        "replacement": "Run with --require-gpu (sets BLOODSHOT_GPU_INFO=1 and verifies trace: wgpu / compute: Vulkan / Metal)",
        "detail": "Fail closed if CPU fallback is detected during GPU look-dev.",
    },
    {
        "id": "FRI-02",
        "topic": "friction",
        "status": "trap",
        "feature": "Flat film layout & clean submodule sync",
        "windows_linux": "check_examples_layout rejects nested subdirectories inside films/<name>/",
        "replacement": "Author flat films/<name>/main.blood + sibling *.blood; sync via fractalpus bloodshot sync with info/exclude",
        "detail": "Manifest-tracked sync removes stale films without touching upstream Bloodshot files.",
    },
    {
        "id": "FRI-03",
        "topic": "friction",
        "status": "trap",
        "feature": "Blood 0.0.23 syntax & non-Copy Material3D",
        "windows_linux": "Material3D is non-Copy; Blood 0.0.23 uses { x => ... } closures and trailing ? on tail-return fails expressions",
        "replacement": "Derive materials via Material3D { roughness: 0.4, ..base.clone() }; avoid |x| closures and Smoothstep glides",
        "detail": "Also remember: never commit renders/, moodboards/, *.mp4, *.exr, *.wav, PDFs, or local reference photos.",
    },
    {
        "id": "WKF-01",
        "topic": "workflow",
        "status": "recommended",
        "feature": "Look-dev moodboards & privacy rail",
        "windows_linux": "Prefer native Antigravity image-generator (Nano Banana) over standalone paid Gemini API scripts unless requested",
        "replacement": "Keep renders/, moodboards/, assets/generated/, *.mp4, *.exr, *.wav, PDFs, and reference photos gitignored",
        "detail": "Recommended workflow: doctor -> scaffold -> audit -> sync -> verify -> frame -> measure -> render -> qa.",
    },
]

_WORD_PATTERNS = {
    "alpha_map": re.compile(r"\balpha_map\b"),
    "holdout": re.compile(r"\bholdout\b"),
    "MaterialMasks3D": re.compile(r"\bMaterialMasks3D\b"),
    "Weathering": re.compile(r"\bWeathering\b"),
    "triplanar_scale": re.compile(r"\btriplanar_scale\b"),
    "Vol3D": re.compile(r"\bVol3D\b"),
    "matte_group": re.compile(r"\bmatte_group\b"),
    "SphereCloud3D": re.compile(r"\bSphereCloud3D\b"),
    "PassReveal3D": re.compile(r"\bPassReveal3D\b"),
    "linear_filter": re.compile(r"\blinear_filter\b"),
    "transmission_roughness": re.compile(r"\btransmission_roughness\b"),
    "Pane3D": re.compile(r"\bPane3D\b"),
    "push_scrim": re.compile(r"\bpush_scrim\b"),
    "Smoothstep": re.compile(r"\bSmoothstep\b"),
    "smoother": re.compile(r"\bsmoother\b"),
    "Air3D": re.compile(r"\bAir3D\b"),
    "AirBox3D": re.compile(r"\bAirBox3D\b"),
    "bake_physical_sky": re.compile(r"\bbake_physical_sky\b"),
    "emission": re.compile(r"\bemission\b"),
    "emissive_map": re.compile(r"\bemissive_map\b"),
}
_RUST_CLOSURE_RE = re.compile(r"(?<!\|)\|\s*[A-Za-z_][A-Za-z0-9_,\s:]{0,23}\|(?!\|)")
_FILM_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _strip_line_comment(line: str) -> str:
    in_str = False
    escaped = False
    for i, ch in enumerate(line):
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
                return line[:i]
    return line


def query_parity(topic: str = "all") -> dict[str, Any]:
    norm = (topic or "all").strip().lower() or "all"
    entries = [e for e in PARITY_ENTRIES if norm == "all" or e["topic"] == norm]
    return {"ok": True, "topic": norm, "count": len(entries), "entries": entries}


def format_parity_text(report: dict[str, Any]) -> str:
    lines = [
        f"Bloodshot Parity & Reference (topic: {report['topic']}, entries: {report['count']})"
    ]
    for e in report["entries"]:
        lines.append(f"[{e['id']}] ({e['status']}) {e['feature']}")
        lines.append(f"  behavior: {e['windows_linux']}")
        lines.append(f"  fix:      {e['replacement']}")
    return "\n".join(lines)


def audit_source_text(
    file_label: str, raw_content: str, target: str = "portable"
) -> list[dict[str, Any]]:
    norm_target = target.strip().lower()
    non_macos = norm_target in {"portable", "windows", "linux"}
    findings: list[dict[str, Any]] = []

    if "\r" in raw_content:
        cr_line = 1
        for idx, raw_line in enumerate(raw_content.split("\n"), start=1):
            if "\r" in raw_line:
                cr_line = idx
                break
        findings.append(
            {
                "rule_id": "BS014",
                "severity": "error",
                "file": file_label,
                "line": cr_line,
                "message": "CRLF (\\r\\n) line endings break Git Bash scripts/bloodshot and Blood LF parity",
                "fix": "Convert line endings to LF (\\n); fractalpus bloodshot sync normalizes automatically",
            }
        )

    has_pane3d = False
    has_push_scrim = False
    scrim_nonzero_line = 0
    has_air3d = False
    has_airbox3d = False
    air3d_line = 0
    has_sky = False
    has_directional = False
    has_sun_disc_false = False
    sky_line = 0
    has_emission = False
    has_emissive_map = False
    emission_line = 0

    for line_no, raw_line in enumerate(raw_content.split("\n"), start=1):
        code = _strip_line_comment(raw_line.replace("\r", ""))
        if not code.strip():
            continue

        if non_macos:
            if _WORD_PATTERNS["alpha_map"].search(code):
                findings.append(
                    {
                        "rule_id": "BS001",
                        "severity": "error",
                        "file": file_label,
                        "line": line_no,
                        "message": "alpha_map hard-fails at runtime on Windows/Linux WGSL (MetalRT-only)",
                        "fix": "Model cutouts/needles/perforations as real 3D geometry (perforated_plate / extrude_polygon / ring)",
                    }
                )
            if _WORD_PATTERNS["holdout"].search(code):
                findings.append(
                    {
                        "rule_id": "BS002",
                        "severity": "error",
                        "file": file_label,
                        "line": line_no,
                        "message": "holdout hard-fails at runtime on Windows/Linux WGSL (MetalRT-only)",
                        "fix": "Use layered renders or explicit geometry occlusion instead of holdout",
                    }
                )
            if _WORD_PATTERNS["MaterialMasks3D"].search(code) or ".masks" in code or "masks:" in code:
                findings.append(
                    {
                        "rule_id": "BS003",
                        "severity": "warn",
                        "file": file_label,
                        "line": line_no,
                        "message": "MaterialMasks3D / masks is a silent no-op on Windows/Linux WGSL",
                        "fix": "Use bake_mesh_wear() and standard 11 UV PBR texture slots (ao_map, roughness_map, metallic_map, normal_map)",
                    }
                )
            if (
                _WORD_PATTERNS["Weathering"].search(code)
                or ".weather " in code
                or "weather:" in code
                or ".weather=" in code
            ):
                findings.append(
                    {
                        "rule_id": "BS004",
                        "severity": "warn",
                        "file": file_label,
                        "line": line_no,
                        "message": "Weathering / .weather is a silent no-op on Windows/Linux WGSL",
                        "fix": "Use bake_mesh_wear() + Grain3D (.Enamel, .Tarnish, .WeaveTwill) + scalar weathering",
                    }
                )
            if _WORD_PATTERNS["triplanar_scale"].search(code):
                findings.append(
                    {
                        "rule_id": "BS005",
                        "severity": "warn",
                        "file": file_label,
                        "line": line_no,
                        "message": "triplanar_scale is a silent no-op on Windows/Linux WGSL",
                        "fix": "Use explicit UV mapping (arclen_uv or uv_scale)",
                    }
                )
            if _WORD_PATTERNS["Vol3D"].search(code) or ".medium" in code or "medium:" in code:
                findings.append(
                    {
                        "rule_id": "BS006",
                        "severity": "warn",
                        "file": file_label,
                        "line": line_no,
                        "message": "Vol3D / .medium is a silent no-op on Windows/Linux WGSL",
                        "fix": "Use Trace3D.air with bounded AirBox3D or Trace3D.fog",
                    }
                )
            if (
                _WORD_PATTERNS["matte_group"].search(code)
                or _WORD_PATTERNS["SphereCloud3D"].search(code)
                or _WORD_PATTERNS["PassReveal3D"].search(code)
            ):
                findings.append(
                    {
                        "rule_id": "BS007",
                        "severity": "warn",
                        "file": file_label,
                        "line": line_no,
                        "message": "matte_group / SphereCloud3D / PassReveal3D are silent no-ops on Windows/Linux WGSL",
                        "fix": "Use explicit Mesh3D instancing and supported compositing",
                    }
                )
            if (
                _WORD_PATTERNS["linear_filter"].search(code)
                or _WORD_PATTERNS["transmission_roughness"].search(code)
                or "BLOODSHOT_DENOISE=oidn" in code
                or "BLOODSHOT_AOV_DIR" in code
                or "--pick" in code
            ):
                findings.append(
                    {
                        "rule_id": "BS008",
                        "severity": "warn",
                        "file": file_label,
                        "line": line_no,
                        "message": "Feature (linear_filter/transmission_roughness/OIDN/AOV EXR/--pick) is unavailable on Windows/Linux",
                        "fix": "Use denoise_passes (2..3), Pane3D.slope_rms_deg + residue, and higher-res sky bakes",
                    }
                )

        if _WORD_PATTERNS["Pane3D"].search(code):
            has_pane3d = True
        if _WORD_PATTERNS["push_scrim"].search(code):
            has_push_scrim = True
        if "reflection_set" in code and any(
            tok in code for tok in ("1u32", ": 1", ": 2", ": 3", ": 4", ": 5")
        ):
            scrim_nonzero_line = line_no

        if _WORD_PATTERNS["Smoothstep"].search(code) or _WORD_PATTERNS["smoother"].search(code):
            findings.append(
                {
                    "rule_id": "BS010",
                    "severity": "warn",
                    "file": file_label,
                    "line": line_no,
                    "message": "Smoothstep / smoother motion anti-pattern for camera/position/scale glides",
                    "fix": "Use damped spring, ease-out, or ballistic kinematics instead",
                }
            )

        if _WORD_PATTERNS["Air3D"].search(code):
            has_air3d = True
            if air3d_line == 0:
                air3d_line = line_no
        if _WORD_PATTERNS["AirBox3D"].search(code):
            has_airbox3d = True

        if _WORD_PATTERNS["bake_physical_sky"].search(code):
            has_sky = True
            if sky_line == 0:
                sky_line = line_no
        if "directional(" in code or ".directional" in code:
            has_directional = True
        if "sun_disc: false" in code or "sun_disc:false" in code:
            has_sun_disc_false = True

        if _WORD_PATTERNS["emission"].search(code) and ("emission:" in code or ".emission" in code):
            has_emission = True
            if emission_line == 0:
                emission_line = line_no
        if _WORD_PATTERNS["emissive_map"].search(code):
            has_emissive_map = True

        if "std.Unsafe" in code:
            findings.append(
                {
                    "rule_id": "BS016",
                    "severity": "error",
                    "file": file_label,
                    "line": line_no,
                    "message": "std.Unsafe usage is forbidden in portable Bloodshot films",
                    "fix": "Remove std.Unsafe and use safe std/Bloodshot APIs",
                }
            )
        if "blood doctor" in code:
            findings.append(
                {
                    "rule_id": "BS017",
                    "severity": "error",
                    "file": file_label,
                    "line": line_no,
                    "message": "'blood doctor' exits 2 on Windows (Blood Hazard Guard #7)",
                    "fix": "Use 'fractalpus bloodshot doctor' instead",
                }
            )
        code_no_strings = re.sub(r'"(?:\\.|[^"\\])*"', '""', code)
        if _RUST_CLOSURE_RE.search(code_no_strings):
            findings.append(
                {
                    "rule_id": "BS018",
                    "severity": "warn",
                    "file": file_label,
                    "line": line_no,
                    "message": "Possible Rust-style |x| closure syntax (Blood 0.0.23 uses { x => ... })",
                    "fix": "Rewrite closure as { x => ... }",
                }
            )

    if has_pane3d and has_push_scrim and scrim_nonzero_line > 0:
        findings.append(
            {
                "rule_id": "BS009",
                "severity": "error",
                "file": file_label,
                "line": scrim_nonzero_line,
                "message": "Pane3D hardcodes reflection_set: 0u32; pairing with push_scrim using non-zero reflection_set breaks reflections",
                "fix": "Use reflection_set: 0u32 or promote thin 3D emissive reticle geometry",
            }
        )
    if has_air3d and not has_airbox3d:
        findings.append(
            {
                "rule_id": "BS011",
                "severity": "warn",
                "file": file_label,
                "line": air3d_line,
                "message": "Air3D without AirBox3D bounds attenuates exterior directional sunlight across 40 m",
                "fix": "Wrap Air3D in bounds: .Some(AirBox3D { center, half_size, feather })",
            }
        )
    if has_sky and has_directional and not has_sun_disc_false:
        findings.append(
            {
                "rule_id": "BS012",
                "severity": "warn",
                "file": file_label,
                "line": sky_line,
                "message": "bake_physical_sky paired with directional without sun_disc: false causes double-sun glare",
                "fix": "Set sun_disc: false in PhysicalSkyOptions",
            }
        )
    if has_emission and not has_emissive_map:
        findings.append(
            {
                "rule_id": "BS013",
                "severity": "warn",
                "file": file_label,
                "line": emission_line,
                "message": "emission set without emissive_map risks turning an entire opaque mesh into an unshaded emitter",
                "fix": "Bind a paired emissive_map so only intended luminous markings glow",
            }
        )

    return findings


def audit_path(target_path: str | Path, target_mode: str = "portable") -> dict[str, Any]:
    path = Path(target_path)
    findings: list[dict[str, Any]] = []
    files_scanned = 0
    if not path.exists():
        findings.append(
            {
                "rule_id": "BS000",
                "severity": "error",
                "file": str(path),
                "line": 0,
                "message": "Target path does not exist",
                "fix": "Pass an existing .blood file or film directory",
            }
        )
    elif path.is_file():
        files_scanned = 1
        raw = path.read_bytes().decode("utf-8", errors="replace")
        findings.extend(audit_source_text(str(path), raw, target_mode))
    else:
        for child in sorted(path.iterdir(), key=lambda p: p.name):
            if child.name.startswith("."):
                continue
            if child.is_dir():
                findings.append(
                    {
                        "rule_id": "BS015",
                        "severity": "error",
                        "file": str(child),
                        "line": 0,
                        "message": "Nested subdirectory inside film directory fails Bloodshot check_examples_layout",
                        "fix": "Keep film folders flat: <film>/main.blood plus sibling *.blood files only",
                    }
                )
            elif child.suffix in {".blood", ".sh"}:
                files_scanned += 1
                raw = child.read_bytes().decode("utf-8", errors="replace")
                findings.extend(audit_source_text(str(child), raw, target_mode))

    errors = sum(1 for f in findings if f["severity"] == "error")
    warnings = sum(1 for f in findings if f["severity"] == "warn")
    return {
        "ok": errors == 0,
        "target": target_mode,
        "path": str(path),
        "files_scanned": files_scanned,
        "errors": errors,
        "warnings": warnings,
        "findings": findings,
    }


def format_audit_text(report: dict[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"bloodshot audit [{verdict}] target={report['target']} files={report['files_scanned']} errors={report['errors']} warnings={report['warnings']}"
    ]
    for f in report["findings"]:
        loc = f"{f['file']}:{f['line']}" if f["line"] > 0 else f["file"]
        lines.append(f"  [{f['severity']}] {f['rule_id']} {loc}: {f['message']}")
        lines.append(f"    fix: {f['fix']}")
    return "\n".join(lines)


def is_valid_film_name(name: str) -> bool:
    return bool(_FILM_NAME_RE.match(name)) and ".." not in name


def _scaffold_2d(name: str) -> str:
    return (
        f"namespace bloodshot.{name}\n\n"
        "// Portable 2D starter film (LF-only, zero MetalRT-only features).\n"
        "// Convention: HD 960x540 pt -> 1920x1080 px at 2x.\n\n"
        "pub struct Params {\n    pub accent_gain: f32,\n}\n\n"
        "pub fn default_params() -> Params needs {} {\n    Params { accent_gain: 1.0 }\n}\n\n"
        "pub fn main() -> u8 needs {} {\n    // Replace with Bloodshot Stage/FilmParams setup.\n    let _p = default_params()\n    0u8\n}\n"
    )


def _scaffold_3d(name: str) -> str:
    return (
        f"namespace bloodshot.{name}\n\n"
        "// Portable 3D starter film (Windows/Linux WGSL + macOS MetalRT).\n"
        "// Coordinates: right-handed +Y up, -Z forward, 1.0 unit = 1.0 metre (SI).\n"
        "// Portable weathering: bake_mesh_wear() + Grain3D + scalar weathering.\n"
        "// Pair bake_physical_sky (sun_disc: false) with Scene3D.directional.\n"
        "// Rotate lathed optical_shell glass +Y -> +Z at mesh build.\n\n"
        "pub struct ShotState {\n    pub time_s: f32,\n    pub sun_elevation_deg: f32,\n    pub sun_azimuth_deg: f32,\n}\n\n"
        "pub fn state_at(t_s: f32) -> ShotState needs {} {\n"
        "    ShotState {\n        time_s: t_s,\n        sun_elevation_deg: 28.0,\n        sun_azimuth_deg: 135.0,\n    }\n}\n\n"
        "pub fn main() -> u8 needs {} {\n    // Replace with Bloodshot Scene3D + FilmParams + Camera3D.photograph setup.\n    let _s = state_at(0.0)\n    0u8\n}\n"
    )


def execute_scaffold(name: str, kind: str = "3d", out_dir: str = "films", dry_run: bool = False) -> dict[str, Any]:
    if not is_valid_film_name(name):
        return {
            "ok": False,
            "name": name,
            "kind": kind,
            "out_dir": out_dir,
            "dry_run": dry_run,
            "error": "Invalid film name (must match ^[a-z][a-z0-9_]*$, no path traversal)",
            "files": [],
            "next_commands": [],
        }
    norm_kind = kind.strip().lower()
    base = Path(out_dir)
    files: list[dict[str, str]] = []
    if norm_kind == "2d":
        files.append({"path": str(base / f"{name}.blood"), "content": _scaffold_2d(name)})
    elif norm_kind == "3d":
        files.append({"path": str(base / f"{name}.blood"), "content": _scaffold_3d(name)})
    elif norm_kind == "multifile":
        film_dir = base / name
        files.append({"path": str(film_dir / "main.blood"), "content": _scaffold_3d(name)})
        files.append(
            {
                "path": str(film_dir / "state.blood"),
                "content": (
                    f"namespace bloodshot.{name}\n\n"
                    "// Frozen shared state contract (flat sibling file for check_examples_layout).\n\n"
                    "pub struct FilmState {\n    pub time_s: f32,\n    pub shot_index: u32,\n}\n\n"
                    "pub fn initial_state() -> FilmState needs {} {\n    FilmState {\n        time_s: 0.0,\n        shot_index: 0u32,\n    }\n}\n"
                ),
            }
        )
        files.append(
            {
                "path": str(film_dir / "materials.blood"),
                "content": (
                    f"namespace bloodshot.{name}\n\n"
                    "// Portable OpenPBR material recipes (zero MaterialMasks3D/Weathering/alpha_map).\n"
                    "// Derive sibling Material3D variants via ..base.clone() (Material3D is non-Copy).\n\n"
                    "pub struct MaterialPaletteSpec {\n    pub base_roughness: f32,\n    pub edge_wear_strength: f32,\n    pub contact_shadow_m: f32,\n}\n\n"
                    "pub fn default_palette() -> MaterialPaletteSpec needs {} {\n"
                    "    MaterialPaletteSpec {\n        base_roughness: 0.44,\n        edge_wear_strength: 0.65,\n        contact_shadow_m: 0.045,\n    }\n}\n"
                ),
            }
        )
    else:
        return {
            "ok": False,
            "name": name,
            "kind": norm_kind,
            "out_dir": out_dir,
            "dry_run": dry_run,
            "error": f"Unsupported scaffold kind '{norm_kind}' (expected 2d|3d|multifile)",
            "files": [],
            "next_commands": [],
        }

    if not dry_run:
        for item in files:
            p = Path(item["path"])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(item["content"].encode("utf-8"))

    return {
        "ok": True,
        "name": name,
        "kind": norm_kind,
        "out_dir": out_dir,
        "dry_run": dry_run,
        "error": "",
        "files": files,
        "next_commands": [
            f"fractalpus bloodshot audit films/{name}",
            f"fractalpus bloodshot sync --repo . --film {name}",
            f"fractalpus bloodshot verify {name}",
            f"fractalpus bloodshot frame {name} 0 --require-gpu",
            "fractalpus bloodshot measure compare renders/ref.png renders/cand.png",
            f"fractalpus bloodshot render {name}",
        ],
    }


def _find_blood_bin(bs_dir: Path) -> str:
    is_win = os.name == "nt"
    cands: list[Path] = []
    for var in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        if os.environ.get(var):
            cands.append(Path(os.environ[var]))
    if is_win:
        cands.append(bs_dir / "target/win/bin/blood.exe")
        if os.environ.get("LOCALAPPDATA"):
            cands.append(Path(os.environ["LOCALAPPDATA"]) / "Programs/Blood/bin/blood.exe")
    found = next((str(p) for p in cands if p.is_file()), "")
    if not found:
        found = shutil.which("blood.exe" if is_win else "blood") or ""
    return found


def _find_blood_std_store(found_blood: str) -> str:
    is_win = os.name == "nt"
    store_cands: list[Path] = []
    if os.environ.get("BLOOD_STD_STORE"):
        store_cands.append(Path(os.environ["BLOOD_STD_STORE"]))
    if found_blood:
        bp = Path(found_blood).parent
        prefix = bp.parent
        store_cands.extend([prefix / "share/blood/std-store", prefix / "std-store", bp / "std-store"])
    if is_win and os.environ.get("LOCALAPPDATA"):
        la = Path(os.environ["LOCALAPPDATA"])
        store_cands.extend([la / "Programs/Blood/share/blood/std-store", la / "Programs/Blood/std-store"])
    return next((str(p) for p in store_cands if p.is_dir()), "")


def _find_clang_bin() -> str:
    is_win = os.name == "nt"
    llvm_bin = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "LLVM/bin" if is_win else None
    if llvm_bin and (llvm_bin / "clang.exe").is_file():
        return str(llvm_bin / "clang.exe")
    return shutil.which("clang") or ""


def _build_process_env(repo: str, bs_dir: str | Path, require_gpu: bool) -> dict[str, str]:
    """Build process-only environment for spawning Bloodshot commands.

    Never mutates persistent system PATH, registry, or global env.
    """
    is_win = os.name == "nt"
    bs_p = Path(bs_dir)
    env = os.environ.copy()
    found_blood = _find_blood_bin(bs_p)
    found_store = _find_blood_std_store(found_blood)
    found_clang = _find_clang_bin()

    if found_blood and not env.get("BLOOD_BIN"):
        env["BLOOD_BIN"] = found_blood
    if found_store and not env.get("BLOOD_STD_STORE"):
        env["BLOOD_STD_STORE"] = found_store
    if found_clang and not env.get("BLOOD_CC"):
        env["BLOOD_CC"] = found_clang
    if not env.get("BLOOD_DB"):
        env["BLOOD_DB"] = str(Path(repo) / ".ops" / "tmp" / "blood-db-bloodshot")
    if require_gpu:
        env["BLOODSHOT_GPU_INFO"] = "1"

    prepend_dirs: list[str] = []
    if is_win:
        win_bin = bs_p / "target/win/bin"
        if win_bin.is_dir():
            prepend_dirs.append(str(win_bin))
    if found_blood:
        prepend_dirs.append(str(Path(found_blood).parent))
    if found_clang:
        prepend_dirs.append(str(Path(found_clang).parent))
    if prepend_dirs:
        cur_path = env.get("PATH", "")
        parts = [p for p in prepend_dirs if p]
        if cur_path:
            parts.append(cur_path)
        env["PATH"] = os.pathsep.join(parts)
    return env


def _to_bash_path(p: Path) -> str:
    return str(p).replace("\\", "/")


def _find_git_bash() -> str:
    env_bash = os.environ.get("BLOOD_BASH")
    if env_bash and Path(env_bash).is_file():
        return env_bash
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if base:
            cand = Path(base) / "Git" / "bin" / "bash.exe"
            if cand.is_file():
                return str(cand)
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        cand = Path(local_app) / "Programs" / "Git" / "bin" / "bash.exe"
        if cand.is_file():
            return str(cand)
    return shutil.which("bash") or "bash"


def run_doctor(repo: str = ".", bloodshot_dir_override: str = "") -> dict[str, Any]:
    is_win = os.name == "nt"
    repo_p = Path(repo)
    bs_dir = Path(bloodshot_dir_override) if bloodshot_dir_override else repo_p / "vendor" / "bloodshot"
    checks: list[dict[str, str]] = []

    def push(cid: str, status: str, label: str, detail: str, path: str = "") -> None:
        checks.append({"id": cid, "status": status, "label": label, "detail": detail, "path": path})

    # 1. Blood binary (NEVER invoke `blood doctor` on Windows)
    blood_cands: list[Path] = []
    for var in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        if os.environ.get(var):
            blood_cands.append(Path(os.environ[var]))
    if is_win:
        blood_cands.append(bs_dir / "target/win/bin/blood.exe")
        if os.environ.get("LOCALAPPDATA"):
            blood_cands.append(Path(os.environ["LOCALAPPDATA"]) / "Programs/Blood/bin/blood.exe")
    found_blood = next((str(p) for p in blood_cands if p.is_file()), "")
    if not found_blood:
        found_blood = shutil.which("blood.exe" if is_win else "blood") or ""
    if found_blood:
        push("blood_bin", "pass", "Blood compiler", "Found Blood binary (blood doctor skipped on Windows)", found_blood)
    else:
        push("blood_bin", "fail", "Blood compiler", "blood binary not found (set BLOOD_BIN or install Blood 0.0.23)")

    # 2. std-store: probe BOTH share/blood/std-store AND std-store
    store_cands: list[Path] = []
    if os.environ.get("BLOOD_STD_STORE"):
        store_cands.append(Path(os.environ["BLOOD_STD_STORE"]))
    if found_blood:
        bp = Path(found_blood).parent
        prefix = bp.parent
        store_cands.extend([prefix / "share/blood/std-store", prefix / "std-store", bp / "std-store"])
    if is_win and os.environ.get("LOCALAPPDATA"):
        la = Path(os.environ["LOCALAPPDATA"])
        store_cands.extend([la / "Programs/Blood/share/blood/std-store", la / "Programs/Blood/std-store"])
    found_store = next((str(p) for p in store_cands if p.is_dir()), "")
    if found_store:
        push("blood_std_store", "pass", "Blood std-store", "Resolved std-store (probed share/blood/std-store and std-store)", found_store)
    else:
        push("blood_std_store", "fail", "Blood std-store", "std-store not found under share/blood/std-store or std-store")

    # 3. LLVM & Git Bash
    llvm_bin = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "LLVM/bin" if is_win else None
    clang_path = str(llvm_bin / "clang.exe") if llvm_bin and (llvm_bin / "clang.exe").is_file() else (shutil.which("clang") or "")
    push("clang", "pass" if clang_path else "fail", "Clang compiler", "Clang found" if clang_path else "clang not found", clang_path)
    lld_name = "lld-link.exe" if is_win else "ld.lld"
    lld_path = str(llvm_bin / lld_name) if llvm_bin and (llvm_bin / lld_name).is_file() else (shutil.which(lld_name) or "")
    push("lld", "pass" if lld_path else "warn", "LLD linker", "Linker found" if lld_path else f"{lld_name} not found", lld_path)
    if is_win:
        bash = _find_git_bash()
        bash_ok = Path(bash).is_file()
        push("git_bash", "pass" if bash_ok else "fail", "Git Bash", "Git Bash found (required for scripts/measure)" if bash_ok else "Git Bash not found", bash if bash_ok else "")
        glslc = shutil.which("glslc") or ""
        push("glslc_opt", "info", "glslc (optional)", "Present" if glslc else "Absent — NOT required for 3D WGSL path tracing on Vulkan", glslc)
        dxc = shutil.which("dxcompiler.dll") or ""
        push("dxcompiler_opt", "info", "dxcompiler.dll (optional)", "Present" if dxc else "Absent — NOT required when Vulkan backend is active", dxc)

    # 4. Bloodshot checkout
    bs_script = bs_dir / "scripts/bloodshot"
    if bs_script.is_file():
        has_cr = b"\r" in bs_script.read_bytes()
        push(
            "bloodshot_lf",
            "fail" if has_cr else "pass",
            "scripts/bloodshot LF",
            "CRLF detected in scripts/bloodshot (breaks Git Bash)" if has_cr else "Present and uses LF line endings",
            str(bs_script),
        )
    else:
        push("bloodshot_lf", "fail", "scripts/bloodshot", "Missing scripts/bloodshot", str(bs_script))

    bs_measure = bs_dir / "scripts/measure"
    push("bloodshot_measure", "pass" if bs_measure.is_file() else "warn", "scripts/measure", "Standalone measurement script present" if bs_measure.is_file() else "Missing standalone scripts/measure", str(bs_measure))
    bs_abi = bs_dir / "pkg/abi/package.blood"
    push("bloodshot_abi", "pass" if bs_abi.is_file() else "warn", "pkg/abi", "Bloodshot pkg/abi present" if bs_abi.is_file() else "Missing pkg/abi/package.blood", str(bs_abi))

    if is_win:
        for cid, rel, label in (
            ("win_env_ps1", "target/win/env.ps1", "target/win/env.ps1"),
            ("win_env_sh", "target/win/env.sh", "target/win/env.sh"),
            ("wgpu_native_dll", "target/win/bin/wgpu_native.dll", "wgpu_native.dll"),
            ("zlib_lib", "target/win/lib/zlib.lib", "zlib.lib"),
        ):
            p = bs_dir / rel
            push(cid, "pass" if p.is_file() else "warn", label, "Present" if p.is_file() else f"Missing {rel}", str(p))
        ff_ok = (bs_dir / "target/win/bin/ffmpeg.exe").is_file() and (bs_dir / "target/win/bin/ffprobe.exe").is_file()
        push("ffmpeg_pair", "pass" if ff_ok else "warn", "ffmpeg/ffprobe", "Both ffmpeg.exe and ffprobe.exe present" if ff_ok else "Missing ffmpeg.exe or ffprobe.exe", str(bs_dir / "target/win/bin/ffmpeg.exe"))

    # 5. Submodule exclude
    excl = repo_p / ".git/modules/vendor/bloodshot/info/exclude"
    if excl.is_file():
        ok_excl = "src/examples/studies/" in excl.read_text(encoding="utf-8", errors="replace")
        push("submodule_exclude", "pass" if ok_excl else "warn", "Submodule exclude", "src/examples/studies/ excluded" if ok_excl else "Add 'src/examples/studies/' to submodule info/exclude", str(excl))
    else:
        push("submodule_exclude", "info", "Submodule exclude", "No vendor/bloodshot submodule info/exclude found", str(excl))

    # 6. .gitignore privacy hygiene
    gi = repo_p / ".gitignore"
    if gi.is_file():
        text = gi.read_text(encoding="utf-8", errors="replace")
        missing = [pat for pat in ("renders/", "*.mp4", "*.exr", "*.wav", "moodboards/") if pat not in text]
        push("gitignore_privacy", "pass" if not missing else "warn", ".gitignore privacy", "All media/render privacy patterns present" if not missing else f"Missing recommended privacy ignores: {', '.join(missing)}", str(gi))
    else:
        push("gitignore_privacy", "warn", ".gitignore privacy", "No .gitignore found at repo root", str(gi))

    # 7. films/ layout check
    films_dir = repo_p / "films"
    if films_dir.is_dir():
        nested = []
        for entry in sorted(films_dir.iterdir()):
            if entry.is_dir() and not entry.name.startswith("."):
                for sub in sorted(entry.iterdir()):
                    if sub.is_dir() and not sub.name.startswith("."):
                        nested.append(sub)
        if nested:
            for sub in nested:
                push("films_layout", "fail", "films/ flat layout", "Nested subdir breaks check_examples_layout", str(sub))
        else:
            push("films_layout", "pass", "films/ flat layout", "No nested subdirectories inside films/", str(films_dir))

    failures = sum(1 for c in checks if c["status"] == "fail")
    warnings = sum(1 for c in checks if c["status"] == "warn")
    info_count = sum(1 for c in checks if c["status"] == "info")
    return {
        "ok": failures == 0,
        "repo": str(repo_p),
        "bloodshot_dir": str(bs_dir),
        "platform": "windows" if is_win else "posix",
        "blood_doctor_blocked": True,
        "failures": failures,
        "warnings": warnings,
        "info_count": info_count,
        "checks": checks,
    }


def run_sync(
    repo: str = ".",
    bloodshot_dir_override: str = "",
    film_filter: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    repo_p = Path(repo)
    bs_dir = Path(bloodshot_dir_override) if bloodshot_dir_override else repo_p / "vendor" / "bloodshot"
    films_dir = repo_p / "films"
    studies_dir = bs_dir / "src/examples/studies"
    manifest_path = studies_dir / ".fractalpus-bloodshot-synced.json"
    excl_path = repo_p / ".git/modules/vendor/bloodshot/info/exclude"
    exclude_ok = excl_path.is_file() and "src/examples/studies/" in excl_path.read_text(encoding="utf-8", errors="replace")

    synced: list[str] = []
    removed: list[str] = []
    errors: list[str] = []
    crlf_norm = 0

    if not films_dir.is_dir():
        return {
            "ok": False,
            "repo": str(repo_p),
            "bloodshot_dir": str(bs_dir),
            "dry_run": dry_run,
            "synced_count": 0,
            "removed_count": 0,
            "crlf_normalized_count": 0,
            "exclude_configured": exclude_ok,
            "synced_entries": [],
            "removed_entries": [],
            "errors": [f"films/ directory does not exist: {films_dir}"],
        }

    entries = sorted(p for p in films_dir.iterdir() if not p.name.startswith("."))
    # Pass 1: validate flat layout BEFORE writing anything
    for ent in entries:
        if film_filter and ent.name not in {film_filter, f"{film_filter}.blood"}:
            continue
        if ent.is_dir() and (ent / "main.blood").is_file():
            for sub in sorted(ent.iterdir()):
                if sub.is_dir() and not sub.name.startswith("."):
                    errors.append(
                        f"Nested subdirectory '{ent.name}/{sub.name}' rejected (check_examples_layout requires flat film dir)"
                    )
    if errors:
        return {
            "ok": False,
            "repo": str(repo_p),
            "bloodshot_dir": str(bs_dir),
            "dry_run": dry_run,
            "synced_count": 0,
            "removed_count": 0,
            "crlf_normalized_count": 0,
            "exclude_configured": exclude_ok,
            "synced_entries": [],
            "removed_entries": [],
            "errors": errors,
        }

    if not dry_run:
        studies_dir.mkdir(parents=True, exist_ok=True)

    for ent in entries:
        if film_filter and ent.name not in {film_filter, f"{film_filter}.blood"}:
            continue
        if ent.is_file() and ent.suffix == ".blood":
            raw = ent.read_bytes()
            if b"\r" in raw:
                crlf_norm += 1
            norm = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            if not dry_run:
                (studies_dir / ent.name).write_bytes(norm)
            synced.append(ent.name)
        elif ent.is_dir() and (ent / "main.blood").is_file():
            dst_dir = studies_dir / ent.name
            if not dry_run:
                dst_dir.mkdir(parents=True, exist_ok=True)
            for sub in sorted(ent.iterdir()):
                if sub.is_file() and sub.suffix == ".blood":
                    raw = sub.read_bytes()
                    if b"\r" in raw:
                        crlf_norm += 1
                    norm = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
                    if not dry_run:
                        (dst_dir / sub.name).write_bytes(norm)
            synced.append(ent.name)

    if not film_filter:
        prev: list[str] = []
        if manifest_path.is_file():
            try:
                parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict) and isinstance(parsed.get("entries"), list):
                    prev = [str(x) for x in parsed["entries"]]
            except (json.JSONDecodeError, OSError):
                prev = []
        for old in prev:
            if old not in synced:
                old_p = studies_dir / old
                if not dry_run and old_p.exists():
                    if old_p.is_dir():
                        shutil.rmtree(old_p)
                    else:
                        old_p.unlink()
                removed.append(old)
        if not dry_run:
            manifest_path.write_bytes(
                (json.dumps({"schema_version": 1, "entries": synced}, indent=2) + "\n").encode("utf-8")
            )

    return {
        "ok": True,
        "repo": str(repo_p),
        "bloodshot_dir": str(bs_dir),
        "dry_run": dry_run,
        "synced_count": len(synced),
        "removed_count": len(removed),
        "crlf_normalized_count": crlf_norm,
        "exclude_configured": exclude_ok,
        "synced_entries": synced,
        "removed_entries": removed,
        "errors": [],
    }


def is_gpu_trace_output(text: str) -> bool:
    lower = text.lower()
    if (
        "trace: cpu" in lower
        and "trace: wgpu" not in lower
        and "compute: vulkan" not in lower
        and "metal" not in lower
    ):
        return False
    return any(
        tok in lower
        for tok in ("trace: wgpu", "compute: vulkan", "backend: metal", "trace: metal")
    )


def build_run_plan(
    subcommand: str,
    repo: str = ".",
    bloodshot_dir_override: str = "",
    forward_args: list[str] | None = None,
    *,
    require_gpu: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    fwd = list(forward_args or [])
    is_win = os.name == "nt"
    bs_dir = Path(bloodshot_dir_override) if bloodshot_dir_override else Path(repo) / "vendor" / "bloodshot"
    warnings: list[str] = []
    env_keys = ["BLOOD_DB", "BLOOD_BIN", "BLOOD_STD_STORE", "BLOOD_CC"]
    if require_gpu:
        env_keys.append("BLOODSHOT_GPU_INFO=1")

    if subcommand == "blood" and fwd and fwd[0].lower() == "doctor" and is_win:
        return {
            "ok": False,
            "subcommand": subcommand,
            "dry_run": dry_run,
            "cwd": str(repo),
            "executable": "",
            "args": [],
            "env_keys": env_keys,
            "require_gpu": require_gpu,
            "routed_via_git_bash": False,
            "warnings": warnings,
            "error": "Blood Hazard Guard #7: 'blood doctor' exits 2 on Windows. Use 'fractalpus bloodshot doctor' instead.",
        }

    if "--crop" in fwd and "--scale" in fwd:
        warnings.append(
            "Windows/Linux --crop renders the full frame then slices; avoid --crop --scale 2 (renders full 4K before slicing)."
        )

    if subcommand == "measure":
        measure_script = str(bs_dir / "scripts/measure")
        exe = _find_git_bash() if is_win else measure_script
        argv = [measure_script, *fwd] if is_win else list(fwd)
        return {
            "ok": True,
            "subcommand": "measure",
            "dry_run": dry_run,
            "cwd": str(bs_dir),
            "executable": exe,
            "args": argv,
            "env_keys": env_keys,
            "require_gpu": require_gpu,
            "routed_via_git_bash": is_win,
            "warnings": warnings,
            "error": "",
        }

    cmd_path = bs_dir / "scripts/bloodshot.cmd"
    if is_win and cmd_path.is_file():
        exe = str(cmd_path)
        routed_bash = False
        argv = ([] if subcommand == "run" else [subcommand]) + fwd
    elif is_win:
        exe = _find_git_bash()
        routed_bash = True
        argv = [str(bs_dir / "scripts/bloodshot")] + ([] if subcommand == "run" else [subcommand]) + fwd
    else:
        exe = str(bs_dir / "scripts/bloodshot")
        routed_bash = False
        argv = ([] if subcommand == "run" else [subcommand]) + fwd

    return {
        "ok": True,
        "subcommand": subcommand,
        "dry_run": dry_run,
        "cwd": str(bs_dir),
        "executable": exe,
        "args": argv,
        "env_keys": env_keys,
        "require_gpu": require_gpu,
        "routed_via_git_bash": routed_bash,
        "warnings": warnings,
        "error": "",
    }


def dispatch_python(argv: list[str]) -> int:
    if not argv or argv[0] in {"-h", "--help", "help"}:
        print(
            "fractalpus bloodshot 0.1.0 (python fallback; blood 0.0.23)\n\n"
            "Commands:\n"
            "  doctor [--repo PATH] [--bloodshot-dir PATH] [--json]\n"
            "  audit <file|dir> [--target portable|windows|linux|macos] [--json]\n"
            "  parity [--topic NAME] [--json]\n"
            "  scaffold --name NAME [--kind 2d|3d|multifile] [--out DIR] [--dry-run] [--json]\n"
            "  sync [--repo PATH] [--bloodshot-dir PATH] [--film NAME] [--dry-run] [--json]\n"
            "  measure|verify|frame|render|probe|qa|review|sheet|budget|run [--dry-run] [--require-gpu] [--json] [-- args...]\n"
            "  health [--json] | --version"
        )
        return 0

    cmd = argv[0]
    rest = argv[1:]
    emit_json = "--json" in rest

    if cmd in {"--version", "-V", "version"}:
        print(f"fractalpus_bloodshot {VERSION} (python fallback, blood {BLOOD_TOOLCHAIN})")
        return 0
    if cmd == "health":
        print(
            json.dumps(
                {
                    "ok": True,
                    "crate": "fractalpus_bloodshot",
                    "version": VERSION,
                    "blood_toolchain": BLOOD_TOOLCHAIN,
                    "engine": "python_fallback",
                    "unsafe_free": True,
                    "blood_doctor_blocked": True,
                }
            )
        )
        return 0

    if cmd == "parity":
        topic = "all"
        i = 0
        while i < len(rest):
            if rest[i] == "--json":
                i += 1
            elif rest[i] == "--topic" and i + 1 < len(rest):
                topic = rest[i + 1]
                i += 2
            elif not rest[i].startswith("-"):
                topic = rest[i]
                i += 1
            else:
                print(f"bloodshot parity: unknown flag '{rest[i]}'", file=sys.stderr)
                return 2
        rep = query_parity(topic)
        print(json.dumps(rep) if emit_json else format_parity_text(rep))
        return 0

    if cmd == "audit":
        target = "portable"
        path = ""
        i = 0
        while i < len(rest):
            if rest[i] == "--json":
                i += 1
            elif rest[i] == "--target" and i + 1 < len(rest):
                target = rest[i + 1]
                i += 2
            elif not rest[i].startswith("-") and not path:
                path = rest[i]
                i += 1
            else:
                print(f"bloodshot audit: unexpected arg '{rest[i]}'", file=sys.stderr)
                return 2
        if not path:
            print("usage: fractalpus bloodshot audit <file-or-dir> [--target portable|windows|linux|macos] [--json]", file=sys.stderr)
            return 2
        rep = audit_path(path, target)
        print(json.dumps(rep) if emit_json else format_audit_text(rep))
        return 0 if rep["ok"] else 1

    if cmd == "doctor":
        repo = "."
        bs_dir = ""
        i = 0
        while i < len(rest):
            if rest[i] == "--json":
                i += 1
            elif rest[i] == "--repo" and i + 1 < len(rest):
                repo = rest[i + 1]
                i += 2
            elif rest[i] == "--bloodshot-dir" and i + 1 < len(rest):
                bs_dir = rest[i + 1]
                i += 2
            else:
                print(f"bloodshot doctor: unexpected arg '{rest[i]}'", file=sys.stderr)
                return 2
        rep = run_doctor(repo, bs_dir)
        if emit_json:
            print(json.dumps(rep))
        else:
            verdict = "PASS" if rep["ok"] else "FAIL"
            print(f"bloodshot doctor [{verdict}] repo={rep['repo']} platform={rep['platform']} (blood doctor blocked)")
            for c in rep["checks"]:
                suffix = f" ({c['path']})" if c["path"] else ""
                print(f"  [{c['status'].upper()}] {c['label']} - {c['detail']}{suffix}")
            print(f"Summary: failures={rep['failures']} warnings={rep['warnings']} info={rep['info_count']}")
        return 0 if rep["ok"] else 1

    if cmd == "scaffold":
        name = ""
        kind = "3d"
        out_dir = "films"
        dry_run = False
        i = 0
        while i < len(rest):
            if rest[i] == "--json":
                i += 1
            elif rest[i] == "--dry-run":
                dry_run = True
                i += 1
            elif rest[i] == "--name" and i + 1 < len(rest):
                name = rest[i + 1]
                i += 2
            elif rest[i] == "--kind" and i + 1 < len(rest):
                kind = rest[i + 1]
                i += 2
            elif rest[i] == "--out" and i + 1 < len(rest):
                out_dir = rest[i + 1]
                i += 2
            elif not rest[i].startswith("-") and not name:
                name = rest[i]
                i += 1
            else:
                print(f"bloodshot scaffold: unexpected arg '{rest[i]}'", file=sys.stderr)
                return 2
        if not name:
            print("usage: fractalpus bloodshot scaffold --name <film> [--kind 2d|3d|multifile] [--out DIR] [--dry-run] [--json]", file=sys.stderr)
            return 2
        rep = execute_scaffold(name, kind, out_dir, dry_run)
        if emit_json:
            print(json.dumps(rep))
        elif not rep["ok"]:
            print(f"bloodshot scaffold [FAIL]: {rep['error']}")
        else:
            print(f"bloodshot scaffold [{'DRY-RUN' if dry_run else 'CREATED'}] name={rep['name']} kind={rep['kind']}")
            for f in rep["files"]:
                print(f"  - {f['path']}")
        return 0 if rep["ok"] else 1

    if cmd == "sync":
        repo = "."
        bs_dir = ""
        film = ""
        dry_run = False
        i = 0
        while i < len(rest):
            if rest[i] == "--json":
                i += 1
            elif rest[i] == "--dry-run":
                dry_run = True
                i += 1
            elif rest[i] == "--repo" and i + 1 < len(rest):
                repo = rest[i + 1]
                i += 2
            elif rest[i] == "--bloodshot-dir" and i + 1 < len(rest):
                bs_dir = rest[i + 1]
                i += 2
            elif rest[i] == "--film" and i + 1 < len(rest):
                film = rest[i + 1]
                i += 2
            else:
                print(f"bloodshot sync: unexpected arg '{rest[i]}'", file=sys.stderr)
                return 2
        rep = run_sync(repo, bs_dir, film, dry_run)
        if emit_json:
            print(json.dumps(rep))
        else:
            mode = "DRY-RUN" if dry_run else ("SYNCED" if rep["ok"] else "FAIL")
            print(
                f"bloodshot sync [{mode}] synced={rep['synced_count']} removed={rep['removed_count']} "
                f"crlf_normalized={rep['crlf_normalized_count']} exclude_ok={rep['exclude_configured']}"
            )
            for err in rep["errors"]:
                print(f"  [error] {err}")
        return 0 if rep["ok"] else 1

    if cmd in {"verify", "frame", "render", "measure", "probe", "qa", "review", "sheet", "budget", "run", "blood"}:
        repo = "."
        bs_dir = ""
        skip_audit = False
        no_sync = False
        require_gpu = False
        dry_run = False
        fwd: list[str] = []
        after_dd = False
        i = 0
        while i < len(rest):
            a = rest[i]
            if after_dd:
                fwd.append(a)
                i += 1
            elif a == "--":
                after_dd = True
                i += 1
            elif a == "--json":
                i += 1
            elif a == "--dry-run":
                dry_run = True
                i += 1
            elif a == "--skip-audit":
                skip_audit = True
                i += 1
            elif a == "--no-sync":
                no_sync = True
                i += 1
            elif a == "--require-gpu":
                require_gpu = True
                i += 1
            elif a == "--repo" and i + 1 < len(rest):
                repo = rest[i + 1]
                i += 2
            elif a == "--bloodshot-dir" and i + 1 < len(rest):
                bs_dir = rest[i + 1]
                i += 2
            else:
                fwd.append(a)
                i += 1

        if not dry_run and cmd in {"verify", "frame", "render"} and fwd:
            film_name = fwd[0]
            cand_file = Path(repo) / "films" / f"{film_name}.blood"
            cand_dir = Path(repo) / "films" / film_name
            target = cand_file if cand_file.is_file() else (cand_dir if cand_dir.is_dir() else None)
            if target is not None:
                if not skip_audit:
                    aud = audit_path(target, "portable")
                    if not aud["ok"]:
                        print(f"bloodshot {cmd}: preflight audit failed:\n{format_audit_text(aud)}", file=sys.stderr)
                        return 1
                if not no_sync:
                    sync_rep = run_sync(repo, bs_dir, film_name, False)
                    if not sync_rep["ok"]:
                        print(
                            f"bloodshot {cmd}: auto-sync failed: {'; '.join(sync_rep['errors'])}",
                            file=sys.stderr,
                        )
                        return 1

        plan = build_run_plan(cmd, repo, bs_dir, fwd, require_gpu=require_gpu, dry_run=dry_run)
        if not plan["ok"] or dry_run:
            if emit_json:
                print(json.dumps(plan))
            elif not plan["ok"]:
                print(f"bloodshot run [BLOCKED]: {plan['error']}")
            else:
                print(
                    f"bloodshot {plan['subcommand']} [DRY-RUN]\n"
                    f"  cwd: {plan['cwd']}\n"
                    f"  exe: {plan['executable']}\n"
                    f"  git_bash: {plan['routed_via_git_bash']}\n"
                    f"  require_gpu: {plan['require_gpu']}\n"
                    f"  args: {' '.join(plan['args'])}"
                )
                for w in plan["warnings"]:
                    print(f"  [warn] {w}")
            return 0 if plan["ok"] else 2

        bs_path = Path(plan["cwd"])
        env = _build_process_env(repo, bs_path, require_gpu)
        exec_argv = [plan["executable"], *plan["args"]]
        if os.name == "nt" and cmd == "measure" and plan["routed_via_git_bash"]:
            env_sh = bs_path / "target/win/env.sh"
            if env_sh.is_file():
                exec_argv = [
                    plan["executable"],
                    "-c",
                    'source "$1" >/dev/null 2>&1 || true; shift; exec "$@"',
                    "bloodshot-measure",
                    _to_bash_path(env_sh),
                    *plan["args"],
                ]
        try:
            proc = subprocess.run(
                exec_argv,
                cwd=plan["cwd"],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            print(f"bloodshot {cmd}: failed to spawn '{plan['executable']}': {exc}", file=sys.stderr)
            return 1
        combined = f"{proc.stdout}\n{proc.stderr}"
        if require_gpu and not is_gpu_trace_output(combined):
            print(
                f"bloodshot {cmd}: --require-gpu check FAILED (no 'trace: wgpu' / 'compute: Vulkan' / 'Metal' found)",
                file=sys.stderr,
            )
            return 1
        if proc.stdout:
            sys.stdout.write(proc.stdout)
        if proc.stderr and proc.returncode != 0:
            sys.stderr.write(proc.stderr)
        return proc.returncode

    print(f"fractalpus bloodshot: unknown command '{cmd}' (run --help for usage)", file=sys.stderr)
    return 2
