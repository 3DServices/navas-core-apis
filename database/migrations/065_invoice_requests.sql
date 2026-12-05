-- Migration 065: invoice requests
-- Description:
--   Token packages priced in a currency Mobile Money can't take (anything but
--   UGX and KES) are bought by invoice. The OLIWA console's "Request Invoice"
--   used to record nothing and tell the customer "Invoice ... has been sent to
--   your registered email" -- nothing was generated or sent (there is no
--   invoice or email service). This table holds a real request: what was
--   asked for, priced by the server, for which client, so 3D Services staff
--   can issue the invoice and mark it done (endpoints/invoice_requests.py).
--
-- status: open (new) -> invoiced (staff issued and sent it) | cancelled
--
-- Only adds. Safe to run more than once. Run it BEFORE deploying the code.

CREATE TABLE IF NOT EXISTS dll_invoice_requests (
    request_uid     TEXT PRIMARY KEY,
    reference       TEXT NOT NULL UNIQUE,
    client_uid      TEXT NOT NULL,
    requested_by    TEXT NOT NULL,
    token_id        TEXT NOT NULL,
    token_name      TEXT,
    quantity        INTEGER NOT NULL CHECK (quantity > 0),
    unit_price      NUMERIC(18, 2) NOT NULL,
    currency        TEXT NOT NULL,
    total           NUMERIC(18, 2) NOT NULL,
    contact_email   TEXT,
    status          TEXT NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open', 'invoiced', 'cancelled')),
    staff_note      TEXT,
    handled_by      TEXT,
    handled_at      TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_invoice_requests_client
    ON dll_invoice_requests (client_uid, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_invoice_requests_open
    ON dll_invoice_requests (created_at DESC) WHERE status = 'open';
