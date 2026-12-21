"""Normalized fuzzy customer matching service using RapidFuzz."""

from dataclasses import dataclass
import re

from rapidfuzz import fuzz
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Customer
from app.schemas import CustomerMatchCandidate, CustomerMatchResponse

_ABBREVIATIONS: dict[str, str] = {
    "st": "street",
    "str": "street",
    "rd": "road",
    "ave": "avenue",
    "av": "avenue",
    "blvd": "boulevard",
    "ste": "suite",
    "ln": "lane",
    "dr": "drive",
    "ct": "court",
    "pkwy": "parkway",
    "hwy": "highway",
    "cir": "circle",
    "pl": "place",
    "n": "north",
    "s": "south",
    "e": "east",
    "w": "west",
    "ne": "northeast",
    "nw": "northwest",
    "se": "southeast",
    "sw": "southwest",
}

_ABBR_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in _ABBREVIATIONS) + r")\b"
)
_STREET_NUM_PATTERN = re.compile(r"^\s*(\d+)\b")
_ZIP5_PATTERN = re.compile(r"\b(\d{5})(?:-\d{4})?\b")


@dataclass
class NormalizedAddress:
    normalized_text: str
    street_number: str | None
    zip5: str | None


def normalize_text(text: str | None) -> str:
    """Lowercase, strip punctuation, standardize street/directional abbreviations, collapse spaces."""
    if not text:
        return ""
    cleaned = re.sub(r"[^\w\s]", " ", text.lower())
    cleaned = _ABBR_PATTERN.sub(lambda m: _ABBREVIATIONS[m.group(1)], cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def normalize_address(text: str | None) -> NormalizedAddress:
    """Normalize an address string and extract leading street number + 5-digit ZIP."""
    raw = (text or "").strip()
    street_match = _STREET_NUM_PATTERN.match(raw)
    zip_match = _ZIP5_PATTERN.search(raw)
    return NormalizedAddress(
        normalized_text=normalize_text(raw),
        street_number=street_match.group(1) if street_match else None,
        zip5=zip_match.group(1) if zip_match else None,
    )


def _extract_zip5(zip_code: str | None, address: str | None) -> str | None:
    if zip_code:
        m = _ZIP5_PATTERN.search(zip_code)
        if m:
            return m.group(1)
    if address:
        m = _ZIP5_PATTERN.search(address)
        if m:
            return m.group(1)
    return None


async def match_customer(
    session: AsyncSession,
    *,
    name: str | None = None,
    address: str | None = None,
    city: str | None = None,
    state: str | None = None,
    zip_code: str | None = None,
) -> CustomerMatchResponse:
    """Resolve a customer record using ZIP/city-state pre-filtering and RapidFuzz scoring."""
    query_zip5 = _extract_zip5(zip_code, address)
    norm_addr = normalize_address(address)
    norm_name = normalize_text(name)

    if not norm_addr.normalized_text and not norm_name:
        return CustomerMatchResponse(
            matched_customer_no=None,
            confidence=0.0,
            needs_manual_review=True,
            reason="Missing customer name and address for matching",
            candidates=[],
        )

    candidates: list[Customer] = []

    # 1. Pre-filter by 5-digit ZIP code
    if query_zip5:
        stmt = select(Customer).where(
            func.substr(Customer.zip_code, 1, 5) == query_zip5
        )
        candidates = list((await session.execute(stmt)).scalars().all())

    # 2. Fallback to state + city if ZIP missing or OCR-garbled
    if not candidates and state and city:
        stmt = select(Customer).where(
            func.lower(Customer.state) == state.strip().lower(),
            func.lower(Customer.city) == city.strip().lower(),
        )
        candidates = list((await session.execute(stmt)).scalars().all())

    # 3. Broad fallback (state only or full table scan) so top-3 suggestions are still generated
    if not candidates and state:
        stmt = select(Customer).where(
            func.lower(Customer.state) == state.strip().lower()
        )
        candidates = list((await session.execute(stmt)).scalars().all())

    if not candidates:
        candidates = list((await session.execute(select(Customer))).scalars().all())

    if not candidates:
        return CustomerMatchResponse(
            matched_customer_no=None,
            confidence=0.0,
            needs_manual_review=True,
            reason="No customer records found in master database",
            candidates=[],
        )

    scored: list[tuple[CustomerMatchCandidate, bool, bool]] = []
    for cust in candidates:
        cand_addr = normalize_address(cust.street_address)
        cand_name = normalize_text(cust.customer_name)
        cand_zip5 = _extract_zip5(cust.zip_code, cust.street_address)

        if norm_addr.normalized_text and cand_addr.normalized_text:
            addr_score = float(
                fuzz.token_sort_ratio(norm_addr.normalized_text, cand_addr.normalized_text)
            )
        else:
            addr_score = 0.0

        if norm_name and cand_name:
            name_score = float(fuzz.token_sort_ratio(norm_name, cand_name))
        else:
            name_score = 0.0

        if norm_addr.normalized_text and norm_name:
            weighted_score = 0.70 * addr_score + 0.30 * name_score
        elif norm_addr.normalized_text:
            weighted_score = addr_score
        else:
            weighted_score = name_score

        # Exact digit safety check: mismatching leading street numbers caps confidence at 0.70
        street_mismatch = bool(
            norm_addr.street_number
            and cand_addr.street_number
            and norm_addr.street_number != cand_addr.street_number
        )
        if street_mismatch:
            weighted_score = min(weighted_score, 70.0)

        exact_street_and_zip = bool(
            norm_addr.street_number
            and cand_addr.street_number
            and norm_addr.street_number == cand_addr.street_number
            and query_zip5
            and cand_zip5
            and query_zip5 == cand_zip5
        )

        cand_out = CustomerMatchCandidate(
            customer_no=cust.customer_no,
            customer_name=cust.customer_name,
            street_address=cust.street_address,
            city=cust.city,
            state=cust.state,
            zip_code=cust.zip_code,
            score=round(weighted_score, 2),
            confidence=round(weighted_score / 100.0, 4),
            street_number_mismatch=street_mismatch,
        )
        scored.append((cand_out, exact_street_and_zip, street_mismatch))

    scored.sort(key=lambda pair: pair[0].score, reverse=True)
    top3 = [pair[0] for pair in scored[:3]]
    top_cand, top_exact_street_zip, top_mismatch = scored[0]
    second_score = scored[1][0].score if len(scored) > 1 else 0.0
    clear_lead = (len(scored) == 1) or ((top_cand.score - second_score) >= 5.0)

    if (
        not top_mismatch
        and top_cand.score >= 85.0
        and (clear_lead or top_exact_street_zip)
    ):
        return CustomerMatchResponse(
            matched_customer_no=top_cand.customer_no,
            confidence=top_cand.confidence,
            needs_manual_review=False,
            reason=f"Matched customer {top_cand.customer_no} ({top_cand.customer_name}) at {top_cand.confidence:.2f}",
            candidates=top3,
        )

    suggestion_text = "; ".join(
        f"{c.customer_no} {c.customer_name} ({c.confidence:.2f})" for c in top3
    )
    return CustomerMatchResponse(
        matched_customer_no=None,
        confidence=top_cand.confidence,
        needs_manual_review=True,
        reason=f"Low-confidence or ambiguous customer match ({top_cand.confidence:.2f}). Top candidates: {suggestion_text}",
        candidates=top3,
    )
