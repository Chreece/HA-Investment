package gr.hass.investments;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.Intent;
import android.graphics.Color;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.WindowInsets;
import android.webkit.*;
import android.widget.FrameLayout;
import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.util.Collections;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import org.json.JSONException;
import org.json.JSONObject;

/** The panel is an APK asset. There is no HTTP server or remote page. */
public final class MainActivity extends Activity {
    private static final String ORIGIN = "https://appassets.androidplatform.net";
    private static final String HOME = ORIGIN + "/index.html";
    private static final int EXPORT = 40, IMPORT = 41;
    private static final ExecutorService WORKERS = Executors.newFixedThreadPool(5);
    private static PyObject phone;
    private WebView web;
    private WebMessagePort port;
    private int documentRequest;
    private ConnectivityManager connectivity;

    private final ConnectivityManager.NetworkCallback networks = new ConnectivityManager.NetworkCallback() {
        @Override public void onCapabilitiesChanged(Network network, NetworkCapabilities caps) {
            runOnUiThread(() -> sendNetworkState());
        }
        @Override public void onLost(Network network) {
            runOnUiThread(() -> sendNetworkState());
        }
    };

    private static synchronized PyObject engine(android.content.Context app) {
        if (phone == null) {
            if (!Python.isStarted()) Python.start(new AndroidPlatform(app));
            PyObject module = Python.getInstance().getModule("phone");
            module.callAttr("start", app.getNoBackupFilesDir().getAbsolutePath());
            phone = module;
        }
        return phone;
    }

