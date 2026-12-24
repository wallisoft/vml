package io.visualised.app;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.ActivityNotFoundException;
import android.content.ContentValues;
import android.content.Intent;
import android.hardware.Sensor;
import android.hardware.SensorEvent;
import android.hardware.SensorEventListener;
import android.hardware.SensorManager;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraManager;
import android.net.ConnectivityManager;
import android.net.Uri;
import android.os.BatteryManager;
import android.os.SystemClock;
import android.provider.MediaStore;
import android.speech.tts.TextToSpeech;
import android.util.Base64;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.VibrationEffect;
import android.os.Vibrator;
import android.view.WindowManager;
import android.webkit.JavascriptInterface;
import android.widget.Toast;

import java.io.IOException;
import java.io.OutputStream;
import java.net.URLConnection;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;

import org.json.JSONException;
import org.json.JSONObject;

/**
 * What a Visualised app can ask of the phone beyond what any web page can. A page sees this as
 * window.VisualisedDevice, and the page's own Vml("Share", ...), Vml("Notify", ...) and the rest use it when it
 * is there. Everything else an app uses (location, the camera, vibration) is the web's own, which this app
 * switches on and asks permission for. Only pages the user opened in this app ever see this object.
 */
final class Device {
    private static final String CHANNEL = "apps";
    private final MainActivity activity;
    private int nextNote = 1;
    private TextToSpeech voice;
    private boolean voiceReady, torchOn;
    private String waitingToSay;
    private volatile Thread signalling;
    private SensorEventListener air;
    private volatile float pressureNow;

    private final Texts texts;

    Device(MainActivity activity) {
        this.activity = activity;
        this.texts = new Texts(activity);
        SshDrives.listener = activity::tell;
        PhoneShare.listener = activity::tell;
    }

    /**
     * Share this phone's storage with your computers (Mountie mounts it like any SSH folder): on "1", off "0".
     * Returns "files" when All files access has to be turned on first (the phone's Settings open at its switch),
     * otherwise "". The page hears vmlFromPhone("phoneshare", "on" | "off" | "error", status JSON or why).
     */
    @JavascriptInterface
    public String phoneShare(String on) {
        if ("0".equals(on)) {
            PhoneShare.stop(activity);
            return "";
        }
        if (!PhoneShare.canSeeFiles()) {
            PhoneShare.askForFiles(activity);
            return "files";
        }
        PhoneShare.start(activity);
        return "";
    }

    /** Where sharing stands, as JSON: on, files, address, port, user, password, fingerprint, name. */
    @JavascriptInterface
    public String phoneShareStatus() {
        return PhoneShare.status(activity);
    }

    /** A new password for sharing this phone (returns it). */
    @JavascriptInterface
    public String phoneSharePassword() {
        return PhoneShare.newPassword(activity);
    }

    /** Pair a computer from the code its Mountie showed (scanned): "" when paired, otherwise why not. */
    @JavascriptInterface
    public String phoneSharePair(String code) {
        return PhoneShare.pair(activity, code);
    }

    /** Ask on the phone before a paired computer opens it: "1" on (as it starts), "0" off. */
    @JavascriptInterface
    public void phoneShareAsk(String on) {
        PhoneShare.setAskFirst(activity, !"0".equals(on));
    }

    /** Forget a paired computer: it can't get in any more. */
    @JavascriptInterface
    public void phoneShareForget(String name) {
        PhoneShare.forget(activity, name);
    }

    /**
     * A folder on an SSH server, in the phone's Files app (and every app's "open file"), as the drive's JSON says
     * (vml/sshdrive.py has what it holds). The page hears vmlFromPhone("sshdrive", name, state + "|" + detail):
     * connecting, mounted, offline, error, off; and "hostkey|" + fingerprint the first time a server is met.
     */
    @JavascriptInterface
    public void sshMount(String drive) {
        SshDrives.mount(activity, drive);
    }

    /** Try a drive without adding it: vmlFromPhone("sshtest", name, "ok|key|where" or "error|why"). */
    @JavascriptInterface
    public void sshTest(String drive) {
        SshDrives.test(activity, drive);
    }

    /** Take a drive out of the Files app ("" for all of them). */
    @JavascriptInterface
    public void sshUnmount(String name) {
        SshDrives.unmount(activity, name);
    }

    /** {state, detail} of one drive as JSON, or of all of them by name. */
    @JavascriptInterface
    public String sshStatus(String name) {
        return SshDrives.status(activity, name);
    }

    /**
     * Ask a web address for something, away from the page (so no CORS, and it carries on with the screen off):
     * with no body a GET, with one a POST, as JSON when it looks like JSON. The page hears back through
     * vmlFromPhone("fetch:" + id, what came back, "") or (what came back or "", what went wrong).
     */
    @JavascriptInterface
    public void fetch(final String id, final String url, final String body) {
        new Thread(() -> {
            String answer = "", problem = "";
            java.net.HttpURLConnection c = null;
            try {
                if (url == null || !url.matches("(?i)https?://.+")) {
                    throw new IOException("Only http:// and https:// addresses can be fetched.");
                }
                c = (java.net.HttpURLConnection) new java.net.URL(url).openConnection();
                c.setConnectTimeout(15000);
                c.setReadTimeout(30000);
                c.setRequestProperty("User-Agent", "Visualised");
                if (body != null && !body.isEmpty()) {
                    c.setRequestMethod("POST");
                    c.setDoOutput(true);
                    String t = body.trim();
                    c.setRequestProperty("Content-Type", t.startsWith("{") || t.startsWith("[") ? "application/json" : "text/plain; charset=utf-8");
                    try (OutputStream out = c.getOutputStream()) {
                        out.write(body.getBytes(StandardCharsets.UTF_8));
                    }
                }
                int code = c.getResponseCode();
                java.io.InputStream in = code >= 400 ? c.getErrorStream() : c.getInputStream();
                if (in != null) {
                    try (java.io.InputStream src = in; java.io.ByteArrayOutputStream got = new java.io.ByteArrayOutputStream()) {
                        byte[] buf = new byte[8192];
                        for (int n; (n = src.read(buf)) > 0; ) {
                            if (got.size() + n > 2 * 1024 * 1024) {
                                throw new IOException("The answer was over 2 MB.");
                            }
                            got.write(buf, 0, n);
                        }
                        answer = got.toString("UTF-8");
                    }
                }
                if (code >= 400) {
                    problem = "The server said " + code + ".";
                }
            } catch (IOException | RuntimeException e) {
                problem = e.getMessage() == null ? "It couldn't be reached." : e.getMessage();
            } finally {
                if (c != null) {
                    c.disconnect();
                }
            }
            activity.tell("fetch:" + id, answer, problem);
        }).start();
    }

