package id.qrislistener.app.api

import android.content.Context
import android.os.Build
import android.provider.Settings
import id.qrislistener.app.BuildConfig
import id.qrislistener.app.Prefs
import id.qrislistener.app.SecretStore
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest
import javax.crypto.Mac
import javax.crypto.spec.SecretKeySpec
import android.content.SharedPreferences

class ApiException(
    val status: Int,
    val code: String,
    message: String,
    val serverDateMs: Long = 0,
) : IOException(message)

data class PairResult(val deviceId: String, val secret: ByteArray, val config: JSONObject?)

/** Klien HTTP + penandatangan HMAC untuk API listener. */
class ApiClient(private val context: Context, private val prefs: Prefs) {

    private val shared: SharedPreferences =
        context.getSharedPreferences("qrislistener", Context.MODE_PRIVATE)

    fun pair(api: String, code: String, name: String): PairResult {
        val body = JSONObject()
            .put("code", code)
            .put("name", name)
            .put("appVersion", APP_VERSION)
            .putOpt("deviceHash", deviceHash())
        val json = request("POST", "$api/v1/listener/pair", body.toString(), null)
        val secretB64 = json.getString("deviceSecret")
        val secret = android.util.Base64.decode(
            secretB64.replace('-', '+').replace('_', '/'), android.util.Base64.DEFAULT
        )
        return PairResult(json.getString("deviceId"), secret, json.optJSONObject("config"))
    }

    fun postEvents(events: JSONArray): JSONObject =
        signed("POST", "/v1/listener/events", JSONObject().put("events", events))

    fun heartbeat(payload: JSONObject): JSONObject =
        signed("POST", "/v1/listener/heartbeat", payload)

    fun check(amount: Long): JSONObject =
        signed("POST", "/v1/listener/check", JSONObject().put("amount", amount))

    fun createInvoice(amount: Long, description: String, qrisId: String?): JSONObject =
        signed(
            "POST", "/v1/listener/invoices",
            JSONObject().put("amount", amount).put("description", description)
                .putOpt("qrisId", qrisId)
        )

    fun listInvoices(): JSONObject = signed("GET", "/v1/listener/invoices", null)

    fun markPaid(invoiceId: String): JSONObject =
        signed("POST", "/v1/listener/invoices/$invoiceId/mark-paid", JSONObject())

    private fun signed(method: String, path: String, body: JSONObject?): JSONObject {
        return try {
            doSigned(method, path, body)
        } catch (e: IOException) {
            // Gagal jaringan (bukan penolakan server): alamat server mungkin
            // sudah berganti. Ambil alamat terbaru dari URL penemuan, lalu
            // coba sekali lagi bila alamatnya berubah.
            if (e is ApiException) throw e
            if (Discovery.refresh(prefs, force = true)
                !is Discovery.RefreshResult.Changed
            ) throw e
            doSigned(method, path, body)
        }
    }

    private fun doSigned(method: String, path: String, body: JSONObject?): JSONObject {
        val api = prefs.api ?: throw ApiException(0, "not_paired", "Belum terhubung")
        val deviceId = prefs.deviceId ?: throw ApiException(0, "not_paired", "Belum terhubung")
        val secret = SecretStore.secret(shared)
            ?: throw ApiException(0, "not_paired", "Secret tidak ditemukan")
        val bodyStr = body?.toString() ?: ""
        val ts = (System.currentTimeMillis() / 1000).toString()
        val canonical = "$ts\n$method\n$path\n$bodyStr"
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(secret, "HmacSHA256"))
        val sig = mac.doFinal(canonical.toByteArray(Charsets.UTF_8))
            .joinToString("") { "%02x".format(it) }
        return request(
            method, "$api$path", bodyStr,
            mapOf(
                "X-KQ-Device" to deviceId,
                "X-KQ-Timestamp" to ts,
                "X-KQ-Signature" to sig,
            )
        )
    }

    private fun request(
        method: String, url: String, body: String, headers: Map<String, String>?
    ): JSONObject {
        val conn = (URL(url).openConnection() as HttpURLConnection).apply {
            requestMethod = method
            connectTimeout = 15_000
            readTimeout = 15_000
            instanceFollowRedirects = false
            setRequestProperty("Content-Type", "application/json")
            setRequestProperty("User-Agent", "QRISListener/$APP_VERSION (Android ${Build.VERSION.RELEASE})")
            headers?.forEach { (k, v) -> setRequestProperty(k, v) }
            if (method == "POST") {
                doOutput = true
                outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
            }
        }
        val status = conn.responseCode
        val serverDate = conn.date
        val text = runCatching {
            (if (status in 200..299) conn.inputStream else conn.errorStream)
                ?.bufferedReader()?.readText() ?: ""
        }.getOrDefault("")
        conn.disconnect()
        val json = runCatching { JSONObject(text) }.getOrDefault(JSONObject())
        if (status !in 200..299) {
            val code = json.optString("code", "http_$status")
            val msg = json.optString("message", "HTTP $status")
            if (code == "signature_invalid" && serverDate > 0) {
                val diff = kotlin.math.abs(serverDate - System.currentTimeMillis())
                if (diff > 300_000) prefs.clockWrong = true
            }
            throw ApiException(status, code, msg, serverDate)
        }
        prefs.lastOkAt = System.currentTimeMillis()
        if (prefs.clockWrong) prefs.clockWrong = false
        return json
    }

    private fun deviceHash(): String? {
        val id = Settings.Secure.getString(context.contentResolver, Settings.Secure.ANDROID_ID)
            ?: return null
        val digest = MessageDigest.getInstance("SHA-256").digest(id.toByteArray())
        return digest.joinToString("") { "%02x".format(it) }
    }

    companion object {
        val APP_VERSION: String = BuildConfig.VERSION_NAME
    }
}
