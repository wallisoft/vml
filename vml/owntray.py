"""A tray icon that is the program's own small window (the older, XEmbed kind), with the program's own menu.

Why: a modern tray icon only hands the desktop's panel a list, and the panel draws the menu. Ubuntu's panel opens a
sub-menu in place, inside the menu, so a long one runs off the bottom of the screen, and nothing a program does
changes that. An icon that is our own window gets the click itself, so the menu is Visualised's (vml/menus.py):
the same card on every desktop, sub-menus opening to the side.

Used only when asked for (the word own in Tray's last argument, or VML_TRAY=own in the environment), on Linux through X11 (XWayland included) where the
panel takes such icons in (Ubuntu's does). Anywhere else, and if the panel does not take the icon in, the modern
icon is used as before.
"""
import ctypes
import ctypes.util
import os
import sys
import time
from ctypes import c_char_p, c_int, c_long, c_uint, c_ulong, c_void_p

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QWidget


def _xlib():
    x = ctypes.cdll.LoadLibrary(ctypes.util.find_library("X11") or "libX11.so.6")
    x.XOpenDisplay.restype, x.XOpenDisplay.argtypes = c_void_p, [c_char_p]
    x.XInternAtom.restype, x.XInternAtom.argtypes = c_ulong, [c_void_p, c_char_p, c_int]
    x.XGetSelectionOwner.restype, x.XGetSelectionOwner.argtypes = c_ulong, [c_void_p, c_ulong]
    x.XDefaultRootWindow.restype, x.XDefaultRootWindow.argtypes = c_ulong, [c_void_p]
    x.XSendEvent.argtypes = [c_void_p, c_ulong, c_int, c_long, c_void_p]
    x.XChangeProperty.argtypes = [c_void_p, c_ulong, c_ulong, c_ulong, c_int, c_int, c_void_p, c_int]
    x.XQueryTree.argtypes = [c_void_p, c_ulong, ctypes.POINTER(c_ulong), ctypes.POINTER(c_ulong),
                             ctypes.POINTER(c_void_p), ctypes.POINTER(c_uint)]
    x.XFree.argtypes = x.XFlush.argtypes = x.XCloseDisplay.argtypes = [c_void_p]
    return x


class _Event(ctypes.Structure):
    _fields_ = [("type", c_int), ("serial", c_ulong), ("send_event", c_int), ("display", c_void_p), ("window", c_ulong),
                ("message_type", c_ulong), ("format", c_int), ("data", c_long * 5), ("pad", c_long * 24)]


def _owner():
    """The window of whatever on this desktop takes tray icons of the older kind in (0: nothing does)."""
    try:
        x = _xlib()
        d = x.XOpenDisplay(None)
        if not d:
            return 0
        owner = x.XGetSelectionOwner(d, x.XInternAtom(d, b"_NET_SYSTEM_TRAY_S0", 0))
        x.XCloseDisplay(d)
        return int(owner)
    except Exception:
        return 0


MARK = os.path.join(os.path.expanduser("~"), ".cache", "vml", "owntray.trying")


def wanted(asked=False):
    """Only when asked for: by the program (the word own in Tray's last argument) or by name in the environment
    (VML_TRAY=own), on Linux through X11, with a panel that takes such icons in.
    And never after an attempt the desktop did not survive: a note is left before the icon goes to the panel and
    taken away once it has been there a while, so a note still there at the next start means the desktop went
    down with it, and the modern icon is used from then on (delete the note to try again)."""
    how = (os.environ.get("VML_TRAY") or "").lower()
    if not (asked or how == "own") or how == "panel":
        return False
    if not sys.platform.startswith("linux") or QApplication.platformName() != "xcb":
        return False
    if os.path.exists(MARK):
        return False
    return bool(_owner())


