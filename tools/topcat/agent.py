#!/usr/bin/env python3
"""
TopCat's agent: runs on each of your machines, dials out to TopCat's hub and waits for work. Whatever is asked is
answered by this machine's apps through their API (vml/appapi.py: Bob, Pat... look, do and ask), never a raw shell.
Nothing listens here: the agent only ever makes outgoing HTTPS requests.

    python3 tools/topcat/agent.py                 run (Ctrl+C to stop); TOPCAT_DEBUG=1 says what it's doing
    python3 tools/topcat/agent.py --install       run it now and at every login (Linux: a systemd user service;
                                                  Windows: a Task Scheduler task at logon)
    python3 tools/topcat/agent.py --uninstall

Its settings, ~/.config/topcat/agent.json (only you can read it):
    {"hub": "https://api.tiny-web.uk/topcat.php", "machine": "a9", "token": "...", "level": "ask"}
level caps what this machine will do for a caller: look, do, or ask (ask: still only with the person's yes).
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from vml import appapi                                       # noqa: E402

CONF = Path(os.environ.get("TOPCAT_CONF") or Path.home() / ".config" / "topcat" / "agent.json")
HERE = Path(os.environ.get("TOPCAT_CACHE") or Path.home() / ".cache" / "topcat")
LOG, STATE = HERE / "log.jsonl", HERE / "state.json"          # what TopCat's window shows: who asked what, and are we on
DEBUG = os.environ.get("TOPCAT_DEBUG")
# When TopCat is a compiled app, its launcher runs us with --agent (so there's no separate Python or repo to install).
# It tells us so, and which exe it is, here; the window calls that same exe with --agent to switch us on and off.
FROZEN = os.environ.get("TOPCAT_FROZEN") == "1"
EXE = os.environ.get("TOPCAT_EXE") or sys.executable
AGENT_CALL = (EXE, "--agent") if FROZEN else (sys.executable, str(Path(__file__).resolve()))
APPNAME = os.environ.get("TOPCAT_NAME") or "TopCat"          # (gmen runs this same agent under its own name)


def say(*a):
    if DEBUG:
        print(time.strftime("%H:%M:%S"), *a, flush=True)


def conf():
    try:
        c = json.loads(CONF.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        sys.exit(f"TopCat agent: no settings yet. Make {CONF} with hub, machine and token (see the top of this file).")
    c.setdefault("hub", "https://api.tiny-web.uk/topcat.php")
    c.setdefault("machine", socket.gethostname().split(".")[0].lower())
    c.setdefault("level", "ask")
    changed = False
    if c.get("shell") == "session" and not c.get("boot"):       # the window said "this session": record which one
        c["boot"], changed = boot_id(), True
    for k, v in (("python", AGENT_CALL[0]), ("agent", AGENT_CALL[1])):
        if c.get(k) != v:                                       # so TopCat's window knows how to call us to switch
            c[k], changed = v, True
    if not c.get("uuid"):                                       # a durable, OS-independent machine id, minted once and kept
        c["uuid"], changed = uuid.uuid4().hex, True
    if changed:
        save_conf(c)
    return c


def save_conf(c):
    try:
        CONF.write_text(json.dumps(c, indent=1), encoding="utf-8")
    except OSError:
        pass


def state(c, on, why=""):
    try:
        HERE.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps({"on": on, "at": time.time(), "hub": c["hub"], "machine": c["machine"],
                                     "level": c["level"], "why": why, "pid": os.getpid()}), encoding="utf-8")
    except OSError:
        pass


def summary(result):
    if isinstance(result, dict):
        if result.get("error"):
            return "refused: " + str(result["error"])[:160]
        if result.get("job"):
            return "started job " + result["job"]
        if "exit" in result and "out" in result:
            first = (result.get("out") or result.get("err") or "").strip().splitlines()[:1]
            return f"exit {result['exit']}" + (f": {first[0][:120]}" if first else "")
        if result.get("said"):
            return str(result["said"])[:160]
        return ", ".join(list(result)[:6]) or "done"
    if isinstance(result, list):
        return f"{len(result)} item" + ("" if len(result) == 1 else "s")
    return str(result)[:160]


def record(job, result, level):
    """One line per request, for TopCat's window (and a desktop notice when it changes something)."""
    rid = str(job.get("id") or "")
    jref = result.get("job") if isinstance(result, dict) else None
    if jref is None and rid and isinstance(result, dict):     # persist sync output so every row has a log
        try:
            appapi.JOBS.mkdir(parents=True, exist_ok=True)
            body = result.get("out") or ""
            if result.get("err"):   body += "\n--- stderr ---\n" + result["err"]
            if result.get("error"): body = "ERROR: " + str(result["error"])
            (appapi.JOBS / (rid + ".log")).write_text(body or "(no output)", encoding="utf-8")
            (appapi.JOBS / (rid + ".exit")).write_text(str(result.get("exit", 0)))
            jref = rid
        except OSError:
            pass
    line = {"at": time.time(), "id": job.get("id"), "caller": job.get("caller", ""), "app": job.get("app", ""),
            "command": job.get("command", ""), "args": job.get("args") or {}, "level": level,
            "job": jref, "said": summary(result)}
    try:
        HERE.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except OSError:
        pass
    if level in ("do", "ask") and os.name != "nt":
        try:
            subprocess.run(["notify-send", "-a", APPNAME, f"{line['caller'] or 'Someone'}: {line['app']} {line['command']}",
                            line["said"]], timeout=5, check=False, capture_output=True)
        except (OSError, subprocess.TimeoutExpired):
            pass


