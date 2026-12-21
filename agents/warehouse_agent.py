"""Warehouse & Shipment Agent (Subscriber -> Publisher).

Subscribes to `events:order_validated`, executes a LangGraph workflow (max_iterations=5)
calling FastAPI `POST /api/orders` and `POST /api/shipments/{so_number}`, and publishes
`events:order_completed` or `events:order_failed`.
"""

import asyncio
import logging
from typing import Any, TypedDict

import httpx
from langgraph.graph import END, StateGraph

from agents.bus import EventBus
from agents.events import (
    CHANNEL_ORDER_COMPLETED,
    CHANNEL_ORDER_FAILED,
    CHANNEL_ORDER_VALIDATED,
    OrderCompletedEvent,
    OrderFailedEvent,
    OrderValidatedEvent,
)
from app.config import Settings, get_settings

logger = logging.getLogger(__name__)


class WarehouseState(TypedDict):
    email_id: str
    customer_no: int
    bill_to_customer_no: int | None
    ship_to_customer_no: int | None
    invoice_number: str
    po_number: str
    source_attachment: str
    exception_flags: list[str]
    flagged_items_map: dict[str, list[str]]
    items: list[dict[str, int]]
    has_rx_items: bool
    validation_notes: str
    retry_count: int
    iteration: int
    max_iterations: int
    so_number: str | None
    order_status: str | None
    shipment_id: str | None
    shipment_status: str | None
    error_reason: str | None
    error_status: str | None
    retryable_http_error: bool


