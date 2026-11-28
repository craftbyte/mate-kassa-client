"""The lookup of spec 4.3: what a string from the scanner or the card reader means."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from till import queries
from till.db import Database


@dataclass(frozen=True)
class ScanResult:
    kind: Literal["barcode", "username", "unknown"]
    text: str  # barcode: the string as read; username: the shown name; unknown: the string as read
    product_id: str | None = None  # barcode only
    account_id: str | None = None  # username only
    has_pin: bool = False  # username only


# Runs in a worker thread, so it may query the database.
Lookup = Callable[[Database, str], ScanResult]


def lookup(db: Database, text: str) -> ScanResult:
    """Sort a string into product barcode, username or unknown.

    The product is asked first, so a string that is both is the product.
    """
    with db.read() as conn:
        product_id = queries.find_barcode(conn, text)
        if product_id is not None:
            return ScanResult(kind="barcode", text=text, product_id=product_id)
        account = queries.find_account_by_shown_name(conn, text.strip().lower())
    if account is not None:
        return ScanResult(
            kind="username",
            text=account.shown_name,
            account_id=account.account_id,
            has_pin=account.has_pin,
        )
    return ScanResult(kind="unknown", text=text)