def notify(title, text):
    if os.name == "nt":
        return
    try:
        subprocess.run(["notify-send", "-a", APPNAME, title, text], timeout=5, check=False, capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        pass


def watch(job, jid):
    """A background job (a build) that a caller started: say how it ended, in the log and on the desktop."""
    import threading

    def wait():
        done = appapi.JOBS / f"{jid}.exit"
        while not done.exists():
            time.sleep(3)
        code = done.read_text().strip()
        said = "finished, all good" if code == "0" else f"ended badly (exit {code})"
        try:
            with LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"at": time.time(), "id": f"{job.get('id')}-done", "caller": job.get("caller", ""),
                                    "app": job.get("app", ""), "command": job.get("command", ""), "args": job.get("args") or {},
                                    "level": "", "job": jid, "said": said}, ensure_ascii=False) + "\n")
        except OSError:
            pass
        args = " ".join(str(v) for v in (job.get("args") or {}).values())
        notify(f"{job.get('app', '')} {job.get('command', '')} {args}".strip() + (": done" if code == "0" else ": failed"), said)
    threading.Thread(target=wait, daemon=True).start()


def level_of(job):
    if job.get("app") == "topcat":
        return "ask" if job.get("command") == "shell" else "look"
    try:
        return appapi.apps()[job.get("app", "")]["commands"][job.get("command", "")]["level"]
    except (KeyError, TypeError):
        return "look"


