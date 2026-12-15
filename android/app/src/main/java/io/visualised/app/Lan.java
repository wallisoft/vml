package io.visualised.app;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URL;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.security.cert.X509Certificate;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

import javax.crypto.Cipher;
import javax.crypto.Mac;
import javax.crypto.spec.IvParameterSpec;
import javax.crypto.spec.SecretKeySpec;
import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLContext;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509TrustManager;

/**
 * Talking to things on the local network, for a page's LanRequest, LanScan and Crypt. Nothing here knows what any
 * device is: that is for the app's own Lua (a driver) to know. Bytes cross to the page as hex, so that nothing is
 * lost on the way; headers as lines, "Name: value". (The same as vml/lan.py does on a computer.)
 */
final class Lan {
    private static final int LIMIT = 2 * 1024 * 1024;
    private static final char[] HEX = "0123456789abcdef".toCharArray();

    private Lan() {
    }

    static String hex(byte[] bytes) {
        char[] out = new char[bytes.length * 2];
        for (int i = 0; i < bytes.length; i++) {
            out[2 * i] = HEX[(bytes[i] >> 4) & 15];
            out[2 * i + 1] = HEX[bytes[i] & 15];
        }
        return new String(out);
    }

    static byte[] unhex(String hex) {
        hex = hex == null ? "" : hex.trim();
        if (hex.length() % 2 != 0) {
            throw new IllegalArgumentException("not hex");
        }
        byte[] out = new byte[hex.length() / 2];
        for (int i = 0; i < out.length; i++) {
            int hi = Character.digit(hex.charAt(2 * i), 16), lo = Character.digit(hex.charAt(2 * i + 1), 16);
            if (hi < 0 || lo < 0) {
                throw new IllegalArgumentException("not hex");
            }
            out[i] = (byte) (hi * 16 + lo);
        }
        return out;
    }

    /** Whether host is an address on a home network (or this phone): the only ones a request will ask. */
    static boolean local(String host) {
        if (host == null || !host.matches("\\d{1,3}(\\.\\d{1,3}){3}")) {
            return false;
        }
        try {
            InetAddress a = InetAddress.getByName(host);
            return a.isSiteLocalAddress() || a.isLinkLocalAddress() || a.isLoopbackAddress();
        } catch (Exception e) {
            return false;
        }
    }

    /**
     * One web request to a device on the local network. Returns {status, body as hex, headers as lines, what went
     * wrong}. Redirects aren't followed; https is taken on trust (a device's certificate is its own).
     */
    static String[] request(String method, String address, String headers, String body) {
        HttpURLConnection c = null;
        try {
            URL url = new URL(address);
            String scheme = url.getProtocol();
            if (!"http".equals(scheme) && !"https".equals(scheme)) {
                return new String[] {"", "", "", "Only http:// and https:// addresses can be asked."};
            }
            if (!local(url.getHost())) {
                return new String[] {"", "", "", "LanRequest only asks devices on the local network, by their number (192.168.1.60)."};
            }
            byte[] data = body == null || body.isEmpty() ? null : unhex(body);
            c = (HttpURLConnection) url.openConnection();
            if (c instanceof HttpsURLConnection) {
                SSLContext trusting = SSLContext.getInstance("TLS");
                trusting.init(null, new TrustManager[] {new X509TrustManager() {
                    public void checkClientTrusted(X509Certificate[] chain, String how) {
                    }

                    public void checkServerTrusted(X509Certificate[] chain, String how) {
                    }

                    public X509Certificate[] getAcceptedIssuers() {
                        return new X509Certificate[0];
                    }
                }}, new SecureRandom());
                ((HttpsURLConnection) c).setSSLSocketFactory(trusting.getSocketFactory());
                ((HttpsURLConnection) c).setHostnameVerifier((name, session) -> true);
            }
            c.setInstanceFollowRedirects(false);
            c.setConnectTimeout(4000);
            c.setReadTimeout(8000);
            c.setUseCaches(false);
            c.setRequestMethod(method == null || method.isEmpty() ? "GET" : method.toUpperCase());
            for (String line : (headers == null ? "" : headers).split("\n")) {
                int colon = line.indexOf(':');
                if (colon > 0) {
                    c.setRequestProperty(line.substring(0, colon).trim(), line.substring(colon + 1).trim());
                }
            }
            if (data != null) {
                c.setDoOutput(true);
                c.setFixedLengthStreamingMode(data.length);
                try (OutputStream out = c.getOutputStream()) {
                    out.write(data);
                }
            }
            int status = c.getResponseCode();
            ByteArrayOutputStream got = new ByteArrayOutputStream();
            InputStream in = status >= 400 ? c.getErrorStream() : c.getInputStream();
            if (in != null) {
                try {
                    byte[] buf = new byte[8192];
                    for (int n; (n = in.read(buf)) > 0; ) {
                        got.write(buf, 0, n);
                        if (got.size() > LIMIT) {
                            return new String[] {String.valueOf(status), "", "", "The answer was over 2 MB."};
                        }
                    }
                } finally {
                    in.close();
                }
            }
            StringBuilder lines = new StringBuilder();
            for (Map.Entry<String, List<String>> h : c.getHeaderFields().entrySet()) {
                if (h.getKey() != null) {
                    for (String value : h.getValue()) {
                        lines.append(lines.length() > 0 ? "\n" : "").append(h.getKey().toLowerCase()).append(": ").append(value);
                    }
                }
            }
            return new String[] {String.valueOf(status), hex(got.toByteArray()), lines.toString(), ""};
        } catch (IllegalArgumentException e) {
            return new String[] {"", "", "", "The body isn't hex."};
        } catch (IOException e) {
            return new String[] {"", "", "", "It couldn't be reached."};
        } catch (Exception e) {
            return new String[] {"", "", "", e.getMessage() == null ? "It couldn't be reached." : e.getMessage()};
        } finally {
            if (c != null) {
                c.disconnect();
            }
        }
    }

