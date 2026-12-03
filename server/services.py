"""Logika bisnis: config, invoice, pencocokan event, antre webhook."""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
import uuid

import db
from amount_parser import extract_amount
from qris import build_static_sample, make_dynamic

PAIR_CODE_TTL = 15 * 60
INVOICE_TTL = 15 * 60
PAID_LATE_GRACE = 60 * 60
DEVICE_ONLINE_WINDOW = 7 * 60  # detik
# Batas nominal wajar (15 digit, selaras pemformat input di dashboard).
# Tanpa batas, nominal raksasa dari JSON (mis. 10^30) meluapi INTEGER
# SQLite 64-bit dan memicu 500, serta merusak panjang TLV QRIS.
MAX_AMOUNT = 999_999_999_999_999

# Payload sintetis mode uji: QR-nya ditolak aplikasi pembayar.
TEST_STATIC_PAYLOAD = build_static_sample("QRIS TEST")

MERCHANT_PACKAGES = [
    "com.gojek.gopaymerchant", "com.shopeepay.merchant.id", "id.dana",
    "com.interactive.qrisid", "id.co.speedcash.merchant", "com.bca.msb",
    "id.bmri.livinmerchant", "id.co.bri.merchant", "co.id.bankbsi.qrismerchant",
    "com.grab.merchant",
]


def _clean_text(value: str) -> str:
    """Ganti surrogate tunggal dengan U+FFFD agar teks aman di-encode UTF-8.

    String JSON bisa membawa surrogate tunggal (escape \\ud800 dari
    klien rusak/emoji terpotong): json.loads menerimanya, tetapi
    binding SQLite meledak menjadi UnicodeEncodeError -> 500. Untuk
    event HP itu berarti batch racun yang diulang selamanya (dan
    transaksi menggantung mengunci DB). Teks sah tidak berubah: emoji
    utuh adalah pasangan surrogate yang sudah digabung json.loads
    menjadi satu codepoint."""
    return "".join("\ufffd" if 0xD800 <= ord(ch) <= 0xDFFF else ch
                   for ch in value)


def _encodable(value: str) -> bool:
    """True bila string bisa di-encode UTF-8 (tanpa surrogate tunggal)."""
    try:
        value.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def merchant_packages(merchant_id: str) -> list[str]:
    merchant = db.conn().execute("SELECT extra_packages FROM merchants WHERE id=?",
                                 (merchant_id,)).fetchone()
    extras = []
    if merchant and merchant["extra_packages"]:
        extras = [p.strip() for p in merchant["extra_packages"].split(",") if p.strip()]
    return MERCHANT_PACKAGES + [p for p in extras if p not in MERCHANT_PACKAGES]


def custom_patterns(merchant_id: str, pkg: str) -> list[str]:
    row = db.conn().execute(
        "SELECT pattern FROM parser_templates WHERE merchant_id=? AND pkg=?",
        (merchant_id, pkg)).fetchone()
    return [row["pattern"]] if row else []


def merchant_config(merchant_id: str) -> dict:
    rows = db.conn().execute(
        "SELECT * FROM qris_accounts WHERE merchant_id=? ORDER BY created_at",
        (merchant_id,)).fetchall()
    return {
        "heartbeatSeconds": 180,
        "packages": merchant_packages(merchant_id),
        "qris": [{"id": r["id"], "label": r["label"], "provider": r["provider"]}
                 for r in rows],
        "accountQris": [{"id": r["id"], "label": r["label"], "provider": r["provider"],
                         "usable": bool(r["usable"])} for r in rows],
        "minAppVersion": "",
        "announcement": None,
    }


def create_pair_code(merchant_id: str) -> str:
    c = db.conn()
    # Kode kedaluwarsa tidak berguna lagi; bersihkan agar tabel tidak
    # tumbuh tanpa batas (kode lama yang belum dipakai ikut terhapus).
    c.execute("DELETE FROM pair_codes WHERE expires_at<?", (db.now_ms(),))
    # Tabrakan kode acak (PRIMARY KEY) tidak boleh menjadi 500: coba
    # kode lain beberapa kali sebelum menyerah.
    for _ in range(10):
        code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789")
                       for _ in range(8))
        try:
            c.execute(
                "INSERT INTO pair_codes VALUES (?,?,?,NULL)",
                (code, merchant_id, db.now_ms() + PAIR_CODE_TTL * 1000))
            c.commit()
            return code
        except sqlite3.IntegrityError:
            c.rollback()
    raise RuntimeError("tidak bisa membuat kode pairing unik")


