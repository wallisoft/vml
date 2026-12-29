#!/usr/bin/env python3
"""gmen's worker for the apps' API (apps/gmen/api.vml): menus written for assistants, and the open windows.

A menu is ~/.config/gmen/agents/NAME.menu, one item per line:
    Label = command            the assistant may start this
    ? Label = command          it may ask to; it runs only with your yes (TopCat's "ask" level)
    # anything                 a note
Your own gmen menu is never reachable from here: only the files in that folder are."""
import json, os, re, shlex, shutil, subprocess, sys
from pathlib import Path

DIR = Path(os.environ.get("GMEN_AGENT_MENUS") or Path.home() / ".config" / "gmen" / "agents")
# Who is asking (TopCat sets this). A caller named "agent:NAME" holds an assistant's own key and gets NAME's menu and
# no other; anyone else is the machine's owner, who may look at any of them.
CALLER = os.environ.get("VML_API_CALLER", "")
AGENT = CALLER[6:].lower() if CALLER.startswith("agent:") else None


def mine(menu):
    """True if this caller may use that menu; says why not otherwise."""
    if AGENT is None or (menu or "").lower() == AGENT:
        return True
    out({"error": f"Your menu is called {AGENT!r}; that is the only one you can use."})
    return False


HELD = None                                                  # (handle() collects the answer here instead of printing it)


def out(x):
    global HELD
    if HELD is not None:
        HELD.append(x)
    else:
        print(json.dumps(x))


def handle(command, args, yes=False):
    """The same answers without a second program: for gmen's own agent, which has no Python beside it to run this
    file with. command: menus | menu | run | windows; args: {"menu": ..., "item": ...}; yes: the person said yes."""
    global HELD
    HELD = []
    try:
        a = [command]
        if command in ("menu", "run"):
            a.append(str(args.get("menu") or ""))
        if command == "run":
            a.append(str(args.get("item") or ""))
            if yes:
                a.append("--yes")
        main(a)
        return HELD[-1] if HELD else {"error": "nothing was answered"}
    finally:
        HELD = None


def item(name, label):
    """One item of a menu ({label, command, ask}), or None: for the agent to see whether it must ask first."""
    items = read(name) or []
    return next((i for i in items if i["label"].lower() == str(label).strip().lower()), None)


def name_ok(n):
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,40}", n or ""))


def read(menu):
    f = DIR / (menu + ".menu")
    if not name_ok(menu) or not f.is_file():
        return None
    items = []
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        ask = line.startswith("?")
        label, _, cmd = line.lstrip("? ").partition("=")
        if label.strip() and cmd.strip():
            items.append({"label": label.strip(), "command": cmd.strip(), "ask": ask})
    return items


def menus():
    found = []
    for f in sorted(DIR.glob("*.menu")) if DIR.is_dir() else []:
        if AGENT is not None and f.stem.lower() != AGENT:
            continue
        items = read(f.stem) or []
        found.append({"menu": f.stem, "items": len(items), "ask_first": sum(1 for i in items if i["ask"])})
    out({"menus": found, "folder": str(DIR)})


def menu(name):
    if not mine(name):
        return
    items = read(name)
    if items is None:
        return out({"error": f"There is no menu called {name!r} for assistants on this machine."})
    out({"menu": name, "items": [{"label": i["label"], "ask_first": i["ask"]} for i in items]})


def run(name, label, yes):
    if not mine(name):
        return
    items = read(name)
    if items is None:
        return out({"error": f"There is no menu called {name!r} for assistants on this machine."})
    want = label.strip().lower()
    it = next((i for i in items if i["label"].lower() == want), None)
    if not it:                                                # (said without its group: fine, if only one is called that)
        short = [i for i in items if i["label"].rpartition(">")[2].strip().lower() == want]
        it = short[0] if len(short) == 1 else None
    if not it:
        return out({"error": f"{label!r} is not on the {name} menu.", "on_it": [i["label"] for i in items]})
    if it["ask"] and not yes:
        return out({"error": f"{it['label']!r} is marked to ask first: use run-ask, which waits for the person's yes."})
    env = dict(os.environ)
    more = {}
    placed = re.match(r"place\s+(.+)$", it["command"])
    me = []
    try:
        me = json.loads(os.environ.get("GMEN_SHOW") or "[]")   # (how gmen starts itself: the launcher says)
    except ValueError:
        pass
    if placed and me:                                         # its windows go where they were last: gmen's own --place
        key = ">".join(p.strip() for p in it["label"].split(">"))
        argv = [str(x) for x in me] + ["--place", key, placed.group(1)]
        if os.name == "nt":
            more["creationflags"] = 0x00000200 | 0x00000008
            quiet = subprocess.STARTUPINFO()                  # (no busy pointer for the helper: it shows no window)
            quiet.dwFlags |= 0x00000080                       # STARTF_FORCEOFFFEEDBACK
            more["startupinfo"] = quiet
        else:
            more["start_new_session"] = True
    elif os.name == "nt":                                     # (its own window group, so it outlives whoever asked)
        if placed:
            it = {**it, "command": placed.group(1)}
        argv = it["command"]                                  # (as written, straight to Windows: split and joined
        more["creationflags"] = 0x00000200 | 0x00000008        # CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
        #                                                       again, its quotes and backslashes change)
    else:
        if placed:
            it = {**it, "command": placed.group(1)}
        argv = shlex.split(it["command"])
    if os.name != "nt":
        uid = os.getuid()
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
        env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
        if "WAYLAND_DISPLAY" not in env and Path(env["XDG_RUNTIME_DIR"], "wayland-0").exists():
            env["WAYLAND_DISPLAY"] = "wayland-0"
        env.setdefault("DISPLAY", ":0")
        more["start_new_session"] = True
    try:
        p = subprocess.Popen(argv, cwd=str(Path.home()), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, **more)
    except (OSError, ValueError) as e:
        return out({"error": f"{it['label']!r} did not start: {e}"})
    out({"ok": True, "started": it["label"], "pid": p.pid})


def windows():
    if os.name == "nt":
        return out({"error": "The windows cannot be listed on Windows yet."})
    if not shutil.which("wmctrl"):
        return out({"error": "wmctrl is not installed, so the windows cannot be listed."})
    env = dict(os.environ); env.setdefault("DISPLAY", ":0")
    r = subprocess.run(["wmctrl", "-l", "-G", "-p"], capture_output=True, text=True, env=env)
    wins = []
    for line in r.stdout.splitlines():
        p = line.split(None, 8)
        if len(p) >= 9:
            wins.append({"id": p[0], "desktop": int(p[1]), "pid": int(p[2]), "x": int(p[3]), "y": int(p[4]), "width": int(p[5]), "height": int(p[6]), "title": p[8]})
    wayland = (os.environ.get("XDG_SESSION_TYPE") == "wayland") or Path(f"/run/user/{os.getuid()}/wayland-0").exists()
    out({"windows": wins, "note": "This desk runs Wayland: only older X11 apps show here, and windows cannot be placed from outside." if wayland else ""})


def main(a):
    if not a:
        return out({"error": "Ask for menus, menu, run or windows."})
    c = a[0]
    if c == "menus": menus()
    elif c == "menu" and len(a) >= 2: menu(a[1])
    elif c == "run" and len(a) >= 3: run(a[1], a[2], "--yes" in a[3:])
    elif c == "windows": windows()
    else: out({"error": "Ask for menus, menu NAME, run NAME ITEM or windows."})


if __name__ == "__main__":
    main(sys.argv[1:])
