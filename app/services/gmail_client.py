"""Google Gmail OAuth 2.0 token management and automatic refresh utilities."""

from collections.abc import AsyncGenerator
from datetime import datetime, timedelta, timezone
import logging

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.models import ConnectedMailbox

logger = logging.getLogger(__name__)

GMAIL_SCOPES = "openid email profile https://www.googleapis.com/auth/gmail.readonly"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
GMAIL_API_BASE_URL = "https://gmail.googleapis.com/gmail/v1"


class GmailAuthError(RuntimeError):
    """Raised when a Gmail OAuth token cannot be refreshed or consent was revoked."""


def ensure_utc(dt: datetime) -> datetime:
    """Normalize naive datetimes (e.g. from SQLite) to UTC-aware datetimes."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def get_gmail_http_client() -> AsyncGenerator[httpx.AsyncClient, None]:
    """FastAPI dependency yielding an async HTTP client for Google OAuth / Gmail API calls."""
    async with httpx.AsyncClient(timeout=20.0) as client:
        yield client


async def get_valid_access_token(
    db: AsyncSession,
    mailbox: ConnectedMailbox,
    *,
    http_client: httpx.AsyncClient | None = None,
    settings: Settings | None = None,
) -> str:
    """Return a valid Google access token, refreshing automatically if expired or expiring soon.

    If refresh fails (e.g. 7-day testing refresh token expired or consent revoked),
    marks `mailbox.is_active = False`, commits, and logs a clear reconnect prompt
    so the worker continues polling other mailboxes without crash-looping.
    """
    cfg = settings or get_settings()
    now_utc = datetime.now(timezone.utc)
    expires_at = ensure_utc(mailbox.expires_at)

    if expires_at > now_utc + timedelta(minutes=2):
        return mailbox.access_token

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=20.0)

    try:
        resp = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": cfg.effective_google_client_id,
                "client_secret": cfg.effective_google_client_secret,
                "grant_type": "refresh_token",
                "refresh_token": mailbox.refresh_token,
            },
        )
        resp.raise_for_status()
        payload = resp.json()
        new_access = payload.get("access_token")
        if not new_access:
            raise ValueError("Google token response did not contain access_token")

        expires_in = int(payload.get("expires_in", 3600))
        mailbox.access_token = str(new_access)
        if payload.get("refresh_token"):
            mailbox.refresh_token = str(payload["refresh_token"])
        mailbox.expires_at = now_utc + timedelta(seconds=max(60, expires_in - 60))
        await db.commit()
        logger.info("Refreshed Gmail OAuth token for %s", mailbox.email_address)
        return mailbox.access_token
    except Exception as exc:
        logger.warning(
            "Gmail token refresh failed for %s (%s). Please reconnect this mailbox from the dashboard (/dashboard).",
            mailbox.email_address,
            exc,
        )
        mailbox.is_active = False
        await db.commit()
        raise GmailAuthError(
            f"Gmail token refresh failed for {mailbox.email_address}; reconnect from dashboard: {exc}"
        ) from exc
    finally:
        if owns_client:
            await client.aclose()
