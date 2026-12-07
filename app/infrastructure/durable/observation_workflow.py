from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

from app.application.durable.runtime import RunRef


@workflow.defn(name="durable.product-observation.v1")
class ObservationWorkflow:
    def __init__(self) -> None:
        self.wake = False

    @workflow.signal(name="request_cancel")
    def request_cancel(self) -> None:
        self.wake = True

    @workflow.signal
    def stage_committed(self) -> None:
        self.wake = True

    @workflow.run
    async def run(self, ref: RunRef) -> str:
        while True:
            status: str = await workflow.execute_activity(
                "durable.deliver-stages.v1", ref, result_type=str,
                start_to_close_timeout=timedelta(seconds=15),
                retry_policy=RetryPolicy(maximum_interval=timedelta(seconds=30)),
            )
            if status not in {"running", "more"}:
                return status
            if workflow.info().is_continue_as_new_suggested():
                workflow.continue_as_new(ref)
            if status == "more":
                continue
            try:
                await workflow.wait_condition(lambda: self.wake, timeout=timedelta(seconds=30))
            except TimeoutError:
                pass
            self.wake = False
