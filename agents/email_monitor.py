"""Email Monitor & Ingestion Agent (Publisher).

Monitors incoming simulated or live Gmail mailbox invoice emails/attachments
(PDF/DOCX/PNG/JPG) via Gmail OAuth 2.0 (`gmail.readonly`) or IMAP, extracts
structured Markdown via Docling, and immediately publishes payloads to
`events:invoice_received` without blocking on downstream LLM or database processing.
Corrupt or missing attachments are routed directly to `events:order_failed`.
"""

import asyncio
import base64
from datetime import datetime, timezone
from email import message_from_bytes
from email.header import decode_header
import imaplib
import io
import json
import logging
import importlib.util
from pathlib import Path
import re
import tempfile
import threading
from typing import Any

from docling.datamodel.base_models import DocumentStream, InputFormat
from docling.datamodel.pipeline_options import (
    OcrMode,
    PdfPipelineOptions,
    RapidOcrOptions,
)
from docling.document_converter import (
    DocumentConverter,
    ImageFormatOption,
    PdfFormatOption,
)
import httpx
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_groq import ChatGroq
import pandas as pd
from sqlalchemy import select

from agents.bus import EventBus
from agents.events import (
    CHANNEL_INVOICE_RECEIVED,
    CHANNEL_ORDER_FAILED,
    InvoiceReceivedEvent,
    OrderFailedEvent,
)
from app.config import Settings, get_settings
from app.database import AsyncSessionLocal
from app.models import ConnectedMailbox, ProcessedEmail
from app.schemas import EmailTriageResult
from app.services.gmail_client import (
    GMAIL_API_BASE_URL,
    GmailAuthError,
    get_valid_access_token,
)

logger = logging.getLogger(__name__)

DOCLING_SUPPORTED_EXTENSIONS = {
    ".pdf",
    ".docx",
    ".html",
    ".htm",
    ".pptx",
    ".png",
    ".jpg",
    ".jpeg",
    ".tiff",
}
SPREADSHEET_EXTENSIONS = {".xlsx", ".xls", ".csv"}
ALL_ATTACHMENT_EXTENSIONS = DOCLING_SUPPORTED_EXTENSIONS | SPREADSHEET_EXTENSIONS | {".txt", ".json"}

RUSH_KEYWORDS_RE = re.compile(
    r"\b(rush|urgent|high\s+priority|expedite|next\s+day|overnight)\b",
    re.IGNORECASE,
)

TRIAGE_SYSTEM_PROMPT = """You are a fast email triage classifier for an automated B2B order intake desk.
Classify incoming emails into one of three categories:
- PROCESS: Purchase orders, invoices, order spreadsheets/PDFs, or emails containing order line items/attachments to fulfill.
- CUSTOMER_CARE: Order status inquiries, return/refund requests, complaints, shipping questions, or general correspondence with NO purchase order.
- JUNK: Security alerts, automated no-reply notifications, marketing newsletters, out-of-office auto-replies, or spam.

Also set `is_rush=true` if the subject or body mentions RUSH, URGENT, HIGH PRIORITY, EXPEDITE, NEXT DAY, or OVERNIGHT."""


def build_groq_triage_classifier(settings: Settings):
    """Build an async EmailTriageResult classifier backed by openai/gpt-oss-20b on Groq."""
    api_key = settings.effective_groq_api_key
    if not api_key:
        return None

    kwargs: dict[str, Any] = {
        "model": settings.effective_groq_triage_model,
        "api_key": api_key,
        "temperature": 0,
        "max_retries": 1,
    }
    if settings.effective_groq_base_url:
        kwargs["base_url"] = settings.effective_groq_base_url

    structured_llm = ChatGroq(**kwargs).with_structured_output(EmailTriageResult)

    async def _classify(
        *,
        sender: str,
        subject: str,
        body_preview: str,
        attachment_filenames: list[str],
    ) -> EmailTriageResult:
        prompt = (
            f"Sender: {sender}\n"
            f"Subject: {subject}\n"
            f"Attachments: {attachment_filenames}\n"
            f"Body Preview:\n{body_preview[:500]}"
        )
        res = await structured_llm.ainvoke(
            [SystemMessage(content=TRIAGE_SYSTEM_PROMPT), HumanMessage(content=prompt)]
        )
        if isinstance(res, EmailTriageResult):
            return res
        return EmailTriageResult.model_validate(res)

    return _classify

_DOCLING_CONVERTERS: dict[tuple[bool, str], DocumentConverter] = {}
_DOCLING_INIT_LOCK = threading.Lock()
_RAPID_OCR_INSTANCE = None
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def _build_ocr_options(mode: OcrMode = OcrMode.DEFAULT, text_score: float = 0.35) -> RapidOcrOptions:
    """Build English-tuned RapidOCR options using onnxruntime if installed, else torch."""
    backend = "onnxruntime" if importlib.util.find_spec("onnxruntime") else "torch"
    return RapidOcrOptions(
        backend=backend,
        mode=mode,
        lang=["en"],
        text_score=text_score,
        detect_orientation=True,
        replace_broken_text_layer=True,
    )


