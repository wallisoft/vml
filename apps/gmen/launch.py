"""gmen as a program of its own. Three hats in one exe:
    gmen                  the tray menu and its window (the Visualised runtime, running Gmen.vml beside it)
    gmen --agent [args]   the part that answers an assistant. It runs only while the person has switched that on in
                          gmen's window, which starts it and stops it; nothing is installed to run by itself
    gmen --console        the full console (TopCat's window, looking at gmen's own agent): every request as a row,
                          a command's output, and pause, kill and delete for what is still running
    gmen --ask TEXT       one yes/no question on this screen (exit 0: yes; 1: no, closed, or a minute went by): how
                          an item marked to ask first gets the person's own yes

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


if __name__ == "__main__":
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