    /**
     * Drive an Android TV from the phone (see Telly). what: "find" (what smart TVs are on this network), "pair"
     * (a = the set's address: it shows a code), "code" (a = the code, as typed), "key" (a = the address, b = Android
     * key codes, "24" or "1,4"), "power" (b = "on" or "off": the power key only if it isn't so already), "state" ("on",
     * "off" or ""), "app" (b = a link to open). The page hears back through vmlFromPhone("tv:" + id, answer, problem).
     */
    @JavascriptInterface
    public void androidTv(final String id, final String what, final String a, final String b) {
        new Thread(() -> {
            String answer = "", problem = "";
            try {
                Telly.home = activity.getFilesDir();
                if ("find".equals(what)) {
                    answer = Telly.find();
                } else if ("pair".equals(what)) {
                    Telly.pair(a, b == null || b.isEmpty() ? "Visualised" : b);
                    answer = "code";
                } else if ("code".equals(what)) {
                    Telly.code(a);
                    answer = "paired";
                } else if ("key".equals(what)) {
                    Telly.keys(a, b);
                    answer = "ok";
                } else if ("power".equals(what)) {
                    Telly.power(a, !"off".equals(b));
                    answer = "ok";
                } else if ("state".equals(what)) {
                    answer = Telly.state(a);
                } else if ("app".equals(what)) {
                    Telly.app(a, b);
                    answer = "ok";
                } else {
                    problem = "AndroidTv doesn't know how to \"" + what + "\".";
                }
            } catch (Exception e) {
                problem = e.getMessage() == null || e.getMessage().isEmpty() ? "The TV couldn't be reached." : e.getMessage();
                if (e instanceof java.net.SocketTimeoutException || e instanceof java.net.ConnectException || e instanceof java.net.NoRouteToHostException) {
                    problem = "The TV couldn't be reached.";
                }
            }
            activity.tell("tv:" + id, answer, problem);
        }).start();
    }

    /**
     * Switch a TP-Link Tapo plug or bulb (see Plug). what: "find" (a = the account's email, b = its password: the
     * owner's devices on this network) or "on", "off", "toggle", "state", and for a bulb "bright:60", "up", "down",
     * "colour:240:100", "white:2700" (a = the device's address, b = email, c = password). The page hears back through vmlFromPhone("plug:" + id, answer, problem).
     */
    @JavascriptInterface
    public void tapoPlug(final String id, final String what, final String a, final String b, final String c) {
        new Thread(() -> {
            String answer = "", problem = "";
            try {
                answer = "find".equals(what) ? Plug.find(a, b) : Plug.turn(a, b, c, what);
            } catch (Exception e) {
                problem = e.getMessage() == null || e.getMessage().isEmpty() ? "The plug couldn't be reached." : e.getMessage();
                if (e instanceof java.net.SocketTimeoutException || e instanceof java.net.ConnectException || e instanceof java.net.NoRouteToHostException) {
                    problem = "The plug couldn't be reached.";
                }
            }
            activity.tell("plug:" + id, answer, problem);
        }).start();
    }

    /**
     * One web request to a device on the local network (see Lan): body and the answer's body are hex, headers are
     * lines. The page hears back through vmlFromPhone("lan:" + id, status + "\n" + body + "\n" + headers, problem).
     */
    @JavascriptInterface
    public void lanRequest(final String id, final String method, final String url, final String headers, final String body) {
        new Thread(() -> {
            String[] got = Lan.request(method, url, headers, body);
            activity.tell("lan:" + id, got[0] + "\n" + got[1] + "\n" + got[2], got[3]);
        }).start();
    }

    /** What on this network (and this phone's hotspot) has one of these ports open: vmlFromPhone("scan:" + id, JSON, problem). */
    @JavascriptInterface
    public void lanScan(final String id, final String ports) {
        new Thread(() -> {
            String answer = "", problem = "";
            try {
                answer = Lan.scan(Telly.networks(), ports);
            } catch (Exception e) {
                problem = e.getMessage() == null || e.getMessage().isEmpty() ? "The network couldn't be looked over." : e.getMessage();
            }
            activity.tell("scan:" + id, answer, problem);
        }).start();
    }

    /** What on this network says what it is (see Lan.discover): vmlFromPhone("scan:" + id, JSON, problem). */
    @JavascriptInterface
    public void lanDiscover(final String id) {
        new Thread(() -> {
            String answer = "", problem = "";
            try {
                answer = Lan.discover(Telly.networks());
            } catch (Exception e) {
                problem = e.getMessage() == null || e.getMessage().isEmpty() ? "The network couldn't be asked." : e.getMessage();
            }
            activity.tell("scan:" + id, answer, problem);
        }).start();
    }

    private bsh.Interpreter beanshell;

