"""Student 'Looking For' requests board and seller responses."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation


class RequestBoardError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def create_request(
    conn,
    *,
    student_id: int,
    category_id: str | int,
    title: str,
    description: str,
    raw_budget: str,
) -> int:
    """Post a new 'Looking For' request."""
    clean_title = (title or "").strip()
    clean_desc = (description or "").strip()
    if not clean_title or len(clean_title) > 120:
        raise RequestBoardError("Enter a short title (up to 120 characters).")
    if not clean_desc:
        raise RequestBoardError("Describe what you are looking for.")

    try:
        cat_id = int(category_id)
        budget = Decimal(str(raw_budget)).quantize(Decimal("0.01"))
    except (ValueError, TypeError, InvalidOperation):
        raise RequestBoardError("Choose a valid category and budget.") from None

    if not budget.is_finite() or not 0 < budget <= Decimal("99999999.99"):
        raise RequestBoardError("Budget must be a positive amount.")

    if not conn.execute("SELECT 1 FROM categories WHERE category_id = ? AND is_active", (cat_id,)).fetchone():
        raise RequestBoardError("Selected category does not exist.")

    row = conn.execute(
        """
        INSERT INTO item_requests (student_id, category_id, title, description, max_budget)
        VALUES (?, ?, ?, ?, ?)
        RETURNING request_id
        """,
        (student_id, cat_id, clean_title, clean_desc, budget),
    ).fetchone()
    return int(row["request_id"])


def list_requests(conn, *, search: str = "", category_id: str = "", status: str = "Open") -> list[dict]:
    """Fetch student requests with filtering and nested responses."""
    clauses, args = [], []
    if status and status != "All":
        clauses.append("ir.status = ?")
        args.append(status)
    if category_id:
        try:
            clauses.append("ir.category_id = ?")
            args.append(int(category_id))
        except ValueError:
            pass
    if search and search.strip():
        term = f"%{search.strip()}%"
        clauses.append("(LOWER(ir.title) LIKE LOWER(?) OR LOWER(ir.description) LIKE LOWER(?) OR LOWER(s.full_name) LIKE LOWER(?))")
        args.extend([term, term, term])

    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        """
        SELECT ir.request_id, ir.student_id, ir.category_id, ir.title, ir.description,
               ir.max_budget, ir.status, ir.created_at,
               c.category_name, s.full_name AS student_name
        FROM item_requests ir
        JOIN categories c ON c.category_id = ir.category_id
        JOIN students s ON s.student_id = ir.student_id
        """
        + where
        + " ORDER BY CASE ir.status WHEN 'Open' THEN 0 ELSE 1 END, ir.created_at DESC",
        args,
    ).fetchall()

    if not rows:
        return []

    req_ids = [int(row["request_id"]) for row in rows]
    placeholders = ", ".join(["?"] * len(req_ids))
    all_responses = conn.execute(
        f"""
        SELECT rr.request_id, rr.response_id, rr.responder_id, rr.product_id,
               rr.message, rr.created_at,
               s.full_name AS responder_name, p.product_name, p.price AS product_price
        FROM request_responses rr
        JOIN students s ON s.student_id = rr.responder_id
        LEFT JOIN products p ON p.product_id = rr.product_id
        WHERE rr.request_id IN ({placeholders})
        ORDER BY rr.created_at ASC
        """,
        tuple(req_ids),
    ).fetchall()

    responses_by_req: dict[int, list[dict]] = {}
    for resp in all_responses:
        responses_by_req.setdefault(int(resp["request_id"]), []).append(dict(resp))

    results = []
    for row in rows:
        req = dict(row)
        req["responses"] = responses_by_req.get(int(row["request_id"]), [])
        results.append(req)
    return results


def add_response(
    conn,
    *,
    request_id: int,
    responder_id: int,
    product_id: str | int | None,
    message: str,
) -> int:
    """Respond to an open request, optionally linking an available listing."""
    clean_msg = (message or "").strip()
    if not clean_msg or len(clean_msg) > 400:
        raise RequestBoardError("Enter a response message (up to 400 characters).")

    req = conn.execute(
        "SELECT request_id, student_id, status FROM item_requests WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    if not req:
        raise RequestBoardError("Request not found.", 404)
    if req["status"] != "Open":
        raise RequestBoardError("This request is already closed.", 409)
    if req["student_id"] == responder_id:
        raise RequestBoardError("You cannot respond to your own request.")

    linked_product_id = None
    if product_id not in (None, "", "None"):
        try:
            pid = int(product_id)
        except ValueError:
            raise RequestBoardError("Invalid linked listing.") from None
        prod = conn.execute(
            "SELECT product_id FROM products WHERE product_id = ? AND seller_id = ? AND status = 'Available'",
            (pid, responder_id),
        ).fetchone()
        if not prod:
            raise RequestBoardError("You can only link one of your own available listings.")
        linked_product_id = pid

    row = conn.execute(
        """
        INSERT INTO request_responses (request_id, responder_id, product_id, message)
        VALUES (?, ?, ?, ?)
        RETURNING response_id
        """,
        (request_id, responder_id, linked_product_id, clean_msg),
    ).fetchone()
    return int(row["response_id"])


def update_request_status(conn, *, request_id: int, student_id: int, new_status: str) -> None:
    """Allow the author to mark a request as Fulfilled or Closed."""
    if new_status not in ("Fulfilled", "Closed", "Open"):
        raise RequestBoardError("Invalid request status.")
    req = conn.execute(
        "SELECT student_id FROM item_requests WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    if not req:
        raise RequestBoardError("Request not found.", 404)
    if req["student_id"] != student_id:
        raise RequestBoardError("Only the author can update this request.", 403)
    conn.execute("UPDATE item_requests SET status = ? WHERE request_id = ?", (new_status, request_id))
