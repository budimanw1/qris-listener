package id.qrislistener.app.db

import android.content.Context
import androidx.room.Dao
import androidx.room.Database
import androidx.room.Entity
import androidx.room.Insert
import androidx.room.OnConflictStrategy
import androidx.room.PrimaryKey
import androidx.room.Query
import androidx.room.Room
import androidx.room.RoomDatabase
import androidx.room.Transaction

@Entity(tableName = "queue")
data class QueuedEvent(
    @PrimaryKey val id: String,
    val pkg: String,
    val title: String,
    val text: String,
    val bigText: String,
    val subText: String,
    val lines: String,
    val groupSummary: Boolean,
    val postedAt: Long,
    val queuedAt: Long,
)

@Entity(tableName = "sent")
data class SentEvent(
    @PrimaryKey val id: String,
    val sentAt: Long,
)

@Dao
interface QueueDao {
    @Insert(onConflict = OnConflictStrategy.IGNORE)
    suspend fun insert(event: QueuedEvent)

    @Query("SELECT * FROM queue ORDER BY queuedAt ASC")
    suspend fun pending(): List<QueuedEvent>

    @Query("SELECT COUNT(*) FROM queue")
    suspend fun pendingCount(): Int

    @Query("DELETE FROM queue WHERE postedAt < :cutoff")
    suspend fun pruneQueue(cutoff: Long): Int

    @Query("DELETE FROM sent WHERE sentAt < :cutoff")
    suspend fun pruneSent(cutoff: Long)

    @Insert(onConflict = OnConflictStrategy.IGNORE)
    suspend fun insertSent(sent: List<SentEvent>)

    @Query("DELETE FROM queue WHERE id IN (:ids)")
    suspend fun deleteQueued(ids: List<String>)

    @Transaction
    suspend fun markSent(ids: List<String>, sentAt: Long) {
        insertSent(ids.map { SentEvent(it, sentAt) })
        deleteQueued(ids)
    }
}

@Database(entities = [QueuedEvent::class, SentEvent::class], version = 1, exportSchema = false)
abstract class QueueDb : RoomDatabase() {
    abstract fun dao(): QueueDao

    companion object {
        @Volatile private var instance: QueueDb? = null

        fun get(context: Context): QueueDb = instance ?: synchronized(this) {
            instance ?: Room.databaseBuilder(
                context.applicationContext, QueueDb::class.java, "queue.db"
            ).build().also { instance = it }
        }
    }
}