    /**
     * Run a script written in Java (@Script with Interpreter=java) as it is, with no build: BeanShell reads it a
     * line at a time, so it is Java's statements and methods, and anything of Android's by its name, but not new
     * classes of its own (an interface made on the spot, a Runnable or a listener, is fine). It is given args (a
     * String[]), activity (the app's Activity) and context; what it returns goes back to the page as text. What one
     * script declares, the next can use. It runs off the screen's thread: anything that touches the screen goes
     * through activity.runOnUiThread. Only ever a script that came inside the app: never one fetched as it runs.
     */
    @JavascriptInterface
    public synchronized String javaScript(String name, String source, String argsJson) {
        try {
            if (beanshell == null) {
                beanshell = new bsh.Interpreter();
                beanshell.setClassLoader(activity.getClassLoader());
                beanshell.set("activity", (android.app.Activity) activity);
                beanshell.set("context", activity.getApplicationContext());
            }
            org.json.JSONArray given = new org.json.JSONArray(argsJson == null || argsJson.isEmpty() ? "[]" : argsJson);
            String[] args = new String[given.length()];
            for (int i = 0; i < args.length; i++) {
                args[i] = given.optString(i, "");
            }
            beanshell.set("args", args);
            Object answer = beanshell.eval(source);
            return answer == null ? "" : String.valueOf(answer);
        } catch (Throwable e) {
            Throwable cause = e instanceof bsh.TargetError && ((bsh.TargetError) e).getTarget() != null ? ((bsh.TargetError) e).getTarget() : e;
            String line = e instanceof bsh.EvalError ? " (line " + ((bsh.EvalError) e).getErrorLineNumber() + ")" : "";
            activity.tell("java-error", name, cause.getClass().getSimpleName() + ": " + cause.getMessage() + line);
            return "";
        }
    }

    /** The arithmetic a device's protocol asks for, hex in and hex out (see Lan.crypt); "" if it can't be done. */
    @JavascriptInterface
    public String crypt(String what, String a, String b, String c) {
        return Lan.crypt(what, a, b, c);
    }

    /** Send a text message (an app exported on its own only). See Texts.send. */
    @JavascriptInterface
    public void smsSend(String id, String number, String text) {
        texts.send(id, number, text);
    }

    /** Hear texts as they arrive, or stop (an app exported on its own only). See Texts.watch. */
    @JavascriptInterface
    public void smsWatch(boolean on) {
        texts.watch(on);
    }

    /**
     * Hear push messages sent to this phone through Firebase, with the app's Firebase values as JSON; "" stops.
     * Only in an app exported on its own whose scripts use OnPush (the push template). See Push.
     */
    @JavascriptInterface
    public void pushWatch(String options) {
        if (options != null && !options.isEmpty() && !activity.isOwnApp()) {
            activity.tell("push", "", "Pushes can only reach an app exported on its own (vml apk).");
            return;
        }
        activity.runOnUiThread(() -> Push.watch(activity, options));
    }

    /**
     * The phone's address book, as JSON [{"name", "number"}, ...]: one entry per number. The page hears back through
     * vmlFromPhone("contacts:" + id, the JSON, "") or ("", what went wrong). The user is asked the first time.
     * An app exported on its own only.
     */
    @JavascriptInterface
    public void readContacts(final String id) {
        final String answer = "contacts:" + id;
        if (!activity.isOwnApp()) {
            activity.tell(answer, "", "The address book can only be read by an app exported on its own (vml apk).");
            return;
        }
        activity.runOnUiThread(() -> activity.withPermission(new String[]{"android.permission.READ_CONTACTS"}, granted -> {
            if (!granted) {
                activity.tell(answer, "", "Reading the address book wasn't allowed.");
                return;
            }
            new Thread(() -> {
                org.json.JSONArray out = new org.json.JSONArray();
                java.util.HashSet<String> seen = new java.util.HashSet<>();
                String[] cols = {android.provider.ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME,
                        android.provider.ContactsContract.CommonDataKinds.Phone.NUMBER, android.provider.ContactsContract.CommonDataKinds.Phone.TYPE, android.provider.ContactsContract.CommonDataKinds.Phone.LABEL};
                try (android.database.Cursor c = activity.getContentResolver().query(
                        android.provider.ContactsContract.CommonDataKinds.Phone.CONTENT_URI, cols, null, null,
                        android.provider.ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME + " ASC")) {
                    while (c != null && c.moveToNext()) {
                        String name = c.getString(0), number = c.getString(1);
                        if (name == null || number == null) {
                            continue;
                        }
                        String digits = number.replaceAll("[^0-9+]", "");
                        if (digits.length() < 6 || !seen.add(digits)) {
                            continue;
                        }
                        CharSequence kind = android.provider.ContactsContract.CommonDataKinds.Phone.getTypeLabel(activity.getResources(), c.getInt(2), c.getString(3));
                        out.put(new org.json.JSONObject().put("name", name).put("number", digits)
                                .put("label", kind == null ? "" : kind.toString().toLowerCase(java.util.Locale.ROOT)));
                    }
                    activity.tell(answer, out.toString(), "");
                } catch (RuntimeException | org.json.JSONException e) {
                    activity.tell(answer, "", "The address book couldn't be read: " + e.getMessage());
                }
            }).start();
        }));
    }

