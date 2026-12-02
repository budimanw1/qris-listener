"""PoC server layanan listener QRIS.

Mengimplementasikan protokol dari BLUEPRINT.md dengan Python stdlib +
SQLite (tanpa dependensi). Jalankan:  python3 server.py [port]
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from amount_parser import extract_amount
from qris import make_dynamic

ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "dev-admin")
DB_PATH = os.environ.get("POC_DB", os.path.join(os.path.dirname(__file__), "poc.db"))
TIMESTAMP_WINDOW = 300  # detik, anti-replay
PAIR_CODE_TTL = 15 * 60
INVOICE_TTL = 15 * 60
PAID_LATE_GRACE = 60 * 60

MERCHANT_PACKAGES = [
    "com.gojek.gopaymerchant", "com.shopeepay.merchant.id", "id.dana",
    "com.interactive.qrisid", "id.co.speedcash.merchant", "com.bca.msb",
    "id.bmri.livinmerchant", "id.co.bri.merchant", "co.id.bankbsi.qrismerchant",
    "com.grab.merchant",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS merchants (
  id TEXT PRIMARY KEY, name TEXT, created_at INTEGER,
  webhook_url TEXT, webhook_secret TEXT);
CREATE TABLE IF NOT EXISTS webhook_deliveries (
  id TEXT PRIMARY KEY, merchant_id TEXT, invoice_id TEXT, url TEXT,
  status_code INTEGER, attempts INTEGER, created_at INTEGER);
CREATE TABLE IF NOT EXISTS qris_accounts (
  id TEXT PRIMARY KEY, merchant_id TEXT, label TEXT, provider TEXT,
  static_payload TEXT, usable INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS pair_codes (
  code TEXT PRIMARY KEY, merchant_id TEXT, expires_at INTEGER, used_by TEXT);
CREATE TABLE IF NOT EXISTS devices (
  id TEXT PRIMARY KEY, merchant_id TEXT, name TEXT, secret BLOB,
  device_hash TEXT, paired_at INTEGER, last_seen_at INTEGER, revoked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS seen_signatures (
  device_id TEXT, signature TEXT, PRIMARY KEY (device_id, signature));
CREATE TABLE IF NOT EXISTS invoices (
  id TEXT PRIMARY KEY, merchant_id TEXT, qris_id TEXT, amount INTEGER,
  unique_code INTEGER, payable INTEGER, description TEXT, status TEXT,
  created_at INTEGER, expires_at INTEGER, paid_event_id TEXT, paid_at INTEGER);
CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY, device_id TEXT, merchant_id TEXT, pkg TEXT,
  title TEXT, text TEXT, big_text TEXT, sub_text TEXT, lines TEXT,
  group_summary INTEGER, posted_at INTEGER, received_at INTEGER,
  amount INTEGER, outcome TEXT, invoice_id TEXT);
"""


