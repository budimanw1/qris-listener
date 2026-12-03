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
env = dict(os.environ, DB_PATH=DB_FILE, PORT="8799", HOST="127.0.0.1", ALLOW_REGISTRATION="1", ALLOW_LOCAL_WEBHOOKS="1", BACKUP_INTERVAL_HOURS="0")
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

    # HEAD (pemeriksa kesehatan eksternal): header sama dengan GET,
    # body kosong. Dulu membalas 501 karena Handler hanya GET/POST.
    _hr = urllib.request.Request(BASE + "/healthz", method="HEAD")
    with opener.open(_hr) as _resp:
        check("HEAD healthz: 200, body kosong, Content-Length GET",
              _resp.status == 200 and _resp.read() == b""
              and _resp.headers.get("Content-Length") == "12")
    status, _body = req("HEAD", "/login")
    check("HEAD halaman HTML: 200, body kosong",
          status == 200 and _body == "")

    # HSTS: hanya bila proxy menyatakan skema publik HTTPS; akses HTTP
    # lokal tidak boleh menerima header ini (akan mengunci browser ke
    # HTTPS yang tidak ada pada self-hosted HTTP).
    _hr2 = urllib.request.Request(BASE + "/login")
    _hr2.add_header("X-Forwarded-Proto", "https")
    with opener.open(_hr2) as _resp:
        check("HSTS hadir saat publik HTTPS",
              _resp.headers.get("Strict-Transport-Security")
              == "max-age=31536000")
    with opener.open(BASE + "/login") as _resp:
        check("HSTS absen saat HTTP lokal",
              _resp.headers.get("Strict-Transport-Security") is None)

    # CSP: header pertahanan berlapis di semua respons _send; direktif
    # kunci harus ada agar suntikan HTML tidak bisa memuat skrip luar,
    # menanam <base>, mengirim form keluar, atau membingkai halaman.
    with opener.open(BASE + "/login") as _resp:
        _csp = _resp.headers.get("Content-Security-Policy") or ""
        check("CSP hadir dengan direktif kunci",
              "default-src 'self'" in _csp
              and "object-src 'none'" in _csp
              and "base-uri 'self'" in _csp
              and "form-action 'self'" in _csp
              and "frame-ancestors 'none'" in _csp)
    with opener.open(BASE + "/api/docs") as _resp:
        check("CSP hadir di Swagger UI",
              "script-src 'self'" in
              (_resp.headers.get("Content-Security-Policy") or ""))

    # Permissions-Policy: fitur sensitif yang tidak pernah dipakai
    # dashboard web dimatikan; clipboard-write tetap untuk origin
    # sendiri (tombol salin API key/tautan).
    with opener.open(BASE + "/login") as _resp:
        _pp = _resp.headers.get("Permissions-Policy") or ""
        check("Permissions-Policy menonaktifkan fitur sensitif",
              "camera=()" in _pp and "microphone=()" in _pp
              and "geolocation=()" in _pp and "payment=()" in _pp)
        check("Permissions-Policy tetap izinkan clipboard-write self",
              "clipboard-write=(self)" in _pp)

    # COOP/CORP: konteks jelajah dipisah dari jendela lintas-origin
    # dan sumber daya tidak boleh ditanam origin lain. COEP sengaja
    # absen agar logo merek https eksternal tetap tampil.
    with opener.open(BASE + "/login") as _resp:
        check("COOP same-origin di halaman",
              (_resp.headers.get("Cross-Origin-Opener-Policy") or "")
              == "same-origin")
        check("CORP same-origin di halaman",
              (_resp.headers.get("Cross-Origin-Resource-Policy") or "")
              == "same-origin")
        check("COEP absen (logo merek eksternal tidak terblokir)",
              _resp.headers.get("Cross-Origin-Embedder-Policy") is None)
    with opener.open(BASE + "/static/qrcode.js") as _resp:
        check("CORP same-origin di berkas statis",
              (_resp.headers.get("Cross-Origin-Resource-Policy") or "")
              == "same-origin")

    # Metode tak didukung: OPTIONS -> 204 + Allow, PUT/PATCH/DELETE
    # -> 405 JSON + Allow (dulu 501 HTML bawaan tanpa header keamanan).
    _or = urllib.request.Request(BASE + "/healthz", method="OPTIONS")
    with opener.open(_or) as _resp:
        check("OPTIONS: 204 + Allow",
              _resp.status == 204
              and "POST" in (_resp.headers.get("Allow") or ""))
    for _m in ("PUT", "PATCH", "DELETE", "TRACE"):
        _mr = urllib.request.Request(BASE + "/api/v2/invoices", method=_m)
        try:
            opener.open(_mr)
            _st, _allow, _code = 200, "", ""
        except urllib.error.HTTPError as _e:
            _st = _e.code
            _allow = _e.headers.get("Allow") or ""
            _code = json.loads(_e.read().decode() or "{}").get("code", "")
        check(f"{_m}: 405 JSON method_not_allowed + Allow",
              _st == 405 and _code == "method_not_allowed"
              and "GET" in _allow)
    # CONNECT tidak bisa lewat urllib (diperlakukan khusus untuk proxy);
    # kirim mentah lewat http.client agar request line-nya persis.
    import http.client as _hc
    _conn = _hc.HTTPConnection("127.0.0.1", 8799, timeout=5)
    _conn.request("CONNECT", "/healthz")
    _cresp = _conn.getresponse()
    _cbody = json.loads(_cresp.read().decode() or "{}")
    check("CONNECT: 405 JSON method_not_allowed + Allow",
          _cresp.status == 405
          and _cbody.get("code") == "method_not_allowed"
          and "GET" in (_cresp.getheader("Allow") or ""))
    _conn.close()

    # Error protokol lewat send_error: metode tak dikenal (501) dan
    # URI terlalu panjang (414) dulu membalas halaman HTML Inggris
    # bawaan tanpa header keamanan dan memantulkan nama metode ke
    # status line/body. Kini JSON + header keamanan, tanpa pantulan.
    _conn = _hc.HTTPConnection("127.0.0.1", 8799, timeout=5)
    _conn.request("FOO", "/healthz")
    _fresp = _conn.getresponse()
    _fraw = _fresp.read().decode()
    _fbody = json.loads(_fraw or "{}")
    check("metode tak dikenal: 501 JSON + Allow + header keamanan",
          _fresp.status == 501
          and _fbody.get("code") == "method_not_allowed"
          and "GET" in (_fresp.getheader("Allow") or "")
          and _fresp.getheader("X-Content-Type-Options") == "nosniff"
          and "default-src 'self'" in
          (_fresp.getheader("Content-Security-Policy") or ""))
    check("metode tak dikenal: input klien tidak dipantulkan",
          "FOO" not in _fraw and "FOO" not in (_fresp.reason or ""))
    _conn.close()
    import socket as _sock
    _s = _sock.create_connection(("127.0.0.1", 8799), timeout=5)
    _s.sendall(b"GET /" + b"a" * 70000 +
               b" HTTP/1.1\r\nHost: 127.0.0.1\r\n"
               b"Connection: close\r\n\r\n")
    _lraw = b""
    while True:
        _chunk = _s.recv(4096)
        if not _chunk:
            break
        _lraw += _chunk
    _s.close()
    check("URI terlalu panjang: 414 JSON + header keamanan",
          _lraw.startswith(b"HTTP/1.1 414")
          and b'"uri_too_long"' in _lraw
          and b"X-Content-Type-Options: nosniff" in _lraw)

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

    # Label/provider/NMID QRIS dibatasi panjangnya di server (audit
    # 2026-12-02): teks raksasa tidak boleh tersimpan apa adanya.
    status, html_text = req("POST", "/qris",
                            {"csrf": csrf, "label": "L" * 101,
                             "provider": "gopay",
                             "static_payload": build_static_sample()})
    check("label QRIS >100 ditolak", status == 400
          and "maksimal 100 karakter" in html_text)
    status, html_text = req("POST", "/qris",
                            {"csrf": csrf, "label": "QRIS Uji",
                             "provider": "P" * 51,
                             "static_payload": build_static_sample()})
    check("provider QRIS >50 ditolak", status == 400
          and "maksimal 50 karakter" in html_text)
    status, html_text = req("POST", "/qris",
                            {"csrf": csrf, "label": "QRIS Uji",
                             "provider": "gopay", "nmid": "N" * 33,
                             "static_payload": build_static_sample()})
    check("NMID QRIS >32 ditolak", status == 400
          and "maksimal 32 karakter" in html_text)

    # Payload QRIS dibatasi 2048 karakter (audit 2026-12-02): payload
    # rakitan ber-CRC sah dengan banyak tag tidak boleh tersimpan raksasa.
    from qris import build_tlv as _btlv, crc16_ccitt as _crc, parse_tlv as _ptlv
    _items = [(t, v) for t, v in _ptlv(build_static_sample()) if t != "63"]
    _items += [("99", "X" * 90)] * 30
    _body = _btlv(_items) + "6304"
    _big = _body + f"{_crc(_body.encode('ascii')):04X}"
    status, html_text = req("POST", "/qris",
                            {"csrf": csrf, "label": "QRIS Raksasa",
                             "provider": "gopay", "static_payload": _big})
    check("payload QRIS >2048 ditolak", status == 400
          and "maksimal 2048 karakter" in html_text)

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

    # Metadata pairing dipotong ke batas wajar (audit 2026-12-02):
    # pairing tetap berhasil, tetapi nama/versi raksasa tidak tersimpan
    # apa adanya.
    status, html_text = req("GET", "/devices")
    csrf = csrf_from(html_text)
    status, html_text = req("POST", "/devices/pair-code", {"csrf": csrf})
    pair_code2 = re.search(r"id='pair-code'>([A-Z0-9]{8})<", html_text).group(1)
    status, paired2 = api("POST", "/v1/listener/pair",
                          {"code": pair_code2, "name": "N" * 500,
                           "appVersion": "V" * 500, "deviceHash": "H" * 500})
    check("pairing metadata raksasa tetap berhasil", status == 200)
    status, html_text = req("GET", "/devices")
    check("nama perangkat dipotong 100",
          "N" * 100 in html_text and "N" * 101 not in html_text)
    check("versi aplikasi dipotong 32",
          "V" * 32 in html_text and "V" * 33 not in html_text)

    # Rate limit pairing per IP klien di belakang proxy loopback
    # (audit 2026-12-03): peer TCP dari ngrok selalu 127.0.0.1, jadi
    # kunci batas memakai X-Forwarded-For entri pertama yang sah.
    # Bucket IP A yang habis tidak boleh memblokir IP B.
    def _pair_xff(xff):
        _r = urllib.request.Request(
            BASE + "/v1/listener/pair",
            data=json.dumps({"code": "SALAH123", "name": "HP"}).encode(),
            method="POST")
        _r.add_header("Content-Type", "application/json")
        _r.add_header("X-Forwarded-For", xff)
        try:
            with urllib.request.urlopen(_r) as _resp:
                return _resp.status
        except urllib.error.HTTPError as _e:
            return _e.code

    _statuses_a = [_pair_xff("203.0.113.10") for _ in range(21)]
    check("rate limit pair per IP: bucket A habis 429",
          _statuses_a[-1] == 429)
    check("rate limit pair per IP: IP B tidak ikut terblokir",
          _pair_xff("203.0.113.11") == 400)
    check("XFF multi-entri memakai entri pertama",
          _pair_xff("203.0.113.10, 10.0.0.1") == 429)
    check("XFF tidak sah fallback ke peer (tidak 429)",
          _pair_xff("bukan-ip") == 400)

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

    # Tunggu hook payment.paid spesifik (bukan hook apa pun — hook
    # device.online bisa datang lebih dulu dan membuat pemeriksaan
    # ini flaky), lalu beri jeda singkat agar hook ganda (bila ada)
    # sempat tiba sebelum dihitung.
    def _paid_hooks():
        return [r for r in received
                if json.loads(r["body"].decode())["type"] == "payment.paid"]
    for _ in range(50):
        if _paid_hooks():
            break
        time.sleep(0.2)
    time.sleep(0.5)
    paid_hooks = _paid_hooks()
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

    # Regresi: pesan kontak adalah data operator — merchant kedua
    # tidak boleh membaca kotak masuk operator, dan menunya tersembunyi.
    # Tulis langsung ke DB_FILE server uji (koneksi db proses uji
    # menunjuk berkas lain).
    _ck = sqlite3.connect(DB_FILE)
    _now_k = int(time.time() * 1000)
    _mid_k = uuid.uuid4().hex
    _ck.execute(
        "INSERT INTO merchants (id,name,email,password_hash,api_key,"
        "created_at) VALUES (?,?,?,?,?,?)",
        (_mid_k, "Toko Kontak", "kontak2@test.id", "x",
         "key" + _mid_k[:12], _now_k))
    _tok_k = "tok-uji-kontak-" + _mid_k[:8]
    _ck.execute(
        "INSERT INTO sessions (token,merchant_id,csrf,created_at,"
        "expires_at) VALUES (?,?,?,?,?)",
        (_tok_k, _mid_k, "csrfk", _now_k, _now_k + 3600 * 1000))
    _ck.commit()
    _ck.close()
    _st_k, _, _html_k = raw_req("GET", "/contact-messages",
                                headers={"Cookie": f"session={_tok_k}"})
    check("pesan kontak: merchant bukan operator ditolak 403",
          _st_k == 403 and "Halo dari uji e2e" not in _html_k)
    _st_k, _, _html_k = raw_req("GET", "/dashboard",
                                headers={"Cookie": f"session={_tok_k}"})
    check("menu Pesan Kontak tersembunyi untuk bukan operator",
          _st_k == 200 and "Pesan Kontak" not in _html_k)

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
                            {"amount": "0", "note": "catatanpenting"})
    check("isian link bayar kembali saat error",
          status == 400 and "catatanpenting" in html_text
          and "value='0'" in html_text)

    # Batas 255 keterangan ditegakkan di semua jalur, bukan hanya API v2:
    # dashboard, API v1, dan judul link dulu menerima teks jauh lebih
    # panjang (sampai batas body 64 KB) yang tersimpan apa adanya.
    status, html_text = req("POST", "/links",
                            {"csrf": csrf, "title": "j" * 300,
                             "slug": "judul-panjang", "fixed_amount": "",
                             "description": ""})
    check("judul link >255 ditolak dengan pesan jelas",
          status == 400 and "maksimal 255" in html_text)
    # Deskripsi & slug link dulu tanpa batas: teks sampai batas body
    # 64 KB tersimpan apa adanya dan tampil di halaman bayar publik.
    status, html_text = req("POST", "/links",
                            {"csrf": csrf, "title": "Deskripsi Panjang",
                             "slug": "deskripsi-panjang",
                             "fixed_amount": "", "description": "d" * 600})
    check("deskripsi link >500 ditolak dengan pesan jelas",
          status == 400 and "maksimal 500" in html_text)
    status, html_text = req("POST", "/links",
                            {"csrf": csrf, "title": "Slug Panjang",
                             "slug": "a" * 200, "fixed_amount": "",
                             "description": ""})
    check("slug link >64 ditolak dengan pesan jelas",
          status == 400 and "maksimal 64" in html_text)
    status, html_text = req("GET", "/invoices/new")
    csrf = csrf_from(html_text)
    status, html_text = req("POST", "/invoices",
                            {"csrf": csrf, "amount": "1000",
                             "description": "x" * 300})
    check("dashboard: keterangan >255 ditolak dengan pesan jelas",
          status == 400 and "maksimal 255" in html_text)
    r = urllib.request.Request(BASE + "/api/v1/invoices",
                               data=json.dumps({"amount": 1000,
                                                "description": "x" * 300}).encode(),
                               method="POST")
    r.add_header("X-API-Key", api_key)
    r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r) as resp:
            _st = resp.status
    except urllib.error.HTTPError as e:
        _st = e.code
    check("API v1: keterangan >255 ditolak 400", _st == 400)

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

    # Regresi: int raksasa dari klien tidak boleh menjadi 500
    # (OverflowError saat binding SQLite). postedAt di luar rentang
    # wajar disimpan NULL dan event tetap diproses — tanpa ini satu
    # event rusak menggagalkan seluruh batch dan HP mengulang batch
    # yang sama selamanya.
    status, result = api("POST", "/v1/listener/events", {"events": [
        {"id": "evt-posted-raksasa", "pkg": "id.dana", "title": "DANA",
         "text": "Anda menerima Rp77.777", "postedAt": 10 ** 30}]}, device)
    check("postedAt raksasa tidak 500", status == 200
          and result["results"][0]["outcome"] == "unmatched", str(result))
    _ec = sqlite3.connect(DB_FILE)
    _row = _ec.execute(
        "SELECT posted_at FROM events WHERE id LIKE '%:evt-posted-raksasa'"
    ).fetchone()
    _ec.close()
    check("postedAt raksasa disimpan NULL", _row is not None and _row[0] is None)
    status, data = api("POST", "/v1/listener/check",
                       {"amount": 10 ** 30}, device)
    check("check amount raksasa 400", status == 400
          and data.get("code") == "amount_invalid", str(data))

    # Regresi: surrogate tunggal dari JSON (escape \ud800, mis. emoji
    # terpotong dari HP) tidak bisa di-encode UTF-8 dan meledak menjadi
    # UnicodeEncodeError saat binding SQLite -> 500, batch racun yang
    # diulang HP selamanya, plus transaksi menggantung mengunci DB.
    # Teks event dibersihkan (U+FFFD) dan event tetap diproses.
    _sur = "\ud800"
    r = urllib.request.Request(BASE + "/api/v1/invoices",
                               data=json.dumps({"amount": 61000,
                                                "description": "Uji surrogate"}).encode(),
                               method="POST")
    r.add_header("X-API-Key", api_key)
    r.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(r) as resp:
        _inv_sur = json.loads(resp.read().decode())["payment"]
    _pay_sur = f"{_inv_sur['payable']:,}".replace(",", ".")
    status, result = api("POST", "/v1/listener/events", {"events": [
        {"id": "evt-surrogate-teks", "pkg": "com.gojek.gopaymerchant",
         "title": "GoPay Merchant",
         "text": f"Pembayaran QRIS Rp{_pay_sur} diterima {_sur}",
         "postedAt": int(time.time() * 1000)}]}, device)
    check("event teks surrogate tidak 500 + tetap paid", status == 200
          and result["results"][0]["outcome"] == "paid", str(result))
    _ec = sqlite3.connect(DB_FILE)
    _row = _ec.execute(
        "SELECT text FROM events WHERE id LIKE '%:evt-surrogate-teks'"
    ).fetchone()
    _ec.close()
    check("teks event surrogate dibersihkan saat disimpan",
          _row is not None and _sur not in _row[0] and "\ufffd" in _row[0])
    status, result = api("POST", "/v1/listener/events", {"events": [
        {"id": "evt-surrogate-pkg", "pkg": "com.contoh" + _sur,
         "title": "X", "text": "halo",
         "postedAt": int(time.time() * 1000)}]}, device)
    check("event pkg surrogate tidak 500", status == 200
          and result["results"][0]["outcome"] == "ignored", str(result))
    status, data = api("POST", "/v1/listener/pair", {"code": "ABC" + _sur})
    check("pair code surrogate 400 bukan 500", status == 400
          and data.get("code") == "pair_code_invalid", str(data))
    # Regresi: compare_digest str menolak non-ASCII (TypeError -> 500).
    # Signature/CSRF sampah non-ASCII harus dijawab 401/403, bukan 500.
    import http.client as _hc2
    _conn = _hc2.HTTPConnection("127.0.0.1", 8799, timeout=5)
    _conn.request("POST", "/v1/listener/heartbeat", body=b"{}",
                  headers={"Content-Type": "application/json",
                           "X-KQ-Device": device["id"],
                           "X-KQ-Timestamp": str(int(time.time())),
                           "X-KQ-Signature": "é" * 64})
    _resp = _conn.getresponse()
    _sig_body = _resp.read().decode()
    _conn.close()
    check("signature non-ASCII 401 bukan 500", _resp.status == 401
          and json.loads(_sig_body).get("code") == "signature_invalid",
          _sig_body[:200])
    status, _ = req("POST", "/devices/pair-code", {"csrf": "é" * 32})
    check("csrf non-ASCII 403 bukan 500", status == 403, str(status))
    status, html_text = req("GET", "/devices")
    csrf = csrf_from(html_text)
    status, html_text = req("POST", "/devices/pair-code", {"csrf": csrf})
    _pair_sur = re.search(r"id='pair-code'>([A-Z0-9]{8})<", html_text).group(1)
    status, paired_sur = api("POST", "/v1/listener/pair",
                             {"code": _pair_sur, "name": "HP " + _sur + " Kasir",
                              "appVersion": "0.1.0", "deviceHash": "abc"})
    check("pair name surrogate tetap berhasil", status == 200, str(paired_sur))

    # Regresi: isdigit() menerima digit Unicode non-desimal (mis.
    # superscript "²") yang ditolak int() dengan ValueError. Grup
    # tangkap pola kustom yang menangkap karakter itu tidak boleh
    # meledak menjadi 500 / event racun; nominal sah tetap terbaca
    # dan pencocokan lanjut ke kemunculan berikutnya.
    import amount_parser as _ap  # noqa: E402
    check("parser: digit superscript bukan 500",
          _ap.extract_amount("Rp ²²", "id.dana", [r"Rp\s?(\S+)"]) is None)
    check("parser: superscript dilewati, nominal berikutnya terbaca",
          _ap.extract_amount("Rp ²² lalu Rp10.000", "id.dana",
                             [r"Rp\s?(\S+)"]) == 10000)
    check("parser: nominal sah tetap terbaca",
          _ap.extract_amount("Pembayaran diterima Rp50.123",
                             "id.dana") == 50123)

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

    # Regresi: field teks event dari HP tersimpan tanpa batas — teks
    # sampai batas body tersimpan apa adanya dan membebani database.
    # Kini salinan tersimpan dipotong (teks 2000, pkg 128); pencocokan
    # nominal tidak berubah karena parser hanya memindai 2000 pertama.
    _devfull = _c.execute("SELECT * FROM devices WHERE id=?",
                          (_dev["id"],)).fetchone()
    _svc.process_event(_devfull, {
        "id": "ev-raksasa-uji", "pkg": "p" * 300,
        "title": "t" * 3000, "text": "x" * 3000, "bigText": "b" * 3000,
        "subText": "s" * 3000, "lines": "l" * 3000})
    _evrow = _c.execute(
        "SELECT length(pkg) p, length(title) t, length(text) x, "
        "length(big_text) b, length(sub_text) s, length(lines) l "
        "FROM events WHERE id LIKE '%:ev-raksasa-uji'").fetchone()
    check("teks event raksasa dipotong 2000 saat disimpan",
          _evrow["t"] == 2000 and _evrow["x"] == 2000
          and _evrow["b"] == 2000 and _evrow["s"] == 2000
          and _evrow["l"] == 2000)
    check("pkg event raksasa dipotong 128 saat disimpan",
          _evrow["p"] == 128)

    # Regresi: ID event APK deterministik (nameUUID kunci notifikasi +
    # waktu posting) bisa sama antar-merchant. Dedup tanpa batas
    # merchant membuang event merchant kedua -> pembayaran tidak
    # pernah cocok. Kini ID tersimpan berawalan merchant.
    _mid_b = uuid.uuid4().hex
    _c.execute(
        "INSERT INTO merchants (id,name,email,password_hash,api_key,"
        "created_at) VALUES (?,?,?,?,?,?)",
        (_mid_b, "Toko B", "tokob@test.id", "x", "key" + _mid_b[:12],
         _db.now_ms()))
    _dev_b_id = uuid.uuid4().hex
    _c.execute(
        "INSERT INTO devices (id,merchant_id,name,secret,paired_at,"
        "last_seen_at) VALUES (?,?,?,?,?,?)",
        (_dev_b_id, _mid_b, "HP B", b"s" * 32, _db.now_ms(),
         _db.now_ms()))
    _c.commit()
    _dev_b = _c.execute("SELECT * FROM devices WHERE id=?",
                        (_dev_b_id,)).fetchone()
    _inv_b = _svc.create_invoice(_mid_b, 50000, "uji lintas merchant")
    _ev_sama = {"id": "ev-sama-lintas-merchant", "pkg": "id.dana",
                "title": "DANA",
                "text": "Pembayaran QRIS diterima Rp{:,}".format(
                    _inv_b["payable"]).replace(",", "."),
                "postedAt": _db.now_ms()}
    _svc.process_event(_devfull, dict(_ev_sama))
    _res_b = _svc.process_event(_dev_b, dict(_ev_sama))
    _st_b = _c.execute("SELECT status FROM invoices WHERE id=?",
                       (_inv_b["id"],)).fetchone()["status"]
    check("ID event sama lintas merchant: pembayaran B tetap cocok",
          _res_b["outcome"] == "paid" and _st_b == "paid", str(_res_b))
    check("hasil event menggemakan ID asli HP (untuk ack antrean)",
          _res_b["id"] == "ev-sama-lintas-merchant", str(_res_b))

    # Regresi blocker pra-produksi 1: pembuatan invoice bersamaan tidak
    # boleh menghasilkan payable duplikat — kode unik yang tabrakan
    # bisa melunasi tagihan yang salah (saldo masuk ke user lain).
    # Merchant sesi uji (terdaftar sebagai a@b.id) — bukan LIMIT 1 tanpa
    # urutan, yang bisa mengembalikan merchant lain begitu ada >1 baris.
    _mid = _c.execute(
        "SELECT id FROM merchants WHERE email='a@b.id'").fetchone()["id"]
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
    old_env = dict(os.environ, DB_PATH=old_db, PORT="8797", HOST="127.0.0.1", ALLOW_REGISTRATION="1", ALLOW_LOCAL_WEBHOOKS="1", BACKUP_INTERVAL_HOURS="0")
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

    # Regresi blocker 5 pra-produksi (2026-12-02): SSRF loopback
    # ditolak secara bawaan, hanya diizinkan dengan sakelar eksplisit
    # ALLOW_LOCAL_WEBHOOKS=1 (uji lokal). Berlaku webhook + notify.
    import webhooks as _wh
    import notify as _nt
    _saved_lw = os.environ.pop("ALLOW_LOCAL_WEBHOOKS", None)
    check("SSRF: loopback ditolak tanpa env",
          _wh._url_blocked("http://127.0.0.1:9999/hook") != ""
          and _wh._url_blocked("http://localhost/hook") != ""
          and _wh._url_blocked("https://[::1]/hook") != ""
          and _wh._url_blocked("https://10.0.0.5/hook") != "")
    check("SSRF notify: loopback diblokir tanpa env",
          _nt._post("http://127.0.0.1:9999/x", {})[0] == "blocked")
    os.environ["ALLOW_LOCAL_WEBHOOKS"] = "1"
    check("SSRF: loopback diizinkan dengan ALLOW_LOCAL_WEBHOOKS=1",
          _wh._url_blocked("http://127.0.0.1:9999/hook") == ""
          and _wh._url_blocked("http://localhost/hook") == "")
    if _saved_lw is None:
        os.environ.pop("ALLOW_LOCAL_WEBHOOKS", None)
    else:
        os.environ["ALLOW_LOCAL_WEBHOOKS"] = _saved_lw

    # Regresi blocker 5: pendaftaran bawaan tertutup, tetapi akun
    # pertama selalu boleh dibuat di DB kosong; akun kedua ditolak
    # saat ALLOW_REGISTRATION=0 dan diizinkan saat =1 (server utama
    # suite ini berjalan dengan env 1).
    reg_db = os.path.join(os.path.dirname(__file__), "test_reg.db")
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(reg_db + suffix):
            os.remove(reg_db + suffix)
    reg_env = dict(os.environ, DB_PATH=reg_db, PORT="8796",
                   HOST="127.0.0.1", ALLOW_REGISTRATION="0",
                   BACKUP_INTERVAL_HOURS="0")
    reg_proc = subprocess.Popen(
        [sys.executable, "main.py"], cwd=os.path.dirname(__file__),
        env=reg_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen("http://127.0.0.1:8796/healthz",
                                       timeout=1)
                break
            except Exception:
                time.sleep(0.2)

        def _reg_req(method, path, data=None):
            conn = _hc.HTTPConnection("127.0.0.1", 8796, timeout=5)
            body = urllib.parse.urlencode(data).encode() if data else None
            hdrs = ({"Content-Type": "application/x-www-form-urlencoded"}
                    if body else {})
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            text = resp.read().decode()
            status = resp.status
            conn.close()
            return status, text

        status, _ = _reg_req("GET", "/register")
        check("register env 0 + DB kosong: halaman daftar terbuka",
              status == 200)
        status, _ = _reg_req("POST", "/register", {
            "name": "Pertama", "email": "pertama@test.id",
            "password": "password123"})
        check("register env 0: akun pertama diizinkan",
              status in (200, 303))
        status, _ = _reg_req("GET", "/register")
        check("register env 0: halaman daftar tertutup setelah akun pertama",
              status == 403)
        status, _ = _reg_req("POST", "/register", {
            "name": "Kedua", "email": "kedua@test.id",
            "password": "password123"})
        check("register env 0: akun kedua ditolak", status == 403)
    finally:
        reg_proc.terminate()
        try:
            reg_proc.wait(timeout=5)
        except Exception:
            reg_proc.kill()
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(reg_db + suffix):
                os.remove(reg_db + suffix)

    _jar2 = http.cookiejar.CookieJar()
    _opener2 = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(_jar2))
    _r2 = urllib.request.Request(
        BASE + "/register",
        data=urllib.parse.urlencode({
            "name": "Merchant Kedua", "email": "kedua-e2e@test.id",
            "password": "password123"}).encode(), method="POST")
    try:
        with _opener2.open(_r2) as _resp2:
            _st2, _tx2 = _resp2.status, _resp2.read().decode()
    except urllib.error.HTTPError as _e2:
        _st2, _tx2 = _e2.code, _e2.read().decode()
    check("register env 1: akun kedua diizinkan",
          _st2 == 200 and "API key" in _tx2)

    # Regresi blocker 3 & 6: backup berkala + retensi tabel.
    # Semua pada DB sementara di /tmp — DB produksi tidak disentuh.
    import shutil as _shutil
    import tempfile as _tempfile
    import backup as _backup  # noqa: E402
    import maintenance as _maint  # noqa: E402
    _tdir = _tempfile.mkdtemp(prefix="qris-maint-")
    try:
        _now = _db.now_ms()
        _hari = 86_400_000

        # --- Migrasi seen_at: baris lama diisi waktu migrasi ---
        _mig_db = os.path.join(_tdir, "mig.db")
        _mc = sqlite3.connect(_mig_db)
        _mc.execute("CREATE TABLE seen_signatures (device_id TEXT NOT NULL,"
                    " signature TEXT NOT NULL,"
                    " PRIMARY KEY (device_id, signature))")
        _mc.execute("INSERT INTO seen_signatures VALUES ('dev1','siglama')")
        _mc.commit()
        for _stmt in _db.MIGRATIONS:
            if "seen_signatures" in _stmt:
                _mc.execute(_stmt)
        _db._migrate_seen_signatures_time(_mc)
        _mc.commit()
        _seen_at = _mc.execute(
            "SELECT seen_at FROM seen_signatures").fetchone()[0]
        check("migrasi seen_at: baris lama terisi waktu migrasi",
              abs(_seen_at - _now) < 60_000)
        # seen_at ≈ sekarang berarti baris lama berada jauh di dalam
        # masa retensi 30 hari — sapuan pertama tidak akan menghapusnya.
        check("migrasi seen_at: baris lama tidak langsung terhapus retensi",
              _seen_at > _now - 30 * _hari)
        _mc.close()

        # --- Retensi: hanya yang lebih tua dari masa retensi ---
        _rdb = os.path.join(_tdir, "retensi.db")
        _rc = sqlite3.connect(_rdb)
        _rc.executescript(_db.SCHEMA)
        _rc.execute("INSERT INTO seen_signatures VALUES ('d','lama',?)",
                    (_now - 31 * _hari,))
        _rc.execute("INSERT INTO seen_signatures VALUES ('d','baru',?)",
                    (_now,))
        _rc.execute("INSERT INTO idempotency_keys VALUES "
                    "('m','lama','h',200,'{}',?)", (_now - 8 * _hari,))
        _rc.execute("INSERT INTO idempotency_keys VALUES "
                    "('m','baru','h',200,'{}',?)", (_now,))
        for _id, _st, _t in (("w-lama-ok", "delivered", _now - 91 * _hari),
                             ("w-lama-gagal", "failed", _now - 91 * _hari),
                             ("w-lama-pending", "pending",
                              _now - 91 * _hari),
                             ("w-baru", "delivered", _now)):
            _rc.execute("INSERT INTO webhook_deliveries (id, merchant_id,"
                        " event_type, url, payload, status, next_retry_at,"
                        " created_at) VALUES (?,?,?,?,?,?,?,?)",
                        (_id, "m", "payment.paid", "https://x", "{}",
                         _st, _t, _t))
        _rc.execute("INSERT INTO events (id, merchant_id, received_at)"
                    " VALUES ('e-lama','m',?)", (_now - 181 * _hari,))
        _rc.execute("INSERT INTO events (id, merchant_id, received_at)"
                    " VALUES ('e-baru','m',?)", (_now,))
        _rc.execute("INSERT INTO api_events VALUES "
                    "('a-lama','m','payment.paid',1,'{}',?)",
                    (_now - 181 * _hari,))
        _rc.execute("INSERT INTO api_events VALUES "
                    "('a-baru','m','payment.paid',1,'{}',?)", (_now,))
        _rc.execute("INSERT INTO contact_messages (name, email, message,"
                    " created_at) VALUES ('X','x@x.id','halo',?)",
                    (_now - 400 * _hari,))
        _rc.commit()
        _hasil = _maint.sweep_retention(c=_rc, now=_now)
        _sisa = {t: [r[0] for r in _rc.execute(f"SELECT {col} FROM {t}")]
                 for t, col in (("seen_signatures", "signature"),
                                ("idempotency_keys", "key"),
                                ("webhook_deliveries", "id"),
                                ("events", "id"),
                                ("api_events", "id"))}
        check("retensi seen_signatures: lama hilang, baru utuh",
              _sisa["seen_signatures"] == ["baru"])
        check("retensi idempotency_keys: lama hilang, baru utuh",
              _sisa["idempotency_keys"] == ["baru"])
        check("retensi webhook: final lama hilang, pending & baru utuh",
              sorted(_sisa["webhook_deliveries"])
              == ["w-baru", "w-lama-pending"])
        check("retensi events: lama hilang, baru utuh",
              _sisa["events"] == ["e-baru"])
        check("retensi api_events: lama hilang, baru utuh",
              _sisa["api_events"] == ["a-baru"])
        check("retensi contact_messages: tidak dihapus otomatis",
              _rc.execute("SELECT COUNT(*) FROM contact_messages")
              .fetchone()[0] == 1)
        check("retensi melaporkan jumlah terhapus",
              _hasil.get("seen_signatures") == 1
              and _hasil.get("webhook_deliveries") == 2)
        # Sapuan tanpa penghapusan tidak boleh meninggalkan transaksi
        # tulis terbuka (kunci tulis memblokir penulis lain).
        _maint.sweep_retention(c=_rc, now=_now)
        check("retensi tanpa hapus: transaksi tidak tertinggal terbuka",
              not _rc.in_transaction)
        _rc.close()
        # run_maintenance (yang kini dipanggil worker tiap jam) wajib
        # mencatat jumlah baris terhapus ke log; sebelumnya worker
        # memanggil sweep_retention langsung dan hasilnya terbuang.
        import contextlib as _ctx
        import io as _io
        _asli_sweep = _maint.sweep_retention
        _asli_backup = _maint.backup.maybe_backup
        try:
            _maint.sweep_retention = lambda: {"seen_signatures": 2}
            _maint.backup.maybe_backup = lambda: None
            _buf = _io.StringIO()
            with _ctx.redirect_stdout(_buf):
                _maint.run_maintenance()
            check("run_maintenance mencatat jumlah terhapus",
                  "retensi: 2 baris" in _buf.getvalue())
        finally:
            _maint.sweep_retention = _asli_sweep
            _maint.backup.maybe_backup = _asli_backup

        # --- Backup: file valid, data sama, rotasi, restore ---
        _src = os.path.join(_tdir, "sumber.db")
        _sc = sqlite3.connect(_src)
        _sc.executescript(_db.SCHEMA)
        _sc.execute("INSERT INTO merchants VALUES ('m1','Toko Uji',"
                    "'uji@test.id','x','hashed:m1','','','','',NULL,NULL,"
                    "NULL,NULL,1)")
        _sc.commit()
        _sc.close()
        _bdir = os.path.join(_tdir, "backups")
        _bpath = _backup.make_backup(src_path=_src, dest_dir=_bdir, keep=14)
        check("backup: file tercipta & integrity_check ok",
              os.path.exists(_bpath) and _backup.verify_backup(_bpath))
        _bc = sqlite3.connect(_bpath)
        check("backup: data salinan sama dengan sumber",
              _bc.execute("SELECT name FROM merchants WHERE id='m1'")
              .fetchone()[0] == "Toko Uji")
        _bc.close()
        for _i in range(5):
            open(os.path.join(_bdir, f"app-20260101-00000{_i}.db"),
                 "w").close()
        _backup._rotate(_bdir, 3)
        _sisa_b = [os.path.basename(p) for p in _backup.list_backups(_bdir)]
        check("backup: rotasi membuang yang tertua",
              len(_sisa_b) == 3 and "app-20260101-000000.db" not in _sisa_b)
        # Restore: hapus sumber, salin backup kembali, data harus ada.
        os.remove(_src)
        _shutil.copyfile(_bpath, _src)
        _rc2 = sqlite3.connect(_src)
        check("restore: data kembali dari backup",
              _rc2.execute("SELECT name FROM merchants WHERE id='m1'")
              .fetchone()[0] == "Toko Uji")
        _rc2.close()
        _rusak = os.path.join(_tdir, "rusak.db")
        open(_rusak, "wb").write(b"bukan sqlite")
        check("backup: file rusak terdeteksi verify",
              not _backup.verify_backup(_rusak))
        _saved_bi = os.environ.get("BACKUP_INTERVAL_HOURS")
        os.environ["BACKUP_INTERVAL_HOURS"] = "0"
        check("backup otomatis mati saat interval 0",
              _backup.maybe_backup() is None)
        if _saved_bi is None:
            os.environ.pop("BACKUP_INTERVAL_HOURS", None)
        else:
            os.environ["BACKUP_INTERVAL_HOURS"] = _saved_bi
    finally:
        _shutil.rmtree(_tdir, ignore_errors=True)

    print(f"\nSemua {len(PASS)} pemeriksaan lolos.")
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
    hook_httpd.shutdown()