class WarehouseShipmentAgent:
    """LangGraph-powered warehouse order & shipment orchestrator."""

    def __init__(
        self,
        bus: EventBus,
        settings: Settings | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.bus = bus
        self.settings = settings or get_settings()
        self._external_http_client = http_client
        self._graph = self._build_graph()

    def _get_client(self) -> tuple[httpx.AsyncClient, bool]:
        if self._external_http_client is not None:
            return self._external_http_client, False
        return httpx.AsyncClient(base_url=self.settings.api_base_url, timeout=15.0), True

    def _build_graph(self):
        graph = StateGraph(WarehouseState)

        async def create_order_node(state: WarehouseState) -> dict[str, Any]:
            iteration = state["iteration"] + 1
            if iteration > state["max_iterations"]:
                return {
                    "iteration": iteration,
                    "error_reason": "Max LangGraph iterations reached during order creation",
                    "error_status": "MANUAL_REVIEW",
                    "retryable_http_error": False,
                }

            payload = {
                "customer_no": state["customer_no"],
                "bill_to_customer_no": state.get("bill_to_customer_no"),
                "ship_to_customer_no": state.get("ship_to_customer_no"),
                "invoice_number": state["invoice_number"],
                "po_number": state.get("po_number") or state["invoice_number"],
                "email_id": state["email_id"],
                "source_attachment": state.get("source_attachment") or None,
                "exception_flags": state.get("exception_flags") or [],
                "flagged_items_map": state.get("flagged_items_map") or {},
                "items": state["items"],
                "comments": state["validation_notes"] or None,
            }

            client, owns_client = self._get_client()
            try:
                resp = await client.post("/api/orders", json=payload)
                if resp.status_code in (200, 201):
                    data = resp.json()
                    return {
                        "iteration": iteration,
                        "so_number": data["so_number"],
                        "order_status": data["status"],
                        "has_rx_items": bool(data["has_rx_items"]),
                        "exception_flags": list(data.get("exception_flags") or state["exception_flags"]),
                        "flagged_items_map": dict(data.get("flagged_items_map") or state["flagged_items_map"]),
                        "error_reason": None,
                        "error_status": None,
                        "retryable_http_error": False,
                    }

                detail = resp.text
                try:
                    detail = resp.json().get("detail", detail)
                except Exception:
                    pass

                if resp.status_code in (404, 409, 422):
                    return {
                        "iteration": iteration,
                        "error_reason": str(detail),
                        "error_status": "FAILED_VALIDATION",
                        "retryable_http_error": False,
                    }

                return {
                    "iteration": iteration,
                    "error_reason": f"Order API error ({resp.status_code}): {detail}",
                    "error_status": "MANUAL_REVIEW",
                    "retryable_http_error": resp.status_code >= 500,
                }
            except httpx.HTTPError as exc:
                return {
                    "iteration": iteration,
                    "error_reason": f"Order API network error: {exc}",
                    "error_status": "MANUAL_REVIEW",
                    "retryable_http_error": True,
                }
            finally:
                if owns_client:
                    await client.aclose()

        async def create_shipment_node(state: WarehouseState) -> dict[str, Any]:
            iteration = state["iteration"] + 1
            if iteration > state["max_iterations"]:
                return {
                    "iteration": iteration,
                    "error_reason": "Max LangGraph iterations reached during shipment reservation",
                    "error_status": "MANUAL_REVIEW",
                    "retryable_http_error": False,
                }

            so_number = state["so_number"]
            client, owns_client = self._get_client()
            try:
                resp = await client.post(f"/api/shipments/{so_number}")
                if resp.status_code in (200, 201):
                    shp = resp.json()
                    final_order_status = (
                        "ON_HOLD_RX" if state["has_rx_items"] else "SHIPPED"
                    )
                    return {
                        "iteration": iteration,
                        "shipment_id": shp["shipment_id"],
                        "shipment_status": shp["shipment_status"],
                        "order_status": final_order_status,
                        "error_reason": None,
                        "error_status": None,
                        "retryable_http_error": False,
                    }

                detail = resp.text
                try:
                    detail = resp.json().get("detail", detail)
                except Exception:
                    pass

                return {
                    "iteration": iteration,
                    "error_reason": f"Shipment API error ({resp.status_code}): {detail}",
                    "error_status": "MANUAL_REVIEW" if resp.status_code >= 500 else "FAILED_VALIDATION",
                    "retryable_http_error": resp.status_code >= 500,
                }
            except httpx.HTTPError as exc:
                return {
                    "iteration": iteration,
                    "error_reason": f"Shipment API network error: {exc}",
                    "error_status": "MANUAL_REVIEW",
                    "retryable_http_error": True,
                }
            finally:
                if owns_client:
                    await client.aclose()

        def route_after_order(state: WarehouseState) -> str:
            if state["iteration"] >= state["max_iterations"]:
                return END
            if state.get("so_number"):
                return "create_shipment"
            if state.get("retryable_http_error") and state["iteration"] < 2:
                return "create_order"
            return END

        def route_after_shipment(state: WarehouseState) -> str:
            if state["iteration"] >= state["max_iterations"]:
                return END
            if state.get("shipment_id"):
                return END
            if state.get("retryable_http_error") and state["iteration"] < 4:
                return "create_shipment"
            return END

        graph.add_node("create_order", create_order_node)
        graph.add_node("create_shipment", create_shipment_node)
        graph.set_entry_point("create_order")
        graph.add_conditional_edges(
            "create_order",
            route_after_order,
            {
                "create_shipment": "create_shipment",
                "create_order": "create_order",
                END: END,
            },
        )
        graph.add_conditional_edges(
            "create_shipment",
            route_after_shipment,
            {"create_shipment": "create_shipment", END: END},
        )
        return graph.compile()

    async def process_event(self, event: OrderValidatedEvent) -> str:
        """Execute order creation + shipment reservation for a validated order event."""
        initial_state: WarehouseState = {
            "email_id": event.email_id,
            "customer_no": event.customer_no,
            "bill_to_customer_no": event.bill_to_customer_no,
            "ship_to_customer_no": event.ship_to_customer_no,
            "invoice_number": event.invoice_number,
            "po_number": event.po_number or event.invoice_number,
            "source_attachment": event.source_attachment,
            "exception_flags": list(event.exception_flags),
            "flagged_items_map": dict(event.flagged_items_map),
            "items": [item.model_dump() for item in event.items],
            "has_rx_items": event.has_rx_items,
            "validation_notes": event.validation_notes,
            "retry_count": event.retry_count,
            "iteration": 0,
            "max_iterations": self.settings.agent_max_iterations,
            "so_number": None,
            "order_status": None,
            "shipment_id": None,
            "shipment_status": None,
            "error_reason": None,
            "error_status": None,
            "retryable_http_error": False,
        }

        final_state: WarehouseState = await self._graph.ainvoke(initial_state)

        if final_state.get("error_reason") or not final_state.get("shipment_id"):
            failed = OrderFailedEvent(
                email_id=event.email_id,
                email_category=event.email_category,
                customer_no=event.customer_no,
                bill_to_customer_no=event.bill_to_customer_no,
                ship_to_customer_no=event.ship_to_customer_no,
                match_confidence=event.match_confidence,
                invoice_number=event.invoice_number,
                po_number=event.po_number or event.invoice_number,
                source_attachment=event.source_attachment,
                same_po_as_attachments=event.same_po_as_attachments,
                so_number=final_state.get("so_number"),
                contains_rx=bool(final_state.get("has_rx_items", False)),
                exception_flags=list(final_state.get("exception_flags") or event.exception_flags),
                flagged_items_map=dict(final_state.get("flagged_items_map") or event.flagged_items_map),
                processing_status=(
                    "MANUAL_REVIEW"
                    if final_state.get("error_status") == "MANUAL_REVIEW"
                    else "FAILED_VALIDATION"
                ),
                reason=final_state.get("error_reason") or "Warehouse processing failed",
                stage="warehouse",
                retry_count=event.retry_count,
                pending_order_payload={
                    "customer_no": event.customer_no,
                    "bill_to_customer_no": event.bill_to_customer_no,
                    "ship_to_customer_no": event.ship_to_customer_no,
                    "invoice_number": event.invoice_number,
                    "po_number": event.po_number or event.invoice_number,
                    "source_attachment": event.source_attachment,
                    "exception_flags": list(final_state.get("exception_flags") or event.exception_flags),
                    "flagged_items_map": dict(final_state.get("flagged_items_map") or event.flagged_items_map),
                    "items": [item.model_dump() for item in event.items],
                    "comments": event.validation_notes,
                },
            )
            await self.bus.publish(CHANNEL_ORDER_FAILED, failed)
            logger.warning(
                "[%s] Warehouse failed -> %s: %s",
                event.email_id,
                CHANNEL_ORDER_FAILED,
                failed.reason,
            )
            return CHANNEL_ORDER_FAILED

        has_rx = bool(final_state.get("has_rx_items", False))
        so_num = str(final_state["so_number"])
        shp_id = str(final_state["shipment_id"])
        order_status = str(final_state["order_status"])
        shp_status = str(final_state["shipment_status"])

        summary_msg = (
            f"Order created with RX flag ({so_num}, {shp_id} {shp_status}); held as {order_status}"
            if has_rx
            else f"Order {so_num} confirmed and {shp_status} via {shp_id}"
        )
        comments = (
            f"{event.validation_notes} | {summary_msg}"
            if event.validation_notes
            else summary_msg
        )

        completed = OrderCompletedEvent(
            email_id=event.email_id,
            email_category=event.email_category,
            customer_no=event.customer_no,
            bill_to_customer_no=event.bill_to_customer_no,
            ship_to_customer_no=event.ship_to_customer_no,
            match_confidence=event.match_confidence,
            invoice_number=event.invoice_number,
            po_number=event.po_number or event.invoice_number,
            source_attachment=event.source_attachment,
            same_po_as_attachments=event.same_po_as_attachments,
            so_number=so_num,
            shipment_id=shp_id,
            order_status=order_status,
            shipment_status=shp_status,
            contains_rx=has_rx,
            exception_flags=list(final_state.get("exception_flags") or event.exception_flags),
            flagged_items_map=dict(final_state.get("flagged_items_map") or event.flagged_items_map),
            comments=comments,
        )
        await self.bus.publish(CHANNEL_ORDER_COMPLETED, completed)
        logger.info(
            "[%s] Completed -> %s (%s / %s)",
            event.email_id,
            CHANNEL_ORDER_COMPLETED,
            so_num,
            shp_id,
        )
        return CHANNEL_ORDER_COMPLETED

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Listen on `events:order_validated` and process orders concurrently."""
        active_tasks: set[asyncio.Task[Any]] = set()

        async def _handle_payload(payload: str) -> None:
            event = OrderValidatedEvent.model_validate_json(payload)
            await self.process_event(event)

        async for _, data in self.bus.subscribe(CHANNEL_ORDER_VALIDATED):
            if stop_event and stop_event.is_set():
                break
            task = asyncio.create_task(_handle_payload(data))
            active_tasks.add(task)
            task.add_done_callback(active_tasks.discard)

        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
