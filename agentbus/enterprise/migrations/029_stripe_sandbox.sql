CREATE TABLE stripe_sandbox_payment_bindings (
    tenant_id text NOT NULL,
    destination text NOT NULL CHECK (destination ~ '^[a-z0-9][a-z0-9_-]{0,63}$'),
    payment_intent_id text NOT NULL CHECK (payment_intent_id ~ '^pi_[A-Za-z0-9]{1,96}$'),
    invoice_month date NOT NULL,
    PRIMARY KEY (tenant_id, destination, payment_intent_id),
    UNIQUE (tenant_id, invoice_month),
    FOREIGN KEY (tenant_id, invoice_month) REFERENCES enterprise_invoices (tenant_id, month)
);

CREATE TABLE stripe_sandbox_subscription_bindings (
    tenant_id text PRIMARY KEY REFERENCES enterprise_subscriptions (tenant_id),
    destination text NOT NULL CHECK (destination ~ '^[a-z0-9][a-z0-9_-]{0,63}$'),
    subscription_id text NOT NULL CHECK (subscription_id ~ '^sub_[A-Za-z0-9]{1,96}$'),
    customer_id text NOT NULL CHECK (customer_id ~ '^cus_[A-Za-z0-9]{1,96}$'),
    UNIQUE (tenant_id, destination, subscription_id)
);

CREATE TABLE stripe_sandbox_refunds (
    tenant_id text NOT NULL,
    destination text NOT NULL,
    refund_id text NOT NULL CHECK (refund_id ~ '^re_[A-Za-z0-9]{1,96}$'),
    payment_intent_id text NOT NULL,
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    status text NOT NULL CHECK (status IN ('pending','requires_action','succeeded','failed','canceled')),
    event_created_at bigint NOT NULL CHECK (event_created_at > 0),
    PRIMARY KEY (tenant_id, destination, refund_id),
    FOREIGN KEY (tenant_id, destination, payment_intent_id)
        REFERENCES stripe_sandbox_payment_bindings (tenant_id, destination, payment_intent_id)
);

CREATE INDEX stripe_sandbox_refunds_by_payment
    ON stripe_sandbox_refunds (tenant_id, destination, payment_intent_id, refund_id);

CREATE TABLE stripe_sandbox_cancellations (
    tenant_id text NOT NULL,
    destination text NOT NULL,
    subscription_id text NOT NULL,
    ended_at bigint NOT NULL CHECK (ended_at > 0),
    PRIMARY KEY (tenant_id, destination, subscription_id),
    FOREIGN KEY (tenant_id, destination, subscription_id)
        REFERENCES stripe_sandbox_subscription_bindings (tenant_id, destination, subscription_id)
);

CREATE TABLE stripe_sandbox_webhook_receipts (
    tenant_id text NOT NULL REFERENCES organizations (id),
    destination text NOT NULL CHECK (destination ~ '^[a-z0-9][a-z0-9_-]{0,63}$'),
    event_id text NOT NULL CHECK (event_id ~ '^evt_[A-Za-z0-9]{1,96}$'),
    event_type text NOT NULL CHECK (event_type IN
        ('refund.created', 'refund.updated', 'refund.failed', 'customer.subscription.deleted')),
    event_digest text NOT NULL CHECK (event_digest ~ '^[0-9a-f]{64}$'),
    resource_id text NOT NULL CHECK (resource_id ~ '^(pi|sub)_[A-Za-z0-9]{1,96}$'),
    disposition text NOT NULL CHECK (disposition IN ('applied', 'ignored', 'review_required')),
    reason text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, destination, event_id)
);

CREATE INDEX stripe_sandbox_receipts_review
    ON stripe_sandbox_webhook_receipts (tenant_id, destination, resource_id)
    WHERE disposition = 'review_required';

SELECT apply_tenant_rls('stripe_sandbox_payment_bindings'::regclass);
SELECT apply_tenant_rls('stripe_sandbox_subscription_bindings'::regclass);
SELECT apply_tenant_rls('stripe_sandbox_refunds'::regclass);
SELECT apply_tenant_rls('stripe_sandbox_cancellations'::regclass);
SELECT apply_tenant_rls('stripe_sandbox_webhook_receipts'::regclass);

GRANT SELECT ON stripe_sandbox_payment_bindings, stripe_sandbox_subscription_bindings TO syndra_enterprise_service;
GRANT SELECT, INSERT ON stripe_sandbox_refunds, stripe_sandbox_cancellations, stripe_sandbox_webhook_receipts
    TO syndra_enterprise_service;
GRANT UPDATE (status, event_created_at) ON stripe_sandbox_refunds TO syndra_enterprise_service;