    /**
     * A number for a name in the phone's address book: the one given in prefer if the person has it (the number
     * last used for them), otherwise their primary number, otherwise a mobile, otherwise their first. The page hears
     * back through vmlFromPhone("number:" + id, the number, "") or ("", why not). Asks the user the first time.
     */
    @JavascriptInterface
    public void lookupNumber(final String id, final String name, final String prefer) {
        final String answer = "number:" + id;
        if (!activity.isOwnApp()) {
            activity.tell(answer, "", "Numbers can only be looked up by an app exported on its own (vml apk).");
            return;
        }
        activity.runOnUiThread(() -> activity.withPermission(new String[]{"android.permission.READ_CONTACTS"}, granted -> {
            if (!granted) {
                activity.tell(answer, "", "Looking up numbers wasn't allowed.");
                return;
            }
            new Thread(() -> {
                String best = null, primary = null, mobile = null, first = null;
                String wanted = prefer == null ? "" : prefer.replaceAll("[^0-9]", "");
                String[] cols = {android.provider.ContactsContract.CommonDataKinds.Phone.NUMBER,
                        android.provider.ContactsContract.CommonDataKinds.Phone.IS_SUPER_PRIMARY,
                        android.provider.ContactsContract.CommonDataKinds.Phone.TYPE};
                try (android.database.Cursor c = activity.getContentResolver().query(
                        android.provider.ContactsContract.CommonDataKinds.Phone.CONTENT_URI, cols,
                        android.provider.ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME + " = ?", new String[]{name}, null)) {
                    while (c != null && c.moveToNext()) {
                        String n = c.getString(0);
                        if (n == null) {
                            continue;
                        }
                        String digits = n.replaceAll("[^0-9]", "");
                        if (!wanted.isEmpty() && digits.length() >= 6 && (wanted.endsWith(digits.substring(Math.max(0, digits.length() - 10)))
                                || digits.endsWith(wanted.substring(Math.max(0, wanted.length() - 10))))) {
                            best = n;
                        }
                        if (primary == null && c.getInt(1) != 0) {
                            primary = n;
                        }
                        if (mobile == null && c.getInt(2) == android.provider.ContactsContract.CommonDataKinds.Phone.TYPE_MOBILE) {
                            mobile = n;
                        }
                        if (first == null) {
                            first = n;
                        }
                    }
                } catch (RuntimeException e) {
                    activity.tell(answer, "", "The number couldn't be looked up: " + e.getMessage());
                    return;
                }
                String n = best != null ? best : primary != null ? primary : mobile != null ? mobile : first;
                activity.tell(answer, n == null ? "" : n.replaceAll("[^0-9+]", ""), n == null ? "No number for " + name + " on this phone." : "");
            }).start();
        }));
    }

