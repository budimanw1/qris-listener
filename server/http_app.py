"""HTTP routing: dashboard merchant, API listener, API merchant (POS)."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

import db
import openapi_spec
import security
import services
import templates as tpl
from qris import parse_tlv, verify_crc
from security import ApiError

RATE_LIMIT = 120  # request per menit per API key (API v2)
_rate_hits: dict[str, list[float]] = {}
_poll_counts: dict[str, int] = {}

# Serialisasi pembuatan invoice ber-Idempotency-Key: tanpa ini, dua
# request bersamaan dengan kunci sama sama-sama lolos pemeriksaan
# "sudah ada?" dan membuat invoice ganda (server satu proses threaded;
# pekerjaannya singkat, pola yang sama dengan _event_lock di services).
_idem_lock = threading.Lock()

ALLOW_REGISTRATION = os.environ.get("ALLOW_REGISTRATION", "0") == "1"
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
_login_attempts: dict[str, list[float]] = {}


def registration_open() -> bool:
    """Pendaftaran merchant terbuka?

    Terbuka bila ALLOW_REGISTRATION=1, ATAU belum ada merchant sama
    sekali di database — akun pertama self-hoster selalu boleh
    dibuat walau env tertutup, agar instance baru tidak terkunci
    dari luar. Setelah akun pertama ada, env yang menentukan
    (bawaan: tertutup)."""
    if ALLOW_REGISTRATION:
        return True
    try:
        row = db.conn().execute(
            "SELECT 1 FROM merchants LIMIT 1").fetchone()
    except Exception:
        return False
    return row is None


def _valid_http_url(url: str) -> bool:
    """URL webhook/notifikasi sah: skema http/https + host terisi.

    Tanpa cek ini, URL kosong atau 'bukan-url' tersimpan senyap dan
    pengiriman gagal berulang selama ±3 hari tanpa penjelasan."""
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


_last_sweep = 0.0


def _sweep_rate_state(now: float) -> None:
    """Buang kunci lama dari dict rate-limit/flash agar tidak tumbuh
    tanpa batas di proses yang berjalan lama. Hanya kunci yang semua
    timestamp-nya sudah lewat jendela terpanjang (300 dtk) yang dibuang,
    jadi perilaku rate limit tidak berubah. Dipanggil oportunistik
    dari _rate_limited, maks sekali per 60 detik."""
    global _last_sweep
    if now - _last_sweep < 60:
        return
    _last_sweep = now
    for store in (_login_attempts, _rate_hits):
        for key, hits in list(store.items()):
            if not hits or now - max(hits) >= 300:
                store.pop(key, None)
    for key, count in list(_poll_counts.items()):
        if count <= 0:
            _poll_counts.pop(key, None)
    for token, flash in list(_settings_flash.items()):
        if now - flash.get("ts", 0) >= 3600:
            _settings_flash.pop(token, None)
    for token, ts in list(_contact_flash.items()):
        if now - ts >= 3600:
            _contact_flash.pop(token, None)


def _rate_limited(key: str) -> bool:
    now = time.time()
    _sweep_rate_state(now)
    hits = [t for t in _login_attempts.get(key, []) if now - t < 300]
    if hits:
        _login_attempts[key] = hits
    else:
        _login_attempts.pop(key, None)
    return len(hits) >= 5


# Event webhook yang dikenal sistem (selaras dengan enum di openapi_spec).
KNOWN_WEBHOOK_EVENTS = ("payment.paid", "payment.expired", "payment.cancelled",
                        "payment.unmatched", "device.online", "device.offline")

# Flash sekali-tampil untuk halaman Pengaturan (pola PRG): POST menyimpan
# pesan/secret baru di sini lalu redirect; GET berikutnya mengambilnya
# sekali. Secret tidak pernah lewat URL.
_settings_flash: dict[str, dict] = {}

# Flash sekali-tampil untuk formulir kontak publik: POST yang berhasil
# menyimpan token acak di sini dan menitipkannya lewat cookie; GET
# /contact berikutnya menukarnya sekali dengan banner sukses. Banner
# tidak lagi bisa dipalsukan lewat URL (?ok=1).
_contact_flash: dict[str, float] = {}

_ROBOTS_TXT = """User-agent: *
Allow: /
Disallow: /dashboard
Disallow: /invoices
Disallow: /qris
Disallow: /devices
Disallow: /events
Disallow: /settings
Disallow: /webhooks
Disallow: /docs
Disallow: /links
Disallow: /parser
Disallow: /analytics
Disallow: /contact-messages
Disallow: /pay/
Disallow: /l/
Disallow: /api/
Disallow: /v1/
"""

# Path dashboard yang dikenal: pengunjung tanpa sesi yang membuka path
# ini diarahkan ke login (perilaku lama), sedangkan path yang memang
# tidak ada menerima halaman 404 publik.
_DASHBOARD_PATHS = ("/dashboard", "/invoices", "/qris", "/devices",
                    "/events", "/settings", "/webhooks", "/docs",
                    "/links", "/parser", "/analytics", "/logout",
                    "/contact-messages")


def _is_dashboard_path(path: str) -> bool:
    return path in _DASHBOARD_PATHS or path.startswith(
        tuple(p + "/" for p in _DASHBOARD_PATHS))


_SWAGGER_PAGE = """<!doctype html>
<html lang="id"><head><meta charset="utf-8">
<title>QRIS Listener API Docs</title>
<link rel="stylesheet" href="/static/swagger-ui.css"></head>
<body><div id="swagger-ui"></div>
<script src="/static/swagger-ui-bundle.js"></script>
<script>
window.onload = function () {
  window.ui = SwaggerUIBundle({
    url: '/api/v2/openapi.json',
    dom_id: '#swagger-ui',
    deepLinking: true
  });
};
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "QRISListener/1.0"
    # Tanpa timeout soket, koneksi yang menggantung (klien lambat/
    # slowloris) menahan thread server selamanya. 30 detik per operasi
    # baca/tulis cukup longgar; long-poll Events API (maks 30 dtk tidur
    # di handler, bukan operasi soket) tidak terpengaruh.
    timeout = 30

    def log_message(self, *args):
        pass

    def version_string(self):
        # Jangan bocorkan versi Python/runtime lewat header Server.
        return self.server_version

    def send_error(self, code, message=None, explain=None):
        # Error protokol (metode tak dikenal -> 501, request line
        # rusak -> 400, URI/header terlalu panjang -> 414/431, versi
        # HTTP tak didukung -> 505) secara bawaan dibalas
        # BaseHTTPRequestHandler dengan halaman HTML Inggris tanpa
        # header keamanan, dan pesan bawaan memantulkan input klien
        # (nama metode/request line) ke status line + body. Ganti
        # dengan JSON yang sama seperti error aplikasi: kode stabil,
        # pesan generik berbahasa Indonesia, header keamanan penuh
        # dari _send, tanpa pantulan input apa pun. Kontrak API
        # tidak berubah: jalur ini hanya untuk permintaan yang
        # memang tidak pernah didukung.
        self.log_error("code %d, message %s", code, message)
        _codes = {
            400: ("bad_request",
                  "Permintaan tidak valid."),
            414: ("uri_too_long",
                  "Alamat permintaan terlalu panjang."),
            431: ("headers_too_large",
                  "Header permintaan terlalu besar."),
            501: ("method_not_allowed",
                  "Metode HTTP tidak didukung; gunakan GET, HEAD, "
                  "atau POST."),
            505: ("http_version_not_supported",
                  "Versi HTTP tidak didukung."),
        }
        err_code, err_msg = _codes.get(
            code, ("http_error", "Permintaan tidak dapat diproses."))
        # 1xx/204/304 tidak boleh membawa body (RFC 9110 §15);
        # send_error di server ini hanya dipanggil untuk 4xx/5xx,
        # tetapi jaga-jaga agar override ini aman untuk kode lain.
        if code < 200 or code in (204, 304):
            body = b""
        else:
            body = json.dumps({"code": err_code,
                               "message": err_msg}).encode()
        extra = {"Connection": "close"}
        if code == 501:
            extra["Allow"] = self._ALLOW
        try:
            self._send(code, body, "application/json", extra)
        except Exception:
            # Kegagalan menulis (klien sudah putus, dsb.) tidak boleh
            # menjatuhkan thread handler; cukup tutup koneksi.
            pass
        self.close_connection = True

    # ---------- util ----------
    def _send(self, status: int, body: bytes, content_type: str, extra=None):
        extra = dict(extra or {})
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        # Permissions-Policy: dashboard web tidak pernah memakai kamera,
        # mikrofon, geolokasi, atau perangkat keras lain (QR dibaca dari
        # berkas gambar; pemindaian kamera ada di aplikasi Android).
        # Matikan fitur-fitur itu agar suntikan HTML tidak bisa meminta
        # izin sensitif atas nama halaman ini. clipboard-write tetap
        # diizinkan untuk origin sendiri karena tombol salin API key /
        # tautan memakai navigator.clipboard (dengan fallback manual).
        self.send_header(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(), payment=(), "
            "usb=(), bluetooth=(), serial=(), hid=(), midi=(), "
            "display-capture=(), clipboard-write=(self)")
        # COOP/CORP: pisahkan konteks jelajah halaman ini dari jendela
        # lintas-origin (anti tabnabbing/Spectre) dan larang origin
        # lain menanam sumber daya kita (statis, API, halaman bayar).
        # Semua pemakaian memang same-origin; tautan target=_blank
        # sudah rel=noopener dan tidak ada window.opener/postMessage.
        # COEP sengaja TIDAK dipasang: logo merek merchant dimuat dari
        # https eksternal tanpa header CORP, require-corp akan
        # memblokirnya di halaman bayar.
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        # CSP pertahanan berlapis: semua skrip/gaya/fetch/form memang
        # same-origin (statis lokal + inline bawaan template), jadi
        # batasi ke 'self' agar suntikan HTML tidak bisa memuat skrip
        # luar, menanam <base>, atau mengirim form ke host lain.
        # 'unsafe-inline' wajib untuk blok <script>/<style> dan handler
        # onclick bawaan template. img-src longgar untuk logo merek
        # merchant (https, atau http localhost untuk pengembangan)
        # dan ikon data: (favicon + CSS Swagger UI).
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https: http://localhost:* "
            "http://127.0.0.1:*; font-src 'self' data:; "
            "connect-src 'self'; media-src 'self' blob:; "
            "worker-src 'self' blob:; object-src 'none'; "
            "base-uri 'self'; form-action 'self'; "
            "frame-ancestors 'none'")
        # HSTS hanya bila skema publik HTTPS (sinyal yang sama dengan
        # flag Secure cookie): browser dipaksa memakai HTTPS untuk host
        # ini selama setahun. Tanpa sinyal itu (akses HTTP lokal/LAN)
        # header tidak dikirim agar pengguna self-hosted HTTP tidak
        # terkunci ke HTTPS yang tidak ada.
        if self._public_https():
            self.send_header("Strict-Transport-Security",
                             "max-age=31536000")
        # Halaman terautentikasi, halaman bayar, dan respons API memuat data
        # sensitif (sesi, API key, nominal): jangan simpan di cache browser
        # atau proxy. Berkas statis boleh meng-override lewat `extra`.
        self.send_header("Cache-Control",
                         extra.pop("Cache-Control", "no-store"))
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        # HEAD: header sama persis dengan GET (termasuk Content-Length),
        # tetapi body tidak dikirim (RFC 9110 §9.3.2).
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj: dict):
        self._send(status, json.dumps(obj).encode(), "application/json")

    def _html(self, status: int, text: str, extra=None):
        self._send(status, text.encode(), "text/html; charset=utf-8", extra)

    def _redirect(self, location: str, extra=None):
        headers = {"Location": location}
        headers.update(extra or {})
        self._send(303, b"", "text/plain", headers)

    def _public_https(self) -> bool:
        # True bila proxy di depan menyatakan skema publik HTTPS.
        # send_error bisa terpanggil sebelum header selesai dibaca
        # (request line rusak), saat self.headers belum ada.
        headers = getattr(self, "headers", None)
        if headers is None:
            return False
        proto = (headers.get("X-Forwarded-Proto") or "")
        return proto.split(",")[0].strip().lower() == "https"

    def _client_ip(self) -> str:
        # IP klien untuk kunci rate limit. Di belakang proxy lokal
        # (ngrok/nginx di host yang sama) peer TCP selalu loopback,
        # jadi tanpa header ini semua pengunjung berbagi satu bucket
        # rate limit global: satu penyalahguna menghabiskan kuota
        # pairing/kontak/link-bayar untuk semua orang. Header
        # X-Forwarded-For hanya dipercaya bila peer adalah loopback:
        # klien internet langsung tidak bisa memalsukan peer
        # loopback, jadi header dari klien langsung diabaikan dan
        # tidak bisa dipakai memutar IP untuk melewati batas. Nilai
        # yang bukan IP sah diperlakukan seperti tidak ada header.
        peer = self.client_address[0]
        if peer in ("127.0.0.1", "::1"):
            first = (self.headers.get("X-Forwarded-For") or "") \
                .split(",")[0].strip()
            try:
                return str(ipaddress.ip_address(first))
            except ValueError:
                pass
        return peer

    def _secure_flag(self) -> str:
        # Flag Secure hanya bila proxy menyatakan skema publik HTTPS;
        # akses HTTP lokal (127.0.0.1) tetap bisa login tanpa flag ini.
        return "; Secure" if self._public_https() else ""

    def _body(self, limit: int = 65_536) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "bad_content_length")
        if length < 0:
            raise ApiError(400, "bad_content_length")
        if length > limit:
            raise ApiError(413, "body_too_large")
        return self.rfile.read(length) if length else b""

    def _form(self, raw: bytes) -> dict:
        parsed = parse_qs(raw.decode("utf-8", "replace"))
        return {k: v[0] for k, v in parsed.items()}

    def _json_body(self, raw: bytes) -> dict:
        try:
            parsed = json.loads(raw.decode() or "{}")
        except Exception:
            raise ApiError(400, "invalid_json")
        # Body JSON sah tapi bukan objek (array/angka/string) membuat
        # pemanggil .get() meledak menjadi 500; tolak sebagai 400.
        if not isinstance(parsed, dict):
            raise ApiError(400, "invalid_json")
        return parsed

    def _session(self):
        cookie = self.headers.get("Cookie", "")
        token = None
        for part in cookie.split(";"):
            part = part.strip()
            if part.startswith("session="):
                token = part[len("session="):]
        return security.get_session(token), token

    def _require_session(self):
        session, _ = self._session()
        if session is None:
            self._redirect("/login")
            return None
        return session

    def _check_csrf(self, session, form: dict):
        # Bandingkan sebagai bytes: compare_digest str menolak karakter
        # non-ASCII (TypeError -> 500), padahal token CSRF sampah dari
        # form harus dijawab 403 csrf_invalid.
        if not secrets.compare_digest(
                form.get("csrf", "").encode("utf-8", "surrogatepass"),
                session["csrf"].encode()):
            raise ApiError(403, "csrf_invalid")

    def _expire_invoices(self, merchant_id: str):
        services.expire_invoices(merchant_id)

    # ---------- routing ----------
    def do_GET(self):
        self._route(b"")

    def do_HEAD(self):
        # Diperlakukan sebagai GET tanpa body (lihat _route/_send);
        # dipakai pemeriksa kesehatan eksternal (curl -I, uptime monitor).
        self._route(b"")

    def do_POST(self):
        try:
            raw = self._body()
        except ApiError as e:
            return self._json(e.status, {"code": e.code, "message": e.message})
        self._route(raw)

    # Metode lain tidak didukung API ini (hanya GET/HEAD/POST).
    # Tanpa handler ini BaseHTTPRequestHandler membalas 501 HTML
    # bawaan tanpa header keamanan; kini OPTIONS dijawab 204 dan
    # PUT/PATCH/DELETE dijawab 405 JSON + Allow (RFC 9110 §15.5.6).
    _ALLOW = "GET, HEAD, POST, OPTIONS"

    def do_OPTIONS(self):
        self._drain_body()
        self._send(204, b"", "text/plain", {"Allow": self._ALLOW})

    def do_PUT(self):
        self._method_not_allowed()

    def do_PATCH(self):
        self._method_not_allowed()

    def do_DELETE(self):
        self._method_not_allowed()

    # TRACE/CONNECT juga harus ditutup eksplisit: tanpa handler,
    # BaseHTTPRequestHandler membalas 501 HTML bawaan tanpa header
    # keamanan (dan TRACE adalah metode klasik untuk XST).
    def do_TRACE(self):
        self._method_not_allowed()

    def do_CONNECT(self):
        self._method_not_allowed()

    def _drain_body(self):
        # Buang body permintaan (bila ada) agar koneksi keep-alive
        # tidak desinkron; kegagalan baca tidak mengubah respons.
        try:
            self._body()
        except Exception:
            pass

    def _method_not_allowed(self):
        self._drain_body()
        body = json.dumps({
            "code": "method_not_allowed",
            "message": "Metode HTTP tidak didukung; gunakan GET, HEAD, "
                       "atau POST.",
        }).encode()
        self._send(405, body, "application/json", {"Allow": self._ALLOW})

    def _route(self, raw: bytes):
        path = urlparse(self.path).path
        method = "GET" if self.command == "HEAD" else self.command
        try:
            if path == "/healthz":
                return self._json(200, {"ok": True})
            if path == "/robots.txt" and method == "GET":
                return self._send(200, _ROBOTS_TXT.encode(),
                                  "text/plain; charset=utf-8",
                                  {"Cache-Control": "public, max-age=3600"})
            if path == "/.well-known/qris-listener.json" and method == "GET":
                host = (self.headers.get("X-Forwarded-Host")
                        or self.headers.get("Host") or "").strip()
                proto = (self.headers.get("X-Forwarded-Proto") or "https").strip()
                base = f"{proto}://{host}" if host else ""
                return self._json(200, {"api": base})
            if path in ("/static/qrcode.js", "/static/jsqr.js",
                        "/static/swagger-ui-bundle.js", "/static/swagger-ui.css") \
                    and method == "GET":
                ctype = "text/css" if path.endswith(".css") else "text/javascript"
                with open(os.path.join(STATIC_DIR, os.path.basename(path)), "rb") as fh:
                    return self._send(200, fh.read(), ctype,
                                      {"Cache-Control": "public, max-age=3600"})
            if path == "/api/v2/openapi.json" and method == "GET":
                return self._json(200, openapi_spec.spec())
            if path == "/api/docs" and method == "GET":
                return self._html(200, _SWAGGER_PAGE)
            if path.startswith("/api/v2/"):
                return self._merchant_api_v2(path, method, raw)
            if path.startswith("/pay/") and method == "GET":
                return self._pay_page(path)
            if path.startswith("/l/") and method in ("GET", "POST"):
                return self._payment_link(path, method, raw)
            if path.startswith("/v1/listener/"):
                return self._listener_api(path, method, raw)
            if path.startswith("/api/v1/"):
                return self._merchant_api(path, method, raw)
            return self._dashboard(path, method, raw)
        except ApiError as e:
            if path.startswith(("/v1/", "/api/")):
                return self._json(e.status, {"code": e.code, "message": e.message})
            return self._html(e.status, tpl.layout("Error", None,
                              f"<div class='card'><h2>{e.status}</h2><p>{tpl.esc(e.message)}</p></div>"))
        except Exception:
            import traceback
            traceback.print_exc()
            return self._json(500, {"code": "internal",
                                    "message": "Terjadi kesalahan internal."})

    def _pay_page(self, path):
        c = db.conn()
        invoice_id = path.split("/")[2]
        row = c.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        if row is None:
            raise ApiError(404, "invoice_not_found", "Tagihan tidak ditemukan.")
        services.expire_invoices(row["merchant_id"])
        row = c.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        if parse_qs(urlparse(self.path).query).get("format") == ["json"]:
            return self._json(200, {"id": row["id"], "status": row["status"],
                                    "paid_at": row["paid_at"]})
        merchant = c.execute("SELECT * FROM merchants WHERE id=?",
                             (row["merchant_id"],)).fetchone()
        return self._html(200, tpl.pay_page(
            services.invoice_json(row),
            merchant["name"] if merchant else "Toko",
            merchant["brand_color"] if merchant else "#1d4ed8",
            merchant["brand_logo"] if merchant else ""))

    def _payment_link(self, path, method, raw):
        c = db.conn()
        slug = path.split("/")[2]
        link = c.execute("SELECT * FROM payment_links WHERE slug=? AND active=1",
                         (slug,)).fetchone()
        if link is None:
            raise ApiError(404, "link_not_found", "Link bayar tidak ditemukan.")
        merchant = c.execute("SELECT * FROM merchants WHERE id=?",
                             (link["merchant_id"],)).fetchone()
        if method == "GET":
            return self._html(200, tpl.payment_link_page(
                link, merchant["name"], merchant["brand_color"] or "#1d4ed8",
                merchant["brand_logo"] or ""))
        ip = self._client_ip()
        now = time.time()
        hits = [t for t in _rate_hits.get(f"link:{ip}", []) if now - t < 60]
        hits.append(now)
        _rate_hits[f"link:{ip}"] = hits
        if len(hits) > 30:
            raise ApiError(429, "rate_limited", "Terlalu banyak percobaan.")
        form = self._form(raw)
        amount = link["fixed_amount"]
        if not amount:
            try:
                # Samakan dengan form dashboard: tanpa JS, "50.000" datang
                # apa adanya dan harus tetap terbaca.
                amount = int(re.sub(r"[.\s]", "", form.get("amount") or "") or 0)
            except ValueError:
                amount = 0
        # Batas bawah sama dengan create_invoice/dashboard: lebih dari 0.
        # (Dulu <100 ditolak di sini saja, sehingga link nominal tetap
        # di bawah Rp100 yang diterima saat pembuatan tidak bisa dipakai.)
        if not amount or amount <= 0:
            return self._html(400, tpl.payment_link_page(
                link, merchant["name"], merchant["brand_color"] or "#1d4ed8",
                merchant["brand_logo"] or "",
                "Nominal harus berupa angka lebih dari 0.",
                amount=(form.get("amount") or "")[:19],
                note=(form.get("note") or "")[:120]))
        desc = link["title"]
        if form.get("note"):
            desc += " — " + form["note"][:120]
        # Judul link lama bisa panjang; keterangan tagihan dibatasi 255,
        # potong di sini agar pembayaran pembeli tidak gagal karenanya.
        desc = desc[:255]
        try:
            created = services.create_invoice(link["merchant_id"], amount, desc)
        except ValueError:
            # Pembeli publik tidak boleh menerima 500 JSON mentah.
            return self._html(400, tpl.payment_link_page(
                link, merchant["name"], merchant["brand_color"] or "#1d4ed8",
                merchant["brand_logo"] or "",
                "Pembayaran tidak bisa dibuat saat ini. Coba lagi sebentar lagi.",
                amount=(form.get("amount") or "")[:19],
                note=(form.get("note") or "")[:120]))
        return self._redirect(f"/pay/{created['id']}")

    def _parser_page(self, session, mid, test_result="", error=""):
        from amount_parser import PROVIDER_PATTERNS
        patterns = {r["pkg"]: r["pattern"] for r in db.conn().execute(
            "SELECT * FROM parser_templates WHERE merchant_id=?", (mid,)).fetchall()}
        packages = services.merchant_packages(mid)
        return self._html(200, tpl.parser_page(
            session, packages, patterns, PROVIDER_PATTERNS,
            test_result=test_result, error=error))

    def _analytics_page(self, session, mid):
        c = db.conn()
        now = db.now_ms()
        daily = []
        for i in range(13, -1, -1):
            day_start = db.day_start_wib_ms(now) - i * 86_400_000
            row = c.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(payable),0) total FROM invoices "
                "WHERE merchant_id=? AND status='paid' AND livemode=1 "
                "AND paid_at>=? AND paid_at<?",
                (mid, day_start, day_start + 86_400_000)).fetchone()
            from datetime import datetime, timezone, timedelta
            label = datetime.fromtimestamp(
                day_start / 1000, timezone(timedelta(hours=7))).strftime("%d/%m")
            daily.append((label, row["total"], row["n"]))
        since30 = now - 30 * 86_400_000
        stats = c.execute(
            "SELECT SUM(status='paid') paid, "
            "SUM(status IN ('paid','expired','cancelled')) done, "
            "COALESCE(AVG(CASE WHEN status='paid' THEN payable END),0) avg_paid "
            "FROM invoices WHERE merchant_id=? AND livemode=1 AND created_at>=?",
            (mid, since30)).fetchone()
        paid_n = stats["paid"] or 0
        done_n = stats["done"] or 0
        conversion = round(100.0 * paid_n / done_n, 1) if done_n else 0.0
        return self._html(200, tpl.analytics_page(
            session, daily, conversion, int(stats["avg_paid"] or 0),
            services.device_uptime_percent(mid), paid_n, done_n))

    # ---------- API listener (aplikasi Android) ----------
    def _listener_api(self, path, method, raw):
        if path == "/v1/listener/pair" and method == "POST":
            pair_key = f"pair:{self._client_ip()}"
            pair_now = time.time()
            pair_hits = [t for t in _rate_hits.get(pair_key, [])
                         if pair_now - t < 300]
            pair_hits.append(pair_now)
            _rate_hits[pair_key] = pair_hits
            if len(pair_hits) > 20:
                raise ApiError(429, "rate_limited",
                               "Terlalu banyak percobaan pairing.")
            data = self._json_body(raw)
            c = db.conn()
            pair_code = data.get("code", "")
            # Surrogate tunggal dari JSON meledak saat binding SELECT di
            # bawah (UnicodeEncodeError -> 500); perlakukan sebagai kode
            # tidak valid biasa.
            if not isinstance(pair_code, str) \
                    or not services._encodable(pair_code):
                raise ApiError(400, "pair_code_invalid")
            row = c.execute("SELECT * FROM pair_codes WHERE code=?",
                            (pair_code,)).fetchone()
            if row is None or row["used_by"] or row["expires_at"] < db.now_ms():
                raise ApiError(400, "pair_code_invalid")
            device_id = uuid.uuid4().hex
            # Klaim kode secara atomik: dua permintaan pairing bersamaan
            # dengan kode sama tidak boleh sama-sama membuat perangkat.
            claim = c.execute(
                "UPDATE pair_codes SET used_by=? WHERE code=? "
                "AND used_by IS NULL AND expires_at>=?",
                (device_id, row["code"], db.now_ms()))
            if claim.rowcount != 1:
                c.rollback()
                raise ApiError(400, "pair_code_invalid")
            secret = secrets.token_bytes(32)
            dev_name = data.get("name", "Perangkat")
            if not isinstance(dev_name, str) or not dev_name:
                dev_name = "Perangkat"
            # Metadata perangkat dari APK dipotong ke batas wajar (bukan
            # ditolak — pairing tidak boleh gagal karenanya), agar teks
            # sampai batas body tidak tersimpan apa adanya. Surrogate
            # tunggal dibersihkan sekalian: tanpa itu INSERT di bawah
            # meledak UnicodeEncodeError -> 500 dan klaim kode pairing
            # menggantung dalam transaksi terbuka.
            dev_name = services._clean_text(dev_name)[:100]
            dev_hash = data.get("deviceHash")
            if not isinstance(dev_hash, str):
                dev_hash = None
            else:
                dev_hash = services._clean_text(dev_hash)[:128]
            app_version = data.get("appVersion")
            if not isinstance(app_version, str):
                app_version = None
            else:
                app_version = services._clean_text(app_version)[:32]
            c.execute(
                "INSERT INTO devices (id, merchant_id, name, secret, device_hash, "
                "app_version, paired_at, last_seen_at) VALUES (?,?,?,?,?,?,?,?)",
                (device_id, row["merchant_id"], dev_name,
                 secret, dev_hash, app_version,
                 db.now_ms(), db.now_ms()))
            c.commit()
            services.refresh_device_states(row["merchant_id"])
            return self._json(200, {
                "deviceId": device_id,
                "deviceSecret": security.b64url(secret),
                "config": services.merchant_config(row["merchant_id"]),
            })

        device = security.auth_device(self.headers, method, path, raw)
        c = db.conn()
        c.execute("UPDATE devices SET last_seen_at=? WHERE id=?",
                  (db.now_ms(), device["id"]))
        c.commit()
        services.refresh_device_states(device["merchant_id"])

        if path == "/v1/listener/events" and method == "POST":
            data = self._json_body(raw)
            events = data.get("events") or []
            # events bukan list / anggota bukan objek membuat pemrosesan
            # meledak menjadi 500; tolak sebagai 400 yang jelas.
            if not isinstance(events, list) \
                    or any(not isinstance(ev, dict) for ev in events):
                raise ApiError(400, "events_invalid")
            if len(events) > 50 or len(raw) > 49_152:
                raise ApiError(413, "batch_too_large")
            results = [services.process_event(device, ev) for ev in events]
            return self._json(200, {"results": results})

        if path == "/v1/listener/heartbeat" and method == "POST":
            c.execute("UPDATE devices SET last_heartbeat=? WHERE id=?",
                      (raw.decode("utf-8", "replace")[:2000], device["id"]))
            c.commit()
            return self._json(200, {
                "config": services.merchant_config(device["merchant_id"]),
                "sleeping": False})

        if path == "/v1/listener/check" and method == "POST":
            raw_amount = self._json_body(raw).get("amount")
            if isinstance(raw_amount, bool) or (
                    isinstance(raw_amount, float)
                    and not raw_amount.is_integer()):
                # int(100.9) akan memotong diam-diam menjadi 100.
                raise ApiError(400, "amount_invalid")
            try:
                amount = int(raw_amount or 0)
            except (TypeError, ValueError):
                raise ApiError(400, "amount_invalid")
            # Int raksasa (mis. 10^30) lolos int() tetapi meledak
            # menjadi OverflowError saat binding SQLite -> 500.
            # Nominal sah tidak pernah di luar 0..MAX_AMOUNT.
            if amount < 0 or amount > services.MAX_AMOUNT:
                raise ApiError(400, "amount_invalid")
            since = db.now_ms() - 30 * 24 * 3600 * 1000
            events = c.execute(
                "SELECT * FROM events WHERE merchant_id=? AND amount=? "
                "AND received_at>=? ORDER BY received_at DESC LIMIT 20",
                (device["merchant_id"], amount, since)).fetchall()
            payment = None
            for ev in events:
                if ev["invoice_id"]:
                    inv = c.execute("SELECT * FROM invoices WHERE id=?",
                                    (ev["invoice_id"],)).fetchone()
                    if inv:
                        payment = services.invoice_json(inv)
                        break
            return self._json(200, {
                "found": bool(events),
                "events": [{"id": e["id"], "pkg": e["pkg"], "amount": e["amount"],
                            "outcome": e["outcome"], "postedAt": e["posted_at"]}
                           for e in events],
                "payment": payment})

        if path == "/v1/listener/invoices" and method == "POST":
            data = self._json_body(raw)
            if isinstance(data.get("amount"), bool) or (
                    isinstance(data.get("amount"), float)
                    and not data["amount"].is_integer()):
                raise ApiError(400, "amount_invalid")
            try:
                amount = int(data.get("amount") or 0)
            except (TypeError, ValueError):
                raise ApiError(400, "amount_invalid")
            try:
                payment = services.create_invoice(
                    device["merchant_id"], amount,
                    data.get("description", ""), data.get("qrisId"))
            except ValueError as e:
                raise ApiError(400, str(e))
            return self._json(201, {"payment": payment})

        if path == "/v1/listener/invoices" and method == "GET":
            self._expire_invoices(device["merchant_id"])
            rows = c.execute(
                "SELECT * FROM invoices WHERE merchant_id=? "
                "ORDER BY created_at DESC LIMIT 50",
                (device["merchant_id"],)).fetchall()
            return self._json(200, {"payments": [services.invoice_json(r) for r in rows]})

        if path.startswith("/v1/listener/invoices/") and path.endswith("/mark-paid") \
                and method == "POST":
            invoice_id = path.split("/")[4]
            if not services.mark_invoice_paid(device["merchant_id"], invoice_id, None):
                raise ApiError(404, "invoice_not_found")
            return self._json(200, {"ok": True})

        raise ApiError(404, "not_found")

    # ---------- API merchant (POS/website, API key) ----------
    def _merchant_api(self, path, method, raw):
        merchant = security.auth_api_key(self.headers)
        # Rate limit per merchant, selaras API v2 (120 request/menit):
        # tanpa ini, satu key bisa membuat invoice tanpa batas dan
        # menghabiskan kode unik/DB (v1 tidak punya batas sama sekali).
        now = time.time()
        rl_key = f"v1:{merchant['id']}"
        hits = [t for t in _rate_hits.get(rl_key, []) if now - t < 60]
        hits.append(now)
        _rate_hits[rl_key] = hits
        if len(hits) > RATE_LIMIT:
            raise ApiError(429, "rate_limited",
                           "Terlalu banyak request. Batas 120 request/menit.")
        c = db.conn()
        if path == "/api/v1/invoices" and method == "POST":
            data = self._json_body(raw)
            if isinstance(data.get("amount"), bool) or (
                    isinstance(data.get("amount"), float)
                    and not data["amount"].is_integer()):
                raise ApiError(400, "amount_invalid")
            try:
                amount = int(data.get("amount") or 0)
            except (TypeError, ValueError):
                raise ApiError(400, "amount_invalid")
            try:
                payment = services.create_invoice(
                    merchant["id"], amount,
                    data.get("description", ""), data.get("qrisId"))
            except ValueError as e:
                raise ApiError(400, str(e))
            return self._json(201, {"payment": payment})
        if path == "/api/v1/invoices" and method == "GET":
            self._expire_invoices(merchant["id"])
            rows = c.execute(
                "SELECT * FROM invoices WHERE merchant_id=? "
                "ORDER BY created_at DESC LIMIT 50", (merchant["id"],)).fetchall()
            return self._json(200, {"payments": [services.invoice_json(r) for r in rows]})
        if path.startswith("/api/v1/invoices/") and method == "GET":
            self._expire_invoices(merchant["id"])
            row = c.execute("SELECT * FROM invoices WHERE id=? AND merchant_id=?",
                            (path.split("/")[4], merchant["id"])).fetchone()
            if row is None:
                raise ApiError(404, "invoice_not_found")
            return self._json(200, {"payment": services.invoice_json(row)})
        raise ApiError(404, "not_found")

    # ---------- REST API merchant v2 ----------
    def _problem(self, status, code, title, detail="", errors=None, extra=None):
        if self._lang() == "en":
            title = self._PROBLEM_TITLES_EN.get(code, title)
        body = {
            "type": f"https://qrislistener.local/problems/{code}",
            "title": title, "status": status, "detail": detail,
            "instance": self.path, "code": code,
        }
        if errors:
            body["errors"] = errors
        headers = {"X-Request-Id": uuid.uuid4().hex}
        headers.update(extra or {})
        self._send(status, json.dumps(body).encode(),
                   "application/problem+json", headers)

    _PROBLEM_TITLES_EN = {
        "unauthorized": "Unauthorized",
        "browser_not_allowed": "Browser requests are not allowed",
        "forbidden_scope": "Insufficient scope",
        "rate_limited": "Too many requests",
        "invalid_json": "Invalid JSON body",
        "validation_failed": "Validation failed",
        "idempotency_key_reused": "Idempotency-Key reused",
        "invoice_not_found": "Invoice not found",
        "invoice_not_pending": "Invoice is not pending",
        "test_mode_only": "Test mode only",
        "detection_offline": "No listener device online",
        "nmid_mismatch": "NMID mismatch",
        "not_found": "Endpoint not found",
    }

    def _lang(self) -> str:
        return "en" if self.headers.get("Accept-Language", "").lower().startswith("en") else "id"

    def _base_url(self) -> str:
        host = self.headers.get("Host", "")
        proto = self.headers.get("X-Forwarded-Proto", "")
        if proto not in ("http", "https"):
            proto = "http" if host.startswith(("127.", "localhost")) else "https"
        return f"{proto}://{host}"

    def _v2_auth(self):
        """Balikan (merchant, keyinfo) atau (None, None).

        keyinfo: {"scopes": set, "mode": "live"|"test",
                  "qris_ids": list|None, "rate_id": str, "key_id": str|None}

        Key dicari berdasarkan SHA-256-nya; plaintext tidak disimpan.
        Key tambahan yang sudah kedaluwarsa (expires_at lewat) ditolak.
        Key utama lama diterima selama tenggang 24 jam pasca buat-ulang.
        """
        key = self.headers.get("X-API-Key", "")
        if not key:
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                key = auth[len("Bearer "):].strip()
        if not key:
            return None, None
        c = db.conn()
        key_hash = db.hash_api_key(key)
        row = c.execute(
            "SELECT * FROM api_keys WHERE key_hash=? AND revoked=0",
            (key_hash,)).fetchone()
        if row:
            if row["expires_at"] and row["expires_at"] < db.now_ms():
                return None, None
            merchant = c.execute("SELECT * FROM merchants WHERE id=?",
                                 (row["merchant_id"],)).fetchone()
            if merchant is None:
                return None, None
            security.touch_key_used("key", row["id"])
            qris_ids = [q for q in (row["qris_ids"] or "").split(",") if q]
            return merchant, {
                "scopes": {s.strip() for s in row["scopes"].split(",") if s.strip()},
                "mode": row["mode"],
                "qris_ids": qris_ids or None,
                "rate_id": f"key:{row['id']}",
                "key_id": row["id"],
            }
        merchant = c.execute(
            "SELECT * FROM merchants WHERE api_key_hash=? "
            "OR (api_key_prev_hash=? AND api_key_prev_expires>?)",
            (key_hash, key_hash, db.now_ms())).fetchone()
        if merchant is None:
            return None, None
        security.touch_key_used("main", merchant["id"])
        return merchant, {"scopes": {"invoices:read", "invoices:write",
                                     "events:read"},
                          "mode": "live", "qris_ids": None,
                          "rate_id": f"main:{merchant['id']}",
                          "key_id": None}

    def _v2_rate_limit(self, rate_id):
        """Rate limit per API key (rate_id dari _v2_auth), bukan per
        merchant: satu integrasi yang berisik tidak melumpuhkan key
        lain milik merchant yang sama."""
        now = time.time()
        hits = [t for t in _rate_hits.get(rate_id, []) if now - t < 60]
        hits.append(now)
        _rate_hits[rate_id] = hits
        remaining = max(0, RATE_LIMIT - len(hits))
        headers = {
            "RateLimit-Limit": str(RATE_LIMIT),
            "RateLimit-Remaining": str(remaining),
            "RateLimit-Reset": str(int(hits[0] + 60 - now)) if hits else "60",
            "X-Request-Id": uuid.uuid4().hex,
        }
        return len(hits) <= RATE_LIMIT, headers

    def _v2_json(self, status, obj, headers):
        self._send(status, json.dumps(obj).encode(), "application/json", headers)

    def _resource(self, row):
        resource = services.invoice_resource(row)
        resource["pay_url"] = f"{self._base_url()}/pay/{resource['id']}"
        return resource

    def _merchant_api_v2(self, path, method, raw):
        if self.headers.get("Origin"):
            return self._problem(403, "browser_not_allowed",
                                 "Permintaan browser tidak diizinkan",
                                 "API key hanya untuk server-ke-server.")
        merchant, keyinfo = self._v2_auth()
        if merchant is None:
            return self._problem(401, "unauthorized", "Tidak terautentikasi",
                                 "Sertakan header X-API-Key atau Authorization: Bearer.")
        ok, rl = self._v2_rate_limit(keyinfo["rate_id"])
        if not ok:
            return self._problem(429, "rate_limited", "Terlalu banyak request",
                                 "Batas 120 request/menit per API key.",
                                 extra={**rl, "Retry-After": rl["RateLimit-Reset"]})
        scopes = keyinfo["scopes"]
        livemode = keyinfo["mode"] == "live"

        def need(scope):
            if scope not in scopes:
                self._problem(403, "forbidden_scope", "Scope tidak cukup",
                              f"Endpoint ini memerlukan scope {scope}.")
                return False
            return True

        c = db.conn()
        self._expire_invoices(merchant["id"])

        if path == "/api/v2/invoices" and method == "POST":
            if not need("invoices:write"):
                return
            create_key = f"{merchant['id']}:create"
            now_ts = time.time()
            chits = [t for t in _rate_hits.get(create_key, []) if now_ts - t < 60]
            chits.append(now_ts)
            _rate_hits[create_key] = chits
            if len(chits) > RATE_LIMIT:
                return self._problem(429, "rate_limited", "Terlalu banyak request",
                                     "Batas 120 pembuatan invoice/menit per akun.",
                                     extra={**rl, "Retry-After": "60"})
            try:
                data = json.loads(raw.decode() or "{}")
            except Exception:
                return self._problem(400, "invalid_json", "Body bukan JSON valid")
            if not isinstance(data, dict):
                return self._problem(400, "invalid_json", "Body bukan JSON valid")
            errors = []
            amount = data.get("amount")
            if not isinstance(amount, int) or isinstance(amount, bool) \
                    or amount <= 0 or amount > services.MAX_AMOUNT:
                errors.append({"field": "amount",
                               "message": "Wajib bilangan bulat positif (rupiah), "
                                          f"maksimal {services.MAX_AMOUNT}."})
            desc = data.get("description", "")
            if not isinstance(desc, str) or len(desc) > 255:
                errors.append({"field": "description",
                               "message": "Maksimal 255 karakter."})
            ref = data.get("reference_id", "")
            if not isinstance(ref, str) or len(ref) > 255:
                errors.append({"field": "reference_id",
                               "message": "Maksimal 255 karakter."})
            exp_min = data.get("expires_in_minutes")
            if exp_min is not None and (not isinstance(exp_min, int)
                                        or isinstance(exp_min, bool)
                                        or not 1 <= exp_min <= 1440):
                errors.append({"field": "expires_in_minutes",
                               "message": "Bilangan bulat 1–1440."})
            if data.get("qris_id") is not None \
                    and not isinstance(data.get("qris_id"), str):
                errors.append({"field": "qris_id",
                               "message": "Harus berupa string."})
            if data.get("expected_nmid") is not None \
                    and not isinstance(data.get("expected_nmid"), str):
                errors.append({"field": "expected_nmid",
                               "message": "Harus berupa string."})
            # OpenAPI menyatakan boolean; tanpa cek tipe, bool("false")
            # bernilai True sehingga klien yang salah tipe diam-diam
            # mengaktifkan require_detection.
            req_det = data.get("require_detection")
            if req_det is not None and not isinstance(req_det, bool):
                errors.append({"field": "require_detection",
                               "message": "Harus boolean (true/false)."})
            if errors:
                return self._problem(422, "validation_failed", "Validasi gagal",
                                     errors=errors)
            idem_key = self.headers.get("Idempotency-Key", "")[:255]
            req_hash = hashlib.sha256(raw).hexdigest()
            # Request ber-Idempotency-Key diserialkan (cek -> buat ->
            # simpan respons) agar request bersamaan dengan kunci sama
            # menunggu lalu menerima replay, bukan membuat invoice
            # ganda. Tanpa kunci, jalur biasa tanpa lock.
            with _idem_lock if idem_key else contextlib.nullcontext():
                if idem_key:
                    prev = c.execute(
                        "SELECT * FROM idempotency_keys WHERE merchant_id=? AND key=?",
                        (merchant["id"], idem_key)).fetchone()
                    if prev:
                        if prev["request_hash"] != req_hash:
                            return self._problem(
                                422, "idempotency_key_reused",
                                "Idempotency-Key dipakai ulang",
                                "Kunci yang sama dipakai dengan body berbeda.")
                        return self._send(
                            prev["response_status"], prev["response_body"].encode(),
                            "application/json",
                            {**rl, "Idempotency-Replayed": "true"})
                try:
                    created = services.create_invoice(
                        merchant["id"], amount, desc, data.get("qris_id"),
                        reference_id=ref, expires_minutes=exp_min,
                        livemode=livemode,
                        require_detection=req_det is True,
                        expected_nmid=data.get("expected_nmid"),
                        allowed_qris_ids=keyinfo["qris_ids"])
                except ValueError as e:
                    code = str(e)
                    status = 409 if code in ("detection_offline", "nmid_mismatch") else 422
                    return self._problem(status, code, "Invoice tidak bisa dibuat")
                row = c.execute("SELECT * FROM invoices WHERE id=?",
                                (created["id"],)).fetchone()
                resource = self._resource(row)
                body = json.dumps(resource)
                if idem_key:
                    c.execute(
                        "INSERT OR IGNORE INTO idempotency_keys "
                        "(merchant_id, key, request_hash, response_status, "
                        "response_body, created_at) VALUES (?,?,?,?,?,?)",
                        (merchant["id"], idem_key, req_hash, 201, body, db.now_ms()))
                    c.commit()
                return self._send(201, body.encode(), "application/json",
                                  {**rl, "Location": f"/api/v2/invoices/{resource['id']}"})

        if path == "/api/v2/invoices" and method == "GET":
            if not need("invoices:read"):
                return
            qs = parse_qs(urlparse(self.path).query)
            try:
                limit = min(100, max(1, int(qs.get("limit", ["20"])[0])))
            except ValueError:
                return self._problem(422, "validation_failed", "Validasi gagal",
                                     errors=[{"field": "limit",
                                              "message": "Harus bilangan bulat."}])
            status_filter = qs.get("status", [None])[0]
            if status_filter and status_filter not in (
                    "pending", "paid", "expired", "cancelled"):
                return self._problem(422, "validation_failed", "Validasi gagal",
                                     errors=[{"field": "status",
                                              "message": "Status tidak dikenal."}])
            cursor = qs.get("cursor", [None])[0]
            where = "merchant_id=? AND livemode=?"
            params: list = [merchant["id"], 1 if livemode else 0]
            if status_filter:
                where += " AND status=?"
                params.append(status_filter)
            ref_filter = qs.get("reference_id", [None])[0]
            if ref_filter:
                where += " AND reference_id=?"
                params.append(ref_filter)
            if keyinfo["qris_ids"]:
                marks = ",".join("?" * len(keyinfo["qris_ids"]))
                where += f" AND qris_id IN ({marks})"
                params += keyinfo["qris_ids"]
            if cursor:
                try:
                    c_created, c_id = base64.urlsafe_b64decode(
                        cursor.encode()).decode().split("|", 1)
                    # Kursor hasil rekayasa dengan created_at raksasa
                    # lolos int() tetapi meledak menjadi OverflowError
                    # saat binding SQLite -> 500, bukan 422. Kursor sah
                    # selalu membawa created_at invoice nyata (<= kini).
                    c_ts = int(c_created)
                    if not 0 <= c_ts <= db.now_ms() + 7 * 24 * 3600 * 1000:
                        raise ValueError("cursor ts out of range")
                    where += " AND (created_at<? OR (created_at=? AND id<?))"
                    params += [c_ts, c_ts, c_id]
                except Exception:
                    return self._problem(422, "validation_failed", "Validasi gagal",
                                         errors=[{"field": "cursor",
                                                  "message": "Kursor tidak valid."}])
            rows = c.execute(
                f"SELECT * FROM invoices WHERE {where} "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                (*params, limit + 1)).fetchall()
            has_more = len(rows) > limit
            rows = rows[:limit]
            next_cursor = None
            if has_more and rows:
                last = rows[-1]
                next_cursor = base64.urlsafe_b64encode(
                    f"{last['created_at']}|{last['id']}".encode()).decode()
            return self._v2_json(200, {
                "data": [self._resource(r) for r in rows],
                "pagination": {"next_cursor": next_cursor, "has_more": has_more},
            }, rl)

        if path == "/api/v2/events" and method == "GET":
            if not need("events:read"):
                return
            qs = parse_qs(urlparse(self.path).query)
            try:
                limit = min(100, max(1, int(qs.get("limit", ["100"])[0])))
                wait = min(30, max(0, int(qs.get("wait", ["0"])[0])))
            except ValueError:
                return self._problem(422, "validation_failed", "Validasi gagal",
                                     errors=[{"field": "wait/limit",
                                              "message": "Harus bilangan bulat."}])
            # Deduplikasi + batasi daftar tipe: tanpa ini, query string
            # berisi ribuan tipe (atau duplikat tipe sah) menjadi klausa
            # IN raksasa di setiap polling long-poll. Tipe sah hanya 6;
            # batas 20 memberi ruang untuk tipe baru tanpa membuka celah.
            types = list(dict.fromkeys(
                t.strip() for t in qs.get("types", [""])[0].split(",")
                if t.strip()))
            if len(types) > 20:
                return self._problem(
                    422, "validation_failed", "Validasi gagal",
                    errors=[{"field": "types",
                             "message": "Maksimal 20 tipe event."}])
            after = qs.get("after", [None])[0]
            after_row = None
            if after:
                after_row = c.execute(
                    "SELECT * FROM api_events WHERE id=? AND merchant_id=?",
                    (after, merchant["id"])).fetchone()
                if after_row is None:
                    return self._problem(422, "validation_failed", "Validasi gagal",
                                         errors=[{"field": "after",
                                                  "message": "Kursor event tidak dikenal."}])

            def fetch_events():
                where = "merchant_id=? AND livemode=?"
                params: list = [merchant["id"], 1 if livemode else 0]
                if types:
                    marks = ",".join("?" * len(types))
                    where += f" AND type IN ({marks})"
                    params += types
                if after_row is not None:
                    where += " AND (created_at>? OR (created_at=? AND id>?))"
                    params += [after_row["created_at"], after_row["created_at"],
                               after_row["id"]]
                # Key terbatas per-QRIS: ambil lebih banyak baris karena
                # sebagian akan tersaring di bawah.
                fetch_limit = min(500, limit * 5) if keyinfo["qris_ids"] else limit
                fetched = c.execute(
                    f"SELECT * FROM api_events WHERE {where} "
                    "ORDER BY created_at ASC, id ASC LIMIT ?",
                    (*params, fetch_limit)).fetchall()
                next_id = fetched[-1]["id"] if fetched else after
                if not keyinfo["qris_ids"]:
                    return fetched, next_id
                # Key terbatas per-QRIS hanya boleh melihat event yang
                # invoice-nya memakai QRIS dalam daftarnya. Event tanpa
                # invoice (device.*, payment.unmatched) disembunyikan
                # untuk key terbatas: bukan milik QRIS mana pun.
                allowed = set(keyinfo["qris_ids"])
                qris_of: dict = {}
                kept = []
                # Kursor berikut = baris terakhir yang benar-benar
                # diperiksa, bukan terakhir yang diambil: bila loop
                # berhenti lebih awal (kept mencapai limit), baris
                # sesudahnya belum diperiksa dan tidak boleh terlewati.
                examined_id = after
                for r in fetched:
                    examined_id = r["id"]
                    try:
                        inv_id = (json.loads(r["data"]).get("data") or {}) \
                            .get("invoice", {}).get("id")
                    except Exception:
                        inv_id = None
                    if not inv_id:
                        continue
                    if inv_id not in qris_of:
                        inv = c.execute(
                            "SELECT qris_id FROM invoices WHERE id=? "
                            "AND merchant_id=?",
                            (inv_id, merchant["id"])).fetchone()
                        qris_of[inv_id] = inv["qris_id"] if inv else None
                    if qris_of[inv_id] in allowed:
                        kept.append(r)
                        if len(kept) >= limit:
                            break
                return kept, examined_id

            rows, next_id = fetch_events()
            if not rows and wait:
                poll_key = f"{merchant['id']}:poll"
                active = _poll_counts.get(poll_key, 0)
                if active < 5:
                    _poll_counts[poll_key] = active + 1
                    try:
                        deadline = time.time() + wait
                        while time.time() < deadline:
                            time.sleep(1)
                            rows, next_id = fetch_events()
                            if rows:
                                break
                    finally:
                        sisa = max(0, _poll_counts.get(poll_key, 1) - 1)
                        if sisa:
                            _poll_counts[poll_key] = sisa
                        else:
                            _poll_counts.pop(poll_key, None)
            events = [json.loads(r["data"]) for r in rows]
            return self._v2_json(200, {
                "events": events,
                "next": next_id,
            }, rl)

        if path == "/api/v2/qris" and method == "GET":
            if not need("invoices:read"):
                return
            rows = c.execute(
                "SELECT * FROM qris_accounts WHERE merchant_id=? "
                "ORDER BY created_at", (merchant["id"],)).fetchall()
            if livemode:
                rows = [r for r in rows if r["usable"]]
            if keyinfo["qris_ids"]:
                rows = [r for r in rows if r["id"] in keyinfo["qris_ids"]]
            return self._v2_json(200, {"data": [
                {"id": r["id"], "label": r["label"], "provider": r["provider"],
                 "nmid": r["nmid"] or "", "usable": bool(r["usable"])}
                for r in rows]}, rl)

        if path == "/api/v2/devices" and method == "GET":
            if not need("invoices:read"):
                return
            services.refresh_device_states(merchant["id"])
            rows = c.execute(
                "SELECT * FROM devices WHERE merchant_id=? AND revoked=0 "
                "ORDER BY paired_at", (merchant["id"],)).fetchall()
            return self._v2_json(200, {"data": [
                {"id": r["id"], "name": r["name"],
                 "app_version": r["app_version"],
                 "online": services.device_online(r),
                 "last_seen_at": services._iso(r["last_seen_at"])}
                for r in rows]}, rl)

        parts = path.split("/")
        if len(parts) == 5 and parts[3] == "invoices" and method == "GET":
            if not need("invoices:read"):
                return
            row = c.execute(
                "SELECT * FROM invoices WHERE id=? AND merchant_id=? AND livemode=?",
                (parts[4], merchant["id"], 1 if livemode else 0)).fetchone()
            if row is None or (keyinfo["qris_ids"] and row["qris_id"]
                               and row["qris_id"] not in keyinfo["qris_ids"]):
                return self._problem(404, "invoice_not_found", "Invoice tidak ditemukan")
            resource = self._resource(row)
            etag = '"' + hashlib.sha256(
                json.dumps(resource, sort_keys=True).encode()).hexdigest()[:32] + '"'
            if self.headers.get("If-None-Match") == etag:
                return self._send(304, b"", "application/json", {**rl, "ETag": etag})
            return self._v2_json(200, resource, {**rl, "ETag": etag})

        if len(parts) == 6 and parts[3] == "invoices" and parts[5] == "cancel" \
                and method == "POST":
            if not need("invoices:write"):
                return
            row = c.execute(
                "SELECT * FROM invoices WHERE id=? AND merchant_id=? AND livemode=?",
                (parts[4], merchant["id"], 1 if livemode else 0)).fetchone()
            if row is None or (keyinfo["qris_ids"] and row["qris_id"]
                               and row["qris_id"] not in keyinfo["qris_ids"]):
                return self._problem(404, "invoice_not_found", "Invoice tidak ditemukan")
            if not services.cancel_invoice(merchant["id"], parts[4]):
                return self._problem(409, "invoice_not_pending",
                                     "Invoice tidak bisa dibatalkan",
                                     "Hanya invoice pending yang bisa dibatalkan.")
            row = c.execute("SELECT * FROM invoices WHERE id=?",
                            (parts[4],)).fetchone()
            return self._v2_json(200, self._resource(row), rl)

        if len(parts) == 6 and parts[3] == "invoices" and parts[5] == "simulate" \
                and method == "POST":
            if not need("invoices:write"):
                return
            if livemode:
                return self._problem(403, "test_mode_only", "Khusus mode uji",
                                     "Simulasi hanya untuk API key mode uji.")
            result = services.simulate_invoice(merchant["id"], parts[4])
            if result == "not_found":
                return self._problem(404, "invoice_not_found", "Invoice tidak ditemukan")
            if result == "not_test":
                return self._problem(403, "test_mode_only", "Khusus mode uji")
            if result == "not_pending":
                return self._problem(409, "invoice_not_pending",
                                     "Invoice tidak bisa disimulasikan",
                                     "Hanya invoice pending yang bisa disimulasikan.")
            row = c.execute("SELECT * FROM invoices WHERE id=?",
                            (parts[4],)).fetchone()
            return self._v2_json(200, self._resource(row), rl)

        return self._problem(404, "not_found", "Endpoint tidak ditemukan")

    # Tiap bagian Pengaturan adalah halaman sendiri; nama "card" pada
    # flash lama dipetakan ke path halaman bagiannya.
    _SETTINGS_SECTION_PATHS = {
        "profil": "/settings/profil",
        "api-key": "/settings/api-key",
        "api-keys": "/settings/api-keys",
        "webhook": "/settings/webhook",
        "akun": "/settings/akun",
    }

    def _settings_index(self, session):
        # Flash sengaja TIDAK diambil di indeks: tautan lama
        # /settings#<bagian> mendarat di sini lalu dialihkan JS ke
        # halaman bagiannya, dan flash harus tetap tampil di sana.
        return self._html(200, tpl.settings_index_page(session))

    def _settings_section(self, session, mid, section):
        c = db.conn()
        merchant = c.execute("SELECT * FROM merchants WHERE id=?", (mid,)).fetchone()
        api_keys = c.execute(
            "SELECT * FROM api_keys WHERE merchant_id=? ORDER BY created_at DESC",
            (mid,)).fetchall()
        endpoints = c.execute(
            "SELECT * FROM webhook_endpoints WHERE merchant_id=? "
            "ORDER BY created_at", (mid,)).fetchall()
        qris_list = c.execute(
            "SELECT * FROM qris_accounts WHERE merchant_id=? ORDER BY created_at",
            (mid,)).fetchall()
        # Flash dari POST sebelumnya (PRG) hanya tampil sekali, dan
        # hanya di halaman bagian asal aksi — flash tidak hilang bila
        # pengguna mendarat di halaman lain lebih dulu.
        flash = _settings_flash.get(session["token"], {})
        if flash.get("card", "profil") == section:
            flash = _settings_flash.pop(session["token"], {})
        else:
            flash = {}
        return self._html(200, tpl.settings_section_page(
            session, merchant, section,
            ok=flash.get("ok", ""), error=flash.get("error", ""),
            api_keys=api_keys, endpoints=endpoints, qris_list=qris_list,
            new_key=flash.get("new_key", ""),
            new_secret=flash.get("new_secret", "")))

    def _settings_redirect(self, session, anchor="profil", ok="", error="",
                           new_key="", new_secret=""):
        """Simpan flash lalu redirect ke halaman bagian (pola PRG):
        refresh halaman tidak mengulang POST."""
        _settings_flash[session["token"]] = {
            "ok": ok, "error": error, "card": anchor,
            "new_key": new_key, "new_secret": new_secret,
            "ts": time.time()}
        return self._redirect(
            self._SETTINGS_SECTION_PATHS.get(anchor, "/settings"))

    # ---------- dashboard ----------
    def _dashboard(self, path, method, raw):
        c = db.conn()
        if path == "/" and method == "GET":
            session, _ = self._session()
            if session:
                return self._redirect("/dashboard")
            return self._html(200, tpl.landing_page(
                allow_register=registration_open()))

        if path == "/contact" and method == "GET":
            # Banner sukses hanya dari flash server-side sekali-tampil
            # (token acak lewat cookie), tidak bisa dipalsukan via URL.
            ok = ""
            extra = None
            for part in self.headers.get("Cookie", "").split(";"):
                part = part.strip()
                if part.startswith("contact_flash="):
                    token = part[len("contact_flash="):]
                    if _contact_flash.pop(token, None) is not None:
                        ok = ("Pesan terkirim. Terima kasih — kami balas "
                              "ke email Anda.")
                    extra = {"Set-Cookie":
                             "contact_flash=; HttpOnly; Path=/contact; "
                             f"SameSite=Lax; Max-Age=0{self._secure_flag()}"}
            return self._html(200, tpl.contact_page(
                ok=ok, allow_register=registration_open()), extra)

        if path == "/contact" and method == "POST":
            form = self._form(raw)
            name = (form.get("name") or "").strip()[:100]
            email = (form.get("email") or "").strip()[:150]
            message = (form.get("message") or "").strip()[:2000]
            key = f"contact:{self._client_ip()}"
            if _rate_limited(key):
                return self._html(429, tpl.contact_page(
                    error="Terlalu banyak pesan. Coba lagi nanti.",
                    name=name, email=email, message=message,
                    allow_register=registration_open()))
            # Validasi dulu, catat hit sesudahnya: kiriman tidak valid
            # tidak boleh membakar kuota rate-limit. Regex email sama
            # dengan register agar pesan selalu bisa dibalas.
            if not name or not message or not re.fullmatch(
                    r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                return self._html(400, tpl.contact_page(
                    error="Isi nama, email yang valid, dan pesan Anda.",
                    name=name, email=email, message=message,
                    allow_register=registration_open()))
            _login_attempts.setdefault(key, []).append(time.time())
            c.execute("INSERT INTO contact_messages (name,email,message,"
                      "created_at) VALUES (?,?,?,?)",
                      (name, email, message, db.now_ms()))
            c.commit()
            token = secrets.token_urlsafe(16)
            _contact_flash[token] = time.time()
            cookie = (f"contact_flash={token}; HttpOnly; Path=/contact; "
                      f"SameSite=Lax; Max-Age=300{self._secure_flag()}")
            return self._redirect("/contact", {"Set-Cookie": cookie})

        if path == "/login" and method == "GET":
            session, _ = self._session()
            if session:
                return self._redirect("/dashboard")
            return self._html(200, tpl.login_page(allow_register=registration_open()))

        if path == "/login" and method == "POST":
            form = self._form(raw)
            # Normalisasi email sekali: kunci rate limit dan pencarian akun
            # harus memakai bentuk yang sama, kalau tidak batas percobaan
            # bisa dilewati dengan variasi huruf besar/kecil atau spasi,
            # dan pengguna yang mengetik spasi di awal/akhir gagal masuk.
            email = form.get("email", "").strip().lower()
            key = f"{self._client_ip()}:{email}"
            if _rate_limited(key):
                return self._html(429, tpl.login_page(
                    "Terlalu banyak percobaan. Coba lagi nanti.",
                    allow_register=registration_open(), email=email))
            merchant = c.execute("SELECT * FROM merchants WHERE email=?",
                                 (email,)).fetchone()
            if merchant is None:
                security.verify_password_dummy(form.get("password", ""))
                _login_attempts.setdefault(key, []).append(time.time())
                return self._html(401, tpl.login_page(
                    "Email atau password salah.",
                    allow_register=registration_open(), email=email))
            if not security.verify_password(
                    form.get("password", ""), merchant["password_hash"]):
                _login_attempts.setdefault(key, []).append(time.time())
                return self._html(401, tpl.login_page(
                    "Email atau password salah.",
                    allow_register=registration_open(), email=email))
            token, _ = security.create_session(merchant["id"])
            cookie = (f"session={token}; HttpOnly; Path=/; SameSite=Lax; "
                      f"Max-Age={security.SESSION_TTL}{self._secure_flag()}")
            return self._redirect("/dashboard", {"Set-Cookie": cookie})

        if path == "/register" and method == "GET":
            if not registration_open():
                raise ApiError(403, "registration_closed", "Pendaftaran ditutup oleh admin instance.")
            return self._html(200, tpl.register_page(
                allow_register=registration_open()))

        if path == "/register" and method == "POST":
            if not registration_open():
                raise ApiError(403, "registration_closed")
            # Batasi pendaftaran per IP: tiap percobaan menjalankan
            # PBKDF2 600k iterasi, tanpa batas bisa dipakai menguras CPU.
            reg_key = f"reg:{self._client_ip()}"
            reg_now = time.time()
            reg_hits = [t for t in _rate_hits.get(reg_key, [])
                        if reg_now - t < 300]
            reg_hits.append(reg_now)
            _rate_hits[reg_key] = reg_hits
            if len(reg_hits) > 10:
                return self._html(429, tpl.register_page(
                    "Terlalu banyak percobaan pendaftaran. Coba lagi nanti.",
                    allow_register=registration_open()))
            form = self._form(raw)
            email = form.get("email", "").lower().strip()
            name = (form.get("name") or "").strip()[:100] or "Toko Saya"
            # Validasi format email di server: atribut type=email di form
            # hanya berlaku di browser, POST langsung bisa membuat akun
            # dengan email kosong/tidak valid yang tak bisa dipakai login
            # ulang secara wajar.
            if len(email) > 150 or not re.fullmatch(
                    r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                return self._html(400, tpl.register_page(
                    "Format email tidak valid. Periksa kembali alamat email Anda.",
                    name=name, email=email,
                    allow_register=registration_open()))
            if len(form.get("password", "")) < 8:
                return self._html(400, tpl.register_page(
                    "Password minimal 8 karakter.", name=name, email=email,
                    allow_register=registration_open()))
            # Batas atas longgar untuk kata sandi BARU saja: login tidak
            # dibatasi, jadi akun lama berkata sandi panjang tidak terkunci.
            if len(form.get("password", "")) > 256:
                return self._html(400, tpl.register_page(
                    "Password maksimal 256 karakter.", name=name, email=email,
                    allow_register=registration_open()))
            if c.execute("SELECT 1 FROM merchants WHERE email=?", (email,)).fetchone():
                # Pesan generik: tidak mengonfirmasi email mana yang
                # punya akun (anti-enumerasi), tapi tetap mengarahkan
                # pengguna sah yang lupa sudah pernah daftar.
                return self._html(400, tpl.register_page(
                    "Pendaftaran tidak bisa dilanjutkan dengan email ini. "
                    "Bila Anda sudah punya akun, silakan masuk.",
                    name=name, email=email,
                    allow_register=registration_open()))
            merchant_id = uuid.uuid4().hex
            main_key = security.new_api_key()
            main_prefix, main_last4 = db.api_key_parts(main_key)
            c.execute(
                "INSERT INTO merchants (id, name, email, password_hash, api_key, "
                "api_key_hash, api_key_prefix, api_key_last4, "
                "webhook_secret, brand_color, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (merchant_id, name, email,
                 security.hash_password(form["password"]),
                 "hashed:" + merchant_id, db.hash_api_key(main_key),
                 main_prefix, main_last4,
                 secrets.token_urlsafe(24), "#1d4ed8", db.now_ms()))
            c.commit()
            token, _ = security.create_session(merchant_id)
            cookie = (f"session={token}; HttpOnly; Path=/; SameSite=Lax; "
                      f"Max-Age={security.SESSION_TTL}{self._secure_flag()}")
            # API key utama hanya disimpan sebagai hash, jadi plaintext
            # ditampilkan SEKALI lewat flash di Pengaturan; merchant
            # baru diarahkan ke sana untuk menyimpannya.
            _settings_flash[token] = {
                "ok": "Selamat datang! Simpan API key utama Anda di bawah "
                      "ini — key hanya ditampilkan sekali.",
                "error": "", "card": "api-key", "new_key": main_key,
                "new_secret": "", "ts": time.time()}
            return self._redirect("/settings/api-key", {"Set-Cookie": cookie})

        if path == "/logout" and method == "POST":
            session, token = self._session()
            if session:
                self._check_csrf(session, self._form(raw))
            if token:
                security.delete_session(token)
            return self._redirect("/login", {"Set-Cookie":
                f"session=; HttpOnly; Path=/; SameSite=Lax; Max-Age=0{self._secure_flag()}"})

        session, _ = self._session()
        if session is None:
            # Path dashboard yang dikenal tetap diarahkan ke login;
            # path yang memang tidak ada adalah 404 publik yang layak
            # untuk pengunjung (bukan lemparan ke halaman login).
            if _is_dashboard_path(path):
                return self._redirect("/login")
            return self._html(404, tpl.not_found_page(
                allow_register=registration_open()))
        mid = session["merchant_id"]
        self._expire_invoices(mid)

        if path == "/dashboard" and method == "GET":
            start_today = db.day_start_wib_ms()
            # Hanya invoice live: pembayaran mode uji (simulate) bukan
            # uang nyata dan tidak boleh menggelembungkan kartu statistik
            # (selaras dengan Analitik yang memfilter livemode=1).
            paid = c.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(payable),0) total FROM invoices "
                "WHERE merchant_id=? AND status='paid' AND livemode=1 "
                "AND paid_at>=?",
                (mid, start_today)).fetchone()
            stats = {
                "paid_today": paid["total"], "paid_count": paid["n"],
                "pending": c.execute(
                    "SELECT COUNT(*) n FROM invoices WHERE merchant_id=? "
                    "AND status='pending' AND livemode=1",
                    (mid,)).fetchone()["n"],
                "devices": c.execute(
                    "SELECT COUNT(*) n FROM devices WHERE merchant_id=? "
                    "AND revoked=0", (mid,)).fetchone()["n"],
                "devices_online": c.execute(
                    "SELECT COUNT(*) n FROM devices WHERE merchant_id=? "
                    "AND revoked=0 AND last_seen_at>=?",
                    (mid, db.now_ms()
                     - services.DEVICE_ONLINE_WINDOW * 1000)).fetchone()["n"],
                "has_qris": bool(c.execute(
                    "SELECT 1 FROM qris_accounts WHERE merchant_id=?",
                    (mid,)).fetchone()),
                "has_device": bool(c.execute(
                    "SELECT 1 FROM devices WHERE merchant_id=? AND revoked=0",
                    (mid,)).fetchone()),
                "has_invoice": bool(c.execute(
                    "SELECT 1 FROM invoices WHERE merchant_id=?",
                    (mid,)).fetchone()),
            }
            invoices = c.execute(
                "SELECT * FROM invoices WHERE merchant_id=? ORDER BY created_at "
                "DESC LIMIT 10", (mid,)).fetchall()
            events = c.execute(
                "SELECT * FROM events WHERE merchant_id=? ORDER BY received_at "
                "DESC LIMIT 10", (mid,)).fetchall()
            return self._html(200, tpl.dashboard_page(session, stats, invoices, events))

        if path == "/invoices" and method == "GET":
            rows = c.execute(
                "SELECT * FROM invoices WHERE merchant_id=? ORDER BY created_at "
                "DESC LIMIT 100", (mid,)).fetchall()
            if parse_qs(urlparse(self.path).query).get("format") == ["json"]:
                return self._json(200, {"invoices": [
                    {"id": r["id"], "status": r["status"], "paid_at": r["paid_at"]}
                    for r in rows]})
            return self._html(200, tpl.invoices_page(session, rows))

        if path == "/invoices/export.csv" and method == "GET":
            import csv as _csv
            import io as _io
            rows = c.execute(
                "SELECT * FROM invoices WHERE merchant_id=? ORDER BY created_at",
                (mid,)).fetchall()

            def _cell(v):
                s = "" if v is None else str(v)
                # Cegah formula injection saat CSV dibuka di spreadsheet.
                if s[:1] in ("=", "+", "-", "@", "\t", "\r"):
                    s = "'" + s
                return s

            buf = _io.StringIO()
            writer = _csv.writer(buf, lineterminator="\n")
            writer.writerow(["id", "reference_id", "description", "amount",
                             "unique_code", "payable", "status", "livemode",
                             "created_at", "expires_at", "paid_at"])
            for r in rows:
                writer.writerow([
                    r["id"], _cell(r["reference_id"]), _cell(r["description"]),
                    r["amount"], r["unique_code"], r["payable"], r["status"],
                    r["livemode"], services._iso(r["created_at"]),
                    services._iso(r["expires_at"]), services._iso(r["paid_at"])])
            return self._send(200, buf.getvalue().encode(), "text/csv",
                              {"Content-Disposition":
                               "attachment; filename=invoices.csv"})

        if path == "/invoices/new" and method == "GET":
            qris_list = c.execute(
                "SELECT * FROM qris_accounts WHERE merchant_id=? AND usable=1",
                (mid,)).fetchall()
            return self._html(200, tpl.invoice_new_page(session, qris_list))

        if path == "/invoices" and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            raw_amount = (form.get("amount") or "").strip()
            try:
                # Samakan dengan link bayar: "50.000" tanpa JS tetap terbaca.
                amount = int(re.sub(r"[.\s]", "", raw_amount) or 0)
            except ValueError:
                amount = 0
            if amount <= 0:
                qris_list = c.execute(
                    "SELECT * FROM qris_accounts WHERE merchant_id=? AND usable=1",
                    (mid,)).fetchall()
                return self._html(400, tpl.invoice_new_page(
                    session, qris_list, "Nominal harus berupa angka lebih dari 0.",
                    amount=raw_amount,
                    description=form.get("description", ""),
                    qris_id=form.get("qris_id", "")))
            try:
                payment = services.create_invoice(
                    mid, amount, form.get("description", ""),
                    form.get("qris_id") or None)
            except ValueError as e:
                qris_list = c.execute(
                    "SELECT * FROM qris_accounts WHERE merchant_id=? AND usable=1",
                    (mid,)).fetchall()
                pesan = {
                    "amount_invalid":
                        "Nominal harus berupa angka lebih dari 0 "
                        "(maksimal Rp999.999.999.999.999).",
                    "qris_not_found":
                        "Akun QRIS yang dipilih tidak ditemukan. Pilih QRIS "
                        "lain atau tambahkan QRIS dulu di menu QRIS.",
                    "nmid_mismatch":
                        "NMID QRIS yang dipilih tidak cocok.",
                    "detection_offline":
                        "HP listener sedang offline. Nyalakan aplikasi "
                        "listener di HP, lalu coba lagi.",
                    "unique_code_exhausted":
                        "Kode unik untuk nominal ini sedang habis dipakai "
                        "tagihan lain. Tunggu tagihan lama kedaluwarsa atau "
                        "ubah nominalnya sedikit.",
                    "description_invalid":
                        "Keterangan maksimal 255 karakter. "
                        "Persingkat keterangannya, lalu coba lagi.",
                    "reference_invalid":
                        "ID referensi maksimal 255 karakter. "
                        "Persingkat ID referensinya, lalu coba lagi.",
                }.get(str(e), "Tagihan tidak bisa dibuat saat ini. "
                              "Coba lagi sebentar lagi.")
                return self._html(400, tpl.invoice_new_page(
                    session, qris_list, pesan, amount=raw_amount,
                    description=form.get("description", ""),
                    qris_id=form.get("qris_id", "")))
            return self._redirect(f"/invoices/{payment['id']}")

        if path.startswith("/invoices/") and method == "GET":
            row = c.execute("SELECT * FROM invoices WHERE id=? AND merchant_id=?",
                            (path.split("/")[2], mid)).fetchone()
            if row is None:
                raise ApiError(404, "invoice_not_found", "Tagihan tidak ditemukan.")
            if parse_qs(urlparse(self.path).query).get("format") == ["json"]:
                return self._json(200, {"id": row["id"], "status": row["status"],
                                        "paid_at": row["paid_at"]})
            return self._html(200, tpl.invoice_detail_page(
                session, services.invoice_json(row)))

        if path.startswith("/invoices/") and path.endswith("/mark-paid") and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            services.mark_invoice_paid(mid, path.split("/")[2], None)
            return self._redirect(f"/invoices/{path.split('/')[2]}")

        if path == "/qris" and method == "GET":
            rows = c.execute(
                "SELECT * FROM qris_accounts WHERE merchant_id=? ORDER BY created_at",
                (mid,)).fetchall()
            return self._html(200, tpl.qris_page(session, rows))

        if path == "/qris" and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            label = (form.get("label") or "").strip() or "QRIS"
            provider = (form.get("provider") or "").strip()
            nmid = (form.get("nmid") or "").strip()
            # Label/provider/NMID tampil di dashboard, API, dan tagihan;
            # batasi panjangnya agar teks raksasa tidak tersimpan apa
            # adanya (batas body 64 KB bukan batas yang masuk akal).
            for value, limit, field_label in (
                    (label, 100, "Label"), (provider, 50, "Provider"),
                    (nmid, 32, "NMID")):
                if len(value) > limit:
                    rows = c.execute(
                        "SELECT * FROM qris_accounts WHERE merchant_id=?",
                        (mid,)).fetchall()
                    return self._html(400, tpl.qris_page(
                        session, rows,
                        f"{field_label} terlalu panjang — maksimal "
                        f"{limit} karakter."))
            payload = form.get("static_payload", "").strip().replace("\n", "").replace("\r", "")
            # Payload QRIS asli ±200 karakter; payload rakitan ber-CRC sah
            # dengan banyak tag bisa tersimpan raksasa dan membebani
            # pembuatan QR dinamis. Batasi 2048 (jauh di atas kebutuhan).
            if len(payload) > 2048:
                rows = c.execute(
                    "SELECT * FROM qris_accounts WHERE merchant_id=?",
                    (mid,)).fetchall()
                return self._html(400, tpl.qris_page(
                    session, rows,
                    "Payload QRIS terlalu panjang — maksimal 2048 karakter."))
            try:
                tags = dict(parse_tlv(payload))
                if tags.get("00") != "01" or not verify_crc(payload):
                    raise ValueError
            except Exception:
                rows = c.execute(
                    "SELECT * FROM qris_accounts WHERE merchant_id=?", (mid,)).fetchall()
                return self._html(400, tpl.qris_page(
                    session, rows, "Payload QRIS tidak valid (gagal parse/CRC)."))
            c.execute(
                "INSERT INTO qris_accounts (id, merchant_id, label, provider, "
                "static_payload, nmid, usable, created_at) VALUES (?,?,?,?,?,?,1,?)",
                (uuid.uuid4().hex, mid, label, provider, payload,
                 nmid, db.now_ms()))
            c.commit()
            return self._redirect("/qris")

        if path == "/devices" and method == "GET":
            rows = c.execute(
                "SELECT * FROM devices WHERE merchant_id=? ORDER BY paired_at DESC",
                (mid,)).fetchall()
            if parse_qs(urlparse(self.path).query).get("format") == ["json"]:
                return self._json(200, {"devices": [
                    {"id": r["id"],
                     "state": ("revoked" if r["revoked"]
                               else "online" if services.device_online(r)
                               else "offline"),
                     "last_seen_at": r["last_seen_at"]}
                    for r in rows]})
            return self._html(200, tpl.devices_page(session, rows))

        if path == "/devices/pair-code" and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            code = services.create_pair_code(mid)
            rows = c.execute(
                "SELECT * FROM devices WHERE merchant_id=? ORDER BY paired_at DESC",
                (mid,)).fetchall()
            host = self.headers.get("Host", "")
            proto = self.headers.get("X-Forwarded-Proto", "")
            if proto not in ("http", "https"):
                proto = "http" if host.startswith(("127.", "localhost")) else "https"
            from urllib.parse import quote as _quote
            pair_link = (f"qrislistener://pair?code={code}"
                         f"&api={_quote(f'{proto}://{host}', safe='')}")
            return self._html(200, tpl.devices_page(
                session, rows, pair_code=code, pair_link=pair_link,
                pair_ttl=services.PAIR_CODE_TTL))

        if path.startswith("/devices/") and path.endswith("/revoke") and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            c.execute("UPDATE devices SET revoked=1 WHERE id=? AND merchant_id=?",
                      (path.split("/")[2], mid))
            c.commit()
            return self._redirect("/devices")

        if path == "/events" and method == "GET":
            only_unmatched = parse_qs(
                urlparse(self.path).query).get("filter") == ["unmatched"]
            where = "merchant_id=?" + (" AND outcome='unmatched'" if only_unmatched else "")
            rows = c.execute(
                f"SELECT * FROM events WHERE {where} ORDER BY received_at "
                "DESC LIMIT 100", (mid,)).fetchall()
            # Tagihan kedaluwarsa ikut ditawarkan untuk dicocokkan
            # manual: pembayaran telat tidak boleh jalan buntu.
            pending = c.execute(
                "SELECT * FROM invoices WHERE merchant_id=? "
                "AND status IN ('pending','expired') "
                "AND livemode=1 ORDER BY created_at DESC LIMIT 50", (mid,)).fetchall()
            return self._html(200, tpl.events_page(session, rows, pending,
                                                   only_unmatched))

        if path == "/settings" and method == "GET":
            return self._settings_index(session)

        if method == "GET" and path in self._SETTINGS_SECTION_PATHS.values():
            return self._settings_section(
                session, mid, path.rsplit("/", 1)[1])

        if path == "/settings/api-keys" and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            key_name = (form.get("name") or "").strip()[:100]
            if not key_name:
                return self._settings_redirect(
                    session, "api-keys",
                    error="Nama key wajib diisi agar key mudah dikenali "
                          "saat dicabut nanti.")
            mode = form.get("mode") if form.get("mode") in ("live", "test") else "live"
            scopes = list(dict.fromkeys(
                s for s in parse_qs(raw.decode("utf-8", "replace")).get("scopes", [])
                if s in ("invoices:read", "invoices:write", "events:read")))
            if not scopes:
                scopes = ["invoices:read"]
            qris_ids = list(dict.fromkeys(
                q for q in parse_qs(raw.decode("utf-8", "replace")).get("qris_ids", []) if q))
            if qris_ids:
                owned = {r["id"] for r in c.execute(
                    "SELECT id FROM qris_accounts WHERE merchant_id=?",
                    (mid,)).fetchall()}
                if any(q not in owned for q in qris_ids):
                    return self._settings_redirect(
                        session, "api-keys",
                        error="Ada QRIS terpilih yang bukan milik toko Anda. "
                              "Pilih hanya QRIS dari daftar yang tampil.")
            prefix = "qris_test_" if mode == "test" else "qris_"
            new_key = prefix + secrets.token_urlsafe(24)
            _, key_last4 = db.api_key_parts(new_key)
            expires_at = None
            exp_days = form.get("expires", "")
            if exp_days in ("30", "90", "365"):
                expires_at = db.now_ms() + int(exp_days) * 86_400_000
            key_id = uuid.uuid4().hex
            c.execute(
                "INSERT INTO api_keys (id, merchant_id, name, key, key_hash, "
                "key_prefix, key_last4, scopes, mode, qris_ids, created_at, "
                "expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (key_id, mid, key_name, "hashed:" + key_id,
                 db.hash_api_key(new_key), prefix, key_last4,
                 ",".join(scopes), mode, ",".join(qris_ids), db.now_ms(),
                 expires_at))
            c.commit()
            return self._settings_redirect(session, "api-keys", new_key=new_key)

        if path.startswith("/settings/api-keys/") and path.endswith("/revoke") \
                and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            c.execute("UPDATE api_keys SET revoked=1 WHERE id=? AND merchant_id=?",
                      (path.split("/")[3], mid))
            c.commit()
            return self._redirect("/settings/api-keys")

        if path.startswith("/settings/api-keys/") and path.endswith("/rotate") \
                and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            old = c.execute(
                "SELECT * FROM api_keys WHERE id=? AND merchant_id=? "
                "AND revoked=0", (path.split("/")[3], mid)).fetchone()
            if old is None:
                return self._settings_redirect(
                    session, "api-keys",
                    error="Key tidak ditemukan atau sudah dicabut.")
            prefix = "qris_test_" if old["mode"] == "test" else "qris_"
            new_key = prefix + secrets.token_urlsafe(24)
            _, key_last4 = db.api_key_parts(new_key)
            now = db.now_ms()
            # Key baru mewarisi sisa masa berlaku relatif key lama
            # (durasi yang sama dihitung dari sekarang).
            new_expires = None
            if old["expires_at"]:
                new_expires = now + max(0, old["expires_at"] - old["created_at"])
            key_id = uuid.uuid4().hex
            c.execute(
                "INSERT INTO api_keys (id, merchant_id, name, key, key_hash, "
                "key_prefix, key_last4, scopes, mode, qris_ids, created_at, "
                "expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (key_id, mid, old["name"], "hashed:" + key_id,
                 db.hash_api_key(new_key), prefix, key_last4,
                 old["scopes"], old["mode"], old["qris_ids"], now,
                 new_expires))
            # Key lama tetap berlaku 24 jam (atau sampai kedaluwarsa
            # aslinya bila lebih cepat) agar sistem sempat diganti.
            grace_end = now + 24 * 3600 * 1000
            if old["expires_at"]:
                grace_end = min(grace_end, old["expires_at"])
            c.execute("UPDATE api_keys SET expires_at=? WHERE id=?",
                      (grace_end, old["id"]))
            c.commit()
            return self._settings_redirect(
                session, "api-keys", new_key=new_key,
                ok="Key dirotasi. Key lama tetap berlaku 24 jam — "
                   "ganti key di sistem Anda sebelum tenggang habis.")

        if path == "/settings/webhook-endpoints" and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            count = c.execute(
                "SELECT COUNT(*) n FROM webhook_endpoints WHERE merchant_id=?",
                (mid,)).fetchone()["n"]
            if count >= 5:
                return self._settings_redirect(
                    session, "webhook",
                    error="Maksimal 5 endpoint webhook. Hapus salah satu "
                          "endpoint lama bila ingin menambah lagi.")
            ep_url = form.get("url", "").strip()
            if len(ep_url) > 2048:
                return self._settings_redirect(
                    session, "webhook",
                    error="URL endpoint terlalu panjang — maksimal "
                          "2048 karakter.")
            if not _valid_http_url(ep_url):
                return self._settings_redirect(
                    session, "webhook",
                    error="URL endpoint tidak valid. Isi alamat lengkap "
                          "diawali https:// (atau http:// untuk uji lokal).")
            events_raw = (form.get("events") or "*").strip() or "*"
            # Daftar event sah terpanjang (6 event + koma) hanya 93
            # karakter; tanpa batas, duplikat event sah sampai batas
            # body tersimpan apa adanya dan daftar tak dikenal
            # digemakan utuh ke pesan error.
            if len(events_raw) > 255:
                return self._settings_redirect(
                    session, "webhook",
                    error="Daftar event terlalu panjang — maksimal 255 "
                          "karakter. Tulis tiap event sekali saja, "
                          "pisahkan dengan koma, atau * untuk semua.")
            if events_raw != "*":
                wanted = list(dict.fromkeys(
                    e.strip() for e in events_raw.split(",") if e.strip()))
                unknown = [e for e in wanted if e not in KNOWN_WEBHOOK_EVENTS]
                if unknown or not wanted:
                    shown = ", ".join(unknown[:3] or ["(kosong)"])
                    if len(unknown) > 3:
                        shown += f" … dan {len(unknown) - 3} lainnya"
                    return self._settings_redirect(
                        session, "webhook",
                        error="Event tidak dikenal: "
                              + shown
                              + ". Event yang sah: "
                              + ", ".join(KNOWN_WEBHOOK_EVENTS)
                              + " — atau * untuk semua.")
                events_raw = ",".join(wanted)
            secret = "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()
            c.execute(
                "INSERT INTO webhook_endpoints (id, merchant_id, url, secret, "
                "events, created_at) VALUES (?,?,?,?,?,?)",
                (uuid.uuid4().hex, mid, ep_url, secret,
                 events_raw, db.now_ms()))
            c.commit()
            return self._settings_redirect(session, "webhook", new_secret=secret)

        if path.startswith("/settings/webhook-endpoints/") \
                and path.endswith("/rotate") and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            ep = c.execute(
                "SELECT * FROM webhook_endpoints WHERE id=? AND merchant_id=?",
                (path.split("/")[3], mid)).fetchone()
            if ep:
                secret = "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()
                c.execute(
                    "UPDATE webhook_endpoints SET secret_prev=secret, "
                    "secret_prev_expires=?, secret=? WHERE id=?",
                    (db.now_ms() + 24 * 3600 * 1000, secret, ep["id"]))
                c.commit()
                return self._settings_redirect(session, "webhook",
                                               new_secret=secret)
            return self._redirect("/settings/webhook")

        if path.startswith("/settings/webhook-endpoints/") \
                and path.endswith("/delete") and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            c.execute("DELETE FROM webhook_endpoints WHERE id=? AND merchant_id=?",
                      (path.split("/")[3], mid))
            c.commit()
            return self._redirect("/settings/webhook")

        if path == "/webhooks" and method == "GET":
            rows = c.execute(
                "SELECT * FROM webhook_deliveries WHERE merchant_id=? "
                "ORDER BY created_at DESC LIMIT 100", (mid,)).fetchall()
            return self._html(200, tpl.webhook_log_page(session, rows))

        if path == "/docs" and method == "GET":
            merchant = c.execute("SELECT * FROM merchants WHERE id=?", (mid,)).fetchone()
            return self._html(200, tpl.docs_page(session, merchant, self._base_url()))

        if path == "/contact-messages" and method == "GET":
            # Data operator: hanya merchant pertama (operator instance)
            # yang boleh membaca pesan masuk; merchant lain ditolak agar
            # kotak masuk operator tidak bocor pada instance multi-akun.
            if not session["is_operator"]:
                return self._html(403, tpl.forbidden_page(session))
            rows = c.execute(
                "SELECT * FROM contact_messages "
                "ORDER BY created_at DESC, id DESC LIMIT 200").fetchall()
            return self._html(200, tpl.contact_messages_page(session, rows))

        if path == "/settings" and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            current = c.execute("SELECT * FROM merchants WHERE id=?",
                                (mid,)).fetchone()

            def _profile_error(message):
                return self._settings_redirect(session, "profil",
                                               error=message)

            name = (form.get("name") or "").strip()[:100]
            if not name:
                return _profile_error(
                    "Nama toko tidak boleh kosong — nama ini tampil di "
                    "halaman bayar yang dilihat pembeli.")
            brand_color = form.get("brand_color", "#1d4ed8").strip()
            if not re.fullmatch(r"#[0-9a-fA-F]{6}", brand_color):
                # Nilai ini masuk ke CSS halaman bayar publik; hanya format
                # hex #rrggbb yang sah, selain itu pakai bawaan.
                brand_color = "#1d4ed8"
            for field, label in (("webhook_url", "URL webhook"),
                                 ("discord_webhook_url", "URL webhook Discord"),
                                 ("slack_webhook_url", "URL webhook Slack")):
                value = (form.get(field) or "").strip()
                if len(value) > 2048:
                    return _profile_error(
                        f"{label} terlalu panjang — maksimal 2048 karakter.")
                if value and not _valid_http_url(value):
                    return _profile_error(
                        f"{label} tidak valid. Isi alamat lengkap "
                        "diawali https:// atau kosongkan.")
            brand_logo = (form.get("brand_logo") or "").strip()
            if len(brand_logo) > 2048:
                return _profile_error(
                    "URL logo terlalu panjang — maksimal 2048 karakter.")
            # Nilai lama yang tidak berubah dibiarkan (grandfather); nilai
            # baru wajib URL http/https — skema lain (javascript:, data:)
            # ditolak, dan http non-lokal ditolak agar tidak mixed content
            # di halaman bayar HTTPS.
            if brand_logo and brand_logo != (current["brand_logo"] or ""):
                parsed_logo = urlparse(brand_logo)
                logo_host = parsed_logo.hostname or ""
                if not _valid_http_url(brand_logo) or (
                        parsed_logo.scheme != "https"
                        and logo_host not in ("localhost", "127.0.0.1", "::1")):
                    return _profile_error(
                        "URL logo tidak valid. Isi alamat gambar lengkap "
                        "diawali https:// atau kosongkan.")
            # Secret/token/chat/paket dibatasi panjangnya: secret bawaan
            # 32 karakter dan token Telegram ±46 karakter, jadi batas
            # ini longgar — tanpa batas, teks sampai 64 KB tersimpan apa
            # adanya dan dipakai berulang (kunci HMAC webhook, URL API
            # Telegram, config yang dikirim ke HP listener).
            if len(form.get("webhook_secret") or "") > 256:
                return _profile_error(
                    "Secret webhook terlalu panjang — maksimal 256 "
                    "karakter.")
            if len((form.get("telegram_bot_token") or "").strip()) > 256:
                return _profile_error(
                    "Token Bot Telegram terlalu panjang — maksimal 256 "
                    "karakter.")
            chat_id = (form.get("telegram_chat_id") or "").strip()
            if len(chat_id) > 32:
                return _profile_error(
                    "Chat ID Telegram terlalu panjang — maksimal 32 "
                    "karakter.")
            if chat_id and not re.fullmatch(r"-?\d+", chat_id):
                return _profile_error(
                    "Chat ID Telegram harus berupa angka (boleh diawali "
                    "tanda minus untuk grup). Periksa kembali dari "
                    "@userinfobot.")
            extra_packages = (form.get("extra_packages") or "").strip()
            if len(extra_packages) > 1024:
                return _profile_error(
                    "Paket aplikasi tambahan terlalu panjang — maksimal "
                    "1024 karakter.")
            if extra_packages:
                bad_pkg = [p.strip() for p in extra_packages.split(",")
                           if p.strip() and not re.fullmatch(
                               r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+",
                               p.strip())]
                if bad_pkg:
                    return _profile_error(
                        "Format paket aplikasi tidak valid: "
                        + ", ".join(bad_pkg)
                        + ". Contoh format: com.contoh.ewallet")
            c.execute(
                "UPDATE merchants SET name=?, webhook_url=?, webhook_secret=?, "
                "telegram_bot_token=?, telegram_chat_id=?, discord_webhook_url=?, "
                "slack_webhook_url=?, brand_color=?, brand_logo=?, "
                "qris_strategy=?, extra_packages=? WHERE id=?",
                (name, form.get("webhook_url") or None,
                 form.get("webhook_secret") or None,
                 form.get("telegram_bot_token", "").strip(),
                 chat_id,
                 form.get("discord_webhook_url", "").strip(),
                 form.get("slack_webhook_url", "").strip(),
                 brand_color,
                 brand_logo,
                 form.get("qris_strategy") if form.get("qris_strategy")
                 in ("first", "round_robin") else "first",
                 extra_packages, mid))
            c.commit()
            return self._settings_redirect(session, "profil",
                                           ok="Pengaturan tersimpan.")

        if path == "/settings/notify-test" and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            channel = form.get("channel", "")
            label = {"telegram": "Telegram", "discord": "Discord",
                     "slack": "Slack"}.get(channel, "Notifikasi")
            test_key = f"notifytest:{mid}"
            if _rate_limited(test_key):
                return self._settings_redirect(
                    session, "profil",
                    error="Terlalu banyak tes notifikasi. Tunggu beberapa "
                          "menit lalu coba lagi (maksimal 5 tes per "
                          "5 menit).")
            _login_attempts.setdefault(test_key, []).append(time.time())
            import notify as _notify
            kind, detail = _notify.send_test(mid, channel)
            if kind == "ok":
                return self._settings_redirect(
                    session, "profil",
                    ok=f"Notifikasi tes terkirim ke {label}. "
                       "Periksa aplikasi Anda.")
            if kind == "not_configured":
                message = (f"Kanal {label} belum dikonfigurasi. Isi "
                           "token/URL di atas lalu klik Simpan.")
            elif kind == "rejected":
                message = (f"{label} menolak tes (HTTP {detail}). Periksa "
                           "token/URL dan Chat ID, lalu Simpan dan tes lagi.")
            elif kind == "blocked":
                message = (f"URL {label} ditolak penjaga keamanan "
                           f"({detail}). Gunakan alamat HTTPS publik.")
            else:  # network
                message = (f"Gagal menghubungi {label} (jaringan/timeout). "
                           "Coba lagi sebentar lagi.")
            return self._settings_redirect(session, "profil", error=message)

        if path.startswith("/settings/webhook-endpoints/") \
                and path.endswith("/test") and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            services.send_test_webhook(mid, path.split("/")[3])
            return self._redirect("/webhooks")

        if path == "/links" and method == "GET":
            rows = c.execute(
                "SELECT * FROM payment_links WHERE merchant_id=? "
                "ORDER BY created_at DESC", (mid,)).fetchall()
            return self._html(200, tpl.links_page(session, rows, self._base_url()))

        if path == "/links" and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            slug = re.sub(r"[^a-z0-9-]", "", form.get("slug", "").lower().strip())
            rows = c.execute(
                "SELECT * FROM payment_links WHERE merchant_id=? "
                "ORDER BY created_at DESC", (mid,)).fetchall()
            if not slug or c.execute(
                    "SELECT 1 FROM payment_links WHERE slug=?", (slug,)).fetchone():
                return self._html(400, tpl.links_page(
                    session, rows, self._base_url(),
                    "Slug kosong atau sudah dipakai."))
            # Slug adalah segmen URL yang dibagikan ke pembeli; batasi agar
            # tautan tetap singkat dan tidak membengkakkan tabel/URL.
            if len(slug) > 64:
                return self._html(400, tpl.links_page(
                    session, rows, self._base_url(),
                    "Slug maksimal 64 karakter. Pilih yang singkat dan "
                    "mudah diingat, lalu coba lagi."))
            # Judul menjadi keterangan tagihan (batas 255); tolak sejak
            # pembuatan agar merchant tahu, bukan terpotong diam-diam.
            if len(form.get("title", "")) > 255:
                return self._html(400, tpl.links_page(
                    session, rows, self._base_url(),
                    "Judul maksimal 255 karakter. Persingkat judulnya, "
                    "lalu coba lagi."))
            # Deskripsi tampil apa adanya di halaman bayar publik; batasi
            # agar halaman pembeli tidak membengkak oleh teks raksasa.
            if len(form.get("description", "")) > 500:
                return self._html(400, tpl.links_page(
                    session, rows, self._base_url(),
                    "Deskripsi maksimal 500 karakter. Persingkat "
                    "deskripsinya, lalu coba lagi."))
            raw_fixed = (form.get("fixed_amount") or "").strip()
            fixed_val = None
            if raw_fixed:
                # Tanpa JS, "50.000" datang apa adanya: bersihkan pemisah
                # ribuan/spasi, jangan pernah membuangnya senyap menjadi
                # nominal bebas.
                try:
                    fixed_val = int(re.sub(r"[.\s]", "", raw_fixed))
                except ValueError:
                    fixed_val = -1
                if fixed_val <= 0 or fixed_val > services.MAX_AMOUNT:
                    return self._html(400, tpl.links_page(
                        session, rows, self._base_url(),
                        "Nominal tetap harus berupa angka lebih dari 0 "
                        "(atau kosongkan untuk nominal bebas)."))
            c.execute(
                "INSERT INTO payment_links (id, merchant_id, slug, title, "
                "description, fixed_amount, active, created_at) "
                "VALUES (?,?,?,?,?,?,1,?)",
                (uuid.uuid4().hex, mid, slug, form.get("title", "Pembayaran"),
                 form.get("description", ""), fixed_val, db.now_ms()))
            c.commit()
            return self._redirect("/links")

        if path.startswith("/links/") and path.endswith("/toggle") and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            c.execute(
                "UPDATE payment_links SET active=1-active WHERE id=? AND merchant_id=?",
                (path.split("/")[2], mid))
            c.commit()
            return self._redirect("/links")

        if path.startswith("/links/") and path.endswith("/delete") and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            c.execute("DELETE FROM payment_links WHERE id=? AND merchant_id=?",
                      (path.split("/")[2], mid))
            c.commit()
            return self._redirect("/links")

        if path == "/parser" and method == "GET":
            return self._parser_page(session, mid)

        if path == "/parser" and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            pkg = (form.get("pkg") or "").strip()
            pattern = form.get("pattern", "").strip()
            if pattern:
                # pkg dari form tidak boleh dipercaya: tanpa penjaga ini,
                # teks sampai batas body 64 KB tersimpan apa adanya sebagai
                # pkg dan baris sampah menumpuk tanpa batas. Pola untuk
                # aplikasi di luar daftar juga tidak pernah bisa cocok —
                # pencocokan event hanya berjalan untuk paket yang dikenal
                # (lihat services._process_event) — jadi tolak sejak simpan
                # dan arahkan merchant menambah paketnya dulu. Jalur hapus
                # (pola kosong) dibiarkan agar baris lama tetap bisa dibersihkan.
                if pkg not in services.merchant_packages(mid):
                    return self._parser_page(
                        session, mid,
                        error="Aplikasi tidak dikenal — pola hanya bisa "
                              "disimpan untuk aplikasi yang ada di daftar "
                              "di bawah. Bila ini aplikasi merchant lain, "
                              "tambahkan dulu nama paketnya di Pengaturan "
                              "→ Paket aplikasi merchant tambahan, lalu "
                              "kembali ke sini.")
                from amount_parser import validate_pattern
                err = validate_pattern(pattern)
                if err:
                    return self._parser_page(session, mid, error=err)
                c.execute(
                    "INSERT INTO parser_templates (merchant_id, pkg, pattern, "
                    "updated_at) VALUES (?,?,?,?) ON CONFLICT(merchant_id, pkg) "
                    "DO UPDATE SET pattern=excluded.pattern, "
                    "updated_at=excluded.updated_at",
                    (mid, pkg, pattern, db.now_ms()))
            else:
                c.execute("DELETE FROM parser_templates WHERE merchant_id=? AND pkg=?",
                          (mid, pkg))
            c.commit()
            return self._redirect("/parser")

        if path == "/parser/test" and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            from amount_parser import extract_amount
            pkg = form.get("pkg", "")
            amount = extract_amount(form.get("sample", ""), pkg,
                                    services.custom_patterns(mid, pkg))
            result = (f"Nominal terbaca: {tpl.rp(amount)}" if amount
                      else "Nominal tidak terbaca dari teks contoh.")
            return self._parser_page(session, mid, test_result=result)

        if path == "/analytics" and method == "GET":
            return self._analytics_page(session, mid)

        if path.startswith("/events/") and path.endswith("/match") and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            services.match_unmatched_event(mid, path.split("/")[2],
                                           form.get("invoice_id", ""))
            return self._redirect("/events?filter=unmatched")

        if path.startswith("/webhooks/") and path.endswith("/replay") and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            c.execute(
                "UPDATE webhook_deliveries SET status='pending', attempts=0, "
                "next_retry_at=? WHERE id=? AND merchant_id=?",
                (db.now_ms(), path.split("/")[2], mid))
            c.commit()
            return self._redirect("/webhooks")

        if path == "/settings/api-key" and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            new_main = security.new_api_key()
            main_prefix, main_last4 = db.api_key_parts(new_main)
            # Key lama tidak langsung mati: hash-nya pindah ke slot
            # "prev" dan tetap diterima 24 jam agar sistem yang
            # memakainya sempat diganti ke key baru.
            c.execute(
                "UPDATE merchants SET api_key_prev_hash=api_key_hash, "
                "api_key_prev_expires=?, api_key_hash=?, "
                "api_key_prefix=?, api_key_last4=? WHERE id=?",
                (db.now_ms() + 24 * 3600 * 1000, db.hash_api_key(new_main),
                 main_prefix, main_last4, mid))
            c.commit()
            return self._settings_redirect(
                session, "api-key", new_key=new_main,
                ok="API key utama dibuat ulang. Simpan key baru di bawah "
                   "ini sekarang — hanya ditampilkan sekali. Key lama "
                   "tetap berlaku 24 jam.")

        if path == "/settings/password" and method == "POST":
            form = self._form(raw)
            self._check_csrf(session, form)
            pw_key = f"pwchange:{mid}"
            if _rate_limited(pw_key):
                return self._settings_redirect(
                    session, "akun",
                    error="Terlalu banyak percobaan ganti kata sandi. "
                          "Coba lagi nanti.")
            merchant = c.execute("SELECT * FROM merchants WHERE id=?",
                                 (mid,)).fetchone()
            if not security.verify_password(form.get("old_password", ""),
                                            merchant["password_hash"]):
                _login_attempts.setdefault(pw_key, []).append(time.time())
                return self._settings_redirect(
                    session, "akun",
                    error="Kata sandi lama salah. Kata sandi tidak diubah.")
            new_password = form.get("new_password", "")
            if len(new_password) < 8:
                return self._settings_redirect(
                    session, "akun",
                    error="Kata sandi baru minimal 8 karakter.")
            if len(new_password) > 256:
                return self._settings_redirect(
                    session, "akun",
                    error="Kata sandi baru maksimal 256 karakter.")
            if new_password != form.get("new_password2", ""):
                return self._settings_redirect(
                    session, "akun",
                    error="Konfirmasi kata sandi baru tidak sama. "
                          "Ketik ulang keduanya.")
            c.execute("UPDATE merchants SET password_hash=? WHERE id=?",
                      (security.hash_password(new_password), mid))
            # Sesi lain (perangkat lain) diputus; sesi ini tetap masuk.
            c.execute("DELETE FROM sessions WHERE merchant_id=? AND token<>?",
                      (mid, session["token"]))
            c.commit()
            return self._settings_redirect(
                session, "akun",
                ok="Kata sandi berhasil diganti. Sesi di perangkat lain "
                   "telah dikeluarkan.")

        raise ApiError(404, "not_found", "Halaman tidak ditemukan.")
