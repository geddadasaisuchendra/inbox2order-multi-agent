"""Extraction & Validation Agent (Subscriber -> Publisher).

Subscribes to `events:invoice_received`, uses an asyncio.Semaphore(2) + pacing
to respect Groq free-tier rate limits under burst traffic, runs a LangGraph
workflow (max_iterations=5) to extract multi-PO batches (`EmailOrderBatch`) with
`openai/gpt-oss-120b`, resolves Bill-To / Ship-To customers via RapidFuzz, evaluates
all 5 exception rules (HIGH/RUSH, RX, OBSOLETE, 999, SUPPLEMENTAL), and publishes
one event per extracted PO to `events:order_validated` or `events:order_failed`.
"""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
import logging
from typing import Any, TypedDict

import httpx
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_groq import ChatGroq
from langgraph.graph import END, StateGraph

from agents.bus import EventBus
from agents.events import (
    CHANNEL_INVOICE_RECEIVED,
    CHANNEL_ORDER_FAILED,
    CHANNEL_ORDER_VALIDATED,
    InvoiceReceivedEvent,
    OrderFailedEvent,
    OrderLineItemEvent,
    OrderValidatedEvent,
)
from app.config import Settings, get_settings
from app.schemas import (
    EmailOrderBatch,
    InvoiceLine,
    InvoiceSchema,
    PurchaseOrder,
)
from app.services.exception_rules import (
    FLAG_999,
    FLAG_OBSOLETE,
    FLAG_RUSH,
    FLAG_RX,
    FLAG_SUPERSEDED,
    FLAG_SUPPLEMENTAL,
    HOLD_TRIGGER_FLAGS,
    add_flagged_sku,
    format_exception_comments,
    is_999_sku,
    ordered_exception_flags,
)

logger = logging.getLogger(__name__)

EXTRACTION_SYSTEM_PROMPT = """You are a precise B2B medical & school supply order extraction agent.
You will receive a multi-part Markdown bundle containing an email body and one or more labeled attachments (`### Attachment 1: <filename>`, etc.).
Extract structured purchase orders into `EmailOrderBatch(orders=[...])`.

System prompt rules:
1. Extract every distinct PO found inside a single PDF or across attachments as separate items in `orders`.
2. Do not merge line items or overwrite fields across different attachments.
3. Always record the exact `source_attachment` for each extracted `PurchaseOrder` (matching the attachment filename in the header, or `Email Body`).
4. If two or more attachments refer to the same `po_number`, keep them as separate `PurchaseOrder` entries and populate `same_po_as_attachments` with the matching filenames so downstream processing and reviewers know both files belong to the same PO.
5. Extract `customer_no` if explicitly printed; always extract `bill_to_*` and `ship_to_*` fields when present.
6. Set `is_rush_on_doc=true` if the PO header/notes mention RUSH, URGENT, HIGH PRIORITY, EXPEDITE, NEXT DAY, or OVERNIGHT.
7. For each line item, set `is_rx_on_doc=true` if marked `(RX)` / prescription-only, and `is_supplemental_on_doc=true` if marked supplemental.
"""


class ExtractionState(TypedDict):
    email_id: str
    raw_text: str
    is_rush_from_email: bool
    attachment_names: list[str]
    retry_count: int
    iteration: int
    max_iterations: int
    batch: dict[str, Any] | None
    po_outcomes: list[dict[str, Any]]
    error_reason: str | None
    error_status: str | None
    retryable_llm_error: bool


StructuredBatchExtractor = Callable[[str], Awaitable[EmailOrderBatch | InvoiceSchema]]


