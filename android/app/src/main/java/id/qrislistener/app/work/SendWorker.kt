package id.qrislistener.app.work

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.work.CoroutineWorker
import androidx.work.WorkerParameters
import id.qrislistener.app.MainActivity
import id.qrislistener.app.Prefs
import id.qrislistener.app.R
import id.qrislistener.app.api.ApiClient
import id.qrislistener.app.api.ApiException
import id.qrislistener.app.api.Discovery
import id.qrislistener.app.db.QueuedEvent
import id.qrislistener.app.db.QueueDb
import id.qrislistener.app.tts.AngkaKeKata
import id.qrislistener.app.tts.TtsAnnouncer
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException

class SendWorker(context: Context, params: WorkerParameters) :
    CoroutineWorker(context, params) {

    override suspend fun doWork(): Result {
        val prefs = Prefs(applicationContext)
        if (!prefs.isPaired) return Result.success()
        runCatching { Discovery.refresh(prefs) }
        val dao = QueueDb.get(applicationContext).dao()
        val cutoff = System.currentTimeMillis() - SEVEN_DAYS_MS
        val pruned = dao.pruneQueue(cutoff)
        if (pruned > 0) prefs.dropped = prefs.dropped + pruned
        dao.pruneSent(cutoff)

        val pending = dao.pending()
        if (pending.isEmpty()) return Result.success()
        val api = ApiClient(applicationContext, prefs)
        return try {
            for (batch in batches(pending)) {
                sendBatch(api, dao, prefs, batch)
            }
            Result.success()
        } catch (e: ApiException) {
            if (e.code == "device_revoked") {
                notifyRevoked()
                prefs.wipe()
                Result.success()
            } else if (isPermanent(e)) {
                Log.w(TAG, "server refused batch: ${e.code} ${e.message}")
                Result.success()
            } else {
                Result.retry()
            }
        } catch (e: IOException) {
            Result.retry()
        }
    }

    private suspend fun sendBatch(
        api: ApiClient,
        dao: id.qrislistener.app.db.QueueDao,
        prefs: Prefs,
        batch: List<QueuedEvent>,
    ) {
        val events = JSONArray()
        batch.forEach { events.put(it.toJson()) }
        try {
            val response = api.postEvents(events)
            val results = response.optJSONArray("results") ?: JSONArray()
            val acked = mutableListOf<String>()
            val byId = batch.associateBy { it.id }
            for (i in 0 until results.length()) {
                val r = results.optJSONObject(i) ?: continue
                val id = r.optString("id")
                acked += id
                handleOutcome(prefs, byId[id], r.optString("outcome"), r.optLong("amount"))
            }
            if (acked.isNotEmpty()) dao.markSent(acked, System.currentTimeMillis())
        } catch (e: ApiException) {
            if (e.status == 413 && batch.size > 1) {
                val mid = batch.size / 2
                sendBatch(api, dao, prefs, batch.subList(0, mid))
                sendBatch(api, dao, prefs, batch.subList(mid, batch.size))
            } else if (isPermanent(e)) {
                Log.w(TAG, "server refused ${batch.size} events: ${e.code} ${e.message}")
                dao.markSent(batch.map { it.id }, System.currentTimeMillis())
            } else {
                throw e
            }
        }
    }

    private fun isPermanent(e: ApiException): Boolean =
        e.status in 400..499 && e.status !in setOf(401, 408, 429)

    private fun handleOutcome(
        prefs: Prefs, event: QueuedEvent?, outcome: String, amount: Long
    ) {
        val ageMs = if (event != null) System.currentTimeMillis() - event.postedAt else Long.MAX_VALUE
        when (outcome) {
            "paid", "paid_late" -> {
                if (ageMs < 600_000 && prefs.speakPaid && amount > 0) {
                    TtsAnnouncer.speakPaid(applicationContext, amount)
                }
            }
            "unmatched" -> {
                notifyUnmatched(amount)
                if (prefs.speakUnmatched && amount > 0) {
                    TtsAnnouncer.speak(
                        applicationContext,
                        "Pembayaran ${AngkaKeKata.convert(amount)} rupiah belum cocok"
                    )
                }
            }
            "invalid" -> Log.w(TAG, "event invalid: ${event?.id}")
        }
    }

    private fun batches(events: List<QueuedEvent>): List<List<QueuedEvent>> {
        val out = mutableListOf<List<QueuedEvent>>()
        var current = mutableListOf<QueuedEvent>()
        var bytes = 0
        for (ev in events) {
            val size = ev.toJson().toString().toByteArray(Charsets.UTF_8).size
            if (current.size >= 50 || (bytes + size > 49_152 && current.isNotEmpty())) {
                out += current
                current = mutableListOf()
                bytes = 0
            }
            current += ev
            bytes += size
        }
        if (current.isNotEmpty()) out += current
        return out
    }

    private fun QueuedEvent.toJson(): JSONObject = JSONObject()
        .put("id", id).put("pkg", pkg).put("title", title).put("text", text)
        .put("bigText", bigText).put("subText", subText).put("lines", lines)
        .put("groupSummary", groupSummary).put("postedAt", postedAt)
        .put("queuedAt", queuedAt)

    private fun notifyUnmatched(amount: Long) {
        val nm = applicationContext.getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(
            NotificationChannel("payments", "Pembayaran", NotificationManager.IMPORTANCE_HIGH)
        )
        val intent = Intent(applicationContext, MainActivity::class.java)
            .putExtra("checkAmount", amount)
        val pending = PendingIntent.getActivity(
            applicationContext, 1, intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val notif = NotificationCompat.Builder(applicationContext, "payments")
            .setSmallIcon(R.drawable.ic_stat_listener)
            .setContentTitle("Pembayaran belum cocok")
            .setContentText("Nominal Rp$amount tidak cocok dengan tagihan mana pun. Ketuk untuk cek.")
            .setContentIntent(pending)
            .setAutoCancel(true)
            .build()
        runCatching { nm.notify(2, notif) }
    }

    private fun notifyRevoked() {
        val nm = applicationContext.getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(
            NotificationChannel("alerts", "Peringatan", NotificationManager.IMPORTANCE_HIGH)
        )
        val openApp = PendingIntent.getActivity(
            applicationContext, 3,
            Intent(applicationContext, MainActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val notif = NotificationCompat.Builder(applicationContext, "alerts")
            .setSmallIcon(R.drawable.ic_stat_listener)
            .setContentTitle("Perangkat dicabut")
            .setContentText("Akses perangkat ini dicabut dari dashboard. Ketuk untuk menghubungkan ulang.")
            .setContentIntent(openApp)
            .setAutoCancel(true)
            .build()
        runCatching { nm.notify(3, notif) }
    }

    companion object {
        private const val TAG = "SendWorker"
        private const val SEVEN_DAYS_MS = 604_800_000L
    }
}
