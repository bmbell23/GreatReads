package com.ereader.simple;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.BroadcastReceiver;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageInstaller;
import android.os.Build;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.security.MessageDigest;
import java.text.SimpleDateFormat;
import java.util.Locale;

/**
 * #482: GreatReads updates itself. Shortly after the app leaves the screen, and hourly,
 * ask the server which APK it has staged. If it is newer than this one, download it, check
 * the sha256 and install it. Installing ends the process, so it only happens when nobody is
 * looking and nothing is running (MainActivity.canRestartForUpdate). Settings > App Update
 * (#277) stays as the by-hand way.
 */
public class AutoUpdater extends JobService {

    private static final String LATEST = "http://100.69.184.113:8090/greatreads/api/app/latest";
    private static final int JOB_SOON = 4821, JOB_HOURLY = 4822, NOTIF_ID = 1482;
    private static final long HOUR_MS = 60 * 60 * 1000L;
    private static final long RETRY_FAILED_MS = 12 * HOUR_MS;   // a build that wouldn't install
    private static final Object LOCK = new Object();

    private static volatile boolean checking = false;

    private volatile Thread worker;

    static void scheduleSoon(Context ctx) {
        if (checking) return;   // re-scheduling a running job stops it, download and all
        schedule(ctx, job(ctx, JOB_SOON).setMinimumLatency(5000).setOverrideDeadline(60000));
    }

    static void schedulePeriodic(Context ctx) {
        JobScheduler js = (JobScheduler) ctx.getSystemService(JOB_SCHEDULER_SERVICE);
        if (js != null && js.getPendingJob(JOB_HOURLY) != null) return;   // re-scheduling restarts its hour
        schedule(ctx, job(ctx, JOB_HOURLY).setPeriodic(HOUR_MS).setPersisted(true));
    }