def get_docling_converter(
    do_ocr: bool = True,
    *,
    full_page_ocr: bool = False,
) -> DocumentConverter:
    """Return a pre-initialized, process-wide Docling DocumentConverter singleton.

    Instantiates DocumentConverter() and warms up the PDF layout/table pipeline
    once under a lock so burst email processing reuses cached models in memory.
    """
    mode_key = "full" if full_page_ocr else "default"
    cache_key = (do_ocr, mode_key)
    with _DOCLING_INIT_LOCK:
        converter = _DOCLING_CONVERTERS.get(cache_key)
        if converter is None:
            if do_ocr:
                ocr_mode = OcrMode.FULL_PAGE if full_page_ocr else OcrMode.DEFAULT
                ocr_opts = _build_ocr_options(
                    mode=ocr_mode,
                    text_score=0.25 if full_page_ocr else 0.35,
                )
                pdf_options = PdfPipelineOptions(
                    do_ocr=True,
                    do_table_structure=True,
                    images_scale=2.0,
                    ocr_options=ocr_opts,
                )
            else:
                pdf_options = PdfPipelineOptions(
                    do_ocr=False,
                    do_table_structure=True,
                )

            converter = DocumentConverter(
                format_options={
                    InputFormat.PDF: PdfFormatOption(pipeline_options=pdf_options),
                    InputFormat.IMAGE: ImageFormatOption(pipeline_options=pdf_options),
                }
            )
            converter.initialize_pipeline(InputFormat.PDF)
            _DOCLING_CONVERTERS[cache_key] = converter
        return converter


def _ocr_pdf_pages_fallback(content: bytes) -> str:
    """Direct pypdfium2 + RapidOCR fallback when Docling yields empty text on a scanned PDF."""
    global _RAPID_OCR_INSTANCE
    import pypdfium2 as pdfium
    from rapidocr import EngineType, LangDet, LangRec, RapidOCR

    with _DOCLING_INIT_LOCK:
        if _RAPID_OCR_INSTANCE is None:
            engine = (
                EngineType.ONNXRUNTIME
                if importlib.util.find_spec("onnxruntime")
                else EngineType.TORCH
            )
            _RAPID_OCR_INSTANCE = RapidOCR(
                params={
                    "Global.text_score": 0.25,
                    "Det.engine_type": engine,
                    "Det.lang_type": LangDet.CH,
                    "Cls.engine_type": engine,
                    "Rec.engine_type": engine,
                    "Rec.lang_type": LangRec.EN,
                }
            )
        ocr_reader = _RAPID_OCR_INSTANCE

    doc = pdfium.PdfDocument(io.BytesIO(content))
    try:
        page_texts: list[str] = []
        for idx in range(len(doc)):
            pil_img = doc[idx].render(scale=3.0).to_pil()
            res = ocr_reader(pil_img)
            txts = getattr(res, "txts", None) or []
            cleaned = [str(t).strip() for t in txts if str(t).strip()]
            if cleaned:
                page_texts.append("\n".join(cleaned))
        return "\n\n".join(page_texts).strip()
    finally:
        doc.close()


def _extract_spreadsheet_markdown(filename: str, content: bytes) -> str:
    """Parse .xlsx, .xls, or .csv directly via pandas into clean Markdown tables."""
    suffix = Path(filename).suffix.lower()
    try:
        if suffix == ".csv":
            df = pd.read_csv(io.BytesIO(content))
            if df.empty:
                raise ValueError(f"Empty CSV spreadsheet: {filename}")
            return df.fillna("").to_markdown(index=False)

        sheets: dict[str, pd.DataFrame] = pd.read_excel(
            io.BytesIO(content), sheet_name=None
        )
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Invalid spreadsheet ({filename}): {exc}") from exc

    sections: list[str] = []
    for sheet_name, df in sheets.items():
        if df.empty:
            continue
        md_table = df.fillna("").to_markdown(index=False)
        sections.append(f"#### Sheet: {sheet_name}\n{md_table}")
    if not sections:
        raise ValueError(f"Empty Excel workbook: {filename}")
    return "\n\n".join(sections)


