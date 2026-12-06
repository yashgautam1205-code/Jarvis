import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.database import async_session_factory
from app.core.workflow_scheduler import workflow_scheduler
from app.memory.models import (
    ConnectedAccount,
    NotificationDelivery,
    ReminderNotification,
)


@pytest.mark.asyncio
async def test_desktop_delivery_is_claimed_acknowledged_and_authentication_is_required(
    client, anonymous_client
):
    preference = await client.put(
        "/api/notification-preferences",
        json={"enabled_channels": ["in_app", "desktop"], "timezone": "UTC"},
    )
    assert preference.status_code == 200
    reminder = await client.post(
        "/api/reminders",
        json={
            "title": "Desktop retry test",
            "remind_at": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        },
    )
    assert reminder.status_code == 201
    reminder_id = reminder.json()["id"]
    await workflow_scheduler._deliver_due_reminders()

    claimed = await client.post("/api/notifications/desktop/claim")
    assert claimed.status_code == 200
    notification = (await _notifications_for(reminder_id))[0]
    target = next(item for item in claimed.json() if item["notification_id"] == notification.id)
    ack = await client.post(
        f"/api/notifications/desktop/{target['delivery_id']}/ack",
        json={"success": True},
    )
    assert ack.status_code == 200
    assert ack.json()["status"] == "delivered"
    assert (await anonymous_client.post("/api/notifications/desktop/claim")).status_code == 401


@pytest.mark.asyncio
async def test_desktop_delivery_retries_are_bounded_and_manual_retry_is_available(client):
    reminder = await client.post(
        "/api/reminders",
        json={
            "title": "Desktop retry bounded",
            "remind_at": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        },
    )
    assert reminder.status_code == 201
    reminder_id = reminder.json()["id"]
    preference = await client.put(
        "/api/notification-preferences",
        json={"enabled_channels": ["in_app", "desktop"], "timezone": "UTC"},
    )
    assert preference.status_code == 200
    await workflow_scheduler._deliver_due_reminders()
    notification = (await _notifications_for(reminder_id))[0]

    for attempt in range(3):
        claimed = await client.post("/api/notifications/desktop/claim")
        target = next(item for item in claimed.json() if item["notification_id"] == notification.id)
        ack = await client.post(
            f"/api/notifications/desktop/{target['delivery_id']}/ack",
            json={"success": False, "error": "Mock operating-system rejection"},
        )
        assert ack.status_code == 200
        if attempt < 2:
            async with async_session_factory() as db:
                delivery = await db.get(NotificationDelivery, target["delivery_id"])
                delivery.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                await db.commit()
    assert ack.json()["status"] == "failed"
    retry = await client.post(f"/api/notifications/{notification.id}/retry-desktop")
    assert retry.status_code == 200
    assert retry.json()["status"] == "pending"


async def _notifications_for(reminder_id: str) -> list[ReminderNotification]:
    async with async_session_factory() as db:
        result = await db.execute(
            select(ReminderNotification).where(
                ReminderNotification.reminder_id == reminder_id
            )
        )
        return list(result.scalars().all())


@pytest.mark.asyncio
async def test_reminder_email_requires_google_authorization_and_explicit_approval(
    client, httpx_mock, monkeypatch
):
    async with async_session_factory() as db:
        await db.execute(delete(ConnectedAccount).where(ConnectedAccount.provider == "google"))
        db.add(ConnectedAccount(
            provider="google",
            account_label="owner@example.com",
            status="connected",
            scopes=json.dumps(["https://www.googleapis.com/auth/gmail.send"]),
            encrypted_credentials="mock-encrypted",
        ))
        await db.commit()

    preferences = await client.put(
        "/api/notification-preferences",
        json={
            "enabled_channels": ["in_app", "email"],
            "timezone": "UTC",
        },
    )
    assert preferences.status_code == 200

    reminder = await client.post(
        "/api/reminders",
        json={
            "title": "Private appointment",
            "details": "A message that needs explicit approval.",
            "remind_at": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        },
    )
    assert reminder.status_code == 201
    reminder_id = reminder.json()["id"]
    await workflow_scheduler._deliver_due_reminders()
    await workflow_scheduler._process_email_deliveries()

    async with async_session_factory() as db:
        notification = (
            await db.execute(
                select(ReminderNotification).where(
                    ReminderNotification.reminder_id == reminder_id
                )
            )
        ).scalar_one()
        email_delivery = (
            await db.execute(
                select(NotificationDelivery).where(
                    NotificationDelivery.notification_id == notification.id,
                    NotificationDelivery.channel == "email",
                )
            )
        ).scalar_one()
        assert email_delivery.status == "awaiting_approval"
        approval_id = email_delivery.approval_id
    assert httpx_mock.get_requests() == []

    resolved = await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )
    assert resolved.status_code == 200

    async def access_token(_db):
        return "mock-google-access-token"

    monkeypatch.setattr("app.api.google._access_token", access_token)
    httpx_mock.add_response(
        method="POST",
        url="https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
        json={"id": "mock-sent-message-id"},
    )
    await workflow_scheduler._process_email_deliveries()

    async with async_session_factory() as db:
        email_delivery = await db.get(NotificationDelivery, email_delivery.id)
        assert email_delivery.status == "delivered"
        assert email_delivery.provider_message_id == "mock-sent-message-id"
        assert email_delivery.attempt_count == 1
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_ambiguous_gmail_timeout_is_not_automatically_retried(
    client, httpx_mock, monkeypatch
):
    async with async_session_factory() as db:
        await db.execute(delete(ConnectedAccount).where(ConnectedAccount.provider == "google"))
        db.add(ConnectedAccount(
            provider="google",
            account_label="owner@example.com",
            status="connected",
            scopes=json.dumps(["https://www.googleapis.com/auth/gmail.send"]),
            encrypted_credentials="mock-encrypted",
        ))
        await db.commit()
    preference = await client.put(
        "/api/notification-preferences",
        json={"enabled_channels": ["in_app", "email"], "timezone": "UTC"},
    )
    assert preference.status_code == 200

    reminder = await client.post(
        "/api/reminders",
        json={
            "title": "Timeout appointment",
            "remind_at": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        },
    )
    await workflow_scheduler._deliver_due_reminders()
    await workflow_scheduler._process_email_deliveries()
    async with async_session_factory() as db:
        notification = (
            await db.execute(
                select(ReminderNotification).where(
                    ReminderNotification.reminder_id == reminder.json()["id"]
                )
            )
        ).scalar_one()
        delivery = (
            await db.execute(
                select(NotificationDelivery).where(
                    NotificationDelivery.notification_id == notification.id,
                    NotificationDelivery.channel == "email",
                )
            )
        ).scalar_one()
        approval_id = delivery.approval_id
    assert (await client.post(
        f"/api/approvals/{approval_id}/resolve",
        json={"decision": "approved"},
    )).status_code == 200

    async def access_token(_db):
        return "mock-google-access-token"

    monkeypatch.setattr("app.api.google._access_token", access_token)
    httpx_mock.add_exception(
        httpx.TimeoutException("simulated timeout"),
        url="https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
    )
    await workflow_scheduler._process_email_deliveries()
    async with async_session_factory() as db:
        delivery = await db.get(NotificationDelivery, delivery.id)
        assert delivery.status == "uncertain"
    retry = await client.post(f"/api/notifications/{notification.id}/retry-email")
    assert retry.status_code == 409
