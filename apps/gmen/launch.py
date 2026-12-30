"""gmen as a program of its own. Several hats in one exe:
    gmen                  the tray menu and its window (the Visualised runtime, running Gmen.vml beside it)
    gmen --agent [args]   the part that answers an assistant. It runs only while the person has switched that on in
                          gmen's window, which starts it and stops it; nothing is installed to run by itself
    gmen --console        the full console (TopCat's window, looking at gmen's own agent): every request as a row,
                          a command's output, and pause, kill and delete for what is still running
    gmen --ask TEXT       one yes/no question on this screen (exit 0: yes; 1: no, closed, or a minute went by): how
                          an item marked to ask first gets the person's own yes
    gmen --gnome-addon on|off|status   gmen's GNOME add-on, through which the desktop itself places windows (so
                          native programs can be placed, with nothing run through the X11 layer): answers addon: on
                          (working now), next (from the next login), off, none (not a GNOME desktop)
    gmen --apps           list this computer's programs again (apps.txt beside the menu: what Label = @apps shows)
    gmen --place KEY CMD  start a menu item's program and put its window where it was last (an item whose command
                          begins with the word place: see place() below)

The agent is TopCat's (tools/topcat/agent.py: one codebase), held to gmen alone by its settings ("only": "gmen"; a shell only if the person
switches on full control in gmen's window), with
its own settings and log (~/.config/gmen/agent.json, ~/.cache/gmen) so that it never meets a TopCat on the same machine.
Made for tools/bob/appbuild.py (recipe Launcher=)."""
import json
import os
import runpy
import socket
import sys
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
COMPILED = "__compiled__" in globals()
CONF = Path.home() / ".config" / "gmen" / "agent.json"
CACHE = Path.home() / ".cache" / "gmen"
HUB = "https://api.tiny-web.uk/topcat.php"


def find(*rels):
    for r in rels:
        p = (HERE / r).resolve()
        if p.exists():
            return p
    return None


def myself():
    """How to start this same program again, as a list (compiled: the exe; from the source: python and this file)."""
    return [os.path.realpath(sys.argv[0])] if COMPILED else [sys.executable, str(Path(__file__).resolve())]


def seed():
    """The agent's settings, made once: held to gmen, no shell, and a name for this computer that is its own."""
    try:
        conf = json.loads(CONF.read_text(encoding="utf-8")) if CONF.exists() else {}
    except (OSError, ValueError):
        conf = {}
    before = json.dumps(conf, sort_keys=True)
    conf["only"], conf["level"] = "gmen", "do"            # (always: not for a file to loosen)
    conf.setdefault("shell", False)                       # (full control: only gmen's window switches it on)
    conf.setdefault("hub", HUB)
    conf.setdefault("uuid", uuid.uuid4().hex)
    host = (os.environ.get("COMPUTERNAME") or socket.gethostname().split(".")[0] or "computer").lower()
    conf.setdefault("machine", "".join(ch for ch in host if ch.isalnum() or ch == "-")[:24] + "-menu-" + conf["uuid"][:6])
    if json.dumps(conf, sort_keys=True) != before:
        try:
            CONF.parent.mkdir(parents=True, exist_ok=True)
            CONF.write_text(json.dumps(conf, indent=1), encoding="utf-8")
            if os.name != "nt":
                os.chmod(CONF, 0o600)
        except OSError:
            pass


def run_agent(args):
    agent = find("gmen/agent.py", "../../tools/topcat/agent.py")
    worker = find("gmen/gmen_api.py", "../../tools/gmen/gmen_api.py")
    if not agent or not worker:
        raise SystemExit("gmen: the assistant files are missing. Reinstall gmen.")
    seed()
    os.environ.update({"TOPCAT_CONF": str(CONF), "TOPCAT_CACHE": str(CACHE), "TOPCAT_NAME": "gmen",
                       "TOPCAT_FROZEN": "1" if COMPILED else "", "TOPCAT_EXE": myself()[0],
                       "GMEN_API": str(worker), "GMEN_ASK": json.dumps(myself() + ["--ask"]),
                       "GMEN_SHOW": json.dumps(myself())})
    if not COMPILED:
        sys.path.insert(0, str(HERE.parents[1]))
    sys.modules["gmen_launch"] = sys.modules[__name__]        # (the answering part reads and closes windows through us)
    sys.argv = [str(agent)] + list(args)
    runpy.run_path(str(agent), run_name="__main__")


def ask(text):
    """Yes or no, on top of everything, No by default; gone after a minute as a no."""
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication, QMessageBox
    app = QApplication(sys.argv[:1])
    box = QMessageBox(QMessageBox.Question, "gmen: an assistant is asking", text, QMessageBox.Yes | QMessageBox.No)
    box.setDefaultButton(QMessageBox.No)
    box.setWindowFlag(Qt.WindowStaysOnTopHint, True)
    icon = find("gmen/gmen.png", "gmen.png")
    if icon:
        box.setWindowIcon(QIcon(str(icon)))
    QTimer.singleShot(60000, box.reject)
    return 0 if box.exec() == QMessageBox.Yes else 1


def project():
    p = find("gmen/Gmen.vml", "Gmen.vml")
    if p:
        return str(p)
    raise SystemExit("gmen's own files are missing (Gmen.vml): reinstall it.")


# ---- gmen --place KEY COMMAND: start a menu item's program and look after where its windows go.
# Each item has a short history of places its windows have been (~/.config/gmen/places.json). A new window goes to
# the first of those with nothing of that item sitting in it; where it is then moved or resized to is kept, in that
# same slot. So the second window of a program opens in the second place, and a program closed and started again
# comes back where it was. Linux, where windows can be placed from outside: X11, and a Wayland desktop for programs
# run through its X11 layer (which this asks for: GTK, Qt, Firefox, SDL and Electron programs take the hint). It needs
# wmctrl and xdotool; without them, or for a program whose window belongs to another process altogether (a browser
# already open, a terminal's server), the program is simply started.
PLACES = Path.home() / ".config" / "gmen" / "places.json"
SLOTS, NEAR = 6, 40


