"""Apply the durable Alembic revisions to the shared testcontainer's metadata-created product schema."""

import pytest
from sqlalchemy import create_engine, text

from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory


@pytest.fixture(scope="session", autouse=True)
def durable_schema(create_schema: None, sync_db_url: str) -> None:
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    revisions = list(scripts.iterate_revisions("heads", "0061_album_import_batches"))
    engine = create_engine(sync_db_url)
    try:
        with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            for revision in reversed(revisions):
                revision.module.upgrade()
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def clean_durable_rows(durable_schema: None, sync_db_url: str) -> None:
    engine = create_engine(sync_db_url)
    try:
        with engine.begin() as connection:
            connection.execute(text("TRUNCATE agent_threads CASCADE"))
    finally:
        engine.dispose()
