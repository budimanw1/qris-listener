package id.qrislistener.app

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.background
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.Checkbox
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import com.google.zxing.integration.android.IntentIntegrator
import id.qrislistener.app.api.ApiClient
import id.qrislistener.app.api.ApiException
import id.qrislistener.app.api.Discovery
import id.qrislistener.app.db.QueueDb
import id.qrislistener.app.health.HealthChecks
import id.qrislistener.app.work.WorkScheduler
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.net.URLDecoder
import java.text.NumberFormat
import java.util.Locale

class MainActivity : ComponentActivity() {

    private var scannedText by mutableStateOf<String?>(null)
    private var deepLink by mutableStateOf<Uri?>(null)

    // Nominal dari notifikasi "Pembayaran belum cocok" (SendWorker
    // mengirim extra "checkAmount"); diisi ke field Cek Nominal.
    private var pendingCheckAmount by mutableStateOf<Long?>(null)

    private val notifPermission = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        deepLink = intent?.data
        pendingCheckAmount = intent?.getLongExtra("checkAmount", -1L)
            ?.takeIf { it > 0 }
        if (Build.VERSION.SDK_INT >= 33 &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
            != PackageManager.PERMISSION_GRANTED
        ) {
            notifPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
        setContent {
            QrisTheme {
                AppScreen(
                    scannedText = scannedText,
                    deepLink = deepLink,
                    pendingCheckAmount = pendingCheckAmount,
                    onConsumeCheckAmount = { pendingCheckAmount = null },
                    onScan = {
                        IntentIntegrator(this)
                            .setDesiredBarcodeFormats(IntentIntegrator.QR_CODE)
                            .setPrompt("Pindai QR kode pairing")
                            .setBeepEnabled(true)
                            .initiateScan()
                    },
                    onConsumeScan = { scannedText = null; deepLink = null },
                )
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        deepLink = intent.data
        pendingCheckAmount = intent.getLongExtra("checkAmount", -1L)
            .takeIf { it > 0 }
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        val result = IntentIntegrator.parseActivityResult(requestCode, resultCode, data)
        if (result != null && result.contents != null) {
            scannedText = result.contents
        } else {
            super.onActivityResult(requestCode, resultCode, data)
        }
    }
}

/** Tema standar keterlihatan tinggi: biru #1d4ed8 (terang) / #60a5fa (gelap). */
@Composable
private fun QrisTheme(content: @Composable () -> Unit) {
    val dark = isSystemInDarkTheme()
    val scheme = if (dark) {
        darkColorScheme(
            primary = Color(0xFF60A5FA),
            onPrimary = Color(0xFF0B1220),
            background = Color(0xFF0F1115),
            surface = Color(0xFF171B21),
            onBackground = Color(0xFFF3F4F6),
            onSurface = Color(0xFFF3F4F6),
        )
    } else {
        lightColorScheme(
            primary = Color(0xFF1D4ED8),
            onPrimary = Color(0xFFFFFFFF),
            background = Color(0xFFF8F9FA),
            surface = Color(0xFFFFFFFF),
            onBackground = Color(0xFF111827),
            onSurface = Color(0xFF111827),
        )
    }
    MaterialTheme(colorScheme = scheme, content = content)
}

private fun okColor(dark: Boolean) = if (dark) Color(0xFF4ADE80) else Color(0xFF15803D)
private fun warnColor(dark: Boolean) = if (dark) Color(0xFFFBBF24) else Color(0xFFB45309)

private data class PairInput(val code: String, val api: String?, val discovery: String? = null)

// Format kode pairing server: 8 karakter dari alfabet tanpa karakter yang
// mudah tertukar (tanpa I, O, 0, 1) — lihat create_pair_code di server.
private val PAIR_CODE_REGEX = Regex("^[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{8}$")

private fun parsePairInput(raw: String): PairInput? {
    val text = raw.trim()
    if (!text.contains("://")) {
        // Teks polos hanya diterima bila persis berbentuk kode pairing.
        // QR pembayaran QRIS (string EMVCo) dan teks lain ditolak di sini
        // agar tidak mengisi field kode seolah-olah berhasil.
        val code = text.uppercase()
        return if (PAIR_CODE_REGEX.matches(code)) PairInput(code, null) else null
    }
    val uri = runCatching { Uri.parse(text) }.getOrNull() ?: return null
    if (uri.scheme !in setOf("qrislistener", "konekqr") || uri.host != "pair") return null
    val code = uri.getQueryParameter("code")?.trim()?.uppercase()
        ?.takeIf { PAIR_CODE_REGEX.matches(it) } ?: return null
    val api = uri.getQueryParameter("api")?.let { URLDecoder.decode(it, "UTF-8") }
    val discovery = uri.getQueryParameter("discovery")?.let { URLDecoder.decode(it, "UTF-8") }
    return PairInput(code, api, discovery)
}

@Composable
private fun AppScreen(
    scannedText: String?,
    deepLink: Uri?,
    pendingCheckAmount: Long?,
    onConsumeCheckAmount: () -> Unit,
    onScan: () -> Unit,
    onConsumeScan: () -> Unit,
) {
    val context = LocalContext.current
    val prefs = remember { Prefs(context) }
    var paired by remember { mutableStateOf(prefs.isPaired) }
    var serverUrl by rememberSaveable { mutableStateOf(prefs.api ?: "https://") }
    var discoveryUrl by rememberSaveable { mutableStateOf(prefs.discoveryUrl ?: "") }
    var code by rememberSaveable { mutableStateOf("") }
    var deviceName by rememberSaveable { mutableStateOf(Build.MODEL ?: "HP Kasir") }
    var status by remember { mutableStateOf("") }
    var statusIsError by remember { mutableStateOf(false) }
    var busy by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()

    LaunchedEffect(Unit) {
        // Ikuti alamat server terbaru bila URL penemuan diatur.
        withContext(Dispatchers.IO) { runCatching { Discovery.refresh(prefs, force = true) } }
        prefs.api?.let { serverUrl = it }
    }

    LaunchedEffect(scannedText, deepLink) {
        val incoming = scannedText ?: deepLink?.toString()
        if (incoming != null) {
            val parsed = parsePairInput(incoming)
            if (parsed != null) {
                code = parsed.code
                parsed.api?.let { a -> serverUrl = a }
                parsed.discovery?.let { d -> discoveryUrl = d }
                status = "Kode pairing terisi dari QR. Periksa alamat server, lalu ketuk Hubungkan."
                statusIsError = false
            } else {
                status = "QR tidak dikenali sebagai kode pairing. " +
                    "Pastikan QR berasal dari menu Perangkat di dashboard server Anda."
                statusIsError = true
            }
            onConsumeScan()
        }
    }

    Column(
        Modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState())
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp)
    ) {
        Row(
            Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically
        ) {
            Text(
                "Listener QRIS",
                style = MaterialTheme.typography.headlineMedium,
                fontWeight = FontWeight.Bold
            )
            Surface(
                shape = RoundedCornerShape(50),
                color = MaterialTheme.colorScheme.primary.copy(alpha = 0.12f)
            ) {
                Text(
                    "v${ApiClient.APP_VERSION}",
                    modifier = Modifier.padding(horizontal = 10.dp, vertical = 4.dp),
                    style = MaterialTheme.typography.labelLarge,
                    color = MaterialTheme.colorScheme.primary,
                    fontWeight = FontWeight.Bold
                )
            }
        }
        Text(
            "Aplikasi ini membaca notifikasi pembayaran dari aplikasi merchant " +
                "yang Anda pilih dan meneruskannya ke server Anda sendiri untuk " +
                "dicocokkan dengan tagihan. Tidak ada data lain yang dibaca.",
            style = MaterialTheme.typography.bodyMedium,
            color = MaterialTheme.colorScheme.onSurfaceVariant
        )

        if (!paired) {
            PairingCard(
                serverUrl = serverUrl,
                onServerUrlChange = { serverUrl = it },
                code = code,
                onCodeChange = { code = it },
                deviceName = deviceName,
                onDeviceNameChange = { deviceName = it },
                discoveryUrl = discoveryUrl,
                onDiscoveryUrlChange = { discoveryUrl = it },
                busy = busy,
                onScan = onScan,
                onConnect = {
                    val parsed = parsePairInput(code)
                    val finalCode = parsed?.code ?: code.trim()
                    val finalApi = (parsed?.api ?: serverUrl).trim().trimEnd('/')
                    when {
                        finalCode.isBlank() -> {
                            status = "Isi kode pairing dulu, atau pindai QR dari dashboard."
                            statusIsError = true
                        }
                        parsed == null && code.contains("://") -> {
                            status = "QR tidak dikenali sebagai kode pairing. " +
                                "Pastikan QR berasal dari menu Perangkat di " +
                                "dashboard server Anda."
                            statusIsError = true
                        }
                        !finalApi.startsWith("https://") -> {
                            status = "Alamat server harus diawali https://"
                            statusIsError = true
                        }
                        else -> {
                            busy = true
                            status = "Menghubungkan ke server…"
                            statusIsError = false
                            scope.launch {
                                val result = withContext(Dispatchers.IO) {
                                    runCatching {
                                        val api = ApiClient(context, prefs)
                                        val r = api.pair(finalApi, finalCode, deviceName)
                                        prefs.savePairing(
                                            finalApi, r.deviceId, deviceName,
                                            r.secret, r.config
                                        )
                                        prefs.discoveryUrl =
                                            (parsed?.discovery ?: discoveryUrl)
                                                .trim().ifBlank { null }
                                        WorkScheduler.enqueueSend(context)
                                        r.deviceId
                                    }
                                }
                                result.onSuccess {
                                    paired = true
                                    status = "Terhubung sebagai \"$deviceName\". " +
                                        "Sekarang aktifkan akses notifikasi di " +
                                        "bagian Izin & Kesehatan HP."
                                    statusIsError = false
                                }.onFailure { e ->
                                    status = friendlyError(e)
                                    statusIsError = true
                                }
                                busy = false
                            }
                        }
                    }
                }
            )
        } else {
            StatusSection(
                prefs,
                pendingCheckAmount = pendingCheckAmount,
                onConsumeCheckAmount = onConsumeCheckAmount,
                onUnpair = {
                    paired = false
                    status = "Perangkat diputuskan dari server."
                    statusIsError = false
                }
            )
        }

        AnimatedVisibility(visible = status.isNotEmpty()) {
            Text(
                status,
                style = MaterialTheme.typography.bodyMedium,
                color = if (statusIsError) MaterialTheme.colorScheme.error
                        else MaterialTheme.colorScheme.onSurface
            )
        }

        HealthSection()
        Spacer(Modifier.height(8.dp))
    }
}

