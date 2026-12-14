package io.visualised.app;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.math.BigInteger;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.NetworkInterface;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.KeyStore;
import java.security.MessageDigest;
import java.security.Principal;
import java.security.PrivateKey;
import java.security.Signature;
import java.security.cert.Certificate;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.security.interfaces.RSAPublicKey;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Date;
import java.util.TimeZone;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

import javax.net.ssl.KeyManager;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509ExtendedKeyManager;
import javax.net.ssl.X509TrustManager;

/**
 * An Android TV (or Google TV) driven from the phone, the way Google's own remote app does it: the "Android TV
 * Remote" protocol, version 2. Nothing else on the network is needed.
 *
 *   Pairing, once (port 6467): this phone shows the set a certificate of its own; the set puts a six-character
 *   code on its screen; the code, typed in here, proves someone in the room agreed. From then on the set knows
 *   this phone's certificate.
 *
 *   Keys (port 6466): a connection made with that certificate, kept open (the set pings it every few seconds),
 *   down which each key press is sent.
 *
 * Both speak length-prefixed protocol buffers over TLS. The few messages needed are written and read by hand
 * here, so the app carries no protobuf library. The certificate and its key are made here too, the first time, and
 * kept in the app's own files (which no other app can read).
 *
 * find() is wider than Android TV: it looks along this network for anything answering where a smart TV listens
 * (Android TV, Roku, Samsung), so an app can say what it found.
 */
final class Telly {
    private static final String ALIAS = "visualised-tv";
    private static final char[] PASS = "visualised".toCharArray();   // (the file is the app's own: this is not what keeps it)
    static File home;                                             // where the certificate is kept: the app's files
    private static final int PAIR = 6467, KEYS = 6466;
    private static final int WANTED = 1 | 2 | 32 | 64 | 512;      // ping, keys, power, volume, opening an app

    private static SSLSocket pairing;                             // open between pair() and code()
    private static SSLSocket remote;                              // the keys connection, kept open
    private static String remoteHost = "";
    private static OutputStream remoteOut;
    private static volatile boolean ready;
    private static volatile Boolean on;                           // whether the set is on, once it has said
    private static volatile long using = WANTED;                  // of WANTED, what this set can do

    private Telly() {
    }

    // ---- protocol buffers, the little that is needed ------------------------------------------------------

    private static void varint(ByteArrayOutputStream out, long v) {
        while ((v & ~0x7FL) != 0) {
            out.write((int) ((v & 0x7F) | 0x80));
            v >>>= 7;
        }
        out.write((int) v);
    }

    /** A message being put together: number(field, value) and bytes(field, value), in the order given. */
    private static final class Msg {
        final ByteArrayOutputStream b = new ByteArrayOutputStream();

        Msg number(int field, long value) {
            varint(b, (long) field << 3);
            varint(b, value);
            return this;
        }

        Msg bytes(int field, byte[] value) {
            varint(b, ((long) field << 3) | 2);
            varint(b, value.length);
            b.write(value, 0, value.length);
            return this;
        }

        Msg text(int field, String value) {
            return bytes(field, value.getBytes(StandardCharsets.UTF_8));
        }

        Msg inside(int field, Msg value) {
            return bytes(field, value.b.toByteArray());
        }

        byte[] done() {
            return b.toByteArray();
        }
    }

    /** A message taken apart: each field's number -> a Long (a number) or a byte[] (text, bytes, a message). */
    private static Map<Integer, Object> read(byte[] m) throws IOException {
        Map<Integer, Object> out = new HashMap<>();
        int[] at = {0};
        while (at[0] < m.length) {
            long tag = varintFrom(m, at);
            int field = (int) (tag >>> 3), kind = (int) (tag & 7);
            if (kind == 0) {
                out.put(field, varintFrom(m, at));
            } else if (kind == 2) {
                int n = (int) varintFrom(m, at);
                if (n < 0 || at[0] + n > m.length) {
                    throw new IOException("The TV sent something that couldn't be read.");
                }
                byte[] part = new byte[n];
                System.arraycopy(m, at[0], part, 0, n);
                at[0] += n;
                out.put(field, part);
            } else if (kind == 5) {
                at[0] += 4;
            } else if (kind == 1) {
                at[0] += 8;
            } else {
                throw new IOException("The TV sent something that couldn't be read.");
            }
        }
        return out;
    }