def _out(*cmd):
    import subprocess
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _windows():
    """The desktop's windows, as {id: pid} (only what the window manager looks after: no menus or tooltips)."""
    found = {}
    for line in _out("wmctrl", "-lp").splitlines():
        part = line.split(None, 3)
        if len(part) >= 3 and part[2].isdigit():
            found[part[0]] = int(part[2])
    return found


def _where(win):
    got = dict(l.split("=", 1) for l in _out("xdotool", "getwindowgeometry", "--shell", str(int(win, 16))).splitlines() if "=" in l)
    try:
        return [int(got["X"]), int(got["Y"]), int(got["WIDTH"]), int(got["HEIGHT"])]
    except (KeyError, ValueError):
        return None


def _screen():
    try:
        w, h = _out("xdotool", "getdisplaygeometry").split()[:2]
        return int(w), int(h)
    except ValueError:
        return None


def _session(pid):
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[3])
    except (OSError, ValueError, IndexError):
        return -1


def _places(change=None):
    """The history of places, read (and, given a change to make to it, written back: other items' as they now are)."""
    try:
        all_ = json.loads(PLACES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        all_ = {}
    if not isinstance(all_, dict):
        all_ = {}
    if change:
        change(all_)
        tmp = PLACES.with_suffix(".tmp")
        PLACES.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(all_, indent=1), encoding="utf-8")
        os.replace(tmp, PLACES)
    return all_


class _X11:
    """Windows through the X11 layer (wmctrl, xdotool): a program has to be started through it to be seen."""
    name = "x11"

    def ok(self):
        import shutil
        return bool(os.environ.get("DISPLAY") and shutil.which("wmctrl") and shutil.which("xdotool"))

    def look(self):
        self.now = _windows()
        return self.now                                       # {id: pid}

    def where(self, win):
        return _where(win)

    def kind(self, win):
        return ""

    def title(self, win):
        return _out("xdotool", "getwindowname", str(int(win, 16))).strip()

    def rect(self, win):
        return _where(win)

    def fill(self, win):
        _out("wmctrl", "-ir", win, "-b", "add,maximized_vert,maximized_horz")

    def close(self, win):
        _out("wmctrl", "-ic", win)                            # (asked to close, as its own X would)
        return True

    def put(self, win, x, y, w=None, h=None):
        if w and h:
            _out("xdotool", "windowsize", str(int(win, 16)), str(w), str(h))
        _out("xdotool", "windowmove", str(int(win, 16)), str(x), str(y))

    def room(self, x, y):
        big = _screen()
        return (0, 0, big[0], big[1]) if big else None


