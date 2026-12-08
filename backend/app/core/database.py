"""
SQLite database setup using SQLAlchemy 2.0+ async engine.
"""

import os
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings


# Ensure the data directory exists
data_dir = Path(settings.database_path).parent
data_dir.mkdir(parents=True, exist_ok=True)

# Create async engine
engine = create_async_engine(
    settings.database_url,
    echo=settings.debug,
    connect_args={"check_same_thread": False},
)

# Session factory
async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy models."""
    pass


async def get_db() -> AsyncSession:
    """FastAPI dependency that provides a database session."""
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def init_db() -> None:
    """Initialize the database by creating all tables."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _apply_sqlite_migrations(conn)
    await _ensure_local_owner()


async def _ensure_local_owner() -> None:
    """Create the stable owner row on new installs without changing existing users."""
    from uuid import uuid4

    from app.memory.models import LocalUser
    from app.security.desktop_access import LOCAL_OWNER_ID

    async with async_session_factory() as session:
        owner = await session.get(LocalUser, LOCAL_OWNER_ID)
        if owner is None:
            session.add(LocalUser(
                id=LOCAL_OWNER_ID,
                username=f"desktop-owner-{uuid4().hex}",
                password_hash="!desktop-only!",
            ))
            await session.commit()


async def _apply_sqlite_migrations(conn) -> None:
    """Add columns introduced after the initial JARVIS SQLite schema."""
    migrations = {
        "workflows": [
            ("schedule_seconds", "INTEGER"),
            ("dependencies", "TEXT NOT NULL DEFAULT '[]'"),
            ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
            ("max_retries", "INTEGER NOT NULL DEFAULT 3"),
            ("timeout_seconds", "INTEGER NOT NULL DEFAULT 300"),
            ("cancelled_at", "DATETIME"),
        ],
        "workflow_runs": [
            ("retry_attempt", "INTEGER NOT NULL DEFAULT 0"),
            ("timeout_seconds", "INTEGER NOT NULL DEFAULT 300"),
            ("cancellation_requested", "BOOLEAN NOT NULL DEFAULT 0"),
            ("pause_requested", "BOOLEAN NOT NULL DEFAULT 0"),
            ("owner_user_id", "TEXT NOT NULL DEFAULT 'local-user'"),
        ],
        "approval_requests": [
            ("owner_user_id", "TEXT NOT NULL DEFAULT 'local-user'"),
            ("expires_at", "DATETIME"),
        ],
        "agent_plans": [
            ("owner_user_id", "TEXT NOT NULL DEFAULT 'local-user'"),
        ],
        "payment_records": [
            ("owner_user_id", "TEXT NOT NULL DEFAULT 'local-user'"),
            ("idempotency_key", "TEXT"),
            ("success_url", "TEXT"),
            ("cancel_url", "TEXT"),
            ("checkout_url", "TEXT"),
            ("last_reconciled_at", "DATETIME"),
            ("reconciliation_lease_token", "TEXT"),
            ("reconciliation_lease_expires_at", "DATETIME"),
            ("reconciliation_count", "INTEGER NOT NULL DEFAULT 0"),
            ("reconciliation_job_status", "TEXT NOT NULL DEFAULT 'pending'"),
            ("reconciliation_next_attempt_at", "DATETIME"),
        ],
        "research_operations": [
            ("credits_reserved", "INTEGER NOT NULL DEFAULT 0"),
            ("usage_status", "TEXT NOT NULL DEFAULT 'unknown'"),
        ],
        "reminders": [
            ("owner_user_id", "TEXT NOT NULL DEFAULT 'local-user'"),
            ("notification_generation", "INTEGER NOT NULL DEFAULT 0"),
            ("recurrence", "VARCHAR(20)"),
            ("weekdays", "TEXT"),
            ("anchor_day", "INTEGER"),
            ("local_time", "VARCHAR(15)"),
            ("interval_minutes", "INTEGER"),
            ("ends_at", "DATETIME"),
            ("max_occurrences", "INTEGER"),
            ("occurrence_count", "INTEGER NOT NULL DEFAULT 0"),
            ("timezone", "VARCHAR(100) NOT NULL DEFAULT 'UTC'"),
        ],
        "reminder_notifications": [
            ("occurrence_number", "INTEGER NOT NULL DEFAULT 1"),
            ("missed_count", "INTEGER NOT NULL DEFAULT 0"),
            ("priority", "VARCHAR(10) NOT NULL DEFAULT 'normal'"),
            ("snoozed_until", "DATETIME"),
        ],
        "document_records": [
            ("generated_path", "TEXT"),
            ("field_sources", "TEXT NOT NULL DEFAULT '{}'"),
        ],
        "research_sources": [
            ("publication_date", "VARCHAR(100)"),
        ],
    }
    for table, columns in migrations.items():
        table_exists = await conn.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        )
        if table_exists.first() is None:
            continue
        existing = {
            row[1]
            for row in (await conn.exec_driver_sql(f"PRAGMA table_info({table})")).all()
        }
        for column_name, definition in columns:
            if column_name not in existing:
                await conn.exec_driver_sql(
                    f"ALTER TABLE {table} ADD COLUMN {column_name} {definition}"
                )
        if table == "payment_records" and {
            "provider",
            "reconciliation_job_status",
            "reconciliation_next_attempt_at",
        } <= (existing | {name for name, _definition in columns}):
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_payment_reconciliation_due "
                "ON payment_records(provider, reconciliation_job_status, reconciliation_next_attempt_at)"
            )
        if table == "reminders" and {"owner_user_id", "status", "remind_at"} <= (
            existing | {name for name, _definition in columns}
        ):
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_reminders_owner_due "
                "ON reminders(owner_user_id, status, remind_at)"
            )
        if table == "agent_plans" and "owner_user_id" in (
            existing | {name for name, _definition in columns}
        ):
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_agent_plans_owner_user_id "
                "ON agent_plans(owner_user_id)"
            )
    approval_table = await conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='approval_requests'"
    )
    if approval_table.first() is not None:
        await conn.exec_driver_sql(
            "UPDATE approval_requests SET status='expired' "
            "WHERE expires_at IS NULL AND status IN ('pending', 'approved')"
        )
    payment_table = await conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='payment_records'"
    )
    if payment_table.first() is not None:
        payment_columns = {
            row[1]
            for row in (await conn.exec_driver_sql("PRAGMA table_info(payment_records)")).all()
        }
        if {"status", "reconciliation_job_status", "reconciliation_next_attempt_at"} <= payment_columns:
            await conn.exec_driver_sql(
                "UPDATE payment_records SET reconciliation_job_status='complete', "
                "reconciliation_next_attempt_at=NULL "
                "WHERE status IN ('paid', 'expired', 'failed', 'creation_failed')"
            )
            await conn.exec_driver_sql(
                "UPDATE payment_records SET reconciliation_job_status='manual_review', "
                "reconciliation_next_attempt_at=NULL WHERE status='verification_failed' "
                "AND reconciliation_job_status='pending'"
            )
    reminder_table = await conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reminders'"
    )
    notification_table = await conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reminder_notifications'"
    )
    delivery_table = await conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='notification_deliveries'"
    )
    has_reminder_table = reminder_table.first() is not None
    has_notification_table = notification_table.first() is not None
    has_delivery_table = delivery_table.first() is not None
    if has_reminder_table and has_notification_table:
        await conn.exec_driver_sql(
            "UPDATE reminders SET notification_generation = MAX(notification_generation, "
            "COALESCE((SELECT MAX(generation) FROM reminder_notifications "
            "WHERE reminder_notifications.reminder_id = reminders.id), 0))"
        )
    if has_delivery_table and has_notification_table:
        await conn.exec_driver_sql(
            "INSERT INTO notification_deliveries "
            "(id, notification_id, owner_user_id, channel, status, attempt_count, "
            "created_at, updated_at, delivered_at) "
            "SELECT lower(hex(randomblob(4))) || '-' || lower(hex(randomblob(2))) || '-' || "
            "lower(hex(randomblob(2))) || '-' || lower(hex(randomblob(2))) || '-' || "
            "lower(hex(randomblob(6))), n.id, n.owner_user_id, 'in_app', 'delivered', 0, "
            "n.delivered_at, n.delivered_at, n.delivered_at "
            "FROM reminder_notifications n WHERE NOT EXISTS ("
            "SELECT 1 FROM notification_deliveries d "
            "WHERE d.notification_id = n.id AND d.channel = 'in_app')"
        )


async def close_db() -> None:
    """Close database connections."""
    await engine.dispose()
