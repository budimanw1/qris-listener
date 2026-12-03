"""Uji REST API v2: 201+Location, idempotency, pagination, ETag,
problem+json, cancel, OpenAPI. Jalankan: python3 test_api_v2.py
"""
from __future__ import annotations

import base64
import http.cookiejar
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
from qris import build_static_sample  # noqa: E402

PASS = []


def check(name, cond, extra=""):
    PASS.append(cond)
    print(f"{'OK ' if cond else 'GAGAL'} {name} {extra}")
    assert cond, name


DB_FILE = os.path.join(os.path.dirname(__file__), "test_v2.db")
if os.path.exists(DB_FILE):
    os.remove(DB_FILE)
env = dict(os.environ, DB_PATH=DB_FILE, PORT="8798", HOST="127.0.0.1", ALLOW_REGISTRATION="1", ALLOW_LOCAL_WEBHOOKS="1", BACKUP_INTERVAL_HOURS="0")
proc = subprocess.Popen([sys.executable, "main.py"], cwd=os.path.dirname(__file__),
                        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
BASE = "http://127.0.0.1:8798"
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
        body = urllib.parse.urlencode(data).encode() if data else None
        r = urllib.request.Request(BASE + path, data=body, method=method)
        try:
            with opener.open(r) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    _, reg_html = form("POST", "/register", {"name": "Toko V2",
                                             "email": "v2@test.id",
                                             "password": "password123"})
    # Key utama hanya tampil sekali di respons register (hash di server).
    api_key = re.search(r"API key utama Anda[^<]*<code>(qris_[^<]+)</code>",
                        reg_html).group(1)
    _, html_text = form("GET", "/qris")
    csrf = re.search(r"name='csrf' value='([^']+)'", html_text).group(1)
    form("POST", "/qris", {"csrf": csrf, "label": "QRIS", "provider": "dana",
                           "static_payload": build_static_sample()})
    _, html_text = form("GET", "/settings/api-key")
    check("key utama tidak tampil lagi di settings",
          api_key not in html_text and "data-key=" not in html_text)

    def api(method, path, body=None, headers=None, key="__default__"):
        raw = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(BASE + path, data=raw, method=method)
        r.add_header("Content-Type", "application/json")
        if key == "__default__":
            r.add_header("X-API-Key", api_key)
        elif key:
            r.add_header("Authorization", f"Bearer {key}")
        for k, v in (headers or {}).items():
            r.add_header(k, v)
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, dict(resp.headers), resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode()

    # 401 problem+json
    status, headers, text = api("GET", "/api/v2/invoices", key=None)
    check("401 tanpa API key", status == 401)
    check("401 problem+json", headers.get("Content-Type") == "application/problem+json"
          and json.loads(text)["code"] == "unauthorized")

    # 422 validasi
    status, _, text = api("POST", "/api/v2/invoices", {"amount": -5})
    check("422 amount invalid", status == 422
          and json.loads(text)["errors"][0]["field"] == "amount")

    # tipe salah (list/dict) tidak boleh 500 binding SQLite
    status, _, text = api("POST", "/api/v2/invoices",
                          {"amount": 50000, "qris_id": ["x"]})
    check("422 qris_id bukan string", status == 422
          and json.loads(text)["errors"][0]["field"] == "qris_id")

    # require_detection harus boolean (OpenAPI: type boolean): string
    # "false" tidak boleh terbaca True oleh bool() — klien yang salah
    # tipe harus menerima 422, bukan perilaku require_detection aktif.
    status, _, text = api("POST", "/api/v2/invoices",
                          {"amount": 50000, "require_detection": "false"})
    check("422 require_detection bukan boolean", status == 422
          and json.loads(text)["errors"][0]["field"] == "require_detection")
    # Boolean false sah: dengan amount ikut salah, satu-satunya error
    # field harus amount (tanpa membuat invoice agar hitungan
    # pagination di bawah tidak bergeser).
    status, _, text = api("POST", "/api/v2/invoices",
                          {"amount": -1, "require_detection": False})
    check("require_detection false boolean lolos validasi", status == 422
          and [e["field"] for e in json.loads(text)["errors"]] == ["amount"])
    status, _, text = api("POST", "/api/v1/invoices",
                          {"amount": 50000, "description": ["halo"]})
    check("400 v1 description bukan string", status == 400
          and json.loads(text)["code"] == "description_invalid")

    # Surrogate tunggal dari JSON (escape \ud800) tidak bisa di-encode
    # UTF-8: binding SQLite meledak UnicodeEncodeError. Harus ditolak
    # dengan kode field bersih, bukan pesan codec mentah / 500.
    _sur = "\ud800"
    status, _, text = api("POST", "/api/v2/invoices",
                          {"amount": 50000, "description": "Topup " + _sur})
    check("422 v2 description surrogate", status == 422
          and json.loads(text)["code"] == "description_invalid", text[:200])
    status, _, text = api("POST", "/api/v2/invoices",
                          {"amount": 50000, "qris_id": "x" + _sur})
    check("422 v2 qris_id surrogate", status == 422
          and json.loads(text)["code"] == "qris_not_found", text[:200])
    status, _, text = api("POST", "/api/v1/invoices",
                          {"amount": 50000, "description": "Topup " + _sur})
    check("400 v1 description surrogate", status == 400
          and json.loads(text)["code"] == "description_invalid", text[:200])

    # 201 + Location + resource snake_case
    status, headers, text = api("POST", "/api/v2/invoices",
                                {"amount": 50000, "description": "Topup"},
                                headers={"Idempotency-Key": "order-1"})
    inv = json.loads(text)
    check("201 buat invoice", status == 201)
    check("Location header", headers.get("Location") == f"/api/v2/invoices/{inv['id']}")
    check("resource snake_case + ISO", inv["payable"] == 50000 + inv["unique_code"]
          and inv["currency"] == "IDR" and inv["created_at"].endswith("Z")
          and bool(inv["qr_string"]))
    check("header rate limit", headers.get("RateLimit-Limit") == "120")

    # idempotency replay
    status, headers, text2 = api("POST", "/api/v2/invoices",
                                 {"amount": 50000, "description": "Topup"},
                                 headers={"Idempotency-Key": "order-1"})
    check("idempotency replay", status == 201 and json.loads(text2)["id"] == inv["id"]
          and headers.get("Idempotency-Replayed") == "true")

    # idempotency conflict
    status, _, text = api("POST", "/api/v2/invoices", {"amount": 9999},
                          headers={"Idempotency-Key": "order-1"})
    check("idempotency conflict 422", status == 422
          and json.loads(text)["code"] == "idempotency_key_reused")

    # Bearer auth
    status, _, _ = api("GET", "/api/v2/invoices", key=api_key)
    check("Bearer auth", status == 200)

    # pagination
    for i in range(2):
        api("POST", "/api/v2/invoices", {"amount": 1000 + i})
    status, _, text = api("GET", "/api/v2/invoices?limit=2")
    page1 = json.loads(text)
    check("halaman 1", len(page1["data"]) == 2 and page1["pagination"]["has_more"])
    cursor = page1["pagination"]["next_cursor"]
    status, _, text = api("GET", f"/api/v2/invoices?limit=2&cursor={cursor}")
    page2 = json.loads(text)
    ids1 = {d["id"] for d in page1["data"]}
    ids2 = {d["id"] for d in page2["data"]}
    check("halaman 2 tanpa tumpang tindih", len(page2["data"]) == 1 and not (ids1 & ids2))

    # Regresi: kursor rekayasa dengan created_at raksasa/negatif harus
    # 422, bukan 500 (OverflowError saat binding SQLite).
    for _label, _ts in (("raksasa", 10 ** 30), ("negatif", -5)):
        _cur = base64.urlsafe_b64encode(f"{_ts}|x".encode()).decode()
        status, _, text = api("GET", f"/api/v2/invoices?cursor={_cur}")
        check(f"kursor created_at {_label} 422", status == 422
              and json.loads(text)["errors"][0]["field"] == "cursor",
              f"status={status}")

    # idempotency bersamaan: kunci sama dari banyak thread sekaligus
    # harus menghasilkan tepat satu invoice (race cek-lalu-buat).
    hasil_bersamaan = []
    penghalang = threading.Barrier(16)

    def buat_bersamaan():
        penghalang.wait()
        hasil_bersamaan.append(api(
            "POST", "/api/v2/invoices", {"amount": 77000},
            headers={"Idempotency-Key": "order-race"}))

    utas = [threading.Thread(target=buat_bersamaan) for _ in range(16)]
    for t in utas:
        t.start()
    for t in utas:
        t.join()
    id_bersamaan = {json.loads(t[2])["id"] for t in hasil_bersamaan}
    check("idempotency bersamaan 1 invoice",
          all(t[0] == 201 for t in hasil_bersamaan) and len(id_bersamaan) == 1,
          f"ids={len(id_bersamaan)}")

    # filter status
    status, _, text = api("GET", "/api/v2/invoices?status=pending")
    check("filter status", all(d["status"] == "pending" for d in json.loads(text)["data"]))

    # ETag / 304
    status, headers, _ = api("GET", f"/api/v2/invoices/{inv['id']}")
    etag = headers.get("ETag")
    check("ETag ada", bool(etag))
    status, _, _ = api("GET", f"/api/v2/invoices/{inv['id']}",
                       headers={"If-None-Match": etag})
    check("304 If-None-Match", status == 304)

    # 404 problem
    status, _, text = api("GET", "/api/v2/invoices/tidakada")
    check("404 problem", status == 404 and json.loads(text)["code"] == "invoice_not_found")

    # cancel + 409
    status, _, text = api("POST", f"/api/v2/invoices/{inv['id']}/cancel")
    check("cancel 200", status == 200 and json.loads(text)["status"] == "cancelled")
    status, _, _ = api("POST", f"/api/v2/invoices/{inv['id']}/cancel")
    check("cancel lagi 409", status == 409)

    # OpenAPI + docs
    status, _, text = api("GET", "/api/v2/openapi.json", key=None)
    spec = json.loads(text)
    check("openapi 3.1", status == 200 and spec["openapi"] == "3.1.0"
          and "/api/v2/invoices" in spec["paths"])
    status, _, text = api("GET", "/api/docs", key=None)
    check("halaman docs", status == 200 and "swagger-ui" in text)

    # --- Regresi API key ter-hash (audit enterprise 2026-12-02) ---
    import hashlib as _hl
    import sqlite3 as _sq

    def _dbq(sql, params=()):
        conn = _sq.connect(DB_FILE)
        conn.row_factory = _sq.Row
        rows = conn.execute(sql, params).fetchall()
        conn.close()
        return rows

    def _csrf_of(html_text):
        return re.search(r"name='csrf' value='([^']+)'", html_text).group(1)

    _banner = r"API key baru \(simpan sekarang[^<]*<code>(qris_[^<]+)</code>"

    # (a) DB tidak mengandung plaintext key utama
    mrow = _dbq("SELECT api_key, api_key_hash, api_key_prefix, api_key_last4 "
                "FROM merchants WHERE email='v2@test.id'")[0]
    check("DB: key utama ter-hash, plaintext hilang",
          mrow["api_key"].startswith("hashed:")
          and mrow["api_key_hash"] == _hl.sha256(api_key.encode()).hexdigest()
          and mrow["api_key_prefix"] == "qris_"
          and mrow["api_key_last4"] == api_key[-4:])

    # buat key tambahan K1
    _, h = form("GET", "/settings/api-keys")
    _, h = form("POST", "/settings/api-keys",
                [("csrf", _csrf_of(h)), ("name", "rotasi-uji"),
                 ("mode", "live"), ("scopes", "invoices:read"),
                 ("scopes", "invoices:write"), ("scopes", "events:read")])
    k1 = re.search(_banner, h).group(1)
    k1row = _dbq("SELECT * FROM api_keys WHERE name='rotasi-uji'")[0]
    k1_id = k1row["id"]
    check("DB: key tambahan ter-hash, plaintext hilang",
          k1row["key"].startswith("hashed:")
          and k1row["key_hash"] == _hl.sha256(k1.encode()).hexdigest()
          and k1 not in str(tuple(k1row)))

    # (e) last_used_at terisi setelah request (key tambahan + utama)
    status, _, _ = api("GET", "/api/v2/invoices", key=k1)
    k1_used = _dbq("SELECT last_used_at FROM api_keys WHERE id=?",
                   (k1_id,))[0]["last_used_at"]
    main_used = _dbq("SELECT api_key_last_used_at FROM merchants "
                     "WHERE email='v2@test.id'")[0]["api_key_last_used_at"]
    check("last_used_at terisi (key tambahan + utama)",
          status == 200 and k1_used and main_used)

    # (d) rotasi: key baru jalan, key lama masih jalan dalam tenggang
    _, h = form("GET", "/settings/api-keys")
    _, h = form("POST", f"/settings/api-keys/{k1_id}/rotate",
                {"csrf": _csrf_of(h)})
    k2 = re.search(_banner, h).group(1)
    s1, _, _ = api("GET", "/api/v2/invoices", key=k1)
    s2, _, _ = api("GET", "/api/v2/invoices", key=k2)
    old_exp = _dbq("SELECT expires_at FROM api_keys WHERE id=?",
                   (k1_id,))[0]["expires_at"]
    check("rotasi: key lama + baru jalan, tenggang 24 jam",
          s1 == 200 and s2 == 200 and old_exp
          and abs(old_exp - (time.time() * 1000 + 24 * 3600 * 1000)) < 180_000)

    # (c) key kedaluwarsa ditolak 401, key baru tetap 200
    conn = _sq.connect(DB_FILE)
    conn.execute("UPDATE api_keys SET expires_at=1 WHERE id=?", (k1_id,))
    conn.commit()
    conn.close()
    s1, _, _ = api("GET", "/api/v2/invoices", key=k1)
    s2, _, _ = api("GET", "/api/v2/invoices", key=k2)
    check("key kedaluwarsa 401, key baru tetap 200", s1 == 401 and s2 == 200)

    # (f)+(g) batas per-QRIS: cancel & events
    _, h = form("GET", "/qris")
    form("POST", "/qris", {"csrf": _csrf_of(h), "label": "QRIS 2",
                           "provider": "dana",
                           "static_payload": build_static_sample()})
    _, _, text = api("GET", "/api/v2/qris")
    qris_ids = [r["id"] for r in json.loads(text)["data"]]
    q1, q2 = qris_ids[0], qris_ids[1]
    _, h = form("GET", "/settings/api-keys")
    _, h = form("POST", "/settings/api-keys",
                [("csrf", _csrf_of(h)), ("name", "terbatas"),
                 ("mode", "live"), ("scopes", "invoices:read"),
                 ("scopes", "invoices:write"), ("scopes", "events:read"),
                 ("qris_ids", q1)])
    rk = re.search(_banner, h).group(1)
    _, _, t = api("POST", "/api/v2/invoices", {"amount": 11000, "qris_id": q2})
    inv_q2 = json.loads(t)["id"]
    _, _, t = api("POST", "/api/v2/invoices", {"amount": 12000, "qris_id": q1})
    inv_q1 = json.loads(t)["id"]
    s, _, _ = api("POST", f"/api/v2/invoices/{inv_q2}/cancel", key=rk)
    check("cancel di luar batas QRIS -> 404", s == 404)
    s, _, _ = api("POST", f"/api/v2/invoices/{inv_q1}/cancel", key=rk)
    check("cancel di dalam batas QRIS -> 200", s == 200)
    api("POST", f"/api/v2/invoices/{inv_q2}/cancel")
    _, _, t = api("GET", "/api/v2/events?types=payment.cancelled", key=rk)
    ev_invoices = [e["data"]["invoice"]["id"]
                   for e in json.loads(t)["events"]
                   if (e.get("data") or {}).get("invoice")]
    check("events terfilter batas QRIS",
          inv_q1 in ev_invoices and inv_q2 not in ev_invoices)

    # Kursor events key terbatas tidak boleh melompati event yang belum
    # diperiksa: event paid sintetis [q1,q2,q2,q2,q1] diambil limit=1
    # dua halaman -> kedua event q1 terkirim berurutan, tidak ada yang
    # hilang di tengah.
    _mid = _dbq("SELECT id FROM merchants WHERE email='v2@test.id'")[0]["id"]
    _conn = _sq.connect(DB_FILE)
    _base = int(time.time() * 1000)
    for _i, _inv in enumerate([inv_q1, inv_q2, inv_q2, inv_q2, inv_q1]):
        _eid = "evt_" + os.urandom(16).hex()
        _conn.execute(
            "INSERT INTO api_events (id, merchant_id, type, livemode, data,"
            " created_at) VALUES (?,?,?,?,?,?)",
            (_eid, _mid, "payment.paid", 1,
             json.dumps({"id": _eid, "type": "payment.paid", "livemode": True,
                         "data": {"invoice": {"id": _inv}}}),
             _base + _i * 1000))
    _conn.commit()
    _conn.close()
    _, _, t = api("GET", "/api/v2/events?types=payment.paid&limit=1", key=rk)
    _p1 = json.loads(t)
    _, _, t = api("GET", "/api/v2/events?types=payment.paid&limit=1"
                         f"&after={_p1['next']}", key=rk)
    _p2 = json.loads(t)
    _got = [e["data"]["invoice"]["id"] for e in _p1["events"] + _p2["events"]]
    check("events terbatas: kursor tidak melompati event",
          _got == [inv_q1, inv_q1])

    # (g2) filter types Events API: duplikat dideduplikasi (hasil sama
    # seperti satu tipe) dan >20 tipe berbeda ditolak 422, bukan klausa
    # IN raksasa.
    _, _, _t1 = api("GET", "/api/v2/events?types=payment.paid", key=rk)
    _, _, _t2 = api(
        "GET", "/api/v2/events?types=payment.paid,payment.paid,payment.paid",
        key=rk)
    check("events types duplikat dideduplikasi",
          json.loads(_t1)["events"] == json.loads(_t2)["events"])
    _many = ",".join(f"tipe{i}" for i in range(21))
    _s_many, _, _ = api("GET", f"/api/v2/events?types={_many}", key=rk)
    check("events types >20 ditolak 422", _s_many == 422)

    # (h) rate limit per key (unit): kuota key A habis tak memblokir B
    import http_app as _ha  # noqa: E402
    _h = object.__new__(_ha.Handler)
    ok_a = [_h._v2_rate_limit("key:ujiA")[0] for _ in range(121)]
    ok_b, _ = _h._v2_rate_limit("key:ujiB")
    check("rate limit per key: A habis, B tetap jalan",
          ok_a[119] and not ok_a[120] and ok_b)

    # (i) API merchant v1 juga ber-rate-limit (120/menit per merchant):
    # request pertama lolos, lalu muncul 429; bucket v2 tidak ikut habis.
    v1_statuses = [api("GET", "/api/v1/invoices")[0] for _ in range(130)]
    s_v2, _, _ = api("GET", "/api/v2/invoices")
    check("rate limit API v1: 200 lalu 429, v2 tetap jalan",
          v1_statuses[0] == 200 and 429 in v1_statuses and s_v2 == 200)

    print(f"\nSemua {len(PASS)} pemeriksaan API v2 lolos.")
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
