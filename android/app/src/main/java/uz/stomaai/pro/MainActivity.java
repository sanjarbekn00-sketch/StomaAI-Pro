package uz.stomaai.pro;

import android.app.Activity;
import android.app.DownloadManager;
import android.content.ActivityNotFoundException;
import android.content.ContentValues;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Bitmap;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.provider.MediaStore;
import android.util.Base64;
import android.view.View;
import android.view.Window;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.MimeTypeMap;
import android.webkit.URLUtil;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.ProgressBar;
import android.widget.Toast;

import java.io.File;
import java.io.FileOutputStream;
import java.io.OutputStream;
import java.net.URLDecoder;

/**
 * StomaAI PRO для Android.
 *
 * Программа открывает рабочее приложение клиники (Streamlit Cloud) на весь
 * экран, без адресной строки. Все данные и логика остаются на сервере, поэтому
 * обновления приложения приходят сами: переустанавливать APK не нужно.
 */
public class MainActivity extends Activity {

    private static final int REQ_FILE = 1;
    private static final String PREFS = "settings";
    private static final String OFFLINE_PAGE = "file:///android_asset/offline.html";

    // Домены, которые открываются внутри программы. Остальные ссылки
    // (Telegram, Payme, Click, телефон) открываются в других приложениях.
    private static final String[] INTERNAL_SUFFIXES = {".streamlit.app", ".streamlit.io"};

    private WebView web;
    private ProgressBar progress;
    private ValueCallback<Uri[]> fileCallback;

    // ---------- Адрес приложения ----------

    private String defaultUrl() {
        return getString(R.string.app_url);
    }

    private String appUrl() {
        String saved = getSharedPreferences(PREFS, MODE_PRIVATE).getString("appUrl", "");
        String url = normalizeUrl(saved);
        return url.isEmpty() ? normalizeUrl(defaultUrl()) : url;
    }

    static String normalizeUrl(String raw) {
        String s = raw == null ? "" : raw.trim();
        if (s.isEmpty()) return "";
        if (!s.matches("(?i)^https?://.*")) s = "https://" + s;
        try {
            Uri u = Uri.parse(s);
            if (u.getHost() == null || u.getHost().isEmpty() || u.getHost().indexOf('.') < 0) return "";
            String scheme = u.getScheme().toLowerCase();
            if (!scheme.equals("https") && !scheme.equals("http")) return "";
            String path = u.getPath() == null ? "" : u.getPath().replaceAll("/+$", "");
            String port = u.getPort() > 0 ? ":" + u.getPort() : "";
            return scheme + "://" + u.getHost().toLowerCase() + port + path;
        } catch (Exception e) {
            return "";
        }
    }

    private boolean isInternal(Uri u) {
        String scheme = u.getScheme() == null ? "" : u.getScheme().toLowerCase();
        if (scheme.equals("file")) return u.toString().startsWith("file:///android_asset/");
        if (!scheme.equals("https") && !scheme.equals("http")) return false;
        String host = u.getHost() == null ? "" : u.getHost().toLowerCase();
        String home = Uri.parse(appUrl()).getHost();
        if (home != null && host.equals(home.toLowerCase())) return true;
        for (String s : INTERNAL_SUFFIXES) {
            if (host.endsWith(s)) return true;
        }
        return false;
    }

    private void openExternal(Uri u) {
        try {
            Intent i;
            if ("intent".equalsIgnoreCase(u.getScheme())) {
                i = Intent.parseUri(u.toString(), Intent.URI_INTENT_SCHEME);
                i.addCategory(Intent.CATEGORY_BROWSABLE);
                i.setComponent(null);
                i.setSelector(null);
            } else {
                i = new Intent(Intent.ACTION_VIEW, u);
            }
            startActivity(i);
        } catch (Exception e) {
            toast("Не удалось открыть ссылку");
        }
    }