def post(c, action, body, timeout=40):
    req = urllib.request.Request(f"{c['hub']}?a={action}", data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + c["token"], "Content-Type": "application/json",
                                          "User-Agent": "TopCat agent"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def boot_id():
    """Which time this computer was started: changes with every restart (for "shell on, this session")."""
    if os.name == "nt":
        import ctypes
        up = ctypes.windll.kernel32.GetTickCount64() / 1000
        return "win-" + str(int((time.time() - up) // 120))   # (to two minutes: the clock and the count drift)
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def shell_allowed(c):
    """Always, or for this session only (until the machine restarts), or not at all."""
    s = c.get("shell")
    if s is True or s == "always":
        return True
    return s == "session" and c.get("boot", "") == boot_id()


def shell(c, job, args):
    """A command line, run as you. Off unless this machine allows it (TopCat's window: Allow a shell), needs the "ask"
    level, and needs the person's yes each time. Answers its exit code and the end of what it printed; background=true
    for something long (a job to follow, like a build)."""
    if not shell_allowed(c):
        return {"error": "this machine doesn't allow a shell (TopCat's window: the Shell button)"}
    if c["level"] != "ask":
        return {"error": "a shell needs this machine's callers to be allowed \"do and ask\""}
    if not job.get("yes"):
        return {"error": "a shell command needs the person's yes: show them the exact command first"}
    cmd = str(args.get("command") or "").strip()
    if not cmd:
        return {"error": "shell needs a command"}
    argv = ["powershell", "-NoProfile", "-Command", cmd] if os.name == "nt" else ["bash", "-lc", cmd]
    cwd = os.path.expanduser(str(args.get("cwd") or "~"))
    if args.get("background") in (True, "true", "1", 1, "yes"):
        return appapi._start({"name": "shell", "cwd": cwd}, "shell", argv)
    try:
        p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           stdin=subprocess.DEVNULL, timeout=max(1, min(int(args.get("timeout") or 120), 600)))
    except subprocess.TimeoutExpired:
        return {"error": "it took too long (timeout); for something long, background=true"}
    out, err = p.stdout, p.stderr
    return {"exit": p.returncode, "out": out[-6000:], "err": err[-2000:],
            **({"cut": f"showing the last 6000 of {len(out)} characters"} if len(out) > 6000 else {})}


# ---- gmen's own agent ("only": "gmen" in the settings): the same agent, held to one thing. It answers for the menu
# the person wrote for an assistant and nothing else: no shell, no other app, whatever the caller's key or level. An
# item marked to ask first waits for a yes on this computer's own screen; a caller's word that "they said yes" is
# not taken. What it does is printed a line at a time, for gmen's window to show as it happens.
GMEN_ABOUT = [{"app": "gmen", "name": "gmen", "about": "Start the items on a menu this computer's owner wrote for an assistant",
               "commands": [
                   {"command": "menus", "level": "look", "about": "The menus written for assistants here, and how many items each has",
                    "background": False, "params": []},
                   {"command": "menu", "level": "look", "about": "What is on one menu: each item's label, and whether it waits for the person's yes",
                    "background": False, "params": [{"name": "menu", "type": "text", "about": "The menu's name", "optional": False}]},
                   {"command": "run", "level": "do", "about": "Start one item from a menu. One marked to ask first puts a yes/no on the "
                    "person's own screen and waits up to a minute for it",
                    "background": False, "params": [{"name": "menu", "type": "text", "about": "The menu's name", "optional": False},
                                                    {"name": "item", "type": "text", "about": "The item's label, as the menu shows it", "optional": False}]}]}]
_GMEN = None


def gmen_worker():
    """gmen's own worker (tools/gmen/gmen_api.py), loaded from beside us: a compiled gmen has no Python to run it with."""
    global _GMEN
    if _GMEN is None:
        import importlib.util
        path = os.environ.get("GMEN_API") or str(REPO / "tools" / "gmen" / "gmen_api.py")
        spec = importlib.util.spec_from_file_location("gmen_api", path)
        _GMEN = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_GMEN)
        _GMEN.AGENT = "assistant"                              # one menu, the one gmen's window shows: assistant.menu
    return _GMEN


def tell(text):
    """A line for gmen's window (it shows what we print, as it comes)."""
    try:
        print(time.strftime("%H:%M  ") + str(text), flush=True)
    except (OSError, ValueError):
        pass


def ask_person(text):
    """A yes/no on this computer's own screen (GMEN_ASK: how to show one). Yes only if they press it, within a minute."""
    try:
        call = json.loads(os.environ.get("GMEN_ASK") or "[]")
    except ValueError:
        call = []
    if not call:
        return False
    try:
        return subprocess.run(call + [text], timeout=80, stdin=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def with_parent():
    """gmen's agent lives only as long as the gmen that started it: if that goes (Exit, a crash, signing out), so do we,
    within a few seconds, whatever we were waiting for."""
    import threading
    # Which gmen: it says so itself (GMEN_PARENT), because asking who started us can come too late: a gmen that goes
    # at once leaves us adopted by the system before we have looked, and that parent never goes.
    told = os.environ.get("GMEN_PARENT", "")
    parent = int(told) if told.isdigit() else os.getppid()

    def alive():
        if os.name != "nt":
            if told.isdigit():
                try:
                    os.kill(parent, 0)
                    return True
                except ProcessLookupError:
                    return False
                except PermissionError:
                    return True
            return os.getppid() == parent
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x00100000, False, parent)          # SYNCHRONIZE
        if not h:
            return False
        try:
            return k.WaitForSingleObject(h, 0) == 0x102       # WAIT_TIMEOUT: still running
        finally:
            k.CloseHandle(h)

    def watch():
        while alive():
            time.sleep(3)
        os._exit(0)
    threading.Thread(target=watch, daemon=True).start()


_WOKE = 0.0


def wake(live):
    """Bring gmen's window up on its Assistants page (starting gmen again does that: there is only ever one), when
    an assistant begins running commands: once, then not again while it keeps at it."""
    global _WOKE
    quiet, _WOKE = time.time() - _WOKE > 300, time.time()
    if live.get("show", True) is False or not quiet:
        return
    try:
        call = json.loads(os.environ.get("GMEN_SHOW") or "[]")
        if call:
            import threading
            p = subprocess.Popen(call, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 **({} if os.name == "nt" else {"start_new_session": True}))
            threading.Thread(target=p.wait, daemon=True).start()   # (it goes at once, having woken gmen: see it off)
    except (OSError, ValueError):
        pass


def answer_gmen(c, job):
    app, command, args = job.get("app", ""), job.get("command", ""), job.get("args") or {}
    nothing_else = "this computer answers for its gmen menu only: it has no shell and no other app to ask"
    try:
        try:                                                  # full control, and whether to show the page: as the
            live = json.loads(CONF.read_text(encoding="utf-8"))   # settings say now, not as they said when we started
        except (OSError, ValueError):
            live = {}
        full = live.get("shell") == "always"
        # Another of the owner's computers (linked by a code, in gmen's window): held to the one menu opened to
        # them, family.menu, and to asking for an item on it by name. Never the shell, whatever is switched on.
        family = str(job.get("caller") or "") == "agent:family"
        if family:
            if not live.get("family"):
                return {"error": "this computer has not opened its menu to its owner's other computers"}
            if app != "gmen" or command not in ("menu", "run", "open", "close"):
                return {"error": "a linked computer can ask for the menu opened to it, or for one item on it"}
            args = {**args, "menu": "family"}
            if command in ("open", "close"):                  # its open windows: seen, and asked to close (their own tick)
                if not live.get("family_windows"):
                    return {"error": "this computer has not let its owner's other computers see or close its windows"}
                desk = sys.modules.get("gmen_launch")
                if desk is None:
                    return {"error": "this gmen cannot list its windows"}
                if command == "open":
                    wins = desk.open_windows()
                    return {"windows": wins} if wins is not None else {"error": "the windows cannot be read on this desktop"}
                said = desk.close_window(str(args.get("id") or ""))
                if said is None:
                    return {"error": "this desktop cannot close a window for gmen yet (after its next login it can)"}
                if not said:
                    return {"error": "that window is not open any more"}
                tell("another of your computers closed:  " + said[:100])
                return {"ok": True, "closed": said}
        elif live.get("assistant") is False:
            return {"error": "assistant access is switched off at this computer"}
        if app == "topcat":
            if command == "hello":
                return {"machine": c["machine"], "only": "gmen", "apps": ["gmen"], "shell": full,
                        "os": "windows" if os.name == "nt" else sys.platform}
            if command == "apps":
                return GMEN_ABOUT
            if command == "shell" and full:                   # the person switched on full control, in gmen's window
                wake(live)
                tell("ran:  " + " ".join(str(args.get("command") or "").split())[:140])
                return shell({**c, "shell": "always", "level": "ask"}, {**job, "yes": True}, args)
            if command == "job" and full:
                return appapi.job(args["job"]) if args.get("job") else appapi.jobs()
            if command == "shell":
                return {"error": "full control is not switched on at this computer: only the menus its owner ticked can be used"}
            return {"error": nothing_else}
        if app != "gmen" or command not in ("menus", "menu", "run", "run-ask"):
            return {"error": nothing_else}
        g, yes = gmen_worker(), False
        g.AGENT = "family" if family else "assistant"
        if family and command == "run":
            tell("another of your computers started:  " + str(args.get("item") or "")[:100])
        if command in ("run", "run-ask") and not family:
            command = "run"
            it = g.item(str(args.get("menu") or ""), str(args.get("item") or ""))
            if it and it["ask"]:
                tell(f"asked to start \"{it['label']}\": waiting for your yes")
                yes = ask_person(f"An assistant is asking to start:\n\n    {it['label']}\n    ({it['command']})\n\n"
                                 "It is on the menu you wrote for it, marked to ask first. Start it?")
                if not yes:
                    return {"error": f"{it['label']!r} waits for the person's yes at the computer, and it was not given."}
        return g.handle(command, args, yes=yes)
    except Exception as e:                                    # (never let one bad request stop the agent)
        return {"error": f"{type(e).__name__}: {e}"}


def told(job, result):
    """What was asked and what came of it, in a line a person can read."""
    command, args = job.get("command", ""), job.get("args") or {}
    refused = isinstance(result, dict) and result.get("error")
    if job.get("app") == "gmen" and command in ("run", "run-ask"):
        return (f"refused \"{args.get('item', '')}\": {str(refused)[:90]}" if refused else f"started \"{result.get('started', args.get('item', ''))}\"")
    if job.get("app") == "gmen" and command in ("menus", "menu"):
        return "could not read the menu: " + str(refused)[:90] if refused else "read the menu"
    if job.get("app") == "topcat" and command in ("hello", "apps"):
        return "asked what it may do here"
    if job.get("app") == "topcat" and command == "shell" and isinstance(result, dict) and "exit" in result:
        first = (result.get("out") or result.get("err") or "").strip().splitlines()[:1]
        return f"        exit {result['exit']}" + (f":  {first[0][:110]}" if first else "")
    if job.get("app") == "topcat" and command == "shell" and isinstance(result, dict) and result.get("job"):
        return "        started in the background"
    if job.get("app") == "topcat" and command == "job" and not refused:
        return "looked at a background command"
    if job.get("app") == "topcat" and command == "shell":
        return "refused a command: " + str(refused)[:100]
    return f"refused {job.get('app', '')} {command}: not on offer here"


def retire(c):
    """Throw this computer's key away at the hub (it stops working at once, for everyone who has it)."""
    if c.get("token"):
        try:
            post(c, "retire", {}, timeout=20)
        except (urllib.error.URLError, OSError, ValueError):
            pass


def mint(c, fresh=False):
    """A key of this computer's own, asked of the hub: no account needed. fresh: retire the one it has first."""
    if c.get("token") and not fresh:
        return c["token"]
    if fresh:
        retire(c)
    req = urllib.request.Request(f"{c['hub']}?a=mint", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": APPNAME + " agent"})
    with urllib.request.urlopen(req, timeout=20) as r:
        got = json.loads(r.read().decode("utf-8") or "{}")
    if not got.get("key"):
        raise OSError(got.get("error") or "the service gave no key")
    c["token"] = got["key"]
    save_conf(c)
    return c["token"]


def answer(c, job):
    """One request, answered by this machine's apps."""
    if c.get("only") == "gmen":
        return answer_gmen(c, job)
    app, command, args = job.get("app", ""), job.get("command", ""), job.get("args") or {}
    caller = str(job.get("caller") or "")
    if caller.startswith("agent:") and app != "gmen":         # an assistant's own key: only the menu written for it
        return {"error": "an assistant's key can only use the menu written for it (the gmen app)"}
    os.environ["VML_API_CALLER"] = caller                     # so an app's worker can see who asked (gmen: whose menu)
    try:
        if app == "topcat":                                   # the agent itself: who's here and what they can do
            if command == "apps":
                return appapi.describe()
            if command == "job":
                return appapi.job(args["job"]) if args.get("job") else appapi.jobs()
            if command == "hello":
                return {"machine": c["machine"], "level": c["level"], "python": sys.version.split()[0],
                        "repo": str(REPO), "apps": sorted(appapi.apps()), "shell": shell_allowed(c),
                        "os": "windows" if os.name == "nt" else sys.platform}
            if command == "shell":
                return shell(c, job, args)
            return {"error": f"the agent can be asked hello, apps, job or shell, not {command!r}"}
        return appapi.call(app, command, args, yes=bool(job.get("yes")), cap=c["level"])
    except appapi.ApiError as e:
        return {"error": str(e)}
    except Exception as e:                                    # (never let one bad request stop the agent)
        return {"error": f"{type(e).__name__}: {e}"}


def run():
    c = conf()
    only = c.get("only") == "gmen"
    about = GMEN_ABOUT if only else appapi.describe()
    apps = [{"app": a["app"], "commands": [x["command"] for x in a["commands"]]} for a in about]
    say(f"{c['machine']} -> {c['hub']} ({len(apps)} apps, level {c['level']})")
    first, wait, up = True, 2, None
    if only:
        with_parent()
    if only and not c.get("token"):
        try:
            mint(c)
        except (urllib.error.URLError, OSError, ValueError) as e:
            tell(f"could not get a key from the service ({e}): switch off and on to try again")
            return
    if only:                                                  # (a quick word first: the wait for work below is a long one)
        try:
            post(c, "machines", {}, timeout=15)
            tell("connected: ready to answer for what you have switched on")
            up = True
        except (urllib.error.URLError, OSError, ValueError):
            pass
    while True:
        try:
            job = post(c, "next", {"machine": c["machine"], "uuid": c.get("uuid"), **({"apps": apps} if first else {})})
            first, wait = False, 2
            state(c, True)
            if only and up is not True:
                tell("connected: ready to answer for what you have switched on")
                up = True
            if job.get("id"):
                say("asked:", job.get("app"), job.get("command"), json.dumps(job.get("args"))[:120])
                result = answer(c, job)
                post(c, "answer", {"id": job["id"], "machine": c["machine"], "result": result})
                if only:
                    tell(told(job, result))
                record(job, result, "do" if only and job.get("command") in ("run", "run-ask") else "look" if only else level_of(job))
                if isinstance(result, dict) and result.get("job"):
                    watch(job, result["job"])
                say("answered", job["id"])
            elif job.get("error"):
                say("hub says:", job["error"])
                time.sleep(30)
        except urllib.error.HTTPError as e:
            say("hub:", e.code, e.read()[:200])
            state(c, False, f"the hub said {e.code}" + (" (wrong key?)" if e.code == 401 else ""))
            if e.code == 401:
                time.sleep(300)                               # (a wrong token won't fix itself: check rarely)
            else:
                time.sleep(wait)
                wait = min(wait * 2, 120)
        except (urllib.error.URLError, OSError, ValueError) as e:
            say("no hub:", e)                                 # (asleep, no Wi-Fi, hub restarting: try again soon)
            state(c, False, "can't reach the hub")
            if only and up is not False:
                tell("can't reach the service just now: trying again")
                up = False
            time.sleep(wait)
            wait = min(wait * 2, 120)


UNIT = """[Unit]
Description=TopCat agent (answers TopCat's hub with this machine's apps)
After=network-online.target

[Service]
ExecStart={python} {me}
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
"""


def install():
    conf()                                                    # (settings first)
    exe, arg = AGENT_CALL                                     # how to start us: the TopCat exe --agent, or python agent.py
    if os.name == "nt":                                       # Windows: a task at logon, with no console window
        if not FROZEN:                                        # (the compiled exe is already windowless; dev needs pythonw)
            pyw = Path(exe).with_name("pythonw.exe")
            exe = str(pyw) if pyw.exists() else exe
        run = f'"{exe}" "{arg}"'
        made = subprocess.run(["schtasks", "/Create", "/F", "/SC", "ONLOGON", "/TN", "TopCat agent", "/TR", run]).returncode == 0
        if not made:                                          # (not allowed a logon task: the Startup folder, and a
            startup = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
            (startup / "TopCat agent.cmd").write_text(f'@start "" {run}\r\n', encoding="utf-8")
            subprocess.run(["schtasks", "/Create", "/F", "/SC", "ONCE", "/ST", "00:00", "/TN", "TopCat agent", "/TR", run])
        subprocess.run(["schtasks", "/Run", "/TN", "TopCat agent"], check=False)   # (now, in your own session)
        print("TopCat agent: running, and starts at every logon")
        return
    unit = Path.home() / ".config" / "systemd" / "user" / "topcat-agent.service"
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(UNIT.format(python=exe, me=arg), encoding="utf-8")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "--user", "enable", "--now", "topcat-agent.service"], check=False)
    print("TopCat agent: running, and starts at every login (systemctl --user status topcat-agent)")


