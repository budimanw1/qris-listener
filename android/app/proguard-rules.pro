# Aturan keep R8 untuk Listener QRIS (dibuat 2026-12-03 untuk build kandidat R8).
# Sebagian besar library (Room, WorkManager, ZXing, Compose) sudah membawa
# consumer rules sendiri; berkas ini hanya pengaman tambahan.

# Pertahankan nomor baris agar stack trace tetap terbaca.
-keepattributes SourceFile,LineNumberTable
-renamesourcefileattribute SourceFile

# Room: database, entity, dan DAO diakses lewat kode hasil generate.
-keep class * extends androidx.room.RoomDatabase { *; }
-keep @androidx.room.Entity class * { *; }
-keep @androidx.room.Dao interface * { *; }
-keep class **_Impl { *; }

# WorkManager: Worker dibuat lewat refleksi berdasarkan nama kelas.
-keep class * extends androidx.work.ListenableWorker {
    public <init>(android.content.Context, androidx.work.WorkerParameters);
}

# Kotlin metadata untuk refleksi ringan.
-keep class kotlin.Metadata { *; }
-keepattributes *Annotation*
