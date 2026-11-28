"""Price negotiation (bargaining) offers between buyers and sellers."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation


class OfferError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def make_offer(conn, *, product_id: int, buyer_id: int, raw_price: str, message: str = "") -> int:
    """Submit a price offer on an available listing."""
    try:
        offered_price = Decimal(str(raw_price)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        raise OfferError("Enter a valid offer price.") from None

    if not offered_price.is_finite() or offered_price <= 0:
        raise OfferError("Offer price must be greater than zero.")

    clean_message = (message or "").strip()
    if len(clean_message) > 300:
        raise OfferError("Message must be 300 characters or fewer.")

    product = conn.execute(
        "SELECT product_id, seller_id, price, status FROM products WHERE product_id = ?",
        (product_id,),
    ).fetchone()
    if not product:
        raise OfferError("Listing not found.", 404)
    if product["status"] != "Available":
        raise OfferError("This listing is no longer available for offers.", 409)
    if product["seller_id"] == buyer_id:
        raise OfferError("You cannot make an offer on your own listing.", 400)
    if offered_price >= Decimal(str(product["price"])):
        raise OfferError("Your offer must be lower than the current listing price.")

    existing = conn.execute(
        """
        SELECT offer_id FROM price_offers
        WHERE product_id = ? AND buyer_id = ? AND status = 'Pending'
        """,
        (product_id, buyer_id),
    ).fetchone()
    if existing:
        conn.execute(
            """
            UPDATE price_offers
            SET offered_price = ?, message = ?, created_at = CURRENT_TIMESTAMP
            WHERE offer_id = ?
            """,
            (offered_price, clean_message, existing["offer_id"]),
        )
        return existing["offer_id"]

    row = conn.execute(
        """
        INSERT INTO price_offers (product_id, buyer_id, offered_price, message)
        VALUES (?, ?, ?, ?)
        RETURNING offer_id
        """,
        (product_id, buyer_id, offered_price, clean_message),
    ).fetchone()
    return int(row["offer_id"])


def respond_to_offer(conn, *, offer_id: int, seller_id: int, decision: str) -> None:
    """Seller accepts or declines an incoming offer."""
    if decision not in ("accept", "decline"):
        raise OfferError("Invalid offer decision.")

    offer = conn.execute(
        """
        SELECT o.offer_id, o.product_id, o.status, p.seller_id, p.status AS product_status
        FROM price_offers o
        JOIN products p ON p.product_id = o.product_id
        WHERE o.offer_id = ?
        FOR UPDATE
        """,
        (offer_id,),
    ).fetchone()
    if not offer:
        raise OfferError("Offer not found.", 404)
    if offer["seller_id"] != seller_id:
        raise OfferError("Only the seller can respond to this offer.", 403)
    if offer["status"] != "Pending":
        raise OfferError("This offer has already been processed.", 409)

    if decision == "accept":
        if offer["product_status"] != "Available":
            raise OfferError("Listing is no longer available.", 409)
        conn.execute("UPDATE price_offers SET status = 'Accepted' WHERE offer_id = ?", (offer_id,))
        conn.execute(
            """
            UPDATE price_offers
            SET status = 'Declined'
            WHERE product_id = ? AND offer_id <> ? AND status = 'Pending'
            """,
            (offer["product_id"], offer_id),
        )
    else:
        conn.execute("UPDATE price_offers SET status = 'Declined' WHERE offer_id = ?", (offer_id,))


def accepted_price_for_buyer(conn, product_id: int, buyer_id: int | None) -> Decimal | None:
    """Return agreed offer price if seller accepted an offer from this buyer."""
    if not buyer_id:
        return None
    row = conn.execute(
        """
        SELECT offered_price
        FROM price_offers
        WHERE product_id = ? AND buyer_id = ? AND status = 'Accepted'
        ORDER BY offer_id DESC
        LIMIT 1
        """,
        (product_id, buyer_id),
    ).fetchone()
    return Decimal(str(row["offered_price"])) if row else None


def get_student_offers(conn, student_id: int) -> tuple[list[dict], list[dict]]:
    """Return (incoming_offers_for_my_listings, outgoing_offers_i_made)."""
    incoming = conn.execute(
        """
        SELECT o.offer_id, o.product_id, o.offered_price, o.message, o.status, o.created_at,
               p.product_name, p.price AS original_price, p.status AS product_status,
               b.full_name AS buyer_name, b.student_number AS buyer_number
        FROM price_offers o
        JOIN products p ON p.product_id = o.product_id
        JOIN students b ON b.student_id = o.buyer_id
        WHERE p.seller_id = ?
        ORDER BY CASE o.status WHEN 'Pending' THEN 0 WHEN 'Accepted' THEN 1 ELSE 2 END, o.created_at DESC
        """,
        (student_id,),
    ).fetchall()

    outgoing = conn.execute(
        """
        SELECT o.offer_id, o.product_id, o.offered_price, o.message, o.status, o.created_at,
               p.product_name, p.price AS original_price, p.status AS product_status,
               s.full_name AS seller_name
        FROM price_offers o
        JOIN products p ON p.product_id = o.product_id
        JOIN students s ON s.student_id = p.seller_id
        WHERE o.buyer_id = ?
        ORDER BY o.created_at DESC
        """,
        (student_id,),
    ).fetchall()

    return [dict(r) for r in incoming], [dict(r) for r in outgoing]