def invoice_json(row) -> dict:
    qr_string = ""
    qris_label = ""
    livemode = bool(row["livemode"]) if "livemode" in row.keys() else True
    if not livemode:
        qris_label = "QRIS TEST"
        try:
            qr_string = make_dynamic(TEST_STATIC_PAYLOAD, row["payable"])
        except ValueError:
            qr_string = ""
    elif row["qris_id"]:
        q = db.conn().execute("SELECT * FROM qris_accounts WHERE id=?",
                              (row["qris_id"],)).fetchone()
        if q:
            qris_label = q["label"]
            try:
                qr_string = make_dynamic(q["static_payload"], row["payable"])
            except ValueError:
                qr_string = ""
    return {
        "id": row["id"], "amount": row["amount"], "uniqueCode": row["unique_code"],
        "payable": row["payable"], "description": row["description"],
        "referenceId": row["reference_id"] if "reference_id" in row.keys() else "",
        "livemode": livemode,
        "status": row["status"], "createdAt": row["created_at"],
        "expiresAt": row["expires_at"], "paidAt": row["paid_at"],
        "qrString": qr_string, "qrisLabel": qris_label,
    }


def _iso(ms: int | None) -> str | None:
    if not ms:
        return None
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def invoice_resource(row) -> dict:
    """Representasi invoice untuk REST API v2 (snake_case, ISO 8601)."""
    base = invoice_json(row)
    return {
        "id": base["id"],
        "amount": base["amount"],
        "unique_code": base["uniqueCode"],
        "payable": base["payable"],
        "fee": 0,
        "currency": "IDR",
        "description": base["description"],
        "reference_id": base["referenceId"],
        "livemode": base["livemode"],
        "status": base["status"],
        "qr_string": base["qrString"],
        "qris_label": base["qrisLabel"],
        "created_at": _iso(base["createdAt"]),
        "expires_at": _iso(base["expiresAt"]),
        "paid_at": _iso(base["paidAt"]),
    }


def cancel_invoice(merchant_id: str, invoice_id: str) -> bool:
    c = db.conn()
    cur = c.execute(
        "UPDATE invoices SET status='cancelled' WHERE id=? AND merchant_id=? "
        "AND status='pending'", (invoice_id, merchant_id))
    c.commit()
    if cur.rowcount:
        row = c.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        record_event(merchant_id, "payment.cancelled", bool(row["livemode"]),
                     {"invoice": invoice_json(row)}, invoice_id)
    return cur.rowcount > 0


def expire_invoices(merchant_id: str) -> None:
    c = db.conn()
    rows = c.execute(
        "SELECT * FROM invoices WHERE merchant_id=? AND status='pending' "
        "AND expires_at<?", (merchant_id, db.now_ms())).fetchall()
    expired = []
    for row in rows:
        # Penjaga status: pembayaran yang cocok di antara SELECT dan
        # UPDATE tidak boleh tertimpa menjadi 'expired'.
        cur = c.execute(
            "UPDATE invoices SET status='expired' WHERE id=? AND status='pending'",
            (row["id"],))
        if cur.rowcount:
            expired.append(row["id"])
    c.commit()
    for invoice_id in expired:
        fresh = c.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        record_event(merchant_id, "payment.expired", bool(fresh["livemode"]),
                     {"invoice": invoice_json(fresh)}, invoice_id)


def simulate_invoice(merchant_id: str, invoice_id: str) -> str:
    """Tandai invoice mode uji lunas. Balikan: ok|not_found|not_test|not_pending."""
    c = db.conn()
    row = c.execute("SELECT * FROM invoices WHERE id=? AND merchant_id=?",
                    (invoice_id, merchant_id)).fetchone()
    if row is None:
        return "not_found"
    if row["livemode"]:
        return "not_test"
    if row["status"] != "pending":
        return "not_pending"
    cur = c.execute(
        "UPDATE invoices SET status='paid', paid_event_id='simulation', "
        "paid_at=? WHERE id=? AND status='pending'", (db.now_ms(), invoice_id))
    c.commit()
    if not cur.rowcount:
        return "not_pending"
    fresh = c.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    record_event(merchant_id, "payment.paid", False,
                 {"invoice": invoice_json(fresh), "paid_via": "simulation"},
                 invoice_id)
    return "ok"


