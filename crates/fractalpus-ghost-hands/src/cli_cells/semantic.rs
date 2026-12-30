use fractalpus_ghost_hands::perception::dirty_tiles::DirtyTileIndex;
use fractalpus_ghost_hands::perception::semantic_registry::{
    LayoutAnchor, SemanticTargetEntry, SemanticTargetKey, SemanticTargetRegistry,
};
use fractalpus_ghost_hands::perception::snapshot::{Rect, SurfaceSnapshot, Transform2D};

use super::types::{
    json_escape, now_epoch_ms, DEMO_APP_ID, DEMO_APP_VERSION, DEMO_EPOCH, DEMO_TTL_MS,
};

pub(crate) fn make_snapshot(
    width: u32,
    height: u32,
    pixels_rgba: Vec<u8>,
    scope: &str,
    surface_revision: u64,
) -> SurfaceSnapshot {
    SurfaceSnapshot {
        session_id: 1,
        permitted_scope: scope.to_string(),
        display_topology_gen: 1,
        window_lifetime_id: 1,
        surface_revision,
        transform: Transform2D {
            origin_x: 0,
            origin_y: 0,
            scale_dpi: 1000,
            rotation_quarter_turns: 0,
        },
        binding_id: 1,
        record_revision: surface_revision,
        captured_at_us: now_epoch_ms().saturating_mul(1000),
        freshness_ttl_us: 60_000_000,
        move_rects: Vec::new(),
        dirty_rects: Vec::new(),
        width,
        height,
        pixels_rgba,
        invalidation_causes: Vec::new(),
    }
}

pub(crate) fn index_fixture_frame(tile_index: &mut DirtyTileIndex) -> (&'static str, bool, usize) {
    let width = 128u32;
    let height = 96u32;
    let mut pixels = vec![0u8; (width as usize) * (height as usize) * 4];
    for chunk in pixels.chunks_exact_mut(4) {
        chunk[0] = 32;
        chunk[1] = 96;
        chunk[2] = 180;
        chunk[3] = 255;
    }
    let snap = make_snapshot(width, height, pixels, "fixture:probe", 1);
    match tile_index.index_snapshot(&snap) {
        Ok(summary) => (
            "perception_fixture",
            !summary.dirty_tiles.is_empty(),
            summary.dirty_tiles.len(),
        ),
        Err(_) => ("perception_fixture", false, 0),
    }
}

const KNOWN_TARGETS: &[(&str, &str, Rect, LayoutAnchor, u64)] = &[
    (
        "Submit",
        "button",
        Rect {
            x: 16,
            y: 16,
            width: 88,
            height: 32,
        },
        LayoutAnchor {
            x_milli: 50,
            y_milli: 67,
            width_milli: 275,
            height_milli: 133,
        },
        0x1001,
    ),
    (
        "Cancel",
        "button",
        Rect {
            x: 112,
            y: 16,
            width: 88,
            height: 32,
        },
        LayoutAnchor {
            x_milli: 350,
            y_milli: 67,
            width_milli: 275,
            height_milli: 133,
        },
        0x1002,
    ),
    (
        "OK",
        "button",
        Rect {
            x: 208,
            y: 16,
            width: 64,
            height: 32,
        },
        LayoutAnchor {
            x_milli: 650,
            y_milli: 67,
            width_milli: 200,
            height_milli: 133,
        },
        0x1003,
    ),
    (
        "Apply",
        "button",
        Rect {
            x: 16,
            y: 64,
            width: 88,
            height: 32,
        },
        LayoutAnchor {
            x_milli: 50,
            y_milli: 267,
            width_milli: 275,
            height_milli: 133,
        },
        0x1004,
    ),
    (
        "Owned Demo Canvas",
        "canvas",
        Rect {
            x: 0,
            y: 0,
            width: 320,
            height: 240,
        },
        LayoutAnchor {
            x_milli: 0,
            y_milli: 0,
            width_milli: 1000,
            height_milli: 1000,
        },
        0x2001,
    ),
    (
        "Owned Demo Button",
        "button",
        Rect {
            x: 100,
            y: 96,
            width: 120,
            height: 48,
        },
        LayoutAnchor {
            x_milli: 312,
            y_milli: 400,
            width_milli: 375,
            height_milli: 200,
        },
        0x2002,
    ),
];

pub(crate) fn build_semantic_registry(now_ms: u64) -> SemanticTargetRegistry {
    let registry = SemanticTargetRegistry::new();
    for &(label, role, rect, anchor, fp) in KNOWN_TARGETS {
        let key = SemanticTargetKey {
            app_id: DEMO_APP_ID.to_string(),
            role: role.to_string(),
            name_hash: SemanticTargetKey::hash_name(label),
            layout_anchor: anchor,
            visual_fingerprint: fp,
        };
        registry.upsert(SemanticTargetEntry {
            key,
            rect,
            confidence_milli: 950,
            app_version: DEMO_APP_VERSION,
            snapshot_epoch: DEMO_EPOCH,
            inserted_at_ms: now_ms,
            ttl_ms: DEMO_TTL_MS,
            label: Some(label.to_string()),
        });
    }
    registry
}

pub(crate) fn probe_semantic_matches(
    registry: &SemanticTargetRegistry,
    query: &str,
    now_ms: u64,
    epoch: u64,
    app_version: u64,
) -> Vec<SemanticTargetEntry> {
    let query_lower = query.to_ascii_lowercase();
    let query_hash = SemanticTargetKey::hash_name(query);
    let mut matches = Vec::new();
    for &(label, role, _rect, anchor, fp) in KNOWN_TARGETS {
        let key = SemanticTargetKey {
            app_id: DEMO_APP_ID.to_string(),
            role: role.to_string(),
            name_hash: SemanticTargetKey::hash_name(label),
            layout_anchor: anchor,
            visual_fingerprint: fp,
        };
        let is_exact = key.name_hash == query_hash;
        let is_substr = !query_lower.is_empty() && label.to_ascii_lowercase().contains(&query_lower);
        if is_exact || is_substr {
            if let Some(entry) = registry.lookup(&key, now_ms, epoch, app_version) {
                matches.push(entry);
            }
        }
    }
    matches
}

pub(crate) fn format_match_json(entry: &SemanticTargetEntry) -> String {
    let label = entry.label.as_deref().unwrap_or("");
    format!(
        "{{\"label\":\"{}\",\"role\":\"{}\",\"name_hash\":\"0x{:016x}\",\"rect\":{{\"x\":{},\"y\":{},\"width\":{},\"height\":{}}},\"confidence_milli\":{}}}",
        json_escape(label),
        json_escape(&entry.key.role),
        entry.key.name_hash,
        entry.rect.x,
        entry.rect.y,
        entry.rect.width,
        entry.rect.height,
        entry.confidence_milli,
    )
}
