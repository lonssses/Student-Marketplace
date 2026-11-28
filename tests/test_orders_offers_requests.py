"""Integration and unit tests for multi-item orders, promo coupons, price offers, and requests board."""
import importlib
import os
import re
import unittest
import uuid
from decimal import Decimal
from unittest.mock import patch

from psycopg2 import sql

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-ci-only")

from backend import coupons, database, offers, orders, requests_board
from backend.payments import CheckoutError

web = importlib.import_module("backend.app")


def csrf_token_for(client, path="/register"):
    html = client.get(path).get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    if not match:
        raise AssertionError(f"No CSRF token found on {path}")
    return match.group(1)


def post_form(client, path, data=None, **kwargs):
    payload = dict(data or {})
    payload.setdefault("csrf_token", csrf_token_for(client))
    return client.post(path, data=payload, **kwargs)


class FeatureUnitTests(unittest.TestCase):
    def setUp(self):
        self.client = web.app.test_client()

    def test_coupon_discount_calculations(self):
        percent_coupon = {"discount_type": "percent", "discount_value": Decimal("10.00")}
        fixed_coupon = {"discount_type": "fixed", "discount_value": Decimal("500.00")}

        self.assertEqual(coupons.calculate_discount(percent_coupon, Decimal("2500.00")), Decimal("250.00"))
        self.assertEqual(coupons.calculate_discount(fixed_coupon, Decimal("2500.00")), Decimal("500.00"))
        # Discount must never exceed subtotal
        self.assertEqual(coupons.calculate_discount(fixed_coupon, Decimal("300.00")), Decimal("300.00"))
        self.assertEqual(coupons.calculate_discount(None, Decimal("1000.00")), Decimal("0.00"))
        self.assertEqual(coupons.normalize_code("  student10 "), "STUDENT10")

    def test_protected_routes_require_login_and_csrf(self):
        resp = self.client.get("/offers")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])

        # /cart/checkout works for guests too, but still enforces CSRF
        self.assertEqual(self.client.post("/cart/checkout", data={}).status_code, 400)

        for path in ("/items/1/offer", "/requests", "/requests/1/respond"):
            # Missing CSRF -> 400
            self.assertEqual(self.client.post(path, data={}).status_code, 400)
            # Valid CSRF without login -> redirect to /login
            resp = post_form(self.client, path, {})
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/login", resp.headers["Location"])

    def test_pickup_locations_and_status_validation_without_db(self):
        with self.assertRaises(CheckoutError):
            orders.checkout_cart(
                None,
                buyer_id=1,
                pickup_location="Unknown Spot",
                card_id=str(uuid.uuid4()),
                wallet_hash="hash",
                reference=str(uuid.uuid4()),
            )
        with self.assertRaises(CheckoutError):
            orders.update_order_item_status(None, order_item_id=1, seller_id=1, new_status="Invalid")
        with self.assertRaises(offers.OfferError):
            offers.make_offer(None, product_id=1, buyer_id=2, raw_price="-100")
        with self.assertRaises(offers.OfferError):
            offers.respond_to_offer(None, offer_id=1, seller_id=1, decision="maybe")
        with self.assertRaises(requests_board.RequestBoardError):
            requests_board.create_request(None, student_id=1, category_id=1, title="", description="desc", raw_budget="1000")
        with self.assertRaises(requests_board.RequestBoardError):
            requests_board.update_request_status(None, request_id=1, student_id=1, new_status="Bogus")

    def test_requests_board_renders_with_mocked_db(self):
        class FakeConn:
            def execute(self, query, params=()):
                class Result:
                    def fetchall(self_inner):
                        return []
                return Result()
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass

        with patch("backend.app.connect", return_value=FakeConn()):
            resp = self.client.get("/requests")
            self.assertEqual(resp.status_code, 200)
            self.assertIn(b"Looking For Requests", resp.data)


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "TEST_DATABASE_URL is not set")
class FeaturePostgreSQLTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = f"test_feat_{uuid.uuid4().hex[:10]}"
        cls.base_url = os.environ["TEST_DATABASE_URL"]
        sep = "&" if "?" in cls.base_url else "?"
        cls.test_url = f"{cls.base_url}{sep}options=-csearch_path%3D{cls.schema}"
        os.environ["DATABASE_URL"] = cls.test_url
        if getattr(database, "_pool", None) is not None:
            database._pool.closeall()
            database._pool = None
        with database.psycopg2.connect(cls.base_url) as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(cls.schema)))
        database.initialize_database()

    @classmethod
    def tearDownClass(cls):
        if getattr(database, "_pool", None) is not None:
            database._pool.closeall()
            database._pool = None
        with database.psycopg2.connect(cls.base_url) as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(cls.schema)))

    def setUp(self):
        os.environ["DATABASE_URL"] = self.test_url
        self.client = web.app.test_client()

    def sign_in(self, student_index=2, client=None):
        with (client or self.client).session_transaction() as sess:
            sess["student_id"] = student_index

    def create_listing(self, seller_index=1, name="Test Textbook", price="3000.00"):
        self.sign_in(seller_index)
        post_form(self.client, "/listing", {
            "category_id": "2",
            "product_name": name,
            "description": "Integration test listing",
            "price": price,
            "item_condition": "Good",
        })
        with database.connect() as conn:
            return conn.execute("SELECT MAX(product_id) FROM products").fetchone()[0]

    def test_price_offer_accept_and_multi_item_cart_checkout_with_coupon(self):
        p1 = self.create_listing(seller_index=1, name="Discrete Math Book", price="3000.00")
        p2 = self.create_listing(seller_index=4, name="USB-C Cable", price="2000.00")

        # Buyer 2 makes an offer on p1
        self.sign_in(2)
        resp = post_form(self.client, f"/items/{p1}/offer", {"offered_price": "2000.00", "message": "Take 2000?"})
        self.assertEqual(resp.status_code, 303)

        # Seller 1 accepts the offer
        self.sign_in(1)
        with database.connect() as conn:
            offer_id = conn.execute("SELECT offer_id FROM price_offers WHERE product_id=? AND buyer_id=2", (p1,)).fetchone()[0]
        resp = post_form(self.client, f"/offers/{offer_id}/accept")
        self.assertEqual(resp.status_code, 303)

        # Buyer 2 adds both p1 and p2 to cart, applies STUDENT10 (-10% of 4000 = 400 -> 3600)
        self.sign_in(2)
        post_form(self.client, f"/cart/toggle/{p1}")
        post_form(self.client, f"/cart/toggle/{p2}")
        resp = post_form(self.client, "/cart/coupon", {"action": "apply", "code": "STUDENT10"})
        self.assertEqual(resp.status_code, 303)

        # Add demo card for buyer 2 via API
        self.client.get(f"/checkout/{p1}")
        card_resp = self.client.post(
            "/api/demo-card",
            json={"buyer_id": 2, "holder_name": "Medetkhan Aruzhan", "number": "4242424242424242", "expiry": "12/30", "cvv": "123"},
            headers={"X-CSRFToken": csrf_token_for(self.client)},
        )
        self.assertEqual(card_resp.status_code, 201)
        card_id = card_resp.json["card"]["card_id"]

        # Checkout entire cart
        checkout_resp = post_form(self.client, "/cart/checkout", {
            "pickup_location": "Main Campus Atrium",
            "card_id": card_id,
            "payment_reference": str(uuid.uuid4()),
            "demo_result": "approved",
        })
        self.assertEqual(checkout_resp.status_code, 303)
        self.assertIn("/orders", checkout_resp.headers["Location"])

        with database.connect() as conn:
            order = conn.execute("SELECT * FROM orders WHERE buyer_id=2 ORDER BY order_id DESC LIMIT 1").fetchone()
            self.assertEqual(Decimal(str(order["subtotal"])), Decimal("4000.00"))
            self.assertEqual(Decimal(str(order["discount_amount"])), Decimal("400.00"))
            self.assertEqual(Decimal(str(order["total_amount"])), Decimal("3600.00"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cart_items WHERE student_id=2").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT status FROM products WHERE product_id=?", (p1,)).fetchone()[0], "Sold")

    def test_requests_board_and_foreign_key_cascade(self):
        p_offer = self.create_listing(seller_index=1, name="Casio FX-991", price="4500.00")
        self.sign_in(3)
        resp = post_form(self.client, "/requests", {
            "category_id": "1",
            "title": "Need scientific calculator",
            "description": "For calculus exam next week",
            "max_budget": "5000",
        })
        self.assertEqual(resp.status_code, 303)

        with database.connect() as conn:
            req_id = conn.execute("SELECT MAX(request_id) FROM item_requests").fetchone()[0]

        self.sign_in(1)
        resp = post_form(self.client, f"/requests/{req_id}/respond", {
            "product_id": str(p_offer),
            "message": "I have a Casio FX-991 available!",
        })
        self.assertEqual(resp.status_code, 303)

        # Verify cascade delete when request is deleted
        with database.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM request_responses WHERE request_id=?", (req_id,)).fetchone()[0], 1)
            conn.execute("DELETE FROM item_requests WHERE request_id=?", (req_id,))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM request_responses WHERE request_id=?", (req_id,)).fetchone()[0], 0)

    def test_catalog_price_filter_and_sort(self):
        resp = self.client.get("/?min_price=2000&max_price=6000&sort=price_desc")
        self.assertEqual(resp.status_code, 200)
