# QRIS Listener — Aplikasi Android

Aplikasi listener notifikasi pembayaran QRIS untuk server
self-hosted di folder `../server`. Kotlin + Jetpack Compose,
minSdk 26, targetSdk 35.

## Fitur

- **Pairing** dengan kode sekali pakai dari dashboard (ketik manual,
  pindai QR, atau tautan `qrislistener://pair?code=…&api=…`).
  Secret perangkat disimpan terenkripsi AES-256-GCM di Android Keystore.
- **Listener** (`NotificationListenerService`) untuk 10 aplikasi
  merchant: GoPay Merchant, Shopee Partner, DANA, InterActive QRIS,
  InstaQRIS, Merchant BCA, Livin' Merchant, BRI Merchant, BYOND BSI,
  Grab Merchant. Ekstraksi teks dari extras + fallback RemoteViews,
  truncasi 300/2.000 char, dedupe UUID deterministik dari `key|postTime`.
- **Antrean Room** (`queue.db`) + `SendWorker` (WorkManager): batch
  maks 50 event / 48 KiB, belah batch saat 413, buang event pada 4xx
  permanen, pruning 7 hari, request ditandatangani HMAC-SHA256 dengan
  deteksi jam salah via header `Date` server.
- **Heartbeat** dua jalur: loop selama service terhubung (interval
  dari config server) + `PeriodicWorker` 15 menit (sekaligus watchdog
  rebind listener).
- **TTS** "Lunas, … rupiah" (angka→kata Indonesia, locale id-ID),
  notifikasi untuk pembayaran belum cocok.
- **Cek nominal** 30 hari, toggle aplikasi merchant yang dipantau,
  halaman kesehatan perangkat (akses notifikasi, baterai, autostart
  vendor: Xiaomi/Oppo/Vivo/Huawei/Transsion/Asus).

## Build

Butuh JDK 17 + Android SDK (platform 35, build-tools 35).

```bash
./gradlew assembleDebug
# APK: app/build/outputs/apk/debug/app-debug.apk
```

> Catatan: build terverifikasi di VM Muse (1 Desember 2026) setelah
> izin `other_tcp` diubah ke Ask. Di VM itu build memerlukan
> `GRADLE_OPTS=-Djava.net.preferIPv4Stack=true`,
> `GRADLE_USER_HOME=~/workspace/tools/gradle-home`, dan
> `-Dorg.gradle.native=false`.

## Pemakaian

1. Jalankan server (`../docker-compose.yml`), daftar merchant,
   tambahkan QRIS, buat kode pairing di halaman Perangkat.
2. Di aplikasi: isi alamat server (`https://…`), masukkan/pindai kode
   pairing, hubungkan.
3. Aktifkan **akses notifikasi** untuk QRIS Listener dan izinkan
   baterai tanpa batas (halaman Kesehatan Perangkat memandu).
4. Buat tagihan di dashboard, pelanggan membayar QRIS — pembayaran
   terdeteksi otomatis dan diumumkan.
