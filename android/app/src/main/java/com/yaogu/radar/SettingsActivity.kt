package com.yaogu.radar

import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.os.Bundle
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import org.json.JSONObject
import java.io.File

/**
 * 设置页：API Key / 轮询间隔 / 低开主栏与深水区间 / 阈值 / 过滤开关。
 * 保存后直接写入 filesDir/config_mobile.json（Python 侧热加载），无需重启服务。
 */
class SettingsActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.settings_activity)

        // 版本号：每次构建自动递增（versionName = 2.0.<CI运行号>，versionCode = 构建时间戳分钟）
        val pi = runCatching { packageManager.getPackageInfo(packageName, 0) }.getOrNull()
        val vName = pi?.versionName ?: "-"
        val vCode = if (android.os.Build.VERSION.SDK_INT >= 28) (pi?.longVersionCode ?: 0L) else (pi?.versionCode?.toLong() ?: 0L)
        findViewById<TextView>(R.id.tv_version).text = "版本 $vName · 构建号 $vCode"

        val prefs = getSharedPreferences("yaogu", MODE_PRIVATE)
        val cfgFile = File(filesDir, "config_mobile.json")
        val cfg: JSONObject = runCatching {
            if (cfgFile.exists()) JSONObject(cfgFile.readText()) else JSONObject()
        }.getOrDefault(JSONObject())
        val strat = cfg.optJSONObject("strategy") ?: JSONObject()

        val etKey = findViewById<EditText>(R.id.et_key)
        val etInterval = findViewById<EditText>(R.id.et_interval)
        val etMainLo = findViewById<EditText>(R.id.et_main_lo)
        val etMainHi = findViewById<EditText>(R.id.et_main_hi)
        val etDeepLo = findViewById<EditText>(R.id.et_deep_lo)
        val etDeepHi = findViewById<EditText>(R.id.et_deep_hi)
        val etMinGain = findViewById<EditText>(R.id.et_min_gain)
        val etMinAmount = findViewById<EditText>(R.id.et_min_amount)
        val etNdays = findViewById<EditText>(R.id.et_ndays)
        val etWatchSrc = findViewById<EditText>(R.id.et_watch_src)
        val cbSt = findViewById<CheckBox>(R.id.cb_st)
        val cbBj = findViewById<CheckBox>(R.id.cb_bj)
        val swSound = findViewById<android.widget.Switch>(R.id.sw_sound)
        val spNotifyMode = findViewById<Spinner>(R.id.sp_notify_mode)
        val spSoundMode = findViewById<Spinner>(R.id.sp_sound_mode)
        val rbLight = findViewById<android.widget.RadioButton>(R.id.rb_theme_light)
        val rbDark = findViewById<android.widget.RadioButton>(R.id.rb_theme_dark)

        val mainR = strat.optJSONArray("main_open_pct_range")
            ?: strat.optJSONArray("t_open_pct_range")
        val deepR = strat.optJSONArray("deep_open_pct_range")
        etKey.setText(prefs.getString("api_key", "") ?: "")
        etInterval.setText(cfg.optInt("interval_seconds", 30).toString())
        etMainLo.setText((mainR?.optDouble(0, -7.0) ?: -7.0).toString())
        etMainHi.setText((mainR?.optDouble(1, -3.0) ?: -3.0).toString())
        etDeepLo.setText((deepR?.optDouble(0, -10.0) ?: -10.0).toString())
        etDeepHi.setText((deepR?.optDouble(1, -7.0) ?: -7.0).toString())
        etMinGain.setText(strat.optDouble("t1_gain_min_pct", 8.0).toString())
        etMinAmount.setText(strat.optDouble("t1_amount_min_yi", 10.0).toString())
        etNdays.setText(strat.optInt("high_ndays", 30).toString())
        // 自选股同步源：手机拉取电脑端 /api/watchlist 的地址（留空＝只用手机本地）
        etWatchSrc.setText(cfg.optString("watch_source", ""))
        // 老配置可能缺这三个键（早期版本没写），缺失时按电脑端口径补默认值，避免静默退回旧策略
        val swVol = findViewById<CheckBox>(R.id.sw_vol)
        val swNewHigh = findViewById<CheckBox>(R.id.sw_newhigh)
        val cbMainOnly = findViewById<CheckBox>(R.id.cb_main_only)
        swVol.isChecked = strat.optBoolean("t1_volume_lt_t2", false)
        swNewHigh.isChecked = strat.optBoolean("require_new_high", false)
        cbMainOnly.isChecked = strat.optBoolean("only_main_board", true)
        cbSt.isChecked = cfg.optBoolean("exclude_st", true)
        cbBj.isChecked = cfg.optBoolean("exclude_bj", true)
        val notifyCfg = cfg.optJSONObject("notify") ?: JSONObject()
        swSound.isChecked = notifyCfg.optBoolean("sound", true)
        val soundModeCodes = arrayOf("soft", "standard", "alert")
        spSoundMode.setSelection(
            soundModeCodes.indexOf(notifyCfg.optString("sound_mode", "standard")).coerceAtLeast(0))
        val notifyModeCodes = arrayOf("all", "important", "risk", "mute")
        spNotifyMode.setSelection(
            notifyModeCodes.indexOf(notifyCfg.optString("mode", "all")).coerceAtLeast(0))
        val darkTheme = prefs.getString("theme", "light") == "dark"
        rbDark.isChecked = darkTheme
        rbLight.isChecked = !darkTheme

        findViewById<Button>(R.id.btn_clear_key).setOnClickListener { etKey.setText("") }
        findViewById<Button>(R.id.btn_stop_service).setOnClickListener {
            AlertDialog.Builder(this)
                .setTitle("停止后台监控")
                .setMessage("停止后将不再轮询行情与推送提醒，重新打开 App 可恢复。确定停止？")
                .setNegativeButton("取消", null)
                .setPositiveButton("停止") { _, _ ->
                    stopService(Intent(this, DashboardService::class.java))
                    Toast.makeText(this, "已停止后台监控（重开 App 恢复）", Toast.LENGTH_SHORT).show()
                    finish()
                }
                .show()
        }
        findViewById<Button>(R.id.btn_cancel).setOnClickListener { finish() }
        findViewById<Button>(R.id.btn_save).setOnClickListener {
            try {
                val key = etKey.text.toString().trim()
                val interval = etInterval.text.toString().toInt()
                val ml = etMainLo.text.toString().toDouble()
                val mh = etMainHi.text.toString().toDouble()
                val dl = etDeepLo.text.toString().toDouble()
                val dh = etDeepHi.text.toString().toDouble()
                val gain = etMinGain.text.toString().toDouble()
                val amount = etMinAmount.text.toString().toDouble()
                val ndays = etNdays.text.toString().toInt()
                require(interval >= 5) { "轮询间隔不能小于 5 秒" }
                require(ml < mh) { "主栏下限必须小于上限" }
                require(dl < dh) { "深水下限必须小于上限" }
                require(ndays in 5..120) { "新高天数需在 5~120 之间" }

                // 关键：在「读到的原配置」上改，而不是从空白 JSONObject 重建。
                // 之前是重建，于是所有没在这个函数里写出的新键（require_new_high / only_main_board …）
                // 都会被丢掉，手机端就悄悄退回旧口径，与电脑端跑出不一样的候选。
                val out = JSONObject(cfg.toString())
                out.put("interval_seconds", interval)
                out.put("data_dir", "data_mobile")
                out.put("timezone", "Asia/Shanghai")
                out.put("web", JSONObject().put("enabled", true).put("host", "127.0.0.1")
                    .put("port", 8311).put("token", ""))
                val st = JSONObject(strat.toString())
                st.put("t1_gain_min_pct", gain)
                st.put("t1_volume_lt_t2", swVol.isChecked)
                st.put("require_new_high", swNewHigh.isChecked)
                st.put("only_main_board", cbMainOnly.isChecked)
                st.put("high_ndays", ndays)
                st.put("t1_amount_min_yi", amount)
                st.put("main_open_pct_range", org.json.JSONArray().put(ml).put(mh))
                st.put("deep_open_pct_range", org.json.JSONArray().put(dl).put(dh))
                st.put("t_open_pct_range", org.json.JSONArray().put(minOf(ml, dl)).put(maxOf(mh, dh)))
                out.put("strategy", st)
                out.put("intraday", JSONObject()
                    .put("confirm_above_open", true)
                    .put("broken_below_open_pct", -3.0)
                    .put("broken_below_prev_pct", -9.0))
                val watchSrc = etWatchSrc.text.toString().trim().trimEnd('/')
                if (watchSrc.isNotEmpty() && !watchSrc.startsWith("http://") && !watchSrc.startsWith("https://")) {
                    throw IllegalArgumentException("同步地址要以 http:// 开头，例如 http://192.168.1.10:8311")
                }
                out.put("watch_source", watchSrc)
                val notifyOut = JSONObject(notifyCfg.toString())
                notifyOut.put("enabled", true)
                notifyOut.put("sound", swSound.isChecked)
                notifyOut.put("sound_mode", soundModeCodes[spSoundMode.selectedItemPosition])
                notifyOut.put("mode", notifyModeCodes[spNotifyMode.selectedItemPosition])
                out.put("notify", notifyOut)
                out.put("exclude_st", cbSt.isChecked)
                out.put("exclude_bj", cbBj.isChecked)
                cfgFile.writeText(out.toString(2))

                val prefsEdit = prefs.edit()
                val keyCleared = key.isBlank() && (prefs.getString("api_key", "") ?: "").isNotBlank()
                // 无条件写入：清空输入框时也要把 prefs 与 key 文件清掉，否则旧 Key 会继续生效
                prefsEdit.putString("api_key", key)
                runCatching { File(filesDir, "key").writeText(key) }
                prefsEdit.putBoolean("sound_on", swSound.isChecked)
                prefsEdit.putString("theme", if (rbDark.isChecked) "dark" else "light")
                prefsEdit.putBoolean("reload_web", true).apply()
                val tip = if (keyCleared) "已保存，API Key 已清空（需重新填写才能取数）" else "已保存，下一轮轮询热生效"
                Toast.makeText(this, tip, Toast.LENGTH_SHORT).show()
                finish()
            } catch (e: Exception) {
                Toast.makeText(this, "参数有误：" + (e.message ?: "请检查输入"), Toast.LENGTH_LONG).show()
            }
        }
    }
}
