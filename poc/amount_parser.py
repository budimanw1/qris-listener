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


def _to_int(raw: str) -> int | None:
    raw = raw.strip()
    if "," in raw:
        raw = raw.split(",")[0]  # buang desimal ",00"
    raw = raw.replace(".", "")
    if not raw.isdigit():
        return None
    value = int(raw)
    return value if value >= 100 else None  # nominal pembayaran masuk akal >= Rp100


def extract_amount(text: str, pkg: str | None = None) -> int | None:
    """Kembalikan nominal rupiah bulat pertama yang masuk akal, atau None."""
    if not text:
        return None
    patterns = list(PROVIDER_PATTERNS.get(pkg or "", [])) + _GENERIC
    for pattern in patterns:
        for match in re.finditer(pattern, text, flags=re.IGNORECASE):
            value = _to_int(match.group(1))
            if value is not None:
                return value
    return None
