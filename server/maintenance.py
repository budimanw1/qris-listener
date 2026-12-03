"""Pemeliharaan berkala: sapuan retensi tabel + pemicu backup.

Dipanggil worker (webhooks.run_forever): maybe_backup() tiap ±60
detik (hanya bertindak bila jatuh tempo) dan run_maintenance()
tiap ±1 jam (sapuan retensi tercatat di log + cek backup).

Retensi (hari; 0 atau negatif = matikan untuk tabel itu):
  RETENTION_SEEN_SIGNATURES_DAYS   30  anti-replay HMAC; jendela
                                        timestamp hanya 300 detik,
                                        jadi 30 hari sangat aman
  RETENTION_IDEMPOTENCY_KEYS_DAYS   7  replay Idempotency-Key lama
                                        tidak lagi dibutuhkan
  RETENTION_WEBHOOK_DELIVERIES_DAYS 90 log berdiagnosis; HANYA status
                                        final (delivered/failed) —
                                        yang masih pending retry
                                        tidak pernah dihapus
  RETENTION_EVENTS_DAYS           180  teks notifikasi mentah
  RETENTION_API_EVENTS_DAYS       180  event API untuk Events API

contact_messages sengaja TIDAK dihapus otomatis: isinya pesan
manusia dari pengunjung, volumenya kecil, dan menghapusnya diam-diam
bisa menghilangkan pesan yang belum dibaca operator. Bila suatu
saat perlu, hapus manual dari database.

Penghapusan dilakukan per batch (LIMIT lewat subquery rowid, karena
DELETE ... LIMIT tidak selalu tersedia) agar kunci tulis tidak
ditahan lama, dibatasi jumlah batch per sapuan. Sesudahnya
PRAGMA optimize (ringan) — bukan VACUUM penuh, yang mengunci dan
menulis ulang seluruh file; ruang kosong hasil hapus dipakai ulang
SQLite untuk baris baru.
"""
from __future__ import annotations

import os
import sqlite3

import backup
import db

BATCH = 1000
MAX_BATCHES = 10  # maks 10.000 baris per tabel per sapuan

# (tabel, kolom waktu, env, bawaan hari, syarat tambahan)
_RULES = [
    ("seen_signatures", "seen_at", "RETENTION_SEEN_SIGNATURES_DAYS", 30, ""),
    ("idempotency_keys", "created_at",
     "RETENTION_IDEMPOTENCY_KEYS_DAYS", 7, ""),
    ("webhook_deliveries", "created_at",
     "RETENTION_WEBHOOK_DELIVERIES_DAYS", 90,
     "AND status IN ('delivered','failed')"),
    ("events", "received_at", "RETENTION_EVENTS_DAYS", 180, ""),
    ("api_events", "created_at", "RETENTION_API_EVENTS_DAYS", 180, ""),
]


def _env_days(name: str, default: int) -> int | None:
    """Hari retensi dari env; None = matikan untuk tabel itu."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        days = int(raw)
    except ValueError:
        return default
    return days if days > 0 else None


def _sweep_table(c: sqlite3.Connection, table: str, time_col: str,
                 cutoff_ms: int, extra: str) -> int:
    deleted = 0
    for _ in range(MAX_BATCHES):
        cur = c.execute(
            f"DELETE FROM {table} WHERE rowid IN "
            f"(SELECT rowid FROM {table} WHERE {time_col}<? {extra} "
            f"LIMIT {BATCH})", (cutoff_ms,))
        deleted += cur.rowcount
        if cur.rowcount < BATCH:
            break
    return deleted


def sweep_retention(c: sqlite3.Connection | None = None,
                    now: int | None = None) -> dict[str, int]:
    """Hapus baris lebih tua dari retensi tiap tabel.

    Kembalikan {tabel: jumlah terhapus}. `c`/`now` bisa disuntik
    untuk pengujian.
    """
    c = c or db.conn()
    now = db.now_ms() if now is None else now
    result: dict[str, int] = {}
    try:
        for table, time_col, env, default, extra in _RULES:
            days = _env_days(env, default)
            if days is None:
                continue
            cutoff = now - days * 86_400_000
            result[table] = _sweep_table(c, table, time_col, cutoff, extra)
    except Exception:
        # Jangan tinggalkan transaksi tulis terbuka di koneksi worker:
        # kunci tulisnya memblokir semua penulis lain sampai commit
        # berikutnya yang mungkin tidak pernah datang.
        c.rollback()
        raise
    # Selalu commit, walau tidak ada yang terhapus: DELETE 0-baris pun
    # membuka transaksi tulis di sqlite3 Python, dan koneksi worker
    # (thread-local) tidak commit lagi sampai ada delivery webhook
    # berikutnya — selama itu semua penulisan HTTP kena
    # "database is locked" setelah busy_timeout.
    c.commit()
    if any(result.values()):
        c.execute("PRAGMA optimize")
    return result


def run_maintenance() -> None:
    """Satu putaran pemeliharaan: sapuan retensi + backup jatuh tempo."""
    try:
        deleted = sweep_retention()
        total = sum(deleted.values())
        if total:
            print(f"retensi: {total} baris lama dihapus {deleted}",
                  flush=True)
    except Exception as e:
        print(f"PERINGATAN: sapuan retensi gagal: {e}", flush=True)
    backup.maybe_backup()
