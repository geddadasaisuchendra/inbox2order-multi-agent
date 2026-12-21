"""Google Gmail OAuth 2.0 Delegated Connector & Mailbox Management API."""

from datetime import datetime, timedelta, timezone
import logging
import secrets
from urllib.parse import quote, urlencode

import httpx
import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.database import get_db
from app.models import ConnectedMailbox
from app.schemas import ConnectedMailboxOut
from app.services.gmail_client import (
    GMAIL_SCOPES,
    GOOGLE_AUTH_URL,
    GOOGLE_TOKEN_URL,
    GOOGLE_USERINFO_URL,
    get_gmail_http_client,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["Gmail OAuth & Mailboxes"])

OAUTH_STATE_COOKIE = "gmail_oauth_state"
OAUTH_STATE_TTL_SECONDS = 600


async def _store_oauth_state_redis(redis_url: str, state: str) -> bool:
    """Attempt to store short-lived OAuth CSRF state in Redis (returns False if unreachable)."""
    client = aioredis.from_url(redis_url, decode_responses=True)
    try:
        await client.set(f"oauth_state:{state}", "1", ex=OAUTH_STATE_TTL_SECONDS)
        return True
    except Exception as exc:
        logger.debug("Redis unavailable for OAuth state storage (%s); relying on HttpOnly cookie", exc)
        return False
    finally:
        await client.aclose()


async def _consume_oauth_state_redis(redis_url: str, state: str) -> bool | None:
    """Consume OAuth CSRF state from Redis; returns None if Redis is unreachable."""
    client = aioredis.from_url(redis_url, decode_responses=True)
    try:
        key = f"oauth_state:{state}"
        val = await client.get(key)
        if val:
            await client.delete(key)
            return True
        return False
    except Exception:
        return None
    finally:
        await client.aclose()


@router.get("/auth/gmail/login")
async def gmail_oauth_login(
    settings: Settings = Depends(get_settings),
) -> RedirectResponse:
    """Initiate Google OAuth 2.0 Authorization Code Flow (gmail.readonly)."""
    client_id = settings.effective_google_client_id
    if not client_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GOOGLE_CLIENT_ID is not configured in .env",
        )

    state = secrets.token_urlsafe(32)
    await _store_oauth_state_redis(settings.redis_url, state)

    params = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": settings.google_redirect_uri,
            "response_type": "code",
            "scope": GMAIL_SCOPES,
            "access_type": "offline",
            "prompt": "consent select_account",
            "state": state,
        }
    )
    authorize_url = f"{GOOGLE_AUTH_URL}?{params}"
    response = RedirectResponse(url=authorize_url, status_code=status.HTTP_302_FOUND)
    response.set_cookie(
        key=OAUTH_STATE_COOKIE,
        value=state,
        max_age=OAUTH_STATE_TTL_SECONDS,
        httponly=True,
        samesite="lax",
    )
    return response


@router.get("/auth/gmail/callback")
async def gmail_oauth_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    http_client: httpx.AsyncClient = Depends(get_gmail_http_client),
    settings: Settings = Depends(get_settings),
) -> RedirectResponse:
    """Validate CSRF state, exchange auth code for Google tokens, and upsert ConnectedMailbox."""
    if error:
        return RedirectResponse(
            url=f"/dashboard/?gmail_error={quote(error)}",
            status_code=status.HTTP_302_FOUND,
        )

    if not code or not state:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing authorization code or state parameter",
        )

    cookie_state = request.cookies.get(OAUTH_STATE_COOKIE)
    redis_valid = await _consume_oauth_state_redis(settings.redis_url, state)
    cookie_valid = bool(cookie_state) and secrets.compare_digest(cookie_state, state)

    if not cookie_valid and redis_valid is not True:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired OAuth CSRF state",
        )

    token_resp = await http_client.post(
        GOOGLE_TOKEN_URL,
        data={
            "client_id": settings.effective_google_client_id,
            "client_secret": settings.effective_google_client_secret,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.google_redirect_uri,
        },
    )
    if token_resp.status_code >= 400:
        logger.error("Google token exchange failed: %s", token_resp.text)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Google token exchange failed: {token_resp.text}",
        )

    token_data = token_resp.json()
    access_token = token_data.get("access_token")
    refresh_token = token_data.get("refresh_token")
    if not access_token:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Google token response missing access_token",
        )

    userinfo_resp = await http_client.get(
        GOOGLE_USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if userinfo_resp.status_code >= 400:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Google userinfo lookup failed: {userinfo_resp.text}",
        )

    userinfo = userinfo_resp.json()
    email_address = (userinfo.get("email") or "").strip()
    display_name = (userinfo.get("name") or "").strip() or None
    if not email_address:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Google userinfo response did not return email",
        )

    expires_in = int(token_data.get("expires_in", 3600))
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(60, expires_in - 60))

    async with db.begin():
        stmt = select(ConnectedMailbox).where(
            ConnectedMailbox.email_address == email_address
        )
        mailbox = (await db.execute(stmt)).scalar_one_or_none()
        if mailbox is None:
            if not refresh_token:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="Google did not return a refresh_token; ensure prompt=consent and access_type=offline",
                )
            mailbox = ConnectedMailbox(
                email_address=email_address,
                display_name=display_name,
                access_token=access_token,
                refresh_token=refresh_token,
                expires_at=expires_at,
                is_active=True,
            )
            db.add(mailbox)
        else:
            mailbox.display_name = display_name
            mailbox.access_token = access_token
            if refresh_token:
                mailbox.refresh_token = refresh_token
            mailbox.expires_at = expires_at
            mailbox.is_active = True

    response = RedirectResponse(
        url=f"/dashboard/?connected=true&email={quote(email_address)}",
        status_code=status.HTTP_302_FOUND,
    )
    response.delete_cookie(OAUTH_STATE_COOKIE)
    return response


@router.get("/mailboxes", response_model=list[ConnectedMailboxOut])
async def list_connected_mailboxes(
    db: AsyncSession = Depends(get_db),
) -> list[ConnectedMailbox]:
    """List all connected Gmail mailboxes without exposing OAuth tokens."""
    stmt = select(ConnectedMailbox).order_by(ConnectedMailbox.created_at.desc())
    return list((await db.execute(stmt)).scalars().all())


@router.post("/mailboxes/{mailbox_id}/toggle", response_model=ConnectedMailboxOut)
async def toggle_mailbox_polling(
    mailbox_id: int, db: AsyncSession = Depends(get_db)
) -> ConnectedMailbox:
    """Pause or resume background polling for a connected mailbox."""
    async with db.begin():
        mailbox = await db.get(ConnectedMailbox, mailbox_id)
        if mailbox is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Mailbox {mailbox_id} not found",
            )
        mailbox.is_active = not mailbox.is_active
    await db.refresh(mailbox)
    return mailbox


@router.delete("/mailboxes/{mailbox_id}")
async def delete_connected_mailbox(
    mailbox_id: int, db: AsyncSession = Depends(get_db)
) -> dict[str, object]:
    """Disconnect and remove a connected mailbox."""
    async with db.begin():
        mailbox = await db.get(ConnectedMailbox, mailbox_id)
        if mailbox is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Mailbox {mailbox_id} not found",
            )
        await db.delete(mailbox)
    return {"deleted": True, "mailbox_id": mailbox_id}