    private static long varintFrom(byte[] m, int[] at) throws IOException {
        long v = 0;
        for (int shift = 0; shift < 64; shift += 7) {
            if (at[0] >= m.length) {
                throw new IOException("The TV sent something that couldn't be read.");
            }
            int b = m[at[0]++] & 0xFF;
            v |= (long) (b & 0x7F) << shift;
            if ((b & 0x80) == 0) {
                return v;
            }
        }
        throw new IOException("The TV sent something that couldn't be read.");
    }

    private static void send(OutputStream out, byte[] message) throws IOException {
        ByteArrayOutputStream framed = new ByteArrayOutputStream();
        varint(framed, message.length);
        framed.write(message, 0, message.length);
        synchronized (out) {
            out.write(framed.toByteArray());
            out.flush();
        }
    }

    private static byte[] receive(InputStream in) throws IOException {
        long n = 0;
        for (int shift = 0; ; shift += 7) {
            int b = in.read();
            if (b < 0) {
                throw new IOException("The TV closed the connection.");
            }
            n |= (long) (b & 0x7F) << shift;
            if ((b & 0x80) == 0) {
                break;
            }
            if (shift > 28) {
                throw new IOException("The TV sent something that couldn't be read.");
            }
        }
        if (n > 1024 * 1024) {
            throw new IOException("The TV sent something that couldn't be read.");
        }
        byte[] m = new byte[(int) n];
        for (int got = 0; got < m.length; ) {
            int r = in.read(m, got, m.length - got);
            if (r < 0) {
                throw new IOException("The TV closed the connection.");
            }
            got += r;
        }
        return m;
    }

    // ---- this phone's certificate, and connections made with it -------------------------------------------

    private static KeyStore kept;

    private static byte[] der(int tag, byte[]... parts) {         // one piece of a certificate: its tag, length, contents
        ByteArrayOutputStream body = new ByteArrayOutputStream();
        for (byte[] part : parts) {
            body.write(part, 0, part.length);
        }
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        out.write(tag);
        int n = body.size();
        if (n < 128) {
            out.write(n);
        } else if (n < 256) {
            out.write(0x81);
            out.write(n);
        } else {
            out.write(0x82);
            out.write(n >> 8);
            out.write(n & 0xFF);
        }
        out.write(body.toByteArray(), 0, n);
        return out.toByteArray();
    }

    /** A certificate this phone signs for itself: all a TV asks for is one it can recognise next time. */
    private static Certificate certificate(KeyPair pair) throws Exception {
        java.text.SimpleDateFormat utc = new java.text.SimpleDateFormat("yyMMddHHmmss'Z'", java.util.Locale.ROOT);
        utc.setTimeZone(TimeZone.getTimeZone("UTC"));
        long now = System.currentTimeMillis();
        byte[] sha256WithRsa = der(0x30, new byte[]{0x06, 0x09, 0x2A, (byte) 0x86, 0x48, (byte) 0x86, (byte) 0xF7, 0x0D, 0x01, 0x01, 0x0B}, new byte[]{0x05, 0x00});
        byte[] name = der(0x30, der(0x31, der(0x30, new byte[]{0x06, 0x03, 0x55, 0x04, 0x03}, der(0x0C, "Visualised".getBytes(StandardCharsets.UTF_8)))));
        byte[] valid = der(0x30, der(0x17, utc.format(new Date(now - 86400000L)).getBytes(StandardCharsets.US_ASCII)),
                der(0x17, utc.format(new Date(now + 20L * 365 * 86400000L)).getBytes(StandardCharsets.US_ASCII)));
        byte[] tbs = der(0x30, der(0xA0, der(0x02, new byte[]{2})), der(0x02, BigInteger.valueOf(now).toByteArray()), sha256WithRsa,
                name, valid, name, pair.getPublic().getEncoded());
        Signature sign = Signature.getInstance("SHA256withRSA");
        sign.initSign(pair.getPrivate());
        sign.update(tbs);
        byte[] signature = sign.sign(), bits = new byte[signature.length + 1];
        System.arraycopy(signature, 0, bits, 1, signature.length);
        byte[] cert = der(0x30, tbs, sha256WithRsa, der(0x03, bits));
        return CertificateFactory.getInstance("X.509").generateCertificate(new java.io.ByteArrayInputStream(cert));
    }