def device_online(row, now: int | None = None) -> bool:
    now = now or db.now_ms()
    return bool(row["last_seen_at"]) and \
        row["last_seen_at"] >= now - DEVICE_ONLINE_WINDOW * 1000


def refresh_device_states(merchant_id: str) -> None:
    """Catat event device.online/offline saat status berubah."""
    c = db.conn()
    rows = c.execute(
        "SELECT * FROM devices WHERE merchant_id=? AND revoked=0",
        (merchant_id,)).fetchall()
    for row in rows:
        online = 1 if device_online(row) else 0
        if online != (row["online_state"] or 0):
            c.execute("UPDATE devices SET online_state=? WHERE id=?",
                      (online, row["id"]))
            c.commit()
            record_event(merchant_id,
                         "device.online" if online else "device.offline", True,
                         {"device": {"id": row["id"], "name": row["name"],
                                     "online": bool(online)}})


def refresh_all_device_states() -> None:
    """Sapuan berkala semua merchant: HP yang mati tanpa kontak baru
    tetap tercatat offline (event + notifikasi), tidak menunggu
    kunjungan dashboard atau kontak HP lain."""
    rows = db.conn().execute(
        "SELECT DISTINCT merchant_id FROM devices WHERE revoked=0").fetchall()
    for row in rows:
        refresh_device_states(row["merchant_id"])


def device_uptime_percent(merchant_id: str, hours: int = 24) -> float:
    """Persentase waktu minimal satu HP online dalam `hours` terakhir."""
    c = db.conn()
    now = db.now_ms()
    start = now - hours * 3600 * 1000
    # keadaan awal: event terakhir sebelum jendela, atau online_state saat ini
    prev = c.execute(
        "SELECT type FROM api_events WHERE merchant_id=? AND type IN "
        "('device.online','device.offline') AND created_at<? "
        "ORDER BY created_at DESC LIMIT 1", (merchant_id, start)).fetchone()
    if prev:
        online = prev["type"] == "device.online"
    else:
        online = any_device_online(merchant_id)
    rows = c.execute(
        "SELECT type, created_at FROM api_events WHERE merchant_id=? AND type "
        "IN ('device.online','device.offline') AND created_at>=? "
        "ORDER BY created_at", (merchant_id, start)).fetchall()
    online_ms = 0
    cursor = start
    for row in rows:
        if online:
            online_ms += row["created_at"] - cursor
        online = row["type"] == "device.online"
        cursor = row["created_at"]
    if online:
        online_ms += now - cursor
    return round(100.0 * online_ms / (hours * 3600 * 1000), 1)


def any_device_online(merchant_id: str) -> bool:
    rows = db.conn().execute(
        "SELECT * FROM devices WHERE merchant_id=? AND revoked=0",
        (merchant_id,)).fetchall()
    return any(device_online(r) for r in rows)


