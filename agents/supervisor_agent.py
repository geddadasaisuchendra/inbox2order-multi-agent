"""Supervisor & Business Logger Agent (Global Subscriber).

Subscribes to all `events:*` channels via Redis pattern subscription, tracks
in-flight email and multi-PO workflows, enforces retry/timeout limits without
infinite loops, and writes SharePoint-style audit entries to `POST /api/logs`.
"""

import asyncio
from dataclasses import dataclass, field
import logging
import time
from typing import Any

import httpx

from agents.bus import EventBus
from agents.events import (
    CHANNEL_INVOICE_RECEIVED,
    CHANNEL_ORDER_COMPLETED,
    CHANNEL_ORDER_FAILED,
    CHANNEL_ORDER_VALIDATED,
    CHANNEL_PATTERN_ALL,
    InvoiceReceivedEvent,
    OrderCompletedEvent,
    OrderFailedEvent,
    OrderValidatedEvent,
)
from app.config import Settings, get_settings

logger = logging.getLogger(__name__)


@dataclass
class TrackedOrder:
    key: str
    email_id: str
    started_at: float = field(default_factory=time.monotonic)
    customer_no: int | None = None
    invoice_number: str | None = None
    po_number: str | None = None
    source_attachment: str | None = None
    contains_rx: bool = False
    retry_count: int = 0
    original_event: InvoiceReceivedEvent | None = None
    raw_email_event: dict[str, Any] | None = None
    logged: bool = False


