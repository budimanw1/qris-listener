"""Lapisan database server produksi (SQLite, WAL)."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time

DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "app.db"))
_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS merchants (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL, api_key TEXT UNIQUE NOT NULL,
  api_key_hash TEXT DEFAULT '', api_key_prefix TEXT DEFAULT '',
  api_key_last4 TEXT DEFAULT '', api_key_prev_hash TEXT DEFAULT '',
  api_key_prev_expires INTEGER, api_key_last_used_at INTEGER,
  webhook_url TEXT, webhook_secret TEXT, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, csrf TEXT NOT NULL,
  created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS qris_accounts (
  id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, label TEXT NOT NULL,
  provider TEXT DEFAULT '', static_payload TEXT NOT NULL,
  usable INTEGER DEFAULT 1, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS pair_codes (
  code TEXT PRIMARY KEY, merchant_id TEXT NOT NULL,
  expires_at INTEGER NOT NULL, used_by TEXT);
CREATE TABLE IF NOT EXISTS devices (
  id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, name TEXT,
  secret BLOB NOT NULL, device_hash TEXT, app_version TEXT,
  paired_at INTEGER NOT NULL, last_seen_at INTEGER,
  last_heartbeat TEXT, revoked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS seen_signatures (
  device_id TEXT NOT NULL, signature TEXT NOT NULL,
  seen_at INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (device_id, signature));
CREATE TABLE IF NOT EXISTS invoices (
  id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, qris_id TEXT,
  amount INTEGER NOT NULL, unique_code INTEGER NOT NULL,
  payable INTEGER NOT NULL, description TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending', created_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL, paid_event_id TEXT, paid_at INTEGER);
CREATE INDEX IF NOT EXISTS idx_invoices_match
  ON invoices (merchant_id, payable, status);
CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY, device_id TEXT, merchant_id TEXT NOT NULL,
  pkg TEXT, title TEXT, text TEXT, big_text TEXT, sub_text TEXT,
  lines TEXT, group_summary INTEGER DEFAULT 0, posted_at INTEGER,
  received_at INTEGER NOT NULL, amount INTEGER, outcome TEXT,
  invoice_id TEXT);
CREATE INDEX IF NOT EXISTS idx_events_merchant
  ON events (merchant_id, received_at DESC);
CREATE TABLE IF NOT EXISTS webhook_deliveries (
  id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, invoice_id TEXT,
  event_type TEXT NOT NULL, url TEXT NOT NULL, payload TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', status_code INTEGER DEFAULT 0,
  attempts INTEGER DEFAULT 0, next_retry_at INTEGER NOT NULL,
  created_at INTEGER NOT NULL, delivered_at INTEGER);
CREATE INDEX IF NOT EXISTS idx_webhooks_due
  ON webhook_deliveries (status, next_retry_at);
CREATE TABLE IF NOT EXISTS idempotency_keys (
  merchant_id TEXT NOT NULL, key TEXT NOT NULL,
  request_hash TEXT NOT NULL, response_status INTEGER NOT NULL,
  response_body TEXT NOT NULL, created_at INTEGER NOT NULL,
  PRIMARY KEY (merchant_id, key));
CREATE TABLE IF NOT EXISTS api_keys (
  id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, name TEXT DEFAULT '',
  key TEXT UNIQUE NOT NULL,
  key_hash TEXT DEFAULT '', key_prefix TEXT DEFAULT '',
  key_last4 TEXT DEFAULT '', last_used_at INTEGER, expires_at INTEGER,
  scopes TEXT NOT NULL DEFAULT 'invoices:read,invoices:write,events:read',
  mode TEXT NOT NULL DEFAULT 'live', qris_ids TEXT DEFAULT '',
  created_at INTEGER NOT NULL, revoked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS webhook_endpoints (
  id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, url TEXT NOT NULL,
  secret TEXT NOT NULL, secret_prev TEXT, secret_prev_expires INTEGER,
  events TEXT NOT NULL DEFAULT '*', created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS api_events (
  id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, type TEXT NOT NULL,
  livemode INTEGER DEFAULT 1, data TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_api_events
  ON api_events (merchant_id, created_at, id);
CREATE TABLE IF NOT EXISTS payment_links (
  id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, slug TEXT UNIQUE NOT NULL,
  title TEXT NOT NULL, description TEXT DEFAULT '',
  fixed_amount INTEGER, active INTEGER DEFAULT 1,
  created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS parser_templates (
  merchant_id TEXT NOT NULL, pkg TEXT NOT NULL, pattern TEXT NOT NULL,
  updated_at INTEGER NOT NULL, PRIMARY KEY (merchant_id, pkg));
CREATE TABLE IF NOT EXISTS contact_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
  email TEXT NOT NULL, message TEXT NOT NULL, created_at INTEGER NOT NULL);
"""

