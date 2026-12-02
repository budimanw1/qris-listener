package id.qrislistener.app.health

import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.PowerManager
import android.provider.Settings
import androidx.core.app.NotificationManagerCompat

object HealthChecks {

    fun notificationAccessEnabled(context: Context): Boolean {
        val enabled = Settings.Secure.getString(
            context.contentResolver, "enabled_notification_listeners"
        ) ?: return false
        return enabled.contains(context.packageName)
    }

    fun openNotificationAccessSettings(context: Context) {
        context.startActivity(
            Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        )
    }

    fun batteryUnrestricted(context: Context): Boolean {
        val pm = context.getSystemService(PowerManager::class.java)
        return pm?.isIgnoringBatteryOptimizations(context.packageName) ?: false
    }

    fun requestBatteryUnrestricted(context: Context) {
        runCatching {
            context.startActivity(
                Intent(
                    Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                    Uri.parse("package:${context.packageName}")
                ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            )
        }
    }

    fun notificationsEnabled(context: Context): Boolean =
        NotificationManagerCompat.from(context).areNotificationsEnabled()

    /** Komponen autostart/background per vendor; kosong bila tidak dikenal. */
    fun vendorAutostartCandidates(): List<Pair<String, String>> {
        val brand = (Build.MANUFACTURER + " " + Build.BRAND).lowercase()
        return when {
            listOf("xiaomi", "redmi", "poco").any { it in brand } -> listOf(
                "com.miui.securitycenter" to "com.miui.permcenter.autostart.AutoStartManagementActivity",
                "com.miui.powerkeeper" to "com.miui.powerkeeper.ui.HiddenAppsConfigActivity",
            )
            listOf("oppo", "realme", "oneplus").any { it in brand } -> listOf(
                "com.coloros.safecenter" to "com.coloros.safecenter.permission.startup.StartupAppListActivity",
                "com.oplus.safecenter" to "com.oplus.safecenter.permission.startup.StartupAppListActivity",
                "com.oppo.safe" to "com.oppo.safe.permission.startup.StartupAppListActivity",
            )
            listOf("vivo", "iqoo").any { it in brand } -> listOf(
                "com.vivo.permissionmanager" to "com.vivo.permissionmanager.activity.BgStartUpManagerActivity",
                "com.iqoo.secure" to "com.iqoo.secure.ui.phoneoptimize.BgStartUpManager",
                "com.vivo.permissionmanager" to "com.vivo.permissionmanager.activity.SoftPermissionDetailActivity",
                "com.vivo.permissionmanager" to "com.vivo.permissionmanager.activity.PurifySpaceActivity",
            )
            listOf("huawei", "honor").any { it in brand } -> listOf(
                "com.huawei.systemmanager" to "com.huawei.systemmanager.startupmgr.ui.StartupNormalAppListActivity",
                "com.huawei.systemmanager" to "com.huawei.systemmanager.optimize.process.ProtectActivity",
            )
            listOf("infinix", "tecno", "itel", "transsion").any { it in brand } -> listOf(
                "com.transsion.phonemaster" to "com.transsion.phonemaster.activity.MainActivity",
            )
            "asus" in brand -> listOf(
                "com.asus.mobilemanager" to "com.asus.mobilemanager.MainActivity",
            )
            else -> emptyList()
        }
    }

    /**
     * Buka halaman autostart vendor: coba tiap kandidat sampai ada yang
     * berhasil dibuka (komponen yang tidak ada/tidak diekspor melempar
     * exception yang ditangkap). Bila semua gagal, buka halaman detail
     * aplikasi di Pengaturan Android sebagai jalan terakhir.
     * Mengembalikan true bila halaman autostart vendor yang terbuka.
     */
    fun openVendorAutostartSettings(context: Context): Boolean {
        for ((pkg, cls) in vendorAutostartCandidates()) {
            val intent = Intent().setComponent(ComponentName(pkg, cls))
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            if (runCatching { context.startActivity(intent) }.isSuccess) return true
        }
        runCatching {
            context.startActivity(
                Intent(
                    Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                    Uri.parse("package:${context.packageName}")
                ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            )
        }
        return false
    }
}
