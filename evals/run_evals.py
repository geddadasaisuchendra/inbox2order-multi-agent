"""Lightweight, repeatable Agent Evaluation Suite runner (`python -m evals.run_evals`)."""

import argparse
import asyncio
from collections import Counter
import json
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any

from httpx import ASGITransport, AsyncClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agents.bus import InMemoryEventBus
from agents.email_monitor import EmailMonitorAgent, RUSH_KEYWORDS_RE
from agents.extraction_agent import (
    ExtractionValidationAgent,
    _normalize_batch_result,
)
from app.config import Settings, get_settings
from app.database import Base, create_engine_and_sessionmaker, get_db
from app.main import app
from app.schemas import (
    EmailOrderBatch,
    EmailTriageResult,
    InvoiceLine,
    PurchaseOrder,
)
from scripts.seed_db import seed_customers, seed_items

GOLDEN_PATH = Path(__file__).resolve().parent / "golden_dataset.json"
RESULTS_PATH = Path(__file__).resolve().parent / "last_eval_results.json"


class _DummyConverter:
    """Placeholder converter so evals never spend startup time loading Docling weights."""


def _offline_triage_fn():
    async def _triage(
        *,
        sender: str,
        subject: str,
        body_preview: str,
        attachment_filenames: list[str],
    ) -> EmailTriageResult:
        txt = f"{subject} {body_preview}".lower()
        is_rush = bool(RUSH_KEYWORDS_RE.search(f"{subject}\n{body_preview}"))
        if any(k in txt for k in ("security alert", "unsubscribe", "catalog deals")):
            return EmailTriageResult(category="JUNK", is_rush=False, reason="Junk/alert")
        if attachment_filenames:
            return EmailTriageResult(category="PROCESS", is_rush=is_rush, reason="Has attachment")
        return EmailTriageResult(category="CUSTOMER_CARE", is_rush=is_rush, reason="Customer inquiry")

    return _triage


def _offline_batch_extractor():
    async def _extract(markdown_bundle: str) -> EmailOrderBatch:
        orders: list[PurchaseOrder] = []
        att_blocks = re.split(r"### Attachment \d+:\s*", markdown_bundle)
        for block in att_blocks[1:]:
            lines = block.splitlines()
            att_name = lines[0].strip()
            body = "\n".join(lines[1:])
            # Split multi-PO sections inside a single PDF by `---` or `PO Number:`
            po_chunks = re.split(r"\n---\n", body)
            for chunk in po_chunks:
                po_matches = list(re.finditer(r"(?:PO Number:\s*|^\|\s*)(PO-\d+)", chunk, re.MULTILINE))
                if not po_matches:
                    continue
                po_num = po_matches[0].group(1)
                cust_m = re.search(r"Customer No:\s*(\d+)", chunk)
                if not cust_m:
                    cust_m = re.search(r"\|\s*PO-\d+\s*\|\s*(\d{5,7})\s*\|", chunk)
                bill_m = re.search(r"Bill To:\s*([^,\n]+),\s*([^,\n]+),\s*([^,\n]+),\s*([A-Z]{2})\s+(\d{5})", chunk)
                ship_m = re.search(r"Ship To:\s*([^,\n]+),\s*([^,\n]+),\s*([^,\n]+),\s*([A-Z]{2})\s+(\d{5})", chunk)
                is_rush = bool(RUSH_KEYWORDS_RE.search(chunk))

                items: list[InvoiceLine] = []
                for row in chunk.splitlines():
                    # Match PDF table: | 501001 | DESC | 6 | ...
                    m = re.match(
                        r"^\|\s*(\d{5,7})\s*\|\s*([^|]+?)\s*\|\s*(\d+)\s*\|(.*)$",
                        row.strip(),
                    )
                    if m:
                        desc = m.group(2).strip()
                        rest = m.group(4)
                        items.append(
                            InvoiceLine(
                                item_id=m.group(1),
                                description=desc,
                                quantity=int(m.group(3)),
                                is_rx_on_doc="(RX)" in desc.upper(),
                                is_supplemental_on_doc="SUPPLEMENTAL" in f"{desc} {rest}".upper(),
                            )
                        )
                        continue
                    # Match Excel table: | PO-7700 | 200130 | 501002 | DESC | 10 |
                    m_xl = re.match(
                        r"^\|\s*PO-\d+\s*\|\s*\d+\s*\|\s*(\d{5,7})\s*\|\s*([^|]+?)\s*\|\s*(\d+)\s*\|$",
                        row.strip(),
                    )
                    if m_xl:
                        desc = m_xl.group(2).strip()
                        items.append(
                            InvoiceLine(
                                item_id=m_xl.group(1),
                                description=desc,
                                quantity=int(m_xl.group(3)),
                                is_rx_on_doc="(RX)" in desc.upper(),
                                is_supplemental_on_doc="SUPPLEMENTAL" in desc.upper(),
                            )
                        )

                orders.append(
                    PurchaseOrder(
                        po_number=po_num,
                        source_attachment=att_name,
                        is_rush_on_doc=is_rush,
                        customer_no=int(cust_m.group(1)) if cust_m else None,
                        bill_to_name=bill_m.group(1).strip() if bill_m else None,
                        bill_to_address=bill_m.group(2).strip() if bill_m else None,
                        bill_to_city=bill_m.group(3).strip() if bill_m else None,
                        bill_to_state=bill_m.group(4).strip() if bill_m else None,
                        bill_to_zip=bill_m.group(5).strip() if bill_m else None,
                        ship_to_name=ship_m.group(1).strip() if ship_m else None,
                        ship_to_address=ship_m.group(2).strip() if ship_m else None,
                        ship_to_city=ship_m.group(3).strip() if ship_m else None,
                        ship_to_state=ship_m.group(4).strip() if ship_m else None,
                        ship_to_zip=ship_m.group(5).strip() if ship_m else None,
                        items=items,
                    )
                )
        return _normalize_batch_result(EmailOrderBatch(orders=orders))

    return _extract