MIGRATIONS = [
    "ALTER TABLE invoices ADD COLUMN reference_id TEXT DEFAULT ''",
    "ALTER TABLE invoices ADD COLUMN livemode INTEGER DEFAULT 1",
    "ALTER TABLE qris_accounts ADD COLUMN nmid TEXT DEFAULT ''",
    "ALTER TABLE devices ADD COLUMN online_state INTEGER DEFAULT 0",
    "ALTER TABLE webhook_deliveries ADD COLUMN endpoint_id TEXT",
    "ALTER TABLE webhook_deliveries ADD COLUMN error TEXT DEFAULT ''",
    "ALTER TABLE merchants ADD COLUMN telegram_bot_token TEXT DEFAULT ''",
    "ALTER TABLE merchants ADD COLUMN telegram_chat_id TEXT DEFAULT ''",
    "ALTER TABLE merchants ADD COLUMN discord_webhook_url TEXT DEFAULT ''",
    "ALTER TABLE merchants ADD COLUMN slack_webhook_url TEXT DEFAULT ''",
    "ALTER TABLE merchants ADD COLUMN brand_color TEXT DEFAULT '#1d4ed8'",
    "ALTER TABLE merchants ADD COLUMN brand_logo TEXT DEFAULT ''",
    "ALTER TABLE merchants ADD COLUMN qris_strategy TEXT DEFAULT 'first'",
    "ALTER TABLE merchants ADD COLUMN last_qris_id TEXT",
    "ALTER TABLE merchants ADD COLUMN extra_packages TEXT DEFAULT ''",
    # API key ter-hash (standar enterprise): plaintext tidak lagi disimpan.
    # Kolom lama api_key/key (UNIQUE NOT NULL) dipertahankan sebagai
    # placeholder unik "hashed:<id>" agar skema lama tetap sah.
    "ALTER TABLE merchants ADD COLUMN api_key_hash TEXT DEFAULT ''",
    "ALTER TABLE merchants ADD COLUMN api_key_prefix TEXT DEFAULT ''",
    "ALTER TABLE merchants ADD COLUMN api_key_last4 TEXT DEFAULT ''",
    "ALTER TABLE merchants ADD COLUMN api_key_prev_hash TEXT DEFAULT ''",
    "ALTER TABLE merchants ADD COLUMN api_key_prev_expires INTEGER",
    "ALTER TABLE merchants ADD COLUMN api_key_last_used_at INTEGER",
    "ALTER TABLE api_keys ADD COLUMN key_hash TEXT DEFAULT ''",
    "ALTER TABLE api_keys ADD COLUMN key_prefix TEXT DEFAULT ''",
    "ALTER TABLE api_keys ADD COLUMN key_last4 TEXT DEFAULT ''",
    "ALTER TABLE api_keys ADD COLUMN last_used_at INTEGER",
    "ALTER TABLE api_keys ADD COLUMN expires_at INTEGER",
    # Waktu tanda tangan HMAC pertama terlihat, untuk retensi
    # anti-replay (sapuan berkala di maintenance.py).
    "ALTER TABLE seen_signatures ADD COLUMN seen_at INTEGER NOT NULL DEFAULT 0",
]


def api_key_parts(key: str) -> tuple[str, str]:
    """(prefix, 4 karakter terakhir) untuk identifikasi key tanpa
    membuka nilai penuhnya, mis. ("qris_", "a1b2")."""
    prefix = "qris_test_" if key.startswith("qris_test_") else "qris_"
    return prefix, key[-4:]


def hash_api_key(key: str) -> str:
    """SHA-256 hex dari API key penuh. Token entropi tinggi (192–256
    bit) tidak butuh KDF lambat; hash ini yang disimpan & dicari."""
    return hashlib.sha256(key.encode()).hexdigest()