def _normalize_batch_result(result: Any) -> EmailOrderBatch:
    """Convert EmailOrderBatch or legacy InvoiceSchema into EmailOrderBatch and link shared POs."""
    if isinstance(result, InvoiceSchema):
        batch = EmailOrderBatch(
            orders=[
                PurchaseOrder(
                    po_number=result.invoice_number,
                    source_attachment="attachment",
                    customer_no=result.customer_no,
                    items=[
                        InvoiceLine(
                            item_id=str(i.item_id),
                            description=f"Item {i.item_id}",
                            quantity=i.quantity,
                        )
                        for i in result.items
                    ],
                )
            ]
        )
    elif isinstance(result, EmailOrderBatch):
        batch = result
    else:
        batch = EmailOrderBatch.model_validate(result)

    # Ensure same_po_as_attachments is symmetrically populated across shared po_numbers
    sources_by_po: dict[str, list[str]] = {}
    for po in batch.orders:
        key = po.po_number.strip().upper()
        sources_by_po.setdefault(key, [])
        if po.source_attachment not in sources_by_po[key]:
            sources_by_po[key].append(po.source_attachment)

    for po in batch.orders:
        key = po.po_number.strip().upper()
        peers = [src for src in sources_by_po.get(key, []) if src != po.source_attachment]
        merged_peers = list(dict.fromkeys([*po.same_po_as_attachments, *peers]))
        po.same_po_as_attachments = merged_peers

    return batch


def build_groq_extractor(settings: Settings) -> StructuredBatchExtractor:
    """Create an async structured multi-PO extractor powered by openai/gpt-oss-120b on Groq."""
    api_key = settings.effective_groq_api_key
    if not api_key:
        async def _missing_key(_: str) -> EmailOrderBatch:
            raise RuntimeError("GROQ_API_KEY (or LLM_API_KEY) is not configured")

        return _missing_key

    groq_kwargs: dict[str, Any] = {
        "model": settings.effective_groq_model,
        "api_key": api_key,
        "temperature": 0,
        "max_retries": 1,
    }
    if settings.effective_groq_base_url:
        groq_kwargs["base_url"] = settings.effective_groq_base_url

    llm = ChatGroq(**groq_kwargs)
    structured_llm = llm.with_structured_output(EmailOrderBatch)

    async def _extract(raw_text: str) -> EmailOrderBatch:
        messages = [
            SystemMessage(content=EXTRACTION_SYSTEM_PROMPT),
            HumanMessage(
                content=f"Extract all PurchaseOrder records from this email bundle:\n\n{raw_text}"
            ),
        ]
        result = await structured_llm.ainvoke(messages)
        return _normalize_batch_result(result)

    return _extract