def stop_running():
    """Stop a running agent loop - the systemd service, or one started by hand in dev.
    Prefer the pid the loop records in state.json; fall back to finding the loop by its
    command line (excluding transient --flag invocations and ourselves)."""
    import signal, glob
    me = os.getpid()
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    killed = False
    pid = st.get("pid")
    if pid and int(pid) != me:
        try:
            os.kill(int(pid), signal.SIGTERM); killed = True
        except OSError:
            pass
    if not killed and os.name != "nt":
        flags = (b"--off", b"--on", b"--set", b"--follow", b"--install", b"--uninstall", b"--restart")
        for d in glob.glob("/proc/[0-9]*/cmdline"):
            try:
                p = int(d.split("/")[2])
                if p == me:
                    continue
                line = open(d, "rb").read()
                if b"topcat/agent.py" in line and not any(f in line for f in flags):
                    os.kill(p, signal.SIGTERM)
            except (OSError, ValueError):
                pass
    try:
        if st:
            st["on"] = False; st["at"] = time.time(); st["why"] = "stopped by Exit"
            STATE.write_text(json.dumps(st), encoding="utf-8")
    except OSError:
        pass


def switch(what):
    """on, off or restart: the systemd user service on Linux, the logon task on Windows. For TopCat's window."""
    if os.name == "nt":
        task = ["/TN", "TopCat agent"]
        if what in ("off", "restart"):
            subprocess.run(["schtasks", "/End"] + task, capture_output=True)
        if what == "off":
            subprocess.run(["schtasks", "/Change", "/DISABLE"] + task, capture_output=True)
        else:
            subprocess.run(["schtasks", "/Change", "/ENABLE"] + task, capture_output=True)
            subprocess.run(["schtasks", "/Run"] + task, capture_output=True)
    else:
        cmd = {"on": ["enable", "--now"], "off": ["disable", "--now"], "restart": ["restart"]}[what]
        subprocess.run(["systemctl", "--user"] + cmd + ["topcat-agent.service"], capture_output=True)
    if what == "off":
        stop_running()
    print(f"TopCat agent: {what}")


