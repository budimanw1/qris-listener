package id.qrislistener.app

import android.app.Application
import id.qrislistener.app.work.WorkScheduler

class App : Application() {
    override fun onCreate() {
        super.onCreate()
        WorkScheduler.schedulePeriodic(this)
    }
}
