"""Notifikasi merchant via Telegram / Discord / Slack (fire-and-forget)."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import db
from webhooks import _url_blocked, open_no_redirect


def _post(url: str, payload: dict) -> tuple[str, str]:
    """Kirim POST JSON; kembalikan (jenis_hasil, detail).

    Jenis: "ok" (2xx), "rejected" (HTTP non-2xx, detail = kode status),
    "blocked" (ditolak penjaga SSRF, detail = alasan), "network"
    (timeout/DNS/koneksi gagal, detail = nama exception). Pemanggil
    fire-and-forget boleh mengabaikan hasilnya; tes notifikasi wajib
    meneruskannya agar tidak mengaku terkirim padahal gagal."""
    blocked = _url_blocked(url)  # penjaga SSRF yang sama dengan webhook
    if blocked:
        return "blocked", blocked
    try:
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode(), method="POST")
        req.add_header("Content-Type", "application/json")
        # Tanpa redirect, sama seperti webhook (anti SSRF via 3xx).
        with open_no_redirect(req, timeout=10) as resp:
            status = resp.status
        if 200 <= status < 300:
            return "ok", str(status)
        return "rejected", str(status)
    except urllib.error.HTTPError as e:
        return "rejected", str(e.code)
    except Exception as e:  # timeout, TLS, DNS, koneksi ditolak
        return "network", type(e).__name__


def _rp(amount) -> str:
    return "Rp" + f"{int(amount or 0):,}".replace(",", ".")


def notify(merchant_id: str, event_type: str, data: dict) -> None:
    merchant = db.conn().execute("SELECT * FROM merchants WHERE id=?",
                                 (merchant_id,)).fetchone()
    if merchant is None:
        return
    if event_type == "payment.paid":
        inv = data.get("invoice") or {}
        ref = inv.get("referenceId") or inv.get("description") or inv.get("id", "")[:8]
        text = f"💰 Lunas {_rp(inv.get('payable'))} — {ref}"
    elif event_type == "device.offline":
        dev = data.get("device") or {}
        text = f"⚠️ HP listener offline: {dev.get('name') or dev.get('id', '')[:8]}"
    elif event_type == "device.online":
        dev = data.get("device") or {}
        text = f"✅ HP listener online kembali: {dev.get('name') or dev.get('id', '')[:8]}"
    else:
        return

    def send_all():
        if merchant["telegram_bot_token"] and merchant["telegram_chat_id"]:
            _post(f"https://api.telegram.org/bot{merchant['telegram_bot_token']}/sendMessage",
                  {"chat_id": merchant["telegram_chat_id"], "text": text})
        if merchant["discord_webhook_url"]:
            _post(merchant["discord_webhook_url"], {"content": text})
        if merchant["slack_webhook_url"]:
            _post(merchant["slack_webhook_url"], {"text": text})

    threading.Thread(target=send_all, daemon=True, name="notify").start()


def send_test(merchant_id: str, channel: str) -> tuple[str, str]:
    """Kirim notifikasi tes; kembalikan (jenis_hasil, detail) dari _post,
    atau ("not_configured", "") bila kanal belum diisi."""
    merchant = db.conn().execute("SELECT * FROM merchants WHERE id=?",
                                 (merchant_id,)).fetchone()
    if merchant is None:
        return "not_configured", ""
    text = "🔔 Tes notifikasi QRIS Listener — koneksi berhasil."
    if channel == "telegram":
        if not (merchant["telegram_bot_token"] and merchant["telegram_chat_id"]):
            return "not_configured", ""
        return _post(
            f"https://api.telegram.org/bot{merchant['telegram_bot_token']}/sendMessage",
            {"chat_id": merchant["telegram_chat_id"], "text": text})
    if channel == "discord":
        if not merchant["discord_webhook_url"]:
            return "not_configured", ""
        return _post(merchant["discord_webhook_url"], {"content": text})
    if channel == "slack":
        if not merchant["slack_webhook_url"]:
            return "not_configured", ""
        return _post(merchant["slack_webhook_url"], {"text": text})
    return "not_configured", ""
