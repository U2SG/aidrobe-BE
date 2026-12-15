"""Shared OpenTelemetry instruments. Labels contain enumerated outcomes only."""

from opentelemetry import metrics, trace

tracer = trace.get_tracer("aidrobe.durable.data", "2.1")
meter = metrics.get_meter("aidrobe.durable.data", "2.1")
batch_events = meter.create_histogram("durable.ledger.batch.events", unit="{event}")
batch_bytes = meter.create_histogram("durable.ledger.batch.bytes", unit="By")
dispatch_count = meter.create_counter("durable.delivery.dispatch", unit="{event}")
delivery_age = meter.create_histogram("durable.delivery.event.age", unit="s")
delivery_pages = meter.create_histogram("durable.delivery.page.events", unit="{event}")
redis_fallback = meter.create_counter("durable.delivery.redis.fallback", unit="{read}")
cursor_rejects = meter.create_counter("durable.recovery.cursor.rejected", unit="{request}")
snapshot_lag = meter.create_histogram("durable.recovery.snapshot.tail", unit="{event}")
archive_count = meter.create_counter("durable.retention.events", unit="{event}")
erase_count = meter.create_counter("durable.retention.erasure", unit="{version}")
