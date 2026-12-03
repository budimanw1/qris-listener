"""Worker pengiriman webhook: format Standard Webhooks + header legacy.

Tanda tangan Standard Webhooks:
  webhook-signature = "v1," + base64(HMAC-SHA256(key, "{id}.{ts}.{body}"))
  key = base64-decode(secret tanpa awalan "whsec_")
Selama masa tenggang rotasi secret, dua tanda tangan dikirim dipisah spasi.
Header legacy X-KQ-* tetap dikirim untuk penerima lama.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

import db

# Jeda antarpercobaan (detik): total rentang ±3 hari, 9 percobaan.
RETRY_DELAYS = [60, 300, 1800, 7200, 18000, 36000, 86400, 172800]
_stop = threading.Event()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Jangan ikuti redirect: URL publik yang lolos penjaga SSRF bisa
    me-redirect server ke alamat internal (169.254.169.254, dsb.) yang
    tidak pernah diperiksa ulang. Balasan 3xx diperlakukan sebagai
    kegagalan pengiriman (HTTPError) dan dijadwalkan ulang."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def open_no_redirect(req, timeout: int):
    return _opener.open(req, timeout=timeout)


def _signing_key(secret: str) -> bytes:
    if secret.startswith("whsec_"):
        try:
            return base64.b64decode(secret[len("whsec_"):])
        except Exception:
            return secret.encode()
    return secret.encode()


def _secrets_for(row) -> list[str]:
    c = db.conn()
    if row["endpoint_id"]:
        ep = c.execute("SELECT * FROM webhook_endpoints WHERE id=?",
                       (row["endpoint_id"],)).fetchone()
        if ep:
            secrets = [ep["secret"]]
            if ep["secret_prev"] and ep["secret_prev_expires"] and \
                    ep["secret_prev_expires"] > db.now_ms():
                secrets.append(ep["secret_prev"])
            return secrets
    merchant = c.execute("SELECT webhook_secret FROM merchants WHERE id=?",
                         (row["merchant_id"],)).fetchone()
    return [(merchant["webhook_secret"] if merchant else "") or ""]


def _local_webhooks_allowed() -> bool:
    """Sakelar eksplisit untuk mengizinkan URL loopback (uji lokal).

    Bawaan MATI: di VPS, URL webhook/notifikasi ke localhost bisa
    dipakai merchant untuk menembak layanan lokal host (SSRF).
    Hanya nyalakan (ALLOW_LOCAL_WEBHOOKS=1) untuk pengembangan/uji
    di mesin sendiri — jangan di server publik."""
    return os.environ.get("ALLOW_LOCAL_WEBHOOKS", "0") == "1"


def _url_blocked(url: str) -> str:
    """Balikan alasan blokir (SSRF guard) atau '' bila aman."""
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if parsed.scheme not in ("http", "https"):
        return "skema tidak didukung"
    is_loopback = host in ("localhost", "127.0.0.1", "::1")
    if is_loopback and not _local_webhooks_allowed():
        return "alamat loopback ditolak"
    if parsed.scheme != "https" and not is_loopback:
        return "hanya HTTPS yang diizinkan"
    if is_loopback:
        return ""
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return "DNS gagal"
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        # 198.18.0.0/15 adalah rentang benchmark yang dipakai resolver
        # fake-IP (lingkungan ber-proxy); bukan layanan internal nyata.
        if ip in ipaddress.ip_network("198.18.0.0/15"):
            continue
        # Tolak semua alamat non-global: privat, loopback, link-local,
        # CGNAT 100.64.0.0/10, reserved, dan unspecified. Pemeriksaan
        # is_private saja melewatkan CGNAT (is_private=False di Python).
        # Multicast berstatus global, jadi dicek terpisah.
        if not ip.is_global or ip.is_multicast:
            return "alamat privat ditolak"
    return ""


def _deliver(row) -> tuple[int, str]:
    blocked = _url_blocked(row["url"])
    if blocked:
        return 0, blocked
    body = row["payload"].encode()
    try:
        event_id = json.loads(row["payload"]).get("id", row["id"])
    except Exception:
        event_id = row["id"]
    ts = str(int(time.time()))
    secrets = _secrets_for(row)
    signatures = []
    for secret in secrets:
        mac = hmac.new(_signing_key(secret),
                       f"{event_id}.{ts}.".encode() + body, hashlib.sha256)
        signatures.append("v1," + base64.b64encode(mac.digest()).decode())
    legacy_sig = hmac.new(secrets[0].encode(), f"{ts}.".encode() + body,
                          hashlib.sha256).hexdigest()
    req = urllib.request.Request(row["url"], data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "QRISListener-Webhooks/1")
    req.add_header("webhook-id", event_id)
    req.add_header("webhook-timestamp", ts)
    req.add_header("webhook-signature", " ".join(signatures))
    req.add_header("X-KQ-Timestamp", ts)
    req.add_header("X-KQ-Signature", legacy_sig)
    try:
        with open_no_redirect(req, timeout=15) as resp:
            return resp.status, ""
    except urllib.error.HTTPError as e:
        return e.code, f"HTTP {e.code}"
    except Exception as e:  # timeout, TLS, DNS, koneksi ditolak
        return 0, f"{type(e).__name__}: {e}"[:200]


def _tick() -> None:
    now = db.now_ms()
    rows = db.conn().execute(
        "SELECT * FROM webhook_deliveries WHERE status='pending' "
        "AND next_retry_at<=? ORDER BY next_retry_at LIMIT 20", (now,)).fetchall()
    for row in rows:
        status_code, error = _deliver(row)
        attempts = row["attempts"] + 1
        c = db.conn()
        if 200 <= status_code < 300:
            c.execute(
                "UPDATE webhook_deliveries SET status='delivered', "
                "status_code=?, attempts=?, error='', delivered_at=? WHERE id=?",
                (status_code, attempts, db.now_ms(), row["id"]))
        elif attempts > len(RETRY_DELAYS):
            c.execute(
                "UPDATE webhook_deliveries SET status='failed', "
                "status_code=?, attempts=?, error=? WHERE id=?",
                (status_code, attempts, error, row["id"]))
        else:
            c.execute(
                "UPDATE webhook_deliveries SET status_code=?, attempts=?, "
                "error=?, next_retry_at=? WHERE id=?",
                (status_code, attempts, error,
                 db.now_ms() + RETRY_DELAYS[attempts - 1] * 1000, row["id"]))
        c.commit()


def run_forever() -> None:
    ticks = 0
    while not _stop.is_set():
        try:
            _tick()
            ticks += 1
            if ticks % 30 == 0:  # ±60 detik
                # Sapuan status HP: refresh_device_states selama ini hanya
                # dipicu kontak HP/dashboard, jadi HP tunggal yang mati
                # tidak pernah tercatat offline dan notifikasi "HP
                # offline" tidak terkirim. Impor lokal agar tidak
                # sirkular saat pemuatan modul awal.
                import services
                services.refresh_all_device_states()
                # Backup jatuh tempo (hanya bertindak bila waktunya).
                import maintenance
                maintenance.backup.maybe_backup()
            if ticks % 1800 == 0:  # ±1 jam
                import maintenance
                # run_maintenance mencatat jumlah baris terhapus dan
                # memperingatkan bila sapuan gagal; memanggil
                # sweep_retention langsung membuang hasilnya dan
                # kegagalannya tertelan except di bawah tanpa jejak.
                maintenance.run_maintenance()
        except Exception:
            pass
        _stop.wait(2)


def start() -> threading.Thread:
    thread = threading.Thread(target=run_forever, daemon=True, name="webhooks")
    thread.start()
    return thread
