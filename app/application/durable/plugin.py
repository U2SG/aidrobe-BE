"""Adapt the existing Ask/Butler runtime to a trusted, persisted domain result."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID, uuid4

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ask.answer_question import answer_question, build_item_ref_snapshots
from app.application.ask.materials import (
    AskTextMaterial,
    MaterialInputError,
    current_ask_text_materials,
    read_text_materials,
)
from app.application.ask.styling import StylingRevisionConflict
from app.application.durable.answer_delivery import AnswerSource
from app.application.durable.runtime import RunRef
from app.application.ports.llm import LlmAnswer, LlmPort
from app.application.ports.llm_context import provider_correlation
from app.application.ports.weather import WeatherPort
from app.common.item_labels import localized_item_name
from app.config.settings import get_settings
from app.infrastructure.persistence.models.wardrobe import WardrobeItem


class DomainRejected(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class RevisionConflict(DomainRejected):
    def __init__(self, conversation_id: str, revision: int) -> None:
        super().__init__("revision_conflict")
        self.conversation_id = conversation_id
        self.revision = revision


def encoded(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)


def digest(value: object) -> bytes:
    return hashlib.sha256(encoded(value).encode()).digest()


def ask_turn_from_input(run_input: dict[str, Any]) -> tuple[str, tuple[AskTextMaterial, ...]]:
    messages = run_input.get("messages", [])
    if not messages or messages[-1].get("role") != "user":
        raise DomainRejected("user_text_required")
    content = messages[-1].get("content")
    try:
        materials = read_text_materials(content)
    except MaterialInputError as exc:
        raise DomainRejected("unsupported_modality") from exc
    question = content
    if isinstance(content, list):
        question = "".join(part["text"] for part in content if part["type"] == "text")
        if not question.strip():
            raise DomainRejected("unsupported_modality")
    if not isinstance(question, str) or not question.strip() or len(question) > 2000:
        raise DomainRejected("user_text_required")
    return question, materials


def question_from_input(run_input: dict[str, Any]) -> str:
    return ask_turn_from_input(run_input)[0]


class DomainCommitStatus(StrEnum):
    PENDING_SYNC = "pending_sync"
    CONFIRMED = "confirmed"
    RECONCILING = "reconciling"
    FAILED = "failed"


@dataclass(frozen=True)
class VerifiedDecision:
    answer_id: str
    item_ids: list[str]
    revisions: list[dict[str, Any]]
    locale: str
    tokens_used: int
    domain_commit_id: UUID
    domain_commit_status: DomainCommitStatus
    item_attributes: dict[str, tuple[str, str]] = field(default_factory=dict)
    answer_source: AnswerSource | None = None
    selected_comparison: dict[str, Any] | None = None


class AgentDomainPlugin(Protocol):
    product_code: str

    async def decide(
        self, session: AsyncSession, ref: RunRef, principal_id: UUID, question: str,
        preconditions: list[dict[str, Any]], execution_id: UUID,
    ) -> VerifiedDecision: ...


class _RecoveredResponseLlm:
    """One-shot local adapter: reuse a retrieved response without another provider call."""

    def __init__(self, answer: LlmAnswer) -> None:
        self.answer = answer
        self.calls = 0

    async def ask(
        self, system_prompt: str, question: str, *, json_mode: bool = False,
    ) -> LlmAnswer:
        self.calls += 1
        if self.calls != 1:
            raise DomainRejected("provider_response_replay_mismatch")
        return self.answer

    async def polish_reason(self, prompt: str) -> str:
        return ""


class AidrobePlugin:
    product_code = "aidrobe"

    def __init__(self, llm: Callable[[], LlmPort], weather: Callable[[], WeatherPort | None]) -> None:
        self.llm = llm
        self.weather = weather

    async def decide(
        self, session: AsyncSession, ref: RunRef, principal_id: UUID, question: str,
        preconditions: list[dict[str, Any]], execution_id: UUID,
    ) -> VerifiedDecision:
        return await self._decide(
            session, ref, principal_id, question, preconditions, execution_id,
            llm=self.llm(), require_provider=True,
        )

    async def decide_from_recovered_response(
        self, session: AsyncSession, ref: RunRef, principal_id: UUID, question: str,
        preconditions: list[dict[str, Any]], execution_id: UUID, answer: LlmAnswer,
    ) -> VerifiedDecision:
        return await self._decide(
            session, ref, principal_id, question, preconditions, execution_id,
            llm=_RecoveredResponseLlm(answer), require_provider=False,
        )

    async def _decide(
        self, session: AsyncSession, ref: RunRef, principal_id: UUID, question: str,
        preconditions: list[dict[str, Any]], execution_id: UUID, *, llm: LlmPort,
        require_provider: bool,
    ) -> VerifiedDecision:
        settings = get_settings()
        if not settings.ENABLE_ASK_AIDROBE or (require_provider and settings.LLM_PROVIDER == "none"):
            raise DomainRejected("capability_unavailable")
        # Serialize context mutation without blocking the user's event subscription
        # or independently locking the platform Run row across a model call.
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"), {
            "key": encoded(["aidrobe.ask", ref.tenant_id, ref.thread_id]),
        })
        binding = (await session.execute(text("""
            SELECT c.id,c.styling_revision FROM agent_thread_domains d
            JOIN ask_conversations c ON c.id=d.conversation_id AND c.user_id=:user
            WHERE d.tenant_id=:tenant AND d.thread_id=:thread
        """), {"tenant": UUID(ref.tenant_id), "thread": ref.thread_id, "user": principal_id})).mappings().one_or_none()
        needs_binding = binding is None
        if binding is None and len(preconditions) == 1:
            condition = preconditions[0]
            if condition.get("aggregate_type") == "ask_conversation":
                try:
                    requested_conversation_id = UUID(str(condition["aggregate_id"]))
                except (KeyError, TypeError, ValueError) as exc:
                    raise DomainRejected("unsupported_domain_precondition") from exc
                # Serialize only competing first adoptions of the same legacy
                # conversation. Do not hold a business row lock across provider
                # I/O: direct edits and memory correction use User -> conversation.
                await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"), {
                    "key": encoded(["aidrobe.ask.adopt", str(principal_id), str(requested_conversation_id)]),
                })
                binding = (await session.execute(text("""
                    SELECT c.id,c.styling_revision FROM ask_conversations c
                    WHERE c.id=:conversation AND c.user_id=:user
                """), {"conversation": requested_conversation_id, "user": principal_id})).mappings().one_or_none()
                # Fresh snapshot after the adoption guard. Competing first
                # adoptions must not both dispatch a paid provider request.
                if binding is not None and await session.scalar(text("""
                    SELECT EXISTS (
                        SELECT 1 FROM agent_thread_domains WHERE conversation_id=:conversation
                    )
                """), {"conversation": requested_conversation_id}):
                    raise DomainRejected("unsupported_domain_precondition")
        expected: int | None = None
        conversation = None if binding is None else binding["id"]
        if preconditions:
            if (len(preconditions) != 1 or preconditions[0]["aggregate_type"] != "ask_conversation"
                    or binding is None or preconditions[0]["aggregate_id"] != str(conversation)):
                raise DomainRejected("unsupported_domain_precondition")
            expected = preconditions[0]["expected_revision"]
            if expected != binding["styling_revision"]:
                raise RevisionConflict(str(conversation), binding["styling_revision"])
        materials = current_ask_text_materials()
        if materials and conversation is not None and await session.scalar(text("""
            SELECT EXISTS(SELECT 1 FROM ask_conversations
                WHERE id=:conv AND user_id=:owner AND design_constraints IS NOT NULL)
              OR EXISTS(SELECT 1 FROM ask_styling_revisions
                WHERE conversation_id=:conv AND user_id=:owner)
        """), {"conv": conversation, "owner": principal_id}):
            # Do not let document-derived facts silently mutate an existing
            # Designer brief. The next slice adds transient Designer conditions.
            raise DomainRejected("material_design_scope_unavailable")
        # The execution ID is an opaque support/audit correlation key. Provider
        # adapters attach it to outbound requests without sending user content.
        with provider_correlation(str(execution_id)):
            try:
                result = await answer_question(
                    session, principal_id, question=question, context=None, llm=llm,
                    weather=self.weather() if settings.ENABLE_ASK_TOOLS else None,
                    conversation_id=conversation, request_id=execution_id, expected_revision=expected,
                    materials=materials, durable_commit=True,
                )
            except StylingRevisionConflict as exc:
                raise RevisionConflict(str(exc.conversation_id), exc.revision) from exc
        if needs_binding:
            await session.execute(text("""
                INSERT INTO agent_thread_domains (tenant_id,thread_id,conversation_id) VALUES (:tenant,:thread,:conv)
            """), {"tenant": UUID(ref.tenant_id), "thread": ref.thread_id, "conv": result.conversation_id})
        # The authoritative lookup rechecks ownership and soft-deletion. Unknown
        # provider refs cannot enter the projection as verified wardrobe entities.
        cards = await build_item_ref_snapshots(session, principal_id, result.item_refs, locale=result.effective_locale)
        attributes: dict[str, tuple[str, str]] = {}
        if cards:
            ids = [card.item_id for card in cards]
            rows = await session.execute(select(WardrobeItem.id, WardrobeItem.category, WardrobeItem.color_main).where(
                WardrobeItem.id.in_(ids), WardrobeItem.user_id == principal_id, WardrobeItem.deleted_at.is_(None),
                WardrobeItem.status == "wearable",
                or_(WardrobeItem.fit_status.is_(None), WardrobeItem.fit_status != "no_longer_fits"),
            ).with_for_update(read=True))
            attributes = {str(item_id): (category, color) for item_id, category, color in rows}
            if set(attributes) != set(result.item_refs):
                raise DomainRejected("decision_invalid")
        if {str(card.item_id) for card in cards} != set(result.item_refs):
            raise DomainRejected("decision_invalid")
        await session.flush()
        revision = (await session.execute(text("""
            SELECT styling_revision FROM ask_conversations WHERE id=:conv AND user_id=:user
        """), {"conv": result.conversation_id, "user": principal_id})).scalar_one()
        source = AnswerSource.from_text(result.answer) if settings.DURABLE_CANONICAL_ANSWER_STREAM_ENABLED else None
        return VerifiedDecision(str(result.ask_session_id), [str(card.item_id) for card in cards], [
            {"aggregate_type": "ask_conversation", "aggregate_id": str(result.conversation_id), "revision": revision},
            {"aggregate_type": "ask_session", "aggregate_id": str(result.ask_session_id), "revision": 1},
        ], result.effective_locale, result.tokens_used, uuid4(), DomainCommitStatus.CONFIRMED, attributes, source,
            selected_comparison=result.selected_comparison)


def grounded_text(item_count: int, locale: str) -> str:
    # Version 1 checkpoints may already have published a prefix of this text.
    if locale.startswith("zh"):
        return f"本次搭配建议已保存，关联了 {item_count} 件已核实的衣物。"
    return f"The recommendation has been saved with {item_count} verified wardrobe items."


def decision_narrative(decision: VerifiedDecision) -> str:
    # Only dictionary-backed color and category labels can enter this text.
    # Raw user titles, localized free text, signed URLs and model prose stay out.
    names = []
    for item_id in decision.item_ids:
        if item_id in decision.item_attributes:
            category, color = decision.item_attributes[item_id]
            label = localized_item_name(title=None, color_main=color, category=category, locale=decision.locale,
                                        localized_names=None, name_source=None)
            if label:
                names.append(label)
    if decision.locale.startswith("zh"):
        if names:
            return "已保存这条回答。建议中引用的衣物包括" + "、".join(names) + "。"
        return "已保存这条回答。" if not decision.item_ids else grounded_text(len(decision.item_ids), decision.locale)
    if names:
        return "Answer saved. Referenced wardrobe items include " + ", ".join(names) + "."
    return "Answer saved." if not decision.item_ids else grounded_text(len(decision.item_ids), decision.locale)