    private static synchronized KeyStore store() throws Exception {
        if (kept != null) {
            return kept;
        }
        File file = new File(home, "visualised-tv.p12");
        KeyStore ks = KeyStore.getInstance("PKCS12");
        if (file.isFile()) {
            try (FileInputStream in = new FileInputStream(file)) {
                ks.load(in, PASS);
            }
        }
        if (!file.isFile() || !ks.containsAlias(ALIAS)) {
            ks.load(null, PASS);
            KeyPairGenerator make = KeyPairGenerator.getInstance("RSA");
            make.initialize(2048);
            KeyPair pair = make.generateKeyPair();
            ks.setKeyEntry(ALIAS, pair.getPrivate(), PASS, new Certificate[]{certificate(pair)});
            try (FileOutputStream out = new FileOutputStream(file)) {
                ks.store(out, PASS);
            }
        }
        kept = ks;
        return ks;
    }

    private static SSLSocket connect(String host, int port) throws Exception {
        final KeyStore ks = store();
        KeyManager mine = new X509ExtendedKeyManager() {
            public String chooseClientAlias(String[] keyType, Principal[] issuers, Socket socket) {
                return ALIAS;
            }

            public String chooseServerAlias(String keyType, Principal[] issuers, Socket socket) {
                return null;
            }

            public X509Certificate[] getCertificateChain(String alias) {
                try {
                    return new X509Certificate[]{(X509Certificate) ks.getCertificate(ALIAS)};
                } catch (Exception e) {
                    return null;
                }
            }

            public String[] getClientAliases(String keyType, Principal[] issuers) {
                return new String[]{ALIAS};
            }

            public String[] getServerAliases(String keyType, Principal[] issuers) {
                return null;
            }

            public PrivateKey getPrivateKey(String alias) {
                try {
                    return (PrivateKey) ks.getKey(ALIAS, PASS);
                } catch (Exception e) {
                    return null;
                }
            }
        };
        // A TV's certificate is one it made for itself: there is nothing to check it against. What stands in for
        // that is the pairing code, which is worked out from both certificates.
        TrustManager any = new X509TrustManager() {
            public void checkClientTrusted(X509Certificate[] chain, String authType) {
            }

            public void checkServerTrusted(X509Certificate[] chain, String authType) {
            }

            public X509Certificate[] getAcceptedIssuers() {
                return new X509Certificate[0];
            }
        };
        SSLContext tls = SSLContext.getInstance("TLS");
        tls.init(new KeyManager[]{mine}, new TrustManager[]{any}, null);
        Socket plain = new Socket();
        plain.connect(new InetSocketAddress(host, port), 4000);
        SSLSocket s = (SSLSocket) tls.getSocketFactory().createSocket(plain, host, port, true);
        s.setSoTimeout(20000);
        s.startHandshake();
        return s;
    }

    private static void shut(Socket s) {
        try {
            if (s != null) {
                s.close();
            }
        } catch (IOException ignored) {
        }
    }

    private static byte[] plain(BigInteger v) {                   // a number's bytes, with no leading zero
        byte[] b = v.toByteArray();
        if (b.length > 1 && b[0] == 0) {
            byte[] c = new byte[b.length - 1];
            System.arraycopy(b, 1, c, 0, c.length);
            return c;
        }
        return b;
    }

    // ---- pairing ------------------------------------------------------------------------------------------

    private static Msg outer() {
        return new Msg().number(1, 2).number(2, 200);             // protocol version 2, status OK
    }

    private static Map<Integer, Object> answer(InputStream in) throws IOException {
        Map<Integer, Object> m = read(receive(in));
        Object status = m.get(2);
        if (!(status instanceof Long) || (Long) status != 200) {
            throw new IOException(status instanceof Long && (Long) status == 402
                    ? "That isn't the code on the TV." : "The TV refused (" + status + ").");
        }
        return m;
    }

    /** Ask the set at host to pair: when this returns, the code is on its screen. name is what the set calls us. */
    static synchronized void pair(String host, String name) throws Exception {
        shut(pairing);
        pairing = null;
        SSLSocket s = connect(host, PAIR);
        try {
            OutputStream out = s.getOutputStream();
            InputStream in = s.getInputStream();
            Msg encoding = new Msg().number(1, 3).number(2, 6);   // hexadecimal, six characters
            send(out, outer().inside(10, new Msg().text(1, "atvremote").text(2, name)).done());
            answer(in);                                           // pairing_request_ack
            send(out, outer().inside(20, new Msg().inside(1, encoding).number(3, 1)).done());
            answer(in);                                           // its own options
            send(out, outer().inside(30, new Msg().inside(1, encoding).number(2, 1)).done());
            answer(in);                                           // configuration_ack: the code is showing
            s.setSoTimeout(120000);
            pairing = s;
        } catch (Exception e) {
            shut(s);
            throw e;
        }
    }

