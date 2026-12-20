//! Shared perception layer for `fractalpus-cul`.
//!
//! Pure `std` Rust 2021 implementation providing:
//! - [`snapshot`]: Versioned immutable [`Arc<SurfaceSnapshot>`] storage, bounded reader leases,
//!   and explicit non-pixel invalidation tracking.
//! - [`feature_bank`]: Deterministic integer/fixed-point feature descriptors with asymmetric
//!   orientation and enabled-state cues, authorized visit reuse, and non-`Clone` private approvals.
//! - [`batcher`]: Budgeted [`TileSubscriptionBatcher`] for `Box`, `Noul`, and `Choice` tile queries
//!   with epistemic verification boundaries.

pub mod batcher;
pub mod feature_bank;
pub mod snapshot;

pub use batcher::{
    verify_hypothesis_for_action, BatchGroup, BudgetLimits, BudgetUsage, QueryKind, QueryStatus,
    RemoteHypothesis, RoutedOutcome, SubscriptionKey, SubscriptionRequest, TileSubscriptionBatcher,
};
pub use feature_bank::{
    benchmark_shared_vs_private, AuthorizedVisit, FeatureBank, FeatureBankBenchmark,
    FeatureDescriptor, PrivateApproval,
};
pub use snapshot::{
    BindingExpectation, InvalidationCause, PerceptionError, ReaderLease, Rect, SnapshotStore,
    SurfaceSnapshot, Transform2D,
};
