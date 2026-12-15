from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy


@dataclass(frozen=True)
class TryOnClaimRef:
    job_id: str
    owner_id: str
    asset_id: str
    attempt: int
    lease_until: str

    @property
    def workflow_id(self) -> str:
        return f"aidrobe/tryon/{self.job_id}/{self.attempt}/{self.lease_until}"


@workflow.defn(name="durable.aidrobe.tryon-job.v1")
class TryOnJobWorkflow:
    def __init__(self) -> None:
        self.claim: TryOnClaimRef | None = None
        self.cancel_requested = False

    @workflow.signal
    async def request_cancel(self) -> None:
        self.cancel_requested = True
        if self.claim is not None:
            await self._record_cancel(self.claim)

    async def _record_cancel(self, ref: TryOnClaimRef) -> None:
        await workflow.execute_activity(
            "durable.tryon.cancel.v1", ref, start_to_close_timeout=timedelta(seconds=10),
            schedule_to_close_timeout=timedelta(minutes=2),
        )

    @workflow.run
    async def run(self, ref: TryOnClaimRef) -> str:
        self.claim = ref
        if self.cancel_requested:
            await self._record_cancel(ref)
        result: str = await workflow.execute_activity(
            "durable.tryon.execute.v1", ref, result_type=str,
            schedule_to_close_timeout=timedelta(minutes=9), start_to_close_timeout=timedelta(minutes=8),
            heartbeat_timeout=timedelta(seconds=30),
            # SQL claim/lease owns re-attempt admission and the effect journal. Never stack retry budgets.
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        await workflow.wait_condition(workflow.all_handlers_finished)
        return result
