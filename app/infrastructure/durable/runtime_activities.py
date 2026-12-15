"""Run materialization, safe checkpoints and the Aidrobe effect boundary."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from opentelemetry import metrics, trace
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.application.ask.material_scope import MaterialScopeInput, material_scope_input, read_material_scope
from app.application.ask.materials import (
    AskImageMaterial,
    AskMaterial,
    MaterialInputError,
    ask_text_material_scope,
    material_references,
)
from app.application.ask.task_plan import DesignerTaskPlan
from app.application.ask.visual_reference import ReferenceImageObservation
from app.application.cost_guard import assert_within_quota
from app.application.durable.answer_delivery import SPAN_BATCH_COUNT, SPAN_CHARS, AnswerSource, AnswerSpan
from app.application.durable.ask_process import EVIDENCE_ACTIVITY, public_plan_event, public_process_event
from app.application.durable.control import new_id
from app.application.durable.narrative_stream import NarrativeUsage, estimated_tokens, narrative_events, until_stopped
from app.application.durable.plugin import (
    AgentDomainPlugin,
    AidrobePlugin,
    DomainCommitStatus,
    DomainRejected,
    RevisionConflict,
    VerifiedDecision,
    ask_turn_from_input,
    decision_narrative,
    digest,
    encoded,
    grounded_text,
)
from app.application.durable.runtime import TERMINAL, RunRef
from app.application.durable.runtime_stream import coalesced
from app.application.ports.ask_database import ask_tool_read_scope
from app.application.ports.ask_process import observe_ask_process
from app.application.ports.llm import (
    LlmAnswer,
    ProviderResponseRetryable,
    ProviderResponseUnavailable,
    ProviderStreamError,
    StreamingLlm,
)
from app.application.ports.llm_context import (
    AskExecutionPolicy,
    ToolReplayUnsafe,
    ask_execution_policy,
    designer_task_plan_recording,
    provider_correlation,
    provider_request_recording,
)
from app.bootstrap.container import (
    llm_response_retriever,
    llm_service,
    vision_rate_limiter,
    vision_service,
    weather_service,
)
from app.common.exceptions import FriendlyException
from app.config.settings import get_settings
from app.infrastructure.durable.answer_delivery import load_committed_answer
from app.infrastructure.durable.ledger import LedgerIntegrityError, PendingEvent, append_batch, set_tenant
from app.infrastructure.durable.provider_request_ledger import DurableProviderRequestRecorder
from app.infrastructure.durable.region import require_home
from app.infrastructure.durable.runtime_effects import (
    load_ask_execution_policy,
    pin_ask_execution_policy,
    reserve_ask_execution,
)
from app.infrastructure.durable.runtime_nodes import AskNode, read_ask_node, transition_ask_node
from app.infrastructure.persistence.models.async_job import AsyncJob
from app.infrastructure.vision.qwen_vision import QwenVision, ReferenceVisionResponseError

tracer = trace.get_tracer("aidrobe.durable.runtime", "2.1")
meter = metrics.get_meter("aidrobe.durable.runtime", "2.1")
decision_tokens = meter.create_counter("durable.runtime.ask.recorded_tokens", unit="{token}")
terminal_runs = meter.create_counter("durable.runtime.terminal_runs", unit="{run}")

VERSION = "durable.ask/1"
CHECKPOINT_VERSION = "durable.ask/2"
CANONICAL_CHECKPOINT_VERSION = "durable.ask/3"
RESPONSE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["decision"],
    "properties": {"decision": {"enum": ["retry_current", "keep_current"]}},
}
KNOWN_ERRORS = {
    "capability_unavailable", "user_text_required", "unsupported_modality", "unsupported_domain_precondition",
    "domain_rejected", "decision_invalid", "effect_unknown", "quota_exhausted", "material_design_scope_unavailable",
    "principal_inactive", "execution_failed", "material_vision_unavailable", "material_vision_unusable",
    "material_scope_conflict", "material_scope_unavailable", "invalid_material_scope", "design_setup_rejected",
    "design_date_expired",
    "unsupported_checkpoint", "checkpoint_corrupt", "checkpoint_missing", "idempotency_conflict",
    "node_transition_conflict", "tool_permission_denied", "tool_input_invalid",
    "narrative_provider_error", "narrative_mismatch",
}


def _params(ref: RunRef) -> dict[str, Any]:
    return {"tenant": UUID(ref.tenant_id), "thread": ref.thread_id, "run": ref.run_id,
            "epoch": ref.epoch, "workflow": ref.workflow_id}


class RunRetired(Exception):
    pass


async def _run(session: AsyncSession, ref: RunRef, *, lock: bool = False) -> RowMapping:
    if lock:
        # All event writers serialize at the Thread cursor before taking the Run
        # lock. A domain Activity calls this only at its final commit boundary.
        await session.execute(text("""
            SELECT thread_id FROM agent_threads WHERE tenant_id=:tenant AND thread_id=:thread FOR UPDATE
        """), _params(ref))
    row = (await session.execute(text("""
        SELECT r.*,t.product_code,t.owner_id,t.lease_epoch,t.home_region,t.status AS thread_status,
               u.deactivated_at,u.purged_at,u.memory_context_reset_at
        FROM agent_runs r JOIN agent_threads t ON (r.tenant_id,r.thread_id)=(t.tenant_id,t.thread_id)
        JOIN users u ON r.principal_id=u.id AND t.owner_id=u.id
        WHERE r.tenant_id=:tenant AND r.thread_id=:thread AND r.run_id=:run AND r.workflow_id=:workflow
    """ + (" FOR NO KEY UPDATE OF r" if lock else "")), _params(ref))).mappings().one_or_none()
    if row is None or row["thread_status"] != "active" or row["lease_epoch"] != ref.epoch:
        raise RunRetired
    require_home(row["home_region"])
    return row


def _stage(run: str, stage: str) -> dict[str, Any]:
    # Each durable stage gets its own activity identity. Reusing one messageId
    # would replace the previous stage in runtime_projection, leaving native
    # clients with only the latest status instead of a recoverable process trail.
    return {"type": "ACTIVITY_SNAPSHOT", "messageId": f"{run}/activity/{stage}",
            "activityType": "agent.progress", "content": {"stage": stage}}


async def _emit(
    session: AsyncSession, ref: RunRef, events: list[dict[str, Any]], *, commit_id: UUID | None = None,
) -> list[int]:
    return await append_batch(session, UUID(ref.tenant_id), ref.thread_id, [
        PendingEvent(ref.run_id, event, commit_id) for event in events
    ], expected_epoch=ref.epoch)


async def _checkpoint(
    session: AsyncSession, ref: RunRef, node: UUID, seq: int, state: dict[str, Any],
    *, schema_version: str = CHECKPOINT_VERSION,
) -> None:
    ck = uuid4()
    params = {**_params(ref), "ck": ck, "node": node, "seq": seq, "version": schema_version,
              "hash": digest(state), "state": encoded(state), "uri": f"checkpoint/{ck}"}
    await session.execute(text("""
        INSERT INTO agent_checkpoints(tenant_id,checkpoint_id,run_id,node_execution_id,through_seq_id,
           state_ref,schema_version,code_version,state_sha256,state)
        VALUES (:tenant,:ck,:run,:node,:seq,:uri,:version,'2.1',:hash,CAST(:state AS jsonb))
    """), params)
    await session.execute(text("""
        UPDATE agent_run_nodes SET checkpoint_id=:ck WHERE tenant_id=:tenant AND node_execution_id=:node
    """), params)


def verify_checkpoint(row: RowMapping) -> dict[str, Any]:
    if row["schema_version"] not in {VERSION, CHECKPOINT_VERSION, CANONICAL_CHECKPOINT_VERSION}:
        raise DomainRejected("unsupported_checkpoint")
    state: dict[str, Any] = row["state"]
    if digest(state) != bytes(row["state_sha256"]):
        raise DomainRejected("checkpoint_corrupt")
    return state


async def _load_checkpoint(session: AsyncSession, ref: RunRef, run_id: str) -> dict[str, Any]:
    result = (await session.execute(text("""
        SELECT c.state,c.state_sha256,c.schema_version FROM agent_checkpoints c
        JOIN agent_runs r ON r.tenant_id=c.tenant_id AND r.run_id=c.run_id
        JOIN agent_run_nodes n ON (n.tenant_id,n.run_id,n.node_execution_id)=(c.tenant_id,c.run_id,c.node_execution_id)
        WHERE c.tenant_id=:tenant AND r.thread_id=:thread AND r.run_id=:source
        AND n.node_key='ask'
        ORDER BY c.through_seq_id DESC LIMIT 1
    """), {**_params(ref), "source": run_id})).mappings().one_or_none()
    if result is None:
        raise DomainRejected("checkpoint_missing")
    state = verify_checkpoint(result)
    if result["schema_version"] == CANONICAL_CHECKPOINT_VERSION:
        try:
            AnswerSource.parse(state["answer_source"])
            UUID(state["answer_id"])
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise DomainRejected("checkpoint_corrupt") from exc
        if state.get("next") != "narrate" or "narrative" in state:
            raise DomainRejected("checkpoint_corrupt")
    elif "answer_source" in state:
        raise DomainRejected("checkpoint_corrupt")
    if state.get("next") == "narrate":
        try:
            commit = UUID(state["domain_commit_id"])
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise DomainRejected("checkpoint_corrupt") from exc
        authority = await session.scalar(text("""
            SELECT status FROM agent_domain_commits
            WHERE tenant_id=:tenant AND thread_id=:thread AND run_id=:source AND domain_commit_id=:commit
        """), {**_params(ref), "source": run_id, "commit": commit})
        # Version 1 stored the commit reference only. Recover its status from
        # the original transaction's receipt before continuing a saved narrative.
        if authority != DomainCommitStatus.CONFIRMED or (
            result["schema_version"] != VERSION and state.get("domain_commit_status") != authority
        ):
            raise DomainRejected("checkpoint_corrupt")
        return {**state, "domain_commit_status": authority}
    return state


@asynccontextmanager
async def _heartbeats() -> AsyncIterator[None]:
    async def pulse() -> None:
        while True:
            activity.heartbeat()
            await asyncio.sleep(8)

    task = asyncio.create_task(pulse())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class RuntimeActivities:
    def __init__(
        self, factory: async_sessionmaker[AsyncSession], plugin: AgentDomainPlugin | None = None,
        *, narrative_llm: Callable[[], object] | None = None,
        decision_factory: async_sessionmaker[AsyncSession] | None = None,
        evidence_factory: async_sessionmaker[AsyncSession] | None = None,
        decision_concurrency: int | None = None,
    ) -> None:
        self.factory = factory
        self.decision_factory = decision_factory or factory
        self.evidence_factory = evidence_factory or factory
        self.decision_slots = asyncio.Semaphore(decision_concurrency) if decision_concurrency is not None else None
        self.plugin = plugin or AidrobePlugin(llm_service, weather_service)
        self.narrative_llm = narrative_llm
        if narrative_llm is None and isinstance(self.plugin, AidrobePlugin):
            self.narrative_llm = self.plugin.llm
        settings = get_settings()
        self.narrative_slots = asyncio.Semaphore(settings.DURABLE_NARRATIVE_MAX_STREAMS)
        self.narrative_window_ms = settings.DURABLE_NARRATIVE_WINDOW_MS

    @asynccontextmanager
    async def transaction(
        self, ref: RunRef, *, factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> AsyncIterator[AsyncSession]:
        async with (factory or self.factory).begin() as session:
            await set_tenant(session, UUID(ref.tenant_id))
            yield session

    async def _publish_ask_observation(self, ref: RunRef, kind: str, content: dict[str, Any]) -> None:
        if content.get("stage") == "selected_comparison":
            raise ValueError("selected comparison requires the committed decision")
        event = public_process_event(ref.run_id, kind, content)
        # Same thread -> run lock order as the terminal commit. The decision
        # transaction owns the effect row; this short transaction must not
        # take that lock or read uncommitted business mutations.
        async with self.transaction(ref, factory=self.evidence_factory) as session:
            run = await _run(session, ref, lock=True)
            if run["status"] != "running" or run["deactivated_at"] or run["purged_at"]:
                return
            previous = await session.scalar(text("""
                SELECT payload FROM agent_event_log
                WHERE tenant_id=:tenant AND thread_id=:thread AND run_id=:run
                AND event_type='ACTIVITY_SNAPSHOT' AND payload->>'messageId'=:message
                ORDER BY seq_id DESC LIMIT 1
            """), {**_params(ref), "message": event["messageId"]})
            if previous != event:
                await _emit(session, ref, [event])

    @activity.defn(name="durable.prepare.v1")
    async def prepare(self, ref: RunRef) -> str:
        try:
            return await self._prepare(ref)
        except RunRetired:
            return "retired"
        except DomainRejected as exc:
            return exc.code

    async def _prepare(self, ref: RunRef) -> str:
        async with self.transaction(ref) as session:
            run = await _run(session, ref, lock=True)
            if run["status"] in TERMINAL:
                return str(run["status"])
            if run["status"] == "cancel_requested":
                return "cancelled"
            if run["deactivated_at"] or run["purged_at"]:
                return "principal_inactive"
            if run["product_code"] != self.plugin.product_code:
                return "capability_unavailable"
            if run["resumed_from_run_id"]:
                resume = run["run_input"].get("resume", [])
                if any(entry["status"] == "cancelled" for entry in resume):
                    return "cancelled"
                if any(entry.get("payload", {}).get("decision") == "keep_current" for entry in resume):
                    return "receipt"
            elif run["run_input"]["messages"] and run["run_input"]["messages"][-1]["role"] == "tool":
                consumed = await session.scalar(text("""
                    SELECT 1 FROM agent_frontend_calls
                    WHERE tenant_id=:tenant AND thread_id=:thread AND consumed_by=:run LIMIT 1
                """), _params(ref))
                if consumed:
                    return "receipt"
            if run["status"] == "running":
                return "ready"
            node = UUID(new_id())
            await session.execute(text("""
                INSERT INTO agent_run_nodes(tenant_id,run_id,node_execution_id,node_key,node_version,status)
                VALUES (:tenant,:run,:node,'ask',:version,'scheduled')
            """), {**_params(ref), "node": node, "version": VERSION})
            await session.execute(text("""
                UPDATE agent_runs SET status='running',updated_at=now(),workflow_run_ref=:history
                WHERE tenant_id=:tenant AND run_id=:run
            """), {**_params(ref), "history": activity.info().workflow_run_id})
            seq = await _emit(session, ref, [
                _stage(ref.run_id, "preparing"),
                {"type": "SUBAGENT_STARTED", "subagentRunId": str(node), "name": "aidrobe.ask"},
            ])
            await _checkpoint(session, ref, node, seq[-1], {"next": "ask", "epoch": ref.epoch})
            question, conditions, materials, scope = await self._inputs(session, run, ref)
            await reserve_ask_execution(session, run, question=question, key=ref.workflow_id,
                                        args_hash=self._args_digest(run, question, conditions, materials, scope))
            return "ready"

    @staticmethod
    def _args_digest(
        run: RowMapping, question: str, conditions: list[dict[str, Any]],
        materials: tuple[AskMaterial, ...], scope: MaterialScopeInput | None = None,
    ) -> bytes:
        args: list[Any] = [str(run["principal_id"]), question, conditions]
        # Preserve existing text-only reservation hashes across rollout.
        if materials:
            args.append(material_references(materials))
        if scope is not None and scope.command is not None:
            args.append({"material_scope": scope.command.payload(), "input_run_id": scope.input_run_id})
        return digest(args)

    async def _inputs(
        self, session: AsyncSession, run: RowMapping, ref: RunRef,
    ) -> tuple[str, list[dict[str, Any]], tuple[AskMaterial, ...], MaterialScopeInput]:
        if not run["resumed_from_run_id"]:
            payload = run["run_input"]
            question, materials = ask_turn_from_input(payload)
            if materials and (
                run["material_revoked_at"] is not None or (
                    run["memory_context_reset_at"] is not None
                    and run["created_at"] <= run["memory_context_reset_at"]
                )
            ):
                raise DomainRejected("material_scope_unavailable")
            try:
                command = read_material_scope(payload, materials)
            except MaterialInputError as exc:
                raise DomainRejected("invalid_material_scope") from exc
            return question, run["domain_preconditions"], materials, MaterialScopeInput(
                command, ref.run_id, run["created_at"],
            )
        checkpoint = await _load_checkpoint(session, ref, run["resumed_from_run_id"])
        if checkpoint.get("next") != "resolve_revision":
            raise DomainRejected("unsupported_checkpoint")
        source = (await session.execute(text("""
            SELECT run_input,created_at,material_revoked_at FROM agent_runs
            WHERE tenant_id=:tenant AND thread_id=:thread AND run_id=:source AND principal_id=:principal
        """), {**_params(ref), "source": checkpoint["question_run_id"], "principal": run["principal_id"]})).one()
        # Retry against the revision shown at interruption. If it changed again,
        # interrupt again, never override a newer edit.
        question, materials = ask_turn_from_input(source.run_input)
        if materials and (
            source.material_revoked_at is not None or (
                run["memory_context_reset_at"] is not None and source.created_at <= run["memory_context_reset_at"]
            )
        ):
            raise DomainRejected("material_scope_unavailable")
        try:
            command = read_material_scope(source.run_input, materials)
        except MaterialInputError as exc:
            raise DomainRejected("invalid_material_scope") from exc
        return question, [{
            "aggregate_type": "ask_conversation", "aggregate_id": checkpoint["conversation_id"],
            "expected_revision": checkpoint["revision"],
        }], materials, MaterialScopeInput(command, checkpoint["question_run_id"], source.created_at)

    @activity.defn(name="durable.decide.v1")
    async def decide(self, ref: RunRef) -> str:
        async with _heartbeats():
            try:
                if self.decision_slots is None:
                    return await self._decide(ref)
                # Queue before checking out a connection or reserving a paid
                # effect. Heartbeats continue while waiting for capacity.
                async with self.decision_slots:
                    return await self._decide(ref)
            except RunRetired:
                return "retired"
            except DomainRejected as exc:
                return exc.code
            except FriendlyException as exc:
                # The Ask cost guard runs before any provider call. Preserve this
                # deterministic no-effect rejection instead of sending it to
                # operator reconciliation as an ambiguous external effect.
                if exc.status_code == 429 and exc.message == "daily llm_ask quota exhausted":
                    return "quota_exhausted"
                if exc.status_code == 422 and exc.message == "Reference image has no usable fashion details":
                    return "material_vision_unusable"
                if exc.status_code == 422 and exc.message == "Design scope could not be confirmed":
                    return "design_setup_rejected"
                if exc.status_code == 422 and exc.message == "The requested design date has passed":
                    return "design_date_expired"
                # Other legacy use-case failures can happen after a billable
                # call; their HTTP status alone cannot prove that no effect occurred.
                return "effect_unknown"

    async def _retrieve_provider_response(
        self, execution_id: UUID, request: RowMapping, recorder: DurableProviderRequestRecorder,
    ) -> LlmAnswer | None:
        request_attempt_id = request["request_attempt_id"]
        response_id = request["response_id"]
        response_model = request["response_model"]
        if not request["stored"] or not isinstance(response_id, str) or not response_id:
            await recorder.mark_unavailable(request_attempt_id, error_type="response_not_stored")
            return None
        if not isinstance(response_model, str) or not response_model:
            await recorder.mark_unavailable(request_attempt_id, error_type="response_model_missing")
            return None
        retriever = llm_response_retriever(str(request["provider"]))
        if retriever is None:
            await recorder.mark_unavailable(request_attempt_id, error_type="provider_retrieval_unsupported")
            return None
        with provider_correlation(str(execution_id)):
            try:
                answer = await retriever.retrieve_response(
                    response_id, expected_model=response_model,
                )
                await recorder.mark_retrieved(request_attempt_id)
                return answer
            except ProviderResponseRetryable:
                # GET is read-only; Temporal may retry this exact retrieval safely.
                raise
            except ProviderResponseUnavailable as exc:
                await recorder.mark_unavailable(request_attempt_id, error_type=type(exc).__name__)
                return None

    async def _observe_material_image(
        self, recorder: DurableProviderRequestRecorder, ref: RunRef, image: AskImageMaterial,
        *, recovery_only: bool,
    ) -> tuple[ReferenceImageObservation, int]:
        # Checkpointed visual facts are replayable without sending the image
        # to the provider again. No read transaction is open during network I/O.
        prior = await recorder.load_material_vision(image.sha256)
        if prior is not None:
            return prior
        if recovery_only:
            raise ToolReplayUnsafe("recovering a text response requires the original image observation")
        settings = get_settings()
        if settings.VISION_PROVIDER != "qwen" or not settings.QWEN_API_KEY:
            raise DomainRejected("material_vision_unavailable")
        provider = vision_service()
        if not isinstance(provider, QwenVision):
            raise DomainRejected("material_vision_unavailable")
        try:
            vision_rate_limiter().check(UUID(ref.tenant_id))
        except FriendlyException as exc:
            raise DomainRejected("material_vision_unavailable") from exc
        attempt = uuid4()
        await recorder.start_material_vision(attempt, image.sha256, settings.QWEN_VISION_MODEL)
        try:
            async with asyncio.timeout(min(30, settings.VISION_TIMEOUT_SECONDS + 2)):
                observation, tokens_used = await provider.analyze_ask_reference(image.jpeg)
        except Exception as exc:
            await recorder.failed(
                attempt, error_type=type(exc).__name__,
                tokens_used=exc.tokens_used if isinstance(exc, ReferenceVisionResponseError) else None,
            )
            raise DomainRejected("material_vision_unavailable") from exc
        await recorder.complete_material_vision(attempt, observation, tokens_used)
        return observation, tokens_used

    async def _decide(self, ref: RunRef) -> str:
        recovery_request: RowMapping | None = None
        recovered_answer: LlmAnswer | None = None
        execution: UUID
        execution_policy: AskExecutionPolicy | None = None
        recovery_only = False
        async with self.transaction(ref, factory=self.decision_factory) as session:
            run = await _run(session, ref)
            if run["status"] in TERMINAL or run["status"] == "cancel_requested":
                return "cancelled"
            if run["deactivated_at"] or run["purged_at"]:
                return "principal_inactive"
            question, preconditions, materials, scope = await self._inputs(session, run, ref)
            args_hash = self._args_digest(run, question, preconditions, materials, scope)
            # An existing v1 prepare checkpoint may predate persisted reservations.
            existing = await reserve_ask_execution(session, run, question=question,
                                                   key=ref.workflow_id, args_hash=args_hash)
            execution = existing["tool_execution_id"]
            params = {**_params(ref), "exec": execution}
            if existing["status"] == "completed":
                return "committed"
            if existing["status"] != "reserved":
                recovery_only = True
                if existing["status"] != "in_flight":
                    return "effect_unknown"
                current = await _run(session, ref, lock=True)
                if current["status"] != "running":
                    return "cancelled"
                if current["deactivated_at"] or current["purged_at"]:
                    return "principal_inactive"
                tool_rounds = (await session.execute(text("""
                    SELECT count(*) AS total,
                           count(*) FILTER (
                               WHERE status IN ('response_received','retrieved')
                                 AND assistant_message IS NOT NULL AND round_number IS NOT NULL
                                 AND round_status IN (
                                     'tool_calls_pending','tools_completed','final','budget_exhausted'
                                 )
                           ) AS checkpointed
                    FROM agent_provider_requests
                    WHERE tenant_id=:tenant AND tool_execution_id=:exec AND operation='tool_round'
                """), params)).mappings().one()
                if tool_rounds["total"] > 0:
                    if tool_rounds["checkpointed"] != tool_rounds["total"]:
                        return "effect_unknown"
                    execution_policy = await load_ask_execution_policy(
                        session, run["tenant_id"], execution,
                    )
                    if execution_policy is None:
                        return "effect_unknown"
                else:
                    # A plain Ask can recover only the exact stored provider response.
                    recovery_request = (await session.execute(text("""
                        SELECT p.request_attempt_id,p.provider,p.model,p.response_model,p.response_id,p.stored
                        FROM agent_provider_requests p
                        WHERE p.tenant_id=:tenant AND p.tool_execution_id=:exec
                          AND p.operation='ask' AND p.status IN ('response_received','retrieved')
                        ORDER BY p.response_received_at DESC LIMIT 1
                    """), params)).mappings().one_or_none()
                    if recovery_request is None:
                        return "effect_unknown"
            else:
                current = await _run(session, ref, lock=True)
                if current["status"] != "running":
                    return "cancelled"
                if current["deactivated_at"] or current["purged_at"]:
                    return "principal_inactive"
                execution_policy = await pin_ask_execution_policy(
                    session, run["tenant_id"], execution, question, preconditions, get_settings(),
                )
                node = await read_ask_node(session, ref)
                if node is None:
                    raise DomainRejected("node_transition_conflict")
                attempt = activity.info().attempt
                if node.status == "scheduled" and attempt > 1:
                    # Temporal retried before any dispatch intent committed. Only
                    # a still-reserved effect can enter this safe retry path.
                    node = await transition_ask_node(session, ref, node, "retry_wait")
                await transition_ask_node(session, ref, node, "running", attempt=attempt)
                await session.execute(text("""
                    UPDATE agent_tool_executions SET status='in_flight',attempt=attempt+1,started_at=now()
                    WHERE tenant_id=:tenant AND tool_execution_id=:exec
                """), params)
                await _emit(session, ref, [_stage(ref.run_id, "consulting_wardrobe")])
        recorder = DurableProviderRequestRecorder(self.evidence_factory, ref, execution)
        if recovery_request is not None:
            recovered_answer = await self._retrieve_provider_response(execution, recovery_request, recorder)
            if recovered_answer is None:
                return "effect_unknown"
        # Lock the effect row during domain execution. A duplicate delivery
        # waits for the original commit before it decides whether the result is unknown.
        async with self.transaction(ref, factory=self.decision_factory) as session:
            effect_status = await session.scalar(text("""
                SELECT status FROM agent_tool_executions WHERE tenant_id=:tenant AND tool_execution_id=:exec FOR UPDATE
            """), params)
            if effect_status == "completed":
                return "committed"
            if effect_status != "in_flight":
                return "effect_unknown"
            current = await _run(session, ref)
            if current["status"] != "running":
                return "cancelled"
            if current["deactivated_at"] or current["purged_at"]:
                return "principal_inactive"
            claim = await read_ask_node(session, ref)
            if claim is None or claim.status != "running":
                return "effect_unknown"
            recorder = DurableProviderRequestRecorder(self.evidence_factory, ref, execution)
            with (
                tracer.start_as_current_span(
                    "durable.activity.aidrobe.ask", record_exception=False, set_status_on_exception=False,
                    attributes={
                        "durable.workflow_id": ref.workflow_id,
                        "durable.tool_execution_id": str(execution),
                        "durable.product": self.plugin.product_code,
                        **({
                            "llm.provider": execution_policy.provider,
                            "llm.model": execution_policy.model,
                            "llm.route_mode": execution_policy.route_mode,
                            "llm.route_reason": execution_policy.route_reason,
                            "llm.complexity_score": execution_policy.complexity_score,
                            "llm.max_rounds": execution_policy.max_rounds,
                            "llm.max_total_tokens": execution_policy.max_total_tokens,
                            "llm.timeout_seconds": execution_policy.timeout_seconds,
                        } if execution_policy is not None else {}),
                    },
                ),
                provider_correlation(str(execution)),
                provider_request_recording(recorder),
                designer_task_plan_recording(recorder),
                observe_ask_process(lambda kind, content: self._publish_ask_observation(ref, kind, content)),
                ask_tool_read_scope(self.evidence_factory),
                ask_execution_policy(execution_policy),
                material_scope_input(scope),
                ask_text_material_scope(
                    materials,
                    lambda image: self._observe_material_image(recorder, ref, image, recovery_only=recovery_only),
                ),
            ):
                try:
                    async with session.begin_nested():
                        if recovered_answer is not None:
                            recovered_decider = getattr(self.plugin, "decide_from_recovered_response", None)
                            if not callable(recovered_decider):
                                return "effect_unknown"
                            decision = await recovered_decider(
                                session, ref, run["principal_id"], question, preconditions, execution, recovered_answer,
                            )
                        else:
                            with provider_request_recording(recorder):
                                decision = await self.plugin.decide(
                                    session, ref, run["principal_id"], question, preconditions, execution,
                                )
                except RevisionConflict as conflict:
                    # A recovered answer cannot be rebound to a newer conversation revision.
                    if recovered_answer is not None:
                        return "effect_unknown"
                    # Roll back any tentative domain work and publish the
                    # interruption under the same effect lock and node claim.
                    return await self._interrupt(session, ref, claim, conflict)
                except ToolReplayUnsafe:
                    # A future side-effecting tool must supply an idempotent receipt
                    # before it can be replayed. Settle this Run as unknown/manual review.
                    return "effect_unknown"
            # Only a pinned, validated plan may become a public scope summary.
            # Its projection is committed atomically with the decision, never
            # sourced from raw model reasoning or a speculative plan.
            pinned_plan = await recorder.load_designer_task_plan_in_session(session)
            plan = DesignerTaskPlan.model_validate(pinned_plan) if pinned_plan is not None else None
            # Fencing checks immediately before commit. A cooperative cancel
            # or deactivation rolls back domain rows in this same transaction.
            current = await _run(session, ref, lock=True)
            if current["status"] != "running" or current["purged_at"] or current["deactivated_at"]:
                raise DomainRejected("effect_unknown")
            await session.execute(text("""
                UPDATE agent_provider_requests SET status='consumed'
                WHERE tenant_id=:tenant AND tool_execution_id=:exec
                  AND status IN ('response_received','retrieved')
            """), params)
            await self._commit_decision(session, ref, claim, execution, decision, plan=plan)
        decision_tokens.add(decision.tokens_used, {"source": "legacy_provider_or_estimate"})
        return "committed"

    async def _commit_decision(
        self, session: AsyncSession, ref: RunRef, claim: AskNode, execution: UUID, decision: VerifiedDecision,
        *, plan: DesignerTaskPlan | None = None,
    ) -> None:
        # This adapter owns the same database transaction as the ledger.
        # Independent domain stores publish receipts through the domain inbox.
        if decision.domain_commit_status != DomainCommitStatus.CONFIRMED:
            raise DomainRejected("decision_invalid")
        commit_id = decision.domain_commit_id
        projection_state = {
            "aidrobe": {"answer_id": decision.answer_id, "item_ids": decision.item_ids},
            "com.example.durable": {
                "projection_version": 1,
                "domain_commit": {
                    "id": str(commit_id),
                    "status": "confirmed",
                    "domain_revisions": decision.revisions,
                },
            },
        }
        params = {**_params(ref), "commit": commit_id, "revision_list": encoded(decision.revisions)}
        await session.execute(text("""
            INSERT INTO agent_domain_commits(tenant_id,domain_commit_id,thread_id,run_id,
                product_code,status,domain_revisions)
            VALUES (:tenant,:commit,:thread,:run,'aidrobe','confirmed',CAST(:revision_list AS jsonb))
        """), params)
        node = (await transition_ask_node(session, ref, claim, "completed", output_ref=decision.answer_id)).id
        if plan is not None:
            await _emit(session, ref, [public_plan_event(ref.run_id, plan)])
        events: list[dict[str, Any]] = [
            {"type": "STATE_SNAPSHOT", "snapshot": projection_state, "subagentRunId": str(node)},
        ]
        if decision.selected_comparison is not None:
            if not decision.item_ids or decision.selected_comparison.get("stage") != "selected_comparison":
                raise DomainRejected("decision_invalid")
            # Co-publish the selected comparison with its exact committed
            # state snapshot. Never publish it from a tentative live tool.
            events.append(public_process_event(ref.run_id, EVIDENCE_ACTIVITY, decision.selected_comparison))
        seq = await _emit(session, ref, events, commit_id=commit_id)
        await session.execute(text("""
            INSERT INTO agent_event_domain_refs(tenant_id,thread_id,seq_id,domain_commit_id,product_code,
                aggregate_type,aggregate_id,revision)
            VALUES (:tenant,:thread,:seq,:commit,'aidrobe',:aggregate_type,:aggregate_id,:revision)
        """), [{**params, "seq": seq[0], **revision} for revision in decision.revisions])
        await session.execute(text("""
            UPDATE agent_tool_executions SET status='completed',completed_at=now(),result_ref=:answer,
                result_sha256=:checksum,reconciliation_status='confirmed'
            WHERE tenant_id=:tenant AND tool_execution_id=:exec
        """), {
            **params,
            "exec": execution,
            "answer": decision.answer_id,
            "checksum": digest(projection_state["aidrobe"]),
        })
        state: dict[str, Any] = {
            "next": "narrate", "answer_id": decision.answer_id, "item_ids": decision.item_ids,
            "domain_commit_id": str(commit_id), "locale": decision.locale, "total_tokens": decision.tokens_used,
            "domain_commit_status": decision.domain_commit_status,
        }
        if decision.answer_source is None:
            state["narrative"] = decision_narrative(decision)
            version = CHECKPOINT_VERSION
        else:
            # A digest of the exact, already committed user-visible answer is
            # sufficient to resume. Do not duplicate its plaintext here.
            state["answer_source"] = decision.answer_source.as_dict()
            version = CANONICAL_CHECKPOINT_VERSION
        await _checkpoint(session, ref, node, seq[0], state, schema_version=version)

    async def _interrupt(
        self, session: AsyncSession, ref: RunRef, claim: AskNode, conflict: RevisionConflict,
    ) -> str:
        run = await _run(session, ref, lock=True)
        if run["status"] != "running":
            return str(run["status"])
        if run["deactivated_at"] or run["purged_at"]:
            return "principal_inactive"
        node = (await transition_ask_node(session, ref, claim, "waiting_external")).id
        interrupt = new_id()
        expiry = datetime.now(UTC) + timedelta(days=1)
        source = ref.run_id
        if run["resumed_from_run_id"]:
            previous = await _load_checkpoint(session, ref, run["resumed_from_run_id"])
            source = previous["question_run_id"]
        context = {"next": "resolve_revision", "question_run_id": source,
                   "conversation_id": conflict.conversation_id, "revision": conflict.revision}
        params = {**_params(ref), "id": interrupt, "user": run["principal_id"], "expiry": expiry,
                  "context": encoded(context), "schema": encoded(RESPONSE_SCHEMA)}
        await session.execute(text("""
            INSERT INTO agent_interrupts(tenant_id,interrupt_id,thread_id,run_id,user_id,reason,response_schema,
                context,expires_at) VALUES (:tenant,:id,:thread,:run,:user,'revision_conflict',
                CAST(:schema AS jsonb),CAST(:context AS jsonb),:expiry)
        """), params)
        events = [
            _stage(ref.run_id, "awaiting_revision"),
            {"type": "SUBAGENT_FINISHED", "subagentRunId": str(node),
             "outcome": {"type": "suspended", "interruptIds": [interrupt]}},
            {
                "type": "RUN_FINISHED",
                "threadId": ref.thread_id,
                "runId": ref.run_id,
                "outcome": {
                    "type": "interrupt",
                    "interrupts": [{
                        "id": interrupt,
                        "reason": "revision_conflict",
                        "message": "搭配版本已更新。保留当前版本，或基于当前版本重试？",
                        "responseSchema": RESPONSE_SCHEMA,
                        "expiresAt": expiry.isoformat(),
                        "subagentRunId": str(node),
                    }],
                },
            },
        ]
        seq = await _emit(session, ref, events)
        await session.execute(text("""
            UPDATE agent_tool_executions SET status='failed',last_error='revision_conflict',
                reconciliation_status='no_effect' WHERE tenant_id=:tenant AND run_id=:run
                AND tool_name='aidrobe.ask' AND tool_call_id='ask'
        """), params)
        await _checkpoint(session, ref, node, seq[-1], context)
        await self._terminal(session, ref, "interrupted", "revision_conflict", seq[-1])
        return "interrupted"

    @activity.defn(name="durable.narrate.v1")
    async def narrate(self, ref: RunRef) -> str:
        try:
            return await self._publish_narrative(ref)
        except RunRetired:
            return "retired"
        except DomainRejected as exc:
            return exc.code
        except ProviderStreamError:
            return "narrative_provider_error"
        except LedgerIntegrityError:
            return "checkpoint_corrupt"

    def _stream_provider(self) -> StreamingLlm | None:
        if self.narrative_llm is None:
            return None
        try:
            candidate = self.narrative_llm()
        except ValueError:
            # A replacement worker may lack the original worker's provider
            # configuration. The durable decision is sufficient to finish.
            return None
        return candidate if isinstance(candidate, StreamingLlm) and candidate.stream_available else None

    async def _publish_narrative(self, ref: RunRef) -> str:
        answer_ref: tuple[AnswerSource, str, UUID] | None = None
        execution_id: UUID | None = None
        async with self.transaction(ref) as session:
            run = await _run(session, ref, lock=True)
            if run["status"] != "running":
                return "cancelled"
            if run["deactivated_at"] or run["purged_at"]:
                return "principal_inactive"
            state = await _load_checkpoint(session, ref, ref.run_id)
            if state.get("next") != "narrate":
                raise DomainRejected("unsupported_checkpoint")
            execution_id = await session.scalar(text("""
                SELECT tool_execution_id FROM agent_tool_executions
                WHERE tenant_id=:tenant AND run_id=:run AND tool_name='aidrobe.ask' AND tool_call_id='ask'
            """), _params(ref))
            if "answer_source" in state:
                source_ref = AnswerSource.parse(state["answer_source"])
                commit = UUID(state["domain_commit_id"])
                answer_id = state["answer_id"]
                narrative = await load_committed_answer(
                    session, UUID(ref.tenant_id), ref.thread_id, ref.run_id, commit, answer_id, source_ref,
                )
                checksum = bytes.fromhex(source_ref.sha256)
                answer_ref = (source_ref, answer_id, commit)
            else:
                narrative = state.get("narrative", grounded_text(len(state["item_ids"]), state["locale"]))
                checksum = digest(narrative)
            params = {**_params(ref), "id": new_id(), "checksum": checksum}
            created = await session.scalar(text("""
                INSERT INTO agent_narratives(tenant_id,run_id,message_id,text_sha256)
                VALUES (:tenant,:run,:id,:checksum) ON CONFLICT DO NOTHING RETURNING message_id
            """), params)
            row = (await session.execute(text("""
                SELECT message_id,applied_chars,finished,text_sha256 FROM agent_narratives
                WHERE tenant_id=:tenant AND run_id=:run
            """), params)).mappings().one()
            if bytes(row["text_sha256"]) != checksum:
                raise DomainRejected("checkpoint_corrupt")
            message: str = row["message_id"]
            offset: int = row["applied_chars"]
            if not 0 <= offset <= len(narrative) or (row["finished"] and offset != len(narrative)):
                raise DomainRejected("checkpoint_corrupt")
            if row["finished"]:
                return "committed"
            if created:
                await _emit(session, ref, [
                    _stage(ref.run_id, "generating_narrative"),
                    {"type": "TEXT_MESSAGE_START", "messageId": message, "role": "assistant"},
                ])
            # Only the insertion winner reserves quota and may dispatch a paid
            # stream. A retry finishes locally even if the HTTP outcome is unknown.
            # The canonical path needs no additional model echo request.
            provider = self._stream_provider() if created and answer_ref is None else None
            if provider is not None:
                estimate = estimated_tokens(narrative)
                try:
                    await assert_within_quota(session, run["principal_id"], "llm_ask", cost_tokens=estimate)
                except FriendlyException as exc:
                    if exc.status_code != 429:
                        raise
                    provider = None
                else:
                    session.add(AsyncJob(
                        job_type="llm_ask", idempotency_key=f"durable.narrate:{message}", user_id=run["principal_id"],
                        target_id=UUID(state["answer_id"]), status="running", attempts=1, max_attempts=1,
                        cost_tokens=estimate, payload={"metering": "admission_estimate"},
                    ))
        stop = asyncio.Event()
        usage = NarrativeUsage()
        if answer_ref is not None:
            # Commit up to eight reference-only spans atomically. A worker crash
            # resumes from the persisted offset; it never repeats the Ask decision.
            while True:
                outcome, finished = await self._append_canonical_span_batch(
                    ref, narrative, message, answer_ref,
                )
                if outcome is not None:
                    return outcome
                if finished:
                    break
            outcome = await self._append_narrative(
                ref, narrative, {"type": "TEXT_MESSAGE_END", "messageId": message},
                len(narrative), stop, None, usage, answer_ref=answer_ref,
            )
            return outcome or "committed"

        source = narrative_events(message, narrative, offset, provider, self.narrative_slots, usage)
        stream = until_stopped(source, lambda: self._narrative_stop(ref, stop)) if provider is not None else source
        chunks = coalesced(stream, text_ms=self.narrative_window_ms)
        with provider_correlation(str(execution_id) if execution_id is not None else None):
            async with aclosing(chunks) as fragments:
                async for fragment in fragments:
                    if fragment["type"] == "TEXT_MESSAGE_CONTENT":
                        offset += len(fragment["delta"])
                    outcome = await self._append_narrative(
                        ref, narrative, fragment, offset, stop, provider, usage,
                    )
                    if outcome is not None:
                        return outcome
        return "committed"

    async def _narrative_stop(self, ref: RunRef, stop: asyncio.Event) -> str:
        while True:
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.5)
                return "cancelled"
            except TimeoutError:
                async with self.transaction(ref) as session:
                    run = await _run(session, ref)
                    if run["deactivated_at"] or run["purged_at"]:
                        return "principal_inactive"
                    if run["status"] != "running":
                        return "cancelled"

    async def _append_canonical_span_batch(
        self, ref: RunRef, approved: str, message: str,
        answer_ref: tuple[AnswerSource, str, UUID],
    ) -> tuple[str | None, bool]:
        source_ref, answer_id, commit_id = answer_ref
        async with self.transaction(ref) as session:
            run = await _run(session, ref, lock=True)
            if run["deactivated_at"] or run["purged_at"]:
                return "principal_inactive", True
            if run["status"] == "cancel_requested":
                return "cancelled", True
            if run["status"] != "running":
                return "cancelled", True
            row = (await session.execute(text("""
                SELECT message_id,applied_chars,finished,text_sha256 FROM agent_narratives
                WHERE tenant_id=:tenant AND run_id=:run FOR UPDATE
            """), _params(ref))).mappings().one()
            if (row["message_id"] != message
                    or bytes(row["text_sha256"]) != bytes.fromhex(source_ref.sha256)):
                raise DomainRejected("checkpoint_corrupt")
            if row["finished"]:
                return "committed", True
            offset = row["applied_chars"]
            if not 0 <= offset <= len(approved):
                raise DomainRejected("checkpoint_corrupt")
            if offset == len(approved):
                return None, True
            batch_end = min(offset + SPAN_CHARS * SPAN_BATCH_COUNT, len(approved))
            events = []
            cursor = offset
            while cursor < batch_end:
                end = min(cursor + SPAN_CHARS, batch_end)
                events.append(AnswerSpan(message, answer_id, source_ref, cursor, end).event())
                cursor = end
            await _emit(session, ref, events, commit_id=commit_id)
            await session.execute(text("""
                UPDATE agent_narratives SET applied_chars=:offset,finished=false
                WHERE tenant_id=:tenant AND run_id=:run
            """), {**_params(ref), "offset": batch_end})
        return None, batch_end == len(approved)

    async def _append_narrative(
        self, ref: RunRef, approved: str, event: dict[str, Any], end: int, stop: asyncio.Event,
        provider: StreamingLlm | None, usage: NarrativeUsage,
        *, answer_ref: tuple[AnswerSource, str, UUID] | None = None,
    ) -> str | None:
        finished = event["type"] == "TEXT_MESSAGE_END"
        async with self.transaction(ref) as session:
            run = await _run(session, ref, lock=True)
            if run["deactivated_at"] or run["purged_at"]:
                return "principal_inactive"
            if run["status"] == "cancel_requested":
                stop.set()
                # Flush the already received, verified prefix before settlement
                # closes the message and publishes the cancelled Run outcome.
                if finished or answer_ref is not None:
                    return "cancelled"
            elif run["status"] != "running":
                return "cancelled"
            params = _params(ref)
            row = (await session.execute(text("""
                SELECT applied_chars,finished FROM agent_narratives
                WHERE tenant_id=:tenant AND run_id=:run AND message_id=:message FOR UPDATE
            """), {**params, "message": event["messageId"]})).mappings().one()
            if row["finished"]:
                return "committed"
            persisted = row["applied_chars"]
            if finished:
                if persisted != len(approved):
                    raise DomainRejected("checkpoint_corrupt")
                if answer_ref is None:
                    await session.execute(text("""
                        UPDATE async_jobs
                        SET status=:state,cost_tokens=coalesce(CAST(:tokens AS integer),cost_tokens),
                            result=jsonb_build_object('metering',CAST(:meter AS text)),
                            last_error=:error,updated_at=now()
                        WHERE user_id=:owner AND job_type='llm_ask' AND idempotency_key=:key AND status='running'
                    """), {"owner": run["principal_id"], "key": f"durable.narrate:{event['messageId']}",
                           "tokens": usage.total_tokens, "meter": "provider" if usage.total_tokens else "estimate",
                           "state": "succeeded" if provider is not None else "failed",
                           "error": None if provider is not None else "provider_outcome_unknown"})
            elif end <= persisted:
                return None
            else:
                start = end - len(event["delta"])
                if start > persisted:
                    raise DomainRejected("checkpoint_corrupt")
                event = dict(event, delta=event["delta"][persisted - start:])
            commit_id = None
            if answer_ref is not None and not finished:
                source_ref, answer_id, commit_id = answer_ref
                if event["delta"] != approved[persisted:end]:
                    raise DomainRejected("checkpoint_corrupt")
                # Only an internal source reference crosses into the ledger.
                # The actual text stays in the existing owner-scoped Ask store.
                event = AnswerSpan(event["messageId"], answer_id, source_ref, persisted, end).event()
            await _emit(session, ref, [event], commit_id=commit_id)
            await session.execute(text("""
                UPDATE agent_narratives SET applied_chars=:offset,finished=:finished
                WHERE tenant_id=:tenant AND run_id=:run
            """), {**params, "offset": end, "finished": finished})
        return None

    @staticmethod
    async def _terminal(session: AsyncSession, ref: RunRef, status: str, code: str, seq: int) -> None:
        await session.execute(text("""
            UPDATE agent_runs SET status=:status,outcome_code=:code,end_seq_id=:seq,updated_at=now(),finished_at=now()
            WHERE tenant_id=:tenant AND thread_id=:thread AND run_id=:run
        """), {**_params(ref), "status": status, "code": code, "seq": seq})

    @activity.defn(name="durable.settle.v1")
    async def settle(self, ref: RunRef, result: str) -> str:
        try:
            status = await self._settle(ref, result)
            if status == "recover_narrative":
                # A Child Activity can lose its final acknowledgement. The
                # committed decision can finish delivery on a fresh worker.
                return await self._settle(ref, await self.narrate(ref))
            return status
        except RunRetired:
            return "retired"

    async def _settle(self, ref: RunRef, result: str) -> str:
        # Settlement may wait on the effect row held by a live decision.
        # Never let those waiters occupy journal or control connections.
        async with self.transaction(ref, factory=self.decision_factory) as session:
            # A timed-out original Activity may still be returning from its provider.
            # Lock in effect -> thread -> run order and observe any committed answer first.
            await session.execute(text("""
                SELECT tool_execution_id FROM agent_tool_executions WHERE tenant_id=:tenant AND run_id=:run
                AND tool_name='aidrobe.ask' AND tool_call_id='ask' FOR UPDATE
            """), _params(ref))
            run = await _run(session, ref, lock=True)
            if run["status"] in TERMINAL:
                return str(run["status"])
            node = await read_ask_node(session, ref)
            if run["status"] == "cancel_requested" or (node and node.status == "cancel_requested"):
                result = "cancelled"
            elif run["deactivated_at"] or run["purged_at"]:
                result = "principal_inactive"
            elif node and node.status not in {"scheduled", "running", "retry_wait", "completed"}:
                result = "node_transition_conflict"
            elif ((result == "committed" and (node is None or node.status != "completed"))
                  or (result == "receipt" and node is not None)):
                result = "node_transition_conflict"
            elif node and node.status == "completed" and result in ("execution_failed", "effect_unknown"):
                if not await session.scalar(text("""
                    SELECT finished FROM agent_narratives WHERE tenant_id=:tenant AND run_id=:run
                """), _params(ref)):
                    return "recover_narrative"
                result = "committed"
            events: list[dict[str, Any]] = []
            pending: list[str] = []
            if result == "committed":
                try:
                    state = await _load_checkpoint(session, ref, ref.run_id)
                    if state.get("next") != "narrate":
                        raise DomainRejected("checkpoint_corrupt")
                    events, pending = await self._frontend_tool(session, ref, state, run)
                except DomainRejected as exc:
                    result = exc.code
            if result in ("committed", "receipt", "cancelled"):
                status = "cancelled" if result == "cancelled" else "completed"
                outcome: dict[str, Any] = {"type": "cancelled" if status == "cancelled" else "success"}
                if pending:
                    outcome["pendingToolCallIds"] = pending
                if node and status == "cancelled" and node.status != "completed":
                    events.append({"type": "SUBAGENT_ERROR", "subagentRunId": str(node.id),
                                   "code": "cancelled", "message": "Aidrobe decision was cancelled."})
                elif node:
                    events.append({"type": "SUBAGENT_FINISHED", "subagentRunId": str(node.id)})
                events.extend([_stage(ref.run_id, status), {
                    "type": "RUN_FINISHED", "runId": ref.run_id, "threadId": ref.thread_id, "outcome": outcome,
                }])
            else:
                status = "failed"
                result = result if result in KNOWN_ERRORS else "execution_failed"
                if node and node.status == "completed":
                    # The decision committed before a later parent delivery failure.
                    events.append({"type": "SUBAGENT_FINISHED", "subagentRunId": str(node.id)})
                elif node:
                    events.append({"type": "SUBAGENT_ERROR", "subagentRunId": str(node.id),
                                   "message": "Aidrobe decision did not complete.", "code": result})
                events.extend([_stage(ref.run_id, status), {
                    "type": "RUN_ERROR", "code": result, "message": "Aidrobe could not complete this run.",
                }])
            if status != "completed":
                open_message = await session.scalar(text("""
                    SELECT message_id FROM agent_narratives WHERE tenant_id=:tenant AND run_id=:run AND NOT finished
                """), _params(ref))
                if open_message is not None:
                    # Close only the published prefix. The narrative row keeps
                    # its actual applied offset and never claims full delivery.
                    events.insert(0, {"type": "TEXT_MESSAGE_END", "messageId": open_message})
                    await session.execute(text("""
                        UPDATE async_jobs SET status='failed',last_error=:code,updated_at=now()
                        WHERE user_id=:owner AND job_type='llm_ask' AND idempotency_key=:key AND status='running'
                    """), {"owner": run["principal_id"], "key": f"durable.narrate:{open_message}", "code": result})
                # The unknown effect is retained for operator reconciliation,
                # including on cancellation after a provider call was admitted.
                # Capability, revision and quota checks prove no external effect
                # occurred after recording dispatch intent.
                uncertain = result not in {
                    "capability_unavailable", "unsupported_domain_precondition", "quota_exhausted",
                }
                await session.execute(text("""
                    UPDATE agent_tool_executions SET status='failed',last_error=:error,
                        reconciliation_status='no_effect',completed_at=now()
                    WHERE tenant_id=:tenant AND run_id=:run AND status='reserved'
                      AND tool_name='aidrobe.ask' AND tool_call_id='ask'
                """), {**_params(ref), "error": result})
                await session.execute(text("""
                    UPDATE agent_tool_executions SET status=:status,last_error=:error,reconciliation_status=:reconcile
                    WHERE tenant_id=:tenant AND run_id=:run AND status='in_flight'
                      AND tool_name='aidrobe.ask' AND tool_call_id='ask'
                """), {**_params(ref), "status": "manual_review" if uncertain else "failed", "error": result,
                       "reconcile": "unknown" if uncertain else "rejected"})
                if node and node.status in {"scheduled", "running", "retry_wait", "cancel_requested"}:
                    if status == "cancelled" and node.status != "cancel_requested":
                        node = await transition_ask_node(session, ref, node, "cancel_requested")
                    target = "manual_review" if result == "effect_unknown" and node.status == "running" else status
                    await transition_ask_node(session, ref, node, target, error=result)
            seq = await _emit(session, ref, events)
            await self._terminal(session, ref, status, result, seq[-1])
        terminal_runs.add(1, {"status": status, "outcome": result})
        return status

    async def _frontend_tool(
        self, session: AsyncSession, ref: RunRef, state: dict[str, Any], run: RowMapping,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        message = await session.scalar(text("""
            SELECT message_id FROM agent_narratives WHERE tenant_id=:tenant AND run_id=:run AND finished
        """), _params(ref))
        if not message:
            raise DomainRejected("checkpoint_missing")
        events: list[dict[str, Any]] = []
        tool = "ui.focus_garment_slot"
        if state["item_ids"] and any(t["name"] == tool for t in run["run_input"].get("tools", [])):
            call = new_id()
            await session.execute(text("""
                INSERT INTO agent_frontend_calls(tenant_id,thread_id,run_id,tool_call_id,tool_name)
                VALUES (:tenant,:thread,:run,:call,:tool)
            """), {**_params(ref), "call": call, "tool": tool})
            events.extend([
                {"type": "TOOL_CALL_START", "toolCallId": call, "toolCallName": tool, "parentMessageId": message},
                {"type": "TOOL_CALL_ARGS", "toolCallId": call, "delta": encoded({"item_id": state["item_ids"][0]})},
                {"type": "TOOL_CALL_END", "toolCallId": call},
            ])
            return events, [call]
        return events, []

