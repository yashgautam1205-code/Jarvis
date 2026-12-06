"""Persistent in-process scheduler with restart recovery."""

import asyncio
import json
from datetime import datetime, time, timedelta, timezone

import httpx
from fastapi import HTTPException
from sqlalchemy import func, select, update

from app.core.database import async_session_factory
from app.core.logging import get_logger
from app.core.workflow_engine import execute_workflow_run, recover_interrupted_workflow_runs
from app.memory.models import (
    NotificationDelivery,
    NotificationPreference,
    ApprovalRequest,
    ConnectedAccount,
    Reminder,
    ReminderNotification,
    Workflow,
    WorkflowRun,
)
from app.security.audit import audit_tool_execution
from app.security.approvals import canonical_parameters, require_approved_action
from app.services.reminder_recurrence import MAX_RECURRENCE_STEPS, next_occurrence, quiet_hours_end

logger = get_logger("workflow.scheduler")
CHANNELS = ("in_app", "desktop", "email")
DESKTOP_DELIVERY_MAX_ATTEMPTS = 3


class WorkflowScheduler:
    def __init__(self, interval_seconds: float = 15.0) -> None:
        self.interval_seconds = interval_seconds
        self._task: asyncio.Task | None = None
        self._stopping = False

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stopping = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _recover_interrupted_runs(self) -> None:
        async with async_session_factory() as db:
            count = await recover_interrupted_workflow_runs(db)
            if count:
                logger.info("Workflow restart recovery inspected %s interrupted runs", count)

    async def _deliver_due_reminders(self) -> int:
        """Persist due reminder occurrences and their channel outbox rows atomically."""
        now = datetime.now(timezone.utc)
        async with async_session_factory() as db:
            result = await db.execute(
                select(Reminder)
                .where(Reminder.status == "scheduled", Reminder.remind_at <= now)
                .order_by(Reminder.remind_at)
                .limit(100)
            )
            due_reminders = list(result.scalars().all())
            delivered = 0
            for reminder in due_reminders:
                if reminder.recurrence and reminder.max_occurrences is not None and (
                    reminder.occurrence_count >= reminder.max_occurrences
                ):
                    await db.execute(
                        update(Reminder)
                        .where(
                            Reminder.id == reminder.id,
                            Reminder.status == "scheduled",
                            Reminder.remind_at == reminder.remind_at,
                        )
                        .values(status="finished", updated_at=now)
                        .execution_options(synchronize_session=False)
                    )
                    continue
                previous_generation = await db.scalar(
                    select(func.max(ReminderNotification.generation)).where(
                        ReminderNotification.reminder_id == reminder.id
                    )
                )
                next_generation = max(reminder.notification_generation, previous_generation or 0) + 1
                current_at = reminder.remind_at
                if current_at.tzinfo is None:
                    current_at = current_at.replace(tzinfo=timezone.utc)
                current_at = current_at.astimezone(timezone.utc)
                next_at = None
                missed_count = 0
                next_occurrence_count = reminder.occurrence_count + 1
                notification_missed_count = 0
                next_status = "due"
                if reminder.recurrence:
                    try:
                        ends_at = reminder.ends_at
                        if ends_at is not None and ends_at.tzinfo is None:
                            ends_at = ends_at.replace(tzinfo=timezone.utc)
                        cursor = current_at
                        candidate = next_occurrence(
                            cursor,
                            recurrence=reminder.recurrence,
                            timezone_name=reminder.timezone,
                            weekdays=json.loads(reminder.weekdays or "[]"),
                            anchor_day=reminder.anchor_day,
                            anchor_time=time.fromisoformat(reminder.local_time) if reminder.local_time else None,
                            interval_minutes=reminder.interval_minutes,
                        )
                        while (
                            candidate <= now
                            and (ends_at is None or candidate <= ends_at)
                            and missed_count < MAX_RECURRENCE_STEPS
                        ):
                            cursor = candidate
                            missed_count += 1
                            candidate = next_occurrence(
                                cursor,
                                recurrence=reminder.recurrence,
                                timezone_name=reminder.timezone,
                                weekdays=json.loads(reminder.weekdays or "[]"),
                                anchor_day=reminder.anchor_day,
                                anchor_time=time.fromisoformat(reminder.local_time) if reminder.local_time else None,
                                interval_minutes=reminder.interval_minutes,
                            )
                        if missed_count >= MAX_RECURRENCE_STEPS:
                            raise ValueError("Recurrence exceeded the missed-occurrence safety bound")
                        notification_missed_count = missed_count
                        next_occurrence_count += missed_count
                        if reminder.max_occurrences is not None:
                            next_occurrence_count = min(
                                next_occurrence_count,
                                reminder.max_occurrences,
                            )
                            notification_missed_count = max(
                                0,
                                next_occurrence_count - reminder.occurrence_count - 1,
                            )
                        if (
                            (reminder.max_occurrences is None or next_occurrence_count < reminder.max_occurrences)
                            and (ends_at is None or candidate <= ends_at)
                        ):
                            next_at = candidate
                            next_status = "scheduled"
                        else:
                            next_status = "finished"
                    except (ValueError, TypeError, json.JSONDecodeError):
                        logger.exception("Could not advance reminder recurrence %s", reminder.id)
                        next_status = "finished"
                updated = await db.execute(
                    update(Reminder)
                    .where(
                        Reminder.id == reminder.id,
                        Reminder.status == "scheduled",
                        Reminder.remind_at == reminder.remind_at,
                        Reminder.remind_at <= now,
                    )
                    .values(
                        status=next_status,
                        remind_at=next_at or reminder.remind_at,
                        notification_generation=next_generation,
                        occurrence_count=next_occurrence_count,
                        updated_at=now,
                    )
                    .execution_options(synchronize_session=False)
                )
                if updated.rowcount != 1:
                    continue
                preference_result = await db.execute(
                    select(NotificationPreference).where(
                        NotificationPreference.owner_user_id == reminder.owner_user_id
                    )
                )
                preferences = preference_result.scalar_one_or_none()
                try:
                    enabled_channels = set(
                        json.loads(preferences.enabled_channels)
                        if preferences
                        else ["in_app", "desktop"]
                    )
                except (TypeError, json.JSONDecodeError):
                    logger.error("Invalid notification channel preferences for owner %s", reminder.owner_user_id)
                    enabled_channels = {"in_app"}
                quiet_until = quiet_hours_end(
                    now,
                    preferences.timezone if preferences else reminder.timezone,
                    preferences.quiet_hours_start if preferences else None,
                    preferences.quiet_hours_end if preferences else None,
                )
                db.add(ReminderNotification(
                    reminder_id=reminder.id,
                    owner_user_id=reminder.owner_user_id,
                    generation=next_generation,
                    occurrence_number=reminder.occurrence_count + 1,
                    missed_count=notification_missed_count,
                    title=reminder.title,
                    details=reminder.details,
                    priority=preferences.priority if preferences else "normal",
                    status="unread",
                    delivered_at=now,
                ))
                await db.flush()
                notification = (
                    await db.execute(
                        select(ReminderNotification).where(
                            ReminderNotification.reminder_id == reminder.id,
                            ReminderNotification.generation == next_generation,
                        )
                    )
                ).scalar_one()
                for channel in CHANNELS:
                    active = channel in enabled_channels
                    db.add(NotificationDelivery(
                        notification_id=notification.id,
                        owner_user_id=reminder.owner_user_id,
                        channel=channel,
                        status=(
                            "delivered" if channel == "in_app"
                            else "pending" if active
                            else "disabled"
                        ),
                        next_attempt_at=(
                            quiet_until if channel != "in_app" and active
                            else now if channel == "in_app"
                            else None
                        ),
                        delivered_at=now if channel == "in_app" else None,
                    ))
                delivered += 1
            await db.commit()
            return delivered

    async def _loop(self) -> None:
        await self._recover_interrupted_runs()
        while not self._stopping:
            try:
                await self._deliver_due_reminders()
                await self._recover_desktop_deliveries()
                await self._resume_snoozed_notifications()
                await self._process_email_deliveries()
                await self._resume_recoverable_runs()
                await self._run_due_workflows()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Workflow scheduler cycle failed")
            await asyncio.sleep(self.interval_seconds)

    async def _recover_desktop_deliveries(self) -> None:
        now = datetime.now(timezone.utc)
        async with async_session_factory() as db:
            await db.execute(
                update(NotificationDelivery)
                .where(
                    NotificationDelivery.channel == "desktop",
                    NotificationDelivery.status == "delivering",
                    NotificationDelivery.lease_expires_at <= now,
                )
                .values(
                    status="pending",
                    next_attempt_at=now,
                    lease_expires_at=None,
                    last_error="Desktop delivery acknowledgement timed out",
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            exhausted = await db.execute(
                update(NotificationDelivery)
                .where(
                    NotificationDelivery.channel == "desktop",
                    NotificationDelivery.status == "pending",
                    NotificationDelivery.attempt_count >= DESKTOP_DELIVERY_MAX_ATTEMPTS,
                    NotificationDelivery.lease_expires_at.is_(None),
                )
                .values(
                    status="failed",
                    next_attempt_at=None,
                    last_error="Desktop delivery failed after three attempts",
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if exhausted.rowcount:
                logger.warning("Marked %s desktop reminder deliveries as failed", exhausted.rowcount)
            await db.commit()

    async def _resume_snoozed_notifications(self) -> int:
        now = datetime.now(timezone.utc)
        async with async_session_factory() as db:
            result = await db.execute(
                select(ReminderNotification)
                .where(
                    ReminderNotification.status == "snoozed",
                    ReminderNotification.snoozed_until <= now,
                )
                .order_by(ReminderNotification.snoozed_until)
                .limit(100)
            )
            count = 0
            for notification in result.scalars().all():
                changed = await db.execute(
                    update(ReminderNotification)
                    .where(
                        ReminderNotification.id == notification.id,
                        ReminderNotification.status == "snoozed",
                        ReminderNotification.snoozed_until <= now,
                    )
                    .values(
                        status="unread",
                        delivered_at=now,
                        snoozed_until=None,
                    )
                    .execution_options(synchronize_session=False)
                )
                if changed.rowcount != 1:
                    continue
                await db.execute(
                    update(NotificationDelivery)
                    .where(
                        NotificationDelivery.notification_id == notification.id,
                        NotificationDelivery.channel == "desktop",
                        NotificationDelivery.status == "pending",
                    )
                    .values(next_attempt_at=now, updated_at=now)
                )
                await db.execute(
                    update(NotificationDelivery)
                    .where(
                        NotificationDelivery.notification_id == notification.id,
                        NotificationDelivery.channel == "email",
                        NotificationDelivery.status == "cancelled",
                        NotificationDelivery.last_error == "Snoozed by user",
                    )
                    .values(
                        status="pending",
                        attempt_count=0,
                        approval_id=None,
                        next_attempt_at=now,
                        last_error=None,
                        updated_at=now,
                    )
                )
                count += 1
            await db.commit()
            return count

    async def _process_email_deliveries(self) -> None:
        now = datetime.now(timezone.utc)
        async with async_session_factory() as db:
            await db.execute(
                update(NotificationDelivery)
                .where(
                    NotificationDelivery.channel == "email",
                    NotificationDelivery.status == "sending",
                    NotificationDelivery.lease_expires_at <= now,
                )
                .values(
                    status="uncertain",
                    lease_expires_at=None,
                    last_error="Email send outcome is unknown after scheduler recovery",
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            result = await db.execute(
                select(NotificationDelivery)
                .where(
                    NotificationDelivery.channel == "email",
                    NotificationDelivery.status.in_(["pending", "awaiting_approval"]),
                    (NotificationDelivery.next_attempt_at.is_(None))
                    | (NotificationDelivery.next_attempt_at <= now),
                )
                .order_by(NotificationDelivery.created_at)
                .limit(50)
            )
            deliveries = list(result.scalars().all())
            for delivery in deliveries:
                preference_result = await db.execute(
                    select(NotificationPreference).where(
                        NotificationPreference.owner_user_id == delivery.owner_user_id
                    )
                )
                preferences = preference_result.scalar_one_or_none()
                try:
                    enabled_channels = set(
                        json.loads(preferences.enabled_channels)
                        if preferences
                        else ["in_app", "desktop"]
                    )
                except (TypeError, json.JSONDecodeError):
                    enabled_channels = {"in_app"}
                if "email" not in enabled_channels:
                    delivery.status = "disabled"
                    delivery.next_attempt_at = None
                    continue
                notification_result = await db.execute(
                    select(ReminderNotification).where(
                        ReminderNotification.id == delivery.notification_id,
                        ReminderNotification.owner_user_id == delivery.owner_user_id,
                    )
                )
                notification = notification_result.scalar_one_or_none()
                if notification is None or notification.status in {"completed", "snoozed"}:
                    delivery.status = "cancelled"
                    delivery.next_attempt_at = None
                    continue
                account_result = await db.execute(
                    select(ConnectedAccount).where(ConnectedAccount.provider == "google")
                )
                account = account_result.scalar_one_or_none()
                try:
                    granted_scopes = json.loads(account.scopes or "[]") if account else []
                except json.JSONDecodeError:
                    granted_scopes = []
                if (
                    account is None
                    or account.status != "connected"
                    or "https://www.googleapis.com/auth/gmail.send" not in granted_scopes
                    or not account.account_label
                ):
                    delivery.status = "failed"
                    delivery.last_error = "Connected Gmail send permission is unavailable"
                    delivery.next_attempt_at = None
                    continue

                subject = f"JARVIS reminder: {notification.title}"[:998]
                body = notification.details or f"Reminder: {notification.title}"
                parameters = {"to": account.account_label, "subject": subject, "body": body}
                if delivery.status == "pending":
                    approval_claim = await db.execute(
                        update(NotificationDelivery)
                        .where(
                            NotificationDelivery.id == delivery.id,
                            NotificationDelivery.status == "pending",
                        )
                        .values(status="preparing_approval", updated_at=now)
                        .execution_options(synchronize_session=False)
                    )
                    if approval_claim.rowcount != 1:
                        continue
                    approval = ApprovalRequest(
                        owner_user_id=delivery.owner_user_id,
                        action_category=3,
                        action_name="gmail.send",
                        summary=f"Send reminder email to {account.account_label}: {notification.title}",
                        parameters=canonical_parameters(parameters),
                    )
                    db.add(approval)
                    await db.flush()
                    delivery.approval_id = approval.id
                    delivery.status = "awaiting_approval"
                    delivery.next_attempt_at = None
                    await audit_tool_execution(
                        db,
                        "gmail.send",
                        {"notification_id": notification.id},
                        "Approval requested for reminder email",
                        "pending",
                    )
                    await db.commit()
                    continue

                approval_result = await db.execute(
                    select(ApprovalRequest).where(
                        ApprovalRequest.id == delivery.approval_id,
                        ApprovalRequest.owner_user_id == delivery.owner_user_id,
                    )
                )
                approval = approval_result.scalar_one_or_none()
                if approval is None:
                    delivery.status = "failed"
                    delivery.last_error = "Reminder email approval was not found"
                    await db.commit()
                    continue
                if approval.status in {"rejected", "expired", "consumed"}:
                    delivery.status = "failed"
                    delivery.last_error = f"Reminder email approval is {approval.status}"
                    await db.commit()
                    continue
                approval_expires_at = approval.expires_at
                if approval_expires_at is not None and approval_expires_at.tzinfo is None:
                    approval_expires_at = approval_expires_at.replace(tzinfo=timezone.utc)
                if approval_expires_at is None or approval_expires_at <= now:
                    delivery.status = "failed"
                    delivery.last_error = "Reminder email approval expired before it was granted"
                    await db.commit()
                    continue
                if approval.status != "approved":
                    continue

                claimed = await db.execute(
                    update(NotificationDelivery)
                    .where(
                        NotificationDelivery.id == delivery.id,
                        NotificationDelivery.status == "awaiting_approval",
                    )
                    .values(
                        status="sending",
                        attempt_count=NotificationDelivery.attempt_count + 1,
                        lease_expires_at=now + timedelta(seconds=90),
                        updated_at=now,
                    )
                    .execution_options(synchronize_session=False)
                )
                if claimed.rowcount != 1:
                    continue
                await db.commit()
                await db.refresh(delivery)
                await db.refresh(notification)
                if notification.status in {"completed", "snoozed"}:
                    delivery.status = "cancelled"
                    delivery.lease_expires_at = None
                    delivery.next_attempt_at = None
                    await db.commit()
                    continue
                try:
                    await require_approved_action(
                        db,
                        delivery.owner_user_id,
                        delivery.approval_id,
                        "gmail.send",
                        f"Send reminder email to {account.account_label}: {notification.title}",
                        parameters,
                    )
                    from app.api.google import _access_token, _encoded_email

                    token = await _access_token(db)
                    encoded = _encoded_email(account.account_label, subject, body)
                    async with httpx.AsyncClient(timeout=20) as client:
                        response = await client.post(
                            "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                            headers={"Authorization": f"Bearer {token}"},
                            json={"raw": encoded},
                        )
                    if response.status_code >= 500:
                        delivery.status = "uncertain"
                        delivery.last_error = "Gmail returned a server error; automatic retry is disabled"
                    elif response.status_code >= 400:
                        delivery.status = "failed"
                        delivery.last_error = f"Gmail rejected the message (HTTP {response.status_code})"
                    else:
                        message_id = response.json().get("id")
                        if not message_id:
                            delivery.status = "uncertain"
                            delivery.last_error = "Gmail did not confirm the sent message ID"
                        else:
                            delivery.status = "delivered"
                            delivery.provider_message_id = message_id
                            delivery.delivered_at = datetime.now(timezone.utc)
                            delivery.last_error = None
                    delivery.lease_expires_at = None
                    await audit_tool_execution(
                        db,
                        "gmail.reminder.send",
                        {"notification_id": notification.id},
                        "Reminder email delivery " + delivery.status,
                        delivery.status,
                    )
                    await db.commit()
                except (httpx.TimeoutException, httpx.TransportError):
                    delivery.status = "uncertain"
                    delivery.last_error = "Gmail send outcome is unknown; automatic retry is disabled"
                    delivery.lease_expires_at = None
                    await db.commit()
                except HTTPException as exc:
                    delivery.status = "failed"
                    delivery.last_error = exc.detail[:300]
                    delivery.lease_expires_at = None
                    await db.commit()

    async def _resume_recoverable_runs(self) -> None:
        async with async_session_factory() as db:
            result = await db.execute(
                select(WorkflowRun)
                .where(WorkflowRun.status.in_(["recovery_pending", "awaiting_approval"]))
                .where(WorkflowRun.cancellation_requested.is_(False))
            )
            runs = list(result.scalars().all())
            for run in runs:
                workflow_result = await db.execute(
                    select(Workflow).where(Workflow.id == run.workflow_id)
                )
                workflow = workflow_result.scalar_one_or_none()
                if workflow is None or workflow.cancelled_at:
                    run.status = "cancelled"
                    run.completed_at = datetime.now(timezone.utc)
                    continue
                try:
                    await execute_workflow_run(db, workflow, run, is_recovery=True)
                    await audit_tool_execution(
                        db,
                        "workflow.recovery",
                        {"workflow_id": workflow.id, "run_id": run.id},
                        run.result or run.error or "",
                        run.status,
                    )
                    await db.commit()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Workflow recovery failed for run %s", run.id)

    async def _run_due_workflows(self) -> None:
        now = datetime.now(timezone.utc)
        async with async_session_factory() as db:
            result = await db.execute(
                select(Workflow)
                .where(Workflow.enabled.is_(True))
                .where(Workflow.schedule_seconds.is_not(None))
                .where(Workflow.next_run_at.is_not(None))
                .where(Workflow.next_run_at <= now)
            )
            workflows = list(result.scalars().all())
            for workflow in workflows:
                if workflow.cancelled_at:
                    continue
                run = WorkflowRun(
                    workflow_id=workflow.id,
                    owner_user_id="local-user",
                    status="pending",
                    progress=0,
                    started_at=now,
                    timeout_seconds=workflow.timeout_seconds,
                )
                db.add(run)
                workflow.retry_count += 1
                workflow.next_run_at = now + timedelta(seconds=workflow.schedule_seconds or 60)
                await db.commit()
                try:
                    await execute_workflow_run(db, workflow, run)
                    await audit_tool_execution(
                        db,
                        "workflow.scheduled.run",
                        {"workflow_id": workflow.id, "run_id": run.id},
                        run.result or run.error or "",
                        run.status,
                    )
                    await db.commit()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Scheduled workflow failed for workflow %s", workflow.id)


workflow_scheduler = WorkflowScheduler()
