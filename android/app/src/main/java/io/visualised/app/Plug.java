package io.visualised.app;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URL;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

import javax.crypto.Cipher;
import javax.crypto.spec.IvParameterSpec;
import javax.crypto.spec.SecretKeySpec;

import org.json.JSONObject;

/**
 * A TP-Link Tapo smart plug (P100, P105, P110...) or bulb, switched from the phone over the home Wi-Fi.
 *
 * Tapo devices speak "KLAP": a handshake that proves both ends know the owner's TP-Link account (a hash of its
 * email and password, never the password itself), and from it a key that every request after is encrypted with.
 * TP-Link doesn't publish it; this follows what the python-kasa project worked out. The owner has to have
 * switched on Third-Party Compatibility in the Tapo app (Me > Third-Party Services), or the device won't answer.
 */
final class Plug {
    private static final class Session {
        String cookie;
        byte[] key, iv, sig;
        int seq;
    }

    private static final Map<String, Session> sessions = new HashMap<>();

    private Plug() {
    }

    private static byte[] hash(String how, byte[]... parts) throws Exception {
        MessageDigest d = MessageDigest.getInstance(how);
        for (byte[] p : parts) {
            d.update(p);
        }
        return d.digest();
    }

    private static byte[] utf8(String s) {
        return s.getBytes(StandardCharsets.UTF_8);
    }

    /** Send bytes to the device, get bytes back; the answer's cookie (if it sets one) goes into cookieOut[0]. */
    private static byte[] post(String address, byte[] body, String cookie, String[] cookieOut) throws IOException {
        HttpURLConnection c = (HttpURLConnection) new URL(address).openConnection();
        try {
            c.setConnectTimeout(4000);
            c.setReadTimeout(8000);
            c.setRequestMethod("POST");
            c.setDoOutput(true);
            c.setRequestProperty("Content-Type", "application/octet-stream");
            if (cookie != null) {
                c.setRequestProperty("Cookie", cookie);
            }
            try (OutputStream out = c.getOutputStream()) {
                out.write(body);
            }
            int code = c.getResponseCode();
            if (code != 200) {
                throw new IOException("the plug said " + code);
            }
            if (cookieOut != null) {
                String set = c.getHeaderField("Set-Cookie");
                if (set != null) {
                    cookieOut[0] = set.split(";")[0];
                }
            }
            ByteArrayOutputStream got = new ByteArrayOutputStream();
            try (InputStream in = c.getInputStream()) {
                byte[] buf = new byte[4096];
                for (int n; (n = in.read(buf)) > 0; ) {
                    got.write(buf, 0, n);
                }
            }
            return got.toByteArray();
        } finally {
            c.disconnect();
        }
    }

    /** The handshake: both ends show they know the account, and agree a key. Throws "not yours" if they don't. */
    private static Session handshake(String host, String user, String pass) throws Exception {
        byte[] mine = new byte[16];
        new SecureRandom().nextBytes(mine);
        String[] cookie = {null};
        byte[] back = post("http://" + host + "/app/handshake1", mine, null, cookie);
        if (back.length != 48) {
            throw new IOException("That isn't a Tapo device.");
        }
        byte[] theirs = Arrays.copyOfRange(back, 0, 16), shown = Arrays.copyOfRange(back, 16, 48);
        // how the account is hashed: the way newer devices do, then the way older ones did
        byte[][] accounts = {
            hash("SHA-256", hash("SHA-1", utf8(user)), hash("SHA-1", utf8(pass))),
            hash("MD5", hash("MD5", utf8(user)), hash("MD5", utf8(pass))),
        };
        byte[] account = null;
        boolean newer = true;
        for (int i = 0; i < accounts.length && account == null; i++) {
            byte[] expect = i == 0 ? hash("SHA-256", mine, theirs, accounts[i]) : hash("SHA-256", mine, accounts[i]);
            if (Arrays.equals(expect, shown)) {
                account = accounts[i];
                newer = i == 0;
            }
        }
        if (account == null) {
            throw new IOException("not yours");
        }
        byte[] proof = newer ? hash("SHA-256", theirs, mine, account) : hash("SHA-256", theirs, account);
        post("http://" + host + "/app/handshake2", proof, cookie[0], null);
        Session s = new Session();
        s.cookie = cookie[0];
        s.key = Arrays.copyOf(hash("SHA-256", utf8("lsk"), mine, theirs, account), 16);
        byte[] iv = hash("SHA-256", utf8("iv"), mine, theirs, account);
        s.iv = Arrays.copyOf(iv, 12);
        s.seq = ByteBuffer.wrap(iv, 28, 4).getInt();
        s.sig = Arrays.copyOf(hash("SHA-256", utf8("ldk"), mine, theirs, account), 28);
        return s;
    }

    /** One request, encrypted, and its answer. */
    private static JSONObject ask(String host, Session s, String json) throws Exception {
        s.seq++;
        byte[] seq = ByteBuffer.allocate(4).putInt(s.seq).array();
        byte[] iv = ByteBuffer.allocate(16).put(s.iv).put(seq).array();
        Cipher c = Cipher.getInstance("AES/CBC/PKCS5Padding");
        c.init(Cipher.ENCRYPT_MODE, new SecretKeySpec(s.key, "AES"), new IvParameterSpec(iv));
        byte[] secret = c.doFinal(utf8(json));
        byte[] signed = ByteBuffer.allocate(32 + secret.length).put(hash("SHA-256", s.sig, seq, secret)).put(secret).array();
        byte[] back = post("http://" + host + "/app/request?seq=" + s.seq, signed, s.cookie, null);
        if (back.length <= 32) {
            throw new IOException("The plug's answer couldn't be read.");
        }
        c.init(Cipher.DECRYPT_MODE, new SecretKeySpec(s.key, "AES"), new IvParameterSpec(iv));
        JSONObject got = new JSONObject(new String(c.doFinal(back, 32, back.length - 32), StandardCharsets.UTF_8));
        if (got.optInt("error_code", 0) != 0) {
            throw new IOException("The plug refused (" + got.optInt("error_code") + ").");
        }
        return got;
    }