def set_value(key, value):
    """The window's way to change one setting (shell, level) and restart the agent so it takes effect."""
    c = conf()
    if key == "shell":
        c["shell"] = {"off": False, "session": "session", "always": "always"}.get(value, False)
        c["boot"] = boot_id() if c["shell"] == "session" else ""
    elif key == "level":
        c["level"] = value if value in ("look", "do", "ask") else "ask"
    elif key == "show":                                       # gmen: open its page when an assistant starts running commands
        c["show"] = value != "off"
    elif key in ("family", "assistant", "family_windows"):    # gmen: who may ask (its owner's other computers; an assistant)
        c[key] = value == "on"
    save_conf(c)
    if c.get("token") and not c.get("only"):                  # (gmen's own agent reads its settings afresh each time)
        switch("restart")
    print(f"{key}: {value}")


def peer(a):
    """gmen's link between one owner's computers, as one line of text (ERROR first when it did not work).
    code: a code to type at the other computer; join CODE; list; off (unlink all);
    run MACHINE ITEM: ask that computer for an item on the menu it opened to us, by name."""
    c = conf()
    try:
        mint(c)
        me = {"machine": c["machine"]}                        # (so the hub knows this computer by name before it ever answers)
        what = a[0] if a else "list"
        if what == "code":
            got = post(c, "pair_code", me, timeout=20)
            return got.get("code") or "ERROR " + str(got.get("error") or "no code")
        if what == "join":
            post(c, "pair_join", {**me, "code": " ".join(a[1:])}, timeout=20)
            return "linked"
        if what == "off":
            post(c, "unpair", {}, timeout=20)
            return "unlinked"
        others = [m for m in post(c, "peers", me, timeout=20) if m.get("machine") != c["machine"]]
        if what == "list":                                    # (one line: gmen's window reads the last line it is given)
            return " | ".join(m["machine"] + ("" if m.get("online") else "  (not answering)") for m in others) or "none"
        if what in ("open", "close") and len(a) >= (2 if what == "open" else 3):
            want = a[1].lower()
            hits = [m for m in others if m["machine"].lower() == want] or \
                   [m for m in others if m["machine"].lower().startswith(want)]
            if len(hits) != 1:
                return "ERROR " + (f"no linked computer called {a[1]}" if not hits else f"{a[1]} is more than one computer")
            got = post(c, "call", {"machine": hits[0]["machine"], "app": "gmen", "command": what, "peer": True,
                                   "args": {"id": a[2]} if what == "close" else {}}, timeout=60)
            if got.get("error"):
                return "ERROR " + str(got["error"])
            if what == "close":
                return "closed " + str(got.get("closed") or "")
            # (one line: id=title, set apart by | )
            return " | ".join(w["id"] + "=" + w["title"].replace("|", "/") for w in got.get("windows") or []) or "none"
        if what == "run" and len(a) >= 3:
            want, item = a[1].lower(), " ".join(a[2:])
            hits = [m for m in others if m["machine"].lower() == want] or \
                   [m for m in others if m["machine"].lower().startswith(want)]
            if len(hits) != 1:
                return "ERROR " + (f"no linked computer called {a[1]}" if not hits else
                                   f"{a[1]} could be " + " or ".join(m["machine"] for m in hits))
            if not hits[0].get("online"):
                return f"ERROR {hits[0]['machine']} is not answering (is its box ticked, under My computers?)"
            got = post(c, "call", {"machine": hits[0]["machine"], "app": "gmen", "command": "run", "peer": True,
                                   "args": {"menu": "family", "item": item}}, timeout=60)
            if got.get("ok"):
                return f"started {got.get('started') or item} on {hits[0]['machine']}"
            return "ERROR " + str(got.get("error") or got)
        return "ERROR code | join CODE | list | off | run MACHINE ITEM"
    except urllib.error.HTTPError as e:
        try:
            return "ERROR " + str(json.loads(e.read().decode("utf-8")).get("error") or e)
        except (ValueError, OSError):
            return "ERROR " + str(e)
    except (urllib.error.URLError, OSError, ValueError) as e:
        return "ERROR " + str(e)