def _compare_extraction(
    expected_orders: list[dict[str, Any]], extracted_orders: list[PurchaseOrder]
) -> tuple[bool, list[str]]:
    diffs: list[str] = []
    if len(extracted_orders) != len(expected_orders):
        diffs.append(
            f"PO count mismatch: expected {len(expected_orders)}, got {len(extracted_orders)}"
        )
        return False, diffs

    actual_by_key = {
        (o.po_number.strip(), o.source_attachment.strip()): o for o in extracted_orders
    }
    for exp in expected_orders:
        key = (exp["po_number"].strip(), exp["source_attachment"].strip())
        got = actual_by_key.get(key)
        if got is None:
            diffs.append(f"Missing PO {key} in {list(actual_by_key.keys())}")
            continue
        if set(got.same_po_as_attachments) != set(exp.get("same_po_as_attachments") or []):
            diffs.append(
                f"PO {key} same_po_as_attachments: expected {exp.get('same_po_as_attachments')}, got {got.same_po_as_attachments}"
            )
        exp_items = [(str(i["item_id"]).strip(), int(i["quantity"])) for i in exp["items"]]
        got_items = [(str(i.item_id or "").strip(), int(i.quantity)) for i in got.items]
        if sorted(got_items) != sorted(exp_items):
            diffs.append(f"PO {key} items: expected {exp_items}, got {got_items}")

    return len(diffs) == 0, diffs


