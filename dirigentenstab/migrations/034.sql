-- One row per browser that switched push notifications on; endpoint and keys are sealed.
CREATE TABLE IF NOT EXISTS push_subscriptions (
 id TEXT PRIMARY KEY, human_id TEXT NOT NULL, sealed BLOB NOT NULL, created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS push_subscriptions_human ON push_subscriptions(human_id, created);
-- Written before sending, so a restart never sends the same approval to the same device again.
CREATE TABLE IF NOT EXISTS push_deliveries (
 request_id TEXT NOT NULL REFERENCES escalation_requests(id) ON DELETE CASCADE,
 subscription_id TEXT NOT NULL REFERENCES push_subscriptions(id) ON DELETE CASCADE,
 created REAL NOT NULL, PRIMARY KEY(request_id, subscription_id)
);
