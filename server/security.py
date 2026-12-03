"""Keamanan: password, sesi dashboard, CSRF, autentikasi device HMAC."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time

import db

SESSION_TTL = int(os.environ.get("SESSION_TTL_DAYS", "30")) * 24 * 3600
TIMESTAMP_WINDOW = 300  # detik
PBKDF2_ITERATIONS = 600_000


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str = ""):
        self.status, self.code, self.message = status, code, message or code


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iterations, salt_b64, digest_b64 = stored.split("$")
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), base64.b64decode(salt_b64), int(iterations))
        return hmac.compare_digest(digest, base64.b64decode(digest_b64))
    except Exception:
        return False


_dummy_hash: str | None = None


def verify_password_dummy(password: str) -> None:
    """Jalankan PBKDF2 sekali untuk email tak terdaftar, agar waktu
    respons login tidak membocorkan apakah email terdaftar."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password(secrets.token_urlsafe(16))
    verify_password(password, _dummy_hash)


def new_api_key() -> str:
    return "qris_" + secrets.token_urlsafe(32)


def masked_api_key(prefix: str, last4: str) -> str:
    """Bentuk termask untuk UI: prefix + "…" + 4 terakhir."""
    if not prefix and not last4:
        return "—"
    return f"{prefix}…{last4}"


_touch_cache: dict[str, float] = {}


def touch_key_used(kind: str, ident: str) -> None:
    """Catat pemakaian API key (last_used_at), dibatasi maks 1×/menit
    per key agar request API tidak menulis DB setiap kali.
    kind "main" = key utama merchant (ident = merchant_id),
    kind "key" = key tambahan (ident = api_keys.id)."""
    cache_key = f"{kind}:{ident}"
    now = time.time()
    if now - _touch_cache.get(cache_key, 0) < 60:
        return
    _touch_cache[cache_key] = now
    c = db.conn()
    if kind == "main":
        c.execute("UPDATE merchants SET api_key_last_used_at=? WHERE id=?",
                  (db.now_ms(), ident))
    else:
        c.execute("UPDATE api_keys SET last_used_at=? WHERE id=?",
                  (db.now_ms(), ident))
    c.commit()


def create_session(merchant_id: str) -> tuple[str, str]:
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    now = db.now_ms()
    db.conn().execute(
        "INSERT INTO sessions VALUES (?,?,?,?,?)",
        (token, merchant_id, csrf, now, now + SESSION_TTL * 1000))
    db.conn().commit()
    return token, csrf


def get_session(token: str | None):
    if not token:
        return None
    # Operator instance: merchant dengan email OPERATOR_EMAIL bila
    # diatur; bila tidak, merchant pertama yang terdaftar. Operator
    # adalah satu-satunya akun yang boleh membaca data operator
    # (mis. pesan kontak masuk).
    row = db.conn().execute(
        "SELECT s.*, m.name AS merchant_name, m.email AS merchant_email, "
        "(m.id = COALESCE("
        "(SELECT id FROM merchants WHERE email=?), "
        "(SELECT id FROM merchants "
        "ORDER BY created_at ASC, rowid ASC LIMIT 1))) AS is_operator "
        "FROM sessions s JOIN merchants m ON m.id = s.merchant_id WHERE s.token=?",
        (os.environ.get("OPERATOR_EMAIL", ""), token)).fetchone()
    if row is None:
        return None
    if row["expires_at"] < db.now_ms():
        # Hapus sesi kedaluwarsa saat ditemukan agar tabel sessions
        # tidak tumbuh tanpa batas.
        db.conn().execute("DELETE FROM sessions WHERE token=?", (token,))
        db.conn().commit()
        return None
    return row


def delete_session(token: str) -> None:
    db.conn().execute("DELETE FROM sessions WHERE token=?", (token,))
    db.conn().commit()


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def auth_device(headers, method: str, path: str, raw: bytes):
    """Verifikasi header HMAC aplikasi listener; kembalikan baris device."""
    device_id = headers.get("X-KQ-Device", "")
    ts = headers.get("X-KQ-Timestamp", "")
    sig = headers.get("X-KQ-Signature", "")
    device = db.conn().execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
    if device is None:
        raise ApiError(401, "device_unknown")
    if device["revoked"]:
        raise ApiError(403, "device_revoked")
    try:
        ts_int = int(ts)
    except ValueError:
        raise ApiError(401, "signature_invalid")
    if abs(int(time.time()) - ts_int) > TIMESTAMP_WINDOW:
        raise ApiError(401, "signature_invalid", "timestamp di luar jendela 300 detik")
    try:
        body_text = raw.decode()
    except UnicodeDecodeError:
        raise ApiError(401, "signature_invalid")
    canonical = f"{ts}\n{method}\n{path}\n{body_text}"
    expected = hmac.new(device["secret"], canonical.encode(), hashlib.sha256).hexdigest()
    # Bandingkan sebagai bytes: compare_digest str menolak karakter
    # non-ASCII (TypeError -> 500), padahal signature sampah dari klien
    # harus dijawab 401 signature_invalid.
    if not hmac.compare_digest(expected.encode(),
                                sig.encode("utf-8", "surrogatepass")):
        raise ApiError(401, "signature_invalid")
    try:
        db.conn().execute(
            "INSERT INTO seen_signatures (device_id, signature, seen_at) "
            "VALUES (?,?,?)", (device_id, sig, db.now_ms()))
        db.conn().commit()
    except Exception:
        raise ApiError(401, "signature_invalid", "replay terdeteksi")
    return device


def auth_api_key(headers):
    """Autentikasi API merchant (POS/website) via header X-API-Key.

    Key dicari berdasarkan SHA-256-nya (plaintext tidak disimpan).
    Key utama lama masih diterima selama masa tenggang 24 jam setelah
    dibuat ulang (api_key_prev_hash)."""
    key = headers.get("X-API-Key", "")
    if not key:
        raise ApiError(401, "api_key_missing")
    key_hash = db.hash_api_key(key)
    merchant = db.conn().execute(
        "SELECT * FROM merchants WHERE api_key_hash=? "
        "OR (api_key_prev_hash=? AND api_key_prev_expires>?)",
        (key_hash, key_hash, db.now_ms())).fetchone()
    if merchant is None:
        raise ApiError(401, "api_key_invalid")
    touch_key_used("main", merchant["id"])
    return merchant