    // ---------- Окно ----------

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);

        Window w = getWindow();
        w.setStatusBarColor(0xFF0E7490);

        FrameLayout root = new FrameLayout(this);
        root.setFitsSystemWindows(true);
        web = new WebView(this);
        root.addView(web, new FrameLayout.LayoutParams(-1, -1));
        progress = new ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal);
        progress.setMax(100);
        progress.setIndeterminate(false);
        FrameLayout.LayoutParams lp = new FrameLayout.LayoutParams(-1, dp(4));
        root.addView(progress, lp);
        setContentView(root);

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setLoadWithOverviewMode(true);
        s.setUseWideViewPort(true);
        s.setBuiltInZoomControls(true);
        s.setDisplayZoomControls(false);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(true);
        s.setUserAgentString(s.getUserAgentString() + " StomaAI-Android/" + versionName());

        CookieManager cm = CookieManager.getInstance();
        cm.setAcceptCookie(true);
        cm.setAcceptThirdPartyCookies(web, true);

        web.addJavascriptInterface(new Bridge(), "StomaApp");
        web.setWebViewClient(new Client());
        web.setWebChromeClient(new Chrome());
        web.setDownloadListener((url, ua, disposition, mime, length) ->
                download(url, ua, disposition, mime));

        if (state != null && web.restoreState(state) != null) return;
        loadHome();
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        web.saveState(out);
    }

    @Override
    protected void onResume() {
        super.onResume();
        web.onResume();
    }

    @Override
    protected void onPause() {
        web.onPause();
        CookieManager.getInstance().flush();
        super.onPause();
    }

    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        String cur = web.getUrl();
        if (cur != null && cur.startsWith(OFFLINE_PAGE) && cur.contains("settings=1")) {
            loadHome();
        } else if (web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }

    private void loadHome() {
        web.loadUrl(appUrl());
    }

    private void showOffline(boolean settings) {
        String q = settings ? "?settings=1" : "";
        web.loadUrl(OFFLINE_PAGE + q);
    }

    private class Client extends WebViewClient {
        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest req) {
            Uri u = req.getUrl();
            if (isInternal(u)) return false;
            openExternal(u);
            return true;
        }

        @Override
        public void onPageStarted(WebView view, String url, Bitmap favicon) {
            progress.setVisibility(View.VISIBLE);
        }

        @Override
        public void onPageFinished(WebView view, String url) {
            progress.setVisibility(View.GONE);
        }

        @Override
        public void onReceivedError(WebView view, WebResourceRequest req, WebResourceError err) {
            if (!req.isForMainFrame()) return;
            if (req.getUrl().toString().startsWith("file:")) return;
            showOffline(false);
        }
    }

    private class Chrome extends WebChromeClient {
        @Override
        public void onProgressChanged(WebView view, int p) {
            progress.setProgress(p);
            progress.setVisibility(p < 100 ? View.VISIBLE : View.GONE);
        }

        // Выбор файла (рентген-снимки, логотип, резервная копия)
        @Override
        public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> cb, FileChooserParams params) {
            if (fileCallback != null) fileCallback.onReceiveValue(null);
            fileCallback = cb;
            Intent pick = params.createIntent();
            pick.addCategory(Intent.CATEGORY_OPENABLE);
            if (params.getMode() == FileChooserParams.MODE_OPEN_MULTIPLE) {
                pick.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
            }
            try {
                startActivityForResult(Intent.createChooser(pick, "Выберите файл"), REQ_FILE);
            } catch (ActivityNotFoundException e) {
                fileCallback = null;
                toast("Нет приложения для выбора файлов");
                return false;
            }
            return true;
        }
    }

    @Override
    protected void onActivityResult(int req, int result, Intent data) {
        if (req != REQ_FILE) {
            super.onActivityResult(req, result, data);
            return;
        }
        if (fileCallback == null) return;
        Uri[] uris = null;
        if (result == RESULT_OK && data != null) {
            if (data.getClipData() != null) {
                int n = data.getClipData().getItemCount();
                uris = new Uri[n];
                for (int i = 0; i < n; i++) uris[i] = data.getClipData().getItemAt(i).getUri();
            } else if (data.getData() != null) {
                uris = new Uri[]{data.getData()};
            }
        }
        fileCallback.onReceiveValue(uris);
        fileCallback = null;
    }

    // ---------- Скачивание файлов (PDF протоколы, CSV, резервные копии) ----------

    private void download(String url, String ua, String disposition, String mime) {
        String name = URLUtil.guessFileName(url, disposition, mime);
        if (url.startsWith("blob:")) {
            // Файл создан прямо на странице: читаем его через JavaScript
            String js = "(function(){var x=new XMLHttpRequest();x.open('GET'," + jsString(url) + ",true);"
                    + "x.responseType='blob';x.onload=function(){var r=new FileReader();"
                    + "r.onloadend=function(){StomaApp.saveDataUrl(r.result," + jsString(name) + ");};"
                    + "r.readAsDataURL(x.response);};x.send();})();";
            web.evaluateJavascript(js, null);
            return;
        }
        if (url.startsWith("data:")) {
            saveDataUrl(url, name);
            return;
        }
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) {
            // На старых Android сохранение в «Загрузки» требует разрешения,
            // проще отдать файл браузеру
            openExternal(Uri.parse(url));
            return;
        }
        try {
            DownloadManager.Request r = new DownloadManager.Request(Uri.parse(url));
            String cookies = CookieManager.getInstance().getCookie(url);
            if (cookies != null) r.addRequestHeader("Cookie", cookies);
            r.addRequestHeader("User-Agent", ua);
            if (mime != null && !mime.isEmpty()) r.setMimeType(mime);
            r.setTitle(name);
            r.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
            r.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name);
            DownloadManager dm = (DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE);
            dm.enqueue(r);
            toast("Скачивается: " + name);
        } catch (Exception e) {
            openExternal(Uri.parse(url));
        }
    }

    private void saveDataUrl(String dataUrl, String name) {
        try {
            int comma = dataUrl.indexOf(',');
            String head = dataUrl.substring(5, comma);
            String body = dataUrl.substring(comma + 1);
            boolean b64 = head.endsWith(";base64");
            String mime = head.split(";")[0];
            byte[] bytes = b64 ? Base64.decode(body, Base64.DEFAULT)
                    : URLDecoder.decode(body, "UTF-8").getBytes("UTF-8");
            if (mime.isEmpty()) {
                String ext = MimeTypeMap.getFileExtensionFromUrl(name);
                String guess = MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext);
                mime = guess != null ? guess : "application/octet-stream";
            }
            saveBytes(bytes, name, mime);
        } catch (Exception e) {
            toast("Не удалось сохранить файл");
        }
    }

    private void saveBytes(byte[] bytes, String name, String mime) throws Exception {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            ContentValues v = new ContentValues();
            v.put(MediaStore.Downloads.DISPLAY_NAME, name);
            v.put(MediaStore.Downloads.MIME_TYPE, mime);
            Uri uri = getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, v);
            if (uri == null) throw new Exception("insert failed");
            try (OutputStream out = getContentResolver().openOutputStream(uri)) {
                out.write(bytes);
            }
            toast("Сохранено в «Загрузки»: " + name);
        } else {
            File dir = getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS);
            File f = new File(dir, name);
            try (FileOutputStream out = new FileOutputStream(f)) {
                out.write(bytes);
            }
            toast("Сохранено: " + f.getAbsolutePath());
        }
    }

    // ---------- Команды от служебной страницы offline.html ----------

    private class Bridge {
        // Служебные команды выполняем, только если открыта своя страница
        private void onLocalPage(Runnable r) {
            runOnUiThread(() -> {
                String cur = web.getUrl();
                if (cur != null && cur.startsWith(OFFLINE_PAGE)) r.run();
            });
        }

        @JavascriptInterface
        public String getUrl() {
            return appUrl();
        }

        @JavascriptInterface
        public String getDefaultUrl() {
            return normalizeUrl(defaultUrl());
        }

        @JavascriptInterface
        public void retry() {
            onLocalPage(MainActivity.this::loadHome);
        }

        @JavascriptInterface
        public boolean saveUrl(String raw) {
            String url = normalizeUrl(raw);
            if (url.isEmpty()) return false;
            onLocalPage(() -> {
                SharedPreferences.Editor e = getSharedPreferences(PREFS, MODE_PRIVATE).edit();
                e.putString("appUrl", url).apply();
                loadHome();
            });
            return true;
        }

        @JavascriptInterface
        public void saveDataUrl(String dataUrl, String name) {
            runOnUiThread(() -> MainActivity.this.saveDataUrl(dataUrl, name));
        }
    }

    // ---------- Мелочи ----------

    private int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    private void toast(String msg) {
        Toast.makeText(this, msg, Toast.LENGTH_LONG).show();
    }

    private String versionName() {
        try {
            return getPackageManager().getPackageInfo(getPackageName(), 0).versionName;
        } catch (Exception e) {
            return "1";
        }
    }

    private static String jsString(String s) {
        return "'" + s.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n") + "'";
    }
}