class ExtractionValidationAgent:
    """LangGraph-powered multi-PO extraction, fuzzy customer matching, and rule validation agent."""

    def __init__(
        self,
        bus: EventBus,
        settings: Settings | None = None,
        http_client: httpx.AsyncClient | None = None,
        extractor: StructuredBatchExtractor | None = None,
    ) -> None:
        self.bus = bus
        self.settings = settings or get_settings()
        self._external_http_client = http_client
        self._extractor = extractor or build_groq_extractor(self.settings)
        self._semaphore = asyncio.Semaphore(max(1, self.settings.llm_concurrency_limit))
        self._graph = self._build_graph()

    def _get_client(self) -> tuple[httpx.AsyncClient, bool]:
        if self._external_http_client is not None:
            return self._external_http_client, False
        return httpx.AsyncClient(base_url=self.settings.api_base_url, timeout=15.0), True

    async def _resolve_customer_party(
        self,
        client: httpx.AsyncClient,
        *,
        explicit_customer_no: int | None,
        name: str | None,
        address: str | None,
        city: str | None,
        state: str | None,
        zip_code: str | None,
        party_label: str,
    ) -> tuple[int | None, float | None, bool, str | None, bool]:
        """Return (customer_no, confidence, needs_manual_review, note, hard_not_found)."""
        has_addr_or_name = bool((name and name.strip()) or (address and address.strip()))
        if explicit_customer_no is not None and not has_addr_or_name:
            resp = await client.get(f"/api/customers/{explicit_customer_no}")
            if resp.status_code == 200:
                return explicit_customer_no, 1.0, False, None, False
            if resp.status_code == 404:
                return (
                    None,
                    0.0,
                    False,
                    f"Customer {explicit_customer_no} does not exist in master data",
                    True,
                )
            return None, 0.0, True, f"Customer lookup error ({resp.status_code})", False

        if has_addr_or_name:
            match_resp = await client.post(
                "/api/customers/match",
                json={
                    "name": name,
                    "address": address,
                    "city": city,
                    "state": state,
                    "zip_code": zip_code,
                },
            )
            if match_resp.status_code == 200:
                m = match_resp.json()
                matched_no = m.get("matched_customer_no")
                conf = float(m.get("confidence") or 0.0)
                if matched_no is not None and not m.get("needs_manual_review"):
                    return int(matched_no), conf, False, None, False

                # If explicit customer_no was ALSO printed and exists, keep as fallback only if no address mismatch?
                # No, explicit address mismatch should still be reviewed if fuzzy failed!
                top_cands = m.get("candidates") or []
                cand_summary = "; ".join(
                    f"{c['customer_no']} {c['customer_name']} ({c['confidence']:.2f})"
                    for c in top_cands[:3]
                )
                note = f"{party_label} fuzzy match ({conf:.2f}) -> Top 3: {cand_summary or 'None'}"
                return None, conf, True, note, False

        if explicit_customer_no is not None:
            resp = await client.get(f"/api/customers/{explicit_customer_no}")
            if resp.status_code == 200:
                return explicit_customer_no, 1.0, False, None, False
            if resp.status_code == 404:
                return (
                    None,
                    0.0,
                    False,
                    f"Customer {explicit_customer_no} does not exist in master data",
                    True,
                )

        return None, 0.0, True, f"Missing {party_label} customer info", False

    async def _validate_single_po(
        self,
        client: httpx.AsyncClient,
        po: PurchaseOrder,
        *,
        is_rush_from_email: bool,
        duplicate_po_counts: Counter[str],
    ) -> dict[str, Any]:
        """Validate one PurchaseOrder against master data, fuzzy matching, and 5 exception flags."""
        is_rush = bool(is_rush_from_email or po.is_rush_on_doc)
        flagged_items_map: dict[str, list[str]] = {}
        extra_notes: list[str] = []
        hard_fail_reasons: list[str] = []

        # 1. Resolve Bill-To and Ship-To customers
        bill_to_no: int | None = None
        ship_to_no: int | None = None
        confidences: list[float] = []
        fuzzy_review_needed = False

        has_bill_to = bool((po.bill_to_name or "").strip() or (po.bill_to_address or "").strip())
        has_ship_to = bool((po.ship_to_name or "").strip() or (po.ship_to_address or "").strip())

        if has_bill_to:
            b_no, b_conf, b_rev, b_note, b_hard = await self._resolve_customer_party(
                client,
                explicit_customer_no=po.customer_no,
                name=po.bill_to_name,
                address=po.bill_to_address,
                city=po.bill_to_city,
                state=po.bill_to_state,
                zip_code=po.bill_to_zip,
                party_label="Bill-To",
            )
            bill_to_no = b_no
            if b_conf is not None:
                confidences.append(b_conf)
            if b_hard and b_note:
                hard_fail_reasons.append(b_note)
            elif b_rev and b_note:
                fuzzy_review_needed = True
                extra_notes.append(b_note)

        if has_ship_to:
            s_no, s_conf, s_rev, s_note, s_hard = await self._resolve_customer_party(
                client,
                explicit_customer_no=po.customer_no,
                name=po.ship_to_name,
                address=po.ship_to_address,
                city=po.ship_to_city,
                state=po.ship_to_state,
                zip_code=po.ship_to_zip,
                party_label="Ship-To",
            )
            ship_to_no = s_no
            if s_conf is not None:
                confidences.append(s_conf)
            if s_hard and s_note:
                hard_fail_reasons.append(s_note)
            elif s_rev and s_note:
                fuzzy_review_needed = True
                extra_notes.append(s_note)

        if not has_bill_to and not has_ship_to:
            c_no, c_conf, c_rev, c_note, c_hard = await self._resolve_customer_party(
                client,
                explicit_customer_no=po.customer_no,
                name=None,
                address=None,
                city=None,
                state=None,
                zip_code=None,
                party_label="Customer",
            )
            bill_to_no = c_no
            ship_to_no = c_no
            if c_conf is not None:
                confidences.append(c_conf)
            if c_hard and c_note:
                hard_fail_reasons.append(c_note)
            elif c_rev and c_note:
                fuzzy_review_needed = True
                extra_notes.append(c_note)

        if bill_to_no is None and ship_to_no is not None and not has_bill_to:
            bill_to_no = ship_to_no
        if ship_to_no is None and bill_to_no is not None and not has_ship_to:
            ship_to_no = bill_to_no

        primary_customer_no = ship_to_no or bill_to_no or po.customer_no
        lowest_confidence = min(confidences) if confidences else None

        # 2. Evaluate all line items against master catalog & 5 exception flags
        validated_lines: list[dict[str, int]] = []
        requested_by_item: dict[int, int] = {}

        for line in po.items:
            raw_sku = (line.item_id or "").strip()
            sku_label = raw_sku or line.description[:30]

            if line.is_rx_on_doc:
                add_flagged_sku(flagged_items_map, FLAG_RX, sku_label)
            if line.is_supplemental_on_doc:
                add_flagged_sku(flagged_items_map, FLAG_SUPPLEMENTAL, sku_label)
            if is_999_sku(raw_sku):
                add_flagged_sku(flagged_items_map, FLAG_999, sku_label)
                continue

            if not raw_sku.isdigit():
                fuzzy_review_needed = True
                extra_notes.append(f"Unmapped or non-numeric SKU '{sku_label}'")
                continue

            iid = int(raw_sku)
            item_resp = await client.get(f"/api/items/{iid}")
            if item_resp.status_code == 404:
                hard_fail_reasons.append(f"Item {iid} does not exist in master data")
                continue
            if item_resp.status_code >= 400:
                fuzzy_review_needed = True
                extra_notes.append(f"Item lookup error ({item_resp.status_code}) for {iid}")
                continue

            item_data = item_resp.json()
            active_iid = iid
            active_data = item_data

            # Superseded handling: replace original SKU with target superseded_items SKU
            if item_data.get("is_superseded") and item_data.get("superseded_items"):
                rep_id = int(item_data["superseded_items"])
                rep_resp = await client.get(f"/api/items/{rep_id}")
                if rep_resp.status_code == 404:
                    hard_fail_reasons.append(
                        f"Superseded target item {rep_id} for {iid} does not exist in master data"
                    )
                    continue
                if rep_resp.status_code >= 400:
                    fuzzy_review_needed = True
                    extra_notes.append(
                        f"Superseded target lookup error ({rep_resp.status_code}) for {rep_id}"
                    )
                    continue
                active_iid = rep_id
                active_data = rep_resp.json()
                add_flagged_sku(flagged_items_map, FLAG_SUPERSEDED, f"{iid}->{rep_id}")

            lifecycle = str(active_data["product_lifecycle_state_id"]).strip().upper()
            desc = str(active_data["item_description"])
            stock_qty = int(active_data["stock_qty"])
            wh_code = active_data.get("default_warehouse_code")

            is_item_rx = bool(active_data.get("is_rx")) or ("(RX)" in desc.upper())
            is_item_obs = bool(active_data.get("is_obsolete")) or lifecycle in {
                "OBSOLETE",
                "DISCONTINUED",
            }
            is_item_supp = bool(active_data.get("is_supplemental"))
            is_item_999 = is_999_sku(active_iid, wh_code) or is_999_sku(
                iid, item_data.get("default_warehouse_code")
            )

            if is_item_rx:
                add_flagged_sku(flagged_items_map, FLAG_RX, str(active_iid))
            if is_item_obs:
                add_flagged_sku(flagged_items_map, FLAG_OBSOLETE, str(active_iid))
            if is_item_999:
                add_flagged_sku(flagged_items_map, FLAG_999, str(active_iid))
            if is_item_supp:
                supp_id = active_data.get("supplemental_item_id")
                supp_label = f"{active_iid}+{supp_id}" if supp_id else str(active_iid)
                add_flagged_sku(flagged_items_map, FLAG_SUPPLEMENTAL, supp_label)
                if supp_id:
                    supp_resp = await client.get(f"/api/items/{int(supp_id)}")
                    if supp_resp.status_code == 404:
                        hard_fail_reasons.append(
                            f"Supplemental item {supp_id} for {active_iid} does not exist in master data"
                        )
                    elif supp_resp.status_code == 200:
                        supp_data = supp_resp.json()
                        supp_lc = str(supp_data["product_lifecycle_state_id"]).strip().upper()
                        if bool(supp_data.get("is_obsolete")) or supp_lc in {"OBSOLETE", "DISCONTINUED"}:
                            add_flagged_sku(flagged_items_map, FLAG_OBSOLETE, str(supp_id))
                        if bool(supp_data.get("is_rx")) or "(RX)" in str(supp_data["item_description"]).upper():
                            add_flagged_sku(flagged_items_map, FLAG_RX, str(supp_id))
                        if is_999_sku(supp_id, supp_data.get("default_warehouse_code")):
                            add_flagged_sku(flagged_items_map, FLAG_999, str(supp_id))

            requested_by_item[active_iid] = requested_by_item.get(active_iid, 0) + line.quantity
            if lifecycle != "DIRECT DELIVERY" and not is_item_obs:
                if stock_qty < requested_by_item[active_iid]:
                    hard_fail_reasons.append(
                        f"Insufficient stock for item {active_iid}: requested {requested_by_item[active_iid]}, available {stock_qty}"
                    )

            validated_lines.append({"item_id": iid, "quantity": line.quantity})

        exception_flags = ordered_exception_flags(flagged_items_map, is_rush=is_rush)
        has_hold_flag = any(f in HOLD_TRIGGER_FLAGS for f in exception_flags)

        if po.same_po_as_attachments:
            extra_notes.append(
                f"Linked attachments sharing PO {po.po_number}: {', '.join(po.same_po_as_attachments)}"
            )

        # Preserve unique invoice_number per attachment if multiple attachments share the same PO
        po_key = po.po_number.strip().upper()
        invoice_number = (
            f"{po.po_number} ({po.source_attachment})"
            if duplicate_po_counts[po_key] > 1
            else po.po_number
        )

        all_notes = "; ".join(extra_notes + hard_fail_reasons)
        formatted_comment = format_exception_comments(
            flagged_items_map, is_rush=is_rush, extra_note=all_notes
        )

        base_record: dict[str, Any] = {
            "po_number": po.po_number,
            "invoice_number": invoice_number,
            "source_attachment": po.source_attachment,
            "same_po_as_attachments": po.same_po_as_attachments,
            "customer_no": primary_customer_no,
            "bill_to_customer_no": bill_to_no,
            "ship_to_customer_no": ship_to_no,
            "match_confidence": lowest_confidence,
            "has_rx_items": FLAG_RX in exception_flags,
            "is_rush": is_rush,
            "exception_flags": exception_flags,
            "flagged_items_map": flagged_items_map,
            "items": validated_lines,
        }
        pending_payload = {
            "customer_no": primary_customer_no,
            "bill_to_customer_no": bill_to_no,
            "ship_to_customer_no": ship_to_no,
            "invoice_number": invoice_number,
            "po_number": po.po_number,
            "source_attachment": po.source_attachment,
            "exception_flags": exception_flags,
            "flagged_items_map": flagged_items_map,
            "items": validated_lines,
            "comments": formatted_comment,
        }
        base_record["pending_order_payload"] = pending_payload

        if has_hold_flag or fuzzy_review_needed:
            base_record["outcome"] = "FAILED"
            base_record["processing_status"] = "MANUAL_REVIEW"
            base_record["reason"] = formatted_comment or "Routed to MANUAL_REVIEW"
            return base_record

        if hard_fail_reasons or primary_customer_no is None or not validated_lines:
            base_record["outcome"] = "FAILED"
            base_record["processing_status"] = "FAILED_VALIDATION"
            base_record["reason"] = (
                formatted_comment
                or "; ".join(hard_fail_reasons)
                or "Validation failed"
            )
            return base_record

        base_record["outcome"] = "VALIDATED"
        base_record["validation_notes"] = formatted_comment
        return base_record

    def _build_graph(self):
        graph = StateGraph(ExtractionState)

        async def extract_invoice_node(state: ExtractionState) -> dict[str, Any]:
            iteration = state["iteration"] + 1
            if iteration > state["max_iterations"]:
                return {
                    "iteration": iteration,
                    "error_reason": "Max LangGraph iterations reached during extraction",
                    "error_status": "MANUAL_REVIEW",
                    "retryable_llm_error": False,
                }

            try:
                async with self._semaphore:
                    if self.settings.llm_pacing_seconds > 0:
                        await asyncio.sleep(self.settings.llm_pacing_seconds)
                    raw_res = await self._extractor(state["raw_text"])
                    batch = _normalize_batch_result(raw_res)

                if not batch.orders:
                    raise ValueError("No purchase orders extracted from email bundle")

                return {
                    "iteration": iteration,
                    "batch": batch.model_dump(),
                    "error_reason": None,
                    "error_status": None,
                    "retryable_llm_error": False,
                }
            except ValueError as exc:
                return {
                    "iteration": iteration,
                    "batch": None,
                    "error_reason": f"Invoice fields invalid or missing: {exc}",
                    "error_status": "FAILED_VALIDATION",
                    "retryable_llm_error": False,
                }
            except Exception as exc:
                msg = str(exc)
                is_missing_key = "GROQ_API_KEY" in msg
                is_rate_or_transient = (
                    not is_missing_key
                    and any(
                        token in msg.lower()
                        for token in ("rate", "429", "timeout", "temporarily", "connection")
                    )
                )
                return {
                    "iteration": iteration,
                    "batch": None,
                    "error_reason": f"LLM extraction failed: {msg}",
                    "error_status": "MANUAL_REVIEW",
                    "retryable_llm_error": is_rate_or_transient,
                }

        async def validate_master_data_node(state: ExtractionState) -> dict[str, Any]:
            iteration = state["iteration"] + 1
            if iteration > state["max_iterations"]:
                return {
                    "iteration": iteration,
                    "error_reason": "Max LangGraph iterations reached during validation",
                    "error_status": "MANUAL_REVIEW",
                }

            batch_dict = state.get("batch")
            if not batch_dict:
                return {
                    "iteration": iteration,
                    "error_reason": "Missing extracted order batch",
                    "error_status": "FAILED_VALIDATION",
                }

            batch = EmailOrderBatch.model_validate(batch_dict)
            duplicate_po_counts = Counter(
                po.po_number.strip().upper() for po in batch.orders
            )

            client, owns_client = self._get_client()
            try:
                outcomes: list[dict[str, Any]] = []
                for po in batch.orders:
                    outcome = await self._validate_single_po(
                        client,
                        po,
                        is_rush_from_email=state["is_rush_from_email"],
                        duplicate_po_counts=duplicate_po_counts,
                    )
                    outcomes.append(outcome)

                return {
                    "iteration": iteration,
                    "po_outcomes": outcomes,
                    "error_reason": None,
                    "error_status": None,
                }
            except httpx.HTTPError as exc:
                return {
                    "iteration": iteration,
                    "error_reason": f"API communication error during validation: {exc}",
                    "error_status": "MANUAL_REVIEW",
                }
            finally:
                if owns_client:
                    await client.aclose()

        def route_after_extract(state: ExtractionState) -> str:
            if state["iteration"] >= state["max_iterations"]:
                return END
            if state.get("batch") is not None:
                return "validate_master_data"
            if state.get("retryable_llm_error") and state["iteration"] < 2:
                return "extract_invoice"
            return END

        graph.add_node("extract_invoice", extract_invoice_node)
        graph.add_node("validate_master_data", validate_master_data_node)
        graph.set_entry_point("extract_invoice")
        graph.add_conditional_edges(
            "extract_invoice",
            route_after_extract,
            {
                "validate_master_data": "validate_master_data",
                "extract_invoice": "extract_invoice",
                END: END,
            },
        )
        graph.add_edge("validate_master_data", END)
        return graph.compile()

    async def process_event(self, event: InvoiceReceivedEvent) -> str:
        """Run the LangGraph multi-PO extraction & validation flow for an email bundle."""
        initial_state: ExtractionState = {
            "email_id": event.email_id,
            "raw_text": event.markdown_content or event.raw_text,
            "is_rush_from_email": event.is_rush,
            "attachment_names": event.attachment_names,
            "retry_count": event.retry_count,
            "iteration": 0,
            "max_iterations": self.settings.agent_max_iterations,
            "batch": None,
            "po_outcomes": [],
            "error_reason": None,
            "error_status": None,
            "retryable_llm_error": False,
        }

        final_state: ExtractionState = await self._graph.ainvoke(initial_state)

        if final_state.get("error_reason") or not final_state.get("po_outcomes"):
            failed = OrderFailedEvent(
                email_id=event.email_id,
                email_category="PROCESS",
                source_attachment=event.attachment_name or None,
                exception_flags=[FLAG_RUSH] if event.is_rush else [],
                processing_status=(
                    "MANUAL_REVIEW"
                    if final_state.get("error_status") == "MANUAL_REVIEW"
                    else "FAILED_VALIDATION"
                ),
                reason=final_state.get("error_reason") or "Unknown extraction error",
                stage="extraction",
                retry_count=event.retry_count,
            )
            await self.bus.publish(CHANNEL_ORDER_FAILED, failed)
            logger.warning(
                "[%s] Extraction failed -> %s: %s",
                event.email_id,
                CHANNEL_ORDER_FAILED,
                failed.reason,
            )
            return CHANNEL_ORDER_FAILED

        published_channels: list[str] = []
        for po_res in final_state["po_outcomes"]:
            if po_res["outcome"] == "VALIDATED":
                validated = OrderValidatedEvent(
                    email_id=event.email_id,
                    email_category="PROCESS",
                    customer_no=int(po_res["customer_no"]),
                    bill_to_customer_no=po_res.get("bill_to_customer_no"),
                    ship_to_customer_no=po_res.get("ship_to_customer_no"),
                    match_confidence=po_res.get("match_confidence"),
                    invoice_number=str(po_res["invoice_number"]),
                    po_number=str(po_res["po_number"]),
                    source_attachment=str(po_res["source_attachment"]),
                    same_po_as_attachments=list(po_res.get("same_po_as_attachments") or []),
                    items=[
                        OrderLineItemEvent(
                            item_id=int(i["item_id"]), quantity=int(i["quantity"])
                        )
                        for i in po_res["items"]
                    ],
                    has_rx_items=bool(po_res.get("has_rx_items", False)),
                    is_rush=bool(po_res.get("is_rush", False)),
                    exception_flags=list(po_res.get("exception_flags") or []),
                    flagged_items_map=dict(po_res.get("flagged_items_map") or {}),
                    validation_notes=str(po_res.get("validation_notes") or ""),
                    retry_count=event.retry_count,
                )
                await self.bus.publish(CHANNEL_ORDER_VALIDATED, validated)
                published_channels.append(CHANNEL_ORDER_VALIDATED)
                logger.info(
                    "[%s] Validated PO %s (%s) -> %s",
                    event.email_id,
                    validated.po_number,
                    validated.source_attachment,
                    CHANNEL_ORDER_VALIDATED,
                )
            else:
                failed = OrderFailedEvent(
                    email_id=event.email_id,
                    email_category="PROCESS",
                    customer_no=po_res.get("customer_no"),
                    bill_to_customer_no=po_res.get("bill_to_customer_no"),
                    ship_to_customer_no=po_res.get("ship_to_customer_no"),
                    match_confidence=po_res.get("match_confidence"),
                    invoice_number=po_res.get("invoice_number"),
                    po_number=po_res.get("po_number"),
                    source_attachment=po_res.get("source_attachment"),
                    same_po_as_attachments=list(po_res.get("same_po_as_attachments") or []),
                    contains_rx=bool(po_res.get("has_rx_items", False)),
                    exception_flags=list(po_res.get("exception_flags") or []),
                    flagged_items_map=dict(po_res.get("flagged_items_map") or {}),
                    processing_status=po_res.get("processing_status", "MANUAL_REVIEW"),
                    reason=str(po_res.get("reason") or "Validation failed"),
                    stage="validation",
                    retry_count=event.retry_count,
                    pending_order_payload=po_res.get("pending_order_payload"),
                )
                await self.bus.publish(CHANNEL_ORDER_FAILED, failed)
                published_channels.append(CHANNEL_ORDER_FAILED)
                logger.warning(
                    "[%s] PO %s routed to %s (%s): %s",
                    event.email_id,
                    failed.po_number,
                    CHANNEL_ORDER_FAILED,
                    failed.processing_status,
                    failed.reason,
                )

        return published_channels[-1]

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Listen on `events:invoice_received` and process incoming burst events concurrently."""
        active_tasks: set[asyncio.Task[Any]] = set()

        async def _handle_payload(payload: str) -> None:
            event = InvoiceReceivedEvent.model_validate_json(payload)
            await self.process_event(event)

        async for _, data in self.bus.subscribe(CHANNEL_INVOICE_RECEIVED):
            if stop_event and stop_event.is_set():
                break
            task = asyncio.create_task(_handle_payload(data))
            active_tasks.add(task)
            task.add_done_callback(active_tasks.discard)

        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
