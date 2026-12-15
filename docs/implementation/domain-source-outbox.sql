-- Install in the domain owner's PostgreSQL database, using its normal migration process.
-- The product writer calls enqueue_receipt in the same transaction as its authoritative change.
CREATE TABLE durable_domain_outbox (
    source_seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id uuid NOT NULL,
    product_code text NOT NULL,
    receipt_id text NOT NULL CHECK (octet_length(receipt_id) BETWEEN 1 AND 512),
    thread_id text NOT NULL,
    thread_generation uuid NOT NULL,
    epoch bigint NOT NULL CHECK (epoch >= 0),
    delivery_run text,
    domain_commit_id uuid NOT NULL,
    projection jsonb NOT NULL,
    payload_sha256 bytea NOT NULL CHECK (octet_length(payload_sha256) = 32),
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','delivering','delivered','needs_reconciliation')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    lease_token uuid,
    lease_until timestamptz,
    last_error text,
    delivered_at timestamptz,
    UNIQUE (tenant_id,product_code,receipt_id),
    CHECK ((lease_token IS NOT NULL) = (status = 'delivering')),
    CHECK ((lease_until IS NOT NULL) = (status = 'delivering')),
    CHECK ((delivered_at IS NOT NULL) = (status = 'delivered'))
);
CREATE INDEX durable_domain_outbox_head ON durable_domain_outbox
    (tenant_id,product_code,thread_id,thread_generation,source_seq) WHERE status <> 'delivered';
ALTER TABLE durable_domain_outbox ENABLE ROW LEVEL SECURITY;
CREATE POLICY domain_source_tenant ON durable_domain_outbox
    USING (tenant_id = nullif(current_setting('durable.tenant_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('durable.tenant_id',true),'')::uuid);
