//! Deterministic vision adapter interface for dirty-tile perception queries.
//!
//! Extracts tile crops from a [`SurfaceSnapshot`](super::snapshot::SurfaceSnapshot)
//! and dispatches queries through a [`TileSubscriptionBatcher`](super::batcher::TileSubscriptionBatcher).
//! The local mock, hosted Jev HTTP client, and persistent IPC client share the
//! [`VisionClient`] interface and confidence gate.

#[path = "vision_cells/bridge.rs"]
mod bridge;
#[path = "vision_cells/credentials.rs"]
mod credentials;
#[path = "vision_cells/hosted.rs"]
mod hosted;
#[path = "vision_cells/queries.rs"]
mod queries;
#[path = "vision_cells/redaction.rs"]
mod redaction;
#[path = "vision_cells/responses.rs"]
mod responses;

pub use bridge::{
    JevBridgeVisionClient, VisionBridgeTransport, HOSTED_JEV_DEFAULT_BASE_URL,
    HOSTED_JEV_DEFAULT_MODEL,
};
pub use queries::{
    apply_confidence_gate, dispatch_dirty_tile_batch, LocalMockVisionClient, TileCrop,
    VisionClient, VisionQuery, VisionQueryStatus, VisionReceipt, VisionResult, VisionTaskKind,
};

#[cfg(test)]
#[path = "vision_cells/tests.rs"]
mod tests;
