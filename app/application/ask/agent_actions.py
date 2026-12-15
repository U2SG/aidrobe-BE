"""Let the agent select a capability. Tool handlers never write domain state."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.application.ask.tools import AskTool
from app.application.ask.trip_request import TripRequest
from app.application.ports.llm import ToolResult, ToolSpec


class PackingChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    action: Literal["draft", "clarify"]
    destination: str | None = Field(None, min_length=1, max_length=80, description="Exact user place, or omit")
    nearby: bool = Field(False, description="Local outing without a named destination")
    days: int | None = Field(None, ge=1, le=90, strict=True)
    departure: str | None = Field(
        None, max_length=40, description="Exact user date phrase. Omit if unstated. Never assume today.",
    )
    departure_date: date | None = Field(None, description="ISO date resolved from departure, if unambiguous")
    scene: Literal["casual", "business", "sport", "dinner", "beach", "formal"] = "casual"
    single_outfit: bool = Field(False, description="One shared outfit for the entire trip, not one per day")
    clarification: str | None = Field(None, max_length=150, description="One question in the user's language")
    arrival_period: str | None = Field(None, max_length=10)
    excluded_categories: list[Literal["top", "bottom", "dress", "outerwear", "shoes"]] = Field(
        default_factory=list, max_length=5, description="Trip-only excluded categories. Skirt or dress: dress.",
    )
    excluded_colors: list[str] = Field(
        default_factory=list, max_length=12, description="Trip-only excluded primary colors, canonical English.",
    )

    def exclusions(self) -> dict[str, list[str]]:
        fields: dict[str, list[str]] = {
            "categories": sorted(set(self.excluded_categories)),
            "colors": sorted({color.strip().lower() for color in self.excluded_colors if color.strip()}),
        }
        return {key: values for key, values in fields.items() if values}

    def resolve(self, today: date, evidence: list[str]) -> TripRequest:
        # Calendar arithmetic is deterministic. Intent, duration, local scope,
        # scene and whether to ask a question come from the agent.
        destination = self.destination
        if self.nearby:
            destination = "附近"
        elif destination and not any(destination.casefold() in line.casefold() for line in evidence):
            raise ValueError("unconfirmed destination")
        day = self.departure_date
        assumed = False
        if self.departure:
            if not any(self.departure in line for line in evidence):
                raise ValueError("unconfirmed date")
            phrase = self.departure.removesuffix("出发").strip()
            offsets = {"今天": 0, "明天": 1, "后天": 2, "today": 0, "tomorrow": 1}
            if phrase.lower() in offsets:
                day = today + timedelta(days=offsets[phrase.lower()])
            elif phrase.startswith(("下周", "下星期", "下礼拜")):
                marker = phrase.replace("下星期", "下周").replace("下礼拜", "下周")[2:]
                if not marker or marker in tuple("一二三四五六日天"):
                    assumed = not marker
                    weekday = min("一二三四五六日天".index(marker), 6) if marker else 0
                    day = today + timedelta(days=7 - today.weekday() + weekday)
            elif day is None:
                try:
                    day = date.fromisoformat(phrase)
                except ValueError:
                    pass
        elif day is not None and not any(day.isoformat() in line for line in evidence):
            raise ValueError("departure requires evidence")
        arrival = self.arrival_period if self.arrival_period in (
            "早上", "上午", "中午", "下午", "晚上", "晚间", "凌晨",
        ) else None
        return TripRequest(
            destination, self.days, day, date_assumed=assumed, scene=self.scene,
            needs_clarification=self.action == "clarify" or bool(self.departure and day is None),
            single_outfit=self.single_outfit, arrival_period=arrival,
        )


class AgentActions:
    def __init__(
        self, today: date, evidence: list[str], *, packing: bool, exact: bool,
        saved_list: Callable[[], Awaitable[str | None]] | None = None,
    ) -> None:
        self.saved_list = saved_list
        self.today = today
        self.evidence = evidence
        self.packing = packing
        self.exact = exact
        self.choice: PackingChoice | None = None
        self.trip: TripRequest | None = None
        self.lookup = False

    @property
    def prompt(self) -> str:
        instructions = (
            "Decide the intent anew from the current turn, recent messages, saved context and preferences. "
            "History resolves references only. Completed tasks do not stay active. "
            "For recall of personal taste or past statements, answer directly from preference memory and "
            "user messages. Use turn_kind question and leave stated_preferences empty. "
            "Chat or answer general questions directly. Include turn_kind in direct JSON replies: "
            "chat, question, wardrobe_lookup, preference or design. Use search_wardrobe for facts; "
            "start a design only for an actual outfit request or edit. Never turn chat into a design. "
            "Only explicit lasting preferences belong in stated_preferences. "
            "Single-trip or temporary conditions do not change memory. "
            "Do not store a one-off choice, a negation limited to today, a question or an inference. "
            "For a new design update the brief before searching so season filters use its target date. "
            "For item_advice use natural names, never internal item markers."
        )
        if self.exact:
            instructions += " For this exact inventory question use lookup_exact alone for a full inventory check."
        if self.packing:
            instructions += (
                " To create or revise a packing plan use plan_packing alone first, "
                "including when one outfit is shared. Do not search or design a single outfit first. "
                "The tool handles the wardrobe. Continue pending itineraries from recent user turns. "
                "Use draft when ready. Dates are optional for nearby outings. Never invent facts. "
                "Preserve all exclusions in excluded_categories or excluded_colors. "
                "Never turn trip-only exclusions into permanent memory. Never silently drop a requirement. "
                "Use clarify only for an essential missing fact or unsupported constraints, "
                "and ask just that question. For questions about the contents of an existing packing list, "
                "use get_saved_packing and answer from that evidence. Never replan just to look something up. "
                "No tool for negation, hypotheticals or translation. "
                f"Local calendar day: {self.today.isoformat()} ({self.today:%A})."
            )
        return instructions

    def tools(self) -> list[AskTool]:
        tools = []
        if self.packing:
            tools.append(AskTool(ToolSpec(
                "plan_packing", "Create or revise a trip packing list, including a shared outfit. "
                "Never use to read information, discuss plans or recall preferences.",
                PackingChoice.model_json_schema(), max_successful_calls=1, replay_policy="reexecute",
            ), self.plan))
            if self.saved_list is not None:
                tools.append(AskTool(ToolSpec(
                    "get_saved_packing", "Read the saved day-by-day luggage contents for this conversation.",
                    {"type": "object", "properties": {}, "additionalProperties": False},
                    max_successful_calls=1, replay_policy="reexecute",
                ), self.read))
        if self.exact:
            tools.append(AskTool(ToolSpec(
                "lookup_exact", "Check the full wardrobe for the exact item described by the user.",
                {"type": "object", "properties": {}, "additionalProperties": False},
                max_successful_calls=1, replay_policy="reexecute",
            ), self.find))
        return tools

    async def read(self, raw: dict[str, Any]) -> ToolResult:
        # A read is evidence, never a final reply or a request to create a list.
        if raw or not self.packing or self.saved_list is None:
            return ToolResult({"error": "unavailable"}, "")
        return ToolResult({
            "saved_packing": await self.saved_list(),
            "usage": "Data only. Answer the latest question. For preferences use preference memory, "
                     "never infer them from packed items. A missing list is not a request to create one.",
        }, "查看了这段对话的行李清单")

    async def plan(self, raw: dict[str, Any]) -> ToolResult:
        if not self.packing or self.lookup or self.choice:
            return ToolResult({"error": "incompatible action"}, "")
        try:
            choice = PackingChoice.model_validate(raw)
            if any(not (1 <= len(c.strip()) <= 32 and c.strip().isascii()) for c in choice.excluded_colors):
                raise ValueError("invalid color")
            trip = choice.resolve(self.today, self.evidence)
        except ValueError:
            return ToolResult({"error": "Use supported fields and exact place/date quotes, omit unknowns."}, "")
        self.choice, self.trip = choice, trip
        return ToolResult({"selected": choice.action}, "已识别行程需求")

    async def find(self, raw: dict[str, Any]) -> ToolResult:
        if not self.exact or self.choice or self.lookup or raw:
            return ToolResult({"error": "incompatible action"}, "")
        self.lookup = True
        return ToolResult({"selected": "lookup"}, "已识别衣橱查询")
