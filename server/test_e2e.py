"""Uji end-to-end server produksi: daftar -> QRIS -> pairing -> invoice
-> notifikasi -> lunas -> webhook. Jalankan: python3 test_e2e.py
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.cookiejar
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(__file__))
from qris import build_static_sample, verify_crc  # noqa: E402

PASS = []


def check(name, cond, extra=""):
    PASS.append(cond)
    print(f"{'OK ' if cond else 'GAGAL'} {name} {extra}")
    assert cond, name


# --- penerima webhook ---
received = []


class Receiver(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        received.append({"headers": dict(self.headers), "body": body})
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


hook_httpd = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
threading.Thread(target=hook_httpd.serve_forever, daemon=True).start()
WEBHOOK_URL = f"http://127.0.0.1:{hook_httpd.server_address[1]}/hook"

# --- server produksi ---
DB_FILE = os.path.join(os.path.dirname(__file__), "test_app.db")
if os.path.exists(DB_FILE):
    os.remove(DB_FILE)
env = dict(os.environ, DB_PATH=DB_FILE, PORT="8799", HOST="127.0.0.1")
proc = subprocess.Popen([sys.executable, "main.py"], cwd=os.path.dirname(__file__),
                        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
BASE = "http://127.0.0.1:8799"
try:
    for _ in range(50):
        try:
            urllib.request.urlopen(BASE + "/healthz", timeout=1)
            break
        except Exception:
            time.sleep(0.2)

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def req(method, path, data=None, headers=None, raw=False):
        body = data if raw else (urllib.parse.urlencode(data).encode() if data else None)
        r = urllib.request.Request(BASE + path, data=body, method=method)
        for k, v in (headers or {}).items():
            r.add_header(k, v)
        try:
            with opener.open(r) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def csrf_from(html_text):
        return re.search(r"name='csrf' value='([^']+)'", html_text).group(1)

    status, _ = req("GET", "/healthz")
    check("healthz", status == 200)

    # Endpoint penemuan publik: HP/klien membaca alamat API dari sini.
    status, wk_text = req("GET", "/.well-known/qris-listener.json")
    wk = json.loads(wk_text) if status == 200 else {}
    check("well-known discovery", status == 200
          and wk.get("api", "").endswith("127.0.0.1:8799"))
    status, wk_text = req("GET", "/.well-known/qris-listener.json", headers={
        "X-Forwarded-Host": "contoh.id", "X-Forwarded-Proto": "https"})
    wk = json.loads(wk_text) if status == 200 else {}
    check("well-known di belakang proxy", status == 200
          and wk.get("api") == "https://contoh.id")

    # --- Regresi audit landing page publik (2026-12-02) ---
    import http.client as _hc

    def raw_req(method, path, data=None, headers=None):
        conn = _hc.HTTPConnection("127.0.0.1", 8799, timeout=5)
        body = urllib.parse.urlencode(data).encode() if data else None
        hdrs = dict(headers or {})
        if body:
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        text = resp.read().decode()
        out = (resp.status,
               {k.lower(): v for k, v in resp.getheaders()}, text)
        conn.close()
        return out

    status, html_text = req("GET", "/")
    check("title landing tidak ganda",
          "<title>Deteksi Pembayaran QRIS Otomatis — Listener QRIS</title>"
          in html_text and "Listener QRIS — Deteksi" not in html_text)
    check("meta description + OpenGraph di landing",
          "name='description'" in html_text and "og:title" in html_text
          and "og:description" in html_text)
    check("landing tidak lagi mengklaim OVO", "OVO" not in html_text)
    check("hero menyebut HP Android lama", "HP Android lama" in html_text)
    _footer = html_text.split("<footer>")[1].split("</footer>")[0]
    check("footer berisi tautan dokumentasi & kontak",
          "/api/docs" in _footer and "/contact" in _footer)

    status, html_text = req("GET", "/contact")
    check("halaman kontak: meta + kanal alternatif",
          "name='description'" in html_text
          and "hubungi pengelola server" in html_text)
    status, html_text = req("GET", "/login")
    check("halaman login: meta description",
          "name='description'" in html_text)
    status, html_text = req("GET", "/register")
    check("halaman register: meta description",
          "name='description'" in html_text)

    import templates as _tpl_pub  # noqa: E402
    check("tautan Daftar sembunyi saat pendaftaran tutup",
          '"/register"' not in _tpl_pub.landing_page(allow_register=False)
          and '"/register"' in _tpl_pub.landing_page(allow_register=True))

    status, hdrs, _ = raw_req("GET", "/healthz")
    check("header Server tanpa versi Python",
          hdrs.get("server") == "QRISListener/1.0")
    status, hdrs, _ = raw_req("GET", "/dashboard")
    check("dashboard tanpa sesi tetap ke login",
          status == 303 and hdrs.get("location") == "/login")
    status, hdrs, _ = raw_req("GET", "/contact-messages")
    check("pesan kontak tanpa sesi ke login",
          status == 303 and hdrs.get("location") == "/login")
    status, _, text = raw_req("GET", "/halaman-ngawur-xyz")
    check("404 publik untuk path tak dikenal",
          status == 404 and "404" in text)
    status, _, text = raw_req("GET", "/robots.txt")
    check("robots.txt melarang dashboard",
          status == 200 and "Disallow: /dashboard" in text)

    # Email kontak tidak valid (a@b) ditolak regex yang sama dengan
    # register, dan kiriman tidak valid tidak membakar kuota rate-limit:
    # enam kali gagal lalu kiriman sah tetap berhasil.
    for _ in range(6):
        status, _ = req("POST", "/contact",
                        {"name": "Penguji", "email": "a@b",
                         "message": "halo"})
        assert status == 400, status
    check("email kontak a@b ditolak", status == 400)
    status, html_text = req("POST", "/contact",
                            {"name": "Penguji",
                             "email": "penguji@contoh.id",
                             "message": "Halo dari uji e2e"})
    check("kuota kontak tidak terbakar validasi gagal + banner flash",
          status == 200 and "Pesan terkirim" in html_text)
    status, html_text = req("GET", "/contact")
    check("banner kontak hanya sekali tampil",
          "Pesan terkirim" not in html_text)
    status, html_text = req("GET", "/contact?ok=1")
    check("banner kontak tidak bisa dipalsukan via ?ok=1",
          "Pesan terkirim" not in html_text)

    status, html_text = req("POST", "/register",
                            {"name": "Warung Produksi", "email": "a@b.id",
                             "password": "password123"})
    # Register mengarahkan ke Pengaturan: API key utama ditampilkan
    # sekali (server hanya menyimpan hash-nya).
    api_key = re.search(r"API key utama Anda[^<]*<code>(qris_[^<]+)</code>",
                        html_text).group(1)
    check("register -> key utama tampil sekali",
          status == 200 and api_key.startswith("qris_"))
    check("register -> mendarat di halaman API Key utama",
          'id="api-key"' in html_text and 'id="profil"' not in html_text)
    status, html_text = req("GET", "/dashboard")
    check("register -> dashboard", status == 200 and "Lunas hari ini" in html_text)

    status, html_text = req("GET", "/qris")
    csrf = csrf_from(html_text)
    status, _ = req("POST", "/qris",
                    {"csrf": csrf, "label": "QRIS Warung", "provider": "gopay",
                     "static_payload": build_static_sample()})
    check("tambah QRIS", status == 200)

    status, html_text = req("POST", "/qris",
                            {"csrf": csrf, "label": "Jelek", "provider": "",
                             "static_payload": "bukanpayload"})
    check("payload QRIS invalid ditolak", status == 400)

    status, html_text = req("GET", "/settings/api-key")
    check("key utama tidak tampil lagi di settings",
          api_key not in html_text and "data-key=" not in html_text)
    csrf = csrf_from(html_text)
    status, _ = req("POST", "/settings",
                    {"csrf": csrf, "name": "Warung Produksi",
                     "webhook_url": WEBHOOK_URL, "webhook_secret": "s3cret"})
    check("simpan webhook", status == 200)

    status, html_text = req("GET", "/devices")
    csrf = csrf_from(html_text)
    status, html_text = req("POST", "/devices/pair-code", {"csrf": csrf})
    pair_code = re.search(r"id='pair-code'>([A-Z0-9]{8})<", html_text).group(1)
    check("kode pairing dibuat", bool(pair_code))

    # pairing device (ala aplikasi Android)
    def api(method, path, body, device=None):
        raw = json.dumps(body).encode() if body is not None else b""
        r = urllib.request.Request(BASE + path, data=raw or None, method=method)
        r.add_header("Content-Type", "application/json")
        if device:
            ts = str(int(time.time()))
            sig = hmac.new(device["secret"], f"{ts}\n{method}\n{path}\n{raw.decode()}".encode(),
                           hashlib.sha256).hexdigest()
            r.add_header("X-KQ-Device", device["id"])
            r.add_header("X-KQ-Timestamp", ts)
            r.add_header("X-KQ-Signature", sig)
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    status, paired = api("POST", "/v1/listener/pair",
                         {"code": pair_code, "name": "HP Kasir",
                          "appVersion": "0.1.0", "deviceHash": "abc"})
    check("pairing device", status == 200)
    device = {"id": paired["deviceId"],
              "secret": base64.urlsafe_b64decode(paired["deviceSecret"] + "==")}

    # invoice via API key merchant
    r = urllib.request.Request(BASE + "/api/v1/invoices",
                               data=json.dumps({"amount": 60000,
                                                "description": "Paket hemat"}).encode(),
                               method="POST")
    r.add_header("X-API-Key", api_key)
    r.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(r) as resp:
        invoice = json.loads(resp.read().decode())["payment"]
    check("invoice via API key", invoice["payable"] == 60000 + invoice["uniqueCode"])
    check("qrString valid", verify_crc(invoice["qrString"]))

    payable_idr = f"{invoice['payable']:,}".replace(",", ".")
    post_time = int(time.time() * 1000)
    event = {"id": str(uuid.uuid4()), "pkg": "com.gojek.gopaymerchant",
             "title": "GoPay Merchant",
             "text": f"Pembayaran QRIS Rp{payable_idr} diterima",
             "bigText": "", "subText": "", "lines": "", "groupSummary": False,
             "postedAt": post_time, "queuedAt": post_time}
    status, result = api("POST", "/v1/listener/events", {"events": [event]}, device)
    check("event -> paid", result["results"][0]["outcome"] == "paid", str(result))

    for _ in range(25):
        if received:
            break
        time.sleep(0.2)
    paid_hooks = [r for r in received
                  if json.loads(r["body"].decode())["type"] == "payment.paid"]
    check("webhook terkirim", len(paid_hooks) == 1)
    if paid_hooks:
        payload = json.loads(paid_hooks[0]["body"].decode())
        check("webhook payment.paid", payload["type"] == "payment.paid"
              and payload["data"]["invoice"]["id"] == invoice["id"])
        headers = {k.lower(): v for k, v in paid_hooks[0]["headers"].items()}
        check("header Standard Webhooks",
              headers.get("webhook-id") == payload["id"]
              and headers.get("webhook-signature", "").startswith("v1,"))

    status, html_text = req("GET", f"/invoices/{invoice['id']}")
    check("halaman detail + QR", status == 200 and "qrcode.js" in html_text
          and "Lunas" in html_text)

    # --- Regresi audit landing: pesan kontak terbaca di dashboard ---
    status, html_text = req("GET", "/contact-messages")
    check("halaman pesan kontak menampilkan pesan masuk",
          status == 200 and "Halo dari uji e2e" in html_text
          and "penguji@contoh.id" in html_text)
    status, html_text = req("GET", "/dashboard")
    check("menu Pesan Kontak ada di navigasi", "Pesan Kontak" in html_text)

    # Halaman bayar: status final tanpa "Berlaku s.d.", pending dengan
    # <noscript> berisi qrString yang bisa disalin.
    status, html_text = req("GET", f"/pay/{invoice['id']}")
    check("halaman bayar lunas tanpa 'Berlaku s.d.'",
          status == 200 and "Berlaku s.d." not in html_text)
    r = urllib.request.Request(BASE + "/api/v1/invoices",
                               data=json.dumps({"amount": 25000,
                                                "description": "Uji noscript"}).encode(),
                               method="POST")
    r.add_header("X-API-Key", api_key)
    r.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(r) as resp:
        invoice2 = json.loads(resp.read().decode())["payment"]
    status, html_text = req("GET", f"/pay/{invoice2['id']}")
    _ns = re.search(r"<noscript>(.*?)</noscript>", html_text, re.S)
    check("halaman bayar pending: noscript berisi qrString",
          status == 200 and _ns and invoice2["qrString"] in _ns.group(1))
    check("halaman bayar pending tetap menampilkan 'Berlaku s.d.'",
          "Berlaku s.d." in html_text)

    # Form link bayar: isian kembali saat error validasi.
    status, html_text = req("GET", "/links")
    csrf = csrf_from(html_text)
    status, _ = req("POST", "/links",
                    {"csrf": csrf, "title": "Uji E2E", "slug": "uji-e2e",
                     "fixed_amount": "", "description": ""})
    check("buat link bayar", status == 200)
    status, html_text = req("POST", "/l/uji-e2e",
                            {"amount": "50", "note": "catatanpenting"})
    check("isian link bayar kembali saat error",
          status == 400 and "catatanpenting" in html_text
          and "value='50'" in html_text)

    # Register: pesan tidak mengonfirmasi keberadaan akun.
    status, html_text = req("POST", "/register",
                            {"name": "Lain", "email": "a@b.id",
                             "password": "password123"})
    check("pesan register tidak mengonfirmasi keberadaan akun",
          status == 400 and "Email sudah terdaftar" not in html_text
          and "sudah punya akun" in html_text)

    status, _ = req("POST", "/invoices", {"amount": "1000"})
    check("POST tanpa CSRF ditolak", status == 403)

    status, _ = req("POST", "/login", {"email": "a@b.id", "password": "salah"})
    check("login salah ditolak", status in (401, 429))

    status, data = api("POST", "/v1/listener/check",
                       {"amount": invoice["payable"]}, device)
    check("check menemukan pembayaran", data["found"] and data["payment"]["status"] == "paid")

    # Regresi: dict rate-limit/flash tidak boleh menumpuk kunci selamanya.
    os.environ["DB_PATH"] = DB_FILE
    import http_app as _app  # noqa: E402
    _lama = time.time() - 3600
    _app._login_attempts["lama@x.id"] = [_lama]
    _app._rate_hits["link:10.9.9.9"] = [_lama]
    _app._poll_counts["m-lama:poll"] = 0
    _app._settings_flash["token-lama"] = {"ok": "x", "ts": _lama}
    _app._login_attempts["aktif@x.id"] = [time.time()]
    _app._last_sweep = 0.0
    _app._rate_limited("pemicu@x.id")
    check("dict rate-limit dibersihkan berkala",
          "lama@x.id" not in _app._login_attempts
          and "link:10.9.9.9" not in _app._rate_hits
          and "m-lama:poll" not in _app._poll_counts
          and "token-lama" not in _app._settings_flash
          and "aktif@x.id" in _app._login_attempts)

    # Regresi: batas "hari ini" harus tengah malam WIB (zona tampilan UI),
    # bukan UTC — pembayaran 06.00 WIB harus terhitung hari yang sama.
    import db as _db  # noqa: E402
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    _wib = _tz(_td(hours=7))
    _ms = lambda d: int(d.timestamp() * 1000)  # noqa: E731
    _now = _ms(_dt(2026, 12, 2, 13, 20, tzinfo=_wib))
    _pagi_ini = _ms(_dt(2026, 12, 2, 6, 0, tzinfo=_wib))
    _kemarin = _ms(_dt(2026, 12, 1, 23, 59, tzinfo=_wib))
    _awal = _db.day_start_wib_ms(_now)
    check("batas hari statistik memakai WIB",
          _pagi_ini >= _awal and _kemarin < _awal)

    # Regresi: outcome paid_late (pembayaran masuk setelah kedaluwarsa
    # tetapi masih dalam masa tenggang) harus berlabel Indonesia dan
    # ber-badge hijau seperti "paid" — sebelumnya tampil mentah
    # "paid_late" tanpa warna di halaman Notifikasi dan Dashboard.
    import templates as _tpl  # noqa: E402
    check("label paid_late berbahasa Indonesia",
          _tpl.outcome_label("paid_late") == "Lunas (telat)"
          and "badge paid" in _tpl.outcome_badge("paid_late"))

    # Regresi: HP yang mati tanpa kontak baru harus tetap tercatat
    # offline oleh sapuan berkala worker — sebelumnya refresh status
    # hanya dipicu kontak HP/dashboard, jadi HP tunggal yang mati
    # tidak pernah memicu event/notifikasi "HP offline".
    import services as _svc  # noqa: E402
    _c = _db.conn()
    _dev = _c.execute("SELECT id FROM devices LIMIT 1").fetchone()
    _c.execute("UPDATE devices SET last_seen_at=?, online_state=1 "
               "WHERE id=?", (_db.now_ms() - 3600 * 1000, _dev["id"]))
    _c.commit()
    _svc.refresh_all_device_states()
    _state = _c.execute("SELECT online_state FROM devices WHERE id=?",
                        (_dev["id"],)).fetchone()["online_state"]
    _offline = _c.execute(
        "SELECT COUNT(*) AS n FROM api_events WHERE type='device.offline'"
    ).fetchone()["n"]
    check("HP mati tercatat offline oleh sapuan berkala",
          _state == 0 and _offline >= 1)

    # Regresi blocker pra-produksi 1: pembuatan invoice bersamaan tidak
    # boleh menghasilkan payable duplikat — kode unik yang tabrakan
    # bisa melunasi tagihan yang salah (saldo masuk ke user lain).
    _mid = _c.execute("SELECT id FROM merchants LIMIT 1").fetchone()["id"]
    _hasil, _gagal = [], []

    def _buat_bersamaan():
        try:
            _hasil.append(_svc.create_invoice(_mid, 50000)["payable"])
        except Exception as _e:  # noqa: BLE001
            _gagal.append(repr(_e))

    _threads = [threading.Thread(target=_buat_bersamaan) for _ in range(30)]
    for _t in _threads:
        _t.start()
    for _t in _threads:
        _t.join()
    check("30 invoice bersamaan: payable semua unik, tanpa error",
          not _gagal and len(_hasil) == 30 and len(set(_hasil)) == 30,
          str(_gagal[:2]))
    _idx = _c.execute(
        "SELECT name FROM sqlite_master WHERE type='index' "
        "AND name='idx_invoices_pending_payable_unique'").fetchone()
    check("indeks unik payable pending ada", _idx is not None)

    # Regresi: payable invoice expired yang masih dalam masa tenggang
    # tidak boleh dipakai ulang invoice baru — pembayaran telat untuk
    # invoice lama akan melunasi invoice baru (salah tagihan).
    _inv_grace = _svc.create_invoice(_mid, 60000)
    _c.execute("UPDATE invoices SET status='expired', expires_at=? WHERE id=?",
               (_db.now_ms() - 5 * 60 * 1000, _inv_grace["id"]))
    _c.commit()
    _inv_baru = _svc.create_invoice(_mid, 60000)
    check("payable expired dalam tenggang tidak dipakai ulang",
          _inv_baru["payable"] != _inv_grace["payable"],
          f'{_inv_grace["payable"]} vs {_inv_baru["payable"]}')
    _outcome, _matched = _svc._match_invoice(
        _mid, _inv_grace["payable"], "evt-regresi-grace")
    check("pembayaran telat tetap melunasi invoice lama",
          _outcome == "paid_late" and _matched == _inv_grace["id"])

    # Regresi blocker pra-produksi 2: pembayaran telat tidak jalan
    # buntu — invoice expired bisa dilunaskan manual (cocokkan event
    # unmatched maupun tandai lunas), outcome event 'paid_late'.
    _inv = _svc.create_invoice(_mid, 75000)
    _c.execute("UPDATE invoices SET status='expired', expires_at=? WHERE id=?",
               (_db.now_ms() - 2 * 3600 * 1000, _inv["id"]))
    _c.commit()
    status, html_text = req("GET", f"/invoices/{_inv['id']}")
    check("tombol tandai lunas tampil untuk tagihan kedaluwarsa",
          status == 200 and "Tandai lunas manual" in html_text
          and "sudah kedaluwarsa" in html_text)
    _ev_id = str(uuid.uuid4())
    _c.execute(
        "INSERT INTO events (id, merchant_id, pkg, title, text, "
        "received_at, amount, outcome) VALUES (?,?,?,?,?,?,?,?)",
        (_ev_id, _mid, "com.gojek.gopaymerchant", "GoPay Merchant",
         "Pembayaran QRIS diterima", _db.now_ms(), _inv["payable"],
         "unmatched"))
    _c.commit()
    status, html_text = req("GET", "/events?filter=unmatched")
    check("dropdown cocokkan manual memuat tagihan kedaluwarsa",
          status == 200 and _inv["id"] in html_text
          and "(kedaluwarsa)" in html_text)
    _n_hooks = len(received)
    check("cocokkan manual ke invoice expired berhasil",
          _svc.match_unmatched_event(_mid, _ev_id, _inv["id"]))
    _row = _c.execute("SELECT status FROM invoices WHERE id=?",
                      (_inv["id"],)).fetchone()
    _ev = _c.execute("SELECT outcome FROM events WHERE id=?",
                     (_ev_id,)).fetchone()
    check("invoice expired -> paid, outcome paid_late",
          _row["status"] == "paid" and _ev["outcome"] == "paid_late")

    def _hook_paid(inv_id):
        return any(
            json.loads(r["body"].decode())["type"] == "payment.paid"
            and json.loads(r["body"].decode())["data"]["invoice"]["id"] == inv_id
            for r in received[_n_hooks:])

    for _ in range(25):
        if _hook_paid(_inv["id"]):
            break
        time.sleep(0.2)
    check("webhook payment.paid terpicu untuk pelunasan telat manual",
          _hook_paid(_inv["id"]))

    _inv2 = _svc.create_invoice(_mid, 80000)
    _c.execute("UPDATE invoices SET status='expired', expires_at=? WHERE id=?",
               (_db.now_ms() - 3600 * 1000, _inv2["id"]))
    _c.commit()
    check("mark-paid manual invoice expired berhasil",
          _svc.mark_invoice_paid(_mid, _inv2["id"], None))
    check("lunas ganda tetap ditolak",
          not _svc.mark_invoice_paid(_mid, _inv2["id"], None))
    _inv3 = _svc.create_invoice(_mid, 81000)
    _svc.cancel_invoice(_mid, _inv3["id"])
    check("invoice cancelled tetap ditolak mark-paid",
          not _svc.mark_invoice_paid(_mid, _inv3["id"], None))
    _ev3 = str(uuid.uuid4())
    _c.execute(
        "INSERT INTO events (id, merchant_id, pkg, title, text, "
        "received_at, amount, outcome) VALUES (?,?,?,?,?,?,?,?)",
        (_ev3, _mid, "com.gojek.gopaymerchant", "GoPay Merchant",
         "Pembayaran QRIS diterima", _db.now_ms(), _inv3["payable"],
         "unmatched"))
    _c.commit()
    check("invoice cancelled tetap ditolak cocokkan manual",
          not _svc.match_unmatched_event(_mid, _ev3, _inv3["id"]))

    # Regresi migrasi API key ter-hash: DB gaya lama dengan key
    # plaintext harus tetap bisa dipakai setelah server start, dan
    # plaintext-nya hilang dari DB (diganti hash + placeholder).
    old_db = os.path.join(os.path.dirname(__file__), "test_old.db")
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(old_db + suffix):
            os.remove(old_db + suffix)
    _oc = sqlite3.connect(old_db)
    _oc.executescript("""
    CREATE TABLE merchants (id TEXT PRIMARY KEY, name TEXT NOT NULL,
      email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL,
      api_key TEXT UNIQUE NOT NULL, webhook_url TEXT, webhook_secret TEXT,
      created_at INTEGER NOT NULL);
    CREATE TABLE api_keys (id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL,
      name TEXT DEFAULT '', key TEXT UNIQUE NOT NULL,
      scopes TEXT NOT NULL DEFAULT 'invoices:read,invoices:write,events:read',
      mode TEXT NOT NULL DEFAULT 'live', qris_ids TEXT DEFAULT '',
      created_at INTEGER NOT NULL, revoked INTEGER DEFAULT 0);
    """)
    _oc.execute("INSERT INTO merchants VALUES ('m-old','Toko Lama',"
                "'lama@test.id','x','qris_oldmainkeyplaintext123456',"
                "NULL,'s',1)")
    _oc.execute("INSERT INTO api_keys VALUES ('k-old','m-old','lama',"
                "'qris_oldadditionalkey123456','invoices:read','live','',1,0)")
    _oc.commit()
    _oc.close()
    old_env = dict(os.environ, DB_PATH=old_db, PORT="8797", HOST="127.0.0.1")
    old_proc = subprocess.Popen(
        [sys.executable, "main.py"], cwd=os.path.dirname(__file__),
        env=old_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen("http://127.0.0.1:8797/healthz",
                                       timeout=1)
                break
            except Exception:
                time.sleep(0.2)

        def _old_api(key):
            r = urllib.request.Request("http://127.0.0.1:8797/api/v2/invoices")
            r.add_header("X-API-Key", key)
            try:
                with urllib.request.urlopen(r) as resp:
                    return resp.status
            except urllib.error.HTTPError as e:
                return e.code

        check("migrasi: key utama lama tetap 200",
              _old_api("qris_oldmainkeyplaintext123456") == 200)
        check("migrasi: key tambahan lama tetap 200",
              _old_api("qris_oldadditionalkey123456") == 200)
        _oc = sqlite3.connect(old_db)
        _oc.row_factory = sqlite3.Row
        _m = _oc.execute("SELECT api_key, api_key_hash FROM merchants "
                         "WHERE id='m-old'").fetchone()
        _k = _oc.execute("SELECT key, key_hash FROM api_keys "
                         "WHERE id='k-old'").fetchone()
        _idx_old = _oc.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND name='idx_invoices_pending_payable_unique'").fetchone()
        _oc.close()
        check("migrasi: plaintext hilang, hash terisi",
              _m["api_key"] == "hashed:m-old"
              and _m["api_key_hash"] == hashlib.sha256(
                  b"qris_oldmainkeyplaintext123456").hexdigest()
              and _k["key"] == "hashed:k-old"
              and _k["key_hash"] == hashlib.sha256(
                  b"qris_oldadditionalkey123456").hexdigest())
        check("migrasi: indeks unik payable pending dibuat di DB lama",
              _idx_old is not None)
    finally:
        old_proc.terminate()
        try:
            old_proc.wait(timeout=5)
        except Exception:
            old_proc.kill()
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(old_db + suffix):
                os.remove(old_db + suffix)

    # Regresi banner Quickstart (2026-12-02): banner hijau tidak boleh
    # mengklaim "terdeteksi otomatis" saat tidak ada HP aktif — harus
    # berganti varian peringatan dengan tautan ke Perangkat; banner
    # juga harus bisa ditutup (localStorage/sessionStorage).
    _sess = {"merchant_name": "Uji", "csrf": "x"}
    _stats_dasar = {"paid_today": 0, "paid_count": 0, "pending": 0,
                    "devices": 1, "devices_online": 1,
                    "has_qris": True, "has_device": True,
                    "has_invoice": True}

    def _banner(html_text):
        return html_text.split('id="qs-banner"')[1].split("</div>")[0]

    _html = _tpl.dashboard_page(_sess, dict(_stats_dasar), [], [])
    _b = _banner(_html)
    check("banner hijau bila Quickstart selesai & HP aktif",
          'data-variant="done"' in _html and "Quickstart selesai" in _b
          and "terdeteksi otomatis" in _b and "qs-done-bar warn" not in _html)
    check("banner hijau: tombol tutup + localStorage di markup",
          "qs-close" in _b and "aria-label='Tutup pemberitahuan ini'" in _b
          and "qris-qs-banner" in _html and "localStorage" in _html)
    check("tautan Sambungkan sistem sebaris di dalam banner",
          "Sambungkan sistem Anda (opsional)" in _b)

    _html = _tpl.dashboard_page(
        _sess, dict(_stats_dasar, devices_online=0), [], [])
    _b = _banner(_html)
    check("banner peringatan bila HP tidak aktif",
          'data-variant="warn"' in _html and "qs-done-bar warn" in _html
          and "tidak aktif" in _b and 'href="/devices"' in _b)
    check("banner peringatan tidak mengklaim terdeteksi otomatis",
          "Pembayaran terdeteksi otomatis" not in _b
          and "Quickstart selesai —" not in _b)
    check("banner peringatan: tutup per sesi (sessionStorage)",
          "qris-qs-warn" in _html and "sessionStorage" in _html
          and "qs-close" in _b)

    _html = _tpl.dashboard_page(
        _sess, dict(_stats_dasar, has_invoice=False), [], [])
    check("banner tidak muncul sebelum Quickstart selesai",
          'id="qs-banner"' not in _html and "dari 3" in _html)

    # Jalur HTTP nyata: merchant uji sudah punya QRIS+HP+tagihan; buat
    # HP terakhir berkontak 1 jam lalu agar dashboard menampilkan
    # varian peringatan; setelah HP berkontak lagi, banner hijau lagi.
    _c2 = _db.conn()
    _c2.execute("UPDATE devices SET last_seen_at=?",
                (_db.now_ms() - 3600 * 1000,))
    _c2.commit()
    status, html_text = req("GET", "/dashboard")
    check("dashboard HTTP: peringatan saat HP tidak aktif",
          status == 200 and 'data-variant="warn"' in html_text)
    _c2.execute("UPDATE devices SET last_seen_at=?", (_db.now_ms(),))
    _c2.commit()
    status, html_text = req("GET", "/dashboard")
    check("dashboard HTTP: hijau lagi setelah HP berkontak",
          status == 200 and 'data-variant="done"' in html_text)

    print(f"\nSemua {len(PASS)} pemeriksaan lolos.")
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
    hook_httpd.shutdown()
