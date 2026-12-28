package com.yaogu.radar;

import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.media.AudioAttributes;
import android.net.Uri;
import android.os.Build;
import android.util.Log;

import androidx.core.app.NotificationCompat;
import androidx.core.app.NotificationManagerCompat;

/**
 * Android 原生提醒桥：风险 / 执行 / 观察三类通知渠道，支持分组和静音。
 * Python 侧调用 postPriority(title, text, priority, groupKey, silent)。
 */
public final class Notifier {
    private static final String TAG = "YaoguNotifier";
    private static Context ctx;
    private static boolean warnedOnce = false;

    private Notifier() {}

    public static void init(Context c) {
        ctx = c.getApplicationContext();
        ensureChannels(ctx);
    }

    public static void ensureChannels(Context c) {
        if (c == null || Build.VERSION.SDK_INT < 26) return;
        NotificationManager nm = c.getSystemService(NotificationManager.class);
        if (nm == null) return;
        create(nm, "yaogu_risk", "持仓风险", NotificationManager.IMPORTANCE_HIGH, true);
        create(nm, "yaogu_risk_silent", "持仓风险（静音）", NotificationManager.IMPORTANCE_LOW, false);
        create(nm, "yaogu_exec", "命中与确认", NotificationManager.IMPORTANCE_HIGH, true);
        create(nm, "yaogu_exec_silent", "命中与确认（静音）", NotificationManager.IMPORTANCE_LOW, false);
        for (String mode : new String[]{"soft", "standard", "alert"}) {
            int res = soundRes(mode);
            createSound(nm, "yaogu_risk_" + mode, "持仓风险 · " + soundLabel(mode), res, true);
            createSound(nm, "yaogu_exec_" + mode, "命中与确认 · " + soundLabel(mode), res, false);
        }
        create(nm, "yaogu_watch", "普通观察", NotificationManager.IMPORTANCE_LOW, false);
        create(nm, "yaogu_digest", "每日摘要", NotificationManager.IMPORTANCE_LOW, false);
        // 兼容旧版本已创建渠道名
        create(nm, "yaogu_alerts", "盘中提醒（旧）", NotificationManager.IMPORTANCE_HIGH, true);
        create(nm, "yaogu_alerts_silent", "盘中提醒（旧静音）", NotificationManager.IMPORTANCE_LOW, false);
    }

    private static void create(NotificationManager nm, String id, String name,
                               int importance, boolean sound) {
        NotificationChannel ch = new NotificationChannel(id, name, importance);
        if (!sound) {
            ch.setSound(null, null);
            ch.enableVibration(false);
        } else {
            ch.enableVibration(true);
            if (id.equals("yaogu_risk")) ch.setVibrationPattern(new long[]{0, 260, 120, 260});
        }
        nm.createNotificationChannel(ch);
    }

    private static void createSound(NotificationManager nm, String id, String name,
                                    int soundRes, boolean risk) {
        NotificationChannel ch = new NotificationChannel(id, name, NotificationManager.IMPORTANCE_HIGH);
        Uri uri = Uri.parse("android.resource://" + ctx.getPackageName() + "/" + soundRes);
        AudioAttributes attrs = new AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_NOTIFICATION_EVENT).build();
        ch.setSound(uri, attrs);
        ch.enableVibration(risk);
        if (risk) ch.setVibrationPattern(new long[]{0, 260, 120, 260});
        nm.createNotificationChannel(ch);
    }

    private static String normalizeMode(String mode) {
        if ("soft".equals(mode) || "alert".equals(mode)) return mode;
        return "standard";
    }

    private static int soundRes(String mode) {
        if ("soft".equals(mode)) return R.raw.notify_soft;
        if ("alert".equals(mode)) return R.raw.notify_alert;
        return R.raw.notify_standard;
    }

    private static String soundLabel(String mode) {
        if ("soft".equals(mode)) return "轻声";
        if ("alert".equals(mode)) return "警示";
        return "标准";
    }

    private static String channelFor(String priority, boolean silent, String soundMode) {
        if ("risk".equals(priority)) return silent ? "yaogu_risk_silent" : "yaogu_risk_" + normalizeMode(soundMode);
        if ("exec".equals(priority)) return silent ? "yaogu_exec_silent" : "yaogu_exec_" + normalizeMode(soundMode);
        if ("digest".equals(priority)) return "yaogu_digest";
        return "yaogu_watch";
    }

    public static void post(String title, String text) {
        post(title, text, false);
    }

    public static void post(String title, String text, boolean silent) {
        postPriority(title, text, "exec", "yaogu:exec", silent);
    }

    public static void postPriority(String title, String text, String priority,
                                    String groupKey, boolean silent) {
        postPriority(title, text, priority, groupKey, silent, "standard");
    }

    public static void postPriority(String title, String text, String priority,
                                    String groupKey, boolean silent, String soundMode) {
        Context c = ctx;
        if (c == null) {
            logOnce("Notifier 未初始化，丢弃通知: " + title);
            return;
        }
        try {
            ensureChannels(c);
            String channel = channelFor(priority, silent, soundMode);
            String group = (groupKey == null || groupKey.isEmpty()) ? "yaogu:" + priority : groupKey;
            int id = group.hashCode() & 0x7fffffff;

            Intent it = new Intent(c, MainActivity.class);
            it.setFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP);
            int flags = PendingIntent.FLAG_UPDATE_CURRENT;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) flags |= PendingIntent.FLAG_IMMUTABLE;
            PendingIntent pi = PendingIntent.getActivity(c, id, it, flags);

            int prio = ("risk".equals(priority) || "exec".equals(priority))
                    ? NotificationCompat.PRIORITY_HIGH : NotificationCompat.PRIORITY_LOW;
            NotificationCompat.Builder b = new NotificationCompat.Builder(c, channel)
                    .setSmallIcon("risk".equals(priority)
                            ? android.R.drawable.stat_sys_warning
                            : android.R.drawable.stat_notify_chat)
                    .setContentTitle(title)
                    .setContentText(text)
                    .setStyle(new NotificationCompat.BigTextStyle().bigText(text))
                    .setAutoCancel(true)
                    .setContentIntent(pi)
                    .setGroup(group)
                    .setPriority(prio)
                    .setWhen(System.currentTimeMillis())
                    .setShowWhen(true);
            if (Build.VERSION.SDK_INT < 26 && !silent
                    && ("risk".equals(priority) || "exec".equals(priority))) {
                b.setSound(Uri.parse("android.resource://" + c.getPackageName() + "/" + soundRes(normalizeMode(soundMode))));
                if ("risk".equals(priority)) b.setVibrate(new long[]{0, 260, 120, 260});
            }
            NotificationManagerCompat.from(c).notify(id, b.build());
        } catch (Throwable t) {
            logOnce("通知发送失败（检查通知权限）: " + t);
        }
    }

    private static void logOnce(String msg) {
        if (warnedOnce) return;
        warnedOnce = true;
        try { Log.w(TAG, msg); } catch (Throwable ignored) {}
    }
}
