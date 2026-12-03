"""Backup berkala database SQLite (online backup API).

Memakai sqlite3.Connection.backup sehingga aman dijalankan saat
server hidup (WAL): salinan konsisten tanpa menghentikan layanan.
Hasil ditulis ke direktori backup dengan nama bertimestamp WIB,
diverifikasi dengan PRAGMA integrity_check, lalu dirotasi
(simpan N terakhir).

Env:
  BACKUP_DIR             direktori tujuan (bawaan: <folder DB>/backups,
                         yaitu di volume data yang sama dengan app.db)
  BACKUP_INTERVAL_HOURS  jeda backup otomatis (bawaan 24; 0 = mati)
  BACKUP_KEEP            jumlah salinan yang disimpan (bawaan 14)

Pakai manual:  python3 backup.py           -> buat backup sekarang
               python3 backup.py --list    -> daftar backup yang ada
               python3 backup.py --verify FILE -> integrity_check FILE
"""
from __future__ import annotations

import glob
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

WIB = timezone(timedelta(hours=7))
PATTERN = "app-*.db"


def backup_dir() -> str:
    env = os.environ.get("BACKUP_DIR", "").strip()
    if env:
        return env
    import db
    return os.path.join(os.path.dirname(os.path.abspath(db.DB_PATH)),
                        "backups")


def _interval_hours() -> float:
    try:
        return float(os.environ.get("BACKUP_INTERVAL_HOURS", "24"))
    except ValueError:
        return 24.0


def _keep() -> int:
    try:
        return max(1, int(os.environ.get("BACKUP_KEEP", "14")))
    except ValueError:
        return 14


def _stamp(when: datetime | None = None) -> str:
    return (when or datetime.now(WIB)).strftime("%Y%m%d-%H%M%S")


def verify_backup(path: str) -> bool:
    """True bila file adalah database SQLite yang utuh."""
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            row = c.execute("PRAGMA integrity_check").fetchone()
            return bool(row) and row[0] == "ok"
        finally:
            c.close()
    except sqlite3.Error:
        return False


def list_backups(dest_dir: str | None = None) -> list[str]:
    """Path backup terurut dari terlama ke terbaru (nama = timestamp)."""
    dest_dir = dest_dir or backup_dir()
    return sorted(glob.glob(os.path.join(dest_dir, PATTERN)))


def _rotate(dest_dir: str, keep: int) -> list[str]:
    """Hapus backup tertua melebihi `keep`; kembalikan yang dihapus."""
    files = list_backups(dest_dir)
    removed = []
    for path in files[:-keep] if keep > 0 else files:
        try:
            os.remove(path)
            removed.append(path)
        except OSError:
            pass
    return removed


def make_backup(src_path: str | None = None, dest_dir: str | None = None,
                keep: int | None = None,
                when: datetime | None = None) -> str:
    """Buat satu backup sekarang; kembalikan path hasilnya.

    Menulis ke file sementara dulu lalu rename atomik, agar file
    setengah jadi tidak pernah terlihat sebagai backup sah. Hasil
    yang gagal integrity_check dihapus dan memicu RuntimeError.
    """
    import db
    src_path = src_path or db.DB_PATH
    dest_dir = dest_dir or backup_dir()
    keep = _keep() if keep is None else keep
    os.makedirs(dest_dir, exist_ok=True)
    final = os.path.join(dest_dir, f"app-{_stamp(when)}.db")
    tmp = final + ".tmp"
    src = sqlite3.connect(src_path)
    try:
        dst = sqlite3.connect(tmp)
        try:
            # pages kecil: penulis lain tidak terblokir lama.
            src.backup(dst, pages=100)
        finally:
            dst.close()
    finally:
        src.close()
    if not verify_backup(tmp):
        os.remove(tmp)
        raise RuntimeError(f"backup gagal integrity_check: {tmp}")
    os.replace(tmp, final)
    _rotate(dest_dir, keep)
    return final


def latest_backup_age_hours(dest_dir: str | None = None) -> float | None:
    """Umur (jam) backup terbaru, atau None bila belum ada backup."""
    files = list_backups(dest_dir)
    if not files:
        return None
    newest = max(os.path.getmtime(p) for p in files)
    return (datetime.now(timezone.utc).timestamp() - newest) / 3600


def maybe_backup() -> str | None:
    """Buat backup bila sudah jatuh tempo; kembalikan path atau None.

    Dipanggil berkala oleh worker. BACKUP_INTERVAL_HOURS=0 mematikan
    backup otomatis. Kegagalan dicatat ke log, tidak dilempar —
    backup yang gagal tidak boleh menjatuhkan worker.
    """
    interval = _interval_hours()
    if interval <= 0:
        return None
    age = latest_backup_age_hours()
    if age is not None and age < interval:
        return None
    try:
        path = make_backup()
        print(f"backup dibuat: {path}", flush=True)
        return path
    except Exception as e:
        print(f"PERINGATAN: backup gagal: {e}", flush=True)
        return None


def main(argv: list[str]) -> int:
    if "--list" in argv:
        for path in list_backups():
            print(path)
        return 0
    if "--verify" in argv:
        i = argv.index("--verify")
        if i + 1 >= len(argv):
            print("pemakaian: backup.py --verify FILE", file=sys.stderr)
            return 2
        ok = verify_backup(argv[i + 1])
        print("OK" if ok else "RUSAK")
        return 0 if ok else 1
    print(make_backup())
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
