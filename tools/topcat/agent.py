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
            subprocess.run(["notify-send", "-a", "TopCat", f"{line['caller'] or 'Someone'}: {line['app']} {line['command']}",
                            line["said"]], timeout=5, check=False, capture_output=True)
        except (OSError, subprocess.TimeoutExpired):
            pass


def notify(title, text):
    if os.name == "nt":
        return
    try:
        subprocess.run(["notify-send", "-a", "TopCat", title, text], timeout=5, check=False, capture_output=True)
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


def answer(c, job):
    """One request, answered by this machine's apps."""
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
    apps = [{"app": a["app"], "commands": [x["command"] for x in a["commands"]]} for a in appapi.describe()]
    say(f"{c['machine']} -> {c['hub']} ({len(apps)} apps, level {c['level']})")
    first, wait = True, 2
    while True:
        try:
            job = post(c, "next", {"machine": c["machine"], "uuid": c.get("uuid"), **({"apps": apps} if first else {})})
            first, wait = False, 2
            state(c, True)
            if job.get("id"):
                say("asked:", job.get("app"), job.get("command"), json.dumps(job.get("args"))[:120])
                result = answer(c, job)
                post(c, "answer", {"id": job["id"], "machine": c["machine"], "result": result})
                record(job, result, level_of(job))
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
    save_conf(c)
    if c.get("token"):
        switch("restart")
    print(f"{key}: {value}")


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
        i = sys.argv.index("--set")
        set_value(sys.argv[i + 1], sys.argv[i + 2])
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
