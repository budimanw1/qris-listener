package id.qrislistener.app

import android.content.Context
import android.content.SharedPreferences
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import org.json.JSONObject
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** Penyimpanan lokal: SharedPreferences + secret terenkripsi Keystore. */
class Prefs(context: Context) {
    private val prefs: SharedPreferences =
        context.getSharedPreferences("qrislistener", Context.MODE_PRIVATE)

    var api: String?
        get() = prefs.getString("api", null)
        set(v) = prefs.edit().putString("api", v).apply()
    var discoveryUrl: String?
        get() = prefs.getString("discoveryUrl", null)
        set(v) = prefs.edit().putString("discoveryUrl", v).apply()
    var lastDiscoveryAt: Long
        get() = prefs.getLong("lastDiscoveryAt", 0)
        set(v) = prefs.edit().putLong("lastDiscoveryAt", v).apply()
    var deviceId: String?
        get() = prefs.getString("deviceId", null)
        set(v) = prefs.edit().putString("deviceId", v).apply()
    var deviceName: String?
        get() = prefs.getString("deviceName", null)
        set(v) = prefs.edit().putString("deviceName", v).apply()
    var configJson: String?
        get() = prefs.getString("config", null)
        set(v) = prefs.edit().putString("config", v).apply()
    var lastOkAt: Long
        get() = prefs.getLong("lastOkAt", 0)
        set(v) = prefs.edit().putLong("lastOkAt", v).apply()
    var lastHeartbeatAt: Long
        get() = prefs.getLong("lastHeartbeatAt", 0)
        set(v) = prefs.edit().putLong("lastHeartbeatAt", v).apply()
    var lastNotificationAt: Long
        get() = prefs.getLong("lastNotificationAt", 0)
        set(v) = prefs.edit().putLong("lastNotificationAt", v).apply()
    var dropped: Long
        get() = prefs.getLong("dropped", 0)
        set(v) = prefs.edit().putLong("dropped", v).apply()
    var clockWrong: Boolean
        get() = prefs.getBoolean("clockWrong", false)
        set(v) = prefs.edit().putBoolean("clockWrong", v).apply()
    var speakPaid: Boolean
        get() = prefs.getBoolean("speakPaid", true)
        set(v) = prefs.edit().putBoolean("speakPaid", v).apply()
    var speakUnmatched: Boolean
        get() = prefs.getBoolean("speakUnmatched", false)
        set(v) = prefs.edit().putBoolean("speakUnmatched", v).apply()
    var listenerConnected: Boolean
        get() = prefs.getBoolean("listenerConnected", false)
        set(v) = prefs.edit().putBoolean("listenerConnected", v).apply()

    var enabledApps: Set<String>
        get() = prefs.getStringSet("enabledApps", MerchantApps.PACKAGES)
            ?: MerchantApps.PACKAGES
        set(v) = prefs.edit().putStringSet("enabledApps", v).apply()

    val isPaired: Boolean
        get() = api != null && deviceId != null && prefs.contains("secret")

    fun config(): JSONObject? = configJson?.let { runCatching { JSONObject(it) }.getOrNull() }

    fun heartbeatSeconds(): Int {
        val v = config()?.optInt("heartbeatSeconds", 180) ?: 180
        return v.coerceIn(30, 3600)
    }

    fun configPackages(): Set<String> {
        val arr = config()?.optJSONArray("packages") ?: return MerchantApps.PACKAGES
        return (0 until arr.length()).map { arr.optString(it) }.toSet()
    }

    fun savePairing(api: String, deviceId: String, deviceName: String,
                    secret: ByteArray, config: JSONObject?) {
        SecretStore.encryptInto(prefs, secret)
        prefs.edit()
            .putString("api", api)
            .putString("deviceId", deviceId)
            .putString("deviceName", deviceName)
            .putString("config", config?.toString())
            .putLong("pairedAt", System.currentTimeMillis())
            .putLong("lastOkAt", System.currentTimeMillis())
            .putBoolean("clockWrong", false)
            .apply()
        SecretStore.cache(secret)
    }

    fun wipe() {
        SecretStore.clearCache()
        prefs.edit().clear().apply()
        SecretStore.deleteKey()
    }
}

object SecretStore {
    private const val ALIAS = "qris-device-secret"
    @Volatile private var cached: ByteArray? = null

    fun cache(secret: ByteArray) { cached = secret }
    fun clearCache() { cached = null }

    private fun key(): SecretKey {
        val ks = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        (ks.getEntry(ALIAS, null) as? KeyStore.SecretKeyEntry)?.let { return it.secretKey }
        val gen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        gen.init(
            KeyGenParameterSpec.Builder(
                ALIAS,
                KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
            )
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build()
        )
        return gen.generateKey()
    }

    fun encryptInto(prefs: SharedPreferences, secret: ByteArray) {
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, key())
        val ct = cipher.doFinal(secret)
        prefs.edit()
            .putString("secret", Base64.encodeToString(ct, Base64.NO_WRAP))
            .putString("secretIv", Base64.encodeToString(cipher.iv, Base64.NO_WRAP))
            .apply()
    }

    fun secret(prefs: SharedPreferences): ByteArray? {
        cached?.let { return it }
        val ctB64 = prefs.getString("secret", null) ?: return null
        val ivB64 = prefs.getString("secretIv", null) ?: return null
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(
            Cipher.DECRYPT_MODE, key(),
            GCMParameterSpec(128, Base64.decode(ivB64, Base64.NO_WRAP))
        )
        val plain = cipher.doFinal(Base64.decode(ctB64, Base64.NO_WRAP))
        cached = plain
        return plain
    }

    fun deleteKey() {
        runCatching {
            KeyStore.getInstance("AndroidKeyStore").apply {
                load(null)
                if (containsAlias(ALIAS)) deleteEntry(ALIAS)
            }
        }
    }
}