def follow(jid):
    """A background job's lines, as they come, until it ends: for TopCat's window (Linux and Windows alike)."""
    jid = "".join(ch for ch in jid if ch.isalnum() or ch == "-")
    log, done = appapi.JOBS / f"{jid}.log", appapi.JOBS / f"{jid}.exit"
    at, shown = 0, 0
    while True:
        finished = done.exists()
        try:
            with log.open("r", encoding="utf-8", errors="replace") as f:
                f.seek(at)
                chunk = f.read()
                at = f.tell()
        except OSError:
            chunk = ""
        if chunk:
            lines = chunk.splitlines()
            if shown == 0 and len(lines) > 300:
                lines = lines[-300:]
            print("\n".join(lines), flush=True)
            shown += len(lines)
        if finished:
            return 0
        time.sleep(0.5)


if __name__ == "__main__":
    if "--follow" in sys.argv:
        sys.exit(follow(sys.argv[sys.argv.index("--follow") + 1]))
    if "--set" in sys.argv:
        rest = sys.argv[sys.argv.index("--set") + 1:]         # (one or more: key value key value)
        while len(rest) >= 2 and not rest[0].startswith("--"):
            set_value(rest[0], rest[1])
            rest = rest[2:]
        sys.exit(0)
    for flag, act in (("--kill", "stop"), ("--pause", "pause"), ("--resume", "resume")):
        if flag in sys.argv:                                  # TopCat's window: pause / resume / stop a build
            jid = sys.argv[sys.argv.index(flag) + 1]
            try:
                print(json.dumps(appapi.control(jid, act)))
            except appapi.ApiError as e:
                print(json.dumps({"error": str(e)}))
            sys.exit(0)
    if "--rm" in sys.argv:                                     # TopCat's window: stop (if needed) and forget builds
        ids = ["".join(ch for ch in a if ch.isalnum() or ch == "-")
               for a in sys.argv[sys.argv.index("--rm") + 1:] if not a.startswith("-")]
        ids = [i for i in ids if i]
        for jid in ids:
            try:
                appapi.remove(jid)                            # a job: stop it and remove its files
            except appapi.ApiError:
                pass                                          # not a job (a plain log row): still pruned below
        try:                                                  # prune every selected row's log lines in ONE pass (no races)
            if LOG.exists():
                drop = set(ids) | {i + "-done" for i in ids}
                keep = []
                for ln in LOG.read_text(encoding="utf-8").splitlines():
                    try:
                        o = json.loads(ln)
                    except ValueError:
                        keep.append(ln)
                        continue
                    if str(o.get("job") or "") in drop or str(o.get("id") or "") in drop:
                        continue
                    keep.append(ln)
                LOG.write_text(("\n".join(keep) + "\n") if keep else "", encoding="utf-8")
        except OSError:
            pass
        print(json.dumps({"removed": ids}))
        sys.exit(0)
    if "--peer" in sys.argv:                                   # gmen: this owner's other computers
        print(peer(sys.argv[sys.argv.index("--peer") + 1:]))
        sys.exit(0)
    if "--link" in sys.argv or "--newlink" in sys.argv:        # gmen's window: the link an assistant is given
        c = conf()
        try:
            key = mint(c, fresh="--newlink" in sys.argv)
            print(c["hub"].rsplit("/", 1)[0] + "/topcat-mcp.php?k=" + key)
        except (urllib.error.URLError, OSError, ValueError) as e:
            print("ERROR " + str(e))
        sys.exit(0)
    if "--retire" in sys.argv:
        c = conf()
        retire(c)
        c.pop("token", None)
        save_conf(c)
        print("retired")
        sys.exit(0)
    for w in ("on", "off", "restart"):
        if f"--{w}" in sys.argv:
            switch(w)
            sys.exit(0)
    if "--install" in sys.argv:
        install()
    elif "--uninstall" in sys.argv and os.name == "nt":
        subprocess.run(["schtasks", "/End", "/TN", "TopCat agent"], check=False)
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", "TopCat agent"], check=False)
        print("TopCat agent: stopped, and won't start at logon")
    elif "--uninstall" in sys.argv:
        subprocess.run(["systemctl", "--user", "disable", "--now", "topcat-agent.service"], check=False)
        print("TopCat agent: stopped, and won't start at login")
    else:
        try:
            run()
        except KeyboardInterrupt:
            pass
