//! Shared perception layer for `fractalpus-ghost-hands`.
//!
//! Pure `std` Rust 2021 implementation providing:
//! - [`snapshot`]: Versioned immutable [`Arc<SurfaceSnapshot>`] storage, bounded reader leases,
//!   thread-safe [`SharedSnapshotStore`], and explicit non-pixel invalidation tracking.
//! - [`dirty_tiles`]: Deterministic RGBA tile-grid partitioning with FNV-1a fingerprints and
//!   zero-clone dirty/skipped tile tracking.
//! - [`feature_bank`]: Deterministic integer/fixed-point feature descriptors with asymmetric
//!   orientation and enabled-state cues, authorized visit reuse, and non-`Clone` private approvals.
//! - [`semantic_registry`]: Thread-safe semantic-identity target cache with TTL expiry and
//!   bulk epoch/app-version invalidation.
//! - [`batcher`]: Budgeted [`TileSubscriptionBatcher`] for `Box`, `Noul`, and `Choice` tile queries
//!   with epistemic verification boundaries.
//! - [`vision_adapter`]: Dirty-tile crop [`VisionClient`] adapter with explicit confidence-gated
//!   abstention and batch integration.

pub mod batcher;
pub mod dirty_tiles;
pub mod fast_path;
pub mod feature_bank;
pub mod semantic_registry;
pub mod snapshot;
pub mod vision_adapter;

pub use batcher::{
    verify_hypothesis_for_action, BatchGroup, BudgetLimits, BudgetUsage, QueryKind, QueryStatus,
    RemoteHypothesis, RoutedOutcome, SpeculativeActionBatcher, SpeculativeBatchReport,
    SpeculativeStep, SpeculativeStepObservation, SpeculativeStepOutcome, SpeculativeStepStatus,
    SubscriptionKey, SubscriptionRequest, TileSubscriptionBatcher,
};
pub use dirty_tiles::{
    coalesce_dirty_tiles, compute_dhash_rgba8, hamming_distance, is_perceptually_unchanged,
    CoalescedDirtyRegion, DirtyTileIndex, TileCoord, TileDiffDecision, TileDiffGate,
    TileUpdateSummary,
};
pub use fast_path::{
    compute_strided_tile_dhash_rgba8, decode_base64, decode_hex, parse_ax_nodes, AxNode,
    AxNodeModification, AxTreeDeltaEngine, AxTreeDeltaResult, BatchTileDhashEngine,
    BatchTileDiffResult, CoalescedRegionDto, DirtyTileEntry,
};
pub use feature_bank::{
    benchmark_shared_vs_private, AuthorizedVisit, FeatureBank, FeatureBankBenchmark,
    FeatureDescriptor, PrivateApproval,
};
pub use semantic_registry::{LayoutAnchor, SemanticTargetEntry, SemanticTargetKey, SemanticTargetRegistry};
pub use snapshot::{
    BindingExpectation, InvalidationCause, PerceptionError, ReaderLease, Rect,
    SharedSnapshotLease, SharedSnapshotMetrics, SharedSnapshotStore, SnapshotStore,
    SurfaceSnapshot, Transform2D,
};
pub use vision_adapter::{
    apply_confidence_gate, dispatch_dirty_tile_batch, JevBridgeVisionClient,
    LocalMockVisionClient, TileCrop, VisionBridgeTransport, VisionClient, VisionQuery,
    VisionQueryStatus, VisionResult, VisionTaskKind,
};
