"""Tests for the migration adding force_recompute to retrievals."""
import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncSession
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.db.session import engine

MIGRATION_FILE = (
    Path(__file__).resolve().parents[3]
    / "alembic"
    / "versions"
    / "b7e2f4c9d1a3_add_force_recompute_to_retrievals.py"
)


def _load_migration():
    spec = importlib.util.spec_from_file_location("force_recompute_migration", MIGRATION_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_operation(sync_connection, operation):
    with Operations.context(MigrationContext.configure(sync_connection)):
        operation()


def _retrieval_columns(sync_connection) -> dict:
    return {
        column["name"]: column for column in inspect(sync_connection).get_columns("retrievals")
    }


@pytest.mark.asyncio
async def test_force_recompute_migration_downgrade_and_upgrade(
    async_session: AsyncSession, retrieval_db_model_for_person_with_idref
):
    """
    GIVEN an existing retrieval row
    WHEN the force_recompute migration is downgraded then upgraded
    THEN the column is dropped, then recreated as non-nullable with existing rows set to false
    """
    async_session.add(retrieval_db_model_for_person_with_idref)
    await async_session.commit()
    retrieval_id = retrieval_db_model_for_person_with_idref.id
    migration = _load_migration()

    async with engine.begin() as connection:
        await connection.run_sync(_run_operation, migration.downgrade)
        columns = await connection.run_sync(_retrieval_columns)
        assert "force_recompute" not in columns

    async with engine.begin() as connection:
        await connection.run_sync(_run_operation, migration.upgrade)
        columns = await connection.run_sync(_retrieval_columns)
        assert "force_recompute" in columns
        assert columns["force_recompute"]["nullable"] is False
        value = (
            await connection.execute(
                text("SELECT force_recompute FROM retrievals WHERE id = :id"),
                {"id": retrieval_id},
            )
        ).scalar_one()
        assert value is False
