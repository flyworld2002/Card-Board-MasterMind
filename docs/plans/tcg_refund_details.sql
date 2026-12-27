-- What got refunded (the Refund box of the saved "Order Refund" message thread). Written by importer/tcg_refunds.py.
CREATE TABLE IF NOT EXISTS tcg_order_refund_details (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    order_number text        NOT NULL REFERENCES tcg_orders(order_number) ON DELETE CASCADE,
    refund_date  date        NOT NULL,
    amount       numeric(10,2) NOT NULL,
    kind         text,
    note         text,
    items        jsonb       NOT NULL DEFAULT '[]'::jsonb,   -- [{product, name, set, condition, qty, amount}]
    source_file  text        NOT NULL,
    captured_at  timestamptz NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (order_number, refund_date, amount)
);
CREATE INDEX IF NOT EXISTS tcg_order_refund_details_order_idx ON tcg_order_refund_details (order_number);
ALTER TABLE tcg_order_refund_details ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "authenticated only" ON tcg_order_refund_details;
CREATE POLICY "authenticated only" ON tcg_order_refund_details FOR ALL USING (auth.role() = 'authenticated');