def _migrate_api_key_hashes(c: sqlite3.Connection) -> None:
    """Hash-kan API key plaintext lama (idempoten, aman untuk DB
    produksi): key lama tetap bisa dipakai karena hash-nya dihitung
    dari nilai yang sama, lalu kolom plaintext diganti placeholder
    unik "hashed:<id>" (kolom lama UNIQUE NOT NULL sehingga tidak bisa
    dikosongkan). Baris yang sudah ter-hash tidak disentuh."""
    rows = c.execute(
        "SELECT id, key FROM api_keys WHERE (key_hash IS NULL OR key_hash='') "
        "AND key LIKE 'qris_%'").fetchall()
    for r in rows:
        prefix, last4 = api_key_parts(r["key"])
        c.execute(
            "UPDATE api_keys SET key_hash=?, key_prefix=?, key_last4=?, "
            "key=? WHERE id=?",
            (hash_api_key(r["key"]), prefix, last4, "hashed:" + r["id"],
             r["id"]))
    rows = c.execute(
        "SELECT id, api_key FROM merchants "
        "WHERE (api_key_hash IS NULL OR api_key_hash='') "
        "AND api_key LIKE 'qris_%'").fetchall()
    for r in rows:
        prefix, last4 = api_key_parts(r["api_key"])
        c.execute(
            "UPDATE merchants SET api_key_hash=?, api_key_prefix=?, "
            "api_key_last4=?, api_key=? WHERE id=?",
            (hash_api_key(r["api_key"]), prefix, last4,
             "hashed:" + r["id"], r["id"]))
    c.execute("CREATE INDEX IF NOT EXISTS idx_api_keys_key_hash "
              "ON api_keys (key_hash)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_merchants_api_key_hash "
              "ON merchants (api_key_hash)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_merchants_api_key_prev_hash "
              "ON merchants (api_key_prev_hash)")


def _migrate_pending_payable_index(c: sqlite3.Connection) -> None:
    """Indeks unik parsial: satu merchant tidak boleh punya dua invoice
    pending dengan payable sama (kode unik tabrakan saat pembuatan
    bersamaan bisa melunasi tagihan yang salah).

    Dibuat di langkah migrasi ter-guard, BUKAN di SCHEMA: DB lama bisa
    saja sudah menyimpan payable pending duplikat, dan CREATE UNIQUE
    INDEX atas data seperti itu gagal — kegagalan itu tidak boleh
    membuat server gagal start. Bila gagal, server jalan dengan
    perilaku lama (retry di create_invoice tetap membantu) dan
    peringatan dicatat ke log server. DB baru melewati jalur yang
    sama: tabel masih kosong sehingga indeks selalu berhasil dibuat.
    """
    try:
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "idx_invoices_pending_payable_unique "
            "ON invoices (merchant_id, payable) WHERE status='pending'")
    except sqlite3.IntegrityError as e:
        print("PERINGATAN: indeks unik payable pending tidak dibuat "
              f"(ada payable duplikat lama?): {e}", flush=True)
    except sqlite3.OperationalError as e:
        print("PERINGATAN: indeks unik payable pending tidak dibuat: "
              f"{e}", flush=True)


def _migrate_seen_signatures_time(c: sqlite3.Connection) -> None:
    """Isi seen_at untuk baris seen_signatures lama (idempoten).

    Baris lama diisi waktu migrasi (sekarang), BUKAN 0: dengan 0,
    sapuan retensi pertama akan langsung menghapus semua tanda
    tangan lama dan membuka celah replay untuk request lama yang
    masih dalam jendela timestamp. Dengan waktu migrasi, anti-replay
    lama tetap berlaku penuh selama masa retensi pertama."""
    c.execute("UPDATE seen_signatures SET seen_at=? WHERE seen_at=0",
              (now_ms(),))


def now_ms() -> int:
    return int(time.time() * 1000)


WIB_OFFSET_MS = 7 * 3600 * 1000  # WIB = UTC+7, zona waktu tampilan UI


def day_start_wib_ms(now: int | None = None) -> int:
    """Epoch ms tengah malam WIB pada hari (WIB) yang memuat `now`.

    Semua waktu yang ditampilkan UI memakai WIB, jadi batas "hari ini"
    untuk statistik juga harus tengah malam WIB — bukan UTC (yang
    bergeser 7 jam: pembayaran 00.00–07.00 WIB terhitung kemarin).
    """
    if now is None:
        now = now_ms()
    return ((now + WIB_OFFSET_MS) // 86_400_000) * 86_400_000 - WIB_OFFSET_MS


def conn() -> sqlite3.Connection:
    c = getattr(_local, "conn", None)
    if c is None:
        c = sqlite3.connect(DB_PATH, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        # Server threaded + worker webhook menulis bersamaan; tanpa
        # busy_timeout, penulis kedua langsung gagal "database is locked".
        c.execute("PRAGMA busy_timeout=5000")
        c.execute("PRAGMA foreign_keys=ON")
        c.executescript(SCHEMA)
        for stmt in MIGRATIONS:
            try:
                c.execute(stmt)
            except sqlite3.OperationalError:
                pass  # kolom sudah ada
        _migrate_api_key_hashes(c)
        _migrate_pending_payable_index(c)
        _migrate_seen_signatures_time(c)
        c.commit()
        _local.conn = c
    return c