class OwnTray(QWidget):
    """The icon. click: "menu" (a click of either button opens the menu) or "open" (the left button tells the
    program, as a modern icon's click does; the right one opens the menu)."""

    def __init__(self, icon, menu, on_open, click="open", white=False):
        super().__init__(None, Qt.FramelessWindowHint | Qt.BypassWindowManagerHint)
        # An ordinary, solid window, and it must stay one. A see-through one (WA_TranslucentBackground) has a
        # different kind of X11 window underneath, and GNOME's panel, taking that in, gets an X error it treats
        # as fatal: the whole desktop session ends, and again at each login while the program starts with it.
        # (29 Dec 2026, Ubuntu 24.04: proved on a second machine, solid 22 and 24 fine, see-through fatal.)
        self.setAttribute(Qt.WA_NativeWindow)
        self.setFixedSize(22, 22)
        self._ground = QColor(os.environ.get("VML_TRAY_GROUND") or "#131313")       # (the panel's own colour)
        self._icon, self._white, self._menu, self._on_open, self._click = icon, white, menu, on_open, click
        self._watch = QTimer(self)
        self._watch.setInterval(150)
        self._watch.timeout.connect(self._still_wanted)
        self._shown_at = self._closed_at = self._moved_at = 0.0
        self._was_active, self._last_pos, self._front = False, None, None

    # ---- getting into the panel
    def dock(self):
        try:
            x = _xlib()
            d = x.XOpenDisplay(None)
            if not d:
                return False
            owner = x.XGetSelectionOwner(d, x.XInternAtom(d, b"_NET_SYSTEM_TRAY_S0", 0))
            if not owner:
                x.XCloseDisplay(d)
                return False
            wid = int(self.winId())
            handle = self.windowHandle()
            if self.testAttribute(Qt.WA_TranslucentBackground) or (handle is not None and handle.format().alphaBufferSize() > 0):
                x.XCloseDisplay(d)
                return False                                  # (see-through after all: never to the panel)
            try:                                              # the note (see wanted): gone again in ten seconds
                os.makedirs(os.path.dirname(MARK), exist_ok=True)
                with open(MARK, "w") as f:
                    f.write(time.strftime("%Y-%m-%d %H:%M:%S") + " " + (sys.argv[0] or "") + "\n")
                QTimer.singleShot(10000, lambda: os.path.exists(MARK) and os.remove(MARK))
            except OSError:
                x.XCloseDisplay(d)
                return False
            info = x.XInternAtom(d, b"_XEMBED_INFO", 0)
            data = (c_long * 2)(0, 1)                         # (version 0; to be shown)
            x.XChangeProperty(d, wid, info, info, 32, 0, ctypes.byref(data), 2)
            ev = _Event()
            ev.type, ev.send_event, ev.display, ev.window, ev.format = 33, 1, d, owner, 32
            ev.message_type = x.XInternAtom(d, b"_NET_SYSTEM_TRAY_OPCODE", 0)
            ev.data[0], ev.data[1], ev.data[2] = 0, 0, wid    # (now; "take this window in"; the window)
            x.XSendEvent(d, owner, 0, 0, ctypes.byref(ev))
            x.XFlush(d)
            x.XCloseDisplay(d)
            self.show()
            return True
        except Exception:
            return False

    def taken_in(self):
        """Has the panel made the icon part of itself? (Its window then sits inside one of the panel's.)"""
        try:
            x = _xlib()
            d = x.XOpenDisplay(None)
            root, parent, kids, n = c_ulong(), c_ulong(), c_void_p(), c_uint()
            ok = x.XQueryTree(d, int(self.winId()), ctypes.byref(root), ctypes.byref(parent), ctypes.byref(kids), ctypes.byref(n))
            if kids:
                x.XFree(kids)
            x.XCloseDisplay(d)
            return bool(ok) and parent.value not in (0, root.value)
        except Exception:
            return False

    # ---- what a QSystemTrayIcon is asked for, so that either can stand in the same place
    def setIcon(self, icon, white=None):
        self._icon = icon
        if white is not None:
            self._white = white
        self.update()

    def setContextMenu(self, menu):
        self._menu = menu

    def contextMenu(self):
        return self._menu

    def showMessage(self, title, text, *rest):
        try:
            import shutil
            import subprocess
            if shutil.which("notify-send"):
                subprocess.Popen(["notify-send", str(title), str(text)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass

    # ---- the icon itself
    def paintEvent(self, e):
        p = QPainter(self)
        p.fillRect(self.rect(), self._ground)
        side = min(self.width(), self.height())
        k = self.devicePixelRatioF()
        pm = self._icon.pixmap(int(side * k), int(side * k))
        if pm.isNull():
            return
        if self._white:                                      # (a symbolic icon is a shape: drawn light, for a dark panel)
            tint = QPixmap(pm.size())
            tint.fill(Qt.transparent)
            q = QPainter(tint)
            q.drawPixmap(0, 0, pm)
            q.setCompositionMode(QPainter.CompositionMode_SourceIn)
            q.fillRect(tint.rect(), QColor("#F2F2F2"))
            q.end()
            pm = tint
        pm.setDevicePixelRatio(k)
        # (a symbolic icon keeps a margin inside its square, so drawn as it comes it looks small beside the panel's
        # own: drawn a third larger, its shape fills the space and only the empty margin falls outside)
        big = round(side * 1.34) if self._white else side
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.drawPixmap((self.width() - big) // 2, (self.height() - big) // 2, big, big, pm)

    def mousePressEvent(self, e):
        if e.button() == Qt.RightButton or (e.button() == Qt.LeftButton and self._click == "menu"):
            self.show_menu()
        elif self._on_open:
            self._on_open()

    # ---- its menu. A menu stays open until something is picked, Escape, or a click somewhere else: what menus do
    # everywhere. Seeing that click is the hard part: through X11 a program is told nothing of a click on another
    # program's window, nor even that the pointer has left (measured, Ubuntu 24.04: the pointer's place simply
    # stops changing). What it is told is that it no longer has the keyboard. So the menu is given a window that
    # does have it (a dot, under the menu's corner, asked to the front the way a taskbar asks), and when that
    # window loses it the menu closes. It also gives the menu its keys: arrows, Enter, Escape.
    def show_menu(self):
        if self._menu is None:
            return
        if self._menu.isVisible():
            self._close()
            return
        if time.time() - self._closed_at < 0.4:               # (this same click just closed it: it stays closed)
            return
        at = self.mapToGlobal(QPoint(0, self.height())) + QPoint(-12, 4)
        if self._front is None:
            self._front = QWidget(None, Qt.Tool | Qt.FramelessWindowHint)
            self._front.setFixedSize(2, 2)
            self._front.setStyleSheet("background: %s;" % self._ground.name())
        self._front.move(at + QPoint(24, 24))
        self._front.show()
        try:
            from .engine import _x11_to_front
            _x11_to_front(self._front)
        except Exception:
            pass
        self._shown_at, self._was_active, self._last_pos = time.time(), False, None
        self._moved_at = self._shown_at
        QTimer.singleShot(120, lambda at=at: self._open(at))

    def _open(self, at):
        if self._menu is None:
            return
        self._menu.popup(at)
        self._note("opened")
        self._watch.start()

    def _note(self, what):                                    # (VML_TRAY_LOG=file: what the menu did and why, for testing)
        f = os.environ.get("VML_TRAY_LOG")
        if f:
            try:
                with open(f, "a") as out:
                    out.write("%s %.1fs %s (had the keyboard: %s)\n" % (time.strftime("%H:%M:%S"), time.time() - self._shown_at, what, self._was_active))
            except OSError:
                pass

    def _close(self):
        for m in [w for w in QApplication.topLevelWidgets() if isinstance(w, QMenu) and w.isVisible()]:
            m.hide()
        self._watch.stop()
        self._closed_at = time.time()
        if self._front is not None:
            self._front.hide()

    def _still_wanted(self):
        from PySide6.QtGui import QCursor, QGuiApplication
        if not any(isinstance(w, QMenu) and w.isVisible() for w in QApplication.topLevelWidgets()):
            self._watch.stop()                                # (something was picked, or Escape)
            self._note("closed: picked or Escape")
            if self._front is not None:
                self._front.hide()
            return
        now = time.time()
        if QGuiApplication.applicationState() == Qt.ApplicationActive:
            self._was_active = True
        elif self._was_active:
            self._note("closed: the keyboard went elsewhere")
            return self._close()                              # the keyboard has gone elsewhere: a click outside
        pos = QCursor.pos()
        if pos != self._last_pos:
            self._last_pos, self._moved_at = pos, now
        # (never given the keyboard, so a click outside cannot be seen: closed once left alone for a while)
        if not self._was_active and now - self._shown_at > 2 and now - self._moved_at > 8:
            self._note("closed: left alone")
            self._close()