@Composable
private fun PairingCard(
    serverUrl: String,
    onServerUrlChange: (String) -> Unit,
    code: String,
    onCodeChange: (String) -> Unit,
    deviceName: String,
    onDeviceNameChange: (String) -> Unit,
    discoveryUrl: String,
    onDiscoveryUrlChange: (String) -> Unit,
    busy: Boolean,
    onScan: () -> Unit,
    onConnect: () -> Unit,
) {
    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text(
                "Hubungkan ke Server",
                style = MaterialTheme.typography.titleLarge,
                fontWeight = FontWeight.Bold
            )
            Text(
                "1. Buka dashboard server Anda, masuk menu Perangkat, lalu buat kode pairing.\n" +
                    "2. Pindai QR-nya dengan tombol di bawah, atau ketik kodenya manual.\n" +
                    "3. Ketuk Hubungkan. Kode hanya berlaku 15 menit dan sekali pakai.",
                style = MaterialTheme.typography.bodyMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
            OutlinedTextField(
                value = serverUrl, onValueChange = onServerUrlChange,
                label = { Text("Alamat server") },
                supportingText = { Text("Contoh: https://qris.tokoanda.id") },
                keyboardOptions = KeyboardOptions(
                    keyboardType = KeyboardType.Uri,
                    capitalization = KeyboardCapitalization.None,
                    autoCorrectEnabled = false,
                    imeAction = ImeAction.Next
                ),
                modifier = Modifier.fillMaxWidth(), singleLine = true
            )
            OutlinedTextField(
                value = code,
                onValueChange = { input ->
                    // Kode mentah selalu huruf besar; tautan pairing jangan diubah.
                    onCodeChange(if (input.contains("://")) input else input.uppercase())
                },
                label = { Text("Kode pairing") },
                supportingText = { Text("Dari dashboard, atau tempel tautan pairing utuh.") },
                keyboardOptions = KeyboardOptions(
                    capitalization = KeyboardCapitalization.Characters,
                    autoCorrectEnabled = false,
                    imeAction = ImeAction.Next
                ),
                modifier = Modifier.fillMaxWidth(), singleLine = true
            )
            OutlinedTextField(
                value = deviceName, onValueChange = onDeviceNameChange,
                label = { Text("Nama perangkat") },
                supportingText = { Text("Nama HP ini di dashboard, mis. HP Kasir 1.") },
                keyboardOptions = KeyboardOptions(imeAction = ImeAction.Next),
                modifier = Modifier.fillMaxWidth(), singleLine = true
            )
            OutlinedTextField(
                value = discoveryUrl, onValueChange = onDiscoveryUrlChange,
                label = { Text("URL penemuan server (opsional)") },
                supportingText = {
                    Text(
                        "Bila diisi, aplikasi otomatis mengikuti alamat server " +
                            "terbaru dari URL ini (mis. saat URL tunnel berganti), " +
                            "tanpa perlu pairing ulang."
                    )
                },
                keyboardOptions = KeyboardOptions(
                    keyboardType = KeyboardType.Uri,
                    capitalization = KeyboardCapitalization.None,
                    autoCorrectEnabled = false,
                    imeAction = ImeAction.Done
                ),
                modifier = Modifier.fillMaxWidth(), singleLine = true
            )
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(
                    enabled = !busy,
                    onClick = onConnect,
                    modifier = Modifier
                        .weight(1f)
                        .heightIn(min = 48.dp)
                ) {
                    if (busy) {
                        CircularProgressIndicator(
                            modifier = Modifier.size(20.dp),
                            strokeWidth = 2.dp
                        )
                        Spacer(Modifier.size(8.dp))
                        Text("Menghubungkan…")
                    } else {
                        Text("Hubungkan")
                    }
                }
                OutlinedButton(
                    onClick = onScan,
                    enabled = !busy,
                    modifier = Modifier.heightIn(min = 48.dp)
                ) { Text("Pindai QR") }
            }
        }
    }
}

