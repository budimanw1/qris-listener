#!/usr/bin/env python3
"""Server MCP (Model Context Protocol) untuk Listener QRIS.

Membungkus REST API v2 Listener QRIS sebagai alat MCP, sehingga asisten AI
(Claude Desktop, Muse, dan klien MCP lain) bisa membuat tagihan,
memeriksa status pembayaran, melihat perangkat listener, dan membaca
event pembayaran — cukup dengan perintah bahasa biasa.

Hanya memakai pustaka standar Python (JSON-RPC 2.0 di atas stdio),
tanpa dependensi tambahan.

Konfigurasi lewat variabel lingkungan:
  QRIS_API_BASE  alamat server, mis. https://qris.tokoanda.id
                 (default http://127.0.0.1:8791)
  QRIS_API_KEY   API key merchant dari dashboard (menu Pengaturan).
                 Gunakan key berscope read-only untuk akses lihat-saja,
                 atau key mode uji (qris_test_) untuk simulasi.

Jalankan: python3 qris_mcp_server.py
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

API_BASE = os.environ.get("QRIS_API_BASE", "http://127.0.0.1:8791").rstrip("/")
API_KEY = os.environ.get("QRIS_API_KEY", "")
PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "qris-listener", "version": "0.1.0"}


def api(method: str, path: str, body: dict | None = None) -> tuple[int, object]:
    raw = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API_BASE + path, data=raw, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    if API_KEY:
        req.add_header("Authorization", f"Bearer {API_KEY}")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except Exception:
            return e.code, {"error": f"HTTP {e.code}"}
    except Exception as e:  # jaringan putus, server mati, dll.
        return 0, {"error": f"Tidak bisa menghubungi server: {e}"}


# ---------------------------------------------------------------- alat

def _qs(params: dict) -> str:
    clean = {k: v for k, v in params.items() if v not in (None, "")}
    return ("?" + urllib.parse.urlencode(clean)) if clean else ""


TOOLS = [
    {
        "name": "create_invoice",
        "description": "Buat tagihan QRIS dinamis baru. Mengembalikan invoice "
                       "termasuk payable (nominal + kode unik), qr_string "
                       "untuk ditampilkan sebagai QR, dan pay_url halaman bayar.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "amount": {"type": "integer",
                           "description": "Nominal tagihan dalam rupiah, mis. 50000"},
                "description": {"type": "string",
                                "description": "Keterangan tagihan, mis. 'Top up saldo'"},
                "reference_id": {"type": "string",
                                 "description": "ID referensi dari sistem Anda (opsional)"},
                "expires_in_minutes": {"type": "integer",
                                       "description": "Masa berlaku tagihan dalam menit (opsional)"},
            },
            "required": ["amount"],
        },
        "handler": lambda a: api("POST", "/api/v2/invoices", {
            k: a[k] for k in ("amount", "description", "reference_id",
                              "expires_in_minutes") if a.get(k) is not None}),
    },
    {
        "name": "get_invoice",
        "description": "Ambil detail satu tagihan: status (pending/paid/expired/"
                       "cancelled), nominal, payable, waktu lunas.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "invoice_id": {"type": "string", "description": "ID invoice"},
            },
            "required": ["invoice_id"],
        },
        "handler": lambda a: api("GET", f"/api/v2/invoices/{a['invoice_id']}"),
    },
    {
        "name": "list_invoices",
        "description": "Daftar tagihan terbaru, bisa disaring per status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string",
                           "enum": ["pending", "paid", "expired", "cancelled"],
                           "description": "Saring berdasarkan status (opsional)"},
                "limit": {"type": "integer", "description": "Jumlah maks (default 20)"},
            },
        },
        "handler": lambda a: api("GET", "/api/v2/invoices" + _qs(
            {"status": a.get("status"), "limit": a.get("limit", 20)})),
    },
    {
        "name": "cancel_invoice",
        "description": "Batalkan tagihan yang masih pending.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "invoice_id": {"type": "string", "description": "ID invoice"},
            },
            "required": ["invoice_id"],
        },
        "handler": lambda a: api("POST", f"/api/v2/invoices/{a['invoice_id']}/cancel", {}),
    },
    {
        "name": "simulate_payment",
        "description": "Simulasikan pembayaran lunas untuk tagihan (hanya "
                       "bekerja dengan API key mode uji qris_test_).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "invoice_id": {"type": "string", "description": "ID invoice"},
            },
            "required": ["invoice_id"],
        },
        "handler": lambda a: api("POST", f"/api/v2/invoices/{a['invoice_id']}/simulate", {}),
    },
    {
        "name": "list_qris",
        "description": "Daftar akun QRIS statis milik merchant (label, provider, aktif).",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": lambda a: api("GET", "/api/v2/qris"),
    },
    {
        "name": "list_devices",
        "description": "Daftar HP listener: nama, versi aplikasi, status online "
                       "(kontak dalam 7 menit terakhir), terakhir aktif.",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": lambda a: api("GET", "/api/v2/devices"),
    },
    {
        "name": "list_events",
        "description": "Event pembayaran terbaru (payment.paid, payment.expired, "
                       "device.online/offline, dst.) dari Events API.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "Jumlah maks (default 20)"},
            },
        },
        "handler": lambda a: api("GET", "/api/v2/events" + _qs(
            {"limit": a.get("limit", 20)})),
    },
]

TOOLS_BY_NAME = {t["name"]: t for t in TOOLS}


# ---------------------------------------------------------------- protokol

def send(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def reply(req_id, result: object) -> None:
    send({"jsonrpc": "2.0", "id": req_id, "result": result})


def reply_error(req_id, code: int, message: str) -> None:
    send({"jsonrpc": "2.0", "id": req_id,
          "error": {"code": code, "message": message}})


def handle(req: dict) -> None:
    method = req.get("method", "")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "initialize":
        reply(req_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
        })
    elif method == "ping":
        reply(req_id, {})
    elif method == "tools/list":
        reply(req_id, {"tools": [
            {k: t[k] for k in ("name", "description", "inputSchema")}
            for t in TOOLS]})
    elif method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        tool = TOOLS_BY_NAME.get(name)
        if tool is None:
            reply_error(req_id, -32602, f"Alat tidak dikenal: {name}")
            return
        status, data = tool["handler"](args)
        is_error = status == 0 or status >= 400
        text = json.dumps(data, indent=2, ensure_ascii=False)
        if is_error:
            text = f"HTTP {status}\n{text}"
        reply(req_id, {
            "content": [{"type": "text", "text": text}],
            "isError": is_error,
        })
    elif req_id is not None:  # notifikasi (tanpa id) diabaikan diam-diam
        reply_error(req_id, -32601, f"Metode tidak didukung: {method}")


def main() -> None:
    print(f"qris-listener MCP siap (API: {API_BASE})", file=sys.stderr)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        try:
            handle(req)
        except Exception as e:  # jangan sampai server mati karena satu request
            print(f"error: {e}", file=sys.stderr)
            if req.get("id") is not None:
                reply_error(req["id"], -32603, f"Kesalahan internal: {e}")


if __name__ == "__main__":
    main()
