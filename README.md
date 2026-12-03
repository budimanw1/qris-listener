# Layanan Listener QRIS (open-source, self-hosted)

Deteksi pembayaran QRIS otomatis dari notifikasi aplikasi merchant —
tanpa API bank, tanpa payment gateway berbayar per transaksi.

Cara kerja singkat: aplikasi Android di HP merchant membaca notifikasi
pembayaran dari aplikasi merchant (GoPay Merchant, Shopee Partner, DANA,
BCA, Livin', BRI, BSI, Grab, dll), server mengekstrak nominalnya dan
mencocokkannya dengan tagihan yang menunggu (nominal + kode unik).
Cocok → tagihan lunas, webhook terkirim ke sistem merchant.

> Status: **server produksi + dashboard merchant selesai dan teruji**
> (akun merchant, sesi + CSRF, pairing, HMAC anti-replay, pencocokan
> invoice, QRIS dinamis, API key untuk POS, webhook dengan retry).
> **Aplikasi Android** (Kotlin/Compose) ada di `android/` dan APK
> debug-nya berhasil di-build; lihat `android/README.md` dan
> `BLUEPRINT.md`.
> PoC awal tetap ada di folder `poc/` sebagai referensi protokol.

## Quickstart (Docker)

```bash
cp .env.example .env        # sesuaikan ALLOW_REGISTRATION
docker compose up -d --build
```

Buka `http://localhost:8791`, daftar akun merchant, lalu:

1. **QRIS** — tambahkan payload QRIS statis Anda (dari aplikasi merchant).
2. **Perangkat** — buat kode pairing, masukkan di aplikasi Listener.
3. **Tagihan** — buat tagihan, tampilkan QR dinamis ke pelanggan.
4. **Pengaturan** — isi URL webhook dan salin API key untuk POS/website.

Setelah akun pertama dibuat, pendaftaran otomatis tertutup
(`ALLOW_REGISTRATION` bawaan `0`; akun pertama selalu boleh dibuat
walau `0` selama database masih kosong). Set `ALLOW_REGISTRATION=1`
di `.env` hanya bila Anda memang ingin pendaftaran terbuka.

## Quickstart (tanpa Docker)

```bash
cd server
DB_PATH=/var/lib/qris/app.db python3 main.py     # port 8791
python3 test_e2e.py                              # uji end-to-end
```

## API

### Aplikasi listener (HMAC)

Semua request selain pairing ditandatangani:

```
X-KQ-Device:    <deviceId>
X-KQ-Timestamp: <unix detik>
X-KQ-Signature: hex(HMAC-SHA256(secret, timestamp + "\n" + METHOD + "\n" + path + "\n" + body))
```

Server menolak timestamp di luar ±300 detik dan signature yang pernah
dipakai (anti-replay). Endpoint: `POST /v1/listener/pair`,
`POST /v1/listener/events` (batch maks 50 / 48 KiB),
`POST /v1/listener/heartbeat`, `POST /v1/listener/check`,
`GET|POST /v1/listener/invoices`,
`POST /v1/listener/invoices/{id}/mark-paid`. Detail di `BLUEPRINT.md` §3.

### POS / website merchant (API key)

**REST API v2 (disarankan)** — mengikuti standar modern: OpenAPI 3.1,
error RFC 9457 (`application/problem+json`), `Idempotency-Key`,
cursor pagination, ETag/`If-None-Match`, dan rate limit 120/menit.
Dokumentasi interaktif (Swagger UI) di **`/api/docs`**, spesifikasi
mesin di **`/api/v2/openapi.json`**. Autentikasi: header `X-API-Key`
atau `Authorization: Bearer <key>`.

```bash
curl -X POST https://server-anda/api/v2/invoices \
  -H "X-API-Key: qris_…" -H "Content-Type: application/json" \
  -H "Idempotency-Key: order-123" \
  -d '{"amount": 50000, "description": "Order #123"}'
# -> 201 Created, Location: /api/v2/invoices/<id>
# {"id":"…","amount":50000,"unique_code":1,"payable":50001,"currency":"IDR",
#  "status":"pending","qr_string":"000201…","expires_at":"…Z",…}

curl "https://server-anda/api/v2/invoices?limit=20&status=pending" -H "X-API-Key: qris_…"
curl https://server-anda/api/v2/invoices/<id> -H "X-API-Key: qris_…" -H "If-None-Match: <etag>"
curl -X POST https://server-anda/api/v2/invoices/<id>/cancel -H "X-API-Key: qris_…"
```

API v1 lama tetap tersedia untuk kompatibilitas:

```bash
curl -X POST https://server-anda/api/v1/invoices \
  -H "X-API-Key: qris_…" -H "Content-Type: application/json" \
  -d '{"amount": 50000, "description": "Order #123"}'
# -> {"payment": {"id": "…", "payable": 50001, "qrString": "000201…", …}}
```

### Webhook & Events API

Webhook memakai format **Standard Webhooks** (header `webhook-id`,
`webhook-timestamp`, `webhook-signature`), sampai 5 endpoint per akun
dengan secret `whsec_…` dan filter event sendiri, rotasi secret dengan
masa tenggang 24 jam, retry ±3 hari. Event: `payment.paid`,
`payment.expired`, `payment.cancelled`, `payment.unmatched`,
`device.online`, `device.offline`.

```json
{"id":"evt_…","type":"payment.paid","livemode":true,"created_at":"2026-12-01T09:31:12Z","data":{"invoice":{"id":"…","payable":50001,"status":"paid",…}}}
```

Verifikasi: `webhook-signature = "v1," + base64(HMAC-SHA256(key, id + "." + timestamp + "." + body))`,
key = base64-decode(secret tanpa awalan `whsec_`). Header legacy `X-KQ-*`
juga dikirim. Log + diagnosis pengiriman ada di dashboard menu Log Webhook.

Tanpa URL publik: `GET /api/v2/events?after=<evt_id>&types=payment.paid&wait=30`
(long-poll, event disimpan 30 hari).

Fitur API v2 lain: API key berscope + mode uji (`qris_test_…`, endpoint
`simulate`), `reference_id`, `expires_in_minutes`, `require_detection`,
`expected_nmid`, halaman bayar hosted (`pay_url`), `GET /api/v2/qris`,
`GET /api/v2/devices`, pesan error dwibahasa (`Accept-Language: en`).
Dokumentasi lengkap di dashboard menu **Dokumentasi API** dan Swagger UI
di `/api/docs`. SDK satu berkas: `sdk/php/QrisListener.php`,
`sdk/node/qris-listener.js`, plugin WooCommerce di `sdk/wordpress/`.
Server **MCP** untuk asisten AI ada di `mcp/` (8 alat: buat/cek tagihan,
simulasi mode uji, perangkat, event) — lihat `mcp/README.md`.

### Keunggulan tambahan (di atas paritas)

- **Template parser per aplikasi** (menu Parser): pola regex membaca
  nominal bisa diperbaiki dari dashboard bila format notifikasi aplikasi
  merchant berubah — tanpa update APK. Dilengkapi alat uji tempel-teks.
- **Paket aplikasi tambahan**: daftarkan package e-wallet lain di
  Pengaturan; HP listener langsung memantaunya lewat config server.
- **Link bayar** (menu Link Bayar): URL publik `/l/{slug}` untuk dibagikan
  di WhatsApp/Instagram; pembeli mengisi nominal lalu diarahkan ke QRIS.
- **Rotasi QRIS round-robin**: invoice digilir ke beberapa QRIS agar
  beban/limit terbagi.
- **Notifikasi Telegram/Discord/Slack** untuk pembayaran lunas dan HP
  listener offline/online (Pengaturan, ada tombol tes).
- **Analitik**: grafik pendapatan 14 hari, konversi 30 hari, rata-rata
  transaksi, uptime HP listener, ekspor CSV.
- **Cocokkan manual**: pembayaran unmatched bisa dipasangkan ke tagihan
  pending dari menu Notifikasi.
- **Replay webhook** + tombol tes kirim per endpoint di Log Webhook.
- **Branding halaman bayar**: warna merek + logo sendiri.

## Keamanan & catatan

- Letakkan server di belakang HTTPS (reverse proxy) untuk produksi —
  aplikasi Android memin host API-nya. `docker-compose.yml` mengikat
  port hanya ke `127.0.0.1:8791`, jadi reverse proxy adalah
  satu-satunya pintu publik. Password disimpan PBKDF2-SHA256,
  sesi cookie HttpOnly + CSRF, login dibatasi 5 percobaan/5 menit.
- URL webhook/notifikasi ke alamat privat dan loopback ditolak
  penjaga SSRF. Untuk pengembangan/uji lokal, set
  `ALLOW_LOCAL_WEBHOOKS=1` — jangan pernah di server publik.
- Server hanya membaca teks notifikasi; dana tidak pernah melewati
  layanan ini. QRIS dinamis dibuat dengan menyisipkan nominal ke payload
  QRIS statis milik merchant sendiri (EMVCo tag 54 + CRC16 ulang).
- Format notifikasi aplikasi merchant bisa berubah: pola parser
  per-provider ada di `server/amount_parser.py` dan dirancang bisa
  diperbarui dari server.

## Backup, restore & retensi data

**Backup otomatis.** Worker membuat backup `app.db` tiap 24 jam
(`BACKUP_INTERVAL_HOURS`, 0 = mati) memakai SQLite online backup API —
aman saat server jalan. Salinan bertimestamp WIB (`app-YYYYMMDD-HHMMSS.db`)
disimpan di `BACKUP_DIR` (bawaan: folder `backups` di samping file DB,
di Docker berarti `/data/backups`), diverifikasi `PRAGMA integrity_check`,
dan dirotasi menyimpan 14 terakhir (`BACKUP_KEEP`). Manual:
`python3 server/backup.py` (buat sekarang), `--list`, `--verify FILE`.
Salin berkala ke luar server — backup di volume yang sama tidak
menolong bila volume hilang.

**Restore.** 1) Hentikan container (`docker compose down`).
2) Ganti `app.db` di volume dengan salinan backup (hapus juga
`app.db-wal`/`app.db-shm` lama bila ada). 3) Nyalakan lagi
(`docker compose up -d`) dan verifikasi `GET /healthz` menjawab ok
serta login dashboard bisa masuk. HP listener tidak perlu pairing
ulang karena secret perangkat ikut di dalam backup.

**Retensi.** Sapuan tiap jam menghapus baris yang lebih tua dari masa
retensi (hari; 0 = jangan hapus): `seen_signatures` 30
(`RETENTION_SEEN_SIGNATURES_DAYS`), `idempotency_keys` 7,
`webhook_deliveries` 90 (hanya status final — yang masih pending
retry tidak pernah dihapus), `events` 180, `api_events` 180.
`contact_messages` tidak dihapus otomatis (pesan manusia, volume
kecil). Penghapusan per batch agar tidak mengunci database lama.

## Lisensi

MIT (lihat `LICENSE`). Bila ingin mewajibkan turunan SaaS membuka kode
sumbernya, pertimbangkan AGPL-3.0 — putuskan sebelum rilis publik.
