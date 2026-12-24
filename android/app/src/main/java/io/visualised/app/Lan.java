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

    private static String quoted(String text) {
        StringBuilder out = new StringBuilder("\"");
        for (char ch : text.toCharArray()) {
            if (ch == '"' || ch == '\\') {
                out.append('\\').append(ch);
            } else if (ch < 0x20) {
                out.append(' ');
            } else {
                out.append(ch);
            }
        }
        return out.append('"').toString();
    }

    private static String named(String page, String tag) {
        java.util.regex.Matcher m = java.util.regex.Pattern.compile("<" + tag + ">\\s*([^<]{1,120})",
                java.util.regex.Pattern.CASE_INSENSITIVE).matcher(page);
        return m.find() ? m.group(1).replace("&amp;", "&").replace("&apos;", "'").replace("&quot;", "\"")
                .replace("&lt;", "<").replace("&gt;", ">").trim() : "";
    }

    /**
     * What on these networks says what it is, when asked the way home devices agree on (SSDP, as UPnP uses): TVs,
     * speakers, routers, printers. JSON [{"host", "name", "maker", "model", "server"}, ...] in each device's own words.
     * Asked from this phone's own address on each network, so that it goes out on the Wi-Fi and not the mobile network.
     */
    static String discover(List<String> bases) throws IOException {
        byte[] ask = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\nMX: 2\r\nST: ssdp:all\r\n\r\n")
                .getBytes("UTF-8");
        List<java.net.DatagramSocket> socks = new ArrayList<>();
        try {
            for (java.util.Enumeration<java.net.NetworkInterface> en = java.net.NetworkInterface.getNetworkInterfaces();
                 en != null && en.hasMoreElements();) {
                for (java.util.Enumeration<InetAddress> ad = en.nextElement().getInetAddresses(); ad.hasMoreElements();) {
                    InetAddress mine = ad.nextElement();
                    String text = mine.getHostAddress();
                    boolean ours = false;
                    for (String base : bases) {
                        ours = ours || (text != null && text.startsWith(base));
                    }
                    if (!ours) {
                        continue;
                    }
                    try {
                        java.net.DatagramSocket s = new java.net.DatagramSocket(new InetSocketAddress(mine, 0));
                        s.setSoTimeout(400);
                        java.net.DatagramPacket p = new java.net.DatagramPacket(ask, ask.length,
                                InetAddress.getByName("239.255.255.250"), 1900);
                        s.send(p);
                        s.send(p);
                        socks.add(s);
                    } catch (IOException ignored) {
                    }
                }
            }
        } catch (java.net.SocketException ignored) {
        }
        if (socks.isEmpty()) {
            throw new IOException("This phone isn't on a Wi-Fi network.");
        }
        final Map<String, String[]> heard = new java.util.TreeMap<>();   // host -> [where its description is, what serves it]
        long until = System.currentTimeMillis() + 3000;
        byte[] room = new byte[4096];
        while (System.currentTimeMillis() < until) {
            for (java.net.DatagramSocket s : socks) {
                java.net.DatagramPacket got = new java.net.DatagramPacket(room, room.length);
                try {
                    s.receive(got);
                } catch (IOException e) {
                    continue;
                }
                String host = got.getAddress().getHostAddress();
                String[] had = heard.get(host);
                if (had == null) {
                    had = new String[]{"", ""};
                    heard.put(host, had);
                }
                String where = "", server = "", st = "";
                for (String line : new String(got.getData(), 0, got.getLength(), "UTF-8").split("\r?\n")) {
                    int at = line.indexOf(':');
                    if (at < 1) {
                        continue;
                    }
                    String key = line.substring(0, at).trim().toLowerCase(), value = line.substring(at + 1).trim();
                    if (key.equals("location")) {
                        where = value;
                    } else if (key.equals("server")) {
                        server = value;
                    } else if (key.equals("st")) {
                        st = value;
                    }
                }
                if (!where.isEmpty() && (had[0].isEmpty() || st.contains("rootdevice"))) {
                    had[0] = where;
                }
                if (had[1].isEmpty()) {
                    had[1] = server;
                }
            }
        }
        for (java.net.DatagramSocket s : socks) {
            s.close();
        }
        final List<String> found = Collections.synchronizedList(new ArrayList<String>());
        ExecutorService pool = Executors.newFixedThreadPool(12);
        for (final Map.Entry<String, String[]> one : heard.entrySet()) {
            pool.execute(() -> {
                String name = "", maker = "", model = "", number = "", serial = "";
                String where = one.getValue()[0];
                if (where.startsWith("http://")) {
                    String[] got = request("GET", where, "", "");      // (it asks home addresses only)
                    if (got[3].isEmpty() && !got[1].isEmpty()) {
                        try {
                            String page = new String(unhex(got[1]), "UTF-8");
                            name = named(page, "friendlyName");
                            maker = named(page, "manufacturer");
                            model = named(page, "modelName");
                            number = named(page, "modelNumber");
                            serial = named(page, "serialNumber");
                        } catch (Exception ignored) {
                        }
                    }
                }
                String server = one.getValue()[1];
                found.add("{\"host\":" + quoted(one.getKey()) + ",\"name\":" + quoted(name) + ",\"maker\":" + quoted(maker)
                        + ",\"model\":" + quoted(model) + ",\"number\":" + quoted(number) + ",\"serial\":" + quoted(serial) + ",\"server\":" + quoted(server.length() > 80 ? server.substring(0, 80) : server) + "}");
            });
        }
        pool.shutdown();
        try {
            pool.awaitTermination(12, TimeUnit.SECONDS);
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
