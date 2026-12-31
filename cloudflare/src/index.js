// QRIS Listener — port Cloudflare Workers + D1 dari server Python/SQLite.
// Kontrak Android (/v1/listener/*), API merchant v1/v2, invoice nominal
// unik, dan webhook Standard Webhooks dipertahankan. Dashboard Python yang
// besar tidak diporting; pengelolaan merchant tersedia lewat API sesi di
// /api/merchant/* dan halaman ringkas di /.
import { AUTH_HTML, DASHBOARD_HTML } from './dashboard.js';

const PAIR_CODE_TTL_MS = 15 * 60 * 1000;
const INVOICE_TTL_MS = 15 * 60 * 1000;
const PAID_LATE_GRACE_MS = 60 * 60 * 1000;
// Payable invoice yang sudah paid/cancelled dikarantina 24 jam: nominal
// unik yang sama tidak boleh langsung dipakai invoice baru, karena
// notifikasi pembayaran lama bisa datang terlambat/duplikat.
const PAYABLE_QUARANTINE_MS = 24 * 3600 * 1000;
const WEBHOOK_TIMEOUT_DEFAULT_MS = 10000;
const DEVICE_ONLINE_WINDOW_MS = 7 * 60 * 1000;
const SESSION_TTL_MS = 30 * 24 * 3600 * 1000;
const MAX_AMOUNT = 999_999_999_999_999;
const RETRY_DELAYS_MS = [60, 300, 1800, 7200, 18000, 36000, 86400, 172800].map((s) => s * 1000);
const KNOWN_EVENTS = ['payment.paid', 'payment.expired', 'payment.cancelled', 'payment.unmatched', 'device.online', 'device.offline'];
const MERCHANT_PACKAGES = [
  'com.gojek.gopaymerchant', 'com.shopeepay.merchant.id', 'id.dana',
  'com.interactive.qrisid', 'id.co.speedcash.merchant', 'com.bca.msb',
  'id.bmri.livinmerchant', 'id.co.bri.merchant', 'co.id.bankbsi.qrismerchant',
  'com.grab.merchant',
];

const SCHEMA = [
  `CREATE TABLE IF NOT EXISTS merchants (id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, api_key_hash TEXT NOT NULL, api_key_prefix TEXT NOT NULL DEFAULT '', api_key_last4 TEXT NOT NULL DEFAULT '', api_key_prev_hash TEXT NOT NULL DEFAULT '', api_key_prev_expires INTEGER, api_key_last_used_at INTEGER, extra_packages TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL)`,
  `CREATE UNIQUE INDEX IF NOT EXISTS idx_merchants_api_key_hash ON merchants(api_key_hash)`,
  `CREATE INDEX IF NOT EXISTS idx_merchants_api_key_prev_hash ON merchants(api_key_prev_hash)`,
  `CREATE TABLE IF NOT EXISTS registration_lock (id INTEGER PRIMARY KEY CHECK (id = 1), merchant_id TEXT NOT NULL, created_at INTEGER NOT NULL)`,
  `CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, csrf_hash TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL)`,
  `CREATE INDEX IF NOT EXISTS idx_sessions_merchant ON sessions(merchant_id, expires_at)`,
  `CREATE TABLE IF NOT EXISTS qris_accounts (id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, label TEXT NOT NULL, provider TEXT NOT NULL DEFAULT '', static_payload TEXT NOT NULL, nmid TEXT NOT NULL DEFAULT '', usable INTEGER NOT NULL DEFAULT 1, created_at INTEGER NOT NULL)`,
  `CREATE INDEX IF NOT EXISTS idx_qris_accounts_merchant ON qris_accounts(merchant_id, created_at)`,
  `CREATE TABLE IF NOT EXISTS pair_codes (code_hash TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, expires_at INTEGER NOT NULL, used_by TEXT, created_at INTEGER NOT NULL)`,
  `CREATE TABLE IF NOT EXISTS devices (id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, name TEXT NOT NULL DEFAULT 'Perangkat', secret_ciphertext TEXT NOT NULL, device_hash TEXT, app_version TEXT, paired_at INTEGER NOT NULL, last_seen_at INTEGER, last_heartbeat TEXT, online_state INTEGER NOT NULL DEFAULT 0, revoked INTEGER NOT NULL DEFAULT 0)`,
  `CREATE INDEX IF NOT EXISTS idx_devices_merchant ON devices(merchant_id, revoked)`,
  `CREATE TABLE IF NOT EXISTS seen_signatures (device_id TEXT NOT NULL, signature TEXT NOT NULL, seen_at INTEGER NOT NULL, PRIMARY KEY (device_id, signature))`,
  `CREATE TABLE IF NOT EXISTS invoices (id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, qris_id TEXT, amount INTEGER NOT NULL, unique_code INTEGER NOT NULL, payable INTEGER NOT NULL, description TEXT NOT NULL DEFAULT '', reference_id TEXT NOT NULL DEFAULT '', livemode INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'pending', created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, paid_event_id TEXT, paid_at INTEGER, status_changed_at INTEGER)`,
  `CREATE INDEX IF NOT EXISTS idx_invoices_match ON invoices(merchant_id, payable, status)`,
  `CREATE UNIQUE INDEX IF NOT EXISTS idx_invoices_pending_payable_unique ON invoices(merchant_id, payable) WHERE status = 'pending'`,
  `CREATE INDEX IF NOT EXISTS idx_invoices_merchant_created ON invoices(merchant_id, created_at DESC)`,
  `CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, device_id TEXT, merchant_id TEXT NOT NULL, pkg TEXT, title TEXT, text TEXT, big_text TEXT, sub_text TEXT, lines TEXT, group_summary INTEGER NOT NULL DEFAULT 0, posted_at INTEGER, received_at INTEGER NOT NULL, amount INTEGER, outcome TEXT, invoice_id TEXT)`,
  `CREATE INDEX IF NOT EXISTS idx_events_merchant ON events(merchant_id, received_at DESC)`,
  `CREATE TABLE IF NOT EXISTS webhook_endpoints (id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, url TEXT NOT NULL, secret_ciphertext TEXT NOT NULL, secret_prev_ciphertext TEXT, secret_prev_expires INTEGER, events TEXT NOT NULL DEFAULT '*', created_at INTEGER NOT NULL)`,
  `CREATE INDEX IF NOT EXISTS idx_webhook_endpoints_merchant ON webhook_endpoints(merchant_id, created_at)`,
  `CREATE TABLE IF NOT EXISTS webhook_deliveries (id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, endpoint_id TEXT, invoice_id TEXT, event_type TEXT NOT NULL, url TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', status_code INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, next_retry_at INTEGER NOT NULL, claimed_at INTEGER, error TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, delivered_at INTEGER)`,
  `CREATE INDEX IF NOT EXISTS idx_webhooks_due ON webhook_deliveries(status, next_retry_at)`,
  `CREATE TABLE IF NOT EXISTS api_events (id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, type TEXT NOT NULL, livemode INTEGER NOT NULL DEFAULT 1, data TEXT NOT NULL, created_at INTEGER NOT NULL)`,
  `CREATE INDEX IF NOT EXISTS idx_api_events ON api_events(merchant_id, created_at, id)`,
  `CREATE TABLE IF NOT EXISTS idempotency_keys (merchant_id TEXT NOT NULL, key TEXT NOT NULL, request_hash TEXT NOT NULL, response_status INTEGER NOT NULL, response_body TEXT NOT NULL, created_at INTEGER NOT NULL, PRIMARY KEY (merchant_id, key))`,
  `CREATE TABLE IF NOT EXISTS parser_templates (merchant_id TEXT NOT NULL, pkg TEXT NOT NULL, pattern TEXT NOT NULL, updated_at INTEGER NOT NULL, PRIMARY KEY (merchant_id, pkg))`,
  `CREATE TABLE IF NOT EXISTS rate_limits (key TEXT PRIMARY KEY, window_start INTEGER NOT NULL, count INTEGER NOT NULL)`,
];
const schemaReady = new WeakMap();
export async function ensureSchema(env) {
  if (!env?.DB) throw new ApiError(503, 'database_not_configured', 'Binding D1 DB belum dipasang.');
  if (!schemaReady.has(env.DB)) {
    schemaReady.set(env.DB, (async () => {
      if (typeof env.DB.batch === 'function') await env.DB.batch(SCHEMA.map((sql) => env.DB.prepare(sql)));
      else for (const sql of SCHEMA) await env.DB.prepare(sql).run();
      // Migrasi database lama: kolom karantina payable. Database baru
      // sudah punya kolomnya dari CREATE TABLE, jadi abaikan duplikat.
      try { await env.DB.prepare('ALTER TABLE invoices ADD COLUMN status_changed_at INTEGER').run(); }
      catch (e) { if (!/duplicate column/i.test(String(e?.message || e))) throw e; }
    })().catch((e) => { schemaReady.delete(env.DB); throw e; }));
  }
  return schemaReady.get(env.DB);
}

export class ApiError extends Error {
  constructor(status, code, message = code) { super(message); this.status = status; this.code = code; }
}
const nowMs = () => Date.now();
const iso = (ms) => ms ? new Date(ms).toISOString().replace(/\.\d{3}Z$/, 'Z') : null;
// Hanya surrogate yatim yang diganti U+FFFD; pasangan surrogate valid
// (emoji dsb.) dipertahankan utuh, dan pemotongan per code point agar
// emoji di batas limit tidak terbelah.
export function cleanText(v, limit) {
  const s = String(v ?? '');
  let out = '';
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i);
    if (c >= 0xd800 && c <= 0xdbff) {
      const n = s.charCodeAt(i + 1);
      if (n >= 0xdc00 && n <= 0xdfff) { out += s[i] + s[i + 1]; i++; }
      else out += '\uFFFD';
    } else if (c >= 0xdc00 && c <= 0xdfff) out += '\uFFFD';
    else out += s[i];
  }
  return [...out].slice(0, limit).join('');
}
const enc = new TextEncoder();
const dec = new TextDecoder();
function bytesToB64(bytes) { let s = ''; for (const b of bytes) s += String.fromCharCode(b); return btoa(s); }
function b64ToBytes(value) {
  const normalized = String(value).replace(/-/g, '+').replace(/_/g, '/');
  const padded = normalized + '='.repeat((4 - normalized.length % 4) % 4);
  const bin = atob(padded); const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}