    /** The code from the set's screen, as typed. Returns having paired, or throws saying why not. */
    static synchronized void code(String typed) throws Exception {
        SSLSocket s = pairing;
        if (s == null) {
            throw new IOException("Ask the TV for a code first.");
        }
        String code = typed.replaceAll("\\s", "").toUpperCase();
        if (!code.matches("[0-9A-F]{6}")) {
            throw new IOException("The code is six characters, 0 to 9 and A to F.");
        }
        RSAPublicKey me = (RSAPublicKey) store().getCertificate(ALIAS).getPublicKey();
        RSAPublicKey tv = (RSAPublicKey) s.getSession().getPeerCertificates()[0].getPublicKey();
        MessageDigest h = MessageDigest.getInstance("SHA-256");
        h.update(plain(me.getModulus()));
        h.update(plain(me.getPublicExponent()));
        h.update(plain(tv.getModulus()));
        h.update(plain(tv.getPublicExponent()));
        h.update((byte) Integer.parseInt(code.substring(2, 4), 16));
        h.update((byte) Integer.parseInt(code.substring(4, 6), 16));
        byte[] secret = h.digest();
        if ((secret[0] & 0xFF) != Integer.parseInt(code.substring(0, 2), 16)) {
            throw new IOException("That isn't the code on the TV.");      // (the socket stays: try again)
        }
        try {
            send(s.getOutputStream(), outer().inside(40, new Msg().bytes(1, secret)).done());
            answer(s.getInputStream());                           // secret_ack
        } finally {
            shut(s);
            pairing = null;
        }
    }

    // ---- keys ---------------------------------------------------------------------------------------------

    private static void open(String host) throws Exception {
        shut(remote);
        remote = null;
        ready = false;
        on = null;
        final SSLSocket s;
        try {
            s = connect(host, KEYS);
        } catch (javax.net.ssl.SSLException e) {
            throw new IOException("not paired");
        }
        s.setSoTimeout(0);
        final OutputStream out = s.getOutputStream();
        final InputStream in = s.getInputStream();
        remote = s;
        remoteHost = host;
        remoteOut = out;
        Thread listen = new Thread(() -> {
            try {
                while (true) {
                    Map<Integer, Object> m = read(receive(in));
                    if (m.get(1) instanceof byte[]) {             // remote_configure: what the set can do
                        Object can = read((byte[]) m.get(1)).get(1);
                        long use = WANTED & (can instanceof Long ? (Long) can : WANTED);
                        using = use;
                        send(out, new Msg().inside(1, new Msg().number(1, use).inside(2, new Msg().number(3, 1)
                                .text(4, "1").text(5, "atvremote").text(6, "1.0.0"))).done());
                    } else if (m.get(2) instanceof byte[]) {      // remote_set_active
                        send(out, new Msg().inside(2, new Msg().number(1, using)).done());
                        ready = true;
                    } else if (m.get(40) instanceof byte[]) {     // remote_start: the set has come on, or gone to standby
                        Object started = read((byte[]) m.get(40)).get(1);
                        on = started instanceof Long && (Long) started != 0;
                    } else if (m.get(8) instanceof byte[]) {      // a ping: answer with its number
                        Object n = read((byte[]) m.get(8)).get(1);
                        send(out, new Msg().inside(9, new Msg().number(1, n instanceof Long ? (Long) n : 0)).done());
                    }
                }
            } catch (Exception e) {
                shut(s);
            }
        }, "telly");
        listen.setDaemon(true);
        listen.start();
        for (int i = 0; i < 60 && !ready && !s.isClosed(); i++) {
            Thread.sleep(100);
        }
        if (!ready) {
            shut(s);
            throw new IOException(s.isClosed() ? "not paired" : "The TV didn't answer.");
        }
    }

    /**
     * Press keys on the set at host: Android key codes, "24" or "1,4" (a short wait between, as for a channel).
     * With no codes it only connects: a way to ask whether the set knows this phone.
     */
    static synchronized void keys(String host, String codes) throws Exception {
        List<Integer> list = new ArrayList<>();
        for (String c : codes.split(",")) {
            if (!c.trim().isEmpty()) {
                list.add(Integer.parseInt(c.trim()));
            }
        }
        for (int attempt = 0; ; attempt++) {
            try {
                if (remote == null || remote.isClosed() || !host.equals(remoteHost)) {
                    open(host);
                }
                for (int i = 0; i < list.size(); i++) {
                    if (i > 0) {
                        Thread.sleep(350);
                    }
                    send(remoteOut, new Msg().inside(10, new Msg().number(1, list.get(i)).number(2, 3)).done());
                }
                return;
            } catch (IOException e) {
                shut(remote);
                remote = null;
                if (attempt > 0 || "not paired".equals(e.getMessage())) {
                    throw e;
                }
            }
        }
    }