@Composable
private fun StatusSection(
    prefs: Prefs,
    pendingCheckAmount: Long?,
    onConsumeCheckAmount: () -> Unit,
    onUnpair: () -> Unit,
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val dark = isSystemInDarkTheme()
    var queueCount by remember { mutableStateOf(0) }
    var lastOkAt by remember { mutableStateOf(prefs.lastOkAt) }
    var lastNotificationAt by remember { mutableStateOf(prefs.lastNotificationAt) }
    var clockWrong by remember { mutableStateOf(prefs.clockWrong) }
    var dropped by remember { mutableStateOf(prefs.dropped) }
    var serverShown by remember { mutableStateOf(prefs.api ?: "-") }
    var accessOn by remember { mutableStateOf(HealthChecks.notificationAccessEnabled(context)) }
    var speakPaid by remember { mutableStateOf(prefs.speakPaid) }
    var speakUnmatched by remember { mutableStateOf(prefs.speakUnmatched) }
    var enabledApps by remember { mutableStateOf(prefs.enabledApps) }
    var checkAmount by rememberSaveable { mutableStateOf("") }
    var checkResult by remember { mutableStateOf("") }
    var checkBusy by remember { mutableStateOf(false) }
    var heartbeatBusy by remember { mutableStateOf(false) }
    var heartbeatResult by remember { mutableStateOf("") }
    var showUnpairDialog by remember { mutableStateOf(false) }
    // Tick waktu yang diperbarui polling: memaksa hero & teks relatif
    // dihitung ulang tiap 10 detik walau nilai lain tidak berubah.
    var nowTick by remember { mutableStateOf(System.currentTimeMillis()) }

    // Nominal dari notifikasi "Pembayaran belum cocok" yang diketuk:
    // isi field Cek Nominal otomatis, lalu tandai sudah dikonsumsi.
    LaunchedEffect(pendingCheckAmount) {
        pendingCheckAmount?.let {
            checkAmount = it.toString()
            onConsumeCheckAmount()
        }
    }

    LaunchedEffect(Unit) {
        while (true) {
            queueCount = withContext(Dispatchers.IO) {
                QueueDb.get(context).dao().pendingCount()
            }
            lastOkAt = prefs.lastOkAt
            lastNotificationAt = prefs.lastNotificationAt
            clockWrong = prefs.clockWrong
            dropped = prefs.dropped
            serverShown = prefs.api ?: "-"
            accessOn = HealthChecks.notificationAccessEnabled(context)
            nowTick = System.currentTimeMillis()
            delay(10_000)
        }
    }

    val now = nowTick
    // Samakan dengan jendela "Online" dashboard: kontak ≤7 menit.
    val staleMs = 7 * 60 * 1000L
    val (heroText, heroColor, heroSub) = when {
        !accessOn -> Triple(
            "PERLU TINDAKAN",
            MaterialTheme.colorScheme.error,
            "Akses notifikasi belum aktif — pembayaran tidak akan terbaca. " +
                "Aktifkan di bagian Izin & Kesehatan HP di bawah."
        )
        clockWrong -> Triple(
            "PERLU TINDAKAN",
            warnColor(dark),
            "Jam HP tidak sinkron dengan server. Aktifkan waktu otomatis " +
                "di pengaturan HP agar tanda tangan keamanan diterima."
        )
        lastOkAt == 0L -> Triple(
            "BELUM TERBUKTI TERHUBUNG",
            warnColor(dark),
            "HP sudah terhubung, tetapi belum pernah berhasil menghubungi " +
                "server. Ketuk \"Tes koneksi ke server\" di bawah untuk " +
                "memastikan HP bisa menjangkau server."
        )
        lastOkAt > 0 && now - lastOkAt > staleMs -> Triple(
            "KONEKSI BERMASALAH",
            warnColor(dark),
            "Server belum terjangkau sejak ${relativeTime(lastOkAt)}. " +
                "Periksa internet HP dan alamat server."
        )
        else -> Triple(
            "MENDENGARKAN",
            okColor(dark),
            "Siap membaca notifikasi pembayaran dan meneruskannya ke server."
        )
    }

    Card(
        Modifier.fillMaxWidth(),
        colors = CardDefaults.cardColors(
            containerColor = heroColor.copy(alpha = 0.10f)
        )
    ) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Box(
                    Modifier
                        .size(18.dp)
                        .background(heroColor, CircleShape)
                )
                Spacer(Modifier.size(10.dp))
                Text(
                    heroText,
                    style = MaterialTheme.typography.headlineSmall,
                    fontWeight = FontWeight.Bold,
                    color = heroColor
                )
            }
            Text(heroSub, style = MaterialTheme.typography.bodyMedium)
            Spacer(Modifier.height(4.dp))
            StatusRow("Perangkat", prefs.deviceName ?: "-")
            StatusRow("Server", serverShown)
            StatusRow(
                "Terakhir kontak server",
                if (lastOkAt > 0) "${relativeTime(lastOkAt)} (${formatTime(lastOkAt)})" else "-"
            )
            StatusRow(
                "Notifikasi pembayaran terakhir",
                if (lastNotificationAt > 0) relativeTime(lastNotificationAt) else "belum ada"
            )
            StatusRow(
                "Antrean belum terkirim",
                if (queueCount == 0) "0 — semua terkirim" else "$queueCount menunggu terkirim"
            )
            if (dropped > 0) {
                Text(
                    "Perhatian: $dropped notifikasi terbuang karena antrean penuh. " +
                        "Periksa koneksi internet HP.",
                    color = warnColor(dark),
                    style = MaterialTheme.typography.bodyMedium,
                    fontWeight = FontWeight.Bold
                )
            }
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(
                    onClick = {
                        WorkScheduler.enqueueSend(context)
                        heartbeatResult = "Perintah kirim antrean dijalankan. " +
                            "Antrean terkirim begitu ada koneksi internet."
                    },
                    modifier = Modifier
                        .weight(1f)
                        .heightIn(min = 48.dp)
                ) { Text("Kirim antrean sekarang") }
                OutlinedButton(
                    enabled = !heartbeatBusy,
                    onClick = {
                        heartbeatBusy = true
                        heartbeatResult = ""
                        scope.launch {
                            heartbeatResult = withContext(Dispatchers.IO) {
                                runCatching {
                                    ApiClient(context, prefs).heartbeat(
                                        JSONObject().put("appVersion", ApiClient.APP_VERSION)
                                    )
                                    lastOkAt = prefs.lastOkAt
                                    "Koneksi OK. Server merespons."
                                }.getOrElse { friendlyError(it) }
                            }
                            heartbeatBusy = false
                        }
                    },
                    modifier = Modifier.heightIn(min = 48.dp)
                ) {
                    if (heartbeatBusy) {
                        CircularProgressIndicator(
                            modifier = Modifier.size(18.dp),
                            strokeWidth = 2.dp
                        )
                        Spacer(Modifier.size(6.dp))
                    }
                    Text("Tes koneksi ke server")
                }
            }
            AnimatedVisibility(visible = heartbeatResult.isNotEmpty()) {
                Text(heartbeatResult, style = MaterialTheme.typography.bodyMedium)
            }
        }
    }

    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text(
                "Cek Nominal (30 hari)",
                style = MaterialTheme.typography.titleLarge,
                fontWeight = FontWeight.Bold
            )
            Text(
                "Periksa apakah pembayaran sejumlah ini pernah diterima server " +
                    "dalam 30 hari terakhir.",
                style = MaterialTheme.typography.bodyMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
            OutlinedTextField(
                value = checkAmount,
                onValueChange = { checkAmount = it.filter { c -> c.isDigit() } },
                label = { Text("Nominal (rupiah)") },
                supportingText = {
                    checkAmount.toLongOrNull()?.let { Text("= ${formatRupiah(it)}") }
                },
                keyboardOptions = KeyboardOptions(
                    keyboardType = KeyboardType.Number,
                    imeAction = ImeAction.Done
                ),
                singleLine = true,
                modifier = Modifier.fillMaxWidth()
            )
            Button(
                enabled = !checkBusy && checkAmount.isNotEmpty(),
                onClick = {
                    val amount = checkAmount.toLongOrNull() ?: return@Button
                    checkBusy = true
                    checkResult = ""
                    scope.launch {
                        checkResult = withContext(Dispatchers.IO) {
                            runCatching {
                                val r = ApiClient(context, prefs).check(amount)
                                if (r.optBoolean("found")) {
                                    val p = r.optJSONObject("payment")
                                    if (p != null) "ADA — terkait tagihan ${p.optString("id").take(8)}… (${statusLabel(p.optString("status"))})"
                                    else "ADA — pernah diterima, belum terkait tagihan"
                                } else "Tidak ditemukan dalam 30 hari terakhir"
                            }.getOrElse { friendlyError(it) }
                        }
                        checkBusy = false
                    }
                },
                modifier = Modifier.heightIn(min = 48.dp)
            ) {
                if (checkBusy) {
                    CircularProgressIndicator(
                        modifier = Modifier.size(18.dp),
                        strokeWidth = 2.dp
                    )
                    Spacer(Modifier.size(6.dp))
                    Text("Mengecek…")
                } else {
                    Text("Cek")
                }
            }
            AnimatedVisibility(visible = checkResult.isNotEmpty()) {
                Text(
                    checkResult,
                    style = MaterialTheme.typography.bodyLarge,
                    fontWeight = FontWeight.Bold
                )
            }
        }
    }

    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Text(
                "Pengaturan",
                style = MaterialTheme.typography.titleLarge,
                fontWeight = FontWeight.Bold
            )
            SwitchRow(
                label = "Bacakan pembayaran lunas",
                description = "HP mengucapkan nominal saat pembayaran cocok dengan tagihan.",
                checked = speakPaid,
                onToggle = { speakPaid = it; prefs.speakPaid = it }
            )
            SwitchRow(
                label = "Bacakan pembayaran belum cocok",
                description = "HP mengucapkan nominal yang belum cocok dengan tagihan mana pun.",
                checked = speakUnmatched,
                onToggle = { speakUnmatched = it; prefs.speakUnmatched = it }
            )
            Spacer(Modifier.height(6.dp))
            Text("Aplikasi merchant yang dipantau:", fontWeight = FontWeight.Bold)
            Text(
                "Hanya notifikasi dari aplikasi terpilih yang diteruskan ke server.",
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
            MerchantApps.ALL.forEach { (pkg, label) ->
                Row(
                    Modifier
                        .fillMaxWidth()
                        .heightIn(min = 48.dp)
                        .toggleable(
                            value = pkg in enabledApps,
                            role = Role.Checkbox
                        ) { checked ->
                            enabledApps = if (checked) enabledApps + pkg else enabledApps - pkg
                            prefs.enabledApps = enabledApps
                        }
                        .padding(vertical = 4.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Checkbox(checked = pkg in enabledApps, onCheckedChange = null)
                    Spacer(Modifier.size(8.dp))
                    Text(label, style = MaterialTheme.typography.bodyLarge)
                }
            }
            Spacer(Modifier.height(6.dp))
            Text("Alamat server otomatis", fontWeight = FontWeight.Bold)
            var discoveryField by rememberSaveable { mutableStateOf(prefs.discoveryUrl ?: "") }
            var discoveryStatus by remember { mutableStateOf("") }
            var discoveryBusy by remember { mutableStateOf(false) }
            OutlinedTextField(
                value = discoveryField, onValueChange = { discoveryField = it },
                label = { Text("URL penemuan server") },
                supportingText = {
                    Text(
                        "Aplikasi mengambil alamat server terbaru dari URL ini, " +
                            "jadi tidak perlu pairing ulang bila alamat server berganti. " +
                            "\"Simpan\" hanya menyimpan alamat ini; \"Ambil alamat " +
                            "terbaru\" menyimpan lalu langsung mengambilnya sekarang."
                    )
                },
                keyboardOptions = KeyboardOptions(
                    keyboardType = KeyboardType.Uri,
                    capitalization = KeyboardCapitalization.None,
                    autoCorrectEnabled = false,
                    imeAction = ImeAction.Done
                ),
                modifier = Modifier.fillMaxWidth(), singleLine = true
            )
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(
                    onClick = {
                        prefs.discoveryUrl = discoveryField.trim().ifBlank { null }
                        discoveryStatus = "Tersimpan."
                    },
                    modifier = Modifier.heightIn(min = 48.dp)
                ) { Text("Simpan") }
                OutlinedButton(
                    enabled = !discoveryBusy,
                    onClick = {
                        discoveryBusy = true
                        scope.launch {
                            discoveryStatus = withContext(Dispatchers.IO) {
                                prefs.discoveryUrl = discoveryField.trim().ifBlank { null }
                                val result = Discovery.refresh(prefs, force = true)
                                serverShown = prefs.api ?: "-"
                                when (result) {
                                    is Discovery.RefreshResult.Changed ->
                                        "Alamat diperbarui: ${prefs.api}"
                                    is Discovery.RefreshResult.Unchanged ->
                                        "Alamat sudah terbaru: ${prefs.api ?: "-"}"
                                    is Discovery.RefreshResult.Skipped ->
                                        "Isi URL penemuan dulu, lalu coba lagi."
                                    is Discovery.RefreshResult.Failed ->
                                        friendlyError(result.error)
                                }
                            }
                            discoveryBusy = false
                        }
                    },
                    modifier = Modifier.heightIn(min = 48.dp)
                ) {
                    if (discoveryBusy) {
                        CircularProgressIndicator(
                            modifier = Modifier.size(18.dp),
                            strokeWidth = 2.dp
                        )
                        Spacer(Modifier.size(6.dp))
                    }
                    Text("Ambil alamat terbaru")
                }
            }
            AnimatedVisibility(visible = discoveryStatus.isNotEmpty()) {
                Text(discoveryStatus, style = MaterialTheme.typography.bodyMedium)
            }
            Spacer(Modifier.height(6.dp))
            OutlinedButton(
                onClick = { showUnpairDialog = true },
                modifier = Modifier.heightIn(min = 48.dp)
            ) {
                Text(
                    "Putuskan perangkat ini",
                    color = MaterialTheme.colorScheme.error
                )
            }
        }
    }

    if (showUnpairDialog) {
        AlertDialog(
            onDismissRequest = { showUnpairDialog = false },
            title = { Text("Putuskan \"${prefs.deviceName ?: "perangkat ini"}\"?") },
            text = {
                Text(
                    "HP ini berhenti meneruskan notifikasi pembayaran ke server " +
                        "dan data pairing di HP dihapus. Pembayaran yang masuk " +
                        "setelah ini tidak akan terdeteksi sampai HP dihubungkan " +
                        "lagi dengan kode pairing baru dari dashboard."
                )
            },
            confirmButton = {
                TextButton(onClick = {
                    showUnpairDialog = false
                    prefs.wipe()
                    WorkScheduler.cancelSend(context)
                    onUnpair()
                }) {
                    Text("Putuskan", color = MaterialTheme.colorScheme.error)
                }
            },
            dismissButton = {
                TextButton(onClick = { showUnpairDialog = false }) { Text("Batal") }
            }
        )
    }
}