async def run_evaluation(offline: bool = False, pacing_seconds: float = 0.35) -> dict[str, Any]:
    cases = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    settings = get_settings()

    if not offline and not settings.effective_groq_api_key:
        raise RuntimeError(
            "GROQ_API_KEY / LLM_API_KEY is not configured. Set it in .env or pass --offline."
        )

    with tempfile.TemporaryDirectory() as tmp_dir:
        db_file = Path(tmp_dir) / "eval.db"
        engine, session_factory = create_engine_and_sessionmaker(
            f"sqlite+aiosqlite:///{db_file}"
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        data_dir = PROJECT_ROOT / "data"
        async with session_factory() as session:
            async with session.begin():
                await seed_customers(session, data_dir / "Dummy_Customer_Data.xlsx")
                await seed_items(session, data_dir / "Dummy_Items_Data.xlsx")

        async def _override_get_db():
            async with session_factory() as session:
                yield session

        app.dependency_overrides[get_db] = _override_get_db
        bus = InMemoryEventBus()
        eval_settings = Settings(
            groq_api_key=settings.groq_api_key,
            groq_model=settings.groq_model,
            groq_triage_model=settings.groq_triage_model,
            llm_api_key=settings.llm_api_key,
            llm_model=settings.llm_model,
            llm_base_url=settings.llm_base_url,
            llm_concurrency_limit=1,
            llm_pacing_seconds=0.0,
            agent_max_iterations=5,
        )

        monitor = EmailMonitorAgent(
            bus=bus,
            settings=eval_settings,
            converter=_DummyConverter(),  # type: ignore[arg-type]
            triage_fn=_offline_triage_fn() if offline else None,
        )

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://eval") as client:
            extraction = ExtractionValidationAgent(
                bus=bus,
                settings=eval_settings,
                http_client=client,
                extractor=_offline_batch_extractor() if offline else None,
            )

            triage_passes = 0
            triage_total = len(cases)
            extraction_passes = 0
            extraction_total = 0
            fuzzy_passes = 0
            fuzzy_total = 0
            flag_passes = 0
            flag_total = 0
            triage_latencies: list[float] = []
            extraction_latencies: list[float] = []
            case_reports: list[dict[str, Any]] = []

            for case in cases:
                cid = case["case_id"]
                em = case["email"]
                exp = case["expected"]
                diffs: list[str] = []

                # 1. Email Triage
                t0 = time.perf_counter()
                triage_res = await monitor.classify_email(
                    sender=em["sender"],
                    subject=em["subject"],
                    body_preview=em["body_preview"],
                    attachment_filenames=em["attachment_filenames"],
                )
                triage_ms = (time.perf_counter() - t0) * 1000.0
                triage_latencies.append(triage_ms)

                triage_ok = (
                    triage_res.category == exp["triage_category"]
                    and triage_res.is_rush == exp["is_rush"]
                )
                if triage_ok:
                    triage_passes += 1
                else:
                    diffs.append(
                        f"Triage mismatch: expected ({exp['triage_category']}, rush={exp['is_rush']}), "
                        f"got ({triage_res.category}, rush={triage_res.is_rush})"
                    )

                extract_ms: float | None = None
                if exp["triage_category"] == "PROCESS":
                    extraction_total += 1
                    flag_total += 1

                    if not offline and pacing_seconds > 0:
                        await asyncio.sleep(pacing_seconds)

                    # 2. Structured Extraction (openai/gpt-oss-120b)
                    e0 = time.perf_counter()
                    batch = _normalize_batch_result(
                        await extraction._extractor(em["markdown_bundle"])
                    )
                    extract_ms = (time.perf_counter() - e0) * 1000.0
                    extraction_latencies.append(extract_ms)

                    ext_ok, ext_diffs = _compare_extraction(exp["orders"], batch.orders)
                    if ext_ok:
                        extraction_passes += 1
                    else:
                        diffs.extend(ext_diffs)

                    # 3. Validate POs (Fuzzy Match + 5-Flag Rules)
                    dup_counts = Counter(p.po_number.strip().upper() for p in batch.orders)
                    outcomes = []
                    for po in batch.orders:
                        outcomes.append(
                            await extraction._validate_single_po(
                                client,
                                po,
                                is_rush_from_email=triage_res.is_rush,
                                duplicate_po_counts=dup_counts,
                            )
                        )

                    # Fuzzy Matcher Precision check
                    if "fuzzy_match" in exp:
                        fuzzy_total += 1
                        fm_exp = exp["fuzzy_match"]
                        first_out = outcomes[0] if outcomes else {}
                        got_cust = first_out.get("customer_no")
                        got_status = (
                            "SUCCESS"
                            if first_out.get("outcome") == "VALIDATED"
                            else first_out.get("processing_status")
                        )
                        if fm_exp["expect_manual_review"]:
                            fm_ok = (
                                first_out.get("bill_to_customer_no") is None
                                and first_out.get("ship_to_customer_no") is None
                                and got_status == "MANUAL_REVIEW"
                            )
                        else:
                            fm_ok = got_cust == fm_exp["expected_customer_no"]

                        if fm_ok:
                            fuzzy_passes += 1
                        else:
                            diffs.append(
                                f"Fuzzy match mismatch: expected cust={fm_exp['expected_customer_no']} "
                                f"review={fm_exp['expect_manual_review']}, got cust={got_cust} "
                                f"(bill={first_out.get('bill_to_customer_no')}, ship={first_out.get('ship_to_customer_no')}, status={got_status})"
                            )

                    # Exception Flag & SKU Comment Accuracy
                    actual_flags = sorted(
                        {f for o in outcomes for f in (o.get("exception_flags") or [])}
                    )
                    expected_flags = sorted(exp.get("exception_flags") or [])
                    combined_comments = " | ".join(
                        str(o.get("reason") or o.get("validation_notes") or "")
                        for o in outcomes
                    )
                    missing_substrings = [
                        sub
                        for sub in (exp.get("expected_comment_substrings") or [])
                        if sub not in combined_comments
                    ]
                    if actual_flags == expected_flags and not missing_substrings:
                        flag_passes += 1
                    else:
                        if actual_flags != expected_flags:
                            diffs.append(
                                f"Flags mismatch: expected {expected_flags}, got {actual_flags}"
                            )
                        if missing_substrings:
                            diffs.append(
                                f"Missing comment substrings {missing_substrings} in '{combined_comments}'"
                            )

                passed = len(diffs) == 0
                case_reports.append(
                    {
                        "case_id": cid,
                        "name": case["name"],
                        "passed": passed,
                        "triage_ms": round(triage_ms, 1),
                        "extraction_ms": round(extract_ms, 1) if extract_ms is not None else None,
                        "diffs": diffs,
                    }
                )
                if not offline and pacing_seconds > 0:
                    await asyncio.sleep(pacing_seconds)

        app.dependency_overrides.clear()
        await bus.close()
        await engine.dispose()

    def _pct(num: int, den: int) -> float:
        return round((num / den) * 100.0, 1) if den else 100.0

    scorecard = {
        "mode": "offline" if offline else "live_groq",
        "triage_model": eval_settings.effective_groq_triage_model,
        "extraction_model": eval_settings.effective_groq_model,
        "total_cases": len(cases),
        "cases_passed": sum(1 for r in case_reports if r["passed"]),
        "email_triage_accuracy_pct": _pct(triage_passes, triage_total),
        "extraction_accuracy_pct": _pct(extraction_passes, extraction_total),
        "fuzzy_matcher_precision_pct": _pct(fuzzy_passes, fuzzy_total),
        "exception_flag_comment_accuracy_pct": _pct(flag_passes, flag_total),
        "avg_triage_latency_ms": round(
            sum(triage_latencies) / len(triage_latencies), 1
        )
        if triage_latencies
        else 0.0,
        "avg_extraction_latency_ms": round(
            sum(extraction_latencies) / len(extraction_latencies), 1
        )
        if extraction_latencies
        else 0.0,
    }

    full_report = {"scorecard": scorecard, "cases": case_reports}
    RESULTS_PATH.write_text(json.dumps(full_report, indent=2), encoding="utf-8")
    return full_report


def _print_report(report: dict[str, Any]) -> None:
    print("\n=== AGENT EVALUATION RESULTS ===")
    for row in report["cases"]:
        status = "PASS" if row["passed"] else "FAIL"
        ext_str = f"{row['extraction_ms']}ms" if row["extraction_ms"] is not None else "—"
        print(
            f"  [{status}] {row['case_id']} | {row['name']:<46} "
            f"| triage={row['triage_ms']}ms | extract={ext_str}"
        )
        for diff in row["diffs"]:
            print(f"         -> {diff}")

    sc = report["scorecard"]
    print("\n=== EVALUATION SCORECARD ===")
    print(f"  Mode                             : {sc['mode']}")
    print(f"  Cases Passed                     : {sc['cases_passed']} / {sc['total_cases']}")
    print(f"  Email Triage Accuracy            : {sc['email_triage_accuracy_pct']}%")
    print(f"  Extraction Accuracy              : {sc['extraction_accuracy_pct']}%")
    print(f"  Fuzzy Matcher Precision          : {sc['fuzzy_matcher_precision_pct']}%")
    print(f"  Exception Flag & SKU Comment Acc : {sc['exception_flag_comment_accuracy_pct']}%")
    print(f"  Avg Triage Latency               : {sc['avg_triage_latency_ms']} ms")
    print(f"  Avg Extraction Latency           : {sc['avg_extraction_latency_ms']} ms")
    print(f"\nSaved detailed results to {RESULTS_PATH}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run multi-agent evaluation suite.")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Use deterministic local test doubles instead of calling Groq API.",
    )
    args = parser.parse_args()
    report = asyncio.run(run_evaluation(offline=args.offline))
    _print_report(report)
    if report["scorecard"]["cases_passed"] != report["scorecard"]["total_cases"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
