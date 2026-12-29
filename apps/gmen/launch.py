"""gmen as a program of its own. Several hats in one exe:
    gmen                  the tray menu and its window (the Visualised runtime, running Gmen.vml beside it)
    gmen --agent [args]   the part that answers an assistant. It runs only while the person has switched that on in
                          gmen's window, which starts it and stops it; nothing is installed to run by itself
    gmen --console        the full console (TopCat's window, looking at gmen's own agent): every request as a row,
                          a command's output, and pause, kill and delete for what is still running
    gmen --ask TEXT       one yes/no question on this screen (exit 0: yes; 1: no, closed, or a minute went by): how
                          an item marked to ask first gets the person's own yes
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


def place(key, command):
    import shutil
    import subprocess
    import time
    env = dict(os.environ)
    if env.get("XDG_SESSION_TYPE") == "wayland":             # (through the X11 layer, where a window can be placed)
        for name, value in (("GDK_BACKEND", "x11"), ("QT_QPA_PLATFORM", "xcb"), ("MOZ_ENABLE_WAYLAND", "0"),
                            ("SDL_VIDEODRIVER", "x11"), ("ELECTRON_OZONE_PLATFORM_HINT", "x11")):
            env.setdefault(name, value)
    able = os.name != "nt" and env.get("DISPLAY") and shutil.which("wmctrl") and shutil.which("xdotool")
    before = _windows() if able else {}
    child = subprocess.Popen(command, shell=True, env=env, start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if not able:
        return 0
    mine, began = {}, time.time()                            # window id -> {slot, at (where it last was), still (polls unmoved)}
    while True:
        time.sleep(0.5 if not mine else 1.5)
        now = _windows()
        for win, pid in now.items():
            if win in before or win in mine or _session(pid) != child.pid:
                continue
            at = _where(win)
            if not at:
                continue
            slots = [s for s in _places().get(key, []) if isinstance(s, list) and len(s) == 4]
            others = [_where(w) for w in now if w != win]
            free = next((n for n, s in enumerate(slots)
                         if not any(o and abs(o[0] - s[0]) <= NEAR and abs(o[1] - s[1]) <= NEAR for o in others)), None)
            if free is not None:                              # a place from before, with nothing in it: there
                x, y, w, h = slots[free]
                _out("xdotool", "windowsize", str(int(win, 16)), str(w), str(h))
                _out("xdotool", "windowmove", str(int(win, 16)), str(x), str(y))
                at = _where(win) or at
            elif len(slots) < SLOTS:
                free = len(slots)
            mine[win] = {"slot": free, "at": at, "still": 0}
        for win in list(mine):
            if win not in now:                                # closed: its place stays in the history
                del mine[win]
                continue
            m, at = mine[win], _where(win)
            if not at or m["slot"] is None:
                continue
            m["still"] = m["still"] + 1 if at == m["at"] else 0
            m["at"] = at
            if m["still"] == 1:                               # (it has stopped where it is: kept)
                def put(all_, slot=m["slot"], at=at):
                    slots = [s for s in all_.get(key, []) if isinstance(s, list) and len(s) == 4]
                    while len(slots) <= slot:
                        slots.append(at)
                    slots[slot] = at
                    all_[key] = slots[:SLOTS]
                _places(put)
        if not mine and (child.poll() is not None or time.time() - began > 30) and time.time() - began > 8:
            return 0                                          # nothing of ours on the screen (any more)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--place"] and len(sys.argv) >= 4:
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
    from vml.__main__ import main
    main()
