# Integrasi Listener QRIS untuk Panel SMM & Top-Up Game

Dokumen ini menjelaskan cara memakai Listener QRIS sebagai pengganti
payment gateway berbayar untuk **top-up saldo otomatis** di panel SMM
atau web top-up game.

## Kenapa tanpa payment gateway

- Uang pembeli masuk **langsung ke QRIS statis merchant Anda sendiri**
  (DANA/GoPay/OVO/bank) — tidak ada potongan fee gateway per transaksi.
- Deteksi pembayaran dilakukan oleh **HP Android lama** yang dipasang
  aplikasi Listener QRIS: HP membaca notifikasi "pembayaran diterima"
  dari aplikasi merchant, server mencocokkan nominal + kode unik ke
  tagihan, lalu memberi tahu panel Anda lewat webhook.
- Biaya operasional: satu HP bekas yang selalu menyala + server kecil
  (VPS murah cukup). Tidak ada biaya per transaksi.

## Alur top-up saldo

1. Pengguna memilih nominal top-up di panel (mis. Rp50.000).
2. Panel membuat tagihan lewat API:
   `POST /api/v2/invoices` dengan `amount=50000`,
   `reference_id` = ID transaksi top-up di panel Anda,
   `description` = "Top-up saldo user #123".
3. Panel menampilkan QR dari `qr_string` (atau mengarahkan pengguna ke
   `pay_url` halaman bayar siap pakai). Total yang dibayar pengguna
   adalah nominal + kode unik kecil (Rp1–999) — kode inilah yang membuat
   pembayaran bisa dikenali otomatis.
4. Pengguna membayar dengan e-wallet/m-banking apa pun.
5. HP listener membaca notifikasi pembayaran → server menandai tagihan
   **lunas** → webhook `payment.paid` terkirim ke panel Anda.
6. Panel memverifikasi tanda tangan webhook, lalu **menambah saldo**
   pengguna berdasarkan `reference_id`. Selesai — tanpa cek manual.

## Persiapan (sekali saja)

1. **QRIS statis**: di dashboard Listener QRIS, menu QRIS → unggah
   screenshot QRIS statis dari aplikasi merchant Anda (payload terbaca
   otomatis di browser).
2. **HP listener**: pasang APK Listener QRIS di HP Android lama
   (Android 8+), buka menu Perangkat di dashboard → buat kode pairing →
   pindai dari aplikasi → izinkan akses notifikasi. Matikan optimasi
   baterai untuk aplikasi ini dan biarkan HP tercolok charger.
3. **API key**: menu Pengaturan → buat API key dengan scope
   `invoices:write` + `invoices:read` (+ `events:read` bila perlu).
   Untuk uji coba tanpa uang asli, buat key **mode uji** (`qris_test_`)
   dan gunakan endpoint `simulate`.
4. **Webhook**: menu Pengaturan → tambah endpoint webhook ke URL panel
   Anda (mis. `https://panel-anda.id/webhook/qris`), salin secret-nya.

## Contoh PHP (panel SMM umumnya PHP)

SDK satu berkas tersedia di `sdk/php/QrisListener.php`.

```php
<?php
require 'QrisListener.php';

$qris = new QrisListener('https://qris.panel-anda.id', getenv('QRIS_API_KEY'));

// 1) Buat tagihan top-up — reference_id = ID transaksi di panel Anda
$inv = $qris->createInvoice(50000, 'Top-up saldo user #123', 'TOPUP-1001');

// 2) Tampilkan QR ke pengguna (render $inv['qr_string'] jadi gambar QR),
//    atau arahkan ke halaman bayar siap pakai:
//    header('Location: ' . $inv['pay_url']);
echo $inv['qr_string'];      // string QRIS dinamis
echo $inv['payable'];        // total bayar (nominal + kode unik)
echo $inv['expires_at'];     // batas waktu bayar
```

```php
<?php
// webhook.php — dipanggil server Listener QRIS saat pembayaran lunas
require 'QrisListener.php';

$event = QrisListener::verifyWebhook(
    getenv('QRIS_WEBHOOK_SECRET'),
    getallheaders(),
    file_get_contents('php://input')
);

if ($event['type'] === 'payment.paid') {
    $ref = $event['data']['reference_id'];   // 'TOPUP-1001'
    // Tambah saldo pengguna untuk transaksi $ref — pastikan idempotent:
    // bila webhook terkirim dua kali, saldo hanya bertambah sekali
    // (cek status transaksi di panel sebelum menambah).
    credit_balance_once($ref);
}

http_response_code(200);
```

## Uji tanpa uang asli (mode uji)

1. Buat API key mode uji (`qris_test_…`) di Pengaturan.
2. Buat tagihan dengan key itu.
3. Panggil endpoint `simulate` untuk menirukan pembayaran masuk.
4. Pastikan webhook `payment.paid` diterima panel dan saldo bertambah.
5. Baru ganti ke key live untuk transaksi sungguhan.

## Catatan penting

- **Kode unik**: total bayar selalu nominal + Rp1–999. Tampilkan total
  bayar (`payable`) dengan jelas ke pengguna agar mereka membayar
  jumlah yang persis.
- **Kedaluwarsa**: tagihan punya batas waktu (default dapat diatur);
  bila lewat, buat tagihan baru — jangan pakai QR lama.
- **HP listener harus online**: dashboard menampilkan badge
  Online/Offline per perangkat dan bisa memberi notifikasi
  Telegram/Discord/Slack bila HP mati. Gunakan `require_detection`
  saat membuat tagihan bila ingin server menolak (409) saat tidak ada
  HP yang online — lebih aman daripada menerima pembayaran yang tidak
  terdeteksi.
- **Satu QRIS, banyak panel**: satu server Listener QRIS bisa melayani
  panel SMM dan web top-up game sekaligus — pisahkan dengan API key
  berbeda (scope + batas per-QRIS tersedia).
- **Keamanan webhook**: selalu verifikasi tanda tangan
  (`verifyWebhook` di SDK melakukannya) dan proses secara idempotent.

## Referensi

- Dokumentasi API lengkap: menu **Dokumentasi API** di dashboard,
  OpenAPI 3.1 di `/api/v2/openapi.json`, Swagger UI di `/api/docs`.
- SDK: `sdk/php/QrisListener.php`, `sdk/node/qris-listener.js`,
  plugin WooCommerce di `sdk/wordpress/`.
- Server MCP untuk AI: folder `mcp/`.
