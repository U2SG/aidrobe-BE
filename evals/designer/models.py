"""Strict schema for the offline Designer task-plan evaluation corpus."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.application.ask.task_plan import PlanMode, Slot

SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
SCHEMA_ID = "https://github.com/U2SG/aidrobe-BE/evals/designer/schema.v1.json"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WardrobeFixture(StrictModel):
    id: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
    category: str = Field(min_length=1)


class ExpectedPlan(StrictModel):
    accepted: bool
    error_contains: str | None = None
    mode: PlanMode | None = None
    target_slots: list[Slot] = Field(default_factory=list)
    required_target_slots: list[Slot] = Field(default_factory=list)
    change_item_ids: list[str] = Field(default_factory=list)
    preserved_item_ids: list[str] = Field(default_factory=list)
    flexible_item_ids: list[str] = Field(default_factory=list)
    minimum_replacement_count: int = Field(default=0, ge=0, le=5)

    @model_validator(mode="after")
    def outcome_is_complete(self) -> Self:
        if self.accepted:
            if self.mode is None or self.error_contains is not None:
                raise ValueError("accepted scenarios require a mode and cannot expect an error")
        elif self.mode is not None or not self.error_contains:
            raise ValueError("rejected scenarios require error_contains and no mode")
        return self


class DesignerScenario(StrictModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    description: str = Field(min_length=1)
    coverage: list[str] = Field(min_length=1)
    question: str = Field(min_length=1)
    wardrobe: list[WardrobeFixture] = Field(min_length=1)
    current_outfit_ids: list[str] = Field(default_factory=list)
    selected_change_item_ids: list[str] = Field(default_factory=list)
    locked_item_ids: list[str] = Field(default_factory=list)
    excluded_item_ids: list[str] = Field(default_factory=list)
    redesign_all: bool = False
    expected: ExpectedPlan

    @model_validator(mode="after")
    def references_are_grounded(self) -> Self:
        wardrobe_ids = [item.id for item in self.wardrobe]
        known = set(wardrobe_ids)
        if len(known) != len(wardrobe_ids):
            raise ValueError("wardrobe item IDs must be unique")
        if len(set(self.coverage)) != len(self.coverage):
            raise ValueError("coverage tags must be unique")
        if len(set(self.current_outfit_ids)) != len(self.current_outfit_ids):
            raise ValueError("current outfit item IDs must be unique")
        if len(set(self.selected_change_item_ids)) != len(self.selected_change_item_ids):
            raise ValueError("selected change item IDs must be unique")
        if not set(self.current_outfit_ids).issubset(known):
            raise ValueError("current outfit contains an unknown wardrobe item")
        if not set(self.selected_change_item_ids).issubset(self.current_outfit_ids):
            raise ValueError("selected changes must refer to current outfit items")
        if not set(self.locked_item_ids).issubset(known):
            raise ValueError("locked items must exist in the wardrobe")
        if not set(self.excluded_item_ids).issubset(known):
            raise ValueError("excluded items must exist in the wardrobe")
        if set(self.locked_item_ids) & set(self.excluded_item_ids):
            raise ValueError("an item cannot be both locked and excluded")
        for field_name in ("change_item_ids", "preserved_item_ids", "flexible_item_ids"):
            if not set(getattr(self.expected, field_name)).issubset(set(self.current_outfit_ids)):
                raise ValueError(f"expected {field_name} must belong to the source outfit")
        return self


class DesignerCorpus(StrictModel):
    schema_version: Literal["1.0"]
    scenarios: list[DesignerScenario] = Field(min_length=20)

    @model_validator(mode="after")
    def unique_scenario_ids(self) -> Self:
        ids = [scenario.id for scenario in self.scenarios]
        if len(ids) != len(set(ids)):
            raise ValueError("scenario IDs must be unique")
        return self


def designer_corpus_json_schema() -> dict[str, object]:
    schema = DesignerCorpus.model_json_schema()
    schema["$schema"] = SCHEMA_DIALECT
    schema["$id"] = SCHEMA_ID
    return schema