def extract_attachment_bytes(
    filename: str,
    content: bytes,
    *,
    converter: DocumentConverter | None = None,
    do_ocr: bool = True,
) -> str:
    """Extract Markdown from PDF/DOCX/Images (Docling), Excel/CSV (pandas), or TXT/JSON."""
    if not content:
        raise ValueError(f"Attachment file is empty: {filename}")

    suffix = Path(filename).suffix.lower()
    if suffix in SPREADSHEET_EXTENSIONS:
        return _extract_spreadsheet_markdown(filename, content)

    if suffix in DOCLING_SUPPORTED_EXTENSIONS:
        label = "PDF" if suffix == ".pdf" else suffix.lstrip(".").upper()
        try:
            active_converter = converter or get_docling_converter(do_ocr=do_ocr)
            result = active_converter.convert(
                DocumentStream(name=filename, stream=io.BytesIO(content))
            )
            markdown = (result.document.export_to_markdown() or "").strip()
        except Exception as exc:
            raise ValueError(f"Invalid {label} attachment ({filename}): {exc}") from exc

        meaningful_text = _HTML_COMMENT_RE.sub("", markdown).strip()

        # If a scanned PDF/image yielded empty text or only <!-- image --> markers,
        # retry with full-page OCR mode (and pypdfium2 + RapidOCR fallback for PDFs).
        if len(meaningful_text) < 10 and do_ocr and suffix in {".pdf", ".png", ".jpg", ".jpeg", ".tiff"}:
            try:
                full_conv = get_docling_converter(do_ocr=True, full_page_ocr=True)
                full_res = full_conv.convert(
                    DocumentStream(name=filename, stream=io.BytesIO(content))
                )
                full_md = (full_res.document.export_to_markdown() or "").strip()
                if len(_HTML_COMMENT_RE.sub("", full_md).strip()) >= 10:
                    markdown = full_md
                    meaningful_text = _HTML_COMMENT_RE.sub("", markdown).strip()
            except Exception as exc:
                logger.warning("Full-page OCR retry failed for %s: %s", filename, exc)

        if len(meaningful_text) < 10 and do_ocr and suffix == ".pdf":
            try:
                fallback_text = _ocr_pdf_pages_fallback(content)
                if len(fallback_text.strip()) >= 10:
                    markdown = fallback_text
                    meaningful_text = markdown
            except Exception as exc:
                logger.warning("pypdfium2 OCR fallback failed for %s: %s", filename, exc)

        if len(meaningful_text) < 10:
            raise ValueError(
                f"Invalid {label} attachment ({filename}): extracted content is empty"
            )
        return markdown

    if suffix in {".txt", ".md"}:
        try:
            text = content.decode("utf-8").strip()
        except Exception as exc:
            raise ValueError(f"Unreadable text attachment ({filename}): {exc}") from exc
        if len(text) < 10:
            raise ValueError(f"Text attachment is empty or too short: {filename}")
        return text

    if suffix == ".json":
        try:
            data = json.loads(content.decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"Invalid JSON attachment ({filename}): {exc}") from exc
        if not data:
            raise ValueError(f"Empty JSON attachment: {filename}")
        return json.dumps(data, indent=2)

    raise ValueError(f"Unsupported attachment format: {suffix}")


def extract_attachment_text(
    attachment_path: Path,
    *,
    converter: DocumentConverter | None = None,
    do_ocr: bool = True,
) -> str:
    """Extract readable Markdown/text from a local attachment on disk."""
    if not attachment_path.exists() or not attachment_path.is_file():
        raise ValueError(f"Attachment file not found: {attachment_path.name}")
    return extract_attachment_bytes(
        attachment_path.name,
        attachment_path.read_bytes(),
        converter=converter,
        do_ocr=do_ocr,
    )


def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    decoded: list[str] = []
    for chunk, encoding in parts:
        if isinstance(chunk, bytes):
            decoded.append(chunk.decode(encoding or "utf-8", errors="replace"))
        else:
            decoded.append(chunk)
    return "".join(decoded)


