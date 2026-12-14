"""Public, categorical Designer process facts derived from a pinned task plan."""

from typing import Any

from app.application.ask.outfit_comparison import (
    COMPARISON_AXES,
    COMPARISON_COLORS,
    COMPARISON_FITS,
    COMPARISON_SLOTS,
)
from app.application.ask.task_plan import DesignerTaskPlan
from app.application.ask.visual_reference import (
    REFERENCE_CATEGORIES,
    REFERENCE_COLORS,
    REFERENCE_FORMALITY,
    REFERENCE_STYLES,
)

PLAN_ACTIVITY = "aidrobe.ask_plan"
EVIDENCE_ACTIVITY = "aidrobe.ask_evidence"
EVIDENCE_FILTERS = (
    "category", "color", "season", "formality", "fit", "name", "style", "preference",
)
CHECK_CRITERIA = ("wearable", "completeness", "season", "scope", "occasion", "weather")
REJECTION_REASONS = frozenset({
    "scope", "unavailable_item", "missing_piece", "conflicting_slots", "season", "weather", "occasion",
})
PLAN_MODES = frozenset({"local_adjustment", "additive_refinement", "full_redesign"})
PLAN_SLOTS = ("top", "bottom", "outerwear", "dress", "shoes")


def public_plan_content(plan: DesignerTaskPlan, *, committed: bool) -> dict[str, Any]:
    # Never copy provider reasoning, prompt text, IDs, budget or tool arguments.
    preserved = {plan.source_item_categories[item] for item in plan.preserved_item_ids}
    locked = set(plan.locked_item_categories.values())
    return {
        "stage": "scope_committed" if committed else "scope_planned",
        "mode": plan.mode,
        "target_slots": [slot for slot in PLAN_SLOTS if slot in plan.target_slots],
        "preserved_slots": [slot for slot in PLAN_SLOTS if slot in preserved],
        "locked_slots": [slot for slot in PLAN_SLOTS if slot in locked],
    }


def public_process_event(run_id: str, kind: str, content: dict[str, Any]) -> dict[str, Any]:
    if kind == PLAN_ACTIVITY:
        validate_public_plan(content)
        key = "design_scope" if content["stage"] == "scope_committed" else "design_scope_planned"
    elif kind == EVIDENCE_ACTIVITY:
        validate_public_evidence(content)
        key = content["stage"]
        if key == "wardrobe_search" and "category" in content:
            key += "/" + content["category"]
    else:
        raise ValueError("unknown Ask process activity")
    return {
        "type": "ACTIVITY_SNAPSHOT", "messageId": f"{run_id}/activity/{key}",
        "activityType": kind, "content": content,
    }


def public_plan_event(run_id: str, plan: DesignerTaskPlan) -> dict[str, Any]:
    return public_process_event(run_id, PLAN_ACTIVITY, public_plan_content(plan, committed=True))


def validate_public_plan(content: dict[str, Any]) -> None:
    if set(content) != {"stage", "mode", "target_slots", "preserved_slots", "locked_slots"}:
        raise ValueError("unapproved public design scope fields")
    mode = content["mode"]
    if (
        content["stage"] not in ("scope_planned", "scope_committed")
        or not isinstance(mode, str) or mode not in PLAN_MODES
    ):
        raise ValueError("invalid public design scope")
    for key in ("target_slots", "preserved_slots", "locked_slots"):
        slots = content[key]
        if (
            not isinstance(slots, list) or len(slots) > len(PLAN_SLOTS)
            or any(not isinstance(slot, str) or slot not in PLAN_SLOTS for slot in slots)
            or len(set(slots)) != len(slots)
        ):
            raise ValueError("invalid public design scope slots")



def _valid_codes(value: Any, allowed: tuple[str, ...]) -> bool:
    return (
        isinstance(value, list) and len(value) <= len(allowed)
        and all(isinstance(code, str) and code in allowed for code in value)
        and len(set(value)) == len(value)
    )