class SupervisorLoggerAgent:
    """Global observer writing business_order_logs and guarding against stalled flows."""

    def __init__(
        self,
        bus: EventBus,
        settings: Settings | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.bus = bus
        self.settings = settings or get_settings()
        self._external_http_client = http_client
        self.tracked_orders: dict[str, TrackedOrder] = {}

    def _get_client(self) -> tuple[httpx.AsyncClient, bool]:
        if self._external_http_client is not None:
            return self._external_http_client, False
        return httpx.AsyncClient(base_url=self.settings.api_base_url, timeout=15.0), True

    @staticmethod
    def _po_key(email_id: str, po_number: str | None, source_attachment: str | None) -> str:
        if po_number or source_attachment:
            return f"{email_id}::{po_number or ''}::{source_attachment or ''}"
        return email_id

    async def _write_business_log(
        self,
        *,
        email_id: str,
        processing_status: str,
        comments: str,
        email_category: str = "PROCESS",
        invoice_number: str | None = None,
        po_number: str | None = None,
        source_attachment: str | None = None,
        same_po_as_attachments: list[str] | None = None,
        so_number: str | None = None,
        customer_no: int | None = None,
        bill_to_customer_no: int | str | None = None,
        ship_to_customer_no: int | str | None = None,
        match_confidence: float | None = None,
        contains_rx: bool = False,
        exception_flags: list[str] | None = None,
        flagged_items_map: dict[str, list[str]] | None = None,
        pending_order_payload: dict[str, Any] | None = None,
        raw_email_event: dict[str, Any] | None = None,
    ) -> None:
        flags = list(exception_flags or [])
        payload = {
            "email_id": email_id,
            "email_category": email_category,
            "invoice_number": invoice_number,
            "po_number": po_number,
            "source_attachment": source_attachment,
            "same_po_as_attachments": list(same_po_as_attachments or []),
            "so_number": so_number,
            "customer_no": customer_no,
            "bill_to_customer_no": str(bill_to_customer_no) if bill_to_customer_no is not None else None,
            "ship_to_customer_no": str(ship_to_customer_no) if ship_to_customer_no is not None else None,
            "match_confidence": match_confidence,
            "contains_rx": contains_rx or ("RX" in flags),
            "exception_flags": flags,
            "flagged_items_map": dict(flagged_items_map or {}),
            "processing_status": processing_status,
            "comments": comments,
            "pending_order_payload": pending_order_payload,
            "raw_email_event": raw_email_event,
        }
        client, owns_client = self._get_client()
        try:
            resp = await client.post("/api/logs", json=payload)
            if resp.status_code >= 400:
                logger.error("Failed to persist business log for %s: %s", email_id, resp.text)
            else:
                logger.info("[%s] Logged %s -> %s", email_id, processing_status, comments)
        finally:
            if owns_client:
                await client.aclose()

    async def handle_event(self, channel: str, data: str) -> None:
        """Process a single event observed on `events:*`."""
        if channel == CHANNEL_INVOICE_RECEIVED:
            evt = InvoiceReceivedEvent.model_validate_json(data)
            raw_dump = evt.model_dump()
            if evt.force_reprocess:
                # Reset any prior trackers for this email_id so retried logs re-record outcomes
                for k, tr in self.tracked_orders.items():
                    if tr.email_id == evt.email_id:
                        tr.logged = False
                        tr.started_at = time.monotonic()
                        tr.retry_count = evt.retry_count
            tracker = self.tracked_orders.get(evt.email_id)
            if tracker is None:
                self.tracked_orders[evt.email_id] = TrackedOrder(
                    key=evt.email_id,
                    email_id=evt.email_id,
                    retry_count=evt.retry_count,
                    original_event=evt,
                    raw_email_event=raw_dump,
                )
            else:
                tracker.started_at = time.monotonic()
                tracker.retry_count = evt.retry_count
                tracker.original_event = evt
                tracker.raw_email_event = raw_dump
            return

        if channel == CHANNEL_ORDER_VALIDATED:
            evt = OrderValidatedEvent.model_validate_json(data)
            if evt.email_id in self.tracked_orders:
                self.tracked_orders[evt.email_id].logged = True

            po_key = self._po_key(evt.email_id, evt.po_number or evt.invoice_number, evt.source_attachment)
            tracker = self.tracked_orders.setdefault(
                po_key,
                TrackedOrder(
                    key=po_key,
                    email_id=evt.email_id,
                    po_number=evt.po_number or evt.invoice_number,
                    source_attachment=evt.source_attachment,
                ),
            )
            tracker.customer_no = evt.customer_no
            tracker.invoice_number = evt.invoice_number
            tracker.contains_rx = evt.has_rx_items
            return

        if channel == CHANNEL_ORDER_COMPLETED:
            evt = OrderCompletedEvent.model_validate_json(data)
            email_tracker = self.tracked_orders.get(evt.email_id)
            if email_tracker is not None:
                email_tracker.logged = True

            po_key = self._po_key(evt.email_id, evt.po_number or evt.invoice_number, evt.source_attachment)
            tracker = self.tracked_orders.setdefault(
                po_key,
                TrackedOrder(key=po_key, email_id=evt.email_id),
            )
            if tracker.logged:
                return
            tracker.logged = True
            await self._write_business_log(
                email_id=evt.email_id,
                email_category=evt.email_category,
                invoice_number=evt.invoice_number,
                po_number=evt.po_number or evt.invoice_number,
                source_attachment=evt.source_attachment or None,
                same_po_as_attachments=evt.same_po_as_attachments,
                so_number=evt.so_number,
                customer_no=evt.customer_no,
                bill_to_customer_no=evt.bill_to_customer_no,
                ship_to_customer_no=evt.ship_to_customer_no,
                match_confidence=evt.match_confidence,
                contains_rx=evt.contains_rx,
                exception_flags=evt.exception_flags,
                flagged_items_map=evt.flagged_items_map,
                processing_status="SUCCESS",
                comments=evt.comments,
                raw_email_event=email_tracker.raw_email_event if email_tracker else None,
            )
            return

        if channel == CHANNEL_ORDER_FAILED:
            evt = OrderFailedEvent.model_validate_json(data)
            email_tracker = self.tracked_orders.get(evt.email_id)
            po_key = self._po_key(evt.email_id, evt.po_number or evt.invoice_number, evt.source_attachment)
            tracker = self.tracked_orders.setdefault(
                po_key, TrackedOrder(key=po_key, email_id=evt.email_id)
            )
            if tracker.logged:
                return

            # Bounded automatic retry only for transient MANUAL_REVIEW extraction failures
            can_retry = (
                evt.processing_status == "MANUAL_REVIEW"
                and evt.stage == "extraction"
                and evt.retry_count < self.settings.supervisor_max_retries
                and email_tracker is not None
                and email_tracker.original_event is not None
                and "GROQ_API_KEY" not in evt.reason
            )
            if can_retry and email_tracker is not None and email_tracker.original_event is not None:
                next_retry = evt.retry_count + 1
                retry_evt = email_tracker.original_event.model_copy(
                    update={"retry_count": next_retry}
                )
                email_tracker.retry_count = next_retry
                email_tracker.started_at = time.monotonic()
                logger.warning(
                    "[%s] Retrying transient failure (%s/%s): %s",
                    evt.email_id,
                    next_retry,
                    self.settings.supervisor_max_retries,
                    evt.reason,
                )
                await self.bus.publish(CHANNEL_INVOICE_RECEIVED, retry_evt)
                return

            if email_tracker is not None:
                email_tracker.logged = True
            tracker.logged = True

            await self._write_business_log(
                email_id=evt.email_id,
                email_category=evt.email_category,
                invoice_number=evt.invoice_number or tracker.invoice_number,
                po_number=evt.po_number or tracker.po_number,
                source_attachment=evt.source_attachment or tracker.source_attachment,
                same_po_as_attachments=evt.same_po_as_attachments,
                so_number=evt.so_number,
                customer_no=evt.customer_no or tracker.customer_no,
                bill_to_customer_no=evt.bill_to_customer_no,
                ship_to_customer_no=evt.ship_to_customer_no,
                match_confidence=evt.match_confidence,
                contains_rx=evt.contains_rx or tracker.contains_rx,
                exception_flags=evt.exception_flags,
                flagged_items_map=evt.flagged_items_map,
                processing_status=evt.processing_status,
                comments=evt.reason,
                pending_order_payload=evt.pending_order_payload,
                raw_email_event=email_tracker.raw_email_event if email_tracker else None,
            )

    async def check_timeouts(self) -> None:
        """Route any stalled in-flight orders to MANUAL_REVIEW after timeout."""
        now = time.monotonic()
        timeout_sec = self.settings.supervisor_order_timeout_seconds
        for tracker in list(self.tracked_orders.values()):
            if not tracker.logged and (now - tracker.started_at) > timeout_sec:
                tracker.logged = True
                await self._write_business_log(
                    email_id=tracker.email_id,
                    invoice_number=tracker.invoice_number,
                    po_number=tracker.po_number,
                    source_attachment=tracker.source_attachment,
                    customer_no=tracker.customer_no,
                    contains_rx=tracker.contains_rx,
                    processing_status="MANUAL_REVIEW",
                    comments=(
                        f"Processing timeout exceeded ({timeout_sec:.0f}s); "
                        "routed to MANUAL_REVIEW"
                    ),
                )

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Subscribe to `events:*` and run timeout watchdog concurrently."""
        async def _watchdog() -> None:
            while not (stop_event and stop_event.is_set()):
                await asyncio.sleep(2.0)
                await self.check_timeouts()

        watchdog_task = asyncio.create_task(_watchdog())
        try:
            async for channel, data in self.bus.psubscribe(CHANNEL_PATTERN_ALL):
                if stop_event and stop_event.is_set():
                    break
                await self.handle_event(channel, data)
        finally:
            watchdog_task.cancel()
            await asyncio.gather(watchdog_task, return_exceptions=True)