class EmailMonitorAgent:
    """Publishes incoming email invoices to Redis Pub-Sub immediately upon arrival."""

    def __init__(
        self,
        bus: EventBus,
        settings: Settings | None = None,
        converter: DocumentConverter | None = None,
        triage_fn=None,
    ) -> None:
        self.bus = bus
        self.settings = settings or get_settings()
        # Instantiate and warm up DocumentConverter once at startup, not per email
        self.converter: DocumentConverter = converter or get_docling_converter(
            do_ocr=self.settings.docling_do_ocr
        )
        self._triage_fn = triage_fn if triage_fn is not None else build_groq_triage_classifier(
            self.settings
        )

    async def classify_email(
        self,
        *,
        sender: str,
        subject: str,
        body_preview: str,
        attachment_filenames: list[str],
    ) -> EmailTriageResult:
        """Classify email into PROCESS | CUSTOMER_CARE | JUNK and detect rush priority."""
        rush_by_keyword = bool(RUSH_KEYWORDS_RE.search(f"{subject}\n{body_preview}"))

        if self._triage_fn is not None:
            try:
                res = await self._triage_fn(
                    sender=sender,
                    subject=subject,
                    body_preview=body_preview[:500],
                    attachment_filenames=attachment_filenames,
                )
                return EmailTriageResult(
                    category=res.category,
                    is_rush=bool(res.is_rush or rush_by_keyword),
                    reason=res.reason,
                )
            except Exception as exc:
                logger.warning("Triage LLM failed (%s); falling back to heuristic", exc)

        # Deterministic heuristic fallback if Groq key is unset or temporarily unavailable
        text_l = f"{subject} {body_preview}".lower()
        if attachment_filenames:
            return EmailTriageResult(
                category="PROCESS",
                is_rush=rush_by_keyword,
                reason="Contains order/invoice attachment(s)",
            )
        if any(k in text_l for k in ("unsubscribe", "security alert", "out of office", "newsletter")):
            return EmailTriageResult(
                category="JUNK",
                is_rush=False,
                reason="Automated alert or newsletter",
            )
        if any(k in text_l for k in ("invoice number", "po number", "purchase order", "customer no")):
            return EmailTriageResult(
                category="PROCESS",
                is_rush=rush_by_keyword,
                reason="Inline order details detected",
            )
        return EmailTriageResult(
            category="CUSTOMER_CARE",
            is_rush=rush_by_keyword,
            reason="General inquiry with no purchase order attachment",
        )

    @staticmethod
    def build_bundle_markdown(
        body_text: str, parsed_attachments: list[tuple[str, str]]
    ) -> str:
        """Wrap email body and all parsed attachments in clearly labeled Markdown sections."""
        sections: list[str] = []
        clean_body = body_text.strip()
        if clean_body:
            sections.append(f"### Email Body\n{clean_body}")
        for idx, (fname, content) in enumerate(parsed_attachments, start=1):
            sections.append(f"### Attachment {idx}: {fname}\n{content.strip()}")
        return "\n\n".join(sections)

    async def _publish_extracted(
        self,
        *,
        email_id: str,
        sender: str,
        subject: str,
        attachment_name: str,
        raw_text: str,
        attachment_names: list[str] | None = None,
        is_rush: bool = False,
    ) -> str:
        names = attachment_names if attachment_names is not None else (
            [attachment_name] if attachment_name else []
        )
        event = InvoiceReceivedEvent(
            email_id=email_id,
            sender=sender,
            subject=subject,
            attachment_name=attachment_name,
            attachment_names=names,
            is_rush=is_rush,
            raw_text=raw_text,
            markdown_content=raw_text,
        )
        await self.bus.publish(CHANNEL_INVOICE_RECEIVED, event)
        logger.info(
            "[%s] Ingested %d attachment(s) '%s' (rush=%s) -> %s",
            email_id,
            len(names),
            attachment_name,
            is_rush,
            CHANNEL_INVOICE_RECEIVED,
        )
        return CHANNEL_INVOICE_RECEIVED

    async def _publish_failed(
        self,
        *,
        email_id: str,
        reason: str,
        processing_status: str = "FAILED_VALIDATION",
        email_category: str = "PROCESS",
        stage: str = "email_ingestion",
        source_attachment: str | None = None,
    ) -> str:
        failed = OrderFailedEvent(
            email_id=email_id,
            email_category=email_category,  # type: ignore[arg-type]
            source_attachment=source_attachment,
            processing_status=processing_status,  # type: ignore[arg-type]
            reason=reason,
            stage=stage,
        )
        await self.bus.publish(CHANNEL_ORDER_FAILED, failed)
        logger.warning(
            "[%s] %s (%s) -> %s: %s",
            email_id,
            email_category,
            processing_status,
            CHANNEL_ORDER_FAILED,
            reason,
        )
        return CHANNEL_ORDER_FAILED

    async def ingest_attachment_bytes(
        self,
        *,
        email_id: str,
        sender: str = "",
        subject: str = "",
        attachment_name: str | None = None,
        attachment_bytes: bytes | None = None,
        body_text: str = "",
    ) -> str:
        """Ingest raw attachment bytes (from IMAP / Outlook Graph / Gmail API) or inline body."""
        try:
            if attachment_name and attachment_bytes is not None:
                raw_text = await asyncio.to_thread(
                    extract_attachment_bytes,
                    attachment_name,
                    attachment_bytes,
                    converter=self.converter,
                    do_ocr=self.settings.docling_do_ocr,
                )
                used_name = attachment_name
            elif body_text.strip():
                raw_text = body_text.strip()
                used_name = "inline_body"
            else:
                raise ValueError("Missing invoice attachment and empty email body")
        except ValueError as exc:
            return await self._publish_failed(email_id=email_id, reason=str(exc))

        return await self._publish_extracted(
            email_id=email_id,
            sender=sender,
            subject=subject,
            attachment_name=used_name,
            raw_text=raw_text,
        )

    async def ingest_email_dict(
        self, email_payload: dict[str, Any], base_dir: Path | None = None
    ) -> str:
        """Triage and parse simulated email payload (single or multi-attachment) and publish."""
        email_id = str(email_payload.get("email_id") or "unknown-email")
        sender = str(email_payload.get("sender") or "")
        subject = str(email_payload.get("subject") or "")
        body_text = str(email_payload.get("body_text") or "").strip()

        raw_paths: list[str] = []
        if email_payload.get("attachment_paths"):
            raw_paths = [str(p) for p in email_payload["attachment_paths"]]
        elif email_payload.get("attachment_path"):
            raw_paths = [str(email_payload["attachment_path"])]

        attachment_filenames = [Path(p).name for p in raw_paths]
        triage = await self.classify_email(
            sender=sender,
            subject=subject,
            body_preview=body_text[:500],
            attachment_filenames=attachment_filenames,
        )
        if triage.category == "JUNK":
            return await self._publish_failed(
                email_id=email_id,
                reason=triage.reason,
                processing_status="IGNORED_JUNK",
                email_category="JUNK",
                stage="email_triage",
            )
        if triage.category == "CUSTOMER_CARE":
            return await self._publish_failed(
                email_id=email_id,
                reason=triage.reason,
                processing_status="MANUAL_REVIEW",
                email_category="CUSTOMER_CARE",
                stage="email_triage",
            )

        parsed_attachments: list[tuple[str, str]] = []
        errors: list[str] = []

        for rel in raw_paths:
            attachment_path = Path(rel)
            if not attachment_path.is_absolute() and base_dir is not None:
                attachment_path = base_dir / attachment_path
            try:
                content_md = await asyncio.to_thread(
                    extract_attachment_text,
                    attachment_path,
                    converter=self.converter,
                    do_ocr=self.settings.docling_do_ocr,
                )
                parsed_attachments.append((attachment_path.name, content_md))
            except ValueError as exc:
                errors.append(str(exc))

        if errors and not parsed_attachments:
            return await self._publish_failed(
                email_id=email_id,
                reason="; ".join(errors),
                source_attachment=attachment_filenames[0] if attachment_filenames else None,
            )

        if not parsed_attachments and not body_text:
            return await self._publish_failed(
                email_id=email_id,
                reason="Missing invoice attachment and empty email body",
            )

        bundle_md = self.build_bundle_markdown(body_text, parsed_attachments)
        if not parsed_attachments:
            used_names = ["inline_body"]
            primary_name = "inline_body"
        else:
            used_names = [name for name, _ in parsed_attachments]
            primary_name = ", ".join(used_names)

        return await self._publish_extracted(
            email_id=email_id,
            sender=sender,
            subject=subject,
            attachment_name=primary_name,
            attachment_names=used_names,
            is_rush=triage.is_rush,
            raw_text=bundle_md,
        )

    async def ingest_email_file(self, email_json_path: Path) -> str:
        """Load an email JSON manifest and ingest it."""
        payload = json.loads(email_json_path.read_text(encoding="utf-8"))
        return await self.ingest_email_dict(payload, base_dir=email_json_path.parent)

    async def ingest_burst(self, email_json_paths: list[Path]) -> list[str]:
        """Concurrently ingest multiple email manifests simultaneously."""
        tasks = [self.ingest_email_file(path) for path in email_json_paths]
        return list(await asyncio.gather(*tasks))

    # -----------------------------------------------------------------------
    # Live Mailbox Pollers: IMAP (Gmail & Outlook), Outlook Graph, Gmail API
    # -----------------------------------------------------------------------

    def _fetch_unread_imap_sync(self) -> list[dict[str, Any]]:
        """Synchronously fetch unread messages & attachments over IMAP SSL."""
        if not self.settings.imap_username or not self.settings.imap_password:
            raise ValueError("IMAP_USERNAME and IMAP_PASSWORD must be configured")

        fetched: list[dict[str, Any]] = []
        with imaplib.IMAP4_SSL(self.settings.imap_host, self.settings.imap_port) as conn:
            conn.login(self.settings.imap_username, self.settings.imap_password)
            conn.select(self.settings.imap_mailbox)
            status_code, data = conn.search(None, "UNSEEN")
            if status_code != "OK" or not data or not data[0]:
                return fetched

            for msg_seq in data[0].split():
                res_code, msg_data = conn.fetch(msg_seq, "(RFC822)")
                if res_code != "OK" or not msg_data:
                    continue
                raw_bytes = next(
                    (part[1] for part in msg_data if isinstance(part, tuple)), None
                )
                if not raw_bytes:
                    continue

                msg = message_from_bytes(raw_bytes)
                email_id = _decode_mime_header(msg.get("Message-ID")) or f"imap-{msg_seq.decode()}"
                sender = _decode_mime_header(msg.get("From"))
                subject = _decode_mime_header(msg.get("Subject"))

                attachment_name: str | None = None
                attachment_bytes: bytes | None = None
                body_parts: list[str] = []

                for part in msg.walk():
                    disposition = str(part.get("Content-Disposition") or "")
                    filename = _decode_mime_header(part.get_filename())
                    if filename or "attachment" in disposition.lower():
                        attachment_name = filename or "attachment.pdf"
                        attachment_bytes = part.get_payload(decode=True) or b""
                        break
                    if part.get_content_type() == "text/plain" and not attachment_name:
                        payload = part.get_payload(decode=True)
                        if payload:
                            body_parts.append(payload.decode(errors="replace"))

                fetched.append(
                    {
                        "email_id": email_id,
                        "sender": sender,
                        "subject": subject,
                        "attachment_name": attachment_name,
                        "attachment_bytes": attachment_bytes,
                        "body_text": "\n".join(body_parts),
                    }
                )
                conn.store(msg_seq, "+FLAGS", "\\Seen")
        return fetched

    async def poll_imap_once(self) -> list[str]:
        """Poll IMAP inbox once (Gmail or Outlook) and publish unread invoices concurrently."""
        messages = await asyncio.to_thread(self._fetch_unread_imap_sync)
        if not messages:
            return []
        return list(
            await asyncio.gather(*[self.ingest_attachment_bytes(**m) for m in messages])
        )

    async def poll_gmail_api_once(
        self, client: httpx.AsyncClient | None = None
    ) -> list[str]:
        """Poll unread messages & attachments from Gmail REST API using OAuth2 refresh token."""
        s = self.settings
        client_id = s.effective_google_client_id
        client_secret = s.effective_google_client_secret
        if not (client_id and client_secret and s.gmail_refresh_token):
            raise ValueError(
                "GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, and GMAIL_REFRESH_TOKEN are required"
            )

        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=20.0)
        try:
            token_resp = await http.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": s.gmail_refresh_token,
                    "grant_type": "refresh_token",
                },
            )
            token_resp.raise_for_status()
            access_token = token_resp.json()["access_token"]
            headers = {"Authorization": f"Bearer {access_token}"}

            user_base = f"{GMAIL_API_BASE_URL}/users/{s.gmail_user_id}"
            list_resp = await http.get(
                f"{user_base}/messages",
                params={"q": "is:unread", "maxResults": 20},
                headers=headers,
            )
            list_resp.raise_for_status()
            msg_refs = list_resp.json().get("messages", [])

            results: list[str] = []
            for ref in msg_refs:
                msg_id = ref["id"]
                msg_resp = await http.get(f"{user_base}/messages/{msg_id}", headers=headers)
                msg_resp.raise_for_status()
                msg = msg_resp.json()

                payload = msg.get("payload", {})
                hdrs = {
                    h["name"].lower(): h["value"]
                    for h in payload.get("headers", [])
                }

                att_parts = self._find_gmail_attachment_parts(payload)
                att_name: str | None = None
                att_bytes: bytes | None = None
                if att_parts:
                    att_name, att_bytes = await self._download_gmail_attachment(
                        http, user_base, msg_id, att_parts[0], headers
                    )

                results.append(
                    await self.ingest_attachment_bytes(
                        email_id=msg_id,
                        sender=hdrs.get("from", ""),
                        subject=hdrs.get("subject", ""),
                        attachment_name=att_name,
                        attachment_bytes=att_bytes,
                    )
                )
            return results
        finally:
            if owns_client:
                await http.aclose()

    @staticmethod
    def _find_gmail_attachment_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Recursively walk Gmail MIME payload.parts to collect ALL supported attachments."""
        found: list[dict[str, Any]] = []
        queue: list[dict[str, Any]] = [payload]
        while queue:
            part = queue.pop(0)
            filename = str(part.get("filename") or "").strip()
            body = part.get("body") or {}
            if (
                filename
                and Path(filename).suffix.lower() in ALL_ATTACHMENT_EXTENSIONS
                and (body.get("attachmentId") or body.get("data"))
            ):
                found.append(part)
            subparts = part.get("parts") or []
            queue.extend(subparts)
        return found

    @staticmethod
    def _extract_gmail_body_text(payload: dict[str, Any], snippet: str = "") -> str:
        """Extract plain-text body (or stripped HTML fallback) from Gmail MIME payload."""
        plain_parts: list[str] = []
        html_parts: list[str] = []
        queue: list[dict[str, Any]] = [payload]
        while queue:
            part = queue.pop(0)
            mime = str(part.get("mimeType") or "").lower()
            filename = str(part.get("filename") or "").strip()
            data = (part.get("body") or {}).get("data")
            if data and not filename:
                padded = data + "=" * (-len(data) % 4)
                decoded = base64.urlsafe_b64decode(padded).decode("utf-8", errors="replace").strip()
                if mime == "text/plain" and decoded:
                    plain_parts.append(decoded)
                elif mime == "text/html" and decoded:
                    html_parts.append(re.sub(r"<[^>]+>", " ", decoded).strip())
            queue.extend(part.get("parts") or [])
        if plain_parts:
            return "\n".join(plain_parts).strip()
        if html_parts:
            return "\n".join(html_parts).strip()
        return snippet.strip()

    @staticmethod
    async def _download_gmail_attachment(
        http: httpx.AsyncClient,
        user_base: str,
        msg_id: str,
        part: dict[str, Any],
        headers: dict[str, str],
    ) -> tuple[str, bytes]:
        """Download and URL-safe base64-decode a Gmail message attachment."""
        filename = str(part.get("filename") or "invoice.pdf")
        body = part.get("body") or {}
        if body.get("attachmentId"):
            att_resp = await http.get(
                f"{user_base}/messages/{msg_id}/attachments/{body['attachmentId']}",
                headers=headers,
            )
            att_resp.raise_for_status()
            encoded = att_resp.json().get("data", "")
        else:
            encoded = body.get("data", "")

        # Pad URL-safe base64 string if unpadded
        padded = encoded + "=" * (-len(encoded) % 4)
        return filename, base64.urlsafe_b64decode(padded)

    async def poll_connected_mailboxes_once(
        self,
        session_factory=None,
        http_client: httpx.AsyncClient | None = None,
    ) -> list[str]:
        """Poll all active OAuth2-connected Gmail mailboxes via Gmail REST API."""
        sf = session_factory or AsyncSessionLocal
        owns_client = http_client is None
        http = http_client or httpx.AsyncClient(timeout=20.0)
        published_channels: list[str] = []

        try:
            async with sf() as db:
                stmt = select(ConnectedMailbox).where(ConnectedMailbox.is_active.is_(True))
                mailboxes = list((await db.execute(stmt)).scalars().all())

                for mailbox in mailboxes:
                    try:
                        access_token = await get_valid_access_token(
                            db, mailbox, http_client=http, settings=self.settings
                        )
                    except GmailAuthError:
                        continue

                    headers = {"Authorization": f"Bearer {access_token}"}
                    user_base = f"{GMAIL_API_BASE_URL}/users/me"
                    list_resp = await http.get(
                        f"{user_base}/messages",
                        params={"q": "is:unread", "maxResults": 10},
                        headers=headers,
                    )
                    if list_resp.status_code >= 400:
                        logger.warning(
                            "Gmail Inbox poll failed for %s (%s): %s",
                            mailbox.email_address,
                            list_resp.status_code,
                            list_resp.text,
                        )
                        continue

                    msg_refs = list_resp.json().get("messages", [])
                    for ref in msg_refs:
                        msg_id = str(ref.get("id") or "").strip()
                        if not msg_id:
                            continue

                        if await db.get(ProcessedEmail, msg_id) is not None:
                            continue

                        msg_resp = await http.get(
                            f"{user_base}/messages/{msg_id}",
                            params={"format": "full"},
                            headers=headers,
                        )
                        if msg_resp.status_code >= 400:
                            logger.warning(
                                "Failed fetching Gmail message %s (%s): %s",
                                msg_id,
                                msg_resp.status_code,
                                msg_resp.text,
                            )
                            continue

                        msg = msg_resp.json()
                        payload = msg.get("payload") or {}
                        hdrs = {
                            str(h.get("name", "")).lower(): str(h.get("value", ""))
                            for h in (payload.get("headers") or [])
                        }
                        sender = hdrs.get("from", "")
                        subject = hdrs.get("subject", "")
                        body_text = self._extract_gmail_body_text(
                            payload, snippet=str(msg.get("snippet") or "")
                        )
                        att_parts = self._find_gmail_attachment_parts(payload)
                        att_filenames = [
                            str(p.get("filename") or "").strip() for p in att_parts
                        ]

                        # Step 1: Fast Email Triage (openai/gpt-oss-20b) BEFORE downloading attachments
                        triage = await self.classify_email(
                            sender=sender,
                            subject=subject,
                            body_preview=body_text[:500],
                            attachment_filenames=att_filenames,
                        )

                        channel_result: str | None = None
                        if triage.category == "JUNK":
                            channel_result = await self._publish_failed(
                                email_id=msg_id,
                                reason=triage.reason,
                                processing_status="IGNORED_JUNK",
                                email_category="JUNK",
                                stage="email_triage",
                            )
                        elif triage.category == "CUSTOMER_CARE":
                            channel_result = await self._publish_failed(
                                email_id=msg_id,
                                reason=triage.reason,
                                processing_status="MANUAL_REVIEW",
                                email_category="CUSTOMER_CARE",
                                stage="email_triage",
                            )
                        elif att_parts:
                            parsed_attachments: list[tuple[str, str]] = []
                            parse_errors: list[str] = []

                            for att_part in att_parts:
                                tmp_path: Path | None = None
                                try:
                                    att_name, raw_bytes = await self._download_gmail_attachment(
                                        http, user_base, msg_id, att_part, headers
                                    )
                                    suffix = Path(att_name).suffix.lower() or ".pdf"
                                    with tempfile.NamedTemporaryFile(
                                        suffix=suffix, delete=False
                                    ) as tmp:
                                        tmp.write(raw_bytes)
                                        tmp_path = Path(tmp.name)

                                    extracted_md = await asyncio.to_thread(
                                        extract_attachment_text,
                                        tmp_path,
                                        converter=self.converter,
                                        do_ocr=self.settings.docling_do_ocr,
                                    )
                                    parsed_attachments.append((att_name, extracted_md))
                                except Exception as exc:
                                    parse_errors.append(str(exc))
                                finally:
                                    if tmp_path is not None:
                                        tmp_path.unlink(missing_ok=True)

                            if parsed_attachments:
                                bundle_md = self.build_bundle_markdown(
                                    body_text, parsed_attachments
                                )
                                used_names = [n for n, _ in parsed_attachments]
                                channel_result = await self._publish_extracted(
                                    email_id=msg_id,
                                    sender=sender,
                                    subject=subject,
                                    attachment_name=", ".join(used_names),
                                    attachment_names=used_names,
                                    is_rush=triage.is_rush,
                                    raw_text=bundle_md,
                                )
                            else:
                                channel_result = await self._publish_failed(
                                    email_id=msg_id,
                                    reason="; ".join(parse_errors)
                                    or "Failed to parse invoice attachments",
                                    source_attachment=att_filenames[0]
                                    if att_filenames
                                    else None,
                                )
                        else:
                            # PROCESS email without attachments — check if inline body has order data
                            has_inline_order = bool(
                                re.search(
                                    r"\b(purchase\s+order|po\s*#|invoice\s*number|\d{5,7})\b",
                                    body_text,
                                    re.IGNORECASE,
                                )
                                and len(body_text) >= 20
                            )
                            if has_inline_order:
                                bundle_md = self.build_bundle_markdown(body_text, [])
                                channel_result = await self._publish_extracted(
                                    email_id=msg_id,
                                    sender=sender,
                                    subject=subject,
                                    attachment_name="Email Body",
                                    attachment_names=["Email Body"],
                                    is_rush=triage.is_rush,
                                    raw_text=bundle_md,
                                )
                            else:
                                channel_result = await self._publish_failed(
                                    email_id=msg_id,
                                    reason="No valid invoice attachment found in email",
                                    email_category="PROCESS",
                                )

                        published_channels.append(channel_result)
                        db.add(
                            ProcessedEmail(
                                internet_message_id=msg_id,
                                mailbox_id=mailbox.mailbox_id,
                                subject=subject[:500] if subject else None,
                                sender=sender[:255] if sender else None,
                            )
                        )
                        await db.flush()

                    mailbox.last_polled_at = datetime.now(timezone.utc)
                    await db.commit()
        finally:
            if owns_client:
                await http.aclose()

        return published_channels

    async def _run_connected_gmail_poller(
        self, stop_event: asyncio.Event | None = None
    ) -> None:
        """Background loop polling all active OAuth-connected Gmail mailboxes."""
        logger.info(
            "Starting connected Gmail OAuth poller (interval=%ss)",
            self.settings.gmail_poll_interval_seconds,
        )
        while not (stop_event and stop_event.is_set()):
            try:
                await self.poll_connected_mailboxes_once()
            except Exception as exc:
                logger.exception("Connected Gmail polling error: %s", exc)
            await asyncio.sleep(self.settings.gmail_poll_interval_seconds)

    async def _run_legacy_provider_poller(
        self, stop_event: asyncio.Event | None = None
    ) -> None:
        provider = self.settings.email_provider
        if provider == "simulated":
            logger.info("EMAIL_PROVIDER=simulated; use scripts/run_burst_test.py to inject emails.")
            return

        logger.info("Starting live EmailMonitorAgent polling provider=%s", provider)
        while not (stop_event and stop_event.is_set()):
            try:
                if provider == "imap":
                    await self.poll_imap_once()
                elif provider == "gmail_api":
                    await self.poll_gmail_api_once()
            except Exception as exc:
                logger.exception("Email polling error (%s): %s", provider, exc)

            await asyncio.sleep(self.settings.email_poll_interval_seconds)

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Run connected Gmail OAuth polling alongside configured EMAIL_PROVIDER polling."""
        await asyncio.gather(
            self._run_connected_gmail_poller(stop_event=stop_event),
            self._run_legacy_provider_poller(stop_event=stop_event),
        )