    private static JobInfo.Builder job(Context ctx, int id) {
        return new JobInfo.Builder(id, new ComponentName(ctx, AutoUpdater.class))
            .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY);
    }

    private static void schedule(Context ctx, JobInfo.Builder b) {
        try {
            JobScheduler js = (JobScheduler) ctx.getSystemService(JOB_SCHEDULER_SERVICE);
            if (js != null) js.schedule(b.build());
        } catch (Exception e) {
            android.util.Log.w("Ereader", "update check not scheduled", e);
        }
    }

    @Override
    public boolean onStartJob(JobParameters params) {
        worker = new Thread(() -> {
            try {
                synchronized (LOCK) {
                    checking = true;
                    try { check(getApplicationContext()); } finally { checking = false; }
                }
            } catch (Exception e) {
                android.util.Log.i("Ereader", "auto update: " + e);   // offline is normal; the next job asks again
            } finally {
                jobFinished(params, false);
            }
        }, "auto-update");
        worker.start();
        return true;
    }

    @Override
    public boolean onStopJob(JobParameters params) {
        Thread t = worker;
        if (t != null) t.interrupt();
        return false;
    }

    private static SharedPreferences prefs(Context ctx) {
        return ctx.getSharedPreferences("auto_update", MODE_PRIVATE);
    }

    private static void check(Context ctx) throws Exception {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) return;          // no silent installs before 12
        if (!MainActivity.canRestartForUpdate()) return;
        if (!ctx.getPackageManager().canRequestPackageInstalls()) return;   // asked for by Settings > App Update

        ByteArrayOutputStream body = new ByteArrayOutputStream();
        fetch(LATEST, body, null);
        JSONObject latest = new JSONObject(body.toString("UTF-8"));
        String sha = latest.optString("sha256");
        if (sha.isEmpty() || !isNewer(latest.optString("built_at"), installedStamp(ctx))) return;

        SharedPreferences p = prefs(ctx);
        if (sha.equals(p.getString("tried", ""))
                && System.currentTimeMillis() - p.getLong("tried_at", 0) < RETRY_FAILED_MS) return;

        File dir = new File(ctx.getCacheDir(), "updates");
        dir.mkdirs();
        File apk = new File(dir, "auto.apk");
        MessageDigest md = MessageDigest.getInstance("SHA-256");
        try (OutputStream out = new FileOutputStream(apk)) {
            fetch(latest.getString("url"), out, md);
        }
        if (!sha.equalsIgnoreCase(hex(md.digest()))) {
            apk.delete();
            note(ctx, "sha_mismatch", null);
            return;
        }
        // The download took a while: he may be back, or have pressed play.
        if (Thread.interrupted() || !MainActivity.canRestartForUpdate()) return;

        p.edit().putString("tried", sha).putLong("tried_at", System.currentTimeMillis()).commit();
        install(ctx, apk, latest.optString("version"));
    }

    private static void install(Context ctx, File apk, String version) throws Exception {
        PackageInstaller pi = ctx.getPackageManager().getPackageInstaller();
        PackageInstaller.SessionParams sp =
            new PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL);
        sp.setAppPackageName(ctx.getPackageName());
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            sp.setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED);
        }
        try (PackageInstaller.Session s = pi.openSession(pi.createSession(sp))) {
            try (InputStream in = new FileInputStream(apk); OutputStream out = s.openWrite("base.apk", 0, apk.length())) {
                copy(in, out, null);
                s.fsync(out);
            } catch (Exception e) {
                s.abandon();
                throw e;
            }
            if (MainActivity.sOnScreen) {   // he came back while it was being written: next time
                s.abandon();
                prefs(ctx).edit().remove("tried").apply();
                return;
            }
            note(ctx, "auto_install", version);
            // Mutable: the installer fills in the result.
            int flags = PendingIntent.FLAG_UPDATE_CURRENT
                | (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S ? PendingIntent.FLAG_MUTABLE : 0);
            s.commit(PendingIntent.getBroadcast(ctx, 0, new Intent(ctx, Result.class), flags).getIntentSender());
        }
    }

    /** The installer's answer. If Android insists on a tap, offer it as a notification. */
    public static final class Result extends BroadcastReceiver {
        @Override
        public void onReceive(Context ctx, Intent i) {
            int status = i.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE);
            note(ctx, "auto_status_" + status, i.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE));
            NotificationManager nm = (NotificationManager) ctx.getSystemService(NOTIFICATION_SERVICE);
            if (nm == null) return;
            if (status != PackageInstaller.STATUS_PENDING_USER_ACTION) {
                nm.cancel(NOTIF_ID);
                return;
            }
            Intent confirm = i.getParcelableExtra(Intent.EXTRA_INTENT);
            if (confirm == null || Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return;
            nm.createNotificationChannel(new NotificationChannel(
                "greatreads_updates", "App updates", NotificationManager.IMPORTANCE_LOW));
            nm.notify(NOTIF_ID, new Notification.Builder(ctx, "greatreads_updates")
                .setSmallIcon(android.R.drawable.stat_sys_download_done)
                .setContentTitle("GreatReads update ready")
                .setContentText("Tap to install")
                .setAutoCancel(true)
                .setContentIntent(PendingIntent.getActivity(ctx, 0, confirm,
                    PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE))
                .build());
        }
    }

    private static void note(Context ctx, String result, String msg) {
        MainActivity.NativeDiag.note(ctx, "app_update",
            MainActivity.NativeDiag.d("result", result, "msg", String.valueOf(msg)));
    }

    /** Build stamps are ISO times with an offset (build-app.sh). Unreadable = not newer. */
    static boolean isNewer(String staged, String mine) {
        try {
            SimpleDateFormat f = new SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ssXXX", Locale.US);
            return f.parse(staged).after(f.parse(mine));
        } catch (Exception e) {
            return false;
        }
    }

    private static String installedStamp(Context ctx) throws IOException {
        try (InputStream in = ctx.getAssets().open("web/build-stamp.txt")) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            copy(in, out, null);
            return out.toString("UTF-8").trim();
        }
    }

    private static void fetch(String url, OutputStream out, MessageDigest md) throws IOException {
        HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection();
        c.setConnectTimeout(10000);
        c.setReadTimeout(30000);
        c.setUseCaches(false);
        try {
            if (c.getResponseCode() != 200) throw new IOException("HTTP " + c.getResponseCode());
            try (InputStream in = c.getInputStream()) { copy(in, out, md); }
        } finally {
            c.disconnect();
        }
    }

    private static void copy(InputStream in, OutputStream out, MessageDigest md) throws IOException {
        byte[] buf = new byte[65536];
        for (int n; (n = in.read(buf)) > 0; ) {
            out.write(buf, 0, n);
            if (md != null) md.update(buf, 0, n);
        }
    }

    private static String hex(byte[] d) {
        StringBuilder sb = new StringBuilder();
        for (byte b : d) sb.append(String.format("%02x", b));
        return sb.toString();
    }
}
