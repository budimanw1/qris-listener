"""QRIS dinamis dari payload statis (EMVCo Merchant-Presented QR).

Mengubah payload QRIS statis menjadi dinamis:
- tag 01 (Point of Initiation Method): "11" (statis) -> "12" (dinamis)
- tag 54 (Transaction Amount): disisipkan/diubah ke nominal tagihan
- tag 63 (CRC): dihitung ulang dengan CRC-16/CCITT-FALSE
"""
from __future__ import annotations


def crc16_ccitt(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def parse_tlv(payload: str) -> list[tuple[str, str]]:
    """Parse payload EMVCo menjadi daftar (tag, value) berurutan."""
    out: list[tuple[str, str]] = []
    i = 0
    while i + 4 <= len(payload):
        tag = payload[i : i + 2]
        length = int(payload[i + 2 : i + 4])
        value = payload[i + 4 : i + 4 + length]
        if len(value) != length:
            raise ValueError(f"TLV rusak di tag {tag}: panjang tidak cocok")
        out.append((tag, value))
        i += 4 + length
    if i != len(payload):
        raise ValueError("payload tidak habis ter-parse sebagai TLV")
    return out


def build_tlv(items: list[tuple[str, str]]) -> str:
    return "".join(f"{tag}{len(value):02d}{value}" for tag, value in items)


def verify_crc(payload: str) -> bool:
    items = parse_tlv(payload)
    if not items or items[-1][0] != "63":
        return False
    body = build_tlv(items[:-1]) + "6304"
    expected = f"{crc16_ccitt(body.encode('ascii')):04X}"
    return items[-1][1].upper() == expected


def make_dynamic(static_payload: str, amount: int) -> str:
    """Hasilkan payload QRIS dinamis dengan nominal `amount` (rupiah bulat)."""
    if amount <= 0:
        raise ValueError("amount harus > 0")
    items = [(t, v) for t, v in parse_tlv(static_payload) if t != "63"]
    tags = dict(items)
    if tags.get("00") != "01":
        raise ValueError("bukan payload EMVCo/QRIS (tag 00 != 01)")

    out: list[tuple[str, str]] = []
    amount_inserted = False
    for tag, value in items:
        if tag == "01":
            out.append(("01", "12"))
        elif tag == "54":
            out.append(("54", str(amount)))
            amount_inserted = True
        else:
            # Sisipkan tag 54 sebelum tag 55+ (tip/convenience) atau sebelum 58
            if not amount_inserted and tag >= "55":
                out.append(("54", str(amount)))
                amount_inserted = True
            out.append((tag, value))
    if not amount_inserted:
        out.append(("54", str(amount)))

    body = build_tlv(out) + "6304"
    return body + f"{crc16_ccitt(body.encode('ascii')):04X}"


def build_static_sample(merchant_name: str = "TOKO TEST", city: str = "JAKARTA") -> str:
    """Payload statis sintetis untuk pengujian (bukan QRIS asli)."""
    merchant_account = build_tlv(
        [("00", "ID.CO.QRIS.WWW"), ("01", "936009150000000000"), ("02", "1234567890")]
    )
    items = [
        ("00", "01"),
        ("01", "11"),
        ("26", merchant_account),
        ("52", "5411"),
        ("53", "360"),
        ("58", "ID"),
        ("59", merchant_name),
        ("60", city),
        ("61", "10110"),
    ]
    body = build_tlv(items) + "6304"
    return body + f"{crc16_ccitt(body.encode('ascii')):04X}"
