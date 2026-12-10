"""Store immutable Designer task plans outside the locked effect row."""

from alembic import op

revision = "0072_designer_task_plan"
down_revision = "0071_durable_tool_round_journal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE agent_designer_task_plans (
            tenant_id uuid NOT NULL,
            run_id text NOT NULL,
            tool_execution_id uuid NOT NULL,
            design_plan jsonb NOT NULL,
            design_plan_sha256 bytea NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id,tool_execution_id),
            UNIQUE (tenant_id,run_id,tool_execution_id),
            FOREIGN KEY (tenant_id,run_id)
                REFERENCES agent_runs(tenant_id,run_id) ON DELETE CASCADE,
            CONSTRAINT ck_agent_designer_task_plan_shape CHECK ((
                jsonb_typeof(design_plan) = 'object'
                AND jsonb_typeof(design_plan->'version') = 'number'
                AND design_plan->>'version' = '1'
                AND jsonb_typeof(design_plan->'execution_id') = 'string'
                AND design_plan->>'execution_id' = tool_execution_id::text
                AND jsonb_typeof(design_plan->'request_sha256') = 'string'
                AND design_plan->>'request_sha256' ~ '^[0-9a-f]{64}$'
                AND jsonb_typeof(design_plan->'mode') = 'string'
                AND design_plan->>'mode' IN (
                    'local_adjustment','additive_refinement','full_redesign'
                )
                AND jsonb_typeof(design_plan->'target_slots') = 'array'
                AND jsonb_typeof(design_plan->'required_target_slots') = 'array'
                AND (design_plan->'target_slots') @> (design_plan->'required_target_slots')
                AND jsonb_typeof(design_plan->'source_item_ids') = 'array'
                AND jsonb_typeof(design_plan->'source_item_categories') = 'object'
                AND jsonb_typeof(design_plan->'change_item_ids') = 'array'
                AND jsonb_typeof(design_plan->'preserved_item_ids') = 'array'
                AND jsonb_typeof(design_plan->'flexible_item_ids') = 'array'
                AND jsonb_typeof(design_plan->'locked_item_ids') = 'array'
                AND jsonb_typeof(design_plan->'locked_item_categories') = 'object'
                AND jsonb_typeof(design_plan->'excluded_item_ids') = 'array'
                AND jsonb_typeof(design_plan->'verification_required') = 'boolean'
                AND design_plan->>'verification_required' = 'true'
                AND CASE
                    WHEN jsonb_typeof(design_plan->'minimum_replacement_count') = 'number'
                    THEN (design_plan->>'minimum_replacement_count')::numeric BETWEEN 0 AND 5
                    ELSE false
                END
                AND (
                    design_plan->'budget' = 'null'::jsonb
                    OR jsonb_typeof(design_plan->'budget') = 'object'
                )
                AND octet_length(design_plan::text) <= 16384
                AND octet_length(design_plan_sha256) = 32
            ) IS TRUE)
        )
    """)
    # Deliberately reference the Run, not agent_tool_executions: the Durable
    # Activity holds FOR UPDATE on the effect row while its independent recorder
    # persists the plan. An effect-row FK here would acquire KEY SHARE and deadlock.
    op.execute("ALTER TABLE agent_designer_task_plans ENABLE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY durable_tenant ON agent_designer_task_plans USING
            (tenant_id = nullif(current_setting('durable.tenant_id', true),'')::uuid) WITH CHECK
            (tenant_id = nullif(current_setting('durable.tenant_id', true),'')::uuid)
    """)
    op.execute("""
        CREATE FUNCTION reject_agent_designer_task_plan_update()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Designer task plans are immutable';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER trg_agent_designer_task_plan_immutable
        BEFORE UPDATE ON agent_designer_task_plans
        FOR EACH ROW EXECUTE FUNCTION reject_agent_designer_task_plan_update()
    """)
    op.execute("""
        COMMENT ON TABLE agent_designer_task_plans IS
        'Immutable Designer task plans. Intentionally has no FK to the locked tool-execution row; rows cascade with their owning Durable Run.'
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_agent_designer_task_plan_immutable ON agent_designer_task_plans")
    op.drop_table("agent_designer_task_plans")
    op.execute("DROP FUNCTION IF EXISTS reject_agent_designer_task_plan_update()")
