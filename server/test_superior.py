"""Uji fitur unggulan: parser kustom, payment link, rotasi QRIS, paket
ekstra, unmatched manual, analitik + CSV, replay webhook, notifikasi
Discord. Jalankan: python3 test_superior.py
"""
from __future__ import annotations

import base64
import hashlib
import hmac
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
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(__file__))
from qris import build_static_sample  # noqa: E402

PASS = []


def check(name, cond, extra=""):
    PASS.append(cond)
    print(f"{'OK ' if cond else 'GAGAL'} {name} {extra}")
    assert cond, name


received = []


class HookHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        received.append({"path": self.path, "body": body})
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


hook_httpd = HTTPServer(("127.0.0.1", 0), HookHandler)
threading.Thread(target=hook_httpd.serve_forever, daemon=True).start()
HOOK = f"http://127.0.0.1:{hook_httpd.server_address[1]}"

DB_FILE = os.path.join(os.path.dirname(__file__), "test_superior.db")
if os.path.exists(DB_FILE):
    os.remove(DB_FILE)
env = dict(os.environ, DB_PATH=DB_FILE, PORT="8792", HOST="127.0.0.1")
proc = subprocess.Popen([sys.executable, "main.py"], cwd=os.path.dirname(__file__),
                        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
BASE = "http://127.0.0.1:8792"
try:
    for _ in range(50):
        try:
            urllib.request.urlopen(BASE + "/healthz", timeout=1)
            break
        except Exception:
            time.sleep(0.2)

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def form(method, path, data=None, follow=True):
        body = urllib.parse.urlencode(data, doseq=True).encode() if data else None
        r = urllib.request.Request(BASE + path, data=body, method=method)
        try:
            with opener.open(r) as resp:
                return resp.status, resp.read().decode(), resp.geturl()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), ""

    def csrf_of(html_text):
        return re.search(r"name='csrf' value='([^']+)'", html_text).group(1)

    _, reg_html, _ = form("POST", "/register", {"name": "Toko Unggul",
                                                "email": "sup@test.id",
                                                "password": "password123"})
    # Key utama hanya tampil sekali di respons register (hash di server).
    api_key = re.search(r"API key utama Anda[^<]*<code>(qris_[^<]+)</code>",
                        reg_html).group(1)
    # dua QRIS untuk rotasi
    for label in ("QRIS A", "QRIS B"):
        _, h, _ = form("GET", "/qris")
        form("POST", "/qris", {"csrf": csrf_of(h), "label": label, "provider": "dana",
                               "static_payload": build_static_sample()})

    # pengaturan: strategi round_robin + paket ekstra + discord + branding
    _, h, _ = form("GET", "/settings/profil")
    form("POST", "/settings", {
        "csrf": csrf_of(h), "name": "Toko Unggul", "webhook_url": "",
        "webhook_secret": "", "telegram_bot_token": "", "telegram_chat_id": "",
        "discord_webhook_url": HOOK + "/discord", "slack_webhook_url": "",
        "brand_color": "#123456", "brand_logo": "",
        "qris_strategy": "round_robin", "extra_packages": "com.contoh.ewallet"})
    _, h, _ = form("GET", "/settings/profil")

    def api(method, path, body=None, key=None):
        raw = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(BASE + path, data=raw, method=method)
        r.add_header("Content-Type", "application/json")
        if key:
            r.add_header("Authorization", f"Bearer {key}")
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    # rotasi QRIS
    _, t1 = api("POST", "/api/v2/invoices", {"amount": 10000}, key=api_key)
    _, t2 = api("POST", "/api/v2/invoices", {"amount": 10000}, key=api_key)
    labels = {json.loads(t1)["qris_label"], json.loads(t2)["qris_label"]}
    check("rotasi QRIS bergiliran", labels == {"QRIS A", "QRIS B"}, str(labels))

    # parser kustom: simpan + uji
    _, h, _ = form("GET", "/parser")
    form("POST", "/parser", {"csrf": csrf_of(h), "pkg": "id.dana",
                             "pattern": r"menerima\s+(\d[\d.]*)"})
    _, h, _ = form("GET", "/parser")
    form("POST", "/parser", {"csrf": csrf_of(h), "pkg": "com.contoh.ewallet",
                             "pattern": r"menerima\s+(\d[\d.]*)"})
    _, h, _ = form("GET", "/parser")
    _, h, _ = form("POST", "/parser/test",
                   {"csrf": csrf_of(h), "pkg": "id.dana",
                    "sample": "DANA: kamu menerima 75.500 dari Budi"})
    check("uji parser kustom", "Rp75.500" in h)
    # regresi: pola alternasi dengan grup yang tidak ikut cocok (None)
    # tidak boleh 500 dan nominal dari grup kedua harus terbaca
    _, h, _ = form("GET", "/parser")
    form("POST", "/parser", {"csrf": csrf_of(h), "pkg": "id.dana",
                             "pattern": r"(?:Rp\s?(\d+)|(\d+)\s*rupiah)"})
    _, h, _ = form("GET", "/parser")
    _, h, _ = form("POST", "/parser/test",
                   {"csrf": csrf_of(h), "pkg": "id.dana",
                    "sample": "Pembayaran 50000 rupiah diterima"})
    check("parser alternasi grup kosong tidak 500", "Rp50.000" in h)
    # pola tanpa grup tangkap harus ditolak saat disimpan dengan pesan
    # jelas (validasi mensyaratkan satu grup untuk nominal), bukan
    # tersimpan lalu diam-diam tidak pernah cocok
    _, h, _ = form("GET", "/parser")
    _, h, _ = form("POST", "/parser",
                   {"csrf": csrf_of(h), "pkg": "id.dana",
                    "pattern": r"Rp\s?[\d.]+"})
    check("pola tanpa grup tangkap ditolak jelas",
          "satu grup tangkap" in h)
    _, h, _ = form("GET", "/parser")
    form("POST", "/parser", {"csrf": csrf_of(h), "pkg": "id.dana",
                             "pattern": r"menerima\s+(\d[\d.]*)"})
    _, h, _ = form("GET", "/parser")
    status, h, _ = form("POST", "/parser",
                        {"csrf": csrf_of(h), "pkg": "id.dana", "pattern": "([rusak"})
    check("regex rusak ditolak", "Regex tidak valid" in h)

    # pairing + event paket ekstra dengan pola kustom
    _, h, _ = form("GET", "/devices")
    _, h, _ = form("POST", "/devices/pair-code", {"csrf": csrf_of(h)})
    pair_code = re.search(r"id='pair-code'>([A-Z0-9]+)<", h).group(1)

    def listener(method, path, body, device=None):
        raw = json.dumps(body).encode()
        r = urllib.request.Request(BASE + path, data=raw, method=method)
        r.add_header("Content-Type", "application/json")
        if device:
            ts = str(int(time.time()))
            sig = hmac.new(device["secret"],
                           f"{ts}\n{method}\n{path}\n{raw.decode()}".encode(),
                           hashlib.sha256).hexdigest()
            r.add_header("X-KQ-Device", device["id"])
            r.add_header("X-KQ-Timestamp", ts)
            r.add_header("X-KQ-Signature", sig)
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    _, paired = listener("POST", "/v1/listener/pair",
                         {"code": pair_code, "name": "HP", "appVersion": "0.1.0",
                          "deviceHash": "x"})
    device = {"id": paired["deviceId"],
              "secret": base64.urlsafe_b64decode(paired["deviceSecret"] + "==")}
    check("paket ekstra di config", "com.contoh.ewallet" in paired["config"]["packages"])

    _, t = api("POST", "/api/v2/invoices", {"amount": 20000}, key=api_key)
    inv = json.loads(t)
    payable_idr = f"{inv['payable']:,}".replace(",", ".")
    ev = {"id": str(uuid.uuid4()), "pkg": "com.contoh.ewallet", "title": "Contoh",
          "text": f"kamu menerima {payable_idr} dari Budi", "bigText": "",
          "subText": "", "lines": "", "groupSummary": False,
          "postedAt": int(time.time() * 1000), "queuedAt": int(time.time() * 1000)}
    _, result = listener("POST", "/v1/listener/events", {"events": [ev]}, device)
    check("event paket ekstra + pola kustom -> paid",
          result["results"][0]["outcome"] == "paid", str(result))

    # notifikasi Discord terkirim (tunggu pesan lunas, bukan sekadar online)
    for _ in range(50):
        if any(r["path"] == "/discord" and b"Lunas" in r["body"] for r in received):
            break
        time.sleep(0.2)
    check("notifikasi Discord lunas",
          any(r["path"] == "/discord" and b"Lunas" in r["body"] for r in received))

    # unmatched -> cocokkan manual
    _, t = api("POST", "/api/v2/invoices", {"amount": 30000}, key=api_key)
    inv2 = json.loads(t)
    ev2 = dict(ev, id=str(uuid.uuid4()),
               text=f"kamu menerima {inv2['payable'] + 7} dari Budi")
    _, result = listener("POST", "/v1/listener/events", {"events": [ev2]}, device)
    check("event unmatched", result["results"][0]["outcome"] == "unmatched")
    _, h, _ = form("GET", "/events?filter=unmatched")
    check("halaman unmatched + form cocokkan", "Cocokkan" in h)
    _, _, _ = form("POST", f"/events/{ev2['id']}/match",
                   {"csrf": csrf_of(h), "invoice_id": inv2["id"]})
    _, t = api("GET", f"/api/v2/invoices/{inv2['id']}", key=api_key)
    check("cocok manual -> paid", json.loads(t)["status"] == "paid")

    # payment link
    _, h, _ = form("GET", "/links")
    form("POST", "/links", {"csrf": csrf_of(h), "title": "Donasi",
                            "slug": "donasi", "fixed_amount": "",
                            "description": "Untuk kas"})
    status, h, _ = form("GET", "/l/donasi")
    check("halaman link bayar publik", status == 200 and "Donasi" in h)
    status, h, url = form("POST", "/l/donasi", {"amount": "15000", "note": "semangat"})
    check("link bayar -> halaman pay", "/pay/" in url and "15." in h)

    # analitik + CSV
    status, h, _ = form("GET", "/analytics")
    check("halaman analitik", status == 200 and "Konversi 30 hari" in h
          and "HP listener terhubung" in h)
    status, h, _ = form("GET", "/invoices/export.csv")
    check("ekspor CSV", status == 200 and h.startswith("id,reference_id"))

    # webhook: endpoint + tes + replay
    _, h, _ = form("GET", "/settings/webhook")
    form("POST", "/settings/webhook-endpoints",
         {"csrf": csrf_of(h), "url": HOOK + "/hook", "events": "*"})
    _, h, _ = form("GET", "/settings/webhook")
    ep_id = re.search(r"/settings/webhook-endpoints/([0-9a-f]+)/test", h).group(1)
    form("POST", f"/settings/webhook-endpoints/{ep_id}/test", {"csrf": csrf_of(h)})
    for _ in range(25):
        if any(r["path"] == "/hook" for r in received):
            break
        time.sleep(0.2)
    check("tes kirim webhook", any(r["path"] == "/hook" for r in received))
    _, h, _ = form("GET", "/webhooks")
    delivery_id = re.search(r"/webhooks/([0-9a-f]+)/replay", h).group(1)
    before = len([r for r in received if r["path"] == "/hook"])
    form("POST", f"/webhooks/{delivery_id}/replay", {"csrf": csrf_of(h)})
    for _ in range(25):
        if len([r for r in received if r["path"] == "/hook"]) > before:
            break
        time.sleep(0.2)
    check("replay webhook terkirim lagi",
          len([r for r in received if r["path"] == "/hook"]) > before)

    # --- regresi perbaikan halaman Pengaturan (audit Siwa) ---
    def settings_csrf():
        _, hh, _ = form("GET", "/settings")
        return csrf_of(hh), hh

    def profile_payload(csrf, **over):
        data = {"csrf": csrf, "name": "Toko Unggul", "webhook_url": "",
                "webhook_secret": "", "telegram_bot_token": "",
                "telegram_chat_id": "", "discord_webhook_url": "",
                "slack_webhook_url": "", "brand_color": "#123456",
                "brand_logo": "", "qris_strategy": "round_robin",
                "extra_packages": "com.contoh.ewallet"}
        data.update(over)
        return data

    csrf, _ = settings_csrf()
    _, h, _ = form("POST", "/settings", profile_payload(csrf, name=""))
    check("nama kosong ditolak dgn banner err", "class='err'" in h
          and "Nama toko tidak boleh kosong" in h
          and 'value="Toko Unggul"' in h)

    csrf, _ = settings_csrf()
    _, h, _ = form("POST", "/settings",
                   profile_payload(csrf, brand_logo="javascript:alert(1)"))
    check("logo javascript ditolak", "URL logo tidak valid" in h
          and 'value="javascript:' not in h)

    csrf, _ = settings_csrf()
    _, h, _ = form("POST", "/settings",
                   profile_payload(csrf, telegram_chat_id="abc"))
    check("chat id non-numerik ditolak",
          "Chat ID Telegram harus berupa angka" in h)

    csrf, _ = settings_csrf()
    _, h, _ = form("POST", "/settings",
                   profile_payload(csrf, extra_packages="bukan paket"))
    check("paket ekstra invalid ditolak",
          "Format paket aplikasi tidak valid" in h)

    csrf, _ = settings_csrf()
    _, h, _ = form("POST", "/settings", profile_payload(csrf))
    check("simpan profil ada umpan balik", "Pengaturan tersimpan." in h)

    csrf, _ = settings_csrf()
    _, h, _ = form("POST", "/settings/api-keys",
                   {"csrf": csrf, "name": "", "mode": "live",
                    "scopes": ["invoices:read"]})
    check("nama API key kosong ditolak", "Nama key wajib diisi" in h)

    csrf, _ = settings_csrf()
    _, h, _ = form("POST", "/settings/api-keys",
                   {"csrf": csrf, "name": "asing", "mode": "live",
                    "scopes": ["invoices:read"], "qris_ids": ["id-asing-123"]})
    check("qris_ids asing ditolak", "bukan milik toko Anda" in h)

    csrf, _ = settings_csrf()
    _, h, _ = form("POST", "/settings/api-keys",
                   {"csrf": csrf, "name": "prg-test", "mode": "live",
                    "scopes": ["invoices:read"]})
    check("key baru tampil setelah POST", "API key baru (simpan sekarang" in h)
    _, h, _ = form("GET", "/settings/api-keys")
    check("refresh tidak menggandakan key",
          "API key baru (simpan sekarang" not in h and h.count(">prg-test<") == 1)

    csrf, _ = settings_csrf()
    _, h, _ = form("POST", "/settings/webhook-endpoints",
                   {"csrf": csrf, "url": HOOK + "/x", "events": "paymnet.paid"})
    check("event webhook typo ditolak", "Event tidak dikenal" in h)

    responses = []
    for _ in range(6):
        csrf, _ = settings_csrf()
        _, h, _ = form("POST", "/settings/notify-test",
                       {"csrf": csrf, "channel": "slack"})
        responses.append(h)
    check("tes kanal kosong mengaku belum dikonfigurasi",
          "belum dikonfigurasi" in responses[0]
          and "terkirim ke Slack" not in responses[0])
    check("tes notifikasi dibatasi 5/5menit", "Terlalu banyak tes" in responses[5])

    # --- Pengaturan: tiap bagian halaman sendiri (bukan anchor) ---
    _, h, _ = form("GET", "/settings")
    check("indeks Pengaturan menaut ke halaman bagian",
          all(f'href="/settings/{s}"' in h for s in
              ("profil", "api-key", "api-keys", "webhook", "akun"))
          and 'id="profil"' not in h and 'id="api-keys"' not in h)
    check("JS hash lama diarahkan ke halaman bagian",
          "'#api-keys':'/settings/api-keys'" in h
          and "'#api-key':'/settings/api-key'" in h
          and "scroll-margin-top:76px" in h)
    _, h, _ = form("GET", "/settings/api-key")
    check("API key utama termask", "data-key=" not in h
          and api_key not in h
          and re.search(r"qris_…" + re.escape(api_key[-4:]), h))
    check("halaman api-key hanya berisi kartunya",
          'id="api-key"' in h and 'id="profil"' not in h
          and 'id="api-keys"' not in h)
    _, h, _ = form("GET", "/settings/profil")
    check("secret input type password",
          'name="webhook_secret" type="password"' in h
          and 'name="telegram_bot_token" type="password"' in h)
    check("halaman profil hanya berisi kartunya",
          'id="profil"' in h and 'id="webhook"' not in h)
    _, h, _ = form("GET", "/settings/webhook")
    check("mask secret endpoint pendek",
          bool(re.search(r"whsec_[A-Za-z0-9+/=]{5}…", h)))
    check("konfirmasi rotasi secret",
          "secret lama tetap berlaku 24 jam" in h)
    check("daftar event sah tampil",
          "payment.unmatched" in h and "device.offline" in h)
    _, h, _ = form("GET", "/settings/akun")
    check("konfirmasi logout", "Keluar dari dashboard?" in h)
    check("deskbar kotak 32 + pemisah",
          "min-height:32px" in h and "class='vdiv'" in h)
    csrf, _ = settings_csrf()
    _, h, url = form("POST", "/settings", profile_payload(csrf))
    check("POST profil kembali ke halaman profil",
          url.endswith("/settings/profil") and "Pengaturan tersimpan." in h)
    csrf, _ = settings_csrf()
    _, h, url = form("POST", "/settings/api-keys",
                     {"csrf": csrf, "name": "redir-test", "mode": "live",
                      "scopes": ["invoices:read"]})
    check("POST api-keys kembali ke halaman api-keys",
          url.endswith("/settings/api-keys"))
    csrf, _ = settings_csrf()
    _, h, url = form("POST", "/settings/password",
                     {"csrf": csrf, "old_password": "salah",
                      "new_password": "password456",
                      "new_password2": "password456"})
    check("POST password kembali ke halaman akun",
          url.endswith("/settings/akun") and "Kata sandi lama salah" in h)

    jar2 = http.cookiejar.CookieJar()
    opener2 = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar2))

    def form2(method, path, data=None):
        body = urllib.parse.urlencode(data, doseq=True).encode() if data else None
        r = urllib.request.Request(BASE + path, data=body, method=method)
        try:
            with opener2.open(r) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    form2("POST", "/register", {"name": "Toko Kosong",
                                "email": "kosong@test.id",
                                "password": "password123"})
    _, h2 = form2("GET", "/settings/api-keys")
    check("fieldset QRIS kosong ada petunjuk", "Belum ada QRIS" in h2)

    csrf, _ = settings_csrf()
    _, h, _ = form("POST", "/settings/password",
                   {"csrf": csrf, "old_password": "salah",
                    "new_password": "password456",
                    "new_password2": "password456"})
    check("ganti sandi lama salah ditolak", "Kata sandi lama salah" in h)
    csrf, _ = settings_csrf()
    _, h, _ = form("POST", "/settings/password",
                   {"csrf": csrf, "old_password": "password123",
                    "new_password": "password456",
                    "new_password2": "password456"})
    check("ganti sandi berhasil", "Kata sandi berhasil diganti" in h)
    status, _ = form2("POST", "/login", {"email": "sup@test.id",
                                         "password": "password123"})
    check("login sandi lama gagal", status in (401, 429))
    status, h2 = form2("POST", "/login", {"email": "sup@test.id",
                                          "password": "password456"})
    check("login sandi baru berhasil", status == 200 and "Lunas hari ini" in h2)

    print(f"\nSemua {len(PASS)} pemeriksaan unggulan lolos.")
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
