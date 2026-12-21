"""Tests for Google Gmail OAuth 2.0 connector, token refresh, and live Gmail polling."""

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from httpx import AsyncClient

from agents.bus import InMemoryEventBus
from agents.email_monitor import EmailMonitorAgent
from agents.events import CHANNEL_INVOICE_RECEIVED, CHANNEL_ORDER_FAILED
from app.config import Settings, get_settings
from app.main import app
from app.models import ConnectedMailbox, ProcessedEmail
from app.schemas import EmailTriageResult
from app.services.gmail_client import (
    GMAIL_SCOPES,
    GmailAuthError,
    get_gmail_http_client,
    get_valid_access_token,
)
from scripts.generate_samples import generate_all


@pytest.mark.asyncio
async def test_gmail_oauth_login_callback_and_mailbox_management(
    api_client: AsyncClient,
) -> None:
    test_settings = Settings(
        google_client_id="google-cid-123",
        google_client_secret="google-csec-456",
        google_redirect_uri="http://localhost:8000/api/auth/gmail/callback",
        redis_url="redis://127.0.0.1:63999/0",  # unreachable -> cookie CSRF fallback
    )

    def _mock_google_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com" and request.url.path == "/token":
            return httpx.Response(
                200,
                json={
                    "access_token": "ya29.initial-access",
                    "refresh_token": "1//initial-refresh",
                    "expires_in": 3600,
                },
            )
        if request.url.host == "www.googleapis.com" and request.url.path == "/oauth2/v2/userinfo":
            return httpx.Response(
                200,
                json={
                    "email": "orders.desk@gmail.com",
                    "name": "Orders Desk",
                },
            )
        return httpx.Response(404, json={"error": "unexpected path"})

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(_mock_google_handler))

    async def _override_http():
        yield mock_http

    app.dependency_overrides[get_settings] = lambda: test_settings
    app.dependency_overrides[get_gmail_http_client] = _override_http

    try:
        # 1. Login redirects to Google OAuth consent with required scopes & offline access
        login_resp = await api_client.get("/api/auth/gmail/login", follow_redirects=False)
        assert login_resp.status_code == 302
        location = login_resp.headers["location"]
        parsed = urlparse(location)
        assert parsed.netloc == "accounts.google.com"
        assert parsed.path == "/o/oauth2/v2/auth"
        qs = parse_qs(parsed.query)
        assert qs["client_id"] == ["google-cid-123"]
        assert qs["access_type"] == ["offline"]
        assert qs["prompt"] == ["consent select_account"]
        assert qs["scope"] == [GMAIL_SCOPES]
        state_token = qs["state"][0]

        # 2. Invalid CSRF state is rejected
        bad_cb = await api_client.get(
            "/api/auth/gmail/callback",
            params={"code": "auth-code-1", "state": "wrong-state"},
            follow_redirects=False,
        )
        assert bad_cb.status_code == 400

        # 3. Valid callback exchanges code, fetches userinfo, upserts mailbox, redirects to /dashboard
        cb_resp = await api_client.get(
            "/api/auth/gmail/callback",
            params={"code": "auth-code-1", "state": state_token},
            cookies={"gmail_oauth_state": state_token},
            follow_redirects=False,
        )
        assert cb_resp.status_code == 302
        assert "/dashboard/?connected=true&email=orders.desk%40gmail.com" in cb_resp.headers["location"]

        # 4. List mailboxes omits tokens
        list_resp = await api_client.get("/api/mailboxes")
        assert list_resp.status_code == 200
        mailboxes = list_resp.json()
        assert len(mailboxes) == 1
        mb = mailboxes[0]
        assert mb["email_address"] == "orders.desk@gmail.com"
        assert mb["display_name"] == "Orders Desk"
        assert mb["is_active"] is True
        assert "access_token" not in mb
        assert "refresh_token" not in mb

        # 5. Toggle pause/resume & delete
        mb_id = mb["mailbox_id"]
        toggled = await api_client.post(f"/api/mailboxes/{mb_id}/toggle")
        assert toggled.status_code == 200
        assert toggled.json()["is_active"] is False

        deleted = await api_client.delete(f"/api/mailboxes/{mb_id}")
        assert deleted.status_code == 200
        assert (await api_client.get("/api/mailboxes")).json() == []
    finally:
        await mock_http.aclose()
        app.dependency_overrides.pop(get_settings, None)
        app.dependency_overrides.pop(get_gmail_http_client, None)


