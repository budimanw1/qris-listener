"""Uji end-to-end PoC: admin -> pairing -> invoice -> notifikasi -> lunas.

Jalankan: python3 test_e2e.py   (server dinyalakan otomatis di port bebas)
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
os.environ["POC_DB"] = ":memory:" if False else os.path.join(os.path.dirname(__file__), "test.db")
if os.path.exists(os.environ["POC_DB"]):
    os.remove(os.environ["POC_DB"])

import hashlib  # noqa: E402
import hmac  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

import server  # noqa: E402
from amount_parser import extract_amount  # noqa: E402
from client_sim import ListenerClient  # noqa: E402
from qris import build_static_sample, make_dynamic, parse_tlv, verify_crc  # noqa: E402

PASS = []


def check(name: str, cond: bool, extra: str = ""):
    PASS.append(cond)
    print(f"{'OK ' if cond else 'GAGAL'} {name} {extra}")
    assert cond, name


def admin(path: str, body: dict) -> dict:
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}{path}", data=json.dumps(body).encode(), method="POST")
    req.add_header("X-Admin-Token", "dev-admin")
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode())


# --- unit: parser nominal ---
check("parser Rp50.123", extract_amount("Pembayaran Rp50.123 diterima") == 50123)
check("parser Rp 1.250.000,00", extract_amount("masuk Rp 1.250.000,00 dari QRIS") == 1250000)
check("parser tanpa nominal", extract_amount("Halo, apa kabar?") is None)
check("parser nominal kecil diabaikan", extract_amount("Rp50 saja") is None)

# --- unit: QRIS dinamis ---
static = build_static_sample()
check("CRC payload statis valid", verify_crc(static))
dynamic = make_dynamic(static, 50123)
tags = dict(parse_tlv(dynamic))
check("tag 01 jadi dinamis (12)", tags.get("01") == "12")
check("tag 54 = nominal", tags.get("54") == "50123")
check("CRC payload dinamis valid", verify_crc(dynamic))

# --- e2e: server + penerima webhook ---
received = []


class WebhookReceiver(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        received.append({"headers": dict(self.headers), "body": body})
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


hook_httpd = ThreadingHTTPServer(("127.0.0.1", 0), WebhookReceiver)
threading.Thread(target=hook_httpd.serve_forever, daemon=True).start()
webhook_url = f"http://127.0.0.1:{hook_httpd.server_address[1]}/hook"

httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
PORT = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{PORT}"

merchant = admin("/admin/merchants", {"name": "Warung Test", "qrisPayload": static,
                                      "qrisLabel": "QRIS Warung", "provider": "gopay",
                                      "webhookUrl": webhook_url,
                                      "webhookSecret": "rahasia-webhook"})
check("merchant dibuat", bool(merchant["merchantId"]))
code = admin("/admin/pair-codes", {"merchantId": merchant["merchantId"]})["code"]

client = ListenerClient(base)
paired = client.pair(code)
check("pairing berhasil", bool(paired["deviceId"]) and bool(paired["deviceSecret"]))
check("config berisi packages", "com.gojek.gopaymerchant" in paired["config"]["packages"])

status, hb = client.heartbeat()
check("heartbeat OK", status == 200 and hb["sleeping"] is False)

invoice = client.create_invoice(50_000, "Nasi + es teh")
check("invoice punya kode unik", 1 <= invoice["uniqueCode"] <= 999)
check("payable = amount + unique", invoice["payable"] == 50_000 + invoice["uniqueCode"])
check("qrString dinamis valid", verify_crc(invoice["qrString"])
      and dict(parse_tlv(invoice["qrString"])).get("54") == str(invoice["payable"]))

payable_idr = f"{invoice['payable']:,}".replace(",", ".")
result = client.send_notification(
    "com.gojek.gopaymerchant", "GoPay Merchant",
    f"Pembayaran QRIS Rp{payable_idr} diterima dari pelanggan")
check("notifikasi cocok -> paid", result["outcome"] == "paid", str(result))
check("amount terparse", result["amount"] == invoice["payable"])

result2 = client.send_notification(
    "com.gojek.gopaymerchant", "GoPay Merchant", "Pembayaran QRIS Rp77.777 diterima")
check("nominal asing -> unmatched", result2["outcome"] == "unmatched", str(result2))

result3 = client.send_notification(
    "com.whatsapp", "WhatsApp", "Pembayaran Rp50.123 diterima")
check("package di luar daftar -> ignored", result3["outcome"] == "ignored", str(result3))

found = client.check(invoice["payable"])
check("check menemukan riwayat", found["found"] and found["payment"]["status"] == "paid")

check("webhook terkirim", len(received) == 1, f"diterima={len(received)}")
if received:
    hook = received[0]
    payload = json.loads(hook["body"].decode())
    check("webhook event invoice.paid", payload["event"] == "invoice.paid"
          and payload["invoice"]["id"] == invoice["id"])
    ts = hook["headers"].get("X-Kq-Timestamp") or hook["headers"].get("X-KQ-Timestamp")
    sig = hook["headers"].get("X-Kq-Signature") or hook["headers"].get("X-KQ-Signature")
    expected = hmac.new(b"rahasia-webhook", f"{ts}.".encode() + hook["body"],
                        hashlib.sha256).hexdigest()
    check("signature webhook valid", hmac.compare_digest(expected, sig or ""))

# signature salah harus ditolak
client.secret = b"salah" * 8
status, data = client.heartbeat()
check("signature salah ditolak", status == 401 and data["code"] == "signature_invalid")

httpd.shutdown()
print(f"\nSemua {len(PASS)} pemeriksaan lolos.")
