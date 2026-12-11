"""Strict input contract for de-identified real-world indoor-climate cases."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_CASE_ID_PATTERN = r"^[A-Za-z0-9_-]{8,64}$"
_HMAC_KEY_PATTERN = r"^hmac-sha256:[a-f0-9]{64}$"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class EvidenceEvent(StrictModel):
    """One feedback/event row, with time shifted relative to its evaluation anchor."""

    recommendation_key: str = Field(pattern=_HMAC_KEY_PATTERN)
    event_type: Literal["liked", "disliked", "neutral", "temperature_mismatch_reported"]
    source: Literal["outfit_feedback", "event_api"] | None = None
    signal_strength: Literal["weak", "medium", "strong"] | None = None
    reason: Literal["too_cold", "too_warm"] | None = None
    reason_tags: list[Literal["too_cold", "too_warm"]] = Field(default_factory=list, max_length=2)
    temperature_c: float | None = Field(default=None, allow_inf_nan=False)
    temperature_source: Literal["recommendation_snapshot", "event_payload"] | None = None
    signal: Literal["indoor_cold", "indoor_warm"] | None = None
    # Negative seconds before the anchor. Exact calendar dates are never exported.
    occurred_at_offset_seconds: int = Field(ge=-(30 * 24 * 60 * 60), le=0)
    # For events sharing the same offset, 0 is newest; larger values are older.
    event_order: int = Field(default=0, ge=0, le=999_999)

    @model_validator(mode="after")
    def validate_temperature_provenance(self) -> "EvidenceEvent":
        if self.temperature_c is None and self.temperature_source is not None:
            raise ValueError("temperature_source requires temperature_c")
        if self.temperature_c is not None and self.temperature_source is None:
            raise ValueError("temperature_c requires temperature_source")
        return self


class EvaluationCase(StrictModel):
    """One user, one recommendation anchor, and the preceding 30-day evidence."""

    schema_version: Literal[1] = 1
    case_id: str = Field(pattern=_CASE_ID_PATTERN)
    subject_key: str = Field(pattern=_HMAC_KEY_PATTERN)
    commute_exposure: Literal["less_outdoor", "more_outdoor"] | None = None
    season_bucket: Literal["spring", "summer", "autumn", "winter"] | None = None
    events: list[EvidenceEvent] = Field(default_factory=list, max_length=500)
    reference_label: Literal[
        "indoor_cold", "indoor_warm", "no_stable_indoor_bias", "unknown"
    ] = "unknown"
    reference_source: Literal[
        "explicit_user_confirmation",
        "longitudinal_user_confirmation",
        "annotator_only",
        "missing",
    ] = "missing"

    @model_validator(mode="after")
    def validate_reference_source(self) -> "EvaluationCase":
        if self.reference_source == "missing" and self.reference_label != "unknown":
            raise ValueError("missing reference_source requires reference_label=unknown")
        if (
            self.reference_source in {"explicit_user_confirmation", "longitudinal_user_confirmation"}
            and self.reference_label == "unknown"
        ):
            raise ValueError("gold reference sources require a known reference_label")
        return self