    /** What on these networks ("192.168.1." ...) has one of these ports open: JSON [{"host": "...", "port": 80}, ...]. */
    static String scan(List<String> bases, String ports) throws IOException {
        final List<Integer> wanted = new ArrayList<>();
        for (String p : ports.replace(" ", "").split(",")) {
            if (p.matches("\\d{1,5}") && Integer.parseInt(p) > 0 && Integer.parseInt(p) < 65536 && wanted.size() < 8) {
                wanted.add(Integer.parseInt(p));
            }
        }
        if (wanted.isEmpty()) {
            throw new IOException("Which ports: 80 or 80,8080...");
        }
        final List<String> found = Collections.synchronizedList(new ArrayList<String>());
        ExecutorService pool = Executors.newFixedThreadPool(96);
        for (final String base : bases) {
            for (int i = 1; i < 255; i++) {
                final String host = base + i;
                for (final int port : wanted) {
                    pool.execute(() -> {
                        Socket s = new Socket();
                        try {
                            s.connect(new InetSocketAddress(host, port), 700);
                            found.add("{\"host\":\"" + host + "\",\"port\":" + port + "}");
                        } catch (IOException ignored) {
                        } finally {
                            try {
                                s.close();
                            } catch (IOException ignored) {
                            }
                        }
                    });
                }
            }
        }
        pool.shutdown();
        try {
            pool.awaitTermination(40, TimeUnit.SECONDS);
        } catch (InterruptedException ignored) {
        }
        StringBuilder out = new StringBuilder("[");
        synchronized (found) {
            for (String one : found) {
                out.append(out.length() > 1 ? "," : "").append(one);
            }
        }
        return out.append("]").toString();
    }

    /**
     * The arithmetic a device's protocol asks for, hex in and hex out; "" if it can't be done. sha1 / sha256 / md5
     * (data); hmac-sha256 (key, data); aes-cbc-encrypt / aes-cbc-decrypt (key, iv, data: padded as PKCS7); random
     * (how many bytes).
     */
    static String crypt(String what, String a, String b, String c) {
        try {
            what = what == null ? "" : what.toLowerCase();
            if ("sha1".equals(what) || "sha256".equals(what) || "md5".equals(what)) {
                String name = "sha1".equals(what) ? "SHA-1" : "sha256".equals(what) ? "SHA-256" : "MD5";
                return hex(MessageDigest.getInstance(name).digest(unhex(a)));
            }
            if ("hmac-sha256".equals(what)) {
                Mac mac = Mac.getInstance("HmacSHA256");
                mac.init(new SecretKeySpec(unhex(a), "HmacSHA256"));
                return hex(mac.doFinal(unhex(b)));
            }
            if ("random".equals(what)) {
                byte[] bytes = new byte[Math.max(1, Math.min(1024, Integer.parseInt(a.trim())))];
                new SecureRandom().nextBytes(bytes);
                return hex(bytes);
            }
            if ("aes-cbc-encrypt".equals(what) || "aes-cbc-decrypt".equals(what)) {
                Cipher cipher = Cipher.getInstance("AES/CBC/PKCS5Padding");
                cipher.init(what.endsWith("encrypt") ? Cipher.ENCRYPT_MODE : Cipher.DECRYPT_MODE, new SecretKeySpec(unhex(a), "AES"), new IvParameterSpec(unhex(b)));
                return hex(cipher.doFinal(unhex(c)));
            }
        } catch (Exception ignored) {
        }
        return "";
    }
}
