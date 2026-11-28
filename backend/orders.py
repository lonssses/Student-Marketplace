"""Multi-item cart checkout, order creation, and pickup status tracking."""
from __future__ import annotations

from decimal import Decimal
from uuid import UUID, uuid4

from backend.cards import current_month
from backend.coupons import CouponError, calculate_discount, validate_coupon
from backend.offers import accepted_price_for_buyer
from backend.payments import CheckoutError, calculate_seller_amounts

PICKUP_LOCATIONS = (
    "Main Campus Atrium",
    "Student Dormitory #1",
    "Library Entrance",
    "Engineering Building Lobby",
)

ITEM_STATUSES = ("Pending", "Ready for Pickup", "Completed")


def checkout_cart(
    conn,
    *,
    buyer_id: int,
    pickup_location: str,
    card_id: str | None,
    wallet_hash: str,
    coupon_code: str = "",
    reference: str,
    outcome: str = "approved",
    product_ids: list[int] | None = None,
) -> int:
    """Atomically purchase all available items in a student's or guest's cart as a single order."""
    if pickup_location not in PICKUP_LOCATIONS:
        raise CheckoutError("Choose a valid campus pickup location.")

    try:
        reference = str(UUID(str(reference)))
    except (ValueError, TypeError, AttributeError):
        raise CheckoutError("Invalid checkout reference. Please try again.") from None

    try:
        card_id = str(UUID(str(card_id)))
    except (ValueError, TypeError, AttributeError):
        raise CheckoutError("Add or select a demo card before checking out.") from None

    card = conn.execute(
        """
        SELECT * FROM demo_cards
        WHERE card_id = ? AND buyer_id = ? AND wallet_hash = ?
        FOR UPDATE
        """,
        (card_id, buyer_id, wallet_hash),
    ).fetchone()
    if not card:
        raise CheckoutError("Add a demo card for your account in this browser before checking out.")
    if (card["expiry_year"], card["expiry_month"]) < current_month():
        raise CheckoutError("Your saved test card has expired. Add a new card.")

    if outcome == "declined":
        raise CheckoutError("Demo payment declined. Choose Approved to complete the order.", 402)

    existing_order = conn.execute(
        "SELECT order_id FROM orders WHERE payment_reference = ?",
        (reference,),
    ).fetchone()
    if existing_order:
        return int(existing_order["order_id"])

    if product_ids is not None:
        clean_ids = sorted({int(pid) for pid in product_ids})
        if not clean_ids:
            raise CheckoutError("Your cart is empty.")
        placeholders = ", ".join(["?"] * len(clean_ids))
        cart_rows = conn.execute(
            f"""
            SELECT p.product_id, p.product_name, p.price, p.status, p.seller_id
            FROM products p
            WHERE p.product_id IN ({placeholders})
            ORDER BY p.product_id ASC
            FOR UPDATE OF p
            """,
            tuple(clean_ids),
        ).fetchall()
    else:
        cart_rows = conn.execute(
            """
            SELECT p.product_id, p.product_name, p.price, p.status, p.seller_id
            FROM cart_items ci
            JOIN products p ON p.product_id = ci.product_id
            WHERE ci.student_id = ?
            ORDER BY ci.cart_item_id ASC
            FOR UPDATE OF p
            """,
            (buyer_id,),
        ).fetchall()

    if not cart_rows:
        raise CheckoutError("Your cart is empty.")

    priced_items = []
    subtotal = Decimal("0.00")

    for row in cart_rows:
        if row["status"] != "Available":
            raise CheckoutError(f"'{row['product_name']}' is no longer available. Remove it from your cart first.", 409)
        if row["seller_id"] == buyer_id:
            raise CheckoutError(f"You cannot buy your own listing ('{row['product_name']}').")

        booking = conn.execute(
            "SELECT student_id FROM product_bookings WHERE product_id = ? AND expires_at > CURRENT_TIMESTAMP",
            (row["product_id"],),
        ).fetchone()
        if booking and booking["student_id"] != buyer_id:
            raise CheckoutError(f"'{row['product_name']}' is currently booked by another student.", 409)

        agreed = accepted_price_for_buyer(conn, row["product_id"], buyer_id)
        unit_price = agreed if agreed is not None else Decimal(str(row["price"]))
        subtotal += unit_price
        priced_items.append((row, unit_price))

    coupon = None
    discount_amount = Decimal("0.00")
    if coupon_code and coupon_code.strip():
        try:
            coupon = validate_coupon(conn, coupon_code, subtotal)
            discount_amount = calculate_discount(coupon, subtotal)
        except CouponError as exc:
            raise CheckoutError(str(exc), 400) from None

    total_amount = max(Decimal("0.00"), subtotal - discount_amount)

    order = conn.execute(
        """
        INSERT INTO orders (
            buyer_id, coupon_id, pickup_location, subtotal,
            discount_amount, total_amount, status, payment_reference
        )
        VALUES (?, ?, ?, ?, ?, ?, 'Pending', ?)
        RETURNING order_id
        """,
        (
            buyer_id,
            coupon["coupon_id"] if coupon else None,
            pickup_location,
            subtotal,
            discount_amount,
            total_amount,
            reference,
        ),
    ).fetchone()
    order_id = int(order["order_id"])

    for row, unit_price in priced_items:
        product_id = row["product_id"]
        fee, payout = calculate_seller_amounts(unit_price)
        conn.execute(
            """
            INSERT INTO order_items (order_id, product_id, seller_id, unit_price, item_status)
            VALUES (?, ?, ?, ?, 'Pending')
            """,
            (order_id, product_id, row["seller_id"], unit_price),
        )
        conn.execute(
            """
            INSERT INTO purchases (
                buyer_id, product_id, agreed_price, payment_method,
                payment_status, payment_reference, card_last4,
                platform_fee, seller_payout, commission_rate
            )
            VALUES (?, ?, ?, 'Demo Card', 'Demo paid', ?, ?, ?, ?, ?)
            """,
            (
                buyer_id,
                product_id,
                unit_price,
                str(uuid4()),
                card["last4"],
                fee,
                payout,
                Decimal("0.03"),
            ),
        )
        conn.execute("UPDATE products SET status = 'Sold' WHERE product_id = ?", (product_id,))
        conn.execute("DELETE FROM product_bookings WHERE product_id = ?", (product_id,))

    conn.execute("DELETE FROM cart_items WHERE student_id = ?", (buyer_id,))
    return order_id