    /**
     * Adds to the phone's address book, or changes it. With oldName blank: a new contact called name with number (or,
     * if someone is already called name, number is added to them). With oldName: that contact is renamed to name, and
     * number, if given, added to them. The page hears back through vmlFromPhone("contact:" + id, name, "") or
     * ("", what went wrong). Asks the user the first time. An app exported on its own only.
     */
    @JavascriptInterface
    public void saveContact(final String id, final String name, final String number, final String oldName) {
        final String answer = "contact:" + id;
        if (!activity.isOwnApp()) {
            activity.tell(answer, "", "The address book can only be changed by an app exported on its own (vml apk).");
            return;
        }
        final String newName = name == null ? "" : name.trim();
        final String was = oldName == null ? "" : oldName.trim();
        final String digits = number == null ? "" : number.replaceAll("[^0-9+]", "");
        if (newName.isEmpty()) {
            activity.tell(answer, "", "A contact needs a name.");
            return;
        }
        activity.runOnUiThread(() -> activity.withPermission(new String[]{"android.permission.READ_CONTACTS",
                "android.permission.WRITE_CONTACTS"}, granted -> {
            if (!granted) {
                activity.tell(answer, "", "Changing the address book wasn't allowed.");
                return;
            }
            new Thread(() -> {
                try {
                    android.content.ContentResolver cr = activity.getContentResolver();
                    String dn = android.provider.ContactsContract.Data.DISPLAY_NAME;
                    String mime = android.provider.ContactsContract.Data.MIMETYPE;
                    String nameKind = android.provider.ContactsContract.CommonDataKinds.StructuredName.CONTENT_ITEM_TYPE;
                    String phoneKind = android.provider.ContactsContract.CommonDataKinds.Phone.CONTENT_ITEM_TYPE;
                    // One person is often several raw contacts joined together (Google's, WhatsApp's, the phone's
                    // own): change the one the user's own account keeps, so Google Contacts sees one person.
                    long raw = -1;
                    long person = -1;
                    try (android.database.Cursor c = cr.query(android.provider.ContactsContract.Data.CONTENT_URI,
                            new String[]{android.provider.ContactsContract.Data.CONTACT_ID}, dn + " = ?",
                            new String[]{was.isEmpty() ? newName : was}, null)) {
                        if (c != null && c.moveToFirst()) {
                            person = c.getLong(0);
                        }
                    }
                    if (person >= 0) {
                        int best = -1;
                        try (android.database.Cursor c = cr.query(android.provider.ContactsContract.RawContacts.CONTENT_URI,
                                new String[]{android.provider.ContactsContract.RawContacts._ID, android.provider.ContactsContract.RawContacts.ACCOUNT_TYPE},
                                android.provider.ContactsContract.RawContacts.CONTACT_ID + " = ? AND " + android.provider.ContactsContract.RawContacts.DELETED + " = 0",
                                new String[]{String.valueOf(person)}, null)) {
                            while (c != null && c.moveToNext()) {
                                String type = c.getString(1) == null ? "" : c.getString(1);
                                int rank = type.equals("com.google") ? 3 : (type.isEmpty() || type.startsWith("vnd.sec.contact") || type.contains("local")) ? 2
                                        : (type.contains("whatsapp") || type.contains("telegram") || type.contains("signal") || type.contains("viber")) ? 0 : 1;
                                if (rank > best) {
                                    best = rank;
                                    raw = c.getLong(0);
                                }
                            }
                        }
                    }
                    if (!was.isEmpty() && raw < 0) {
                        activity.tell(answer, "", "Nobody called " + was + " on this phone.");
                        return;
                    }
                    java.util.ArrayList<android.content.ContentProviderOperation> ops = new java.util.ArrayList<>();
                    if (raw < 0) {
                        if (digits.replaceAll("\\D", "").length() < 6) {
                            activity.tell(answer, "", "A new contact needs a number.");
                            return;
                        }
                        // A new person goes into the user's Google account when the phone has one (so it is in Google
                        // Contacts and their other devices), otherwise into the phone's own contacts.
                        String accountType = null, accountName = null;
                        try (android.database.Cursor c = cr.query(android.provider.ContactsContract.RawContacts.CONTENT_URI,
                                new String[]{android.provider.ContactsContract.RawContacts.ACCOUNT_NAME},
                                android.provider.ContactsContract.RawContacts.ACCOUNT_TYPE + " = ? AND " + android.provider.ContactsContract.RawContacts.DELETED + " = 0",
                                new String[]{"com.google"}, null)) {
                            if (c != null && c.moveToFirst() && c.getString(0) != null) {
                                accountType = "com.google";
                                accountName = c.getString(0);
                            }
                        }
                        ops.add(android.content.ContentProviderOperation.newInsert(android.provider.ContactsContract.RawContacts.CONTENT_URI)
                                .withValue(android.provider.ContactsContract.RawContacts.ACCOUNT_TYPE, accountType)
                                .withValue(android.provider.ContactsContract.RawContacts.ACCOUNT_NAME, accountName).build());
                        ops.add(android.content.ContentProviderOperation.newInsert(android.provider.ContactsContract.Data.CONTENT_URI)
                                .withValueBackReference(android.provider.ContactsContract.Data.RAW_CONTACT_ID, 0)
                                .withValue(mime, nameKind)
                                .withValue(android.provider.ContactsContract.CommonDataKinds.StructuredName.DISPLAY_NAME, newName).build());
                        ops.add(android.content.ContentProviderOperation.newInsert(android.provider.ContactsContract.Data.CONTENT_URI)
                                .withValueBackReference(android.provider.ContactsContract.Data.RAW_CONTACT_ID, 0)
                                .withValue(mime, phoneKind)
                                .withValue(android.provider.ContactsContract.CommonDataKinds.Phone.NUMBER, digits)
                                .withValue(android.provider.ContactsContract.CommonDataKinds.Phone.TYPE,
                                        android.provider.ContactsContract.CommonDataKinds.Phone.TYPE_MOBILE).build());
                    } else {
                        String rawId = String.valueOf(raw);
                        if (!was.isEmpty() && !was.equals(newName)) {
                            // a new display name: the parts (given, family...) are cleared so the phone uses this one
                            ops.add(android.content.ContentProviderOperation.newUpdate(android.provider.ContactsContract.Data.CONTENT_URI)
                                    .withSelection(android.provider.ContactsContract.Data.RAW_CONTACT_ID + " = ? AND " + mime + " = ?",
                                            new String[]{rawId, nameKind})
                                    .withValue(android.provider.ContactsContract.CommonDataKinds.StructuredName.DISPLAY_NAME, newName)
                                    .withValue(android.provider.ContactsContract.CommonDataKinds.StructuredName.GIVEN_NAME, null)
                                    .withValue(android.provider.ContactsContract.CommonDataKinds.StructuredName.MIDDLE_NAME, null)
                                    .withValue(android.provider.ContactsContract.CommonDataKinds.StructuredName.FAMILY_NAME, null)
                                    .withValue(android.provider.ContactsContract.CommonDataKinds.StructuredName.PREFIX, null)
                                    .withValue(android.provider.ContactsContract.CommonDataKinds.StructuredName.SUFFIX, null).build());
                        }
                        boolean has = false;
                        String tail = digits.replaceAll("\\D", "");
                        tail = tail.substring(Math.max(0, tail.length() - 10));
                        if (!tail.isEmpty()) {
                            try (android.database.Cursor c = cr.query(android.provider.ContactsContract.Data.CONTENT_URI,
                                    new String[]{android.provider.ContactsContract.CommonDataKinds.Phone.NUMBER},
                                    android.provider.ContactsContract.Data.RAW_CONTACT_ID + " = ? AND " + mime + " = ?",
                                    new String[]{rawId, phoneKind}, null)) {
                                while (c != null && c.moveToNext()) {
                                    String n = c.getString(0) == null ? "" : c.getString(0).replaceAll("\\D", "");
                                    if (n.endsWith(tail) || (n.length() >= 6 && tail.endsWith(n.substring(Math.max(0, n.length() - 10))))) {
                                        has = true;
                                    }
                                }
                            }
                        }
                        if (!tail.isEmpty() && tail.length() >= 6 && !has) {
                            ops.add(android.content.ContentProviderOperation.newInsert(android.provider.ContactsContract.Data.CONTENT_URI)
                                    .withValue(android.provider.ContactsContract.Data.RAW_CONTACT_ID, raw)
                                    .withValue(mime, phoneKind)
                                    .withValue(android.provider.ContactsContract.CommonDataKinds.Phone.NUMBER, digits)
                                    .withValue(android.provider.ContactsContract.CommonDataKinds.Phone.TYPE,
                                            android.provider.ContactsContract.CommonDataKinds.Phone.TYPE_MOBILE).build());
                        }
                    }
                    if (!ops.isEmpty()) {
                        cr.applyBatch(android.provider.ContactsContract.AUTHORITY, ops);
                    }
                    activity.tell(answer, newName, "");
                } catch (Exception e) {
                    activity.tell(answer, "", "The address book couldn't be changed: " + e.getMessage());
                }
            }).start();
        }));
    }

    /**
     * Names for some numbers, from the phone's address book, and nothing else from it: numbersJson is a JSON list,
     * the answer a JSON object of number: name ("" for a number that isn't in it), through
     * vmlFromPhone("names:" + id, the JSON, "") or ("", what went wrong). Asks the user the first time.
     */
    @JavascriptInterface
    public void lookupNames(final String id, final String numbersJson) {
        final String answer = "names:" + id;
        if (!activity.isOwnApp()) {
            activity.tell(answer, "", "Names can only be looked up by an app exported on its own (vml apk).");
            return;
        }
        activity.runOnUiThread(() -> activity.withPermission(new String[]{"android.permission.READ_CONTACTS"}, granted -> {
            if (!granted) {
                activity.tell(answer, "", "Looking up names wasn't allowed.");
                return;
            }
            new Thread(() -> {
                org.json.JSONObject out = new org.json.JSONObject();
                try {
                    org.json.JSONArray numbers = new org.json.JSONArray(numbersJson);
                    for (int i = 0; i < numbers.length() && i < 100; i++) {
                        String n = numbers.optString(i), name = "";
                        if (n.replaceAll("[^0-9]", "").length() >= 6) {
                            android.net.Uri u = android.net.Uri.withAppendedPath(android.provider.ContactsContract.PhoneLookup.CONTENT_FILTER_URI, android.net.Uri.encode(n));
                            try (android.database.Cursor c = activity.getContentResolver().query(u,
                                    new String[]{android.provider.ContactsContract.PhoneLookup.DISPLAY_NAME}, null, null, null)) {
                                if (c != null && c.moveToFirst() && c.getString(0) != null) {
                                    name = c.getString(0);
                                }
                            }
                        }
                        out.put(n, name);
                    }
                    activity.tell(answer, out.toString(), "");
                } catch (RuntimeException | org.json.JSONException e) {
                    activity.tell(answer, "", "Names couldn't be looked up: " + e.getMessage());
                }
            }).start();
        }));
    }