def validate_public_evidence(content: dict[str, Any]) -> None:
    stage = content.get("stage")
    if stage == "materials_prepared":
        count = content.get("count")
        if type(count) is int and 1 <= count <= 3:
            allowed = {
                "stage", "count", "pdf_text_count", "pdf_partial_count", "pdf_ocr_count",
                "docx_text_count", "image_count", "reused",
            }
            pdf_count, partial = content.get("pdf_text_count", 0), content.get("pdf_partial_count", 0)
            image_count = content.get("image_count", 0)
            ocr_count, docx_count = content.get("pdf_ocr_count", 0), content.get("docx_text_count", 0)
            if (
                set(content) <= allowed
                and ("pdf_text_count" in content) == ("pdf_partial_count" in content)
                and type(pdf_count) is int and 0 <= pdf_count <= count
                and ("pdf_text_count" not in content or pdf_count > 0)
                and type(partial) is int and 0 <= partial <= pdf_count
                and type(image_count) is int and 0 <= image_count <= 2
                and ("image_count" not in content or image_count > 0)
                and type(ocr_count) is int and 0 <= ocr_count <= pdf_count
                and ("pdf_ocr_count" not in content or ocr_count > 0)
                and type(docx_count) is int and 0 <= docx_count <= count
                and ("docx_text_count" not in content or docx_count > 0)
                and ("reused" not in content or content["reused"] is True)
                and pdf_count + image_count + docx_count <= count
            ):
                return
    elif stage == "image_observed":
        usable, count = content.get("usable"), content.get("garment_count")
        if (
            set(content) == {"stage", "usable", "garment_count", "categories", "palette", "styles"}
            and type(usable) is bool and type(count) is int and 0 <= count <= 8
            and _valid_codes(content["categories"], REFERENCE_CATEGORIES)
            and _valid_codes(content["palette"], REFERENCE_COLORS) and len(content["palette"]) <= 5
            and _valid_codes(content["styles"], REFERENCE_STYLES) and len(content["styles"]) <= 5
            and ((usable and count > 0 and 1 <= len(content["categories"]) <= count)
                 or (not usable and count == 0 and not any(
                     content[key] for key in ("categories", "palette", "styles")
                 )))
        ):
            return
    elif stage == "reference_comparison":
        sources = content.get("sources")
        if (
            set(content) == {"stage", "sources", "shared_palette", "shared_styles", "formality_relation"}
            and isinstance(sources, list) and len(sources) == 2
            and all(isinstance(source, dict) for source in sources)
        ):
            for source in sources:
                if (
                    set(source) != {"number", "usable", "garment_count", "categories", "palette", "styles", "formality"}
                    or type(source["number"]) is not int or not 1 <= source["number"] <= 3
                    or source["usable"] is not True or not isinstance(source["formality"], str)
                    or source["formality"] not in REFERENCE_FORMALITY
                ):
                    raise ValueError("invalid public reference source")
                validate_public_evidence({
                    "stage": "image_observed",
                    **{key: source[key] for key in ("usable", "garment_count", "categories", "palette", "styles")},
                })
            first, second = sources
            relation = (
                "unknown" if "unknown" in (first["formality"], second["formality"])
                else "same" if first["formality"] == second["formality"] else "different"
            )
            if (
                first["number"] < second["number"]
                and content["shared_palette"] == sorted((set(first["palette"]) & set(second["palette"])) - {"unknown"})
                and content["shared_styles"] == sorted(set(first["styles"]) & set(second["styles"]))
                and content["formality_relation"] == relation
            ):
                return
    elif stage == "candidate_shortlist":
        count, feasible = content.get("count"), content.get("feasible_count")
        if (
            set(content) == {"stage", "count", "feasible_count"}
            and type(count) is int and 0 <= count <= 18
            and type(feasible) is int and 0 <= feasible <= 4
            and (feasible == 0 or count >= 2)
        ):
            return
    elif stage == "context_prepared":
        count, preferences, history = (
            content.get("count"), content.get("preference_count"), content.get("has_history"),
        )
        if (
            set(content) == {"stage", "count", "preference_count", "has_history"}
            and type(count) is int and 0 <= count <= 80
            and type(preferences) is int and 0 <= preferences <= 16
            and type(history) is bool
        ):
            return
    elif stage in ("candidate_comparison", "selected_comparison"):
        validate_public_comparison(content)
        return
    elif stage == "wardrobe_search":
        count = content.get("count")
        keys = {"stage", "count", "filters"}
        if (
            set(content) in (keys, keys | {"category"})
            and type(count) is int and 0 <= count <= 20
            and _valid_codes(content["filters"], EVIDENCE_FILTERS)
            and (
                "category" not in content
                or (content["category"] in PLAN_SLOTS and "category" in content["filters"])
            )
        ):
            return
    elif stage == "weather_read":
        if set(content) == {"stage", "kind"} and content["kind"] in ("current", "forecast", "unavailable"):
            return
    elif stage == "outfit_limits":
        if set(content) == {"stage", "weather_checked"} and type(content["weather_checked"]) is bool:
            return
    elif stage == "candidate_rejected":
        reason = content.get("reason")
        if set(content) == {"stage", "reason"} and isinstance(reason, str) and reason in REJECTION_REASONS:
            return
    elif stage in ("candidate_validated", "reply_checked"):
        count = content.get("count")
        if (
            set(content) == {"stage", "count", "criteria"}
            and type(count) is int and 1 <= count <= 8
            and _valid_codes(content["criteria"], CHECK_CRITERIA)
            and "wearable" in content["criteria"]
        ):
            return
    raise ValueError("unapproved public Ask evidence")