@Composable
private fun StatusRow(label: String, value: String) {
    Row(Modifier.fillMaxWidth()) {
        Text(
            label,
            modifier = Modifier.weight(1f),
            style = MaterialTheme.typography.bodyMedium,
            color = MaterialTheme.colorScheme.onSurfaceVariant
        )
        Text(
            value,
            modifier = Modifier.weight(1.2f),
            style = MaterialTheme.typography.bodyMedium,
            fontWeight = FontWeight.Bold,
            maxLines = 2,
            overflow = TextOverflow.Ellipsis
        )
    }
}

@Composable
private fun SwitchRow(
    label: String,
    description: String,
    checked: Boolean,
    onToggle: (Boolean) -> Unit,
) {
    Row(
        Modifier
            .fillMaxWidth()
            .heightIn(min = 48.dp)
            .toggleable(value = checked, role = Role.Switch, onValueChange = onToggle)
            .padding(vertical = 4.dp),
        verticalAlignment = Alignment.CenterVertically
    ) {
        Column(Modifier.weight(1f)) {
            Text(label, style = MaterialTheme.typography.bodyLarge)
            Text(
                description,
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
        }
        Switch(checked = checked, onCheckedChange = null)
    }
}

@Composable
private fun HealthSection() {
    val context = LocalContext.current
    val dark = isSystemInDarkTheme()
    var refresh by remember { mutableStateOf(0) }
    val access = remember(refresh) { HealthChecks.notificationAccessEnabled(context) }
    val battery = remember(refresh) { HealthChecks.batteryUnrestricted(context) }
    val notif = remember(refresh) { HealthChecks.notificationsEnabled(context) }
    val hasVendorAutostart = remember { HealthChecks.vendorAutostartCandidates().isNotEmpty() }
    var autostartNote by remember { mutableStateOf("") }

    // Periksa ulang otomatis saat pengguna kembali dari layar pengaturan.
    val activity = context as? ComponentActivity
    DisposableEffect(activity) {
        val observer = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_RESUME) refresh++
        }
        activity?.lifecycle?.addObserver(observer)
        onDispose { activity?.lifecycle?.removeObserver(observer) }
    }

    val allOk = access && battery && notif

    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text(
                "Izin & Kesehatan HP",
                style = MaterialTheme.typography.titleLarge,
                fontWeight = FontWeight.Bold
            )
            val doneSteps = listOf(access, battery, notif).count { it }
            if (allOk) {
                Text(
                    "Semua izin beres (3 dari 3 langkah selesai). HP siap bekerja 24 jam.",
                    color = okColor(dark),
                    fontWeight = FontWeight.Bold,
                    style = MaterialTheme.typography.bodyLarge
                )
            } else {
                Text(
                    "$doneSteps dari 3 langkah selesai. Selesaikan izin di bawah " +
                        "agar pembayaran selalu terbaca dan aplikasi tidak " +
                        "dimatikan Android.",
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }

            PermissionRow(
                step = "1",
                title = "Akses notifikasi",
                why = "Wajib. Tanpa ini aplikasi tidak bisa membaca " +
                    "notifikasi pembayaran dari aplikasi merchant.",
                active = access,
                actionLabel = "Aktifkan akses notifikasi",
                onAction = { HealthChecks.openNotificationAccessSettings(context) }
            )
            PermissionRow(
                step = "2",
                title = "Jalan di latar tanpa dibatasi baterai",
                why = "Agar Android tidak mematikan aplikasi di latar " +
                    "saat HP dibiarkan menyala di toko.",
                active = battery,
                actionLabel = "Izinkan jalan di latar",
                onAction = { HealthChecks.requestBatteryUnrestricted(context) }
            )
            PermissionRow(
                step = "3",
                title = "Izin notifikasi aplikasi",
                why = "Agar aplikasi bisa menampilkan statusnya sendiri " +
                    "di panel notifikasi HP.",
                active = notif,
                actionLabel = "Buka pengaturan notifikasi",
                onAction = {
                    runCatching {
                        context.startActivity(
                            Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                                .putExtra(Settings.EXTRA_APP_PACKAGE, context.packageName)
                                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                        )
                    }
                }
            )
            if (hasVendorAutostart) {
                PermissionRow(
                    step = "4",
                    title = "Autostart ${Build.MANUFACTURER.replaceFirstChar { it.uppercase() }}",
                    why = "Agar aplikasi jalan lagi otomatis setelah HP " +
                        "restart. Aktifkan Listener QRIS di daftar ini.",
                    active = null,
                    actionLabel = "Buka pengaturan autostart",
                    onAction = {
                        val opened = HealthChecks.openVendorAutostartSettings(context)
                        autostartNote = if (opened) "" else
                            "Halaman autostart vendor tidak ditemukan di HP ini; " +
                            "yang dibuka adalah halaman detail aplikasi. Cari menu " +
                            "\"Autostart\" / \"Mulai otomatis\" di Pengaturan HP, " +
                            "lalu aktifkan Listener QRIS."
                    }
                )
                if (autostartNote.isNotEmpty()) {
                    Text(
                        autostartNote,
                        style = MaterialTheme.typography.bodyMedium,
                        color = MaterialTheme.colorScheme.error
                    )
                }
            }
            OutlinedButton(
                onClick = { refresh++ },
                modifier = Modifier.heightIn(min = 48.dp)
            ) { Text("Periksa ulang") }
        }
    }
}

