"""Journal committed status changes for actively observed Aidrobe domain resources."""
from alembic import op

revision = "0065_observed_product_jobs"
down_revision = "0064_durable_frontend"
branch_labels = None
depends_on = None

SOURCES = (("import_tasks", "import", "task_status"), ("outfit_visual_assets", "tryon", "generation_status"))


def upgrade() -> None:
    op.execute("""
        CREATE TABLE agent_resource_watches (
            tenant_id uuid NOT NULL, thread_id text NOT NULL, run_id text NOT NULL,
            kind text NOT NULL, resource_id uuid NOT NULL, initial_stage text NOT NULL,
            notified_through bigint NOT NULL DEFAULT 0, notify_after timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id,run_id),
            FOREIGN KEY (tenant_id,thread_id,run_id) REFERENCES agent_runs(tenant_id,thread_id,run_id) ON DELETE CASCADE
        )
    """)
    op.execute("CREATE INDEX agent_watch_resource ON agent_resource_watches(tenant_id,kind,resource_id)")
    op.execute("""
        CREATE TABLE agent_resource_transitions (
            transition_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            tenant_id uuid NOT NULL, run_id text NOT NULL, stage text NOT NULL,
            FOREIGN KEY (tenant_id,run_id) REFERENCES agent_resource_watches ON DELETE CASCADE
        )
    """)
    op.execute("CREATE INDEX agent_watch_order ON agent_resource_transitions(tenant_id,run_id,transition_id)")
    for table in ("agent_resource_watches", "agent_resource_transitions"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""CREATE POLICY durable_tenant ON {table}
            USING (tenant_id=nullif(current_setting('durable.tenant_id',true),'')::uuid)""")
    # Product writes have no platform tenant setting. Bind the row owner's scope
    # for this narrow invoker-rights operation and restore it before returning.
    for table, kind, column in SOURCES:
        op.execute(f"""
            CREATE FUNCTION agent_capture_{kind}() RETURNS trigger LANGUAGE plpgsql AS $body$
            DECLARE prior text := current_setting('durable.tenant_id',true); stage text;
            BEGIN
                IF TG_OP='DELETE' THEN stage := 'resource_deleted'; ELSE stage := NEW.{column}; END IF;
                PERFORM set_config('durable.tenant_id',OLD.user_id::text,true);
                INSERT INTO agent_resource_transitions(tenant_id,run_id,stage)
                  SELECT tenant_id,run_id,stage FROM agent_resource_watches
                  WHERE tenant_id=OLD.user_id AND kind='{kind}' AND resource_id=OLD.id;
                PERFORM set_config('durable.tenant_id',coalesce(prior,''),true);
                RETURN NULL;
            END; $body$;
        """)
        op.execute(f"""CREATE TRIGGER agent_capture_{kind}_update AFTER UPDATE OF {column} ON {table}
            FOR EACH ROW WHEN (OLD.{column} IS DISTINCT FROM NEW.{column}) EXECUTE FUNCTION agent_capture_{kind}()""")
        op.execute(f"""CREATE TRIGGER agent_capture_{kind}_delete AFTER DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION agent_capture_{kind}()""")


def downgrade() -> None:
    for table, kind, _ in SOURCES:
        for suffix in ("update", "delete"):
            op.execute(f"DROP TRIGGER agent_capture_{kind}_{suffix} ON {table}")
        op.execute(f"DROP FUNCTION agent_capture_{kind}()")
    op.drop_table("agent_resource_transitions")
    op.drop_table("agent_resource_watches")