def validate_public_comparison(content: dict[str, Any]) -> None:
    if set(content) != {"stage", "changes", "dimensions"} or content["stage"] not in (
        "candidate_comparison", "selected_comparison",
    ):
        raise ValueError("unapproved comparison fields")
    changes, dimensions = content["changes"], content["dimensions"]
    if not isinstance(changes, list) or not 1 <= len(changes) <= len(COMPARISON_SLOTS):
        raise ValueError("invalid comparison changes")
    slots: set[str] = set()
    for change in changes:
        if not isinstance(change, dict) or set(change) != {
            "slot", "first_color", "second_color", "first_fit", "second_fit",
        }:
            raise ValueError("unapproved comparison garment")
        slot = change["slot"]
        if not isinstance(slot, str) or slot not in COMPARISON_SLOTS or slot in slots:
            raise ValueError("invalid comparison slot")
        slots.add(slot)
        for side in ("first", "second"):
            color, fit = change[f"{side}_color"], change[f"{side}_fit"]
            if (
                not isinstance(color, str) or color not in COMPARISON_COLORS | {"unknown", "absent"}
                or not isinstance(fit, str) or fit not in COMPARISON_FITS | {"unknown", "absent"}
                or (color == "absent") != (fit == "absent")
            ):
                raise ValueError("invalid comparison garment attribute")
        if change["first_color"] == change["second_color"] == "absent":
            raise ValueError("empty comparison slot")
    if not isinstance(dimensions, list) or len(dimensions) > len(COMPARISON_AXES):
        raise ValueError("invalid comparison dimensions")
    axes: set[str] = set()
    for metric in dimensions:
        if not isinstance(metric, dict) or set(metric) != {"axis", "direction"}:
            raise ValueError("unapproved comparison dimension")
        axis, direction = metric["axis"], metric["direction"]
        if not isinstance(axis, str) or axis not in COMPARISON_AXES or axis in axes:
            raise ValueError("invalid comparison axis")
        if direction not in ("first", "second", "equal"):
            raise ValueError("invalid comparison direction")
        axes.add(axis)
