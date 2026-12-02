package id.qrislistener.app.api

import id.qrislistener.app.Prefs
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

/**
 * Penemuan alamat server: bila alamat server berubah (mis. URL tunnel
 * berganti), aplikasi mengambil alamat terbaru dari URL penemuan yang
 * stabil, lalu memperbarui alamat server tanpa perlu pairing ulang.
 *
 * Format yang diterima dari URL penemuan:
 * - JSON: {"api": "https://alamat-baru"} (atau kunci "apiBase"/"url")
 * - Teks polos: satu baris berisi URL https.
 */
object Discovery {

    private const val MIN_INTERVAL_MS = 5 * 60_000L

    /** Hasil satu kali pengambilan alamat dari URL penemuan. */
    sealed interface RefreshResult {
        /** Alamat server berubah dan sudah disimpan. */
        data object Changed : RefreshResult

        /** URL penemuan terbaca, alamatnya sama dengan yang sedang dipakai. */
        data object Unchanged : RefreshResult

        /** Tidak dijalankan: URL penemuan kosong atau jeda 5 menit belum lewat. */
        data object Skipped : RefreshResult

        /** Gagal mengambil/memvalidasi alamat; alamat lama tetap dipakai. */
        data class Failed(val error: Throwable) : RefreshResult
    }

    /**
     * Ambil alamat terbaru dari URL penemuan. Hasilnya dibedakan secara
     * jujur: [RefreshResult.Changed], [RefreshResult.Unchanged],
     * [RefreshResult.Skipped], atau [RefreshResult.Failed] — kegagalan
     * TIDAK lagi disamakan dengan "alamat sudah terbaru", agar UI tidak
     * melaporkan sukses palsu saat URL penemuan salah/mati. Pada semua
     * kegagalan alamat lama tetap dipakai. Panggilan rutin dibatasi tiap
     * 5 menit kecuali [force] true (mis. setelah gagal menghubungi server).
     */
    fun refresh(prefs: Prefs, force: Boolean = false): RefreshResult {
        val discovery = prefs.discoveryUrl?.trim()?.takeIf { it.isNotEmpty() }
            ?: return RefreshResult.Skipped
        val now = System.currentTimeMillis()
        if (!force && now - prefs.lastDiscoveryAt < MIN_INTERVAL_MS) {
            return RefreshResult.Skipped
        }
        prefs.lastDiscoveryAt = now
        val found = try {
            fetch(discovery)
        } catch (e: Exception) {
            return RefreshResult.Failed(e)
        }
        val normalized = found.trim().trimEnd('/')
        if (!normalized.startsWith("https://")) {
            return RefreshResult.Failed(
                IllegalStateException(
                    "Alamat dari URL penemuan bukan https:// — " +
                        "alamat lama tetap dipakai."
                )
            )
        }
        if (normalized == prefs.api) return RefreshResult.Unchanged
        prefs.api = normalized
        return RefreshResult.Changed
    }

    private fun fetch(discoveryUrl: String): String {
        val conn = (URL(discoveryUrl).openConnection() as HttpURLConnection).apply {
            requestMethod = "GET"
            connectTimeout = 10_000
            readTimeout = 10_000
            instanceFollowRedirects = true
            setRequestProperty("Accept", "application/json, text/plain")
            setRequestProperty("User-Agent", "QRISListener/${ApiClient.APP_VERSION}")
        }
        return try {
            val code = conn.responseCode
            if (code !in 200..299) {
                throw java.io.IOException(
                    "URL penemuan menjawab HTTP $code. " +
                        "Periksa alamat URL penemuan."
                )
            }
            val body = conn.inputStream.bufferedReader().readText().trim()
            val value = if (body.startsWith("{")) {
                val json = JSONObject(body)
                json.optString("api").ifBlank {
                    json.optString("apiBase").ifBlank { json.optString("url") }
                }
            } else {
                body.lineSequence().firstOrNull { it.isNotBlank() }?.trim().orEmpty()
            }
            value.ifBlank {
                throw java.io.IOException(
                    "Isi URL penemuan tidak dikenali. Isinya harus JSON " +
                        "{\"api\": \"https://…\"} atau satu baris URL https."
                )
            }
        } finally {
            conn.disconnect()
        }
    }
}