    /**
     * Hear messages that arrive in the phone's messaging apps (Google Messages, Samsung Messages), RCS included,
     * read from their notices: vmlFromPhone("messages", from, text). "from" is a number when the app gives one,
     * otherwise the sender's name as the phone shows it. A blank "from" means it can't yet, and the text says why
     * (the user turning on notification access for the app is what it needs). An app exported on its own only.
     */
    @JavascriptInterface
    public void messagesWatch(boolean on) {
        if (!on) {
            Inbox.messages = false;
            return;
        }
        if (!activity.isOwnApp()) {
            activity.tell("messages", "", "Messages can only be read by an app exported on its own (vml apk).");
            return;
        }
        activity.runOnUiThread(() -> {
            Inbox.messages = true;
            Inbox.flush(activity, "messages");
            String on1 = android.provider.Settings.Secure.getString(activity.getContentResolver(), "enabled_notification_listeners");
            if (on1 == null || !on1.contains(activity.getPackageName() + "/")) {
                activity.tell("messages", "", "To hear messages that come by chat (RCS), turn on notification access for this app.");
                android.content.SharedPreferences p = activity.getSharedPreferences("visualised", android.content.Context.MODE_PRIVATE);
                if (!p.getBoolean("asked_listen", false)) {            // the settings page once; after that the app can say so
                    p.edit().putBoolean("asked_listen", true).apply();
                    try {
                        activity.startActivity(new android.content.Intent("android.settings.ACTION_NOTIFICATION_LISTENER_SETTINGS"));
                    } catch (RuntimeException ignored) {
                        // no such page on this phone: the message above says what to do
                    }
                }
            }
        });
    }