    private static JSONObject request(String host, String user, String pass, String json) throws Exception {
        for (int attempt = 0; ; attempt++) {
            try {
                Session s;
                synchronized (sessions) {
                    s = sessions.get(host);
                }
                if (s == null) {
                    s = handshake(host, user, pass);
                    synchronized (sessions) {
                        sessions.put(host, s);
                    }
                }
                synchronized (s) {
                    return ask(host, s, json);
                }
            } catch (IOException e) {
                synchronized (sessions) {
                    sessions.remove(host);
                }
                if (attempt > 0 || "not yours".equals(e.getMessage())) {
                    throw e;                                      // (once more with a new handshake: a session only lasts so long)
                }
            }
        }
    }

    private static JSONObject info(String host, String user, String pass) throws Exception {
        return request(host, user, pass, "{\"method\":\"get_device_info\"}").getJSONObject("result");
    }

    private static int number(String text, int low, int high) throws IOException {
        try {
            return Math.max(low, Math.min(high, Integer.parseInt(text.trim())));
        } catch (NumberFormatException e) {
            throw new IOException("That isn't a number: " + text);
        }
    }

    /**
     * Switch the device at host. what: "on", "off", "toggle" or "state"; and for a bulb (each of these turns it on)
     * "bright:60" (1 to 100), "up" or "down" (a fifth brighter or dimmer), "colour:240:100" (hue 0 to 359, then how
     * strong, 0 to 100) or "white:2700" (a white by its temperature, 2500 warm to 6500 cool). Returns how it now
     * is: "on" or "off".
     */
    static String turn(String host, String user, String pass, String what) throws Exception {
        String[] w = what.split(":");
        boolean on = true;
        String set = "";
        if ("state".equals(what)) {
            return info(host, user, pass).optBoolean("device_on") ? "on" : "off";
        } else if ("toggle".equals(what)) {
            on = !info(host, user, pass).optBoolean("device_on");
        } else if ("on".equals(what) || "off".equals(what)) {
            on = "on".equals(what);
        } else if ("up".equals(what) || "down".equals(what)) {
            JSONObject d = info(host, user, pass);
            if (!d.has("brightness")) {
                throw new IOException("That one can't be dimmed.");
            }
            int now = d.optInt("brightness", 100);
            if (d.optBoolean("device_on")) {                     // (one that is off comes on as bright as it was)
                now += "up".equals(what) ? 20 : -20;
            }
            set = ",\"brightness\":" + Math.max(5, Math.min(100, now));
        } else if (w.length == 2 && "bright".equals(w[0])) {
            set = ",\"brightness\":" + number(w[1], 1, 100);
        } else if (w.length == 3 && "colour".equals(w[0])) {
            set = ",\"hue\":" + number(w[1], 0, 359) + ",\"saturation\":" + number(w[2], 0, 100) + ",\"color_temp\":0";
        } else if (w.length == 2 && "white".equals(w[0])) {
            set = ",\"color_temp\":" + number(w[1], 2500, 6500);
        } else {
            throw new IOException("A plug or a bulb can't do that: " + what);
        }
        request(host, user, pass, "{\"method\":\"set_device_info\",\"params\":{\"device_on\":" + on + set + "}}");
        return on ? "on" : "off";
    }

    /** The owner's Tapo devices on this network: JSON [{"host": "...", "name": "Fan", "model": "P100", "on": true}, ...]. */
    static String find(final String user, final String pass) throws Exception {
        final List<String> bases = Telly.networks();
        final List<String> found = Collections.synchronizedList(new ArrayList<String>());
        final int[] others = {0};
        ExecutorService pool = Executors.newFixedThreadPool(64);
        for (final String base : bases) {
            for (int i = 1; i < 255; i++) {
                final String host = base + i;
                pool.execute(() -> {
                    Socket s = new Socket();
                    try {
                        s.connect(new InetSocketAddress(host, 80), 700);
                    } catch (IOException e) {
                        return;
                    } finally {
                        try {
                            s.close();
                        } catch (IOException ignored) {
                        }
                    }
                    try {
                        JSONObject d = info(host, user, pass);
                        String name = d.optString("nickname", "");
                        try {
                            name = new String(android_decode(name), StandardCharsets.UTF_8);
                        } catch (RuntimeException ignored) {
                        }
                        JSONObject one = new JSONObject();
                        one.put("host", host).put("name", name).put("model", d.optString("model", "")).put("on", d.optBoolean("device_on"));
                        found.add(one.toString());
                    } catch (Exception e) {
                        if ("not yours".equals(e.getMessage())) {
                            synchronized (others) {
                                others[0]++;
                            }
                        }
                    }
                });
            }
        }
        pool.shutdown();
        pool.awaitTermination(40, TimeUnit.SECONDS);
        if (found.isEmpty() && others[0] > 0) {
            throw new IOException("A Tapo device answered, but not to this email and password.");
        }
        List<String> sorted = new ArrayList<>(found);
        Collections.sort(sorted);
        return "[" + String.join(",", sorted) + "]";
    }

    private static byte[] android_decode(String base64) {
        return java.util.Base64.getDecoder().decode(base64);
    }
}