def now_ms() -> int:
    return int(time.time() * 1000)


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str = ""):
        self.status, self.code, self.message = status, code, message or code


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ---------- util ----------
    def log_message(self, *args):  # diamkan log bawaan
        pass

    def _send(self, status: int, obj: dict):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _json(self, raw: bytes) -> dict:
        try:
            return json.loads(raw.decode() or "{}")
        except Exception:
            raise ApiError(400, "invalid_json")

    def _require_admin(self):
        if self.headers.get("X-Admin-Token") != ADMIN_TOKEN:
            raise ApiError(401, "admin_unauthorized")

    def _auth_device(self, raw: bytes) -> sqlite3.Row:
        device_id = self.headers.get("X-KQ-Device", "")
        ts = self.headers.get("X-KQ-Timestamp", "")
        sig = self.headers.get("X-KQ-Signature", "")
        conn = db()
        device = conn.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
        if device is None:
            raise ApiError(401, "device_unknown")
        if device["revoked"]:
            raise ApiError(403, "device_revoked")
        try:
            ts_int = int(ts)
        except ValueError:
            raise ApiError(401, "signature_invalid")
        if abs(int(time.time()) - ts_int) > TIMESTAMP_WINDOW:
            raise ApiError(401, "signature_invalid", "timestamp di luar jendela")
        canonical = f"{ts}\n{self.command}\n{self.path}\n{raw.decode()}"
        expected = hmac.new(device["secret"], canonical.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            raise ApiError(401, "signature_invalid")
        try:
            conn.execute("INSERT INTO seen_signatures VALUES (?,?)", (device_id, sig))
            conn.commit()
        except sqlite3.IntegrityError:
            raise ApiError(401, "signature_invalid", "replay terdeteksi")
        return device

    def _config(self, conn, merchant_id: str) -> dict:
        rows = conn.execute(
            "SELECT * FROM qris_accounts WHERE merchant_id=?", (merchant_id,)
        ).fetchall()
        return {
            "heartbeatSeconds": 180,
            "packages": MERCHANT_PACKAGES,
            "qris": [
                {"id": r["id"], "label": r["label"], "provider": r["provider"]}
                for r in rows
            ],
            "accountQris": [
                {
                    "id": r["id"], "label": r["label"], "provider": r["provider"],
                    "usable": bool(r["usable"]),
                }
                for r in rows
            ],
            "minAppVersion": "",
            "announcement": None,
        }

    # ---------- routing ----------
    def do_GET(self):
        self._route(b"")

    def do_POST(self):
        self._route(self._body())

    def _route(self, raw: bytes):
        try:
            path, method = self.path, self.command
            if path == "/admin/merchants" and method == "POST":
                return self._admin_create_merchant(raw)
            if path == "/admin/pair-codes" and method == "POST":
                return self._admin_pair_code(raw)
            if path == "/v1/listener/pair" and method == "POST":
                return self._pair(raw)
            if path == "/v1/listener/events" and method == "POST":
                return self._events(raw)
            if path == "/v1/listener/heartbeat" and method == "POST":
                return self._heartbeat(raw)
            if path == "/v1/listener/check" and method == "POST":
                return self._check(raw)
            if path == "/v1/listener/invoices" and method == "POST":
                return self._create_invoice(raw)
            if path == "/v1/listener/invoices" and method == "GET":
                return self._list_invoices(raw)
            if path.startswith("/v1/listener/invoices/") and path.endswith("/mark-paid"):
                return self._mark_paid(raw, path.split("/")[4])
            raise ApiError(404, "not_found")
        except ApiError as e:
            self._send(e.status, {"code": e.code, "message": e.message})
        except Exception as e:  # jangan bocorkan stack trace ke client
            self._send(500, {"code": "internal", "message": str(e)})

    # ---------- admin ----------
    def _admin_create_merchant(self, raw):
        self._require_admin()
        data = self._json(raw)
        conn = db()
        merchant_id = uuid.uuid4().hex
        conn.execute("INSERT INTO merchants VALUES (?,?,?,?,?)",
                     (merchant_id, data.get("name", "Merchant"), now_ms(),
                      data.get("webhookUrl"), data.get("webhookSecret")))
        qris_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO qris_accounts VALUES (?,?,?,?,?,1)",
            (qris_id, merchant_id, data.get("qrisLabel", "QRIS Utama"),
             data.get("provider", ""), data.get("qrisPayload", "")),
        )
        conn.commit()
        self._send(201, {"merchantId": merchant_id, "qrisId": qris_id})

    def _admin_pair_code(self, raw):
        self._require_admin()
        data = self._json(raw)
        conn = db()
        code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
        conn.execute("INSERT INTO pair_codes VALUES (?,?,?,NULL)",
                     (code, data["merchantId"], now_ms() + PAIR_CODE_TTL * 1000))
        conn.commit()
        self._send(201, {"code": code, "expiresInSeconds": PAIR_CODE_TTL})

    # ---------- listener ----------
    def _pair(self, raw):
        data = self._json(raw)
        conn = db()
        row = conn.execute("SELECT * FROM pair_codes WHERE code=?",
                           (data.get("code", ""),)).fetchone()
        if row is None or row["used_by"] or row["expires_at"] < now_ms():
            raise ApiError(400, "pair_code_invalid")
        device_id = uuid.uuid4().hex
        secret = secrets.token_bytes(32)
        conn.execute(
            "INSERT INTO devices VALUES (?,?,?,?,?,?,?,0)",
            (device_id, row["merchant_id"], data.get("name", "Perangkat"),
             secret, data.get("deviceHash"), now_ms(), now_ms()),
        )
        conn.execute("UPDATE pair_codes SET used_by=? WHERE code=?",
                     (device_id, row["code"]))
        conn.commit()
        self._send(200, {
            "deviceId": device_id,
            "deviceSecret": b64url(secret),
            "config": self._config(conn, row["merchant_id"]),
        })

    def _events(self, raw):
        device = self._auth_device(raw)
        data = self._json(raw)
        events = data.get("events") or []
        if len(events) > 50 or len(raw) > 49_152:
            raise ApiError(413, "batch_too_large")
        conn = db()
        results, paid_invoice_ids = [], []
        for ev in events:
            result = self._process_event(conn, device, ev)
            invoice_id = result.pop("_invoice_id", None)
            if invoice_id and result["outcome"] in ("paid", "paid_late"):
                paid_invoice_ids.append(invoice_id)
            results.append(result)
        conn.commit()
        for invoice_id in paid_invoice_ids:
            self._fire_webhook(conn, device["merchant_id"], invoice_id)
        self._send(200, {"results": results})

    def _process_event(self, conn, device, ev: dict) -> dict:
        event_id = ev.get("id") or uuid.uuid4().hex
        existing = conn.execute("SELECT outcome, amount FROM events WHERE id=?",
                                (event_id,)).fetchone()
        if existing:  # idempotency: event sama tidak diproses dua kali
            return {"id": event_id, "outcome": existing["outcome"],
                    "amount": existing["amount"], "_invoice_id": None}

        pkg = ev.get("pkg", "")
        combined = " ".join(str(ev.get(k) or "") for k in
                            ("title", "text", "bigText", "subText", "lines"))
        amount = extract_amount(combined, pkg)
        outcome, invoice_id = "ignored", None
        if pkg in MERCHANT_PACKAGES:
            if amount is None:
                outcome = "invalid"
            else:
                outcome, invoice_id = self._match_invoice(
                    conn, device["merchant_id"], amount, event_id)
        conn.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (event_id, device["id"], device["merchant_id"], pkg,
             ev.get("title"), ev.get("text"), ev.get("bigText"), ev.get("subText"),
             ev.get("lines"), 1 if ev.get("groupSummary") else 0,
             ev.get("postedAt"), now_ms(), amount, outcome, invoice_id),
        )
        return {"id": event_id, "outcome": outcome, "amount": amount,
                "_invoice_id": invoice_id}

    def _match_invoice(self, conn, merchant_id, amount, event_id):
        now = now_ms()
        row = conn.execute(
            "SELECT * FROM invoices WHERE merchant_id=? AND payable=? AND status='pending' "
            "ORDER BY created_at LIMIT 1", (merchant_id, amount)).fetchone()
        if row is None:
            return "unmatched", None
        late = row["expires_at"] < now
        if late and row["expires_at"] + PAID_LATE_GRACE * 1000 < now:
            return "unmatched", None
        conn.execute(
            "UPDATE invoices SET status='paid', paid_event_id=?, paid_at=? WHERE id=?",
            (event_id, now, row["id"]))
        return ("paid_late" if late else "paid"), row["id"]

    def _heartbeat(self, raw):
        device = self._auth_device(raw)
        conn = db()
        conn.execute("UPDATE devices SET last_seen_at=? WHERE id=?",
                     (now_ms(), device["id"]))
        conn.commit()
        self._send(200, {"config": self._config(conn, device["merchant_id"]),
                         "sleeping": False})

    def _check(self, raw):
        device = self._auth_device(raw)
        amount = int(self._json(raw).get("amount") or 0)
        conn = db()
        since = now_ms() - 30 * 24 * 3600 * 1000
        events = conn.execute(
            "SELECT * FROM events WHERE merchant_id=? AND amount=? AND received_at>=? "
            "ORDER BY received_at DESC LIMIT 20",
            (device["merchant_id"], amount, since)).fetchall()
        payment = None
        for ev in events:
            if ev["invoice_id"]:
                inv = conn.execute("SELECT * FROM invoices WHERE id=?",
                                   (ev["invoice_id"],)).fetchone()
                if inv:
                    payment = self._invoice_json(inv)
                    break
        self._send(200, {
            "found": bool(events),
            "events": [{"id": e["id"], "pkg": e["pkg"], "amount": e["amount"],
                        "outcome": e["outcome"], "postedAt": e["posted_at"]}
                       for e in events],
            "payment": payment,
        })

    # ---------- invoices ----------
    def _invoice_json(self, r) -> dict:
        conn = db()
        qr_string = ""
        qris = conn.execute("SELECT * FROM qris_accounts WHERE id=?",
                            (r["qris_id"],)).fetchone()
        if qris and qris["static_payload"]:
            try:
                qr_string = make_dynamic(qris["static_payload"], r["payable"])
            except ValueError:
                qr_string = ""
        return {
            "id": r["id"], "amount": r["amount"], "uniqueCode": r["unique_code"],
            "payable": r["payable"], "description": r["description"],
            "status": r["status"], "expiresAt": r["expires_at"],
            "payUrl": f"https://pay.example.id/i/{r['id']}",
            "qrString": qr_string,
            "qrisLabel": qris["label"] if qris else "",
        }

    def _create_invoice(self, raw):
        device = self._auth_device(raw)
        data = self._json(raw)
        amount = int(data.get("amount") or 0)
        if amount <= 0:
            raise ApiError(400, "amount_invalid")
        conn = db()
        qris_id = data.get("qrisId")
        if not qris_id:
            row = conn.execute(
                "SELECT id FROM qris_accounts WHERE merchant_id=? AND usable=1 LIMIT 1",
                (device["merchant_id"],)).fetchone()
            qris_id = row["id"] if row else None
        pending_payables = {
            r["payable"] for r in conn.execute(
                "SELECT payable FROM invoices WHERE merchant_id=? AND status='pending'",
                (device["merchant_id"],)).fetchall()
        }
        unique = next((c for c in range(1, 1000) if amount + c not in pending_payables), None)
        if unique is None:
            raise ApiError(409, "unique_code_exhausted")
        invoice_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO invoices VALUES (?,?,?,?,?,?,?,'pending',?,?,NULL,NULL)",
            (invoice_id, device["merchant_id"], qris_id, amount, unique,
             amount + unique, data.get("description", ""), now_ms(),
             now_ms() + INVOICE_TTL * 1000),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        self._send(201, {"payment": self._invoice_json(row)})

    def _list_invoices(self, raw):
        device = self._auth_device(raw)
        conn = db()
        rows = conn.execute(
            "SELECT * FROM invoices WHERE merchant_id=? ORDER BY created_at DESC LIMIT 50",
            (device["merchant_id"],)).fetchall()
        self._send(200, {"payments": [self._invoice_json(r) for r in rows]})

    def _mark_paid(self, raw, invoice_id):
        device = self._auth_device(raw)
        conn = db()
        cur = conn.execute(
            "UPDATE invoices SET status='paid', paid_at=? WHERE id=? AND merchant_id=? "
            "AND status='pending'", (now_ms(), invoice_id, device["merchant_id"]))
        conn.commit()
        if cur.rowcount == 0:
            raise ApiError(404, "invoice_not_found")
        self._fire_webhook(conn, device["merchant_id"], invoice_id)
        self._send(200, {"ok": True})

    # ---------- webhook ----------
    def _fire_webhook(self, conn, merchant_id: str, invoice_id: str):
        """Kirim webhook invoice.paid bertanda tangan HMAC ke URL merchant."""
        merchant = conn.execute("SELECT * FROM merchants WHERE id=?",
                                (merchant_id,)).fetchone()
        if not merchant or not merchant["webhook_url"]:
            return
        invoice = conn.execute("SELECT * FROM invoices WHERE id=?",
                               (invoice_id,)).fetchone()
        payload = {"event": "invoice.paid",
                   "invoice": self._invoice_json(invoice), "sentAt": now_ms()}
        body = json.dumps(payload).encode()
        ts = str(int(time.time()))
        secret = (merchant["webhook_secret"] or "").encode()
        sig = hmac.new(secret, f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        status_code, attempts = 0, 0
        for delay in (0, 0.2, 0.5):  # PoC: 3 percobaan; produksi pakai antrean
            if delay:
                time.sleep(delay)
            attempts += 1
            req = urllib.request.Request(merchant["webhook_url"], data=body,
                                         method="POST")
            req.add_header("Content-Type", "application/json")
            req.add_header("X-KQ-Timestamp", ts)
            req.add_header("X-KQ-Signature", sig)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    status_code = resp.status
            except urllib.error.HTTPError as e:
                status_code = e.code
            except Exception:
                status_code = 0
            if 200 <= status_code < 300:
                break
        conn.execute("INSERT INTO webhook_deliveries VALUES (?,?,?,?,?,?,?)",
                     (uuid.uuid4().hex, merchant_id, invoice_id,
                      merchant["webhook_url"], status_code, attempts, now_ms()))
        conn.commit()


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8791
    host = os.environ.get("HOST", "0.0.0.0")  # 0.0.0.0 agar port mapping Docker berfungsi
    db().close()
    print(f"PoC server jalan di http://{host}:{port}  (ADMIN_TOKEN={ADMIN_TOKEN})")
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
