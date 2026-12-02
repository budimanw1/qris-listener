package id.qrislistener.app.tts

import android.content.Context
import android.speech.tts.TextToSpeech
import java.util.Locale

/** Pengumuman suara "Lunas, … rupiah" (locale id-ID). */
object TtsAnnouncer {
    private var tts: TextToSpeech? = null
    private var ready = false
    private val pending = ArrayDeque<String>()

    fun speakPaid(context: Context, amount: Long) {
        if (amount !in 1 until 1_000_000_000_000L) return
        speak(context, "Lunas, ${AngkaKeKata.convert(amount)} rupiah")
    }

    fun speak(context: Context, text: String) {
        synchronized(this) {
            if (tts == null) {
                tts = TextToSpeech(context.applicationContext) { status ->
                    synchronized(this) {
                        if (status == TextToSpeech.SUCCESS) {
                            val result = tts?.setLanguage(Locale("id", "ID"))
                            if (result == TextToSpeech.LANG_MISSING_DATA ||
                                result == TextToSpeech.LANG_NOT_SUPPORTED
                            ) {
                                tts?.shutdown()
                                tts = null
                                pending.clear()
                            } else {
                                ready = true
                                while (pending.isNotEmpty()) utter(pending.removeFirst())
                            }
                        }
                    }
                }
            }
            if (ready) utter(text) else pending.addLast(text)
        }
    }

    private fun utter(text: String) {
        tts?.speak(text, TextToSpeech.QUEUE_ADD, null, "lunas-${System.nanoTime()}")
    }
}

/** Angka → kata Bahasa Indonesia (0 s.d. < 1 triliun). */
object AngkaKeKata {
    private val satuan = arrayOf(
        "", "satu", "dua", "tiga", "empat", "lima", "enam", "tujuh", "delapan", "sembilan"
    )

    fun convert(n: Long): String {
        if (n == 0L) return "nol"
        val parts = mutableListOf<String>()
        var sisa = n
        val skala = listOf(1_000_000_000L to "miliar", 1_000_000L to "juta", 1_000L to "ribu")
        for ((nilai, nama) in skala) {
            val grup = (sisa / nilai).toInt()
            if (grup > 0) {
                parts += if (nilai == 1000L && grup == 1) "seribu"
                else "${ratusan(grup)} $nama"
                sisa %= nilai
            }
        }
        if (sisa > 0) parts += ratusan(sisa.toInt())
        return parts.joinToString(" ")
    }

    private fun ratusan(n: Int): String {
        val parts = mutableListOf<String>()
        val ratus = n / 100
        val sisa = n % 100
        if (ratus > 0) parts += if (ratus == 1) "seratus" else "${satuan[ratus]} ratus"
        if (sisa > 0) {
            parts += when {
                sisa < 10 -> satuan[sisa]
                sisa == 10 -> "sepuluh"
                sisa == 11 -> "sebelas"
                sisa < 20 -> "${satuan[sisa - 10]} belas"
                else -> {
                    val puluh = sisa / 10
                    val satu = sisa % 10
                    "${satuan[puluh]} puluh" + if (satu > 0) " ${satuan[satu]}" else ""
                }
            }
        }
        return parts.joinToString(" ")
    }
}
