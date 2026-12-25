package com.yaogu.radar

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Intent
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.io.File

/**
 * 前台服务：在后台常驻运行 Python 主循环（30s 轮询 + 本机看板 http://127.0.0.1:8311）。
 * 配置文件由 Python 侧从随包模板首次复制到 filesDir，并热加载设置页保存的改动；
 * 启动时只注入 KEY、配置路径和数据目录等环境变量。
 */
class DashboardService : Service() {
    private var running = false

    override fun onCreate() {
        super.onCreate()
        createChannels()
        val n = NotificationCompat.Builder(this, "yaogu_service")
            .setSmallIcon(android.R.drawable.stat_notify_sync)
            .setContentTitle("妖股低吸雷达")
            .setContentText("30s 轮询中 · 看板 http://127.0.0.1:8311")
            .setOngoing(true)
            .build()
        startForeground(1, n)
        Notifier.init(this)
        Thread { runPython() }.start()
    }

    private fun createChannels() {
        if (Build.VERSION.SDK_INT >= 26) {
            val nm = getSystemService(NotificationManager::class.java)
            nm.createNotificationChannel(
                NotificationChannel("yaogu_service", "运行状态", NotificationManager.IMPORTANCE_LOW))
            nm.createNotificationChannel(
                NotificationChannel("yaogu_alerts", "盘中提醒", NotificationManager.IMPORTANCE_HIGH))
            nm.createNotificationChannel(
                NotificationChannel("yaogu_alerts_silent", "盘中提醒(静音)", NotificationManager.IMPORTANCE_LOW))
        }
    }

    private fun runPython() {
        if (running) return
        running = true
        try {
            if (!Python.isStarted()) Python.start(AndroidPlatform(this))
            val py = Python.getInstance()
            val env = py.getModule("os").get("environ")
                ?: throw IllegalStateException("os.environ unavailable")
            val prefs = getSharedPreferences("yaogu", MODE_PRIVATE)
            val key = prefs.getString("api_key", "") ?: ""
            val keyFile = File(filesDir, "key")
            keyFile.writeText(key)
            val cfg = File(filesDir, "config_mobile.json")
            env.callAttr("__setitem__", "HITHINK_FINANCE_API_KEY", key)
            env.callAttr("__setitem__", "YAOGU_KEY_FILE", keyFile.absolutePath)
            env.callAttr("__setitem__", "YAOGU_CONFIG_FILE", cfg.absolutePath)
            env.callAttr("__setitem__", "YAOGU_DATA_DIR", File(filesDir, "data_mobile").absolutePath)
            env.callAttr("__setitem__", "YAOGU_SOUND",
                if (prefs.getBoolean("sound_on", true)) "1" else "0")
            py.getModule("android_main").callAttr("main")
        } catch (t: Throwable) {
            Notifier.post("启动失败", t.message ?: t.toString())
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int = START_STICKY

    override fun onBind(intent: Intent?): IBinder? = null
}
