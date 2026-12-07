import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.database import _apply_sqlite_migrations


@pytest.mark.asyncio
async def test_legacy_workflow_runs_table_gets_pause_requested_column():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(
                "CREATE TABLE workflow_runs (id TEXT PRIMARY KEY)",
            )
            await _apply_sqlite_migrations(connection)
            columns = {
                row[1]
                for row in (await connection.exec_driver_sql("PRAGMA table_info(workflow_runs)")).all()
            }

        assert "pause_requested" in columns
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_payment_records_get_reconciliation_columns():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(
                "CREATE TABLE payment_records (id TEXT PRIMARY KEY, status TEXT)",
            )
            await connection.exec_driver_sql(
                "INSERT INTO payment_records (id, status) VALUES ('paid-row', 'paid'), "
                "('mismatch-row', 'verification_failed')"
            )
            await _apply_sqlite_migrations(connection)
            columns = {
                row[1]
                for row in (await connection.exec_driver_sql("PRAGMA table_info(payment_records)")).all()
            }

        assert {
            "owner_user_id",
            "idempotency_key",
            "success_url",
            "cancel_url",
            "checkout_url",
            "last_reconciled_at",
            "reconciliation_lease_token",
            "reconciliation_lease_expires_at",
            "reconciliation_count",
            "reconciliation_job_status",
            "reconciliation_next_attempt_at",
        } <= columns
        async with engine.connect() as connection:
            migrated_states = dict((await connection.exec_driver_sql(
                "SELECT id, reconciliation_job_status FROM payment_records"
            )).all())
        assert migrated_states == {
            "paid-row": "complete",
            "mismatch-row": "manual_review",
        }
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_research_operations_get_credit_reservation_columns():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(
                "CREATE TABLE research_operations (id TEXT PRIMARY KEY, credits_consumed INTEGER)",
            )
            await _apply_sqlite_migrations(connection)
            columns = {
                row[1]
                for row in (await connection.exec_driver_sql("PRAGMA table_info(research_operations)")).all()
            }

        assert {"credits_reserved", "usage_status"} <= columns
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_documents_and_sources_get_workflow_metadata_columns():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(
                "CREATE TABLE document_records (id TEXT PRIMARY KEY)"
            )
            await connection.exec_driver_sql(
                "CREATE TABLE research_sources (id TEXT PRIMARY KEY)"
            )
            await _apply_sqlite_migrations(connection)
            document_columns = {
                row[1]
                for row in (await connection.exec_driver_sql(
                    "PRAGMA table_info(document_records)"
                )).all()
            }
            source_columns = {
                row[1]
                for row in (await connection.exec_driver_sql(
                    "PRAGMA table_info(research_sources)"
                )).all()
            }

        assert {"generated_path", "field_sources"} <= document_columns
        assert "publication_date" in source_columns
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_agent_plans_get_owner_column_and_index():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(
                "CREATE TABLE agent_plans (id TEXT PRIMARY KEY, original_request TEXT)"
            )
            await connection.exec_driver_sql(
                "INSERT INTO agent_plans (id, original_request) VALUES ('old-plan', 'legacy')"
            )
            await _apply_sqlite_migrations(connection)
            columns = {
                row[1]
                for row in (await connection.exec_driver_sql("PRAGMA table_info(agent_plans)")).all()
            }
            indexes = {
                row[1]
                for row in (await connection.exec_driver_sql("PRAGMA index_list(agent_plans)")).all()
            }
            owner = await connection.exec_driver_sql(
                "SELECT owner_user_id FROM agent_plans WHERE id='old-plan'"
            )
        assert "owner_user_id" in columns
        assert "ix_agent_plans_owner_user_id" in indexes
        assert owner.scalar_one() == "local-user"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_reminders_get_owner_and_notification_generation():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(
                "CREATE TABLE reminders (id TEXT PRIMARY KEY, status TEXT, remind_at DATETIME)",
            )
            await _apply_sqlite_migrations(connection)
            columns = {
                row[1]
                for row in (await connection.exec_driver_sql("PRAGMA table_info(reminders)")).all()
            }
            indexes = {
                row[1]
                for row in (await connection.exec_driver_sql("PRAGMA index_list(reminders)")).all()
            }

        assert {
            "owner_user_id",
            "notification_generation",
            "recurrence",
            "weekdays",
            "anchor_day",
            "local_time",
            "interval_minutes",
            "ends_at",
            "max_occurrences",
            "occurrence_count",
            "timezone",
        } <= columns
        assert "ix_reminders_owner_due" in indexes
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_existing_reminder_notifications_get_occurrence_columns():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(
                "CREATE TABLE reminder_notifications (id TEXT PRIMARY KEY, reminder_id TEXT, "
                "owner_user_id TEXT, generation INTEGER, title TEXT, details TEXT, status TEXT, delivered_at DATETIME)"
            )
            await _apply_sqlite_migrations(connection)
            columns = {
                row[1]
                for row in (await connection.exec_driver_sql("PRAGMA table_info(reminder_notifications)")).all()
            }
        assert {"occurrence_number", "missed_count", "priority", "snoozed_until"} <= columns
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_migration_backfills_reminder_generation_and_in_app_delivery():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(
                "CREATE TABLE reminders (id TEXT PRIMARY KEY, status TEXT, remind_at DATETIME)"
            )
            await connection.exec_driver_sql(
                "CREATE TABLE reminder_notifications (id TEXT PRIMARY KEY, reminder_id TEXT, "
                "owner_user_id TEXT, generation INTEGER, title TEXT, details TEXT, status TEXT, delivered_at DATETIME)"
            )
            await connection.exec_driver_sql(
                "CREATE TABLE notification_deliveries (id TEXT PRIMARY KEY, notification_id TEXT, "
                "owner_user_id TEXT, channel TEXT, status TEXT, attempt_count INTEGER, "
                "created_at DATETIME, updated_at DATETIME, delivered_at DATETIME)"
            )
            await connection.exec_driver_sql(
                "INSERT INTO reminders (id,status,remind_at) VALUES ('reminder-1','due','2026-01-01')"
            )
            await connection.exec_driver_sql(
                "INSERT INTO reminder_notifications "
                "(id,reminder_id,owner_user_id,generation,title,status,delivered_at) "
                "VALUES ('notification-1','reminder-1','local-user',4,'Legacy','unread','2026-01-01')"
            )
            await _apply_sqlite_migrations(connection)
            reminder_generation = await connection.exec_driver_sql(
                "SELECT notification_generation FROM reminders WHERE id='reminder-1'"
            )
            delivery = await connection.exec_driver_sql(
                "SELECT channel,status FROM notification_deliveries "
                "WHERE notification_id='notification-1'"
            )
        assert reminder_generation.scalar_one() == 4
        assert delivery.one() == ("in_app", "delivered")
    finally:
        await engine.dispose()
