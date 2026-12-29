"""Privacy-safe multimodal QA gates (visual PNG/HTML + audio WAV/MP3)."""

from __future__ import annotations

from fractalpus.multimodal_qa.audio_gate import evaluate_audio_qa
from fractalpus.multimodal_qa.modality_true_ux_judge import (
    ExpectedVisualDelta,
    HOSTED_VISION_ALLOWED_PROVENANCES,
    HostedJevVisionBoundary,
    MODEL_SLUG_JEV_1_16_0,
    ModalityTrueUXJudge,
    ModalityTrueUXVerdict,
    ReplanRecommendation,
    decode_png_rgb,
    encode_png_rgb,
    redact_png_regions_black,
)
from fractalpus.multimodal_qa.runner import (
    run_audio_qa_gate,
    run_multimodal_qa_gate,
    run_smartscript_qa_gate,
    run_visual_qa_gate,
)
from fractalpus.multimodal_qa.types import (
    ALLOWED_PROVENANCES,
    AudioQAResult,
    HOSTED_JEV_ALLOWED_PROVENANCES,
    LEDGER_PROVENANCES,
    MultimodalQAReceipt,
    QADecision,
    QAStatus,
    VisualQAResult,
    assert_privacy_safe_path,
    scrub_local_path,
    scrub_value,
    validate_capture_provenance,
)
from fractalpus.multimodal_qa.visual_gate import (
    evaluate_visual_qa,
    inspect_html_text,
    inspect_png_bytes,
)

__all__ = [
    "ALLOWED_PROVENANCES",
    "HOSTED_JEV_ALLOWED_PROVENANCES",
    "LEDGER_PROVENANCES",
    "QADecision",
    "QAStatus",
    "VisualQAResult",
    "AudioQAResult",
    "MultimodalQAReceipt",
    "validate_capture_provenance",
    "assert_privacy_safe_path",
    "scrub_local_path",
    "scrub_value",
    "inspect_png_bytes",
    "inspect_html_text",
    "evaluate_visual_qa",
    "evaluate_audio_qa",
    "run_visual_qa_gate",
    "run_audio_qa_gate",
    "run_multimodal_qa_gate",
    "run_smartscript_qa_gate",
    # modality_true_ux_judge
    "HOSTED_VISION_ALLOWED_PROVENANCES",
    "MODEL_SLUG_JEV_1_16_0",
    "ExpectedVisualDelta",
    "HostedJevVisionBoundary",
    "ModalityTrueUXJudge",
    "ModalityTrueUXVerdict",
    "ReplanRecommendation",
    "decode_png_rgb",
    "encode_png_rgb",
    "redact_png_regions_black",
]