def create_invoice(merchant_id: str, amount: int, description: str = "",
                   qris_id: str | None = None, reference_id: str = "",
                   expires_minutes: int | None = None, livemode: bool = True,
                   require_detection: bool = False,
                   expected_nmid: str | None = None,
                   allowed_qris_ids: list | None = None) -> dict:
    # bool adalah subclass int di Python; True tidak boleh jadi Rp1.
    if isinstance(amount, bool) or not isinstance(amount, int) \
            or amount <= 0 or amount > MAX_AMOUNT:
        raise ValueError("amount_invalid")
    # Field teks dari JSON bisa bertipe list/dict; binding SQLite atas
    # tipe itu melempar ProgrammingError -> 500. Tolak sebagai 400.
    if description is None:
        description = ""
    if reference_id is None:
        reference_id = ""
    # Surrogate tunggal dari JSON (escape \ud800) lolos cek tipe/panjang
    # tetapi meledak menjadi UnicodeEncodeError saat binding SQLite;
    # tolak dengan kode field yang bersih, bukan pesan codec mentah.
    if not isinstance(description, str) or len(description) > 255 \
            or not _encodable(description):
        raise ValueError("description_invalid")
    if not isinstance(reference_id, str) or len(reference_id) > 255 \
            or not _encodable(reference_id):
        raise ValueError("reference_invalid")
    if qris_id is not None and (not isinstance(qris_id, str)
                                or not _encodable(qris_id)):
        raise ValueError("qris_not_found")
    if expected_nmid is not None and not isinstance(expected_nmid, str):
        raise ValueError("nmid_mismatch")
    c = db.conn()
    if livemode:
        if qris_id:
            q = c.execute(
                "SELECT * FROM qris_accounts WHERE id=? AND merchant_id=? "
                "AND usable=1", (qris_id, merchant_id)).fetchone()
            if q is None or (allowed_qris_ids and qris_id not in allowed_qris_ids):
                raise ValueError("qris_not_found")
        else:
            rows = c.execute(
                "SELECT * FROM qris_accounts WHERE merchant_id=? AND usable=1 "
                "ORDER BY created_at", (merchant_id,)).fetchall()
            if allowed_qris_ids:
                rows = [r for r in rows if r["id"] in allowed_qris_ids]
            q = rows[0] if rows else None
            if q and len(rows) > 1:
                merchant = c.execute(
                    "SELECT qris_strategy, last_qris_id FROM merchants WHERE id=?",
                    (merchant_id,)).fetchone()
                if merchant and merchant["qris_strategy"] == "round_robin":
                    ids = [r["id"] for r in rows]
                    last = merchant["last_qris_id"]
                    idx = ids.index(last) if last in ids else -1
                    q = rows[(idx + 1) % len(rows)]
                    c.execute("UPDATE merchants SET last_qris_id=? WHERE id=?",
                              (q["id"], merchant_id))
            qris_id = q["id"] if q else None
        if expected_nmid:
            if q is None or (q["nmid"] or "") != expected_nmid:
                raise ValueError("nmid_mismatch")
        if require_detection and not any_device_online(merchant_id):
            raise ValueError("detection_offline")
    else:
        qris_id = None
    ttl = INVOICE_TTL
    if expires_minutes is not None:
        ttl = max(60, min(1440 * 60, int(expires_minutes) * 60))
    now = db.now_ms()
    # Pemilihan kode unik + INSERT harus tahan pembuatan bersamaan:
    # indeks unik parsial (merchant_id, payable) WHERE status='pending'
    # menolak payable yang sudah dipakai invoice pending lain, jadi
    # tabrakan tidak lagi diam-diam menghasilkan dua tagihan dengan
    # nominal bayar sama. Pola sama seperti create_pair_code: coba
    # kode berikutnya beberapa kali sebelum menyerah. Set pending
    # dibaca tanpa filter livemode karena indeksnya pun tidak
    # membedakan mode — kode untuk mode uji bisa melewati kode yang
    # sedang dipakai mode live, itu tidak masalah.
    # Payable invoice 'expired' yang masih dalam masa tenggang
    # PAID_LATE_GRACE juga tidak boleh dipakai ulang: _match_invoice
    # masih mencocokkan pembayaran telat ke invoice itu, dan bila
    # payable-nya dipakai invoice pending baru, pembayaran telat
    # untuk invoice lama justru melunasi invoice baru (salah tagihan).
    invoice_id = None
    for _ in range(100):
        pending = {r["payable"] for r in c.execute(
            "SELECT payable FROM invoices WHERE merchant_id=? "
            "AND (status='pending' OR (status='expired' "
            "AND expires_at>=?))",
            (merchant_id, now - PAID_LATE_GRACE * 1000)).fetchall()}
        unique = next((u for u in range(1, 1000)
                       if u % 100 != 0 and amount + u not in pending), None)
        if unique is None:
            raise ValueError("unique_code_exhausted")
        invoice_id = uuid.uuid4().hex
        try:
            c.execute(
                "INSERT INTO invoices (id, merchant_id, qris_id, amount, "
                "unique_code, payable, description, reference_id, livemode, "
                "status, created_at, expires_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?)",
                (invoice_id, merchant_id, qris_id, amount, unique,
                 amount + unique, description, reference_id,
                 1 if livemode else 0, now, now + ttl * 1000))
            c.commit()
            break
        except sqlite3.IntegrityError:
            c.rollback()
            invoice_id = None
    if invoice_id is None:
        raise ValueError("unique_code_exhausted")
    row = c.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    return invoice_json(row)