def get_buyer_orders(conn, buyer_id: int | None = None, *, order_ids: list[int] | None = None) -> list[dict]:
    """Fetch orders placed by a student or guest session along with their line items."""
    if buyer_id:
        orders = conn.execute(
            """
            SELECT o.order_id, o.pickup_location, o.subtotal, o.discount_amount,
                   o.total_amount, o.status, o.payment_reference, o.created_at,
                   c.code AS coupon_code
            FROM orders o
            LEFT JOIN coupons c ON c.coupon_id = o.coupon_id
            WHERE o.buyer_id = ?
            ORDER BY o.created_at DESC, o.order_id DESC
            """,
            (buyer_id,),
        ).fetchall()
    elif order_ids:
        clean_ids = [int(oid) for oid in order_ids]
        placeholders = ", ".join(["?"] * len(clean_ids))
        orders = conn.execute(
            f"""
            SELECT o.order_id, o.pickup_location, o.subtotal, o.discount_amount,
                   o.total_amount, o.status, o.payment_reference, o.created_at,
                   c.code AS coupon_code
            FROM orders o
            LEFT JOIN coupons c ON c.coupon_id = o.coupon_id
            WHERE o.order_id IN ({placeholders})
            ORDER BY o.created_at DESC, o.order_id DESC
            """,
            tuple(clean_ids),
        ).fetchall()
    else:
        return []

    if not orders:
        return []

    fetched_ids = [int(o["order_id"]) for o in orders]
    ph = ", ".join(["?"] * len(fetched_ids))
    all_items = conn.execute(
        f"""
        SELECT oi.order_id, oi.order_item_id, oi.product_id, oi.unit_price, oi.item_status,
               p.product_name, s.full_name AS seller_name
        FROM order_items oi
        JOIN products p ON p.product_id = oi.product_id
        JOIN students s ON s.student_id = oi.seller_id
        WHERE oi.order_id IN ({ph})
        ORDER BY oi.order_item_id ASC
        """,
        tuple(fetched_ids),
    ).fetchall()

    items_by_order: dict[int, list[dict]] = {}
    for item in all_items:
        items_by_order.setdefault(int(item["order_id"]), []).append(dict(item))

    result = []
    for order in orders:
        order_dict = dict(order)
        order_dict["items"] = items_by_order.get(int(order["order_id"]), [])
        result.append(order_dict)
    return result


def get_seller_order_items(conn, seller_id: int) -> list[dict]:
    """Fetch incoming order items that a seller needs to hand over."""
    rows = conn.execute(
        """
        SELECT oi.order_item_id, oi.order_id, oi.product_id, oi.unit_price, oi.item_status,
               o.pickup_location, o.created_at, p.product_name, b.full_name AS buyer_name
        FROM order_items oi
        JOIN orders o ON o.order_id = oi.order_id
        JOIN products p ON p.product_id = oi.product_id
        JOIN students b ON b.student_id = o.buyer_id
        WHERE oi.seller_id = ?
        ORDER BY CASE oi.item_status WHEN 'Pending' THEN 0 WHEN 'Ready for Pickup' THEN 1 ELSE 2 END, o.created_at DESC
        """,
        (seller_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def update_order_item_status(conn, *, order_item_id: int, seller_id: int, new_status: str) -> None:
    """Allow seller to update pickup tracking status for their sold item."""
    if new_status not in ITEM_STATUSES:
        raise CheckoutError("Invalid order status.")

    item = conn.execute(
        "SELECT order_item_id, order_id, seller_id FROM order_items WHERE order_item_id = ? FOR UPDATE",
        (order_item_id,),
    ).fetchone()
    if not item:
        raise CheckoutError("Order item not found.", 404)
    if item["seller_id"] != seller_id:
        raise CheckoutError("Only the seller can update this item's pickup status.", 403)

    conn.execute(
        "UPDATE order_items SET item_status = ? WHERE order_item_id = ?",
        (new_status, order_item_id),
    )

    statuses = [
        r[0]
        for r in conn.execute(
            "SELECT item_status FROM order_items WHERE order_id = ?",
            (item["order_id"],),
        ).fetchall()
    ]
    if all(s == "Completed" for s in statuses):
        order_status = "Completed"
    elif any(s in ("Ready for Pickup", "Completed") for s in statuses):
        order_status = "Ready for Pickup"
    else:
        order_status = "Pending"

    conn.execute("UPDATE orders SET status = ? WHERE order_id = ?", (order_status, item["order_id"]))
