use std::collections::HashMap;
use std::sync::{Arc, RwLock};

use super::snapshot::Rect;

const FNV_OFFSET_BASIS_64: u64 = 0xcbf29ce484222325;
const FNV_PRIME_64: u64 = 0x100000001b3;

/// Normalized layout anchor expressed in milli-units (0..=1000).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct LayoutAnchor {
    pub x_milli: u16,
    pub y_milli: u16,
    pub width_milli: u16,
    pub height_milli: u16,
}

/// Composite key identifying a semantic UI target across snapshots.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct SemanticTargetKey {
    pub app_id: String,
    pub role: String,
    pub name_hash: u64,
    pub layout_anchor: LayoutAnchor,
    pub visual_fingerprint: u64,
}

impl SemanticTargetKey {
    /// Deterministic FNV-1a 64-bit hash for a target's accessible name.
    pub fn hash_name(name: &str) -> u64 {
        let mut hash = FNV_OFFSET_BASIS_64;
        for &byte in name.as_bytes() {
            hash ^= byte as u64;
            hash = hash.wrapping_mul(FNV_PRIME_64);
        }
        hash
    }
}

/// Cached semantic target entry stored inside `SemanticTargetRegistry`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SemanticTargetEntry {
    pub key: SemanticTargetKey,
    pub rect: Rect,
    pub confidence_milli: u32,
    pub app_version: u64,
    pub snapshot_epoch: u64,
    pub inserted_at_ms: u64,
    pub ttl_ms: u64,
    pub label: Option<String>,
}

impl SemanticTargetEntry {
    /// Returns `true` when the entry's age at `now_ms` meets or exceeds `ttl_ms`.
    pub fn is_expired(&self, now_ms: u64) -> bool {
        now_ms.saturating_sub(self.inserted_at_ms) >= self.ttl_ms
    }
}

/// Thread-safe shared registry of semantic target descriptors.
#[derive(Debug, Clone)]
pub struct SemanticTargetRegistry {
    inner: Arc<RwLock<HashMap<SemanticTargetKey, SemanticTargetEntry>>>,
}

impl Default for SemanticTargetRegistry {
    fn default() -> Self {
        Self::new()
    }
}

impl SemanticTargetRegistry {
    pub fn new() -> Self {
        Self {
            inner: Arc::new(RwLock::new(HashMap::new())),
        }
    }

    pub fn upsert(&self, entry: SemanticTargetEntry) {
        let mut map = self.inner.write().unwrap_or_else(|e| e.into_inner());
        map.insert(entry.key.clone(), entry);
    }

    pub fn lookup(
        &self,
        key: &SemanticTargetKey,
        now_ms: u64,
        current_snapshot_epoch: u64,
        current_app_version: u64,
    ) -> Option<SemanticTargetEntry> {
        let map = self.inner.read().unwrap_or_else(|e| e.into_inner());
        let entry = map.get(key)?;
        if entry.is_expired(now_ms)
            || entry.snapshot_epoch != current_snapshot_epoch
            || entry.app_version != current_app_version
        {
            return None;
        }
        Some(entry.clone())
    }

    pub fn evict_expired(&self, now_ms: u64) -> usize {
        let mut map = self.inner.write().unwrap_or_else(|e| e.into_inner());
        let before = map.len();
        map.retain(|_, entry| !entry.is_expired(now_ms));
        before - map.len()
    }

    pub fn invalidate_epoch(&self, min_valid_epoch: u64) -> usize {
        let mut map = self.inner.write().unwrap_or_else(|e| e.into_inner());
        let before = map.len();
        map.retain(|_, entry| entry.snapshot_epoch >= min_valid_epoch);
        before - map.len()
    }

    pub fn invalidate_app_version(&self, app_id: &str, min_valid_version: u64) -> usize {
        let mut map = self.inner.write().unwrap_or_else(|e| e.into_inner());
        let before = map.len();
        map.retain(|_, entry| {
            !(entry.key.app_id == app_id && entry.app_version < min_valid_version)
        });
        before - map.len()
    }

    pub fn len(&self) -> usize {
        let map = self.inner.read().unwrap_or_else(|e| e.into_inner());
        map.len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    pub fn clear(&self) {
        let mut map = self.inner.write().unwrap_or_else(|e| e.into_inner());
        map.clear();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_key(app_id: &str, name: &str, fingerprint: u64) -> SemanticTargetKey {
        SemanticTargetKey {
            app_id: app_id.to_string(),
            role: "button".to_string(),
            name_hash: SemanticTargetKey::hash_name(name),
            layout_anchor: LayoutAnchor {
                x_milli: 100,
                y_milli: 200,
                width_milli: 150,
                height_milli: 40,
            },
            visual_fingerprint: fingerprint,
        }
    }

    fn sample_entry(
        key: SemanticTargetKey,
        app_version: u64,
        snapshot_epoch: u64,
        inserted_at_ms: u64,
        ttl_ms: u64,
    ) -> SemanticTargetEntry {
        SemanticTargetEntry {
            key,
            rect: Rect {
                x: 10,
                y: 20,
                width: 80,
                height: 30,
            },
            confidence_milli: 950,
            app_version,
            snapshot_epoch,
            inserted_at_ms,
            ttl_ms,
            label: Some("Submit".to_string()),
        }
    }

    #[test]
    fn hash_name_is_deterministic() {
        let h1 = SemanticTargetKey::hash_name("Submit");
        let h2 = SemanticTargetKey::hash_name("Submit");
        let h3 = SemanticTargetKey::hash_name("Cancel");
        assert_eq!(h1, h2);
        assert_ne!(h1, h3);
    }

    #[test]
    fn lookup_enforces_ttl_epoch_and_app_version() {
        let registry = SemanticTargetRegistry::new();
        let key = sample_key("app.editor", "Submit", 0xABCD);
        registry.upsert(sample_entry(key.clone(), 2, 10, 1000, 500));

        assert!(registry.lookup(&key, 1499, 10, 2).is_some());
        assert!(registry.lookup(&key, 1500, 10, 2).is_none());
        assert!(registry.lookup(&key, 1200, 11, 2).is_none());
        assert!(registry.lookup(&key, 1200, 10, 3).is_none());
    }

    #[test]
    fn bulk_evict_and_invalidation() {
        let registry = SemanticTargetRegistry::new();
        let k1 = sample_key("app.a", "Save", 1);
        let k2 = sample_key("app.a", "Open", 2);
        let k3 = sample_key("app.b", "Close", 3);

        registry.upsert(sample_entry(k1.clone(), 1, 5, 100, 50));
        registry.upsert(sample_entry(k2.clone(), 2, 8, 100, 500));
        registry.upsert(sample_entry(k3.clone(), 1, 9, 100, 500));

        assert_eq!(registry.evict_expired(160), 1);
        assert_eq!(registry.len(), 2);

        assert_eq!(registry.invalidate_app_version("app.a", 3), 1);
        assert_eq!(registry.len(), 1);

        assert_eq!(registry.invalidate_epoch(10), 1);
        assert!(registry.is_empty());
    }
}
