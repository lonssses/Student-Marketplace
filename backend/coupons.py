"""Student promo coupons validation and discount calculation."""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP


class CouponError(ValueError):
    """Raised when a promo code cannot be applied."""


def normalize_code(code: str) -> str:
    return (code or "").strip().upper()


def validate_coupon(conn, code: str, subtotal: Decimal) -> dict:
    """Validate an active coupon against the database and order subtotal."""
    normalized = normalize_code(code)
    if not normalized:
        raise CouponError("Enter a promo code.")

    coupon = conn.execute(
        """
        SELECT coupon_id, code, discount_type, discount_value, min_order, is_active, expires_at
        FROM coupons
        WHERE code = ?
          AND is_active = TRUE
          AND expires_at > CURRENT_TIMESTAMP
        """,
        (normalized,),
    ).fetchone()
    if not coupon:
        raise CouponError("Invalid or expired promo code.")

    min_order = Decimal(str(coupon["min_order"]))
    if subtotal < min_order:
        raise CouponError(f"Minimum order of {min_order:,.2f} ₸ required for {normalized}.".replace(",", " "))

    return dict(coupon)


def calculate_discount(coupon: dict | None, subtotal: Decimal) -> Decimal:
    """Calculate discount amount capped at subtotal."""
    if not coupon or subtotal <= 0:
        return Decimal("0.00")

    value = Decimal(str(coupon["discount_value"]))
    if coupon["discount_type"] == "percent":
        discount = (subtotal * value / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    else:
        discount = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    return min(discount, subtotal)