@Composable
private fun PermissionRow(
    step: String,
    title: String,
    why: String,
    active: Boolean?,
    actionLabel: String,
    onAction: () -> Unit,
) {
    val dark = isSystemInDarkTheme()
    val chipColor = when (active) {
        true -> okColor(dark)
        false -> MaterialTheme.colorScheme.error
        null -> MaterialTheme.colorScheme.onSurfaceVariant
    }
    val chipText = when (active) {
        true -> "Aktif"
        false -> "Belum"
        null -> "Periksa manual"
    }
    Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Surface(
                shape = CircleShape,
                color = MaterialTheme.colorScheme.primary.copy(alpha = 0.12f),
                modifier = Modifier.size(28.dp)
            ) {
                Box(contentAlignment = Alignment.Center) {
                    Text(
                        step,
                        style = MaterialTheme.typography.labelLarge,
                        fontWeight = FontWeight.Bold,
                        color = MaterialTheme.colorScheme.primary
                    )
                }
            }
            Spacer(Modifier.size(8.dp))
            Text(
                title,
                style = MaterialTheme.typography.bodyLarge,
                fontWeight = FontWeight.Bold,
                modifier = Modifier.weight(1f)
            )
            Surface(
                shape = RoundedCornerShape(50),
                color = chipColor.copy(alpha = 0.12f)
            ) {
                Row(
                    Modifier.padding(horizontal = 10.dp, vertical = 4.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Box(
                        Modifier
                            .size(8.dp)
                            .background(chipColor, CircleShape)
                    )
                    Spacer(Modifier.size(6.dp))
                    Text(
                        chipText,
                        style = MaterialTheme.typography.labelLarge,
                        fontWeight = FontWeight.Bold,
                        color = chipColor
                    )
                }
            }
        }
        Text(
            why,
            style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
            modifier = Modifier.padding(start = 36.dp)
        )
        if (active != true) {
            Button(
                onClick = onAction,
                modifier = Modifier
                    .fillMaxWidth()
                    .heightIn(min = 48.dp)
                    .padding(start = 36.dp)
            ) { Text(actionLabel) }
        }
    }
}