    /** JSON: what is running the page. */
    @JavascriptInterface
    public String info() {
        JSONObject o = new JSONObject();
        try {
            o.put("platform", "android-app");
            o.put("app", true);
            o.put("version", activity.getPackageManager().getPackageInfo(activity.getPackageName(), 0).versionName);
            o.put("android", Build.VERSION.RELEASE);
            o.put("model", Build.MANUFACTURER + " " + Build.MODEL);
            BatteryManager battery = activity.getSystemService(BatteryManager.class);
            if (battery != null) {
                o.put("battery", battery.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY));
                o.put("charging", battery.isCharging());
            }
            ConnectivityManager net = activity.getSystemService(ConnectivityManager.class);
            o.put("online", net != null && net.getActiveNetwork() != null);
        } catch (JSONException | PackageManager.NameNotFoundException | RuntimeException ignored) {
            // what is there so far is still true
        }
        return o.toString();
    }

    /** Hand some text to another app: messages, email, notes, whatever the user picks. */
    @JavascriptInterface
    public void share(String text, String title) {
        Intent send = new Intent(Intent.ACTION_SEND);
        send.setType("text/plain");
        send.putExtra(Intent.EXTRA_TEXT, text == null ? "" : text);
        if (title != null && !title.isEmpty()) {
            send.putExtra(Intent.EXTRA_SUBJECT, title);
        }
        activity.runOnUiThread(() -> activity.startActivity(Intent.createChooser(send, title == null || title.isEmpty() ? null : title)));
    }

    /** A notification in the phone's own list. The first one asks the user's permission (Android 13 and later). */
    @JavascriptInterface
    public void notify(String title, String text) {
        activity.runOnUiThread(() -> activity.withPermission(
                Build.VERSION.SDK_INT >= 33 ? new String[]{"android.permission.POST_NOTIFICATIONS"} : new String[0],
                granted -> {
                    if (granted) {
                        post(title, text);
                    } else {
                        Toast.makeText(activity, (title == null ? "" : title + ": ") + (text == null ? "" : text), Toast.LENGTH_LONG).show();
                    }
                }));
    }

    private void post(String title, String text) {
        NotificationManager manager = activity.getSystemService(NotificationManager.class);
        if (manager == null) {
            return;
        }
        if (manager.getNotificationChannel(CHANNEL) == null) {
            manager.createNotificationChannel(new NotificationChannel(CHANNEL, "From your apps", NotificationManager.IMPORTANCE_DEFAULT));
        }
        Intent open = new Intent(activity, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP);
        PendingIntent tap = PendingIntent.getActivity(activity, 0, open, PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
        Notification note = new Notification.Builder(activity, CHANNEL)
                .setSmallIcon(android.R.drawable.ic_dialog_info)
                .setContentTitle(title == null ? "" : title)
                .setContentText(text == null ? "" : text)
                .setStyle(new Notification.BigTextStyle().bigText(text == null ? "" : text))
                .setContentIntent(tap)
                .setAutoCancel(true)
                .build();
        manager.notify(nextNote++, note);
    }

    /** A line for whoever made the app: kept while the app runs, and shown from the list of apps (press and hold). */
    @JavascriptInterface
    public void log(String text) {
        activity.log(text == null ? "" : text);
    }

    /** What a QR code in a picture says, or "" if there is none to be read. The picture is its brightness alone:
     *  one byte for each dot, row by row, as base64. (The web view has no reader of its own that can be counted on.) */
    @JavascriptInterface
    public String readCode(String grey, int width, int height) {
        try {
            byte[] dots = android.util.Base64.decode(grey == null ? "" : grey, android.util.Base64.DEFAULT);
            if (width < 21 || height < 21 || dots.length < width * height) {
                return "";
            }
            com.google.zxing.LuminanceSource picture =
                    new com.google.zxing.PlanarYUVLuminanceSource(dots, width, height, 0, 0, width, height, false);
            java.util.Map<com.google.zxing.DecodeHintType, Object> hints = new java.util.EnumMap<>(com.google.zxing.DecodeHintType.class);
            hints.put(com.google.zxing.DecodeHintType.TRY_HARDER, Boolean.TRUE);
            return new com.google.zxing.qrcode.QRCodeReader()
                    .decode(new com.google.zxing.BinaryBitmap(new com.google.zxing.common.HybridBinarizer(picture)), hints).getText();
        } catch (com.google.zxing.ReaderException | RuntimeException e) {
            return "";                              // no code in this picture: the next one may have it
        }
    }

    /** A few words at the foot of the screen that go away by themselves. */
    @JavascriptInterface
    public void toast(String text) {
        activity.runOnUiThread(() -> Toast.makeText(activity, text == null ? "" : text, Toast.LENGTH_SHORT).show());
    }

    @JavascriptInterface
    public void vibrate(int milliseconds) {
        Vibrator v = activity.getSystemService(Vibrator.class);
        if (v != null && v.hasVibrator()) {
            v.vibrate(VibrationEffect.createOneShot(Math.max(1, Math.min(milliseconds, 5000)), VibrationEffect.DEFAULT_AMPLITUDE));
        }
    }

    /** Open a link in whatever on the phone handles it: a web page, tel:, sms:, mailto:, geo: (a map). */
    @JavascriptInterface
    public void open(String url) {
        final Uri u = Uri.parse(url == null ? "" : url);
        String scheme = u.getScheme() == null ? "" : u.getScheme().toLowerCase();
        if (!Arrays.asList("http", "https", "tel", "sms", "smsto", "mailto", "geo").contains(scheme)) {
            return;
        }
        activity.runOnUiThread(() -> {
            try {
                activity.startActivity(new Intent(Intent.ACTION_VIEW, u));
            } catch (ActivityNotFoundException e) {
                Toast.makeText(activity, "Nothing on this phone opens that.", Toast.LENGTH_SHORT).show();
            }
        });
    }

    /**
     * Give the user a file, in Downloads/Visualised. content is the text to put in it, or a data: address
     * (as a photo in an Image has) for a picture or anything else that isn't text. Returns the name, "" if it failed.
     */
    @JavascriptInterface
    public String saveFile(String name, String content) {
        String safe = (name == null ? "" : name).replaceAll("[\\\\/:*?\"<>|\\x00-\\x1f]", "_").trim();
        if (safe.isEmpty()) {
            safe = "file.txt";
        }
        byte[] data;
        String type = URLConnection.guessContentTypeFromName(safe);
        String text = content == null ? "" : content;
        int comma = text.indexOf(',');
        try {
            if (text.startsWith("data:") && comma > 0 && text.substring(0, comma).endsWith(";base64")) {
                data = Base64.decode(text.substring(comma + 1), Base64.DEFAULT);
                type = text.substring(5, comma - 7).isEmpty() ? type : text.substring(5, comma - 7);
            } else {
                data = text.getBytes(StandardCharsets.UTF_8);
            }
            ContentValues about = new ContentValues();
            about.put(MediaStore.Downloads.DISPLAY_NAME, safe);
            about.put(MediaStore.Downloads.MIME_TYPE, type == null ? "application/octet-stream" : type);
            about.put(MediaStore.Downloads.RELATIVE_PATH, "Download/Visualised");
            Uri where = activity.getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, about);
            if (where == null) {
                return "";
            }
            try (OutputStream out = activity.getContentResolver().openOutputStream(where)) {
                if (out == null) {
                    return "";
                }
                out.write(data);
            }
        } catch (IOException | RuntimeException e) {
            return "";
        }
        final String saved = safe;
        activity.runOnUiThread(() -> Toast.makeText(activity, saved + " is in Downloads, in Visualised.", Toast.LENGTH_LONG).show());
        return safe;
    }

    /** Say some text out loud. */
    @JavascriptInterface
    public void speak(final String text) {
        activity.runOnUiThread(() -> {
            if (voice == null) {
                voice = new TextToSpeech(activity, status -> {
                    voiceReady = status == TextToSpeech.SUCCESS;
                    if (voiceReady && waitingToSay != null) {
                        voice.speak(waitingToSay, TextToSpeech.QUEUE_ADD, null, "say");
                    }
                    waitingToSay = null;
                });
                waitingToSay = text;
            } else if (voiceReady) {
                voice.speak(text == null ? "" : text, TextToSpeech.QUEUE_ADD, null, "say");
            } else {
                waitingToSay = text;
            }
        });
    }

    /** How bright the screen is while this app is in front, 0 to 100. Anything below 0 hands it back to the phone. */
    @JavascriptInterface
    public void brightness(int percent) {
        activity.runOnUiThread(() -> {
            WindowManager.LayoutParams look = activity.getWindow().getAttributes();
            look.screenBrightness = percent < 0 ? WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE : Math.max(0.01f, Math.min(100, percent) / 100f);
            activity.getWindow().setAttributes(look);
        });
    }

    /** The torch (the camera's light), on or off. */
    @JavascriptInterface
    public void torch(boolean on) {
        CameraManager cameras = activity.getSystemService(CameraManager.class);
        if (cameras == null) {
            return;
        }
        try {
            for (String id : cameras.getCameraIdList()) {
                CameraCharacteristics c = cameras.getCameraCharacteristics(id);
                Integer facing = c.get(CameraCharacteristics.LENS_FACING);
                if (Boolean.TRUE.equals(c.get(CameraCharacteristics.FLASH_INFO_AVAILABLE))
                        && facing != null && facing == CameraCharacteristics.LENS_FACING_BACK) {
                    cameras.setTorchMode(id, on);
                    torchOn = on;
                    return;
                }
            }
        } catch (CameraAccessException | RuntimeException ignored) {
            // no torch, or the camera is busy
        }
    }

    /**
     * The Bluetooth devices this phone is paired with, as JSON. Asks the user's leave first; the page hears back
     * through vmlFromPhone("bluetooth", json, problem).
     */
    @JavascriptInterface
    public void bluetoothDevices() {
        activity.runOnUiThread(() -> activity.withPermission(
                Build.VERSION.SDK_INT >= 31 ? new String[]{"android.permission.BLUETOOTH_CONNECT"} : new String[0],
                granted -> activity.tell("bluetooth", granted ? Places.paired(activity) : "[]", granted ? "" : "Seeing Bluetooth devices wasn't allowed.")));
    }

    /**
     * Start (or stop) noting where the phone is when a paired device connects and goes away. To note a place
     * while the phone is in a pocket Android needs location allowed all the time, which only the user can
     * switch on, in the phone's settings: this takes them there. The page hears back through
     * vmlFromPhone("watching", state, problem): state is "watching", "stopped", or "partly" (it will note the
     * time a device went, but not the place).
     */
    @JavascriptInterface
    public void bluetoothWatch(final String address, final boolean on) {
        activity.runOnUiThread(() -> activity.watchBluetooth(address, on));
    }

    /** What has been noted, newest first, as JSON: device, name, what, time, and where when it could be found. */
    @JavascriptInterface
    public String bluetoothLog() {
        return Places.log(activity);
    }

    /** The air pressure in hectopascals, or "" on a phone with no barometer (or before its first reading). */
    @JavascriptInterface
    public String pressure() {
        if (air == null) {
            SensorManager sensors = activity.getSystemService(SensorManager.class);
            Sensor barometer = sensors == null ? null : sensors.getDefaultSensor(Sensor.TYPE_PRESSURE);
            if (barometer == null) {
                return "";
            }
            air = new SensorEventListener() {
                @Override
                public void onSensorChanged(SensorEvent e) {
                    pressureNow = e.values[0];
                }

                @Override
                public void onAccuracyChanged(Sensor sensor, int accuracy) {
                }
            };
            sensors.registerListener(air, barometer, SensorManager.SENSOR_DELAY_NORMAL);
        }
        return pressureNow > 0 ? String.valueOf(Math.round(pressureNow * 100) / 100.0) : "";
    }

    /** Hear what the user says. The words come back to the page later, through window.vmlFromPhone("listen", words, problem). */
    @JavascriptInterface
    public void listen(final String prompt) {
        activity.runOnUiThread(() -> activity.listen(prompt));
    }

    /**
     * Signal with the torch: pattern is milliseconds on, off, on, off... with commas between. Runs to its own
     * clock, off the page's, so the timing holds. The page is told when it is done: vmlFromPhone("flash").
     * An empty pattern stops one that is running.
     */
    @JavascriptInterface
    public void flash(String pattern) {
        final Thread before = signalling;
        if (before != null) {
            before.interrupt();
        }
        final java.util.List<Long> steps = new java.util.ArrayList<>();
        for (String part : (pattern == null ? "" : pattern).split(",")) {
            try {
                steps.add(Math.max(0, Math.min(Long.parseLong(part.trim()), 60000)));
            } catch (NumberFormatException ignored) {
                // not a number: left out
            }
        }
        if (steps.isEmpty()) {
            return;
        }
        Thread t = new Thread(() -> {
            boolean finished = false;
            try {
                if (before != null) {
                    before.join(500);
                }
                long due = SystemClock.uptimeMillis();
                for (int i = 0; i < steps.size(); i++) {
                    torch(i % 2 == 0);
                    due += steps.get(i);                // each change is timed from the start, so small delays don't add up
                    long wait = due - SystemClock.uptimeMillis();
                    if (wait > 0) {
                        Thread.sleep(wait);
                    }
                }
                finished = true;
            } catch (InterruptedException stopped) {
                // told to stop
            } finally {
                torch(false);
                if (finished) {
                    activity.tell("flash", "", "");
                }
            }
        }, "visualised-flash");
        signalling = t;
        t.start();
    }

    /** Get the voice ready, so the first thing an app says isn't kept waiting. */
    void warmVoice() {
        if (voice == null) {
            voice = new TextToSpeech(activity, status -> {
                voiceReady = status == TextToSpeech.SUCCESS;
                if (voiceReady && waitingToSay != null) {
                    voice.speak(waitingToSay, TextToSpeech.QUEUE_ADD, null, "say");
                }
                waitingToSay = null;
            });
        }
    }

    /** Keep the app going while the phone is used for something else. A notice in the phone's list says it is. */
    @JavascriptInterface
    public void background(boolean on) {
        activity.runOnUiThread(() -> activity.runInBackground(on));
    }

    /** The app on screen has been left: put back whatever it switched on. */
    void reset() {
        texts.stop();
        Inbox.messages = false;
        Push.stop();
        if (air != null) {
            SensorManager sensors = activity.getSystemService(SensorManager.class);
            if (sensors != null) {
                sensors.unregisterListener(air);
            }
            air = null;
            pressureNow = 0;
        }
        Thread running = signalling;
        if (running != null) {
            running.interrupt();
        }
        if (torchOn) {
            torch(false);
        }
        if (voice != null) {
            voice.stop();
        }
        brightness(-1);
    }

    void close() {
        reset();
        if (voice != null) {
            voice.shutdown();
            voice = null;
        }
    }

    /** Keep the screen on while this app is in front (a timer, a recipe, a checklist on site). */
    @JavascriptInterface
    public void turn(final String which) {
        // Which way up the app is shown: held upright, held on its side (either way round), or turning with the phone.
        final int how = "portrait".equals(which) ? android.content.pm.ActivityInfo.SCREEN_ORIENTATION_SENSOR_PORTRAIT
                : "landscape".equals(which) ? android.content.pm.ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE
                : android.content.pm.ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED;
        activity.runOnUiThread(() -> activity.setRequestedOrientation(how));
    }

    @JavascriptInterface
    public void keepAwake(boolean on) {
        activity.runOnUiThread(() -> {
            if (on) {
                activity.getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
            } else {
                activity.getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
            }
        });
    }
}