const b64url = (bytes) => bytesToB64(bytes).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
const hex = (bytes) => [...bytes].map((b) => b.toString(16).padStart(2, '0')).join('');
const randomBytes = (n) => crypto.getRandomValues(new Uint8Array(n));
const randomToken = (n = 32) => b64url(randomBytes(n));
const uuid = () => crypto.randomUUID().replaceAll('-', '');
async function sha256Hex(value) {
  const digest = await crypto.subtle.digest('SHA-256', typeof value === 'string' ? enc.encode(value) : value);
  return hex(new Uint8Array(digest));
}
async function hmacBytes(keyBytes, data) {
  const key = await crypto.subtle.importKey('raw', keyBytes, { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  return new Uint8Array(await crypto.subtle.sign('HMAC', key, typeof data === 'string' ? enc.encode(data) : data));
}
function timingSafeEqual(a, b) {
  const x = enc.encode(String(a)); const y = enc.encode(String(b));
  let diff = x.length ^ y.length;
  for (let i = 0; i < Math.max(x.length, y.length); i++) diff |= (x[i] || 0) ^ (y[i] || 0);
  return diff === 0;
}
async function hashPassword(password) {
  const salt = randomBytes(16); const iterations = 100000;
  const key = await crypto.subtle.importKey('raw', enc.encode(password), 'PBKDF2', false, ['deriveBits']);
  const bits = await crypto.subtle.deriveBits({ name: 'PBKDF2', hash: 'SHA-256', salt, iterations }, key, 256);
  return `pbkdf2_sha256$${iterations}$${bytesToB64(salt)}$${bytesToB64(new Uint8Array(bits))}`;
}
async function verifyPassword(password, stored) {
  try {
    const [, iterationsRaw, saltB64, digestB64] = String(stored).split('$');
    const iterations = Number(iterationsRaw);
    if (!Number.isInteger(iterations) || iterations < 1000 || iterations > 1000000) return false;
    const key = await crypto.subtle.importKey('raw', enc.encode(password), 'PBKDF2', false, ['deriveBits']);
    const bits = await crypto.subtle.deriveBits({ name: 'PBKDF2', hash: 'SHA-256', salt: b64ToBytes(saltB64), iterations }, key, 256);
    return timingSafeEqual(bytesToB64(new Uint8Array(bits)), digestB64);
  } catch { return false; }
}
function encryptionKey(env) {
  const raw = env.QRIS_SECRET_ENCRYPTION_KEY || env.SECRET_ENCRYPTION_KEY || '';
  if (!raw) throw new ApiError(503, 'encryption_not_configured', 'Secret QRIS_SECRET_ENCRYPTION_KEY (base64 32 byte) belum dipasang.');
  let bytes;
  try { bytes = b64ToBytes(raw); } catch { throw new ApiError(503, 'encryption_not_configured', 'QRIS_SECRET_ENCRYPTION_KEY bukan base64 valid.'); }
  if (bytes.length !== 32) throw new ApiError(503, 'encryption_not_configured', 'QRIS_SECRET_ENCRYPTION_KEY harus tepat 32 byte setelah decode base64.');
  return bytes;
}
async function encryptSecret(env, plaintextBytes) {
  const key = await crypto.subtle.importKey('raw', encryptionKey(env), 'AES-GCM', false, ['encrypt']);
  const iv = randomBytes(12);
  const cipher = new Uint8Array(await crypto.subtle.encrypt({ name: 'AES-GCM', iv }, key, plaintextBytes));
  return `enc:v1:${b64url(iv)}:${b64url(cipher)}`;
}
async function decryptSecret(env, stored) {
  const parts = String(stored || '').split(':');
  if (parts.length !== 4 || parts[0] !== 'enc' || parts[1] !== 'v1') throw new ApiError(500, 'secret_decrypt_failed');
  const key = await crypto.subtle.importKey('raw', encryptionKey(env), 'AES-GCM', false, ['decrypt']);
  try {
    return new Uint8Array(await crypto.subtle.decrypt({ name: 'AES-GCM', iv: b64ToBytes(parts[2]) }, key, b64ToBytes(parts[3])));
  } catch { throw new ApiError(500, 'secret_decrypt_failed'); }
}
function json(data, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(data), { status, headers: { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store', 'x-content-type-options': 'nosniff', ...extraHeaders } });
}
function problem(status, code, message) {
  return new Response(JSON.stringify({ type: 'about:blank', title: message, status, code, detail: message }), {
    status, headers: { 'content-type': 'application/problem+json; charset=utf-8', 'cache-control': 'no-store', 'x-content-type-options': 'nosniff' },
  });
}
async function readRaw(request, maxBytes = 65536) {
  // Streaming bercap: body raksasa ditolak saat dibaca, bukan setelah
  // seluruhnya ditampung di memori. content-length palsu tidak lolos.
  const declared = Number(request.headers.get('content-length'));
  if (Number.isFinite(declared) && declared > maxBytes) throw new ApiError(413, 'body_too_large');
  if (!request.body) return '';
  const reader = request.body.getReader();
  const chunks = [];
  let seen = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    seen += value.byteLength;
    if (seen > maxBytes) { await reader.cancel().catch(() => {}); throw new ApiError(413, 'body_too_large'); }
    chunks.push(value);
  }
  const bytes = new Uint8Array(seen);
  let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  return dec.decode(bytes);
}
function parseJson(raw) {
  if (!raw) return {};
  try { const v = JSON.parse(raw); if (!v || typeof v !== 'object' || Array.isArray(v)) throw 0; return v; }
  catch { throw new ApiError(400, 'json_invalid'); }
}
// Atomik satu statement: upsert bersyarat. Update hanya terjadi bila
// jendela berganti atau count masih di bawah limit; meta.changes=0
// berarti limit tercapai. Request bersamaan tidak bisa sama-sama
// membaca count lama lalu lolos melewati limit.
export async function rateLimit(env, key, limit, windowMs) {
  const now = nowMs(); const windowStart = Math.floor(now / windowMs) * windowMs;
  const res = await env.DB.prepare(`INSERT INTO rate_limits(key,window_start,count) VALUES(?,?,1)
    ON CONFLICT(key) DO UPDATE SET
      window_start=excluded.window_start,
      count=CASE WHEN rate_limits.window_start=excluded.window_start
        THEN rate_limits.count+1 ELSE 1 END
    WHERE rate_limits.window_start<>excluded.window_start
       OR rate_limits.count<?`).bind(key, windowStart, limit).run();
  if (!res.meta?.changes) throw new ApiError(429, 'rate_limited', 'Terlalu banyak request.');
}
const clientIp = (request) => request.headers.get('cf-connecting-ip') || request.headers.get('x-forwarded-for')?.split(',')[0]?.trim() || 'unknown';

// ---------- QRIS EMVCo ----------
export function crc16Ccitt(data) {
  let crc = 0xffff;
  for (const b of typeof data === 'string' ? enc.encode(data) : data) {
    crc ^= b << 8;
    for (let i = 0; i < 8; i++) crc = (crc & 0x8000) ? ((crc << 1) ^ 0x1021) & 0xffff : (crc << 1) & 0xffff;
  }
  return crc;
}
export function parseTlv(payload) {
  const out = []; let i = 0;
  while (i + 4 <= payload.length) {
    const tag = payload.slice(i, i + 2); const len = Number(payload.slice(i + 2, i + 4));
    if (!/^\d\d$/.test(tag) || !Number.isInteger(len)) throw new Error('TLV rusak');
    const value = payload.slice(i + 4, i + 4 + len);
    if (value.length !== len) throw new Error('TLV rusak');
    out.push([tag, value]); i += 4 + len;
  }
  if (i !== payload.length) throw new Error('TLV rusak');
  return out;
}
const buildTlv = (items) => items.map(([t, v]) => `${t}${String(v.length).padStart(2, '0')}${v}`).join('');
export function verifyQrisCrc(payload) {
  try {
    const items = parseTlv(payload);
    if (!items.length || items.at(-1)[0] !== '63') return false;
    const body = buildTlv(items.slice(0, -1)) + '6304';
    return items.at(-1)[1].toUpperCase() === crc16Ccitt(body).toString(16).toUpperCase().padStart(4, '0');
  } catch { return false; }
}
export function makeDynamicQris(staticPayload, amount) {
  if (!Number.isSafeInteger(amount) || amount <= 0) throw new Error('amount harus > 0');
  const items = parseTlv(staticPayload).filter(([t]) => t !== '63');
  if (Object.fromEntries(items)['00'] !== '01') throw new Error('bukan payload QRIS');
  const out = []; let inserted = false;
  for (const [tag, value] of items) {
    if (tag === '01') out.push(['01', '12']);
    else if (tag === '54') { out.push(['54', String(amount)]); inserted = true; }
    else {
      if (!inserted && tag >= '55') { out.push(['54', String(amount)]); inserted = true; }
      out.push([tag, value]);
    }
  }
  if (!inserted) out.push(['54', String(amount)]);
  const body = buildTlv(out) + '6304';
  return body + crc16Ccitt(body).toString(16).toUpperCase().padStart(4, '0');
}
export function buildStaticSample(name = 'TOKO TEST', city = 'JAKARTA') {
  const account = buildTlv([['00', 'ID.CO.QRIS.WWW'], ['01', '936009150000000000'], ['02', '1234567890']]);
  const body = buildTlv([['00', '01'], ['01', '11'], ['26', account], ['52', '5411'], ['53', '360'], ['58', 'ID'], ['59', name], ['60', city], ['61', '10110']]) + '6304';
  return body + crc16Ccitt(body).toString(16).toUpperCase().padStart(4, '0');
}

// ---------- Parser nominal ----------
const NUM = String.raw`(\d{1,3}(?:\.\d{3})+(?:,\d{2})?|\d+(?:,\d{2})?)`;
const PROVIDER_PATTERNS = {
  'com.gojek.gopaymerchant': [String.raw`(?:pembayaran|diterima|masuk)[^0-9]{0,20}Rp\s?${NUM}`, String.raw`Rp\s?${NUM}`],
  'com.shopeepay.merchant.id': [String.raw`Rp\s?${NUM}`],
  'id.dana': [String.raw`(?:menerima|diterima|masuk)[^0-9]{0,20}Rp\s?${NUM}`, String.raw`Rp\s?${NUM}`],
  'com.bca.msb': [String.raw`(?:sebesar|senilai)\s+Rp\s?${NUM}`, String.raw`Rp\s?${NUM}`],
  'id.bmri.livinmerchant': [String.raw`Rp\s?${NUM}`],
  'id.co.bri.merchant': [String.raw`Rp\s?${NUM}`],
  'co.id.bankbsi.qrismerchant': [String.raw`Rp\s?${NUM}`],
  'com.grab.merchant': [String.raw`Rp\s?${NUM}`],
  'com.interactive.qrisid': [String.raw`Rp\s?${NUM}`],
  'id.co.speedcash.merchant': [String.raw`Rp\s?${NUM}`],
};
const GENERIC_PATTERNS = [String.raw`Rp\s?${NUM}`, String.raw`${NUM}\s*(?:rupiah|IDR)`, String.raw`(?:sebesar|senilai|nominal|total)\s+(?:Rp\s?)?${NUM}`];
const NESTED_QUANT = /\([^()]*[+*][^()]*\)\s*(?:[+*]|\{\d)/;
export const patternRisky = (p) => String(p).length > 300 || NESTED_QUANT.test(String(p));
function amountToInt(raw) {
  if (typeof raw !== 'string') return null;
  const digits = raw.trim().split(',')[0].replaceAll('.', '');
  if (!/^\d+$/.test(digits)) return null;
  const value = Number(digits);
  return Number.isSafeInteger(value) && value >= 1 && value <= MAX_AMOUNT ? value : null;
}
export function extractAmount(text, pkg = '', customPatterns = []) {
  if (!text) return null;
  const scanned = String(text).slice(0, 2000);
  const patterns = [...customPatterns.filter((p) => !patternRisky(p)), ...(PROVIDER_PATTERNS[pkg] || []), ...GENERIC_PATTERNS];
  for (const pattern of patterns) {
    let regex; try { regex = new RegExp(pattern, 'gi'); } catch { continue; }
    for (const match of scanned.matchAll(regex)) {
      for (const group of match.slice(1)) { const value = amountToInt(group); if (value !== null) return value; }
    }
  }
  return null;
}

// ---------- Merchant, invoice, event, webhook ----------
function merchantPackages(merchant) {
  const extras = String(merchant?.extra_packages || '').split(',').map((s) => s.trim()).filter(Boolean);
  return [...MERCHANT_PACKAGES, ...extras.filter((p) => !MERCHANT_PACKAGES.includes(p))];
}
async function merchantConfig(env, merchantId) {
  const merchant = await env.DB.prepare('SELECT * FROM merchants WHERE id=?').bind(merchantId).first();
  const { results } = await env.DB.prepare('SELECT * FROM qris_accounts WHERE merchant_id=? ORDER BY created_at').bind(merchantId).all();
  return {
    heartbeatSeconds: 180, packages: merchantPackages(merchant),
    qris: results.map((r) => ({ id: r.id, label: r.label, provider: r.provider })),
    accountQris: results.map((r) => ({ id: r.id, label: r.label, provider: r.provider, usable: Boolean(r.usable) })),
    minAppVersion: '', announcement: null,
  };
}
async function invoiceJson(env, row) {
  let qrString = ''; let qrisLabel = '';
  if (row.qris_id) {
    const q = await env.DB.prepare('SELECT * FROM qris_accounts WHERE id=?').bind(row.qris_id).first();
    if (q) { qrisLabel = q.label; try { qrString = makeDynamicQris(q.static_payload, row.payable); } catch {} }
  }
  return {
    id: row.id, amount: row.amount, uniqueCode: row.unique_code, payable: row.payable,
    description: row.description, referenceId: row.reference_id || '', livemode: Boolean(row.livemode),
    status: row.status, createdAt: row.created_at, expiresAt: row.expires_at, paidAt: row.paid_at,
    qrString, qrisLabel,
  };
}
async function invoiceResource(env, row) {
  const b = await invoiceJson(env, row);
  return {
    id: b.id, amount: b.amount, unique_code: b.uniqueCode, payable: b.payable, fee: 0,
    currency: 'IDR', description: b.description, reference_id: b.referenceId, livemode: b.livemode,
    status: b.status, qr_string: b.qrString, qris_label: b.qrisLabel,
    created_at: iso(b.createdAt), expires_at: iso(b.expiresAt), paid_at: iso(b.paidAt),
  };
}
function isPrivateIpv4(host) {
  return /^(10\.|127\.|0\.|169\.254\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.|192\.0\.0\.|192\.0\.2\.|198\.51\.100\.|203\.0\.113\.|198\.1[89]\.|24\d\.|25[0-5]\.)/.test(host);
}
// Urai literal IPv6 (tanpa kurung siku) menjadi 8 grup 16-bit, atau null
// bila tidak valid. Bentuk IPv4 tertanam (::ffff:127.0.0.1) didukung,
// walau URL biasanya sudah menormalkannya ke heksadesimal.
function parseIpv6(host) {
  if (host.includes('%')) return null; // zone id tidak diterima
  let text = host;
  const lastColon = text.lastIndexOf(':');
  const tail = text.slice(lastColon + 1);
  if (tail.includes('.')) {
    const parts = tail.split('.').map(Number);
    if (parts.length !== 4 || parts.some((p) => !Number.isInteger(p) || p < 0 || p > 255)) return null;
    const hi = ((parts[0] << 8) | parts[1]).toString(16);
    const lo = ((parts[2] << 8) | parts[3]).toString(16);
    text = `${text.slice(0, lastColon + 1)}${hi}:${lo}`;
  }
  const halves = text.split('::');
  if (halves.length > 2) return null;
  const parseSide = (side) => (side === '' ? [] : side.split(':').map((g) => (/^[0-9a-f]{1,4}$/.test(g) ? parseInt(g, 16) : NaN)));
  const left = parseSide(halves[0]);
  const right = halves.length === 2 ? parseSide(halves[1]) : [];
  if ([...left, ...right].some((g) => Number.isNaN(g))) return null;
  if (halves.length === 1) return left.length === 8 ? left : null;
  if (left.length + right.length > 7) return null;
  return [...left, ...Array(8 - left.length - right.length).fill(0), ...right];
}
function isPrivateIpv6(g) {
  if (g.every((x) => x === 0)) return true; // :: tidak ditentukan
  if (g.slice(0, 7).every((x) => x === 0) && g[7] === 1) return true; // ::1 loopback
  if ((g[0] & 0xfe00) === 0xfc00) return true; // fc00::/7 unique-local
  if ((g[0] & 0xffc0) === 0xfe80) return true; // fe80::/10 link-local
  if ((g[0] & 0xff00) === 0xff00) return true; // ff00::/8 multicast
  if (g[0] === 0x2001 && g[1] === 0x0db8) return true; // dokumentasi
  // IPv4-mapped ::ffff:a.b.c.d dan IPv4-compatible ::a.b.c.d: nilai
  // IPv4 tertanamnya yang menentukan privat/publik.
  if (g.slice(0, 5).every((x) => x === 0) && (g[5] === 0xffff || g[5] === 0)) {
    return isPrivateIpv4(`${g[6] >> 8}.${g[6] & 0xff}.${g[7] >> 8}.${g[7] & 0xff}`);
  }
  return false;
}
export function validateWebhookUrl(value) {
  let url; try { url = new URL(String(value || '')); } catch { throw new ApiError(400, 'webhook_url_invalid'); }
  const rawHost = url.hostname.toLowerCase();
  let blocked = false;
  if (rawHost.startsWith('[') && rawHost.endsWith(']')) {
    // Literal IPv6: periksa grupnya, bukan awalan teksnya, agar domain
    // seperti fda.gov tidak ikut tertolak.
    const groups = parseIpv6(rawHost.slice(1, -1));
    blocked = !groups || isPrivateIpv6(groups);
  } else {
    const host = rawHost.replace(/\.$/, '');
    blocked = host === 'localhost' || host.endsWith('.local') || host.endsWith('.internal') || isPrivateIpv4(host);
  }
  if (url.protocol !== 'https:' || url.username || url.password || blocked) {
    throw new ApiError(400, 'webhook_url_invalid', 'URL webhook harus HTTPS publik.');
  }
  return url.toString();
}
// Idempoten untuk event per-invoice (paid/expired/cancelled) dan per
// event listener (unmatched): ID event dan ID delivery diturunkan
// deterministik, insert memakai OR IGNORE. Memanggil ulang fungsi ini
// (retry event yang sama, race duplikat, crash setelah invoice paid
// tetapi sebelum delivery dibuat) memastikan delivery ada tanpa
// menggandakannya, termasuk untuk baris lama ber-ID acak.
async function recordEvent(env, merchantId, type, livemode, data, invoiceId = null) {
  let existing = null;
  if (invoiceId || data?.event_id) {
    const { results } = await env.DB.prepare(`SELECT * FROM api_events
      WHERE merchant_id=? AND type=? ORDER BY created_at DESC LIMIT 50`).bind(merchantId, type).all();
    existing = results.find((r) => {
      try {
        const d = JSON.parse(r.data);
        return invoiceId ? d?.invoice?.id === invoiceId : d?.event_id === data.event_id;
      } catch { return false; }
    }) || null;
  }
  let eventId; let createdAt; let payloadObject;
  if (existing) {
    eventId = existing.id; createdAt = existing.created_at;
    payloadObject = { id: eventId, type, livemode: Boolean(existing.livemode), created_at: iso(createdAt), data: JSON.parse(existing.data) };
  } else {
    const seed = invoiceId ? `${type}:${invoiceId}` : (data?.event_id ? `${type}:${data.event_id}` : null);
    eventId = seed ? `evt_${(await sha256Hex(seed)).slice(0, 32)}` : `evt_${uuid()}`;
    createdAt = nowMs();
    payloadObject = { id: eventId, type, livemode: Boolean(livemode), created_at: iso(createdAt), data };
    await env.DB.prepare('INSERT OR IGNORE INTO api_events(id,merchant_id,type,livemode,data,created_at) VALUES(?,?,?,?,?,?)')
      .bind(eventId, merchantId, type, livemode ? 1 : 0, JSON.stringify(data), createdAt).run();
    // Bila race, baris pemenang yang dipakai agar payload konsisten.
    const stored = await env.DB.prepare('SELECT * FROM api_events WHERE id=?').bind(eventId).first();
    if (stored && stored.created_at !== createdAt) {
      createdAt = stored.created_at;
      payloadObject = { id: eventId, type, livemode: Boolean(stored.livemode), created_at: iso(createdAt), data: JSON.parse(stored.data) };
    }
  }
  const payload = JSON.stringify(payloadObject);
  const { results: endpoints } = await env.DB.prepare('SELECT * FROM webhook_endpoints WHERE merchant_id=? ORDER BY created_at').bind(merchantId).all();
  for (const endpoint of endpoints) {
    const filters = String(endpoint.events || '*').split(',').map((s) => s.trim());
    if (!filters.includes('*') && !filters.includes(type)) continue;
    if (invoiceId) {
      const legacy = await env.DB.prepare(`SELECT id FROM webhook_deliveries
        WHERE endpoint_id=? AND invoice_id=? AND event_type=? LIMIT 1`).bind(endpoint.id, invoiceId, type).first();
      if (legacy) continue;
    }
    const deliveryId = (await sha256Hex(`${eventId}:${endpoint.id}`)).slice(0, 32);
    await env.DB.prepare(`INSERT OR IGNORE INTO webhook_deliveries
      (id,merchant_id,endpoint_id,invoice_id,event_type,url,payload,status,next_retry_at,created_at)
      VALUES(?,?,?,?,?,?,?,'pending',?,?)`)
      .bind(deliveryId, merchantId, endpoint.id, invoiceId, type, endpoint.url, payload, createdAt, createdAt).run();
  }
  return payloadObject;
}
async function expireInvoices(env, merchantId) {
  const now = nowMs();
  const { results } = await env.DB.prepare(`SELECT * FROM invoices WHERE merchant_id=? AND status='pending' AND expires_at<?`)
    .bind(merchantId, now).all();
  for (const row of results) {
    const res = await env.DB.prepare(`UPDATE invoices SET status='expired',status_changed_at=? WHERE id=? AND status='pending'`).bind(now, row.id).run();
    if (res.meta?.changes) {
      const fresh = await env.DB.prepare('SELECT * FROM invoices WHERE id=?').bind(row.id).first();
      await recordEvent(env, merchantId, 'payment.expired', fresh.livemode, { invoice: await invoiceJson(env, fresh) }, row.id);
    }
  }
}
async function createInvoice(env, merchantId, input) {
  const amount = input.amount;
  if (!Number.isSafeInteger(amount) || amount <= 0 || amount > MAX_AMOUNT) throw new ApiError(400, 'amount_invalid');
  const description = input.description == null ? '' : input.description;
  const referenceId = input.reference_id ?? input.referenceId ?? '';
  if (typeof description !== 'string' || description.length > 255) throw new ApiError(400, 'description_invalid');
  if (typeof referenceId !== 'string' || referenceId.length > 255) throw new ApiError(400, 'reference_invalid');
  let qris = null;
  if (input.qris_id || input.qrisId) {
    qris = await env.DB.prepare('SELECT * FROM qris_accounts WHERE id=? AND merchant_id=? AND usable=1')
      .bind(input.qris_id || input.qrisId, merchantId).first();
    if (!qris) throw new ApiError(400, 'qris_not_found');
  } else {
    qris = await env.DB.prepare('SELECT * FROM qris_accounts WHERE merchant_id=? AND usable=1 ORDER BY created_at LIMIT 1')
      .bind(merchantId).first();
  }
  if (input.expected_nmid && (!qris || qris.nmid !== input.expected_nmid)) throw new ApiError(400, 'nmid_mismatch');
  // Tanpa akun QRIS yang bisa dipakai, invoice tidak punya QR untuk
  // dibayar: tolak jujur, jangan buat invoice ber-qr_string kosong.
  if (!qris) throw new ApiError(409, 'qris_not_configured', 'Akun QRIS belum ditambahkan. Tambahkan payload QRIS statis merchant dulu sebelum membuat invoice.');
  if (input.require_detection) {
    const online = await env.DB.prepare('SELECT 1 AS ok FROM devices WHERE merchant_id=? AND revoked=0 AND last_seen_at>=? LIMIT 1')
      .bind(merchantId, nowMs() - DEVICE_ONLINE_WINDOW_MS).first();
    if (!online) throw new ApiError(409, 'detection_offline');
  }
  let ttl = INVOICE_TTL_MS;
  if (input.expires_in_minutes != null) {
    const minutes = Number(input.expires_in_minutes);
    if (!Number.isFinite(minutes)) throw new ApiError(400, 'expires_invalid');
    ttl = Math.max(60, Math.min(1440 * 60, minutes * 60)) * 1000;
  }
  const now = nowMs();
  for (let attempt = 0; attempt < 100; attempt++) {
    const { results } = await env.DB.prepare(`SELECT payable FROM invoices WHERE merchant_id=?
      AND (status='pending'
        OR (status='expired' AND expires_at>=?)
        OR (status IN ('paid','cancelled')
          AND COALESCE(status_changed_at,paid_at,expires_at,created_at)>=?))`)
      .bind(merchantId, now - PAID_LATE_GRACE_MS, now - PAYABLE_QUARANTINE_MS).all();
    const used = new Set(results.map((r) => r.payable));
    let unique = null;
    for (let code = 1; code < 1000; code++) if (code % 100 !== 0 && !used.has(amount + code)) { unique = code; break; }
    if (unique === null) throw new ApiError(409, 'unique_code_exhausted');
    const id = uuid();
    try {
      await env.DB.prepare(`INSERT INTO invoices
        (id,merchant_id,qris_id,amount,unique_code,payable,description,reference_id,livemode,status,created_at,expires_at)
        VALUES(?,?,?,?,?,?,?,?,1,'pending',?,?)`)
        .bind(id, merchantId, qris?.id || null, amount, unique, amount + unique, cleanText(description, 255), cleanText(referenceId, 255), now, now + ttl).run();
      return env.DB.prepare('SELECT * FROM invoices WHERE id=?').bind(id).first();
    } catch (e) {
      if (!/unique|constraint/i.test(String(e?.message || e))) throw e;
    }
  }
  throw new ApiError(409, 'unique_code_exhausted');
}
async function markInvoicePaid(env, merchantId, invoiceId, eventId) {
  const now = nowMs();
  const res = await env.DB.prepare(`UPDATE invoices SET status='paid',paid_event_id=?,paid_at=?,status_changed_at=?
    WHERE id=? AND merchant_id=? AND status IN ('pending','expired')`)
    .bind(eventId, now, now, invoiceId, merchantId).run();
  const row = await env.DB.prepare('SELECT * FROM invoices WHERE id=? AND merchant_id=?').bind(invoiceId, merchantId).first();
  if (!row || row.status !== 'paid') return false;
  // Sudah paid pun (retry manual setelah crash di tengah jalan) webhook
  // payment.paid dipastikan ada lewat recordEvent yang idempoten.
  await recordEvent(env, merchantId, 'payment.paid', row.livemode, { invoice: await invoiceJson(env, row) }, invoiceId);
  return true;
}
// Rekonsiliasi baris event yang sudah ada (retry Android, race
// duplikat, atau crash setelah invoice paid tetapi sebelum webhook
// tercatat): pastikan webhook payment.paid/payment.unmatched benar-
// benar ada, dan jangan pernah melaporkan unmatched bila invoice
// ternyata paid oleh event ini.
async function reconcileExistingEvent(env, device, clientId, eventId, existing) {
  const paidInvoice = await env.DB.prepare(`SELECT * FROM invoices
    WHERE merchant_id=? AND paid_event_id=? AND status='paid'`).bind(device.merchant_id, eventId).first();
  if (paidInvoice) {
    const outcome = existing.outcome === 'paid_late' || (paidInvoice.paid_at && paidInvoice.expires_at < paidInvoice.paid_at) ? 'paid_late' : 'paid';
    if (existing.outcome !== outcome || existing.invoice_id !== paidInvoice.id) {
      await env.DB.prepare('UPDATE events SET outcome=?,invoice_id=? WHERE id=?')
        .bind(outcome, paidInvoice.id, eventId).run();
    }
    await recordEvent(env, device.merchant_id, 'payment.paid', true,
      { invoice: await invoiceJson(env, paidInvoice) }, paidInvoice.id);
    return { id: clientId, outcome, amount: existing.amount ?? paidInvoice.payable };
  }
  if ((existing.outcome === 'paid' || existing.outcome === 'paid_late') && existing.invoice_id) {
    const invoice = await env.DB.prepare('SELECT * FROM invoices WHERE id=? AND merchant_id=?')
      .bind(existing.invoice_id, device.merchant_id).first();
    if (invoice && invoice.status === 'paid') {
      await recordEvent(env, device.merchant_id, 'payment.paid', true,
        { invoice: await invoiceJson(env, invoice) }, invoice.id);
    }
  } else if (existing.outcome === 'unmatched') {
    await recordEvent(env, device.merchant_id, 'payment.unmatched', true,
      { amount: existing.amount, pkg: existing.pkg, event_id: eventId });
  }
  return { id: clientId, outcome: existing.outcome, amount: existing.amount };
}
async function processListenerEvent(env, device, ev) {
  const clientId = String(ev.id || uuid());
  const safeId = /^[A-Za-z0-9._-]{1,128}$/.test(clientId) ? clientId : uuid();
  const eventId = `${device.merchant_id}:${safeId}`;
  const existing = await env.DB.prepare('SELECT * FROM events WHERE id=?').bind(eventId).first();
  if (existing) return reconcileExistingEvent(env, device, clientId, eventId, existing);
  // postedAt diurai SEBELUM matching: notifikasi hanya boleh membayar
  // invoice yang sudah dibuat saat notifikasi itu muncul. postedAt
  // hilang/tidak valid berarti tidak bisa dibuktikan, jadi tidak match.
  let postedAt = ev.postedAt;
  if (!Number.isSafeInteger(postedAt) || postedAt <= 0 || postedAt > nowMs() + 7 * 86400000) postedAt = null;
  const pkg = cleanText(ev.pkg || '', 128);
  const combined = ['title', 'text', 'bigText', 'subText', 'lines'].map((k) => String(ev[k] || '')).join(' ');
  const template = await env.DB.prepare('SELECT pattern FROM parser_templates WHERE merchant_id=? AND pkg=?')
    .bind(device.merchant_id, pkg).first();
  const amount = extractAmount(combined, pkg, template ? [template.pattern] : []);
  const merchant = await env.DB.prepare('SELECT * FROM merchants WHERE id=?').bind(device.merchant_id).first();
  let outcome = 'ignored'; let invoiceId = null; let matchedInvoice = null;
  if (merchantPackages(merchant).includes(pkg)) {
    if (amount === null) outcome = 'invalid';
    else if (postedAt === null) outcome = 'unmatched';
    else {
      const now = nowMs();
      const row = await env.DB.prepare(`SELECT * FROM invoices WHERE merchant_id=? AND payable=? AND livemode=1
        AND created_at<=?
        AND (status='pending' OR (status='expired' AND expires_at>=?))
        ORDER BY (status='expired'),created_at LIMIT 1`)
        .bind(device.merchant_id, amount, postedAt, now - PAID_LATE_GRACE_MS).first();
      if (!row) outcome = 'unmatched';
      else {
        const late = row.expires_at < now;
        const res = await env.DB.prepare(`UPDATE invoices SET status='paid',paid_event_id=?,paid_at=?,status_changed_at=?
          WHERE id=? AND status IN ('pending','expired')`).bind(eventId, now, now, row.id).run();
        if (res.meta?.changes) { outcome = late ? 'paid_late' : 'paid'; invoiceId = row.id; matchedInvoice = row; }
        else outcome = 'unmatched';
      }
    }
    if (outcome === 'unmatched') {
      // Race duplikat / crash setelah paid: invoice mungkin sudah paid
      // oleh event yang sama persis ini. Itu paid, bukan unmatched,
      // dan webhook unmatched tidak boleh dikirim.
      const paidInvoice = await env.DB.prepare(`SELECT * FROM invoices
        WHERE merchant_id=? AND paid_event_id=? AND status='paid'`).bind(device.merchant_id, eventId).first();
      if (paidInvoice) {
        outcome = paidInvoice.paid_at && paidInvoice.expires_at < paidInvoice.paid_at ? 'paid_late' : 'paid';
        invoiceId = paidInvoice.id; matchedInvoice = paidInvoice;
      }
    }
  }
  try {
    await env.DB.prepare(`INSERT INTO events
      (id,device_id,merchant_id,pkg,title,text,big_text,sub_text,lines,group_summary,posted_at,received_at,amount,outcome,invoice_id)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`)
      .bind(eventId, device.id, device.merchant_id, pkg,
        ev.title == null ? null : cleanText(ev.title, 2000), ev.text == null ? null : cleanText(ev.text, 2000),
        ev.bigText == null ? null : cleanText(ev.bigText, 2000), ev.subText == null ? null : cleanText(ev.subText, 2000),
        ev.lines == null ? null : cleanText(ev.lines, 2000), ev.groupSummary ? 1 : 0, postedAt, nowMs(), amount, outcome, invoiceId).run();
  } catch (e) {
    const duplicate = await env.DB.prepare('SELECT * FROM events WHERE id=?').bind(eventId).first();
    if (duplicate) return reconcileExistingEvent(env, device, clientId, eventId, duplicate);
    throw e;
  }
  if (matchedInvoice && invoiceId) {
    const fresh = await env.DB.prepare('SELECT * FROM invoices WHERE id=?').bind(invoiceId).first();
    await recordEvent(env, device.merchant_id, 'payment.paid', true, { invoice: await invoiceJson(env, fresh) }, invoiceId);
  } else if (outcome === 'unmatched') {
    await recordEvent(env, device.merchant_id, 'payment.unmatched', true, { amount, pkg, event_id: eventId });
  }
  return { id: clientId, outcome, amount };
}

// ---------- Auth ----------
function cookieValue(request, name) {
  const cookie = request.headers.get('cookie') || '';
  for (const part of cookie.split(';')) {
    const [k, ...rest] = part.trim().split('=');
    if (k === name) return decodeURIComponent(rest.join('='));
  }
  return '';
}
async function createSession(env, merchantId) {
  const token = randomToken(32); const csrf = randomToken(24); const now = nowMs();
  await env.DB.prepare('INSERT INTO sessions(token_hash,merchant_id,csrf_hash,created_at,expires_at) VALUES(?,?,?,?,?)')
    .bind(await sha256Hex(token), merchantId, await sha256Hex(csrf), now, now + SESSION_TTL_MS).run();
  return { token, csrf };
}
async function authSession(env, request, { csrf = false } = {}) {
  const token = cookieValue(request, 'qris_session');
  if (!token) throw new ApiError(401, 'login_required');
  const tokenHash = await sha256Hex(token);
  const session = await env.DB.prepare(`SELECT s.*,m.name AS merchant_name,m.email AS merchant_email
    FROM sessions s JOIN merchants m ON m.id=s.merchant_id WHERE s.token_hash=?`).bind(tokenHash).first();
  if (!session) throw new ApiError(401, 'login_required');
  if (session.expires_at < nowMs()) {
    await env.DB.prepare('DELETE FROM sessions WHERE token_hash=?').bind(tokenHash).run();
    throw new ApiError(401, 'login_required');
  }
  if (csrf) {
    const supplied = request.headers.get('x-csrf-token') || '';
    if (!supplied || !timingSafeEqual(await sha256Hex(supplied), session.csrf_hash)) throw new ApiError(403, 'csrf_invalid');
  }
  return session;
}
async function authApiKey(env, request) {
  const auth = request.headers.get('authorization') || '';
  const key = request.headers.get('x-api-key') || (auth.toLowerCase().startsWith('bearer ') ? auth.slice(7) : '');
  if (!key) throw new ApiError(401, 'api_key_missing');
  const hash = await sha256Hex(key);
  const merchant = await env.DB.prepare(`SELECT * FROM merchants WHERE api_key_hash=?
    OR (api_key_prev_hash=? AND api_key_prev_expires>?)`).bind(hash, hash, nowMs()).first();
  if (!merchant) throw new ApiError(401, 'api_key_invalid');
  await env.DB.prepare('UPDATE merchants SET api_key_last_used_at=? WHERE id=?').bind(nowMs(), merchant.id).run();
  return merchant;
}
async function authDevice(env, request, path, raw) {
  const deviceId = request.headers.get('x-kq-device') || '';
  const ts = request.headers.get('x-kq-timestamp') || '';
  const signature = request.headers.get('x-kq-signature') || '';
  const device = await env.DB.prepare('SELECT * FROM devices WHERE id=?').bind(deviceId).first();
  if (!device) throw new ApiError(401, 'device_unknown');
  if (device.revoked) throw new ApiError(403, 'device_revoked');
  const tsInt = Number(ts);
  if (!Number.isInteger(tsInt) || Math.abs(Math.floor(nowMs() / 1000) - tsInt) > 300) throw new ApiError(401, 'signature_invalid');
  const secret = await decryptSecret(env, device.secret_ciphertext);
  const expected = hex(await hmacBytes(secret, `${ts}\n${request.method}\n${path}\n${raw}`));
  if (!timingSafeEqual(expected, signature)) throw new ApiError(401, 'signature_invalid');
  try {
    await env.DB.prepare('INSERT INTO seen_signatures(device_id,signature,seen_at) VALUES(?,?,?)')
      .bind(deviceId, signature, nowMs()).run();
  } catch { throw new ApiError(401, 'signature_invalid', 'replay terdeteksi'); }
  await env.DB.prepare('UPDATE devices SET last_seen_at=?,online_state=1 WHERE id=?').bind(nowMs(), device.id).run();
  return device;
}
function sessionCookie(token, request) {
  const secure = new URL(request.url).protocol === 'https:' ? '; Secure' : '';
  return `qris_session=${encodeURIComponent(token)}; Path=/; HttpOnly; SameSite=Lax; Max-Age=${SESSION_TTL_MS / 1000}${secure}`;
}
async function registerMerchant(env, request, data) {
  // Selalu rate-limited, termasuk bootstrap merchant pertama, agar
  // SETUP_TOKEN dan pendaftaran tidak bisa ditebak beruntun.
  await rateLimit(env, `register:${clientIp(request)}`, 5, 15 * 60 * 1000);
  const name = cleanText(data.name || '', 100).trim();
  const email = cleanText(data.email || '', 254).trim().toLowerCase();
  const password = String(data.password || '');
  if (!name || !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email) || password.length < 10) throw new ApiError(400, 'registration_invalid', 'Nama, email valid, dan kata sandi minimal 10 karakter wajib.');
  const allow = String(env.ALLOW_REGISTRATION || '0') === '1';
  const existing = await env.DB.prepare('SELECT id FROM merchants LIMIT 1').first();
  if (existing && !allow) throw new ApiError(403, 'registration_closed');
  if (!existing && env.SETUP_TOKEN) {
    // Bootstrap: siapa pun yang menemukan URL Worker lebih dulu tidak
    // boleh merebut merchant pertama bila pemilik memasang SETUP_TOKEN.
    const supplied = String(data.setup_token || data.setupToken || request.headers.get('x-setup-token') || '');
    if (!supplied || !timingSafeEqual(supplied, String(env.SETUP_TOKEN))) {
      throw new ApiError(403, 'setup_token_invalid', 'Kode setup wajib dan harus cocok untuk mendaftarkan merchant pertama.');
    }
  }
  const id = uuid(); const apiKey = `qris_${randomToken(32)}`; const now = nowMs();
  try {
    await env.DB.prepare(`INSERT INTO merchants
      (id,name,email,password_hash,api_key_hash,api_key_prefix,api_key_last4,created_at)
      VALUES(?,?,?,?,?,?,?,?)`)
      .bind(id, name, email, await hashPassword(password), await sha256Hex(apiKey), 'qris_', apiKey.slice(-4), now).run();
    if (!allow) {
      try {
        await env.DB.prepare('INSERT INTO registration_lock(id,merchant_id,created_at) VALUES(1,?,?)').bind(id, now).run();
      } catch {
        await env.DB.prepare('DELETE FROM merchants WHERE id=?').bind(id).run();
        throw new ApiError(403, 'registration_closed');
      }
    }
  } catch (e) {
    if (e instanceof ApiError) throw e;
    if (/unique|constraint/i.test(String(e?.message || e))) throw new ApiError(409, 'email_registered');
    throw e;
  }
  const session = await createSession(env, id);
  return json({ merchant: { id, name, email }, api_key: apiKey, csrf_token: session.csrf }, 201, { 'set-cookie': sessionCookie(session.token, request) });
}
async function loginMerchant(env, request, data) {
  const email = cleanText(data.email || '', 254).trim().toLowerCase();
  await rateLimit(env, `login:${clientIp(request)}:${await sha256Hex(email)}`, 5, 5 * 60 * 1000);
  const merchant = await env.DB.prepare('SELECT * FROM merchants WHERE email=?').bind(email).first();
  const ok = merchant ? await verifyPassword(String(data.password || ''), merchant.password_hash)
    : await verifyPassword(String(data.password || ''), await hashPassword(randomToken(16)));
  if (!merchant || !ok) throw new ApiError(401, 'login_invalid');
  const session = await createSession(env, merchant.id);
  return json({ merchant: { id: merchant.id, name: merchant.name, email: merchant.email }, csrf_token: session.csrf }, 200, { 'set-cookie': sessionCookie(session.token, request) });
}

// ---------- Webhook delivery ----------
// Tidak pernah throw: payload rusak, decrypt gagal, URL tidak valid,
// fetch gagal/timeout semuanya menjadi hasil {status:0,error} agar
// satu delivery buruk tidak memblokir antrean scheduled.
async function deliverWebhook(env, row, fetchImpl = fetch) {
  try {
    const endpoint = row.endpoint_id
      ? await env.DB.prepare('SELECT * FROM webhook_endpoints WHERE id=?').bind(row.endpoint_id).first() : null;
    if (!endpoint) return { status: 0, error: 'endpoint_not_found' };
    let url;
    try { url = validateWebhookUrl(row.url); } catch { return { status: 0, error: 'webhook_url_invalid' }; }
    let payload;
    try { payload = JSON.parse(row.payload); } catch { return { status: 0, error: 'payload_invalid' }; }
    const eventId = payload.id || row.id;
    const ts = String(Math.floor(nowMs() / 1000));
    const secrets = [dec.decode(await decryptSecret(env, endpoint.secret_ciphertext))];
    if (endpoint.secret_prev_ciphertext && endpoint.secret_prev_expires > nowMs()) {
      secrets.push(dec.decode(await decryptSecret(env, endpoint.secret_prev_ciphertext)));
    }
    const signatures = [];
    for (const secret of secrets) {
      const key = secret.startsWith('whsec_') ? b64ToBytes(secret.slice(6)) : enc.encode(secret);
      signatures.push(`v1,${bytesToB64(await hmacBytes(key, `${eventId}.${ts}.${row.payload}`))}`);
    }
    const legacy = hex(await hmacBytes(enc.encode(secrets[0]), `${ts}.${row.payload}`));
    const timeoutMs = Math.max(10, Math.min(30000, Number(env.WEBHOOK_TIMEOUT_MS) || WEBHOOK_TIMEOUT_DEFAULT_MS));
    const controller = new AbortController();
    let raceTimer;
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const fetchPromise = Promise.resolve(fetchImpl(url, {
        method: 'POST', redirect: 'manual', signal: controller.signal,
        headers: {
          'content-type': 'application/json', 'user-agent': 'QRISListener-Webhooks/1',
          'webhook-id': eventId, 'webhook-timestamp': ts, 'webhook-signature': signatures.join(' '),
          'x-kq-timestamp': ts, 'x-kq-signature': legacy,
        },
        body: row.payload,
      }));
      fetchPromise.catch(() => {}); // jangan jadi unhandled rejection setelah timeout
      const response = await Promise.race([
        fetchPromise,
        new Promise((_, reject) => { raceTimer = setTimeout(() => reject(new Error('webhook_timeout')), timeoutMs); }),
      ]);
      return { status: response.status, error: response.status >= 200 && response.status < 300 ? '' : `HTTP ${response.status}` };
    } catch (e) {
      const timedOut = e?.message === 'webhook_timeout' || e?.name === 'AbortError';
      return { status: 0, error: timedOut ? 'webhook_timeout' : cleanText(e?.message || 'fetch_failed', 200) };
    } finally { clearTimeout(timer); clearTimeout(raceTimer); }
  } catch (e) {
    return { status: 0, error: cleanText(e?.code || e?.message || 'delivery_failed', 200) };
  }
}
async function finishDelivery(env, row, result) {
  // Hanya pemegang klaim saat ini yang boleh menyelesaikan delivery;
  // worker basi yang klaimnya sudah dipulihkan tidak menimpa status baru.
  const attempts = row.attempts + 1;
  const guard = `WHERE id=? AND status='sending' AND claimed_at=?`;
  if (result.status >= 200 && result.status < 300) {
    await env.DB.prepare(`UPDATE webhook_deliveries SET status='delivered',status_code=?,attempts=?,error='',delivered_at=?,claimed_at=NULL ${guard}`)
      .bind(result.status, attempts, nowMs(), row.id, row.claimed_at).run();
  } else if (attempts > RETRY_DELAYS_MS.length) {
    await env.DB.prepare(`UPDATE webhook_deliveries SET status='failed',status_code=?,attempts=?,error=?,claimed_at=NULL ${guard}`)
      .bind(result.status, attempts, result.error, row.id, row.claimed_at).run();
  } else {
    await env.DB.prepare(`UPDATE webhook_deliveries SET status='pending',status_code=?,attempts=?,error=?,next_retry_at=?,claimed_at=NULL ${guard}`)
      .bind(result.status, attempts, result.error, nowMs() + RETRY_DELAYS_MS[attempts - 1], row.id, row.claimed_at).run();
  }
}
export async function runScheduled(env, fetchImpl = fetch) {
  await ensureSchema(env);
  const now = nowMs();
  const { results: merchants } = await env.DB.prepare('SELECT id FROM merchants').all();
  for (const merchant of merchants) {
    try { await expireInvoices(env, merchant.id); }
    catch (e) { console.error('qris-listener expire gagal', merchant.id, e?.message || e); }
  }
  await env.DB.prepare(`UPDATE webhook_deliveries SET status='pending',claimed_at=NULL
    WHERE status='sending' AND claimed_at<?`).bind(now - 5 * 60 * 1000).run();
  const { results: due } = await env.DB.prepare(`SELECT * FROM webhook_deliveries
    WHERE status='pending' AND next_retry_at<=? ORDER BY next_retry_at LIMIT 20`).bind(now).all();
  for (const row of due) {
    // Catch per delivery: kegagalan satu baris (parse/decrypt/DB)
    // dicatat sebagai retry baris itu saja, antrean lain jalan terus.
    try {
      const claimedAt = nowMs();
      const claim = await env.DB.prepare(`UPDATE webhook_deliveries SET status='sending',claimed_at=?
        WHERE id=? AND status='pending'`).bind(claimedAt, row.id).run();
      if (!claim.meta?.changes) continue;
      row.claimed_at = claimedAt;
      const result = await deliverWebhook(env, row, fetchImpl);
      await finishDelivery(env, row, result);
    } catch (e) {
      console.error('qris-listener delivery gagal', row.id, e?.message || e);
      try { await finishDelivery(env, row, { status: 0, error: cleanText(e?.message || 'delivery_failed', 200) }); }
      catch { /* baris sending akan dipulihkan run berikutnya */ }
    }
  }
  const { results: devices } = await env.DB.prepare('SELECT * FROM devices WHERE revoked=0').all();
  for (const device of devices) {
    try {
      const online = device.last_seen_at && device.last_seen_at >= now - DEVICE_ONLINE_WINDOW_MS ? 1 : 0;
      if (online !== device.online_state) {
        await env.DB.prepare('UPDATE devices SET online_state=? WHERE id=?').bind(online, device.id).run();
        await recordEvent(env, device.merchant_id, online ? 'device.online' : 'device.offline', true,
          { device: { id: device.id, name: device.name, online: Boolean(online) } });
      }
    } catch (e) { console.error('qris-listener status perangkat gagal', device.id, e?.message || e); }
  }
  await env.DB.prepare('DELETE FROM seen_signatures WHERE seen_at<?').bind(now - 30 * 86400000).run();
  await env.DB.prepare('DELETE FROM idempotency_keys WHERE created_at<?').bind(now - 7 * 86400000).run();
  await env.DB.prepare(`DELETE FROM webhook_deliveries WHERE status IN ('delivered','failed') AND created_at<?`).bind(now - 90 * 86400000).run();
  await env.DB.prepare('DELETE FROM api_events WHERE created_at<?').bind(now - 180 * 86400000).run();
  await env.DB.prepare('DELETE FROM rate_limits WHERE window_start<?').bind(now - 86400000).run();
}

// ---------- Routes ----------
async function merchantRoutes(env, request, path, raw) {
  const method = request.method;
  if (path === '/api/merchant/register' && method === 'POST') return registerMerchant(env, request, parseJson(raw));
  if (path === '/api/merchant/login' && method === 'POST') return loginMerchant(env, request, parseJson(raw));
  if (path === '/api/merchant/session/csrf' && method === 'POST') {
    // Token CSRF hanya tersimpan sebagai hash, jadi setelah reload halaman
    // dashboard perlu token baru. Wajib sesi valid + same-origin.
    const session = await authSession(env, request);
    const origin = request.headers.get('origin') || '';
    const fetchSite = request.headers.get('sec-fetch-site') || '';
    if (origin !== new URL(request.url).origin && fetchSite !== 'same-origin') {
      throw new ApiError(403, 'csrf_invalid');
    }
    const csrf = randomToken(24);
    await env.DB.prepare('UPDATE sessions SET csrf_hash=? WHERE token_hash=?')
      .bind(await sha256Hex(csrf), session.token_hash).run();
    return json({ csrf_token: csrf });
  }
  const session = await authSession(env, request, { csrf: method !== 'GET' });
  const merchantId = session.merchant_id;
  if (path === '/api/merchant/me' && method === 'GET') {
    const merchant = await env.DB.prepare('SELECT id,name,email,api_key_prefix,api_key_last4,extra_packages,created_at FROM merchants WHERE id=?').bind(merchantId).first();
    return json({ merchant: { ...merchant, api_key_masked: `${merchant.api_key_prefix}…${merchant.api_key_last4}` } });
  }
  if (path === '/api/merchant/logout' && method === 'POST') {
    await env.DB.prepare('DELETE FROM sessions WHERE token_hash=?').bind(await sha256Hex(cookieValue(request, 'qris_session'))).run();
    return json({ ok: true }, 200, { 'set-cookie': 'qris_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0' });
  }
  if (path === '/api/merchant/api-key/rotate' && method === 'POST') {
    const merchant = await env.DB.prepare('SELECT * FROM merchants WHERE id=?').bind(merchantId).first();
    const apiKey = `qris_${randomToken(32)}`;
    await env.DB.prepare(`UPDATE merchants SET api_key_prev_hash=api_key_hash,api_key_prev_expires=?,
      api_key_hash=?,api_key_prefix='qris_',api_key_last4=? WHERE id=?`)
      .bind(nowMs() + 24 * 3600 * 1000, await sha256Hex(apiKey), apiKey.slice(-4), merchantId).run();
    return json({ api_key: apiKey, previous_valid_until: iso(nowMs() + 24 * 3600 * 1000) });
  }
  if (path === '/api/merchant/qris' && method === 'GET') {
    const { results } = await env.DB.prepare('SELECT id,label,provider,nmid,usable,created_at FROM qris_accounts WHERE merchant_id=? ORDER BY created_at').bind(merchantId).all();
    return json({ qris: results.map((r) => ({ ...r, usable: Boolean(r.usable) })) });
  }
  if (path === '/api/merchant/qris' && method === 'POST') {
    const data = parseJson(raw);
    const label = cleanText(data.label || '', 100).trim();
    const payload = cleanText(data.static_payload || data.staticPayload || '', 2000).trim();
    if (!label || !verifyQrisCrc(payload)) throw new ApiError(400, 'qris_payload_invalid');
    const id = uuid();
    await env.DB.prepare('INSERT INTO qris_accounts(id,merchant_id,label,provider,static_payload,nmid,usable,created_at) VALUES(?,?,?,?,?,?,1,?)')
      .bind(id, merchantId, label, cleanText(data.provider || '', 100), payload, cleanText(data.nmid || '', 100), nowMs()).run();
    return json({ qris: { id, label, provider: cleanText(data.provider || '', 100), nmid: cleanText(data.nmid || '', 100), usable: true } }, 201);
  }
  const qrisMatch = path.match(/^\/api\/merchant\/qris\/([^/]+)$/);
  if (qrisMatch && method === 'DELETE') {
    const res = await env.DB.prepare('DELETE FROM qris_accounts WHERE id=? AND merchant_id=?').bind(qrisMatch[1], merchantId).run();
    if (!res.meta?.changes) throw new ApiError(404, 'qris_not_found');
    return json({ ok: true });
  }
  if (path === '/api/merchant/pair-code' && method === 'POST') {
    await env.DB.prepare('DELETE FROM pair_codes WHERE expires_at<?').bind(nowMs()).run();
    for (let i = 0; i < 10; i++) {
      const alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789';
      const code = [...randomBytes(8)].map((b) => alphabet[b % alphabet.length]).join('');
      try {
        await env.DB.prepare('INSERT INTO pair_codes(code_hash,merchant_id,expires_at,created_at) VALUES(?,?,?,?)')
          .bind(await sha256Hex(code), merchantId, nowMs() + PAIR_CODE_TTL_MS, nowMs()).run();
        return json({ code, expires_at: iso(nowMs() + PAIR_CODE_TTL_MS) }, 201);
      } catch {}
    }
    throw new ApiError(500, 'pair_code_failed');
  }
  if (path === '/api/merchant/devices' && method === 'GET') {
    const { results } = await env.DB.prepare(`SELECT id,name,app_version,paired_at,last_seen_at,online_state,revoked
      FROM devices WHERE merchant_id=? ORDER BY paired_at DESC`).bind(merchantId).all();
    return json({ devices: results.map((r) => ({ ...r, online: Boolean(r.last_seen_at && r.last_seen_at >= nowMs() - DEVICE_ONLINE_WINDOW_MS), revoked: Boolean(r.revoked) })) });
  }
  const deviceMatch = path.match(/^\/api\/merchant\/devices\/([^/]+)\/revoke$/);
  if (deviceMatch && method === 'POST') {
    const res = await env.DB.prepare('UPDATE devices SET revoked=1,online_state=0 WHERE id=? AND merchant_id=?').bind(deviceMatch[1], merchantId).run();
    if (!res.meta?.changes) throw new ApiError(404, 'device_not_found');
    return json({ ok: true });
  }
  if (path === '/api/merchant/webhooks' && method === 'GET') {
    const { results } = await env.DB.prepare('SELECT id,url,events,created_at FROM webhook_endpoints WHERE merchant_id=? ORDER BY created_at').bind(merchantId).all();
    return json({ webhooks: results });
  }
  if (path === '/api/merchant/webhooks' && method === 'POST') {
    const data = parseJson(raw);
    const url = validateWebhookUrl(data.url);
    const events = Array.isArray(data.events) && data.events.length ? data.events : ['*'];
    if (events.some((e) => e !== '*' && !KNOWN_EVENTS.includes(e))) throw new ApiError(400, 'webhook_event_invalid');
    const secret = `whsec_${bytesToB64(randomBytes(32))}`;
    const id = uuid();
    // Insert bersyarat batas 5: pembuatan bersamaan tidak melewati cap.
    const inserted = await env.DB.prepare(
      `INSERT INTO webhook_endpoints(id,merchant_id,url,secret_ciphertext,events,created_at)
       SELECT ?,?,?,?,?,? WHERE (SELECT COUNT(*) FROM webhook_endpoints WHERE merchant_id=?) < 5`
    ).bind(id, merchantId, url, await encryptSecret(env, enc.encode(secret)), events.join(','), nowMs(), merchantId).run();
    if (!inserted.meta?.changes) throw new ApiError(409, 'webhook_limit');
    return json({ webhook: { id, url, events }, secret }, 201);
  }
  const webhookRotate = path.match(/^\/api\/merchant\/webhooks\/([^/]+)\/rotate-secret$/);
  if (webhookRotate && method === 'POST') {
    const endpoint = await env.DB.prepare('SELECT * FROM webhook_endpoints WHERE id=? AND merchant_id=?').bind(webhookRotate[1], merchantId).first();
    if (!endpoint) throw new ApiError(404, 'webhook_not_found');
    const secret = `whsec_${bytesToB64(randomBytes(32))}`;
    await env.DB.prepare(`UPDATE webhook_endpoints SET secret_prev_ciphertext=secret_ciphertext,
      secret_prev_expires=?,secret_ciphertext=? WHERE id=?`)
      .bind(nowMs() + 24 * 3600 * 1000, await encryptSecret(env, enc.encode(secret)), endpoint.id).run();
    return json({ secret, previous_valid_until: iso(nowMs() + 24 * 3600 * 1000) });
  }
  const webhookMatch = path.match(/^\/api\/merchant\/webhooks\/([^/]+)$/);
  if (webhookMatch && method === 'DELETE') {
    const res = await env.DB.prepare('DELETE FROM webhook_endpoints WHERE id=? AND merchant_id=?').bind(webhookMatch[1], merchantId).run();
    if (!res.meta?.changes) throw new ApiError(404, 'webhook_not_found');
    return json({ ok: true });
  }
  if (path === '/api/merchant/parser-templates' && method === 'GET') {
    const { results } = await env.DB.prepare('SELECT pkg,pattern,updated_at FROM parser_templates WHERE merchant_id=? ORDER BY pkg').bind(merchantId).all();
    return json({ templates: results });
  }
  if (path === '/api/merchant/parser-templates' && method === 'POST') {
    const data = parseJson(raw); const pkg = cleanText(data.pkg || '', 128); const pattern = String(data.pattern || '');
    if (!pkg || patternRisky(pattern)) throw new ApiError(400, 'pattern_invalid');
    try { if (new RegExp(pattern).source && !pattern.includes('(')) throw 0; } catch { throw new ApiError(400, 'pattern_invalid'); }
    await env.DB.prepare(`INSERT INTO parser_templates(merchant_id,pkg,pattern,updated_at) VALUES(?,?,?,?)
      ON CONFLICT(merchant_id,pkg) DO UPDATE SET pattern=excluded.pattern,updated_at=excluded.updated_at`)
      .bind(merchantId, pkg, pattern, nowMs()).run();
    return json({ ok: true });
  }
  if (path === '/api/merchant/invoices' && method === 'GET') {
    await expireInvoices(env, merchantId);
    const { results } = await env.DB.prepare('SELECT * FROM invoices WHERE merchant_id=? ORDER BY created_at DESC LIMIT 50').bind(merchantId).all();
    return json({ invoices: await Promise.all(results.map((r) => invoiceResource(env, r))) });
  }
  if (path === '/api/merchant/events' && method === 'GET') {
    const { results } = await env.DB.prepare('SELECT id,pkg,amount,outcome,invoice_id,received_at FROM events WHERE merchant_id=? ORDER BY received_at DESC LIMIT 50').bind(merchantId).all();
    return json({ events: results });
  }
  throw new ApiError(404, 'not_found');
}
async function listenerRoutes(env, request, path, raw) {
  const method = request.method;
  if (path === '/v1/listener/pair' && method === 'POST') {
    await rateLimit(env, `pair:${clientIp(request)}`, 20, 5 * 60 * 1000);
    encryptionKey(env);
    const data = parseJson(raw); const code = typeof data.code === 'string' ? data.code : '';
    const codeHash = await sha256Hex(code);
    const row = await env.DB.prepare('SELECT * FROM pair_codes WHERE code_hash=?').bind(codeHash).first();
    if (!row || row.used_by || row.expires_at < nowMs()) throw new ApiError(400, 'pair_code_invalid');
    const deviceId = uuid();
    const claim = await env.DB.prepare('UPDATE pair_codes SET used_by=? WHERE code_hash=? AND used_by IS NULL AND expires_at>=?')
      .bind(deviceId, codeHash, nowMs()).run();
    if (!claim.meta?.changes) throw new ApiError(400, 'pair_code_invalid');
    const secret = randomBytes(32);
    await env.DB.prepare(`INSERT INTO devices
      (id,merchant_id,name,secret_ciphertext,device_hash,app_version,paired_at,last_seen_at,online_state)
      VALUES(?,?,?,?,?,?,?,?,1)`)
      .bind(deviceId, row.merchant_id, cleanText(data.name || 'Perangkat', 100) || 'Perangkat',
        await encryptSecret(env, secret),
        typeof data.deviceHash === 'string' ? cleanText(data.deviceHash, 128) : null,
        typeof data.appVersion === 'string' ? cleanText(data.appVersion, 32) : null,
        nowMs(), nowMs()).run();
    await recordEvent(env, row.merchant_id, 'device.online', true, { device: { id: deviceId, name: cleanText(data.name || 'Perangkat', 100), online: true } });
    return json({ deviceId, deviceSecret: b64url(secret), config: await merchantConfig(env, row.merchant_id) });
  }
  const device = await authDevice(env, request, path, raw);
  if (path === '/v1/listener/events' && method === 'POST') {
    if (enc.encode(raw).length > 49152) throw new ApiError(413, 'batch_too_large');
    const data = parseJson(raw);
    if (!Array.isArray(data.events) || data.events.some((e) => !e || typeof e !== 'object' || Array.isArray(e))) throw new ApiError(400, 'events_invalid');
    if (data.events.length > 50) throw new ApiError(413, 'batch_too_large');
    const results = [];
    for (const ev of data.events) results.push(await processListenerEvent(env, device, ev));
    return json({ results });
  }
  if (path === '/v1/listener/heartbeat' && method === 'POST') {
    await env.DB.prepare('UPDATE devices SET last_heartbeat=? WHERE id=?').bind(cleanText(raw, 2000), device.id).run();
    return json({ config: await merchantConfig(env, device.merchant_id), sleeping: false });
  }
  if (path === '/v1/listener/check' && method === 'POST') {
    const amount = parseJson(raw).amount;
    if (!Number.isSafeInteger(amount) || amount < 0 || amount > MAX_AMOUNT) throw new ApiError(400, 'amount_invalid');
    const { results } = await env.DB.prepare(`SELECT * FROM events WHERE merchant_id=? AND amount=? AND received_at>=?
      ORDER BY received_at DESC LIMIT 20`).bind(device.merchant_id, amount, nowMs() - 30 * 86400000).all();
    let payment = null;
    for (const ev of results) if (ev.invoice_id) {
      const inv = await env.DB.prepare('SELECT * FROM invoices WHERE id=?').bind(ev.invoice_id).first();
      if (inv) { payment = await invoiceJson(env, inv); break; }
    }
    return json({ found: results.length > 0, events: results.map((e) => ({ id: e.id, pkg: e.pkg, amount: e.amount, outcome: e.outcome, postedAt: e.posted_at })), payment });
  }
  if (path === '/v1/listener/invoices' && method === 'POST') {
    const data = parseJson(raw);
    const row = await createInvoice(env, device.merchant_id, { amount: data.amount, description: data.description || '', qrisId: data.qrisId });
    return json({ payment: await invoiceJson(env, row) }, 201);
  }
  if (path === '/v1/listener/invoices' && method === 'GET') {
    await expireInvoices(env, device.merchant_id);
    const { results } = await env.DB.prepare('SELECT * FROM invoices WHERE merchant_id=? ORDER BY created_at DESC LIMIT 50').bind(device.merchant_id).all();
    return json({ payments: await Promise.all(results.map((r) => invoiceJson(env, r))) });
  }
  const mark = path.match(/^\/v1\/listener\/invoices\/([^/]+)\/mark-paid$/);
  if (mark && method === 'POST') {
    if (!await markInvoicePaid(env, device.merchant_id, mark[1], null)) throw new ApiError(404, 'invoice_not_found');
    return json({ ok: true });
  }
  throw new ApiError(404, 'not_found');
}
async function merchantApiRoutes(env, request, path, raw, url) {
  const merchant = await authApiKey(env, request);
  await rateLimit(env, `api:${merchant.id}`, 120, 60 * 1000);
  const method = request.method;
  if (path === '/api/v1/invoices' && method === 'POST') {
    const data = parseJson(raw);
    const row = await createInvoice(env, merchant.id, { amount: data.amount, description: data.description || '', qrisId: data.qrisId });
    return json({ payment: await invoiceJson(env, row) }, 201);
  }
  if (path === '/api/v1/invoices' && method === 'GET') {
    await expireInvoices(env, merchant.id);
    const { results } = await env.DB.prepare('SELECT * FROM invoices WHERE merchant_id=? ORDER BY created_at DESC LIMIT 50').bind(merchant.id).all();
    return json({ payments: await Promise.all(results.map((r) => invoiceJson(env, r))) });
  }
  const v1 = path.match(/^\/api\/v1\/invoices\/([^/]+)$/);
  if (v1 && method === 'GET') {
    await expireInvoices(env, merchant.id);
    const row = await env.DB.prepare('SELECT * FROM invoices WHERE id=? AND merchant_id=?').bind(v1[1], merchant.id).first();
    if (!row) throw new ApiError(404, 'invoice_not_found');
    return json({ payment: await invoiceJson(env, row) });
  }
  if (path === '/api/v2/invoices' && method === 'POST') {
    const data = parseJson(raw);
    const idem = request.headers.get('idempotency-key') || '';
    if (idem) {
      const requestHash = await sha256Hex(raw);
      // Klaim kunci dulu (placeholder status 0) sebelum membuat invoice:
      // request identik bersamaan hanya satu yang membuat invoice.
      const claim = await env.DB.prepare(
        'INSERT OR IGNORE INTO idempotency_keys(merchant_id,key,request_hash,response_status,response_body,created_at) VALUES(?,?,?,0,?,?)'
      ).bind(merchant.id, idem, requestHash, '', nowMs()).run();
      if (!claim.meta?.changes) {
        let existing = await env.DB.prepare('SELECT * FROM idempotency_keys WHERE merchant_id=? AND key=?').bind(merchant.id, idem).first();
        if (existing && existing.request_hash !== requestHash) throw new ApiError(409, 'idempotency_conflict');
        for (let i = 0; existing && existing.response_status === 0 && i < 50; i++) {
          await new Promise((r) => setTimeout(r, 40));
          existing = await env.DB.prepare('SELECT * FROM idempotency_keys WHERE merchant_id=? AND key=?').bind(merchant.id, idem).first();
        }
        if (!existing || existing.response_status === 0) throw new ApiError(409, 'idempotency_in_progress');
        return new Response(existing.response_body, { status: existing.response_status, headers: { 'content-type': 'application/json', 'cache-control': 'no-store' } });
      }
      try {
        const row = await createInvoice(env, merchant.id, data);
        const resource = await invoiceResource(env, row);
        const body = JSON.stringify(resource);
        await env.DB.prepare('UPDATE idempotency_keys SET response_status=201,response_body=? WHERE merchant_id=? AND key=? AND response_status=0')
          .bind(body, merchant.id, idem).run();
        return new Response(body, { status: 201, headers: { 'content-type': 'application/json', 'cache-control': 'no-store', location: `/api/v2/invoices/${row.id}` } });
      } catch (e) {
        await env.DB.prepare('DELETE FROM idempotency_keys WHERE merchant_id=? AND key=? AND response_status=0')
          .bind(merchant.id, idem).run().catch(() => {});
        throw e;
      }
    }
    const row = await createInvoice(env, merchant.id, data);
    return json(await invoiceResource(env, row), 201, { location: `/api/v2/invoices/${row.id}` });
  }
  if (path === '/api/v2/invoices' && method === 'GET') {
    await expireInvoices(env, merchant.id);
    const limit = Math.max(1, Math.min(100, Number(url.searchParams.get('limit') || 20) || 20));
    const status = url.searchParams.get('status') || '';
    const query = status
      ? 'SELECT * FROM invoices WHERE merchant_id=? AND status=? ORDER BY created_at DESC,id DESC LIMIT ?'
      : 'SELECT * FROM invoices WHERE merchant_id=? ORDER BY created_at DESC,id DESC LIMIT ?';
    const stmt = status ? env.DB.prepare(query).bind(merchant.id, status, limit) : env.DB.prepare(query).bind(merchant.id, limit);
    const { results } = await stmt.all();
    return json({ data: await Promise.all(results.map((r) => invoiceResource(env, r))) });
  }
  const v2 = path.match(/^\/api\/v2\/invoices\/([^/]+)$/);
  if (v2 && method === 'GET') {
    await expireInvoices(env, merchant.id);
    const row = await env.DB.prepare('SELECT * FROM invoices WHERE id=? AND merchant_id=?').bind(v2[1], merchant.id).first();
    if (!row) throw new ApiError(404, 'invoice_not_found');
    const resource = await invoiceResource(env, row);
    const etag = `"${await sha256Hex(JSON.stringify(resource))}"`;
    if (request.headers.get('if-none-match') === etag) return new Response(null, { status: 304, headers: { etag } });
    return json(resource, 200, { etag });
  }
  const cancel = path.match(/^\/api\/v2\/invoices\/([^/]+)\/cancel$/);
  if (cancel && method === 'POST') {
    await env.DB.prepare(`UPDATE invoices SET status='cancelled',status_changed_at=? WHERE id=? AND merchant_id=? AND status='pending'`)
      .bind(nowMs(), cancel[1], merchant.id).run();
    const row = await env.DB.prepare('SELECT * FROM invoices WHERE id=? AND merchant_id=?').bind(cancel[1], merchant.id).first();
    // Retry cancel yang sudah cancelled tetap sukses dan memastikan
    // webhook payment.cancelled ada (recordEvent idempoten).
    if (!row || row.status !== 'cancelled') throw new ApiError(404, 'invoice_not_found');
    await recordEvent(env, merchant.id, 'payment.cancelled', row.livemode, { invoice: await invoiceJson(env, row) }, row.id);
    return json(await invoiceResource(env, row));
  }
  if (path === '/api/v2/events' && method === 'GET') {
    const limit = Math.max(1, Math.min(100, Number(url.searchParams.get('limit') || 50) || 50));
    const { results } = await env.DB.prepare('SELECT * FROM api_events WHERE merchant_id=? ORDER BY created_at DESC,id DESC LIMIT ?')
      .bind(merchant.id, limit).all();
    return json({ data: results.map((r) => ({ id: r.id, type: r.type, livemode: Boolean(r.livemode), created_at: iso(r.created_at), data: JSON.parse(r.data) })) });
  }
  if (path === '/api/v2/qris' && method === 'GET') {
    const { results } = await env.DB.prepare('SELECT id,label,provider,nmid,usable,created_at FROM qris_accounts WHERE merchant_id=? ORDER BY created_at').bind(merchant.id).all();
    return json({ data: results.map((r) => ({ ...r, usable: Boolean(r.usable) })) });
  }
  if (path === '/api/v2/devices' && method === 'GET') {
    const { results } = await env.DB.prepare('SELECT id,name,app_version,paired_at,last_seen_at,revoked FROM devices WHERE merchant_id=? ORDER BY paired_at DESC').bind(merchant.id).all();
    return json({ data: results.map((r) => ({ ...r, online: Boolean(r.last_seen_at && r.last_seen_at >= nowMs() - DEVICE_ONLINE_WINDOW_MS), revoked: Boolean(r.revoked) })) });
  }
  throw new ApiError(404, 'not_found');
}
export async function handleRequest(request, env, ctx) {
  const url = new URL(request.url); const path = url.pathname;
  try {
    if (path === '/healthz' || path === '/health') {
      await ensureSchema(env);
      await env.DB.prepare('SELECT 1 AS ok').first();
      let encryption = true; try { encryptionKey(env); } catch { encryption = false; }
      return json({ ok: true, service: 'qris-listener', runtime: 'cloudflare-workers', database: true, encryption_configured: encryption });
    }
    if (path === '/' && request.method === 'GET') {
      // Tanpa sesi valid hanya halaman daftar/masuk yang dikirim; panel
      // QRIS, pairing, dan webhook tidak ada di HTML sama sekali.
      let html = AUTH_HTML;
      try {
        await ensureSchema(env);
        await authSession(env, request);
        html = DASHBOARD_HTML;
      } catch { /* belum login: tetap halaman daftar/masuk */ }
      return new Response(html, { headers: { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store', 'x-content-type-options': 'nosniff', 'x-frame-options': 'DENY', 'referrer-policy': 'no-referrer', 'content-security-policy': "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'" } });
    }
    await ensureSchema(env);
    const raw = request.method === 'GET' || request.method === 'HEAD' ? '' : await readRaw(request, path === '/v1/listener/events' ? 49152 : 65536);
    if (path.startsWith('/api/merchant/')) return await merchantRoutes(env, request, path, raw);
    if (path.startsWith('/v1/listener/')) return await listenerRoutes(env, request, path, raw);
    if (path.startsWith('/api/v1/') || path.startsWith('/api/v2/')) return await merchantApiRoutes(env, request, path, raw, url);
    throw new ApiError(404, 'not_found');
  } catch (e) {
    if (e instanceof ApiError) {
      return path.startsWith('/api/v2/') ? problem(e.status, e.code, e.message) : json({ code: e.code, message: e.message }, e.status);
    }
    console.error('qris-listener error', e?.message || e);
    return json({ code: 'internal_error', message: 'Kesalahan internal.' }, 500);
  }
}
export default {
  fetch(request, env, ctx) { return handleRequest(request, env, ctx); },
  scheduled(event, env, ctx) { ctx.waitUntil(runScheduled(env)); },
};
