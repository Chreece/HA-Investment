package gr.hass.investments;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import javax.net.ssl.HttpsURLConnection;

/** HTTPS for the Python providers. No cookies or credentials from the UI. */
public final class MarketClient {
    private MarketClient() {}

    public static String[] get(String address, String agent, String accept, int timeout) throws IOException {
        URL url = new URL(address);
        HttpsURLConnection http = (HttpsURLConnection) url.openConnection();
        try {
            http.setInstanceFollowRedirects(false);
            http.setConnectTimeout(timeout);
            http.setReadTimeout(timeout);
            http.setUseCaches(false);
            if (!agent.isEmpty()) http.setRequestProperty("User-Agent", agent);
            if (!accept.isEmpty()) http.setRequestProperty("Accept", accept);
            String code = Integer.toString(http.getResponseCode());
            if (!"200".equals(code)) return new String[]{code, ""};
            try (InputStream stream = http.getInputStream()) {
                return new String[]{code, readBounded(stream, 12 * 1024 * 1024)};
            }
        } finally {
            http.disconnect();
        }
    }

    static String readBounded(InputStream stream, int limit) throws IOException {
        ByteArrayOutputStream bytes = new ByteArrayOutputStream();
        byte[] buffer = new byte[16384];
        for (int n; (n = stream.read(buffer)) != -1;) {
            if (n + bytes.size() > limit) throw new IOException("File too large");
            bytes.write(buffer, 0, n);
        }
        return bytes.toString(StandardCharsets.UTF_8.name());
    }
}