    @SuppressLint("SetJavaScriptEnabled")
    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        if (Build.VERSION.SDK_INT >= 33) setRecentsScreenshotEnabled(false);
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.rgb(12, 24, 34));
        if (Build.VERSION.SDK_INT >= 30) {
            getWindow().setDecorFitsSystemWindows(false);
            root.setOnApplyWindowInsetsListener((view, insets) -> {
                android.graphics.Insets edges = insets.getInsets(WindowInsets.Type.systemBars()
                    | WindowInsets.Type.displayCutout() | WindowInsets.Type.ime());
                view.setPadding(edges.left, edges.top, edges.right, edges.bottom);
                return WindowInsets.CONSUMED;
            });
        }
        web = new WebView(this);
        web.setBackgroundColor(Color.rgb(12, 24, 34));
        WebSettings settings = web.getSettings();
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setJavaScriptEnabled(true);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setCacheMode(WebSettings.LOAD_NO_CACHE);
        web.setWebChromeClient(new WebChromeClient());
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView w, WebResourceRequest req) {
                return true;
            }
            @Override public WebResourceResponse shouldInterceptRequest(WebView w, WebResourceRequest req) {
                Uri uri = req.getUrl();
                String path = uri.getPath();
                if ("https".equals(uri.getScheme()) && "appassets.androidplatform.net".equals(uri.getAuthority())
                        && "GET".equals(req.getMethod()) && path != null
                        && path.matches("/(index[.]html|[a-z-]+[.](js|css))")) {
                    String mime = path.endsWith(".js") ? "text/javascript" :
                            path.endsWith(".css") ? "text/css" : "text/html";
                    try {
                        return new WebResourceResponse(mime, "UTF-8", getAssets().open(path.substring(1)));
                    } catch (IOException ignored) { }
                }
                return new WebResourceResponse("text/plain", "UTF-8", 403, "Blocked",
                        Collections.emptyMap(), new ByteArrayInputStream(new byte[0]));
            }
            @Override public void onPageFinished(WebView w, String url) {
                if (!HOME.equals(url) || w != web || port != null) return;
                WebMessagePort[] pair = w.createWebMessageChannel();
                port = pair[0];
                port.setWebMessageCallback(new WebMessagePort.WebMessageCallback() {
                    @Override public void onMessage(WebMessagePort sender, WebMessage message) {
                        if (port == pair[0]) receive(message.getData());
                    }
                });
                w.postWebMessage(new WebMessage("investments:" + Locale.getDefault().getCountry(),
                        new WebMessagePort[]{pair[1]}), Uri.parse(ORIGIN));
                sendNetworkState();
            }
        });
        root.addView(web);
        setContentView(root);
        connectivity = getSystemService(ConnectivityManager.class);
        connectivity.registerDefaultNetworkCallback(networks);
        if (Build.VERSION.SDK_INT >= 33) {
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT, this::onBackPressed);
        }
        web.loadUrl(HOME);
    }

    private void sendNetworkState() {
        NetworkCapabilities caps = connectivity.getNetworkCapabilities(connectivity.getActiveNetwork());
        boolean online = caps != null && caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET);
        send(0, online ? "\"online\"" : "\"offline\"");
    }

    private void send(int id, String json) {
        if (port != null) port.postMessage(new WebMessage("[" + id + "," + json + "]"));
    }

    private void receive(String data) {
        if (data == null || data.length() > 1024 * 1024) return;
        try {
            JSONObject envelope = new JSONObject(data);
            int id = envelope.getInt("id");
            if (id < 1) return;
            JSONObject command = envelope.getJSONObject("message");
            String type = command.getString("type");
            if ("device/exit".equals(type)) {
                moveTaskToBack(true);
                send(id, "{\"result\":true}");
            } else if ("device/export".equals(type) || "device/import".equals(type)) {
                if (documentRequest != 0) {
                    send(id, "{\"error\":\"A file picker is already open\"}");
                    return;
                }
                documentRequest = id;
                boolean exporting = type.equals("device/export");
                Intent intent = new Intent(exporting ? Intent.ACTION_CREATE_DOCUMENT : Intent.ACTION_OPEN_DOCUMENT);
                intent.addCategory(Intent.CATEGORY_OPENABLE);
                intent.setType(exporting ? "application/json" : "*/*");
                if (exporting) intent.putExtra(Intent.EXTRA_TITLE, "investments.json");
                try {
                    startActivityForResult(intent, exporting ? EXPORT : IMPORT);
                } catch (android.content.ActivityNotFoundException e) {
                    documentRequest = 0;
                    send(id, "{\"error\":\"Document picker unavailable\"}");
                }
            } else {
                runRequest(id, module -> module.callAttr("request", command.toString()).toString());
            }
        } catch (JSONException ignored) { }
    }

    private interface Operation {
        String run(PyObject module) throws IOException;
    }

    private void runRequest(int id, Operation operation) {
        WORKERS.execute(() -> {
            try {
                String reply = operation.run(engine(getApplicationContext()));
                runOnUiThread(() -> send(id, reply));
            } catch (Exception e) {
                // Never log a ledger, file URI or market query.
                runOnUiThread(() -> send(id, "{\"error\":\"Could not complete local operation. Check storage and restart the app.\"}"));
            }
        });
    }

    @Override protected void onActivityResult(int code, int result, Intent data) {
        super.onActivityResult(code, result, data);
        int id = documentRequest;
        documentRequest = 0;
        if (id == 0) return;
        if (result != RESULT_OK || data == null || data.getData() == null) {
            send(id, "{\"result\":false}");
            return;
        }
        Uri uri = data.getData();
        if (!"content".equals(uri.getScheme())) {
            send(id, "{\"error\":\"Invalid document\"}");
            return;
        }
        if (code == EXPORT) {
            runRequest(id, module -> {
                byte[] backup = module.callAttr("backup").toString().getBytes(StandardCharsets.UTF_8);
                try (OutputStream out = getContentResolver().openOutputStream(uri, "wt")) {
                    if (out == null) throw new IOException();
                    out.write(backup);
                }
                return "{\"result\":true}";
            });
        } else if (code == IMPORT) {
            runRequest(id, module -> {
                try (InputStream in = getContentResolver().openInputStream(uri)) {
                    if (in == null) throw new IOException();
                    return module.callAttr("restore", MarketClient.readBounded(in, 16 * 1024 * 1024)).toString();
                }
            });
        }
    }

    @Override public void onBackPressed() {
        if (port == null) finish();
        else send(0, "\"back\"");
    }

    @Override protected void onPause() {
        web.onPause();
        super.onPause();
    }

    @Override protected void onResume() {
        super.onResume();
        web.onResume();
    }

    @Override protected void onDestroy() {
        connectivity.unregisterNetworkCallback(networks);
        if (port != null) port.close();
        port = null;
        web.destroy();
        web = null;
        super.onDestroy();
    }
}