def mark_invoice_paid(merchant_id: str, invoice_id: str, event_id: str | None) -> bool:
    """Tandai invoice lunas manual. Invoice 'expired' ikut diterima:
    pembayaran yang masuk setelah kedaluwarsa (mis. HP/tunnel mati
    semalam) tetap bisa dilunaskan merchant, tidak jalan buntu.
    Status akhir tetap 'paid' — konvensi kode ini: 'paid_late' adalah
    outcome event, bukan status invoice (statistik, halaman bayar,
    dan badge semuanya membaca status='paid'). Penjaga status pada
    UPDATE menolak lunas ganda dan invoice 'cancelled'."""
    c = db.conn()
    cur = c.execute(
        "UPDATE invoices SET status='paid', paid_event_id=?, paid_at=? "
        "WHERE id=? AND merchant_id=? AND status IN ('pending','expired')",
        (event_id, db.now_ms(), invoice_id, merchant_id))
    c.commit()
    if cur.rowcount:
        row = c.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        record_event(merchant_id, "payment.paid", bool(row["livemode"]),
                     {"invoice": invoice_json(row)}, invoice_id)
    return bool(cur.rowcount)


# Server threaded satu proses + SQLite: dua pengiriman event yang sama
# secara bersamaan (retry HP saat pengiriman pertama masih berjalan)
# saling menabrak — INSERT duplikat memicu IntegrityError dan upgrade
# transaksi baca->tulis memicu "database is locked" (BUSY_SNAPSHOT yang
# tidak di-retry busy_timeout), sehingga seluruh batch gagal 500.
# Serialkan pemrosesan event; pekerjaannya singkat (parse+cocok+insert).
_event_lock = threading.Lock()


def process_event(device, ev: dict) -> dict:
    with _event_lock:
        return _process_event(device, ev)


def _str_or_none(value, limit: int | None = None):
    """Nilai teks event dari klien: paksa string agar binding SQLite
    tidak meledak (list/dict) menjadi 500 yang menggagalkan batch.
    `limit` memotong salinan yang disimpan agar teks raksasa dari HP
    tidak membebani database (parser hanya memindai 2000 karakter
    pertama, jadi pemotongan tidak mengubah pencocokan nominal)."""
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    # Surrogate tunggal tidak bisa di-encode UTF-8 dan meledak saat
    # binding SQLite (batch racun); bersihkan, jangan tolak event-nya.
    value = _clean_text(value)
    if limit is not None:
        value = value[:limit]
    return value


