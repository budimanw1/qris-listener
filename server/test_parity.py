"""Uji paritas fitur vs KonekQR: API key berscope, mode uji + simulate,
Events API long-poll, pay_url, Standard Webhooks, require_detection,
expected_nmid, browser block, i18n. Jalankan: python3 test_parity.py
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.cookiejar
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(__file__))
from qris import build_static_sample  # noqa: E402

PASS = []


def check(name, cond, extra=""):
    PASS.append(cond)
    print(f"{'OK ' if cond else 'GAGAL'} {name} {extra}")
    assert cond, name


received = []


class HookHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        received.append({"headers": {k.lower(): v for k, v in self.headers.items()},
                         "body": body})
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


hook_httpd = HTTPServer(("127.0.0.1", 0), HookHandler)
threading.Thread(target=hook_httpd.serve_forever, daemon=True).start()
HOOK_URL = f"http://127.0.0.1:{hook_httpd.server_address[1]}/hook"

DB_FILE = os.path.join(os.path.dirname(__file__), "test_parity.db")
if os.path.exists(DB_FILE):
    os.remove(DB_FILE)
env = dict(os.environ, DB_PATH=DB_FILE, PORT="8793", HOST="127.0.0.1", ALLOW_REGISTRATION="1", ALLOW_LOCAL_WEBHOOKS="1", BACKUP_INTERVAL_HOURS="0")
proc = subprocess.Popen([sys.executable, "main.py"], cwd=os.path.dirname(__file__),
                        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
BASE = "http://127.0.0.1:8793"
try:
    for _ in range(50):
        try:
            urllib.request.urlopen(BASE + "/healthz", timeout=1)
            break
        except Exception:
            time.sleep(0.2)

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def form(method, path, data=None):
        body = urllib.parse.urlencode(data, doseq=True).encode() if data else None
        r = urllib.request.Request(BASE + path, data=body, method=method)
        try:
            with opener.open(r) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def csrf_of(html_text):
        return re.search(r"name='csrf' value='([^']+)'", html_text).group(1)

    _, reg_html = form("POST", "/register", {"name": "Toko Paritas",
                                             "email": "par@test.id",
                                             "password": "password123"})
    # Key utama hanya tampil sekali di respons register (hash di server).
    live_key = re.search(r"API key utama Anda[^<]*<code>(qris_[^<]+)</code>",
                         reg_html).group(1)
    _, h = form("GET", "/qris")
    form("POST", "/qris", {"csrf": csrf_of(h), "label": "QRIS 1", "provider": "dana",
                           "nmid": "ID1234567890123",
                           "static_payload": build_static_sample()})

    # endpoint webhook via dashboard
    _, h = form("GET", "/settings/webhook")
    _, h = form("POST", "/settings/webhook-endpoints",
                {"csrf": csrf_of(h), "url": HOOK_URL, "events": "*"})
    secret = re.search(r"whsec_[A-Za-z0-9+/=]+", h).group(0)
    check("endpoint webhook + secret whsec_", secret.startswith("whsec_"))

    # API key uji + key read-only via dashboard
    _, h = form("GET", "/settings/api-keys")
    _, h = form("POST", "/settings/api-keys",
                {"csrf": csrf_of(h), "name": "uji", "mode": "test",
                 "scopes": ["invoices:read", "invoices:write", "events:read"]})
    test_key = re.search(r"qris_test_[A-Za-z0-9_\-]+", h).group(0)
    _, h = form("GET", "/settings/api-keys")
    _, h = form("POST", "/settings/api-keys",
                {"csrf": csrf_of(h), "name": "readonly", "mode": "live",
                 "scopes": ["invoices:read"]})
    ro_key = re.search(r"API key baru \(simpan sekarang[^<]*<code>(qris_[^<]+)</code>",
                       h).group(1)
    _, h = form("GET", "/settings/api-key")
    check("key utama tidak tampil lagi di settings",
          live_key not in h and "data-key=" not in h)
    check("key uji + readonly dibuat", bool(test_key and ro_key))

    def api(method, path, body=None, key=None, headers=None):
        raw = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(BASE + path, data=raw, method=method)
        r.add_header("Content-Type", "application/json")
        if key:
            r.add_header("Authorization", f"Bearer {key}")
        for k, v in (headers or {}).items():
            r.add_header(k, v)
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, dict(resp.headers), resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode()

    # browser block
    status, _, text = api("GET", "/api/v2/invoices", key=live_key,
                          headers={"Origin": "https://jahat.example"})
    check("403 browser_not_allowed", status == 403
          and json.loads(text)["code"] == "browser_not_allowed")

    # scope
    status, _, text = api("POST", "/api/v2/invoices", {"amount": 1000}, key=ro_key)
    check("403 forbidden_scope", status == 403
          and json.loads(text)["code"] == "forbidden_scope")

    # require_detection tanpa perangkat
    status, _, text = api("POST", "/api/v2/invoices",
                          {"amount": 1000, "require_detection": True}, key=live_key)
    check("409 detection_offline", status == 409
          and json.loads(text)["code"] == "detection_offline")

    # expected_nmid salah / benar
    status, _, text = api("POST", "/api/v2/invoices",
                          {"amount": 1000, "expected_nmid": "SALAH"}, key=live_key)
    check("409 nmid_mismatch", status == 409
          and json.loads(text)["code"] == "nmid_mismatch")
    status, _, text = api("POST", "/api/v2/invoices",
                          {"amount": 25000, "reference_id": "INV-1001",
                           "expires_in_minutes": 30,
                           "expected_nmid": "ID1234567890123"}, key=live_key)
    inv = json.loads(text)
    check("201 live + reference_id + pay_url", status == 201
          and inv["reference_id"] == "INV-1001" and inv["livemode"] is True
          and inv["pay_url"].endswith(f"/pay/{inv['id']}"))

    # filter reference_id
    status, _, text = api("GET", "/api/v2/invoices?reference_id=INV-1001", key=live_key)
    check("filter reference_id", len(json.loads(text)["data"]) == 1)

    # halaman bayar publik
    status, _, text = api("GET", f"/pay/{inv['id']}", key=None)
    check("pay page 200 + QR", status == 200 and "qrcode.js" in text
          and "Toko Paritas" in text)

    # GET qris + devices
    status, _, text = api("GET", "/api/v2/qris", key=live_key)
    check("GET qris + nmid", json.loads(text)["data"][0]["nmid"] == "ID1234567890123")
    status, _, text = api("GET", "/api/v2/devices", key=live_key)
    check("GET devices", status == 200 and json.loads(text)["data"] == [])

    # mode uji: buat + simulate
    status, _, text = api("POST", "/api/v2/invoices", {"amount": 7000}, key=test_key)
    tinv = json.loads(text)
    check("invoice uji livemode=false", status == 201 and tinv.get("livemode") is False, f"status={status} body={text[:200]}")
    status, _, text = api("GET", "/api/v2/invoices", key=live_key)
    check("invoice uji tidak bocor ke live",
          all(d["id"] != tinv["id"] for d in json.loads(text)["data"]))
    status, _, text = api("GET", f"/pay/{tinv['id']}", key=None)
    check("pay page MODE UJI", "MODE UJI" in text)

    # long-poll: mulai polling, lalu simulate
    poll_result = {}

    def poller():
        s, _, t = api("GET", "/api/v2/events?types=payment.paid&wait=15", key=test_key)
        poll_result["status"] = s
        poll_result["data"] = json.loads(t)

    thread = threading.Thread(target=poller, daemon=True)
    thread.start()
    time.sleep(1.5)
    status, _, text = api("POST", f"/api/v2/invoices/{tinv['id']}/simulate", {}, key=test_key)
    check("simulate 200 paid", status == 200 and json.loads(text)["status"] == "paid")
    # Pembayaran mode uji bukan uang nyata: kartu statistik Dashboard
    # tidak boleh ikut menghitungnya (selaras dengan Analitik).
    _, dash = form("GET", "/dashboard")
    m_paid = re.search(r"Lunas hari ini</div><div class=\"stat\">([^<]+)</div>"
                       r"<div class=\"muted\">(\d+) transaksi", dash)
    m_pend = re.search(r"Menunggu pembayaran</div><div class=\"stat\">(\d+)</div>", dash)
    check("dashboard abaikan mode uji di statistik",
          m_paid is not None and m_paid.groups() == ("Rp0", "0")
          and m_pend is not None and m_pend.group(1) == "1",
          f"paid={m_paid.groups() if m_paid else None} "
          f"pending={m_pend.group(1) if m_pend else None}")
    thread.join(timeout=20)
    evs = poll_result.get("data", {}).get("events", [])
    check("long-poll menerima payment.paid",
          len(evs) == 1 and evs[0]["type"] == "payment.paid"
          and evs[0]["livemode"] is False)

    # kursor events
    nxt = poll_result["data"]["next"]
    status, _, text = api("GET", f"/api/v2/events?after={nxt}", key=test_key)
    check("events setelah kursor kosong", json.loads(text)["events"] == [])

    # simulate dengan key live ditolak
    status, _, text = api("POST", f"/api/v2/invoices/{inv['id']}/simulate", {}, key=live_key)
    check("403 test_mode_only", status == 403
          and json.loads(text)["code"] == "test_mode_only")

    # webhook Standard Webhooks terverifikasi
    for _ in range(30):
        if any(json.loads(r["body"])["type"] == "payment.paid" for r in received):
            break
        time.sleep(0.2)
    paid_hooks = [r for r in received if json.loads(r["body"])["type"] == "payment.paid"]
    check("webhook payment.paid diterima", len(paid_hooks) == 1)
    if paid_hooks:
        r = paid_hooks[0]
        key_bytes = base64.b64decode(secret[len("whsec_"):])
        msg = f"{r['headers']['webhook-id']}.{r['headers']['webhook-timestamp']}.".encode() + r["body"]
        expected = "v1," + base64.b64encode(
            hmac.new(key_bytes, msg, hashlib.sha256).digest()).decode()
        check("tanda tangan Standard Webhooks sah",
              expected in r["headers"]["webhook-signature"].split(" "))

    # log webhook di dashboard (tunggu status terkirim tercatat)
    h = ""
    for _ in range(25):
        _, h = form("GET", "/webhooks")
        if "payment.paid" in h and "Terkirim" in h:
            break
        time.sleep(0.2)
    check("log webhook + diagnosis", "payment.paid" in h and "Terkirim" in h)

    # i18n
    status, _, text = api("GET", "/api/v2/invoices/tidakada", key=live_key,
                          headers={"Accept-Language": "en"})
    check("judul error Inggris", json.loads(text)["title"] == "Invoice not found")

    # SDK Node smoke test
    node_script = f"""
const {{ QrisListener }} = require('{os.path.join(os.path.dirname(__file__), "..", "sdk", "node", "qris-listener.js")}');
(async () => {{
  const q = new QrisListener('{BASE}', '{test_key}');
  const inv = await q.createInvoice({{ amount: 3000, referenceId: 'SDK-1' }});
  console.log('SDK invoice', inv.id, inv.livemode);
  const page = await q.listEvents({{ types: ['payment.paid'] }});
  console.log('SDK events', page.events.length);
}})().catch(e => {{ console.error(e); process.exit(1); }});
"""
    out = subprocess.run(["node", "-e", node_script], capture_output=True,
                         text=True, timeout=30)
    check("SDK Node bekerja", out.returncode == 0 and "SDK invoice" in out.stdout,
          out.stderr[:200])

    print(f"\nSemua {len(PASS)} pemeriksaan paritas lolos.")
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
