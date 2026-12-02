# Server MCP Listener QRIS

Server [MCP (Model Context Protocol)](https://modelcontextprotocol.io) yang
membungkus REST API v2 Listener QRIS, sehingga asisten AI bisa mengelola
tagihan QRIS lewat perintah bahasa biasa: *"buat tagihan top up Rp50.000"*,
*"tagihan terakhir sudah lunas belum?"*, *"HP listener saya online tidak?"*

Hanya memakai pustaka standar Python — tidak perlu `pip install` apa pun.

## Alat yang tersedia

| Alat | Fungsi |
|---|---|
| `create_invoice` | Buat tagihan QRIS dinamis (nominal, keterangan, reference_id, masa berlaku) |
| `get_invoice` | Detail & status satu tagihan |
| `list_invoices` | Daftar tagihan, bisa disaring per status |
| `cancel_invoice` | Batalkan tagihan pending |
| `simulate_payment` | Simulasikan lunas (khusus API key mode uji) |
| `list_qris` | Daftar akun QRIS merchant |
| `list_devices` | HP listener + status online |
| `list_events` | Event pembayaran terbaru |

## Cara tercepat: wizard tanya-jawab

```bash
python3 setup.py
```

Wizard menanyakan alamat server dan API key, menguji koneksi langsung,
lalu membuatkan konfigurasi siap tempel untuk klien pilihan Anda
(Claude Desktop / Muse / JSON generik). API key diketik tersembunyi
dan tidak meninggalkan mesin Anda.

## Persiapan manual

1. Di dashboard Listener QRIS, buka **Pengaturan → API Key tambahan** dan
   buat API key. Pilih scope sesuai kebutuhan:
   - **Lihat-saja** (aman untuk AI): `invoices:read`, `events:read`.
   - **Penuh**: tambah `invoices:write` agar AI bisa membuat tagihan.
   - **Mode uji** (`qris_test_…`): untuk mencoba tanpa uang asli;
     `simulate_payment` hanya bekerja dengan key ini.
2. Catat alamat server Anda, mis. `https://qris.tokoanda.id`.

## Konfigurasi klien MCP

Server dijalankan lewat stdio dengan dua variabel lingkungan:

- `QRIS_API_BASE` — alamat server (default `http://127.0.0.1:8791`)
- `QRIS_API_KEY` — API key dari langkah di atas

### Claude Desktop

Tambahkan ke `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "qris-listener": {
      "command": "python3",
      "args": ["/path/ke/layanan-qris-listener/mcp/qris_mcp_server.py"],
      "env": {
        "QRIS_API_BASE": "https://qris.tokoanda.id",
        "QRIS_API_KEY": "qris_..."
      }
    }
  }
}
```

### Muse / klien MCP lain

```bash
claude mcp add qris-listener \
  -e QRIS_API_BASE=https://qris.tokoanda.id \
  -e QRIS_API_KEY=qris_... \
  -- python3 /path/ke/layanan-qris-listener/mcp/qris_mcp_server.py
```

Klien lain (Cursor, Windsurf, dsb.) memakai pola yang sama: perintah
`python3 qris_mcp_server.py` + dua variabel lingkungan di atas.

## Uji

```bash
python3 test_mcp.py
```

Menjalankan server API lokal + server MCP, lalu menguji seluruh alat
(buat tagihan → simulasi lunas → verifikasi status) lewat JSON-RPC stdio.
