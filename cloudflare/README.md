# QRIS Listener di Cloudflare Workers + D1

Port JavaScript dari server Python/SQLite `qris-listener`, dibuat agar bisa
jalan tanpa VPS dan tanpa disk persisten. Aplikasi Android tetap memakai
kontrak yang sama:

- `POST /v1/listener/pair`
- `POST /v1/listener/events`
- `POST /v1/listener/heartbeat`
- `POST /v1/listener/check`
- `GET|POST /v1/listener/invoices`
- `POST /v1/listener/invoices/{id}/mark-paid`

API merchant v1 dan inti v2 juga dipertahankan: invoice nominal unik,
QRIS dinamis, idempotency v2, daftar/detail/batal invoice, event, QRIS,
dan perangkat. Webhook keluar memakai Standard Webhooks (`whsec_...`),
retry terjadwal lewat Cron Trigger, dan event `payment.paid` /
`payment.unmatched` yang sama seperti server Python.

Pengelolaan merchant tersedia di halaman ringkas `/` dan API sesi
`/api/merchant/*`: daftar/masuk, tambah payload QRIS statis, buat kode
pairing, lihat/cabut perangkat, buat/rotasi/hapus webhook, template parser,
invoice, dan event.

## Keamanan secret

- Kata sandi merchant: PBKDF2-SHA256.
- API key merchant: hanya hash SHA-256 yang disimpan; nilai penuh tampil
  sekali saat daftar/rotasi.
- Token sesi dan CSRF: hanya hash yang disimpan.
- Kode pairing: hanya hash yang disimpan, sekali pakai, 15 menit.
- Secret perangkat HP dan secret webhook: terenkripsi AES-256-GCM di D1.
  Kuncinya adalah secret Worker `QRIS_SECRET_ENCRYPTION_KEY` (base64 tepat
  32 byte). Tanpa secret ini pairing dan pembuatan webhook ditolak 503.
- Request Android ditandatangani HMAC-SHA256, jendela timestamp 300 detik,
  signature yang sama tidak bisa dipakai ulang.
- URL webhook harus HTTPS publik (literal IPv6 privat/loopback/
  link-local/unique-local dan IPv4-mapped privat ditolak; domain publik
  seperti fda.gov diterima); redirect tidak diikuti. Fetch webhook
  dibatasi timeout 10 detik.
- Pendaftaran selalu rate-limited. Bila secret `SETUP_TOKEN` dipasang,
  merchant pertama hanya bisa didaftarkan dengan kode setup yang cocok.
- Invoice ditolak (`409 qris_not_configured`) bila belum ada akun QRIS
  yang bisa dipakai. Payable invoice paid/cancelled dikarantina 24 jam
  sebelum nominal uniknya boleh dipakai ulang, dan notifikasi hanya
  membayar invoice yang `created_at`-nya tidak lebih baru dari
  `postedAt` notifikasi.
- Webhook `payment.paid` idempoten: retry event listener yang sama
  memastikan delivery ada tanpa menggandakannya, dan race duplikat
  tidak mengirim `payment.unmatched` untuk invoice yang sudah paid.

Kehilangan `QRIS_SECRET_ENCRYPTION_KEY` berarti secret perangkat dan
webhook lama tidak dapat didekripsi. Simpan salinannya di password manager,
jangan di repo/chat.

## Deploy

Prasyarat: akun Cloudflare dan Wrangler yang sudah login sebagai pemilik.

```bash
cd cloudflare
npx wrangler d1 create qris-listener-db
# Salin database_id hasil perintah ke wrangler.toml.

openssl rand -base64 32 | npx wrangler secret put QRIS_SECRET_ENCRYPTION_KEY
npx wrangler deploy
```

Skema D1 dibuat idempoten oleh Worker saat request pertama; `schema.sql`
disertakan untuk audit/migrasi manual. Cron `* * * * *` menjalankan retry
webhook, expiry invoice, status perangkat, dan retensi.

Setelah deploy:

1. Pasang secret `SETUP_TOKEN` (`npx wrangler secret put SETUP_TOKEN`),
   lalu buka URL Worker dan daftar merchant pertama dengan kode setup
   itu. Pendaftaran otomatis tertutup sesudahnya selama
   `ALLOW_REGISTRATION=0`.
2. Tambahkan payload QRIS statis merchant.
3. Buat webhook ke
   `https://bereskonten.pages.dev/webhooks/qris-listener` dengan event
   `payment.paid` dan `payment.unmatched`.
4. Salin secret `whsec_...` yang tampil sekali ke Worker BeresKonten
   sebagai secret `QRIS_LISTENER_WEBHOOK_SECRET`, tanpa menampilkannya di
   chat/repo.
5. Buat kode pairing, masukkan ke aplikasi Android di HP merchant, beri
   izin NotificationListener, dan pastikan HP online serta bebas penghemat
   baterai.
6. Verifikasi `GET /healthz` pada Worker ini dan
   `GET https://bereskonten.pages.dev/health/ready` menunjukkan
   `qris_listener_configured: true`.
7. Uji pembayaran asli hanya dengan perintah pemilik dan nominal kecil.

## Tes lokal

```bash
cd cloudflare
npm test
npm run check
```

Tes memakai shim D1 di atas SQLite bawaan Node dan tidak menyentuh
pembayaran asli.

## Batas port ini

Dashboard Python yang sangat besar (analitik, link bayar, branding,
notifikasi Telegram/Discord/Slack, MCP, SDK, halaman bayar hosted, dan
sebagian fitur API v2 lanjutan) belum diporting. Inti merchant, pairing HP,
invoice nominal unik, pencocokan notifikasi, dan webhook Standard Webhooks
sudah ada. Ini tetap bukan payment gateway: notifikasi HP adalah sumber
deteksi, dana masuk langsung ke merchant, dan refund/rekonsiliasi manual.