private fun formatTime(ms: Long): String {
    if (ms <= 0) return "-"
    val fmt = java.text.SimpleDateFormat("d MMM yyyy HH:mm", Locale("id", "ID"))
    return fmt.format(java.util.Date(ms))
}

private fun relativeTime(ms: Long): String {
    if (ms <= 0) return "-"
    val diffMin = (System.currentTimeMillis() - ms) / 60_000
    return when {
        diffMin < 1 -> "baru saja"
        diffMin < 60 -> "$diffMin menit lalu"
        diffMin < 24 * 60 -> "${diffMin / 60} jam lalu"
        else -> "${diffMin / (24 * 60)} hari lalu"
    }
}

private fun formatRupiah(amount: Long): String =
    "Rp" + NumberFormat.getInstance(Locale("id", "ID")).format(amount)

private fun statusLabel(status: String): String = when (status) {
    "paid" -> "Lunas"
    "pending" -> "Menunggu pembayaran"
    "expired" -> "Kedaluwarsa"
    "cancelled", "canceled" -> "Dibatalkan"
    else -> status
}

/** Ubah kesalahan teknis menjadi kalimat yang bisa ditindaklanjuti pengguna. */
private fun friendlyError(e: Throwable): String = when (e) {
    is ApiException -> {
        val msg = e.message
        when {
            e.code == "pair_code_invalid" ->
                "Kode pairing salah, sudah dipakai, atau kedaluwarsa. " +
                    "Buat kode baru di dashboard lalu coba lagi."
            e.code == "signature_invalid" ->
                "Tanda tangan keamanan ditolak server. Periksa jam HP " +
                    "(aktifkan waktu otomatis), atau hubungkan ulang perangkat."
            e.status == 401 || e.status == 403 ->
                "Server menolak akses perangkat ini. Mungkin perangkat " +
                    "dicabut dari dashboard — hubungkan ulang bila perlu."
            e.status >= 500 ->
                "Server sedang bermasalah. Coba lagi beberapa saat."
            !msg.isNullOrBlank() && !msg.startsWith("HTTP") -> msg
            else -> "Permintaan gagal (HTTP ${e.status}). Coba lagi."
        }
    }
    is java.net.UnknownHostException ->
        "Alamat server tidak ditemukan. Periksa alamat server dan koneksi internet."
    is java.net.ConnectException ->
        "Tidak bisa menjangkau server. Periksa koneksi internet HP."
    is java.net.SocketTimeoutException ->
        "Server terlalu lama merespons. Periksa koneksi internet HP, lalu coba lagi."
    is javax.net.ssl.SSLException ->
        "Koneksi aman (HTTPS) gagal. Periksa alamat server."
    else -> e.message?.takeIf { it.isNotBlank() }
        ?: "Terjadi kesalahan. Coba lagi."
}
