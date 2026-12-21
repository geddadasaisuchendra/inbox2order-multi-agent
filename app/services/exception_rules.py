"""Multi-flag exception tagging and standardized SKU comment formatting."""

FLAG_RUSH = "HIGH/RUSH"
FLAG_RX = "RX"
FLAG_OBSOLETE = "OBSOLETE"
FLAG_999 = "999"
FLAG_SUPPLEMENTAL = "SUPPLEMENTAL"
FLAG_SUPERSEDED = "SUPERSEDED"

ORDERED_FLAGS = (
    FLAG_RUSH,
    FLAG_RX,
    FLAG_OBSOLETE,
    FLAG_999,
    FLAG_SUPPLEMENTAL,
    FLAG_SUPERSEDED,
)
HOLD_TRIGGER_FLAGS = {
    FLAG_RX,
    FLAG_OBSOLETE,
    FLAG_999,
    FLAG_SUPPLEMENTAL,
    FLAG_SUPERSEDED,
}


def is_999_sku(
    item_id: str | int | None, default_warehouse_code: str | None = None
) -> bool:
    """Return True if SKU/item_id or default_warehouse_code equals '999' or starts with '999'."""
    if item_id is not None:
        sku = str(item_id).strip()
        if sku == "999" or sku.startswith("999"):
            return True
    if default_warehouse_code is not None:
        wh = str(default_warehouse_code).strip()
        if wh == "999" or wh.startswith("999"):
            return True
    return False


def add_flagged_sku(
    flagged_items_map: dict[str, list[str]], flag: str, sku_label: str
) -> None:
    """Append a SKU/label under a flag key without duplicates."""
    bucket = flagged_items_map.setdefault(flag, [])
    if sku_label not in bucket:
        bucket.append(sku_label)


def ordered_exception_flags(
    flagged_items_map: dict[str, list[str]], *, is_rush: bool = False
) -> list[str]:
    """Return sorted/canonical list of active exception flags."""
    flags: list[str] = []
    if is_rush:
        flags.append(FLAG_RUSH)
    for flag in (
        FLAG_RX,
        FLAG_OBSOLETE,
        FLAG_999,
        FLAG_SUPPLEMENTAL,
        FLAG_SUPERSEDED,
    ):
        if flagged_items_map.get(flag):
            flags.append(flag)
    return flags


def format_exception_comments(
    flagged_items_map: dict[str, list[str]],
    is_rush: bool = False,
    extra_note: str = "",
) -> str:
    """Build standardized pipe-delimited business audit comments.

    Examples:
      - RX items: 123, 124, 245
      - Obsolete items: 701, 702 | 999 items: 99901 | Supplemental items: 552
      - HIGH/RUSH order | RX items: 123, 124, 245 | Obsolete items: 701
    """
    parts: list[str] = []
    if is_rush:
        parts.append("HIGH/RUSH order")

    label_map = [
        (FLAG_RX, "RX items"),
        (FLAG_OBSOLETE, "Obsolete items"),
        (FLAG_999, "999 items"),
        (FLAG_SUPPLEMENTAL, "Supplemental items"),
        (FLAG_SUPERSEDED, "Superseded items"),
    ]
    for flag_key, prefix in label_map:
        skus = flagged_items_map.get(flag_key) or []
        if skus:
            parts.append(f"{prefix}: {', '.join(str(s) for s in skus)}")

    if extra_note and extra_note.strip():
        parts.append(extra_note.strip())

    return " | ".join(parts)