class _Gnome:
    """Windows through gmen's own GNOME add-on (apps/gmen/gnome): the desktop itself is asked, so any window can be
    placed, native ones included, with nothing started through the X11 layer."""
    name = "gnome"
    CALL = ("gdbus", "call", "--session", "--dest", "org.gnome.Shell", "--object-path", "/uk/wallisoft/Gmen", "--method")

    def ask(self, method, *args):
        import base64
        import re
        got = _out(*self.CALL, "uk.wallisoft.Gmen." + method, *args).strip()
        if not got.startswith("("):
            return None                                       # (not there, or it said no)
        if got.startswith("(true") or got.startswith("(false"):
            return got.startswith("(true")
        m = re.match(r"\('(.*)',\)$", got)
        if not m:
            return None
        if method in ("List", "Screens"):
            try:
                return json.loads(base64.b64decode(m.group(1)).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return None
        return m.group(1)

    def ok(self):
        return self.ask("Version") is not None

    def look(self):
        self.all = {str(w["id"]): w for w in (self.ask("List") or []) if isinstance(w, dict) and "id" in w}
        return {i: int(w.get("pid") or 0) for i, w in self.all.items()}

    def where(self, win):
        w = getattr(self, "all", {}).get(win)
        return [int(w["x"]), int(w["y"]), int(w["w"]), int(w["h"])] if w and not w.get("max") else None

    def kind(self, win):
        return str((getattr(self, "all", {}).get(win) or {}).get("cls") or "").lower()

    def big(self, win):
        return bool((getattr(self, "all", {}).get(win) or {}).get("max"))

    def title(self, win):
        return str((getattr(self, "all", {}).get(win) or {}).get("title") or "")

    def rect(self, win):
        """Where it is, filling the screen or not (None: put away)."""
        w = getattr(self, "all", {}).get(win)
        return [int(w["x"]), int(w["y"]), int(w["w"]), int(w["h"])] if w and not w.get("min") else None

    def fill(self, win):
        self.ask("Maximize", str(int(win)))                   # (an add-on from before it could: it stays the screen's size)

    def close(self, win):
        got = self.ask("Close", str(int(win)))                # (None: an add-on from before it could, until the next login)
        return None if got is None else bool(got)

    def put(self, win, x, y, w=None, h=None):
        at = self.where(win) or [x, y, 800, 600]
        self.ask("Place", "%s %d %d %d %d" % (win, x, y, w or at[2], h or at[3]))

    def room(self, x, y):
        for r in self.ask("Screens") or []:
            if r["x"] <= x < r["x"] + r["w"] and r["y"] <= y < r["y"] + r["h"]:
                return (r["x"], r["y"], r["x"] + r["w"], r["y"] + r["h"])
        return None


class _Win:
    """Windows: every window can be read and moved from outside, so nothing need be added (only a window of a
    program run as administrator is out of reach, unless gmen is too)."""
    name = "win"

    def ok(self):
        if os.name != "nt":
            return False
        try:
            import ctypes
            from ctypes import wintypes as wt
            u, k = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("kernel32", use_last_error=True)
            try:
                u.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))     # (real pixels, on every screen)
            except (AttributeError, OSError):
                pass
            self.PROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
            u.EnumWindows.argtypes = [self.PROC, wt.LPARAM]
            for f, args, res in (("IsWindowVisible", [wt.HWND], wt.BOOL), ("IsZoomed", [wt.HWND], wt.BOOL),
                                 ("IsIconic", [wt.HWND], wt.BOOL), ("GetWindow", [wt.HWND, wt.UINT], wt.HWND),
                                 ("GetWindowLongW", [wt.HWND, ctypes.c_int], wt.LONG),
                                 ("GetWindowTextLengthW", [wt.HWND], ctypes.c_int),
                                 ("GetClassNameW", [wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int),
                                 ("GetWindowTextW", [wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int),
                                 ("PostMessageW", [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM], wt.BOOL),
                                 ("GetWindowThreadProcessId", [wt.HWND, ctypes.POINTER(wt.DWORD)], wt.DWORD),
                                 ("GetWindowRect", [wt.HWND, ctypes.POINTER(wt.RECT)], wt.BOOL),
                                 ("ShowWindow", [wt.HWND, ctypes.c_int], wt.BOOL),
                                 ("SetWindowPos", [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                                   ctypes.c_int, wt.UINT], wt.BOOL),
                                 ("MonitorFromPoint", [wt.POINT, wt.DWORD], wt.HANDLE),
                                 ("GetMonitorInfoW", [wt.HANDLE, ctypes.c_void_p], wt.BOOL)):
                getattr(u, f).argtypes, getattr(u, f).restype = args, res
            k.OpenProcess.argtypes, k.OpenProcess.restype = [wt.DWORD, wt.BOOL, wt.DWORD], wt.HANDLE
            k.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
            k.CloseHandle.argtypes = [wt.HANDLE]
            k.CreateToolhelp32Snapshot.argtypes, k.CreateToolhelp32Snapshot.restype = [wt.DWORD, wt.DWORD], wt.HANDLE
            self.c, self.wt, self.u, self.k, self.exe = ctypes, wt, u, k, {}
            try:                                              # (Windows shows a busy pointer for a program that has
                seen = wt.MSG()                               # started and not yet looked for a message: this one
                u.PeekMessageW(ctypes.byref(seen), None, 0, 0, 0)   # never shows a window, so it looks once, now)
            except (AttributeError, OSError):
                pass
            try:
                self.dwm = ctypes.WinDLL("dwmapi")
            except OSError:
                self.dwm = None
            return True
        except (OSError, AttributeError, ImportError):
            return False

    def look(self):
        c, wt, u = self.c, self.wt, self.u
        found = {}

        def each(hwnd, _):
            try:
                if not u.IsWindowVisible(hwnd) or u.GetWindow(hwnd, 4):          # (hidden, or another window's own)
                    return True
                if u.GetWindowLongW(hwnd, -20) & 0x80 or not u.GetWindowTextLengthW(hwnd):   # (a tool window; no title)
                    return True
                if self.dwm is not None:                                         # (there, but not shown: store apps)
                    hid = wt.DWORD(0)
                    self.dwm.DwmGetWindowAttribute(wt.HWND(hwnd), 14, c.byref(hid), 4)
                    if hid.value:
                        return True
                pid = wt.DWORD(0)
                u.GetWindowThreadProcessId(hwnd, c.byref(pid))
                found[str(hwnd)] = int(pid.value)
            except (OSError, ValueError):
                pass
            return True

        self._each = self.PROC(each)                          # (kept: it must outlive the call)
        u.EnumWindows(self._each, 0)
        return found

    def big(self, win):
        return bool(self.u.IsZoomed(int(win)))

    def where(self, win):
        h = int(win)
        if self.u.IsZoomed(h) or self.u.IsIconic(h):
            return None
        r = self.wt.RECT()
        if not self.u.GetWindowRect(h, self.c.byref(r)) or r.right - r.left < 60 or r.bottom - r.top < 40:
            return None
        return [r.left, r.top, r.right - r.left, r.bottom - r.top]

    def kind(self, win):
        """The program's file name and the window's class, in small letters."""
        c, wt, u, k = self.c, self.wt, self.u, self.k
        h, pid = int(win), wt.DWORD(0)
        u.GetWindowThreadProcessId(h, c.byref(pid))
        name = self.exe.get(pid.value)
        if name is None:
            name, hp = "", k.OpenProcess(0x1000, False, pid.value)
            if hp:
                buf, n = c.create_unicode_buffer(1024), wt.DWORD(1024)
                if k.QueryFullProcessImageNameW(hp, 0, buf, c.byref(n)):
                    name = os.path.basename(buf.value)
                k.CloseHandle(hp)
            self.exe[pid.value] = name
        cls = c.create_unicode_buffer(256)
        u.GetClassNameW(h, cls, 256)
        return (name + " " + cls.value).lower()

    def title(self, win):
        buf = self.c.create_unicode_buffer(512)
        self.u.GetWindowTextW(int(win), buf, 512)
        return buf.value

    def close(self, win):
        return bool(self.u.PostMessageW(int(win), 0x0010, 0, 0))   # WM_CLOSE: asked to close, as its own X would

    def rect(self, win):
        h = int(win)
        if self.u.IsIconic(h):
            return None
        r = self.wt.RECT()
        return [r.left, r.top, r.right - r.left, r.bottom - r.top] if self.u.GetWindowRect(h, self.c.byref(r)) else None

    def fill(self, win):
        self.u.ShowWindow(int(win), 3)                        # SW_MAXIMIZE, on the screen it is on

    def path(self, win):
        """The program's file, whole ("" if Windows will not say)."""
        c, wt, k = self.c, self.wt, self.k
        pid = wt.DWORD(0)
        self.u.GetWindowThreadProcessId(int(win), c.byref(pid))
        hp = k.OpenProcess(0x1000, False, pid.value)
        if not hp:
            return ""
        buf, n = c.create_unicode_buffer(1024), wt.DWORD(1024)
        got = buf.value if k.QueryFullProcessImageNameW(hp, 0, buf, c.byref(n)) else ""
        k.CloseHandle(hp)
        return got

    def put(self, win, x, y, w=None, h=None):
        hw = int(win)
        if self.u.IsZoomed(hw) or self.u.IsIconic(hw):
            self.u.ShowWindow(hw, 9)                          # (back to an ordinary window first)
        at = self.where(win) or [x, y, 800, 600]
        self.u.SetWindowPos(hw, None, int(x), int(y), int(w or at[2]), int(h or at[3]), 0x0004 | 0x0010)

    def room(self, x, y):
        c, wt = self.c, self.wt

        class INFO(c.Structure):
            _fields_ = [("size", wt.DWORD), ("all", wt.RECT), ("work", wt.RECT), ("flags", wt.DWORD)]
        mon = self.u.MonitorFromPoint(wt.POINT(int(x), int(y)), 2)
        info = INFO()
        info.size = c.sizeof(INFO)
        if not mon or not self.u.GetMonitorInfoW(mon, c.byref(info)):
            return None
        return (info.work.left, info.work.top, info.work.right, info.work.bottom)

    def family(self, root):
        """root and every process started from it, however far down."""
        c, wt, k = self.c, self.wt, self.k

        class ENTRY(c.Structure):
            _fields_ = [("size", wt.DWORD), ("usage", wt.DWORD), ("pid", wt.DWORD), ("heap", c.c_void_p),
                        ("module", wt.DWORD), ("threads", wt.DWORD), ("parent", wt.DWORD), ("pri", wt.LONG),
                        ("flags", wt.DWORD), ("exe", c.c_wchar * 260)]
        kids, snap = {}, k.CreateToolhelp32Snapshot(0x2, 0)
        if not snap or snap == wt.HANDLE(-1).value:
            return {root}
        e = ENTRY()
        e.size = c.sizeof(ENTRY)
        more = k.Process32FirstW(snap, c.byref(e))
        while more:
            kids.setdefault(int(e.parent), []).append(int(e.pid))
            more = k.Process32NextW(snap, c.byref(e))
        k.CloseHandle(snap)
        out, todo = {root}, [root]
        while todo:
            for p in kids.get(todo.pop(), []):
                if p not in out and p:
                    out.add(p)
                    todo.append(p)
        return out


def desk_now():
    """The way windows are read and moved here, or None: Windows itself; on a Wayland desktop gmen's GNOME add-on;
    else the X11 layer."""
    if os.name == "nt":
        return next((d for d in (_Win(),) if d.ok()), None)
    wayland = os.environ.get("XDG_SESSION_TYPE") == "wayland" or bool(os.environ.get("WAYLAND_DISPLAY"))
    return next((d for d in ((_Gnome(),) if wayland else ()) + (_X11(),) if d.ok()), None)


def open_windows():
    """What is open on this computer: [{id, title, app}], or None if it cannot be told here."""
    desk = desk_now()
    if desk is None:
        return None
    found = []
    for win in desk.look():
        title = " ".join(desk.title(win).split())
        if title:
            found.append({"id": str(win), "title": title[:90], "app": desk.kind(win)[:40]})
    return sorted(found, key=lambda w: w["title"].lower())


def close_window(win):
    """Ask one window to close, as its own X would. Its title if asked; "" if it is not there; None if this desktop
    cannot (GNOME's add-on from before it could: it is the newer one from the next login)."""
    desk = desk_now()
    if desk is None or str(win) not in {str(w) for w in desk.look()}:
        return "" if desk is not None else None
    title = " ".join(desk.title(win).split()) or "a window"
    done = desk.close(win)
    return None if done is None else (title if done else "")


# ---- gmen --capture NAME: the desktop as it stands, kept as one menu item that brings it back. Each window's program
# becomes an item of its own under NAME (NAME > Firefox = place firefox) with the place the window is in now; a program
# already on the menu without the "remember" tick (one that keeps its own place, as Visualised apps do) is named as it
# is. Then NAME = set ..., which starts them all. What a window was showing is the program's own business.
MENU = Path.home() / ".config" / "gmen" / "menu.txt"


def _menu_items():
    """The menu's lines as [(key, label, command)], key as the window knows it (Group>Label)."""
    items = []
    try:
        text = MENU.read_text(encoding="utf-8")
    except OSError:
        return items
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line == "-" or "=" not in line:
            continue
        label, _, cmd = line.partition("=")
        label, cmd = label.strip(), cmd.strip()
        if label and cmd:
            items.append((">".join(p.strip() for p in label.split(">")), label, cmd))
    return items


def _apps_list():
    out = []
    try:
        for line in APPS.read_text(encoding="utf-8").splitlines():
            name, _, cmd = line.partition("=")
            if name.strip() and cmd.strip():
                out.append((name.strip(), cmd.strip()))
    except OSError:
        pass
    return out


def _program_of(desk, win, pid):
    """(label, command, vml) for the program a window belongs to, or None if it cannot be started again from here."""
    import shlex
    apps = _apps_list()
    if os.name == "nt":
        name = desk.kind(win).split(" ")[0]                    # its file name, small letters
        full = desk.path(win)
        stem = name[:-4] if name.endswith(".exe") else name
        if not stem or stem in ("applicationframehost", "gmen", "explorer"):
            return None
        for label, cmd in apps:                                # as the Start menu starts it, where it lists it
            if ("\\" + stem + ".exe") in cmd.lower() or label.lower().replace(" ", "") == stem:
                return (label, cmd, False)
        if not full or "\\windowsapps\\" in full.lower():      # (a Store app's own file cannot be started directly)
            return None
        return (stem.capitalize(), '"' + full + '"', False)
    try:
        exe = os.path.basename(os.readlink(f"/proc/{pid}/exe"))
        argv = [a for a in Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace").split("\0") if a]
    except OSError:
        return None
    if not argv:
        return None
    script = next((a for a in argv if a.lower().endswith(".vml")), None)
    if script:                                                 # a Visualised app, run from its form
        stem = os.path.basename(script)[:-4]
        if stem.lower() == "gmen":
            return None
        return (stem, shlex.join(argv), True)
    if exe.lower() == "gmen":
        return None
    base = exe[:-7] if exe.endswith("-server") else exe        # (a terminal's windows belong to its server)
    for label, cmd in apps:
        first = os.path.basename((cmd.split() or [""])[0])
        if first == base:
            return (label, cmd, False)
    if exe.startswith(("python", "bash", "sh", "node")):       # (a script: started as it was)
        return (os.path.basename(argv[1] if len(argv) > 1 else exe), shlex.join(argv), False)
    return (base, shlex.join(argv) if base == exe else base, False)


def capture(name):
    import re
    import time
    name = " ".join(re.sub(r"[^\w \-]", " ", name or "").split())[:30]
    if not name:
        return "ERROR a name is needed (letters, numbers, spaces)"
    desk = desk_now()
    if desk is None:
        return "ERROR the windows cannot be read on this desktop"
    menu = _menu_items()
    if any(k.lower() == name.lower() and not c.lower().startswith("set ") for k, _, c in menu):
        return f"ERROR {name} is already an item on the menu: choose another name"
    members, lines, slots, skipped, unknown = [], {}, {}, 0, []
    for win, pid in sorted(desk.look().items(), key=lambda kv: (desk.where(kv[0]) or [0, 0])[:2]):
        title = " ".join(desk.title(win).split())
        if not title:
            continue
        at = desk.where(win)
        prog = _program_of(desk, win, pid)
        if prog is None:
            if not desk.kind(win).startswith("gmen") and "gmen" not in title.lower()[:5]:
                unknown.append(title[:30])
            continue
        if at is None:                                         # (filling its screen: kept as that. Put away: left out)
            whole = getattr(desk, "rect", lambda w: None)(win) if getattr(desk, "big", lambda w: False)(win) else None
            if not whole:
                skipped += 1
                continue
            at = list(whole) + ["max"]
        label, cmd, vml = prog
        label = " ".join(re.sub(r"[|;>=,]", " ", label).split())[:40] or "Program"
        # one the menu already has, that keeps its own place: named as it is
        own = None
        for key, _, c in menu:
            if c.lower().startswith(("place ", "set ", "@")) or key.lower().startswith(name.lower() + ">"):
                continue
            first = os.path.basename((c.split() or [""])[0])
            if (vml and (key.rpartition(">")[2].lower() == label.lower() or first.lower() == label.lower())) or \
                    (not vml and first == os.path.basename((cmd.split() or [""])[0]) and first not in ("bash", "sh", "python3", "explorer")):
                own = key
                break
        if own or vml:
            if not own:
                lines.setdefault(label, f"{name} > {label} = {cmd}")
            members.append(own.replace(">", " > ") if own else f"{name} > {label}")
            continue
        lines.setdefault(label, f"{name} > {label} = place {cmd}")
        slots.setdefault(label, []).append(at)
        members.append(f"{name} > {label}")
    if not members:
        return "ERROR nothing to save: no window here that gmen can start again" + (f" ({skipped} minimised)" if skipped else "")
    # the menu: this desktop's old lines out, the new ones in at the end
    try:
        old = MENU.read_text(encoding="utf-8").splitlines()
    except OSError:
        old = []
    low = name.lower()
    kept = [l for l in old if not (l.strip().lower().startswith(low + " >") or re.match(re.escape(low) + r"\s*=\s*set\s", l.strip().lower())
                                   or l.strip().lower() == f"# desktop {low}")]
    while kept and not kept[-1].strip():
        kept.pop()
    kept += ["", f"# desktop {name}"] + list(lines.values()) + [f"{name} = set " + ", ".join(members)]
    tmp = MENU.with_suffix(".tmp")
    tmp.write_text("\n".join(kept) + "\n", encoding="utf-8")
    os.replace(tmp, MENU)

    def put(all_):
        pre = "gnome:" if desk.name == "gnome" else ""
        for k in [k for k in all_ if k.lower().startswith((pre + name + ">").lower())]:
            del all_[k]
        for label, where in slots.items():
            all_[pre + name + ">" + label] = where[:SLOTS]
    _places(put)
    said = f"saved {name}: {len(members)} window" + ("" if len(members) == 1 else "s")
    if skipped:
        said += f"; {skipped} put away (minimised) left out"
    if unknown:
        said += "; not recognised: " + ", ".join(unknown[:3])
    return said


def place(key, command):
    import subprocess
    import time
    env = dict(os.environ)
    wayland = env.get("XDG_SESSION_TYPE") == "wayland" or bool(env.get("WAYLAND_DISPLAY"))
    desk = None
    if os.name != "nt":
        # The desktop's own way first (GNOME, with gmen's add-on): nothing need be started any differently. Else
        # through the X11 layer, where a window can be placed from outside, which the program is asked to use.
        desk = next((d for d in ((_Gnome(),) if wayland else ()) + (_X11(),) if d.ok()), None)
    if desk is not None and desk.name == "x11":
        if wayland:
            for name, value in (("GDK_BACKEND", "x11"), ("QT_QPA_PLATFORM", "xcb"), ("MOZ_ENABLE_WAYLAND", "0"),
                                ("SDL_VIDEODRIVER", "x11"), ("ELECTRON_OZONE_PLATFORM_HINT", "x11")):
                env.setdefault(name, value)
        # (a Mozilla program already open: a second copy through the X11 layer cannot hand over to it and hangs.
        # Started plainly it opens a window of the one running, which this way cannot place.)
        low = command.lower()
        for moz in ("firefox", "thunderbird", "librewolf"):
            if moz in low and _out("pgrep", "-x", moz).strip():
                env, desk = dict(os.environ), None
    if desk is not None and desk.name == "gnome":
        key = "gnome:" + key                                  # (the desktop's own measure: kept apart from X11's)
    if os.name == "nt":
        desk = next((d for d in (_Win(),) if d.ok()), None)
    lock = None
    if desk is not None:
        import hashlib
        lock = CACHE / ("place-" + hashlib.md5(key.encode("utf-8")).hexdigest()[:12] + ".lock")
        waited = time.time()
        while True:                                           # (one at a time for the same item: a set can start two
            try:                                              # of it at once, and both would take the first place)
                CACHE.mkdir(parents=True, exist_ok=True)
                os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                break
            except FileExistsError:
                try:
                    if time.time() - lock.stat().st_mtime > 25 or time.time() - waited > 40:
                        lock.unlink()
                except OSError:
                    pass
                time.sleep(0.3)
            except OSError:
                lock = None
                break

    def unlock():
        nonlocal lock
        if lock is not None:
            try:
                lock.unlink()
            except OSError:
                pass
            lock = None
    before = desk.look() if desk else {}
    quiet = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.name == "nt":
        try:                                                  # (the line as written, straight to Windows)
            child = subprocess.Popen(command, env=env, **quiet)
        except OSError:                                       # (not a program: a document, a shortcut)
            child = subprocess.Popen(command, shell=True, env=env, **quiet)
    else:
        child = subprocess.Popen(command, shell=True, env=env, start_new_session=True, **quiet)
    if desk is None:
        unlock()
        return 0
    # what the program is called, for one that hands its window to a copy already running (a browser): that window
    # belongs to the other copy, and is known only by being new and of that kind
    words = [w for w in command.split() if "=" not in w and w != "env"]
    prog = os.path.basename(words[0]).lower() if words else ""
    mine, began = {}, time.time()                            # window id -> {slot, at (where it last was), still (polls unmoved)}
    while True:
        time.sleep(0.5 if not mine else 1.5)
        if mine or time.time() - began > 12:
            unlock()                                            # (ours is in its place, or is not coming: the next may go)
        now = desk.look()
        gone = child.poll() is not None
        for win, pid in now.items():
            if win in before or win in mine:
                continue
            if os.name == "nt":
                ours = pid in desk.family(child.pid)
                if not ours and not mine and time.time() - began < 12:
                    # (Windows hands over far more often: store apps, anything already open. A new window of
                    # that program's name, or any new window once ours has gone or shown nothing for a while)
                    ours = (len(prog) > 2 and prog.replace(".exe", "") in desk.kind(win)) or gone or time.time() - began > 2.5
            else:
                ours = _session(pid) == child.pid
                if not ours and gone and not mine and prog and len(prog) > 2 and time.time() - began < 12:
                    ours = prog in desk.kind(win)             # (handed over to the copy already running)
            if not ours:
                continue
            at = desk.where(win)
            # (a window that opens filling the screen, as a browser's does when its last one did, has no place of
            # its own to read: it still goes to a kept place, and without one is left as it is until it is made small)
            big = not at and getattr(desk, "big", lambda w: False)(win)
            if not at and not big:
                continue
            slots = [s for s in _places().get(key, []) if isinstance(s, list) and len(s) in (4, 5)]
            others = [(desk.rect(w) if hasattr(desk, "rect") else desk.where(w)) for w in now if w != win]
            # (each open window holds one place only, the nearest: stacked places are closer together than NEAR, and
            # a window in one of them must not also count as being in the next)
            held = set()
            for o in others:
                if not o:
                    continue
                near = [(abs(o[0] - s[0]) + abs(o[1] - s[1]), n) for n, s in enumerate(slots)
                        if n not in held and abs(o[0] - s[0]) <= NEAR and abs(o[1] - s[1]) <= NEAR]
                if near:
                    held.add(min(near)[1])
            free = next((n for n in range(len(slots)) if n not in held), None)
            want = None
            if free is not None:                              # a place from before, with nothing in it: there
                want = list(slots[free])
            else:
                if slots:                                     # every place it has had is taken: beside the last, or stacked
                    lx, ly, lw, lh = slots[-1][:4]
                    aw, ah = (at[2], at[3]) if at else (lw, lh)
                    spot, scr = None, desk.room(lx + lw // 2, ly + 12)
                    if os.environ.get("GMEN_NEW") != "stack" and scr:
                        if lx + lw + 8 + aw <= scr[2]:              # to its right
                            spot = (lx + lw + 8, ly)
                        elif ly + lh + 8 + ah <= scr[3]:            # else below it
                            spot = (lx, ly + lh + 8)
                        elif lx - 8 - aw >= scr[0]:                 # else to its left
                            spot = (lx - 8 - aw, ly)
                        elif ly - 8 - ah >= scr[1]:                 # else above it
                            spot = (lx, ly - 8 - ah)
                    spot = spot or (lx + 32, ly + 32)
                    want = [spot[0], spot[1], aw, ah]
                if len(slots) < SLOTS:
                    free = len(slots)
            full = bool(want) and len(want) == 5            # (a place that fills its screen: put on it, then made to)
            if want:
                desk.put(win, *want[:4])
                if full:
                    time.sleep(0.4)
                    desk.fill(win)
                desk.look()
                at = desk.where(win) or at
            mine[win] = {"slot": free, "at": at, "still": 0, "want": want[:4] if want else None, "tries": 0, "max": full}
        for win in list(mine):
            if win not in now:                                # closed: its place stays in the history
                del mine[win]
                continue
            m, at = mine[win], desk.where(win)
            if m.get("max"):                                  # (to fill its screen, as kept: asked again if the desktop
                if m["want"] and m["tries"] < 3 and not getattr(desk, "big", lambda w: False)(win) and (   # put it back)
                        not at or abs(at[0] - m["want"][0]) > 4 or abs(at[1] - m["want"][1]) > 4 or abs(at[2] - m["want"][2]) > 8):
                    m["tries"] += 1
                    desk.put(win, *m["want"])
                    time.sleep(0.4)
                    desk.fill(win)
                else:
                    m["want"] = None
                continue
            if not at:
                if m["want"] and m["tries"] < 3:              # (still filling the screen: asked again)
                    m["tries"] += 1
                    desk.put(win, *m["want"])
                continue
            if m["want"] and m["tries"] < 3 and (abs(at[0] - m["want"][0]) > 4 or abs(at[1] - m["want"][1]) > 4):
                m["tries"] += 1                               # (a window just opened can be put back by the desktop: again)
                desk.put(win, *m["want"])
                continue
            m["want"] = None
            if m["slot"] is None:
                continue
            m["still"] = m["still"] + 1 if at == m["at"] else 0
            m["at"] = at
            if m["still"] == 1:                               # (it has stopped where it is: kept)
                def put(all_, slot=m["slot"], at=at):
                    slots = [s for s in all_.get(key, []) if isinstance(s, list) and len(s) in (4, 5)]
                    while len(slots) <= slot:
                        slots.append(at)
                    slots[slot] = at
                    all_[key] = slots[:SLOTS]
                _places(put)
        if not mine and (child.poll() is not None or time.time() - began > 30) and time.time() - began > 12:
            unlock()
            return 0                                          # nothing of ours on the screen (any more)


# ---- gmen's GNOME add-on (apps/gmen/gnome): put where the desktop looks for add-ons, and marked to load. A desktop
# takes a new add-on in at login, so "next" is the answer until then. Taking it off only unmarks it.
ADDON = "gmen@wallisoft.uk"


def gnome_addon(what):
    import ast
    import shutil
    import subprocess
    if os.name == "nt" or "GNOME" not in (os.environ.get("XDG_CURRENT_DESKTOP") or "").upper():
        return "none"                                        # (not a GNOME desktop: nothing to add to)

    def marked():
        got = _out("gsettings", "get", "org.gnome.shell", "enabled-extensions").replace("@as ", "").strip()
        try:
            return [str(x) for x in ast.literal_eval(got or "[]")]
        except (ValueError, SyntaxError):
            return None

    def mark(on):
        now = marked()
        if now is None:
            return False
        if on == (ADDON in now):
            return True
        now = now + [ADDON] if on else [x for x in now if x != ADDON]
        return subprocess.call(["gsettings", "set", "org.gnome.shell", "enabled-extensions", str(now)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0

    there = Path.home() / ".local" / "share" / "gnome-shell" / "extensions" / ADDON
    if what == "on":
        src = find("gmen/gnome/" + ADDON, "gnome/" + ADDON)
        if not src:
            return "missing"
        try:
            there.mkdir(parents=True, exist_ok=True)
            for f in ("extension.js", "metadata.json"):
                shutil.copyfile(src / f, there / f)
        except OSError:
            return "failed"
        if not mark(True):
            return "failed"
        # GNOME turns every user add-on off after a crash of the desktop, and leaves them off: the tick asks for
        # this one, so that switch goes back (it is the desktop's ordinary setting)
        if _out("gsettings", "get", "org.gnome.shell", "disable-user-extensions").strip() == "true":
            subprocess.call(["gsettings", "set", "org.gnome.shell", "disable-user-extensions", "false"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif what == "off":
        mark(False)
        return "off"
    else:                                                     # (asked how things are: a newer add-on in this gmen takes
        src = find("gmen/gnome/" + ADDON, "gnome/" + ADDON)   # the place of the one there, for the next login)
        try:
            if src and (there / "extension.js").exists() and ADDON in (marked() or []) and \
                    (src / "extension.js").read_bytes() != (there / "extension.js").read_bytes():
                for f in ("extension.js", "metadata.json"):
                    shutil.copyfile(src / f, there / f)
        except OSError:
            pass
    if _Gnome().ok():
        return "on"
    return "next" if (there / "extension.js").exists() and ADDON in (marked() or []) else "off"


# ---- every program on this computer, for a menu line whose command is @apps (Label = @apps). The list is written
# beside the menu as apps.txt, in the menu's own form (Name = command), each time gmen starts.
APPS = Path.home() / ".config" / "gmen" / "apps.txt"


def _linux_apps():
    """The desktop's own entries: what its launcher would show, less anything that wants a terminal."""
    import re
    home = Path.home()
    dirs = [os.environ.get("XDG_DATA_HOME") or str(home / ".local/share")]
    dirs += [d for d in (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":") if d]
    dirs += ["/usr/share", "/var/lib/snapd/desktop", "/var/lib/flatpak/exports/share",
             str(home / ".local/share/flatpak/exports/share")]
    desk = {d for d in (os.environ.get("XDG_CURRENT_DESKTOP") or "").split(":") if d}
    files, out = set(), {}
    for d in dict.fromkeys(os.path.normpath(d) for d in dirs):
        try:
            found = sorted(Path(d, "applications").glob("*.desktop"))
        except OSError:
            continue
        for f in found:
            if f.name in files:                               # (a nearer folder's copy stands for it)
                continue
            files.add(f.name)
            if f.name.lower().startswith("gmen"):
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            e, inside = {}, False
            for line in text.splitlines():
                line = line.strip()
                if line.startswith("["):
                    inside = line == "[Desktop Entry]"
                elif inside and "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    e.setdefault(k.strip(), v.strip())
            yes = lambda k: e.get(k, "").lower() == "true"
            if e.get("Type") != "Application" or yes("NoDisplay") or yes("Hidden") or yes("Terminal"):
                continue
            only = {x for x in e.get("OnlyShowIn", "").split(";") if x}
            if (only and desk and not (only & desk)) or ({x for x in e.get("NotShowIn", "").split(";") if x} & desk):
                continue
            name = e.get("Name", "")
            cmd = re.sub(r"%(.)", lambda m: "%" if m.group(1) == "%" else "", e.get("Exec", ""))
            cmd = " ".join(cmd.replace('""', "").split())
            if name and cmd:
                out.setdefault(name, cmd)
    return out


def _windows_apps():
    """What the Start menu lists, desktop programs and Store apps alike, each started by its id there."""
    import subprocess
    ps = ('[Console]::OutputEncoding=[Text.Encoding]::UTF8; '
          'Get-StartApps | ForEach-Object { $_.Name + "`t" + $_.AppID }')
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                           timeout=40, creationflags=0x08000000)
    except (OSError, subprocess.SubprocessError):
        return {}
    out = {}
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        name, _, appid = line.strip().partition("\t")
        low = name.lower()
        if (not name or not appid or appid.lower().startswith(("http:", "https:")) or low == "gmen"
                or low.startswith("uninstall") or low.endswith((" help", " website", " readme", " documentation"))):
            continue
        out.setdefault(name, 'explorer "shell:AppsFolder\\' + appid + '"')
    return out


def write_apps():
    found = _windows_apps() if os.name == "nt" else _linux_apps()
    if not found:
        return 0
    rows = []
    for name in sorted(found, key=str.casefold):
        label = " ".join(name.translate({ord(c): " " for c in "=|;>"}).split()).lstrip("#-@ ")
        if label:
            rows.append(label + " = " + found[name])
    text = "\n".join(rows) + "\n"
    try:
        if not APPS.exists() or APPS.read_text(encoding="utf-8") != text:
            APPS.parent.mkdir(parents=True, exist_ok=True)
            APPS.write_text(text, encoding="utf-8")
    except OSError:
        pass
    return len(rows)


def list_apps():
    """Before the window opens. Windows takes a second or two to answer, so there only the first list is waited
    for; after that it is brought up to date behind the window, for the next start."""
    if os.name == "nt" and APPS.exists():
        import threading
        threading.Thread(target=write_apps, daemon=True).start()
    else:
        write_apps()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--gnome-addon"]:
        print("addon: " + gnome_addon((sys.argv[2:3] or ["status"])[0]))
        sys.exit(0)
    if sys.argv[1:2] == ["--capture"]:
        print(capture(" ".join(sys.argv[2:])))
        sys.exit(0)
    if sys.argv[1:2] == ["--windows"]:                         # what is open here, one a line
        for w in open_windows() or []:
            print(w["id"] + "\t" + w["title"])
        sys.exit(0)
    if sys.argv[1:2] == ["--close"] and len(sys.argv) >= 3:
        said = close_window(sys.argv[2])
        print("cannot" if said is None else ("asked to close: " + said if said else "not there"))
        sys.exit(0)
    if sys.argv[1:2] == ["--apps"]:
        print(write_apps(), "programs listed in", APPS)
        sys.exit(0)
    if sys.argv[1:2] == ["--place"] and len(sys.argv) >= 4:
        if sys.argv[4:5] and sys.argv[4] in ("tile", "stack"):   # (Windows: said here, there being no shell to set it)
            os.environ["GMEN_NEW"] = sys.argv[4]
        sys.exit(place(sys.argv[2], sys.argv[3]))
    if sys.argv[1:2] == ["--agent"]:
        run_agent(sys.argv[2:])
        sys.exit(0)
    if sys.argv[1:2] == ["--ask"]:
        sys.exit(ask(" ".join(sys.argv[2:])))
    console = sys.argv[1:2] == ["--console"]
    if console:                                              # TopCat's own window, looking at gmen's agent (one codebase)
        seed()
        proj = find("gmen/topcat/TopCat.vmlproj", "../topcat/TopCat.vmlproj")
        if not proj:
            raise SystemExit("gmen: the console's files are missing. Reinstall gmen.")
        os.environ.update({"TOPCAT_VIEW": "gmen", "TOPCAT_CONF": str(CONF), "TOPCAT_CACHE": str(CACHE)})
        sys.argv[1:2] = [str(proj)]
    if not COMPILED:
        sys.path.insert(0, str(HERE.parents[1]))             # the repo, when run from the source
    os.environ["GMEN_PARENT"] = str(os.getpid())             # (the agent lives only as long as this gmen does)
    os.environ["GMEN_SELF_CMD"] = " ".join('"' + a + '"' for a in myself())   # (the window starts the agent by calling us again)
    if not any(a.lower().endswith((".vmlproj", ".vml")) for a in sys.argv[1:]):
        sys.argv[1:1] = [project()]
    if not console:
        list_apps()
    from vml.__main__ import main
    main()