@pytest.mark.asyncio
async def test_gmail_token_refresh_preserves_refresh_token_and_revocation_guard(
    db_session_factory,
) -> None:
    cfg = Settings(
        google_client_id="cid",
        google_client_secret="csec",
    )

    async with db_session_factory() as db:
        mb = ConnectedMailbox(
            email_address="refresh-gmail@gmail.com",
            display_name="Gmail Refresh",
            access_token="old-token",
            refresh_token="1//persistent-refresh",
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
            is_active=True,
        )
        db.add(mb)
        await db.commit()
        await db.refresh(mb)

        # 1. Expired token refreshes via oauth2.googleapis.com/token (without returning new refresh_token)
        def _refresh_ok(_: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "access_token": "ya29.fresh-token",
                    "expires_in": 3600,
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(_refresh_ok)) as client:
            tok = await get_valid_access_token(db, mb, http_client=client, settings=cfg)
            assert tok == "ya29.fresh-token"
            assert mb.refresh_token == "1//persistent-refresh"
            assert mb.is_active is True

        # 2. Force expiry again & simulate 7-day test token expiration / revocation -> disables mailbox
        mb.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        await db.commit()

        def _refresh_revoked(_: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"error": "invalid_grant"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_refresh_revoked)) as client:
            with pytest.raises(GmailAuthError):
                await get_valid_access_token(db, mb, http_client=client, settings=cfg)
            assert mb.is_active is False


@pytest.mark.asyncio
async def test_live_gmail_polling_docling_and_deduplication(
    db_session_factory, tmp_path: Path
) -> None:
    sample_dir = tmp_path / "samples"
    generate_all(sample_dir)
    pdf_urlsafe_b64 = base64.urlsafe_b64encode(
        (sample_dir / "invoice_01_stocked.pdf").read_bytes()
    ).decode()

    async with db_session_factory() as db:
        db.add(
            ConnectedMailbox(
                email_address="ap-inbox@gmail.com",
                display_name="AP Gmail",
                access_token="ya29.valid-token",
                refresh_token="1//ref-token",
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                is_active=True,
            )
        )
        await db.commit()

    def _gmail_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/gmail/v1/users/me/messages":
            assert request.url.params.get("q") == "is:unread"
            return httpx.Response(
                200,
                json={
                    "messages": [
                        {"id": "gmail-msg-pdf-001"},
                        {"id": "gmail-msg-noatt-002"},
                    ]
                },
            )
        if path == "/gmail/v1/users/me/messages/gmail-msg-pdf-001":
            return httpx.Response(
                200,
                json={
                    "id": "gmail-msg-pdf-001",
                    "payload": {
                        "headers": [
                            {"name": "From", "value": "orders@apexwellness-demo.com"},
                            {"name": "Subject", "value": "PO INV-2026-1001"},
                        ],
                        "parts": [
                            {
                                "mimeType": "multipart/alternative",
                                "parts": [{"mimeType": "text/plain", "body": {"data": ""}}],
                            },
                            {
                                "filename": "invoice_01_stocked.pdf",
                                "body": {"attachmentId": "att-xyz-123"},
                            },
                        ],
                    },
                },
            )
        if path == "/gmail/v1/users/me/messages/gmail-msg-pdf-001/attachments/att-xyz-123":
            return httpx.Response(200, json={"data": pdf_urlsafe_b64})
        if path == "/gmail/v1/users/me/messages/gmail-msg-noatt-002":
            return httpx.Response(
                200,
                json={
                    "id": "gmail-msg-noatt-002",
                    "payload": {
                        "headers": [
                            {"name": "From", "value": "help@demo.com"},
                            {"name": "Subject", "value": "Question without PDF"},
                        ],
                        "parts": [{"mimeType": "text/plain", "body": {"data": ""}}],
                    },
                },
            )
        return httpx.Response(404)

    bus = InMemoryEventBus()
    received_events: list[tuple[str, str]] = []

    async def _capture():
        async for ch, data in bus.psubscribe("events:*"):
            received_events.append((ch, data))

    listener = asyncio.create_task(_capture())
    await asyncio.sleep(0.05)

    async def _triage_all_process(**_):
        return EmailTriageResult(category="PROCESS", is_rush=False, reason="Order processing")

    monitor = EmailMonitorAgent(bus=bus, triage_fn=_triage_all_process)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_gmail_handler)) as client:
            first_pass = await monitor.poll_connected_mailboxes_once(
                session_factory=db_session_factory, http_client=client
            )
            assert first_pass == [CHANNEL_INVOICE_RECEIVED, CHANNEL_ORDER_FAILED]

            # Second pass must skip both via processed_emails
            second_pass = await monitor.poll_connected_mailboxes_once(
                session_factory=db_session_factory, http_client=client
            )
            assert second_pass == []

        await asyncio.sleep(0.05)
        assert len(received_events) == 2

        ch0, data0 = received_events[0]
        assert ch0 == CHANNEL_INVOICE_RECEIVED
        payload0 = json.loads(data0)
        assert payload0["email_id"] == "gmail-msg-pdf-001"
        assert payload0["sender"] == "orders@apexwellness-demo.com"
        assert "INV-2026-1001" in payload0["markdown_content"]
        assert "501001" in payload0["markdown_content"]

        ch1, data1 = received_events[1]
        assert ch1 == CHANNEL_ORDER_FAILED
        payload1 = json.loads(data1)
        assert payload1["processing_status"] == "FAILED_VALIDATION"
        assert payload1["reason"] == "No valid invoice attachment found in email"

        async with db_session_factory() as db:
            assert await db.get(ProcessedEmail, "gmail-msg-pdf-001") is not None
            assert await db.get(ProcessedEmail, "gmail-msg-noatt-002") is not None
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
        await bus.close()
