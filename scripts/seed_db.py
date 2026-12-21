"""Seed PostgreSQL master tables from Excel workbooks using pandas and openpyxl."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import sys

import pandas as pd
from sqlalchemy.ext.asyncio import AsyncSession

# Allow running directly via `python scripts/seed_db.py`
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.database import AsyncSessionLocal, init_db
from app.models import Customer, Item


def _clean_str(val) -> str | None:
    if pd.isna(val):
        return None
    s = str(val).strip()
    if not s or s.upper() == "NULL" or s.lower() == "nan":
        return None
    return s


def _clean_warehouse_code(val) -> str | None:
    if pd.isna(val):
        return None
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return _clean_str(val)


def _clean_int(val) -> int | None:
    if val is None or pd.isna(val):
        return None
    if isinstance(val, str):
        s = val.strip()
        if not s or s.upper() == "NULL" or s.lower() == "nan":
            return None
        return int(float(s))
    return int(val)


def _clean_phone(val) -> str | None:
    if pd.isna(val):
        return None
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return _clean_str(val)


def _clean_datetime(val) -> datetime:
    if pd.isna(val):
        return datetime.now(timezone.utc).replace(tzinfo=None)
    if isinstance(val, pd.Timestamp):
        return val.to_pydatetime().replace(tzinfo=None)
    if isinstance(val, datetime):
        return val.replace(tzinfo=None)
    return pd.to_datetime(val).to_pydatetime().replace(tzinfo=None)


async def seed_customers(session: AsyncSession, xlsx_path: Path) -> int:
    """Upsert customers from Dummy_Customer_Data.xlsx (sheet: Customers)."""
    df = pd.read_excel(xlsx_path, sheet_name="Customers", engine="openpyxl")
    count = 0
    for row in df.to_dict(orient="records"):
        customer_no = int(row["CustomerNo"])
        existing = await session.get(Customer, customer_no)
        payload = {
            "customer_name": str(row["CustomerName"]).strip(),
            "street_address": _clean_str(row.get("StreetAddress")),
            "city": _clean_str(row.get("City")),
            "state": _clean_str(row.get("State")),
            "zip_code": _clean_str(row.get("ZipCode")),
            "country": _clean_str(row.get("Country")),
            "customer_phone": _clean_phone(row.get("CustomerPhone")),
            "customer_email": _clean_str(row.get("CustomerEmail")),
            "updated_at": _clean_datetime(row.get("UpdatedAt")),
        }
        if existing:
            for field, value in payload.items():
                setattr(existing, field, value)
        else:
            session.add(Customer(customer_no=customer_no, **payload))
        count += 1
    return count


async def seed_items(session: AsyncSession, xlsx_path: Path) -> int:
    """Upsert items from Dummy_Items_Data.xlsx (sheet: Items)."""
    df = pd.read_excel(xlsx_path, sheet_name="Items", engine="openpyxl")
    count = 0
    for row in df.to_dict(orient="records"):
        item_id = int(row["ItemID"])
        desc = str(row["ItemDescription"]).strip()
        lifecycle = str(row["ProductLifecycleStateID"]).strip().upper()
        stock_qty = 0 if lifecycle in {"OBSOLETE", "DISCONTINUED"} else 100
        is_rx = "(RX)" in desc.upper()
        is_obsolete = lifecycle in {"OBSOLETE", "DISCONTINUED"}
        is_supplemental = "SUPPLEMENTAL" in desc.upper() or bool(
            _clean_int(row.get("IsSupplemental"))
        )
        supplemental_item_id = _clean_int(row.get("SupplementalItemID"))
        is_superseded = bool(_clean_int(row.get("IsSuperseded")))
        superseded_items = _clean_int(row.get("SupersededItems"))

        existing = await session.get(Item, item_id)
        payload = {
            "item_description": desc,
            "product_lifecycle_state_id": lifecycle,
            "default_warehouse_code": _clean_warehouse_code(row.get("DefaultWarehouseCode")),
            "essential_product_flag": bool(int(row.get("EssentialProductFlag") or 0)),
            "item_category_description": _clean_str(row.get("ItemCategoryDesription")),
            "item_category": _clean_str(row.get("ItemCategory")),
            "stock_qty": stock_qty,
            "unit_price": Decimal("50.00"),
            "is_rx": is_rx,
            "is_obsolete": is_obsolete,
            "is_supplemental": is_supplemental,
            "supplemental_item_id": supplemental_item_id,
            "is_superseded": is_superseded,
            "superseded_items": superseded_items,
            "updated_at": _clean_datetime(row.get("UpdatedAt")),
        }
        if existing:
            for field, value in payload.items():
                setattr(existing, field, value)
        else:
            session.add(Item(item_id=item_id, **payload))
        count += 1
    return count


async def run_seed(data_dir: Path | None = None, reset_tables: bool = False) -> tuple[int, int]:
    """Initialize schema (if needed) and seed customers and items."""
    base_dir = data_dir or (PROJECT_ROOT / "data")
    customers_file = base_dir / "Dummy_Customer_Data.xlsx"
    items_file = base_dir / "Dummy_Items_Data.xlsx"

    if not customers_file.exists():
        raise FileNotFoundError(f"Missing customer Excel file: {customers_file}")
    if not items_file.exists():
        raise FileNotFoundError(f"Missing items Excel file: {items_file}")

    await init_db()

    async with AsyncSessionLocal() as session:
        async with session.begin():
            if reset_tables:
                # Useful for re-running clean burst tests
                from sqlalchemy import delete
                from app.models import BusinessOrderLog, SalesOrderHeader, SalesOrderLine, Shipment

                await session.execute(delete(Shipment))
                await session.execute(delete(SalesOrderLine))
                await session.execute(delete(SalesOrderHeader))
                await session.execute(delete(BusinessOrderLog))

            cust_count = await seed_customers(session, customers_file)
            item_count = await seed_items(session, items_file)

    return cust_count, item_count


def main() -> None:
    reset = "--reset" in sys.argv
    cust_count, item_count = asyncio.run(run_seed(reset_tables=reset))
    print(f"Seeded {cust_count} customers and {item_count} items into PostgreSQL.")


if __name__ == "__main__":
    main()