def _process_event(device, ev: dict) -> dict:
    c = db.conn()
    client_id = str(ev.get("id") or uuid.uuid4().hex)
    # ID event dari APK deterministik (nameUUID dari kunci notifikasi +
    # waktu posting), jadi dua merchant bisa menghasilkan ID yang sama
    # persis. Kunci dedup wajib dibatasi per-merchant: simpan ID dengan
    # awalan merchant agar tabrakan lintas-merchant tidak membuang
    # event (pembayaran merchant lain tidak pernah cocok). Hasil yang
    # dikembalikan tetap ID asli dari HP agar antreannya bisa menandai
    # terkirim. ID tak patuh (karakter di luar aman / >128) diganti
    # UUID server untuk penyimpanan — ID ini juga tampil di URL form
    # cocokkan manual dashboard, jadi tidak boleh membawa kutip/slash.
    if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", client_id):
        event_id = f"{device['merchant_id']}:{client_id}"
    else:
        event_id = f"{device['merchant_id']}:{uuid.uuid4().hex}"
    existing = c.execute("SELECT outcome, amount FROM events WHERE id=?",
                         (event_id,)).fetchone()
    if existing:
        return {"id": client_id, "outcome": existing["outcome"],
                "amount": existing["amount"]}
    # pkg ikut terikat ke SQL (custom_patterns + INSERT events), jadi
    # surrogate tunggal di sini juga harus dibersihkan lebih dulu.
    pkg = _clean_text(str(ev.get("pkg") or ""))
    combined = " ".join(str(ev.get(k) or "") for k in
                        ("title", "text", "bigText", "subText", "lines"))
    amount = extract_amount(combined, pkg,
                            custom_patterns(device["merchant_id"], pkg))
    outcome, invoice_id = "ignored", None
    if pkg in merchant_packages(device["merchant_id"]):
        if amount is None:
            outcome = "invalid"
        else:
            outcome, invoice_id = _match_invoice(
                device["merchant_id"], amount, event_id)
    posted_at = ev.get("postedAt")
    # postedAt adalah ms epoch dari HP; int di luar rentang wajar
    # (mis. 10^30 dari klien rusak) meledak menjadi OverflowError saat
    # binding SQLite -> seluruh batch 500 dan HP mengulang batch yang
    # sama selamanya (event racun memblokir antrean). Nilai tak wajar
    # diperlakukan seperti tipe salah: disimpan NULL, event tetap
    # diproses (pencocokan nominal tidak memakai posted_at).
    if isinstance(posted_at, bool) or not isinstance(posted_at, int) \
            or not 0 <= posted_at <= db.now_ms() + 7 * 24 * 3600 * 1000:
        posted_at = None
    try:
        c.execute(
            "INSERT INTO events (id, device_id, merchant_id, pkg, title, text, "
            "big_text, sub_text, lines, group_summary, posted_at, received_at, "
            "amount, outcome, invoice_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (event_id, device["id"], device["merchant_id"], pkg[:128],
             _str_or_none(ev.get("title"), 2000),
             _str_or_none(ev.get("text"), 2000),
             _str_or_none(ev.get("bigText"), 2000),
             _str_or_none(ev.get("subText"), 2000),
             _str_or_none(ev.get("lines"), 2000),
             1 if ev.get("groupSummary") else 0, posted_at, db.now_ms(),
             amount, outcome, invoice_id))
    except sqlite3.IntegrityError:
        # Event yang sama sudah tercatat (pengiriman ganda): kembalikan
        # hasil yang tersimpan, jangan gagalkan seluruh batch.
        c.rollback()
        existing = c.execute("SELECT outcome, amount FROM events WHERE id=?",
                             (event_id,)).fetchone()
        if existing:
            return {"id": client_id, "outcome": existing["outcome"],
                    "amount": existing["amount"]}
        raise
    c.commit()
    if invoice_id and outcome in ("paid", "paid_late"):
        inv = c.execute("SELECT * FROM invoices WHERE id=?",
                        (invoice_id,)).fetchone()
        record_event(device["merchant_id"], "payment.paid", True,
                     {"invoice": invoice_json(inv)}, invoice_id)
    elif outcome == "unmatched":
        record_event(device["merchant_id"], "payment.unmatched", True,
                     {"amount": amount, "pkg": pkg, "event_id": event_id})
    return {"id": client_id, "outcome": outcome, "amount": amount}


def _match_invoice(merchant_id: str, amount: int, event_id: str):
    c = db.conn()
    now = db.now_ms()
    # Invoice pending didahulukan; invoice yang sudah tersapu menjadi
    # 'expired' masih boleh cocok selama dalam masa tenggang
    # PAID_LATE_GRACE (pembayaran telat tetap lunas).
    row = c.execute(
        "SELECT * FROM invoices WHERE merchant_id=? AND payable=? "
        "AND livemode=1 AND (status='pending' OR (status='expired' "
        "AND expires_at>=?)) ORDER BY (status='expired'), created_at LIMIT 1",
        (merchant_id, amount, now - PAID_LATE_GRACE * 1000)).fetchone()
    if row is None:
        return "unmatched", None
    late = row["expires_at"] < now
    if late and row["expires_at"] + PAID_LATE_GRACE * 1000 < now:
        return "unmatched", None
    # Penjaga status: dua notifikasi bersamaan tidak boleh sama-sama
    # menandai invoice yang sama lunas (webhook payment.paid ganda).
    cur = c.execute(
        "UPDATE invoices SET status='paid', paid_event_id=?, paid_at=? "
        "WHERE id=? AND status IN ('pending','expired')",
        (event_id, now, row["id"]))
    if not cur.rowcount:
        return "unmatched", None
    return ("paid_late" if late else "paid"), row["id"]


