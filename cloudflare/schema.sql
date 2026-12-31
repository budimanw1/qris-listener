CREATE TABLE IF NOT EXISTS merchants (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL, api_key_hash TEXT NOT NULL,
  api_key_prefix TEXT NOT NULL DEFAULT '', api_key_last4 TEXT NOT NULL DEFAULT '',
  api_key_prev_hash TEXT NOT NULL DEFAULT '', api_key_prev_expires INTEGER,
  api_key_last_used_at INTEGER, extra_packages TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_merchants_api_key_hash ON merchants(api_key_hash);
CREATE INDEX IF NOT EXISTS idx_merchants_api_key_prev_hash ON merchants(api_key_prev_hash);
CREATE TABLE IF NOT EXISTS registration_lock (
  id INTEGER PRIMARY KEY CHECK (id = 1), merchant_id TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, csrf_hash TEXT NOT NULL,
  created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_merchant ON sessions(merchant_id, expires_at);
CREATE TABLE IF NOT EXISTS qris_accounts (
  id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, label TEXT NOT NULL,
  provider TEXT NOT NULL DEFAULT '', static_payload TEXT NOT NULL,
  nmid TEXT NOT NULL DEFAULT '', usable INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_qris_accounts_merchant ON qris_accounts(merchant_id, created_at);
CREATE TABLE IF NOT EXISTS pair_codes (
  code_hash TEXT PRIMARY KEY, merchant_id TEXT NOT NULL,
  expires_at INTEGER NOT NULL, used_by TEXT, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
  id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, name TEXT NOT NULL DEFAULT 'Perangkat',
  secret_ciphertext TEXT NOT NULL, device_hash TEXT, app_version TEXT,
  paired_at INTEGER NOT NULL, last_seen_at INTEGER, last_heartbeat TEXT,
  online_state INTEGER NOT NULL DEFAULT 0, revoked INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_devices_merchant ON devices(merchant_id, revoked);
CREATE TABLE IF NOT EXISTS seen_signatures (
  device_id TEXT NOT NULL, signature TEXT NOT NULL, seen_at INTEGER NOT NULL,
  PRIMARY KEY (device_id, signature)
);
CREATE TABLE IF NOT EXISTS invoices (
  id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, qris_id TEXT,
  amount INTEGER NOT NULL, unique_code INTEGER NOT NULL, payable INTEGER NOT NULL,
  description TEXT NOT NULL DEFAULT '', reference_id TEXT NOT NULL DEFAULT '',
  livemode INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'pending',
  created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
  paid_event_id TEXT, paid_at INTEGER, status_changed_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_invoices_match ON invoices(merchant_id, payable, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_invoices_pending_payable_unique
  ON invoices(merchant_id, payable) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_invoices_merchant_created ON invoices(merchant_id, created_at DESC);
CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY, device_id TEXT, merchant_id TEXT NOT NULL,
  pkg TEXT, title TEXT, text TEXT, big_text TEXT, sub_text TEXT, lines TEXT,
  group_summary INTEGER NOT NULL DEFAULT 0, posted_at INTEGER,
  received_at INTEGER NOT NULL, amount INTEGER, outcome TEXT, invoice_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_merchant ON events(merchant_id, received_at DESC);
CREATE TABLE IF NOT EXISTS webhook_endpoints (
  id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, url TEXT NOT NULL,
  secret_ciphertext TEXT NOT NULL, secret_prev_ciphertext TEXT,
  secret_prev_expires INTEGER, events TEXT NOT NULL DEFAULT '*',
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_webhook_endpoints_merchant ON webhook_endpoints(merchant_id, created_at);
CREATE TABLE IF NOT EXISTS webhook_deliveries (
  id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, endpoint_id TEXT,
  invoice_id TEXT, event_type TEXT NOT NULL, url TEXT NOT NULL,
  payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
  status_code INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
  next_retry_at INTEGER NOT NULL, claimed_at INTEGER,
  error TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, delivered_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_webhooks_due ON webhook_deliveries(status, next_retry_at);
CREATE TABLE IF NOT EXISTS api_events (
  id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, type TEXT NOT NULL,
  livemode INTEGER NOT NULL DEFAULT 1, data TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_api_events ON api_events(merchant_id, created_at, id);
CREATE TABLE IF NOT EXISTS idempotency_keys (
  merchant_id TEXT NOT NULL, key TEXT NOT NULL, request_hash TEXT NOT NULL,
  response_status INTEGER NOT NULL, response_body TEXT NOT NULL,
  created_at INTEGER NOT NULL, PRIMARY KEY (merchant_id, key)
);
CREATE TABLE IF NOT EXISTS parser_templates (
  merchant_id TEXT NOT NULL, pkg TEXT NOT NULL, pattern TEXT NOT NULL,
  updated_at INTEGER NOT NULL, PRIMARY KEY (merchant_id, pkg)
);
CREATE TABLE IF NOT EXISTS rate_limits (
  key TEXT PRIMARY KEY, window_start INTEGER NOT NULL, count INTEGER NOT NULL
);