    private static void connected(String host) throws Exception {
        if (remote == null || remote.isClosed() || !host.equals(remoteHost)) {
            open(host);
        }
    }

    /**
     * Have the set at host on (want true) or in standby (false), whichever it is now: the power key is pressed only
     * if it isn't already so. (The power key alone can only swap one for the other.)
     */
    static synchronized void power(String host, boolean want) throws Exception {
        connected(host);
        for (int i = 0; i < 20 && on == null; i++) {
            Thread.sleep(100);
        }
        if (on == null) {
            throw new IOException("The TV didn't say whether it is on.");
        }
        if (on != want) {
            send(remoteOut, new Msg().inside(10, new Msg().number(1, 26).number(2, 3)).done());
            on = want;
        }
    }

    /** Whether the set at host is on: "on", "off", or "" if it hasn't said. */
    static synchronized String state(String host) throws Exception {
        connected(host);
        for (int i = 0; i < 20 && on == null; i++) {
            Thread.sleep(100);
        }
        return on == null ? "" : on ? "on" : "off";
    }

    /** Open something on the set at host by its link: an app ("market://launch?id=com.netflix.ninja"), or a page in one. */
    static synchronized void app(String host, String link) throws Exception {
        connected(host);
        send(remoteOut, new Msg().inside(90, new Msg().text(1, link)).done());
    }

    // ---- finding ------------------------------------------------------------------------------------------

    /**
     * Every local network this phone is on, as the start of its addresses ("192.168.1."): the Wi-Fi it has joined,
     * and its own hotspot if that is on. Not the mobile network. Throws if it is on none.
     */
    static List<String> networks() throws Exception {
        // Every local network this phone is on: the Wi-Fi it has joined, and its own hotspot if that is on (a TV can
        // be a guest on the phone's hotspot where there is no Wi-Fi). Not the mobile network, which is no place for a TV.
        final List<String> bases = new ArrayList<>();
        for (NetworkInterface n : Collections.list(NetworkInterface.getNetworkInterfaces())) {
            String name = n.getName() == null ? "" : n.getName().toLowerCase();
            if (!n.isUp() || n.isLoopback() || name.startsWith("rmnet") || name.startsWith("ccmni") || name.startsWith("pdp")
                    || name.startsWith("docker") || name.startsWith("br-") || name.startsWith("veth") || name.startsWith("dummy")) {
                continue;
            }
            for (InetAddress a : Collections.list(n.getInetAddresses())) {
                if (a instanceof Inet4Address && a.isSiteLocalAddress()) {
                    String ip = a.getHostAddress(), base = ip.substring(0, ip.lastIndexOf('.') + 1);
                    if (!bases.contains(base) && bases.size() < 3) {
                        bases.add(base);
                    }
                }
            }
        }
        if (bases.isEmpty()) {
            throw new IOException("This phone isn't on a Wi-Fi network (and its hotspot isn't on).");
        }
        return bases;
    }

    /** What on this network answers where a smart TV listens: JSON [{"host": "...", "kind": "androidtv"}, ...]. */
    static String find() throws Exception {
        final List<String> bases = networks();
        final int[] ports = {KEYS, 8060, 8002};
        final String[] kinds = {"androidtv", "roku", "samsung"};
        final List<String> found = Collections.synchronizedList(new ArrayList<String>());
        ExecutorService pool = Executors.newFixedThreadPool(96);
        for (final String base : bases) {
          for (int i = 1; i < 255; i++) {
            final String host = base + i;
            for (int p = 0; p < ports.length; p++) {
                final int which = p;
                pool.execute(() -> {
                    Socket s = new Socket();
                    try {
                        s.connect(new InetSocketAddress(host, ports[which]), 700);
                        found.add("{\"host\":\"" + host + "\",\"kind\":\"" + kinds[which] + "\"}");
                    } catch (IOException ignored) {
                    } finally {
                        shut(s);
                    }
                });
            }
          }
        }
        pool.shutdown();
        pool.awaitTermination(30, TimeUnit.SECONDS);
        List<String> sorted = new ArrayList<>(found);
        Collections.sort(sorted);
        return "[" + String.join(",", sorted) + "]";
    }
}
