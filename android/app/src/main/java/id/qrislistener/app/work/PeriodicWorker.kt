package id.qrislistener.app.work

import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.BatteryManager
import android.os.Build
import android.provider.Settings
import androidx.core.app.NotificationManagerCompat
import androidx.work.CoroutineWorker
import androidx.work.WorkerParameters
import id.qrislistener.app.BuildConfig
import id.qrislistener.app.Prefs
import id.qrislistener.app.api.ApiClient
import id.qrislistener.app.api.ApiException
import id.qrislistener.app.api.Discovery
import id.qrislistener.app.db.QueueDb
import id.qrislistener.app.listener.QrisListenerService
import org.json.JSONObject
import java.io.IOException

/** Heartbeat berkala + watchdog listener + flush antrean. */
class PeriodicWorker(context: Context, params: WorkerParameters) :
    CoroutineWorker(context, params) {

    override suspend fun doWork(): Result {
        val prefs = Prefs(applicationContext)
        if (!prefs.isPaired) return Result.success()
        runCatching { Discovery.refresh(prefs) }

        // Watchdog: listener terdaftar tapi tidak terhubung -> minta rebind.
        if (!prefs.listenerConnected && notificationAccessEnabled()) {
            runCatching {
                android.service.notification.NotificationListenerService.requestRebind(
                    ComponentName(applicationContext, QrisListenerService::class.java)
                )
            }
        }

        val dueMs = prefs.heartbeatSeconds() * 1000L
        if (System.currentTimeMillis() - prefs.lastHeartbeatAt >= dueMs) {
            try {
                val response = ApiClient(applicationContext, prefs)
                    .heartbeat(heartbeatPayload(prefs))
                prefs.lastHeartbeatAt = System.currentTimeMillis()
                response.optJSONObject("config")?.let { prefs.configJson = it.toString() }
            } catch (e: ApiException) {
                if (e.code == "device_revoked") {
                    prefs.wipe()
                    return Result.success()
                }
            } catch (e: IOException) {
                // abaikan, coba lagi periode berikutnya
            }
        }

        if (QueueDb.get(applicationContext).dao().pendingCount() > 0) {
            WorkScheduler.enqueueSend(applicationContext)
        }
        return Result.success()
    }

    private fun notificationAccessEnabled(): Boolean {
        val enabled = Settings.Secure.getString(
            applicationContext.contentResolver, "enabled_notification_listeners"
        ) ?: return false
        return enabled.contains(applicationContext.packageName)
    }

    private suspend fun heartbeatPayload(prefs: Prefs): JSONObject {
        val battery = applicationContext.registerReceiver(
            null, IntentFilter(Intent.ACTION_BATTERY_CHANGED)
        )
        val level = battery?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
        val scale = battery?.getIntExtra(BatteryManager.EXTRA_SCALE, 100) ?: 100
        val charging = (battery?.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) ?: 0) != 0
        val cm = applicationContext.getSystemService(ConnectivityManager::class.java)
        val caps = cm?.getNetworkCapabilities(cm.activeNetwork)
        val network = when {
            caps == null -> "none"
            caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> "wifi"
            caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> "cellular"
            else -> "other"
        }
        return JSONObject()
            .put("appVersion", ApiClient.APP_VERSION)
            .put("versionCode", BuildConfig.VERSION_CODE)
            .put("battery", if (level >= 0) level * 100 / scale else -1)
            .put("charging", charging)
            .put("network", network)
            .put("queue", QueueDb.get(applicationContext).dao().pendingCount())
            .put("dropped", prefs.dropped)
            .put("lastNotificationAt", prefs.lastNotificationAt)
            .put("androidVersion", Build.VERSION.RELEASE)
            .put("manufacturer", Build.MANUFACTURER)
            .put("model", Build.MODEL)
            .put("notificationAccess", notificationAccessEnabled())
            .put("listenerConnected", prefs.listenerConnected)
            .put(
                "notificationPermission",
                NotificationManagerCompat.from(applicationContext).areNotificationsEnabled()
            )
            .put("batteryUnrestricted", isBatteryUnrestricted())
    }

    private fun isBatteryUnrestricted(): Boolean {
        val pm = applicationContext.getSystemService(android.os.PowerManager::class.java)
        return pm?.isIgnoringBatteryOptimizations(applicationContext.packageName) ?: false
    }
}