def record_event(merchant_id: str, event_type: str, livemode: bool,
                 data: dict, invoice_id: str | None = None) -> str:
    """Catat event ke log API + antrekan webhook ke semua endpoint cocok."""
    c = db.conn()
    event_id = "evt_" + uuid.uuid4().hex
    now = db.now_ms()
    envelope = {
        "id": event_id, "type": event_type, "livemode": livemode,
        "created_at": _iso(now), "data": data,
    }
    c.execute(
        "INSERT INTO api_events (id, merchant_id, type, livemode, data, "
        "created_at) VALUES (?,?,?,?,?,?)",
        (event_id, merchant_id, event_type, 1 if livemode else 0,
         json.dumps(envelope), now))
    endpoints = c.execute(
        "SELECT * FROM webhook_endpoints WHERE merchant_id=?",
        (merchant_id,)).fetchall()
    payload = json.dumps(envelope)
    if endpoints:
        for ep in endpoints:
            wanted = (ep["events"] or "*").strip()
            if wanted != "*" and event_type not in [
                    e.strip() for e in wanted.split(",")]:
                continue
            c.execute(
                "INSERT INTO webhook_deliveries (id, merchant_id, invoice_id, "
                "event_type, url, payload, endpoint_id, next_retry_at, "
                "created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, merchant_id, invoice_id, event_type,
                 ep["url"], payload, ep["id"], now, now))
    else:
        merchant = c.execute("SELECT * FROM merchants WHERE id=?",
                             (merchant_id,)).fetchone()
        if merchant and merchant["webhook_url"]:
            c.execute(
                "INSERT INTO webhook_deliveries (id, merchant_id, invoice_id, "
                "event_type, url, payload, next_retry_at, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, merchant_id, invoice_id, event_type,
                 merchant["webhook_url"], payload, now, now))
    c.commit()
    try:
        import notify as _notify
        _notify.notify(merchant_id, event_type, data)
    except Exception as e:
        print("NOTIFY ERROR:", repr(e), flush=True)
    return event_id


def match_unmatched_event(merchant_id: str, event_id: str,
                          invoice_id: str) -> bool:
    """Cocokkan manual event unmatched ke invoice → lunas.

    Invoice 'expired' ikut diterima (pembayaran telat yang tidak
    terdeteksi otomatis tetap bisa dilunaskan manual); outcome event
    menjadi 'paid_late' bila invoice sudah lewat masa berlaku —
    konvensi yang sama dengan pencocokan telat otomatis di
    _match_invoice. Status invoice tetap 'paid'. Invoice
    'cancelled' dan yang sudah lunas ditolak oleh penjaga status."""
    c = db.conn()
    ev = c.execute(
        "SELECT * FROM events WHERE id=? AND merchant_id=? AND outcome='unmatched'",
        (event_id, merchant_id)).fetchone()
    if ev is None:
        return False
    inv = c.execute(
        "SELECT * FROM invoices WHERE id=? AND merchant_id=?",
        (invoice_id, merchant_id)).fetchone()
    if inv is None:
        return False
    now = db.now_ms()
    late = inv["status"] == "expired" or inv["expires_at"] < now
    cur = c.execute(
        "UPDATE invoices SET status='paid', paid_event_id=?, paid_at=? "
        "WHERE id=? AND merchant_id=? AND status IN ('pending','expired') "
        "AND livemode=1",
        (event_id, now, invoice_id, merchant_id))
    if not cur.rowcount:
        return False
    c.execute("UPDATE events SET outcome=?, invoice_id=? WHERE id=?",
              ("paid_late" if late else "paid", invoice_id, event_id))
    c.commit()
    inv = c.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    record_event(merchant_id, "payment.paid", True,
                 {"invoice": invoice_json(inv), "matched_manually": True},
                 invoice_id)
    return True


def send_test_webhook(merchant_id: str, endpoint_id: str) -> bool:
    c = db.conn()
    ep = c.execute(
        "SELECT * FROM webhook_endpoints WHERE id=? AND merchant_id=?",
        (endpoint_id, merchant_id)).fetchone()
    if ep is None:
        return False
    now = db.now_ms()
    envelope = {"id": "evt_test_" + uuid.uuid4().hex, "type": "webhook.test",
                "livemode": True, "created_at": _iso(now),
                "data": {"message": "Tes pengiriman webhook QRIS Listener"}}
    c.execute(
        "INSERT INTO webhook_deliveries (id, merchant_id, invoice_id, "
        "event_type, url, payload, endpoint_id, next_retry_at, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (uuid.uuid4().hex, merchant_id, None, "webhook.test", ep["url"],
         json.dumps(envelope), ep["id"], now, now))
    c.commit()
    return True


def enqueue_webhook(merchant_id: str, invoice_id: str) -> None:
    """Kompatibilitas lama: catat payment.paid untuk invoice."""
    invoice = db.conn().execute("SELECT * FROM invoices WHERE id=?",
                                (invoice_id,)).fetchone()
    if invoice:
        record_event(merchant_id, "payment.paid", bool(invoice["livemode"]),
                     {"invoice": invoice_json(invoice)}, invoice_id)
