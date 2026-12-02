# Blueprint: Layanan Listener QRIS (setara/lebih baik dari KonekQR)

Disusun 1 Desember 2026 dari hasil bedah Konek QR Listener 2.4.3
(`~/workspace/apk_bongkar/konekqr-2.4.3/LAPORAN-BEDAH-MENDALAM.md`).
Dokumen ini adalah rencana produk + teknis untuk membangun layanan serupa
dari nol — bukan menyalin kode KonekQR (yang kita punya hanya hasil
decompile untuk dipelajari), melainkan mengimplementasikan konsep yang sama
dengan perbaikan di titik-titik lemahnya.

## 1. Konsep inti (yang membuat layanan ini bekerja)

Merchant menerima pembayaran QRIS lewat aplikasi merchant resmi
(GoPay Merchant, Shopee Partner, DANA, BCA, Livin', BRI, BSI, Grab, dll).
Setiap pembayaran masuk memicu **notifikasi** di HP merchant. Layanan kita:

1. Aplikasi Android di HP merchant membaca notifikasi dari aplikasi merchant
   yang dipilih (NotificationListenerService) dan mengirim teksnya ke server.
2. Server mengekstrak nominal dari teks, lalu mencocokkannya dengan tagihan
   yang sedang menunggu pembayaran (nominal tagihan + kode unik).
3. Bila cocok → tagihan lunas otomatis, merchant menerima bunyi/TTS,
   webhook ke sistemnya (POS/website), dan catatan transaksi.

Nilai jualnya: merchant tidak perlu API bank/payment gateway berbayar per
transaksi; cukup QRIS statis yang sudah dimiliki + HP Android.

## 2. Arsitektur

```
[HP Merchant]                          [Server kita]                    [Merchant]
┌─────────────────────────┐           ┌──────────────────────────┐    ┌──────────────┐
│ Aplikasi Listener       │  HTTPS    │ API (pair, events,       │    │ Dashboard web │
│ - NotificationListener  │ ────────► │ heartbeat, check,        │◄──►│ (tagihan,     │
│ - Antrean lokal (Room)  │  HMAC     │ invoices)                │    │ riwayat,      │
│ - WorkManager retry     │           │                          │    │ perangkat)    │
│ - TTS "Lunas"           │           │ Parser nominal per-      │    └──────────────┘
│ - Health check vendor   │           │ provider + matcher       │    ┌──────────────┐
└─────────────────────────┘           │ QRIS dinamis (EMVCo)     │───►│ Webhook ke    │
                                      │ DB + antrean webhook     │    │ POS/website   │
                                      └──────────────────────────┘    │ merchant      │
                                                                      └──────────────┘
```

### Komponen

| Komponen | Teknologi yang disarankan | Catatan |
|---|---|---|
| Server API | Go (single binary) atau Node/TypeScript; PoC di repo ini Python stdlib | Beban utama: verifikasi HMAC + parsing teks, ringan |
| Database | PostgreSQL (produksi), SQLite (PoC) | Tabel: merchants, devices, pair_codes, events, invoices, qris_accounts, webhook_deliveries |
| Aplikasi Android | Kotlin + Compose, Room, WorkManager | Pola sama seperti hasil bedah; distribusi sideload via website (seperti KonekQR) atau Play Store dengan deklarasi NotificationListener |
| Dashboard | Web (server-rendered cukup untuk MVP) | Buat tagihan, kelola QRIS, perangkat, riwayat, webhook |
| QRIS dinamis | Manipulasi payload EMVCo: tag 01 `11`→`12`, sisip tag 54 (nominal), hitung ulang CRC16-CCITT | Sudah diimplementasikan di PoC (`qris.py`) |

## 3. Protokol API (kompatibel konsep, diperbaiki detailnya)

Sengaja dibuat mirip pola KonekQR agar aplikasi Android sederhana, dengan
perbaikan keamanan:

- `POST /v1/listener/pair` — `{code, name, appVersion, deviceHash}` →
  `{deviceId, deviceSecret (base64url), config}`. Kode pairing sekali pakai,
  dibuat dari dashboard, kedaluwarsa 15 menit.
- Request berikutnya ditandatangani:
  `X-KQ-Device`, `X-KQ-Timestamp` (detik), `X-KQ-Signature` =
  `hex(HMAC-SHA256(secret, timestamp + "\n" + METHOD + "\n" + path + "\n" + body))`.
  **Perbaikan:** server menolak timestamp di luar ±300 detik dan menyimpan
  signature terakhir per device (anti-replay persis).
- `POST /v1/listener/events` — batch maks 50 event / 48 KiB (sama seperti
  KonekQR, terbukti masuk akal); respon per-event:
  `paid | paid_late | unmatched | invalid | ignored` + `amount`.
  **Perbaikan:** event id deterministik dari client dipakai sebagai
  idempotency key di server (event yang sama tidak diproses dua kali).
- `POST /v1/listener/heartbeat` — kesehatan perangkat; respon bisa membawa
  `config` baru + `sleeping`.
- `POST /v1/listener/check` — cari nominal di riwayat 30 hari.
- `GET/POST /v1/listener/invoices`, `POST /v1/listener/invoices/{id}/mark-paid`.
- **Baru (keunggulan):** API untuk server merchant (API key terpisah):
  buat invoice dari POS/website, terima **webhook** `invoice.paid` yang
  ditandatangani HMAC dengan retry exponential. Ini yang tidak terlihat
  di KonekQR dan paling dibutuhkan integrasi bisnis.

### Pencocokan pembayaran (server)

1. Ekstrak nominal dari gabungan title+text+bigText+subText+lines memakai
   template per-provider (regex `Rp`, format ribuan Indonesia), fallback
   regex generik. Simpan `amount` + tingkat keyakinan.
2. Cari invoice `pending` milik merchant dengan `amount + uniqueCode ==
   nominal`, belum kedaluwarsa → `paid`. Lewat kedaluwarsa tapi dalam
   masa tenggang → `paid_late`. Tidak ada → `unmatched`. Nominal tidak
   terbaca → `invalid`. Event dari package yang dimatikan → `ignored`.
3. Satu event hanya melunasi satu invoice; satu invoice hanya dilunasi
   satu event (transaksi DB).

## 4. Keunggulan yang kita kejar vs KonekQR

1. **Webhook + API merchant** — integrasi POS/website/e-commerce, bukan
   hanya aplikasi HP.
2. **Anti-replay & rotasi secret** — jendela timestamp ketat, dedupe
   signature, tombol revoke/rotate per device di dashboard.
3. **Certificate pinning** di aplikasi (KonekQR tidak punya).
4. **Parser per-provider yang bisa diperbarui dari server** — template
   regex dikirim via config, jadi perubahan format notifikasi aplikasi
   merchant tidak butuh update APK.
5. **Multi-perangkat & multi-QRIS** per merchant dengan label jelas.
6. **Dashboard realtime** (SSE) + laporan keberhasilan per provider
   (berapa persen notifikasi berhasil diparse) untuk memantau kualitas.
7. **Opsi self-hosted** untuk merchant besar (satu binary + Postgres).
8. **Kejelasan privasi** — teks notifikasi mentah dihapus otomatis
   (mis. 30 hari, seperti klaim KonekQR) dan bisa diatur merchant.

## 5. Aplikasi Android (rencana)

Meniru pola yang terbukti dari hasil bedah, ditulis ulang bersih:

- `NotificationListenerService` + filter tiga lapis (daftar package
  bawaan → config server → pilihan user), fallback RemoteViews untuk
  notifikasi berlayout kustom, truncasi 300/2.000 char, dedupe
  `UUID(key|postTime)`.
- Room `queue`/`sent`, WorkManager expedited unik `"send"` dengan
  backoff exponential 30 dtk–5 jam, pembersihan 7 hari, batch 50/48 KiB,
  belah batch saat 413, buang saat 4xx permanen.
- Heartbeat loop `heartbeatSeconds` + PeriodicWorker 15 menit,
  watchdog rebind listener, health check per-vendor (Xiaomi/Oppo/Vivo/
  Samsung/Transsion/Asus/Huawei), deteksi penyebab berhenti via
  ApplicationExitInfo.
- TTS "Lunas, <nominal dalam kata> rupiah" (locale id-ID).
- Secret di Android Keystore AES-256-GCM; pairing via deep link/QR/paste
  dengan validasi host yang dipin ke domain kita.

## 6. Risiko & hal yang harus diputuskan

- **Kebijakan Google Play:** NotificationListenerService adalah izin
  sensitif; publikasi Play Store butuh deklarasi + video justifikasi dan
  bisa ditolak. Alternatif: distribusi APK dari website sendiri
  (jalur KonekQR saat ini) dengan konsekuensi user harus mengizinkan
  install dari sumber tidak dikenal.
- **Regulasi QRIS:** QRIS diatur Bank Indonesia. Mengubah QRIS statis
  menjadi dinamis (menyisipkan nominal) adalah praktik umum, tetapi
  status hukumnya untuk layanan komersial perlu dipastikan ke konsultan/
  pihak terkait sebelum jualan. Layanan kita tidak menyentuh dana —
  hanya membaca notifikasi — yang meminimalkan risiko perizinan
  pembayaran, tapi tetap perlu kejelasan.
- **Ketergantungan format notifikasi:** aplikasi merchant bisa mengubah
  teks notifikasi kapan saja → template parser harus mudah diperbarui
  (poin 4 di §4) dan ada pemantauan `invalid` rate.
- **HP merchant harus hidup & online:** mitigasi health check + alert
  offline/stuck seperti KonekQR.
- **Kepercayaan:** aplikasi membaca notifikasi pembayaran — perlu
  transparansi (layar consent yang jelas, daftar aplikasi yang dibaca,
  retensi data) sejak hari pertama.

## 7. Tahapan (MVP → produk)

1. **PoC server** (selesai di folder ini): pairing, HMAC, events+matcher,
   invoices, check, heartbeat, QRIS dinamis — teruji end-to-end dengan
   simulator client.
2. **Server produksi + dashboard** (selesai 1 Desember 2026, folder
   `server/`): akun merchant (PBKDF2 + sesi + CSRF + rate-limit login),
   dashboard (tagihan + render QR, QRIS, perangkat/pairing/revoke,
   riwayat notifikasi, pengaturan webhook/API key), API merchant
   berbasis API key, webhook dengan antrean retry exponential. Teruji
   end-to-end (`server/test_e2e.py`, 16 pemeriksaan) dan berjalan di
   Docker. Stack: Python stdlib + SQLite (WAL), tanpa dependensi —
   dipilih agar self-hosted semudah mungkin; binary Go tetap opsi
   bila beban tumbuh.
3. **Aplikasi Android** (scaffold selesai 1 Desember 2026, folder
   `android/`): Kotlin + Compose, pairing (kode/QR/deep link), secret
   Keystore AES-GCM, NotificationListenerService (ekstraksi extras +
   fallback RemoteViews), antrean Room + SendWorker (batch 50/48 KiB,
   belah 413, pruning 7 hari), heartbeat dua jalur + watchdog, TTS
   angka→kata Indonesia, cek nominal, halaman kesehatan perangkat.
   **APK debug berhasil di-build** (1 Desember 2026, setelah izin
   `other_tcp` VM diubah ke Ask): `app-debug.apk` 9,1 MB, v0.1.0,
   minSdk 26/targetSdk 35.
4. **Uji lapangan:** 1–3 merchant nyata, ukur akurasi parser per provider.
5. **Produk:** multi-device, laporan, billing, self-hosted.

## 8. Isi folder ini

- `BLUEPRINT.md` — dokumen ini.
- `README.md` — quickstart self-hosted (Docker/manual) + verifikasi webhook.
- `Dockerfile`, `docker-compose.yml`, `.env.example` — paket self-hosted
  satu perintah (data SQLite di volume `qris-data`).
- `LICENSE` — MIT (lihat §9 soal pilihan lisensi).
- `server/` — server produksi + dashboard merchant (Python stdlib +
  SQLite): `main.py`, `http_app.py` (routing), `db.py`, `security.py`,
  `services.py`, `webhooks.py` (retry exponential), `templates.py`,
  `qris.py`, `amount_parser.py`, `static/qrcode.js` (vendored, MIT),
  `test_e2e.py`.
- `poc/server.py` — server PoC awal (referensi protokol), termasuk
  webhook `invoice.paid` bertanda tangan HMAC.
- `poc/qris.py` — pembuat QRIS dinamis dari payload statis (EMVCo + CRC16).
- `poc/amount_parser.py` — ekstraksi nominal dari teks notifikasi.
- `poc/client_sim.py` — simulator aplikasi Android (pairing + signing).
- `poc/test_e2e.py` — uji end-to-end otomatis (24 pemeriksaan).

## 9. Keputusan self-hosted / open-source (1 Desember 2026)

Indra memilih arah **self-hosted/open-source** (bukan SaaS, bukan hanya
untuk bisnis sendiri). Konsekuensinya:

- **Deployment:** satu `docker compose up` (server + volume data);
  produksi di belakang reverse proxy HTTPS. Server produksi sebaiknya
  satu binary (Go) atau container Python — PoC Python cukup untuk
  validasi protokol.
- **Lisensi:** default **MIT** (adopsi maksimum, siapa pun boleh
  self-host & memodifikasi). Alternatif **AGPL-3.0** bila ingin turunan
  yang dijalankan sebagai layanan jaringan wajib membuka kode sumber.
  Keputusan final sebelum rilis publik; file `LICENSE` saat ini MIT.
- **Distribusi aplikasi Android:** APK lewat GitHub Releases (dan
  opsional F-Droid), update-check pola `listener.json` seperti KonekQR;
  Play Store hanya bila deklarasi NotificationListener lolos.
- **Struktur repo yang dituju:** `server/`, `android/`, `docs/`,
  `docker-compose.yml` di root; PoC saat ini di `poc/` akan dipindah
  saat server produksi ditulis.
- **Tanpa billing/akun terpusat:** setiap operator menjalankan servernya
  sendiri; "admin" adalah pemilik instance (token admin), merchant =
  toko yang didaftarkan di instance itu.
