"""Uji server MCP: jalankan server API + server MCP, lalu panggil alat
lewat JSON-RPC stdio. Jalankan: python3 test_mcp.py"""
from __future__ import annotations

import http.cookiejar
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "..", "server")
sys.path.insert(0, SERVER)
from qris import build_static_sample  # noqa: E402

PASS = []


def check(name, cond, extra=""):
    PASS.append(cond)
    print(f"{'OK ' if cond else 'GAGAL'} {name} {extra}")
    assert cond, name


DB_FILE = os.path.join(SERVER, "test_mcp.db")
if os.path.exists(DB_FILE):
    os.remove(DB_FILE)
env = dict(os.environ, DB_PATH=DB_FILE, PORT="8797", HOST="127.0.0.1")
proc = subprocess.Popen([sys.executable, "main.py"], cwd=SERVER, env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
BASE = "http://127.0.0.1:8797"
try:
    for _ in range(50):
        try:
            urllib.request.urlopen(BASE + "/healthz", timeout=1)
            break
        except Exception:
            time.sleep(0.2)

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def form(method, path, data=None):
        body = urllib.parse.urlencode(data, doseq=True).encode() if data else None
        r = urllib.request.Request(BASE + path, data=body, method=method)
        try:
            with opener.open(r) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    form("POST", "/register", {"name": "Toko MCP", "email": "mcp@test.id",
                               "password": "password123"})
    _, html_text = form("GET", "/qris")
    csrf = re.search(r"name='csrf' value='([^']+)'", html_text).group(1)
    form("POST", "/qris", {"csrf": csrf, "label": "QRIS", "provider": "dana",
                           "static_payload": build_static_sample()})
    # API key mode uji untuk simulate
    _, html_text = form("GET", "/settings")
    csrf = re.search(r"name='csrf' value='([^']+)'", html_text).group(1)
    _, html_text = form("POST", "/settings/api-keys",
                        {"csrf": csrf, "label": "mcp-test", "mode": "test",
                         "scopes": ["invoices:read", "invoices:write",
                                    "events:read"]})
    m = re.search(r"qris_test_[A-Za-z0-9_\-]+", html_text)
    check("api key mode uji dibuat", bool(m))
    test_key = m.group(0)

    # --- jalankan server MCP ---
    mcp_env = dict(os.environ, QRIS_API_BASE=BASE, QRIS_API_KEY=test_key)
    mcp = subprocess.Popen([sys.executable, os.path.join(HERE, "qris_mcp_server.py")],
                           stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, text=True, env=mcp_env)
    seq = [0]

    def rpc(method, params=None):
        seq[0] += 1
        mcp.stdin.write(json.dumps({"jsonrpc": "2.0", "id": seq[0],
                                    "method": method, "params": params or {}}) + "\n")
        mcp.stdin.flush()
        return json.loads(mcp.stdout.readline())

    def call(name, args=None):
        r = rpc("tools/call", {"name": name, "arguments": args or {}})
        return r["result"]

    r = rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                           "clientInfo": {"name": "uji", "version": "0"}})
    check("initialize", r["result"]["serverInfo"]["name"] == "qris-listener")

    r = rpc("tools/list")
    names = [t["name"] for t in r["result"]["tools"]]
    check("tools/list 8 alat", len(names) == 8, str(names))

    res = call("create_invoice", {"amount": 25000, "description": "Top up MCP"})
    check("create_invoice tidak error", not res["isError"], res["content"][0]["text"][:120])
    inv = json.loads(res["content"][0]["text"])
    inv_id = inv["id"]
    check("invoice punya payable & qr_string",
          inv.get("payable", 0) > 25000 and bool(inv.get("qr_string") or inv.get("qrString")))

    res = call("get_invoice", {"invoice_id": inv_id})
    got = json.loads(res["content"][0]["text"])
    check("get_invoice pending", got.get("status") == "pending")

    res = call("simulate_payment", {"invoice_id": inv_id})
    check("simulate_payment tidak error", not res["isError"], res["content"][0]["text"][:120])

    res = call("get_invoice", {"invoice_id": inv_id})
    got = json.loads(res["content"][0]["text"])
    check("invoice lunas setelah simulate", got.get("status") == "paid", str(got.get("status")))

    res = call("list_invoices", {"status": "paid", "limit": 5})
    check("list_invoices paid", not res["isError"] and inv_id in res["content"][0]["text"])

    res = call("list_qris")
    check("list_qris", not res["isError"] and "QRIS" in res["content"][0]["text"])

    res = call("list_devices")
    check("list_devices", not res["isError"])

    res = call("list_events", {"limit": 5})
    check("list_events", not res["isError"])

    res = call("get_invoice", {"invoice_id": "tidak-ada"})
    check("invoice tidak ada -> isError", res["isError"])

    mcp.stdin.close()
    mcp.terminate()
    print(f"\nSemua {len(PASS)} pemeriksaan MCP lolos.")
finally:
    proc.terminate()
    if os.path.exists(DB_FILE):
        os.remove(DB_FILE)
