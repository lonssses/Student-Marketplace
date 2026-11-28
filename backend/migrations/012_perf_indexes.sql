-- Migration 012: Performance indexes
-- Fixes sequential scans discovered in production profiling.

-- purchases.buyer_id: used in seller review aggregate (JOIN in catalog)
CREATE INDEX IF NOT EXISTS idx_purchases_buyer
    ON purchases (buyer_id);

-- seller_reviews: needed for seller rating aggregate in catalog
CREATE INDEX IF NOT EXISTS idx_seller_reviews_purchase
    ON seller_reviews (purchase_id);

-- price_offers: filtering pending offers by seller (inject_cart context processor)
CREATE INDEX IF NOT EXISTS idx_price_offers_seller_status
    ON price_offers (status)
    WHERE status = 'Pending';

-- product_bookings: active booking lookup by product (LATERAL in catalog)
CREATE INDEX IF NOT EXISTS idx_bookings_product_expires
    ON product_bookings (product_id, expires_at);

-- liked_products: EXISTS check per viewer per product
CREATE INDEX IF NOT EXISTS idx_liked_products_student_product
    ON liked_products (student_id, product_id);

-- product_ratings: aggregate per product + per viewer
CREATE INDEX IF NOT EXISTS idx_product_ratings_product
    ON product_ratings (product_id);
