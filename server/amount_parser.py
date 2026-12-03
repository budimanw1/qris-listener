"""Ekstraksi nominal rupiah dari teks notifikasi pembayaran.

Strategi: template per-provider lebih dulu (pola khas tiap aplikasi
merchant), lalu fallback generik. Nominal Indonesia memakai titik sebagai
pemisah ribuan dan koma untuk desimal: "Rp50.123", "Rp 50.123,00".
"""
from __future__ import annotations

import re

_NUM = r"(\d{1,3}(?:\.\d{3})+(?:,\d{2})?|\d+(?:,\d{2})?)"

# Pola khas per package aplikasi merchant (dapat diperbarui dari server
# lewat config, tanpa update APK — salah satu keunggulan rancangan ini).
PROVIDER_PATTERNS: dict[str, list[str]] = {
    "com.gojek.gopaymerchant": [rf"(?:pembayaran|diterima|masuk)[^0-9]{{0,20}}Rp\s?{_NUM}", rf"Rp\s?{_NUM}"],
    "com.shopeepay.merchant.id": [rf"Rp\s?{_NUM}"],
    "id.dana": [rf"(?:menerima|diterima|masuk)[^0-9]{{0,20}}Rp\s?{_NUM}", rf"Rp\s?{_NUM}"],
    "com.bca.msb": [rf"(?:sebesar|senilai)\s+Rp\s?{_NUM}", rf"Rp\s?{_NUM}"],
    "id.bmri.livinmerchant": [rf"Rp\s?{_NUM}"],
    "id.co.bri.merchant": [rf"Rp\s?{_NUM}"],
    "co.id.bankbsi.qrismerchant": [rf"Rp\s?{_NUM}"],
    "com.grab.merchant": [rf"Rp\s?{_NUM}"],
    "com.interactive.qrisid": [rf"Rp\s?{_NUM}"],
    "id.co.speedcash.merchant": [rf"Rp\s?{_NUM}"],
}

_GENERIC = [
    rf"Rp\s?{_NUM}",
    rf"{_NUM}\s*(?:rupiah|IDR)",
    rf"(?:sebesar|senilai|nominal|total)\s+(?:Rp\s?)?{_NUM}",
]


def _to_int(raw) -> int | None:
    # Grup tangkap yang tidak ikut cocok (pola alternasi/opsional)
    # bernilai None; jangan sampai meledak menjadi 500.
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if "," in raw:
        raw = raw.split(",")[0]  # buang desimal ",00"
    raw = raw.replace(".", "")
    if not raw.isdigit():
        return None
    # isdigit() juga menerima digit Unicode non-desimal (mis.
    # superscript "²" atau "①") yang ditolak int() dengan ValueError.
    # Grup tangkap pola kustom bisa menangkap karakter itu dari teks
    # notifikasi; tanpa penjaga ini ValueError lolos menjadi 500 dan
    # event-nya menjadi racun yang diulang HP selamanya.
    try:
        value = int(raw)
    except ValueError:
        return None
    # Nominal pembayaran sah mulai Rp1 (terbukti: pembayaran uji Rp12
    # via DANA) s.d. batas wajar 15 digit (selaras services.MAX_AMOUNT);
    # angka raksasa dari teks notifikasi tidak boleh meluapi INTEGER
    # SQLite saat pencocokan. Pola selalu berjangkar "Rp"/kata nominal,
    # dan pencocokan invoice menuntut nominal persis, jadi batas bawah
    # kecil aman.
    return value if 1 <= value <= 999_999_999_999_999 else None


# Pola kustom dari dashboard dijalankan terhadap teks notifikasi di
# thread server; pola dengan kuantifier bersarang (mis. `(\d+)+$`) bisa
# membuat regex berputar eksponensial (ReDoS) dan menggantung thread.
# Tolak pola yang jelas berisiko dan batasi panjang pola/teks yang dipindai.
_MAX_PATTERN_LEN = 300
_MAX_TEXT_LEN = 2000
_NESTED_QUANT = re.compile(r"\([^()]*[+*][^()]*\)\s*(?:[+*]|\{\d)")


def _pattern_risky(pattern: str) -> bool:
    return len(pattern) > _MAX_PATTERN_LEN or bool(_NESTED_QUANT.search(pattern))


def extract_amount(text: str, pkg: str | None = None,
                   custom_patterns: list[str] | None = None) -> int | None:
    """Kembalikan nominal rupiah bulat pertama yang masuk akal, atau None.

    `custom_patterns` (dari dashboard merchant) dicoba paling dulu, lalu
    pola bawaan per-provider, lalu fallback generik.
    """
    if not text:
        return None
    text = text[:_MAX_TEXT_LEN]
    patterns = [p for p in (custom_patterns or []) if not _pattern_risky(p)] + \
        list(PROVIDER_PATTERNS.get(pkg or "", [])) + _GENERIC
    for pattern in patterns:
        try:
            compiled = re.compile(pattern, flags=re.IGNORECASE)
        except re.error:
            continue
        for match in compiled.finditer(text):
            # Pola kustom bisa punya grup yang tidak ikut cocok (None)
            # pada alternasi; coba tiap grup berurutan, ambil yang
            # pertama terbaca sebagai nominal.
            for group in match.groups():
                value = _to_int(group)
                if value is not None:
                    return value
    return None


def validate_pattern(pattern: str) -> str | None:
    """Balikan pesan error bila pola tidak valid, None bila sah."""
    if len(pattern) > _MAX_PATTERN_LEN:
        return f"Pola terlalu panjang (maksimal {_MAX_PATTERN_LEN} karakter)."
    if _NESTED_QUANT.search(pattern):
        return ("Pola mengandung kuantifier bersarang (mis. (…+)+) yang bisa "
                "membuat pencarian sangat lambat; sederhanakan polanya.")
    try:
        compiled = re.compile(pattern)
    except re.error as e:
        return f"Regex tidak valid: {e}"
    if compiled.groups < 1:
        return "Pola harus punya satu grup tangkap ( … ) untuk nominal."
    return None
