#!/usr/bin/env python3
"""
Run one of a project's builds (from its recipe.vml) on the machine it names: this computer, or another one over SSH.
What Bob runs for each card; fine from a terminal too.

    python3 tools/bob/run.py --config apps/mountie/recipe.vml --build Windows
    python3 tools/bob/run.py --config apps/mountie/recipe.vml --list         the builds, as JSON (what Bob reads)
    python3 tools/bob/run.py --config apps/mountie/recipe.vml --build Windows --stop
    python3 tools/bob/run.py --projects                                    every recipe.vml in the repo, as JSON
    python3 tools/bob/run.py --machines                                    the machines, as JSON
    python3 tools/bob/run.py --candidates                                  projects with no recipe yet, as JSON
    python3 tools/bob/run.py --new apps/CleverClogs.vml                    make one (its path is the answer)

A recipe (recipe.vml beside a project, or NAME.recipe.vml beside a single form) is VML: tools/bob/recipe.py has it all.
Its builds, each a card in Bob:
    @Build Windows                 compiled there (tools/bob/appbuild.py)
    Machine=a8
    Kind=compiled
    @Build QuickExport             the runtime and the project's files, for each platform
    Text=Quick export
    Machine=here
    Kind=export
    Platforms=windows, linux
    @Build Linux                   a command run here, in the repo: {host} the machine's SSH name, {install} "" or
    Machine=here                   --no-install (Bob's tick), {version}; for builds that do their own travelling,
    Kind=script                    like Visualised's. Results= says where its results go (Bob's Builds button).
    Run=tools/build-local.sh {install}

The machines (~/.config/bob/machines.vml, made the first time; Bob's Machines… opens it):
    @Machine here                  @Machine a8
    OS=linux                       Host=a8
                                   OS=windows
    Host is a name from ~/.ssh/config (or user@address); the machine needs Python 3.10+ (Windows: it's installed
    with winget the first time if missing) and, for compiled builds, a C compiler (Nuitka fetches one on Windows).

Everything a build makes comes back to ~/.cache/bob/<project>/<build>/.
"""
import argparse
import base64
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
GITDIR = REPO           # the repository the recipe in hand lives in: Visualised's own, or another project's (Kato's)
CLEAN = None            # while a release is being built: a fresh checkout of the very commit, and nothing else
sys.path.insert(0, str(Path(__file__).resolve().parent))
import recipe as vmlrecipe                                   # noqa: E402  (recipes and machines in VML: recipe.py)
MACHINES = Path(os.environ.get("BOB_MACHINES") or Path.home() / ".config" / "bob" / "machines.vml")
DEFAULT_MACHINES = {"here": {"os": "windows" if sys.platform.startswith("win") else "linux"},
                    "a8": {"host": "a8", "os": "windows"}}
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=6"]
STARTED = time.time()


def step(text):
    print(f"==> {text}", flush=True)


def fail(text):
    print(f"FAILED: {text}", flush=True)
    sys.exit(1)


def machines():
    if MACHINES.suffix == ".json":                          # (BOB_MACHINES pointing at a JSON file: as it was)
        return json.loads(MACHINES.read_text()) if MACHINES.is_file() else dict(DEFAULT_MACHINES)
    if not MACHINES.is_file():
        MACHINES.parent.mkdir(parents=True, exist_ok=True)
        old = MACHINES.with_suffix(".json")                  # Bob 2.0's machines.json, kept, now in VML
        ms = json.loads(old.read_text()) if old.is_file() else DEFAULT_MACHINES
        MACHINES.write_text(vmlrecipe.machines_to_vml(ms))
    return vmlrecipe.machines_from_vml(MACHINES.read_text(encoding="utf-8"))


def recipe(path):
    p = Path(path).resolve()
    return p, vmlrecipe.load(p)


def version_of(cfg_path, cfg):
    spec = cfg.get("version") or ""
    if ":" not in spec:
        return spec
    rel, key = spec.rsplit(":", 1)
    try:
        text = (cfg_path.parent / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if rel.endswith(".json"):                                # package.json:version
        try:
            return str(json.loads(text).get(key, ""))
        except (ValueError, AttributeError):
            return ""
    m = re.search(rf"^\s*{re.escape(key)}\s*[=:]\s*[\"']?([^\"'\r\n]+)", text, re.M)
    return m.group(1).strip() if m else ""


def out_dir(cfg, build):
    slug = lambda s: re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-") or "build"
    return Path.home() / ".cache" / "bob" / slug(cfg.get("name") or "project") / slug(build["name"])


def where(build):
    if build.get("kind") == "github":                       # (GitHub's own machines: nothing to look up)
        return "github", {"host": "", "os": "github"}
    name = build.get("machine") or "here"
    m = machines().get(name)
    if m is None:
        fail(f"no machine called {name!r} in {MACHINES}: add it there")
    return name, m


def is_here(m):
    return not m.get("host") or m.get("host") in ("here", "localhost")


def appbuild_args(cfg_rel, build, platform, out):
    args = ["tools/bob/appbuild.py", "--config", cfg_rel, "--kind", build.get("kind", "compiled"), "--out", out]
    if platform:
        args += ["--platform", platform]
    return args


def sh(argv, **kw):
    """Run, its output passed straight through. Its exit code."""
    return subprocess.call(argv, **kw)


def project_root(cfg_path):
    """Where a project's commands run: the git repo its recipe is in, else the recipe's own folder."""
    d = Path(cfg_path).resolve().parent
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=d, capture_output=True, text=True)
    return Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else d


def pack_source(root=None):
    """The project as it is (uncommitted changes too, not what .gitignore leaves out), zipped."""
    root = Path(root or REPO)
    try:
        names = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=root,
                               capture_output=True, check=True).stdout.decode().split("\0")
    except (OSError, subprocess.CalledProcessError):
        names = [str(p.relative_to(root)) for p in walk(root)]
    names = [n for n in names if n and (root / n).is_file()]
    fd, path = tempfile.mkstemp(prefix="bob-src-", suffix=".zip")
    os.close(fd)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for n in names:
            z.write(root / n, n)
    print(f"    {len(names)} files", flush=True)
    return path


def powershell(script):
    return "powershell -NoProfile -ExecutionPolicy Bypass -EncodedCommand " + base64.b64encode(script.encode("utf-16-le")).decode()


PS_PYTHON = r'''
function Find-Python {
    foreach ($p in "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe", "$env:ProgramFiles\Python312\python.exe") {
        if (Test-Path $p) { return $p }
    }
    $p = & py -3 -c "import sys; print(sys.executable)" 2>$null
    if ($LASTEXITCODE -eq 0 -and $p) { return $p.Trim() }
    return $null
}
$python = Find-Python
if (-not $python) {
    Write-Host "==> Installing Python 3.12 (first time only)"
    winget install -e --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements | Out-Host
    $python = Find-Python
    if (-not $python) { Write-Host "FAILED: no Python on this PC, and winget couldn't install it"; exit 1 }
}
'''


def remote(cfg_path, cfg, build, name, m, platform):
    host, os_ = m["host"], (m.get("os") or "linux").lower()
    work = "bob-build/" + re.sub(r"[^A-Za-z0-9_-]+", "-", (cfg.get("name") or "project")).lower()
    step(f"{cfg.get('name')} {build['name']}: on {name} ({host}, {os_})")
    if subprocess.call(SSH + [host, "echo ok"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) != 0:
        fail(f"can't reach {host} over SSH: is it on, and awake?")
    step("Sending the source")
    src = pack_source(CLEAN)
    try:
        mk = powershell(f"New-Item -ItemType Directory -Force '{work}' | Out-Null") if os_ == "windows" else f"mkdir -p {work}"
        if sh(SSH + [host, mk]) != 0 or sh(["scp", "-q", src, f"{host}:{work}/src.zip"]) != 0:
            fail(f"sending the source to {host}")
    finally:
        os.unlink(src)
    cfg_rel = str(cfg_path.relative_to(REPO)).replace("\\", "/")
    args = appbuild_args(cfg_rel, build, platform, "../out")
    step(f"Building on {name}")
    if os_ == "windows":
        quoted = " ".join("'" + a.replace("'", "''") + "'" for a in args)
        script = PS_PYTHON + f'''
$root = Join-Path $HOME "{work.replace('/', chr(92))}"
Set-Location $root
if (Test-Path src) {{ Remove-Item -Recurse -Force src }}
if (Test-Path out) {{ Remove-Item -Recurse -Force out }}
New-Item -ItemType Directory src, out | Out-Null
tar -xf src.zip -C src
if ($LASTEXITCODE -ne 0) {{ Write-Host "FAILED: unpacking the source"; exit 1 }}
Set-Location src
& $python {quoted}
exit $LASTEXITCODE
'''
        code = sh(SSH + [host, powershell(script)])
    else:
        cmd = (f"cd {work} && rm -rf src out && mkdir -p src out && python3 -m zipfile -e src.zip src && cd src && "
               + " ".join(shlex.quote(a) for a in ["python3", *args]))
        code = sh(SSH + [host, cmd])
    if code != 0:
        fail(f"the build on {name} (its log is above)")
    step("Bringing the results back")
    out = out_dir(cfg, build)
    if out.exists():
        for f in out.iterdir():
            f.unlink() if f.is_file() else None
    out.mkdir(parents=True, exist_ok=True)
    if sh(["scp", "-q", f"{host}:{work}/out/*", str(out)]) != 0:
        fail(f"copying the results back from {host}")
    for f in sorted(out.iterdir()):
        print(f"    {f.stat().st_size / 1e6:6.1f} MB  {f.name}", flush=True)


class MachineLock:
    """One build at a time on each machine (they share its build folder and venv): a second waits its turn."""

    def __init__(self, machine, label):
        self.machine, self.label, self.f = machine, label, None

    def __enter__(self):
        try:
            import fcntl
        except ImportError:                                  # (Windows running Bob: no waiting, as before)
            return self
        d = Path.home() / ".cache" / "bob" / "locks"
        d.mkdir(parents=True, exist_ok=True)
        self.f = open(d / f"{self.machine}.lock", "a+")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.f.seek(0)
            other = self.f.read().strip() or "another build"
            step(f"Waiting: {other} is building on {self.machine}")
            fcntl.flock(self.f, fcntl.LOCK_EX)
            step(f"{self.machine} is free: starting")
        self.f.seek(0)
        self.f.truncate()
        self.f.write(self.label)
        self.f.flush()
        return self

    def __exit__(self, *exc):
        if self.f is not None:
            self.f.close()


def git(*args, check=True):
    # (never an editor or a question: nobody is there to answer one, and it would wait for ever)
    p = subprocess.run(["git", *args], cwd=GITDIR, capture_output=True, text=True,
                       env=dict(os.environ, GIT_EDITOR="true", GIT_TERMINAL_PROMPT="0"))
    if check and p.returncode != 0:
        fail(f"git {' '.join(args)}: {(p.stderr or p.stdout).strip()[-300:]}")
    return p.stdout.strip()


def gh_json(*args):
    p = subprocess.run(["gh", *args], cwd=GITDIR, capture_output=True, text=True)
    if p.returncode != 0:
        return None
    try:
        return json.loads(p.stdout or "null")
    except ValueError:
        return None


def github(cfg_path, cfg, build):
    """A release on GitHub: tag the commit that's pushed, push the tag, and follow the run it starts, live."""
    version = version_of(cfg_path, cfg)
    tag = (build.get("tag") or "v{version}").format(version=version)
    workflow = build.get("workflow") or ""
    repo = ["-R", build["repo"]] if build.get("repo") else []
    if build.get("assets") and not workflow:                 # no workflow on GitHub builds this one: the builds here ARE the
        return fix_release(cfg_path, cfg, build, version, tag, full=True)    # release, whichever of its numbers moved
    if incremental(build, version):
        return fix_release(cfg_path, cfg, build, version, tag)
    step(f"{cfg.get('name')} {version}: a release on GitHub, tag {tag}")
    if subprocess.call(["gh", "auth", "status"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) != 0:
        fail("the gh command isn't signed in (or isn't installed): see Bob's help, Getting started")
    if git("status", "--porcelain", "--untracked-files=no"):
        fail("there are changes not committed yet: commit them first (a release is built from what's on GitHub)")
    remote_has = git("ls-remote", "--tags", "origin", f"refs/tags/{tag}", check=False)
    if not remote_has:
        if git("tag", "-l", tag):
            fail(f"the tag {tag} is here but not on GitHub: an old one? Remove it (git tag -d {tag}) or raise the version")
        branch = git("rev-parse", "--abbrev-ref", "HEAD")
        ahead = git("rev-list", "--count", f"origin/{branch}..HEAD", check=False) or "0"
        if ahead != "0":
            step(f"Pushing {branch} first ({ahead} commit{'s' if ahead != '1' else ''} GitHub hasn't got)")
            git("push", "origin", branch)
        step(f"Tagging {git('rev-parse', '--short', 'HEAD')} as {tag} and pushing it")
        git("tag", "-m", f"{cfg.get('name')} {version}", tag)
        git("push", "origin", tag)
    else:
        last = gh_json("run", "list", *repo, "--branch", tag, "--limit", "1", "--json", "status,conclusion,url,createdAt",
                       *(["--workflow", workflow] if workflow else [])) or []
        if last and last[0].get("status") == "completed" and last[0].get("conclusion") == "success":
            step(f"{tag} was released already ({last[0].get('createdAt', '')[:16].replace('T', ' ')} UTC): nothing new to do. "
                 f"Raise the version for the next release: {last[0].get('url')}")
            return
        step(f"{tag} is on GitHub already: following its run")
    step("Waiting for GitHub to start the run")
    run = None
    for _ in range(40):                                        # (up to 2 minutes)
        args = ["run", "list", *repo, "--branch", tag, "--limit", "1", "--json", "databaseId,status,conclusion,url,workflowName"]
        if workflow:
            args += ["--workflow", workflow]
        runs = gh_json(*args) or []
        if runs:
            run = runs[0]
            break
        time.sleep(3)
    if run is None:
        fail(f"no run started for {tag}" + (f" (workflow {workflow!r})" if workflow else "") + ": is the workflow set off by this tag?")
    rid = run["databaseId"]
    (Path.home() / ".cache" / "bob" / "locks").mkdir(parents=True, exist_ok=True)
    (Path.home() / ".cache" / "bob" / "locks" / f"github-{rid}.run").write_text(f"{cfg_path}\n{build['name']}\n")
    print(f"    {run.get('workflowName')}: {run.get('url')}", flush=True)
    said = {}
    while True:
        info = gh_json("run", "view", str(rid), *repo, "--json", "status,conclusion,jobs") or {}
        for job in info.get("jobs") or []:
            steps = job.get("steps") or []
            current = next((s for s in steps if s.get("status") == "in_progress"), None)
            state = (job.get("status"), job.get("conclusion"), current.get("name") if current else "")
            if said.get(job["name"]) != state:
                said[job["name"]] = state
                if job.get("status") == "completed":
                    step(f"{job['name']}: {job.get('conclusion')}")
                elif current:
                    step(f"{job['name']}: {current['name']}")
                elif job.get("status") == "queued":
                    print(f"    {job['name']}: waiting for a machine", flush=True)
        if info.get("status") == "completed":
            break
        time.sleep(8)
    for f in (Path.home() / ".cache" / "bob" / "locks").glob(f"github-{rid}.run"):
        f.unlink()
    if info.get("conclusion") != "success":
        fail(f"the run ended {info.get('conclusion')}: {run.get('url')}")
    s = int(time.time() - STARTED)
    step(f"Green on GitHub in {s // 60}m {s % 60:02d}s: {run.get('url')}")


def incremental(build, version):
    """A fix (1.5.1, not 1.5.0) in a recipe that names Assets: released from the builds here, no clean build."""
    nums = re.findall(r"\d+", str(version))
    return bool(build.get("assets")) and len(nums) >= 3 and nums[2] != "0"


def raise_version(cfg_path, cfg, version):
    """The version with its third number one higher (0.4 -> 0.4.1 -> 0.4.2), written back where the recipe reads it
    from; and to a script's own copy in the same file (VERSION = "..."), so the two cannot part. The new version."""
    spec = cfg.get("version") or ""
    if ":" not in spec:
        fail("this version is released already, and the recipe gives it as a plain number: raise it there")
    rel, key = spec.rsplit(":", 1)
    path = Path(cfg_path).parent / rel
    nums = [int(n) for n in re.findall(r"\d+", str(version))][:3]
    nums += [0] * (3 - len(nums))
    nums[2] += 1
    new = ".".join(str(n) for n in nums)
    text = path.read_text(encoding="utf-8")
    if rel.endswith(".json"):
        text, n = re.subn(rf'("{re.escape(key)}"\s*:\s*"){re.escape(version)}(")', rf"\g<1>{new}\g<2>", text, count=1)
    else:
        text, n = re.subn(rf"^(\s*{re.escape(key)}\s*[=:]\s*[\"']?){re.escape(version)}(?=[\"']?\s*$)", rf"\g<1>{new}", text, count=1, flags=re.M)
        text = re.sub(rf"^(VERSION\s*=\s*[\"']){re.escape(version)}(?=[\"'])", rf"\g<1>{new}", text, flags=re.M)
    if n != 1:
        fail(f"couldn't find {key} = {version} in {rel} to raise it")
    path.write_text(text, encoding="utf-8")
    return new


def fix_release(cfg_path, cfg, build, version, tag, full=False):
    """Tag a fix and publish this computer's builds of it as a pre-release: apps see it as a fix (About offers it),
    while releases/latest, and so the website's downloads, stay on the last clean release."""
    step(f"{cfg.get('name')} {version}: " + ("a release from the builds here" if full else "a fix, released from the builds here")
         + f" (tag {tag}, no clean build)")
    if subprocess.call(["gh", "auth", "status"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) != 0:
        fail("the gh command isn't signed in (or isn't installed): see Bob's help, Getting started")
    # A version that is out already is never released twice. If there is something new since, the third number
    # goes up by itself (a feature or a new major is a number someone chooses, in the app's Version).
    released = lambda t: subprocess.call(["gh", "release", "view", t, *((["-R", build.get("assets_repo") or build.get("repo")])
                                          if (build.get("assets_repo") or build.get("repo")) else [])],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0
    for _ in range(20):
        if not released(tag):
            break
        new_work = bool(git("status", "--porcelain")) or (git("rev-list", "--count", f"{tag}..HEAD", check=False) or "0") != "0"
        if not new_work:
            step(f"{tag} is released already, and nothing has changed since: nothing to do.")
            return
        was, version = version, raise_version(cfg_path, cfg, version)
        tag = (build.get("tag") or "v{version}").format(version=version)
        step(f"{was} is out already and there is new work: this one is {version} (tag {tag})")
    # One press does the lot: what isn't committed is committed, what isn't built (or was built before the last
    # commit) is built, and then it is released. (For a team each of those would be its own step, checked.)
    changed = git("status", "--porcelain")
    if changed:
        step(f"Committing what's changed ({len(changed.splitlines())} file(s))")
        for line in changed.splitlines()[:12]:
            print("    " + line, flush=True)
        git("add", "-A")
        git("commit", "-q", "-m", f"{cfg.get('name')} {version}")
    # A clean room: a release is never made from the folder being worked in. The commit is checked out fresh, by
    # itself, and every build is made from that: nothing uncommitted, untracked or left over can get in.
    global CLEAN
    commit = git("rev-parse", "HEAD")
    slug = re.sub(r"[^a-z0-9]+", "", str(cfg.get("name") or "app").lower()) or "app"
    room = Path.home() / ".cache" / "bob" / "clean" / slug
    git("worktree", "prune", check=False)
    git("worktree", "remove", "--force", str(room), check=False)
    shutil.rmtree(room, ignore_errors=True)
    room.parent.mkdir(parents=True, exist_ok=True)
    step(f"A clean room: {commit[:7]} checked out by itself, and built from that")
    git("worktree", "add", "--detach", str(room), commit)
    since = time.time() - 2
    files, builds, built_on = [], {b["name"]: b for b in cfg.get("builds") or []}, []

    def made(b):
        d = Path(os.path.expanduser(b["results"])) if b.get("results") else out_dir(cfg, b)
        # (the picture Bob takes to check a build runs is not part of a release: and every build has one of the same name)
        every = [f for f in sorted(d.glob("*")) if f.is_file() and not f.name.endswith((".log", ".json", "-shot.png"))] if d.is_dir() else []
        # what an earlier build left behind in the folder (gmen_0.2 beside gmen_0.3) stays behind
        return [f for f in every if f.stat().st_mtime >= since], [f.name for f in every if f.stat().st_mtime < since], d

    try:
        CLEAN = room
        for name in build["assets"]:
            b = builds.get(name)
            if not b:
                fail(f"Assets names {name!r}, but the recipe has no build called that")
            run_build(cfg_path, cfg, b, install=False)
            found, stale, d = made(b)
            if not found:
                fail(f"the {name} build made nothing new ({d})")
            if stale:
                print(f"    (left out, from an earlier build: {', '.join(stale)})", flush=True)
            files += found
            mname, m = globals()["where"](b)               # (further down, "where" is this release's own -R repo)
            import socket
            built_on.append(f"{name}: on {socket.gethostname() if is_here(m) else mname}" + (f" ({m.get('os')})" if m.get("os") else ""))
    finally:
        CLEAN = None
        git("worktree", "remove", "--force", str(room), check=False)
        shutil.rmtree(room, ignore_errors=True)
    base = Path(cfg_path).parent
    for extra in build.get("asset_files") or []:
        f = (base / extra).resolve()
        if not f.is_file():
            fail(f"AssetFiles names {extra}, which isn't there")
        files.append(f)
    twice = sorted({f.name for f in files if [g.name for g in files].count(f.name) > 1})
    if twice:
        fail(f"two builds both made {', '.join(twice)}: GitHub takes each name once, so one of them must change")
    import hashlib
    sums = {}
    for f in files:
        if not os.access(f, os.R_OK):                        # (a file copied back from Windows can come with no read bit)
            os.chmod(f, f.stat().st_mode | 0o644)
        h = hashlib.sha256()
        with open(f, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        sums[f.name] = h.hexdigest()
        print(f"    {f.name}  ({f.stat().st_size // 1024:,} KB)  sha256 {sums[f.name][:16]}…", flush=True)
    # so anyone can check what they downloaded: the checksums, and exactly what it was built from and where
    meta = Path.home() / ".cache" / "bob" / "clean" / f"{slug}-meta"
    shutil.rmtree(meta, ignore_errors=True)
    meta.mkdir(parents=True)
    (meta / "SHA256SUMS").write_text("".join(f"{sums[n]}  {n}\n" for n in sorted(sums)), encoding="utf-8")
    (meta / "BUILD.txt").write_text(
        f"{cfg.get('name')} {version}\n"
        f"tag:     {tag}\n"
        f"commit:  {commit}\n"
        f"built:   {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}\n"
        f"how:     by Bob, from a fresh checkout of that commit and nothing else (no uncommitted or untracked files)\n"
        + "".join(f"         {line}\n" for line in built_on)
        + "check:   sha256sum -c SHA256SUMS     (Windows: certutil -hashfile FILE SHA256)\n", encoding="utf-8")
    files += [meta / "SHA256SUMS", meta / "BUILD.txt"]
    # and whose they are: the checksums signed with this computer's SSH key, which anyone can test against the
    # owner's public keys on GitHub. (A key that asks for a pass phrase is left alone: no signature, and it says so.)
    owner = ((build.get("assets_repo") or build.get("repo") or "").split("/") + [""])[0]
    key = next((k for k in (Path.home() / ".ssh" / n for n in ("id_ed25519", "id_ecdsa", "id_rsa")) if k.is_file()), None)
    signed = False
    if key and subprocess.call(["ssh-keygen", "-y", "-P", "", "-f", str(key)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0:
        signed = subprocess.call(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", "file", str(meta / "SHA256SUMS")],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0 and (meta / "SHA256SUMS.sig").is_file()
    if signed:
        files.append(meta / "SHA256SUMS.sig")
        with open(meta / "BUILD.txt", "a", encoding="utf-8") as fh:
            fh.write("signed:  SHA256SUMS.sig" + (f", by a key of github.com/{owner}. To test it:\n"
                     f"         ssh-keygen -Y verify -f <(curl -s https://github.com/{owner}.keys | sed 's/^/{owner} /') "
                     f"-I {owner} -n file -s SHA256SUMS.sig < SHA256SUMS\n" if owner else "\n"))
        print("    SHA256SUMS signed with this computer's key", flush=True)
    else:
        print("    (not signed: no SSH key here that can sign without a pass phrase)", flush=True)
    if not git("ls-remote", "--tags", "origin", f"refs/tags/{tag}", check=False):
        if git("tag", "-l", tag):
            fail(f"the tag {tag} is here but not on GitHub: an old one? Remove it (git tag -d {tag}) or raise the version")
        branch = git("rev-parse", "--abbrev-ref", "HEAD")
        if (git("rev-list", "--count", f"origin/{branch}..HEAD", check=False) or "0") != "0":
            step(f"Pushing {branch} first")
            git("push", "origin", branch)
        step(f"Tagging {git('rev-parse', '--short', 'HEAD')} as {tag} and pushing it")
        git("tag", "-m", f"{cfg.get('name')} {version}", tag)
        git("push", "origin", tag)
    repo = build.get("assets_repo") or build.get("repo") or ""
    where = ["-R", repo] if repo else []
    if subprocess.call(["gh", "release", "view", tag, *where], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0:
        step(f"{tag} is released already: nothing new to do. Raise the version for the next " + ("release." if full else "fix."))
        return
    step(f"Publishing {tag} as a " + ("release" if full else "pre-release") + (f" on {repo}" if repo else ""))
    notes = (f"Built by Bob from a clean checkout of {commit}.\n\nTo check a download: its SHA-256 is in SHA256SUMS"
             + (", which is signed (SHA256SUMS.sig)" if signed else "") + "; BUILD.txt says what it was built from, where, "
             "and how to check." if full else
             f"A fix, built by Bob from {git('rev-parse', '--short', 'HEAD')} (not GitHub's clean build). "
             f"Apps offer it in About; the website's downloads stay on the last clean release.")
    # gh from a snap can't open anything under a hidden folder (~/.cache), so the files go up from a plain one
    stage = Path.home() / f"bob-upload-{re.sub(r'[^A-Za-z0-9._-]', '', tag)}"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir()
    try:
        for f in files:
            shutil.copy2(f, stage / f.name)
        r = subprocess.run(["gh", "release", "create", tag, *where, *([] if full else ["--prerelease"]), "--title", f"{cfg.get('name')} {version}",
                            "--notes", notes, *[str(stage / f.name) for f in files]], capture_output=True, text=True)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    if r.returncode != 0:
        fail("GitHub wouldn't take the release: " + (r.stderr or r.stdout).strip()[-300:])
    # and read back: GitHub's own checksum of each file it now holds, against ours
    back = gh_json("api", f"repos/{repo}/releases/tags/{tag}") if repo else None
    theirs = {a.get("name"): str(a.get("digest") or "").replace("sha256:", "") for a in (back or {}).get("assets") or []}
    wrong = [n for n in sums if theirs.get(n) and theirs[n] != sums[n]]
    unseen = [n for n in sums if not theirs.get(n)]
    if wrong:
        fail(f"GitHub's copy does not match what was built: {', '.join(wrong)}")
    step(f"Checked: GitHub holds {len(sums) - len(unseen)} of {len(sums)} files with the same SHA-256 as built"
         + (f" ({len(unseen)} it gave no checksum for)" if unseen else ""))
    s = int(time.time() - STARTED)
    step(f"Released {tag} in {s // 60}m {s % 60:02d}s: {r.stdout.strip()}")



def build_release(cfg_path, cfg, build, version):
    """Publish THIS computer's builds as the rolling 'build' pre-release: a quiet upstream build apps offer only on
    a version-click (no pill, no 'update available'), while releases/latest and the website stay on the last clean
    release. Unlike a fix it needs no new version - it force-replaces the single 'build' release each time."""
    tag = "build"
    step(f"{cfg.get('name')} {version}: publishing this computer's builds as the rolling {tag!r} (a quiet upstream build)")
    if subprocess.call(["gh", "auth", "status"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) != 0:
        fail("the gh command isn't signed in (or isn't installed): see Bob's help, Getting started")
    if git("status", "--porcelain", "--untracked-files=no"):
        fail("there are changes not committed yet: commit them, then build, then publish the build")
    files, builds = [], {b["name"]: b for b in cfg.get("builds") or []}
    for name in build["assets"]:
        b = builds.get(name)
        if not b:
            fail(f"Assets names {name!r}, but the recipe has no build called that")
        d = Path(os.path.expanduser(b["results"])) if b.get("results") else out_dir(cfg, b)
        found = [f for f in sorted(d.glob("*")) if f.is_file() and not f.name.endswith((".log", ".json", "-shot.png"))] if d.is_dir() else []
        if not found:
            fail(f"nothing from the {name} build yet ({d}): build it first")
        files += found
    base = Path(cfg_path).parent
    for extra in build.get("asset_files") or []:
        f = (base / extra).resolve()
        if not f.is_file():
            fail(f"AssetFiles names {extra}, which isn't there")
        files.append(f)
    twice = sorted({f.name for f in files if [g.name for g in files].count(f.name) > 1})
    if twice:
        fail(f"two builds both made {', '.join(twice)}: GitHub takes each name once, so one of them must change")
    for f in files:
        if not os.access(f, os.R_OK):                        # (a file copied back from Windows can come with no read bit)
            os.chmod(f, f.stat().st_mode | 0o644)
        print(f"    {f.name}  ({f.stat().st_size // 1024:,} KB)", flush=True)
    repo = build.get("assets_repo") or build.get("repo") or ""
    where = ["-R", repo] if repo else []
    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    if (git("rev-list", "--count", f"origin/{branch}..HEAD", check=False) or "0") != "0":
        step(f"Pushing {branch} first")
        git("push", "origin", branch)
    sha = git("rev-parse", "HEAD")
    # force-replace the single rolling release: drop the old one (and its tag), then make it afresh at this commit
    subprocess.call(["gh", "release", "delete", tag, *where, "-y", "--cleanup-tag"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    step(f"Publishing the {tag!r} pre-release at {sha[:7]}" + (f" on {repo}" if repo else ""))
    notes = (f"A build by Bob from {sha[:7]} - the latest build, not a release and not tested. Apps offer it only on a "
             f"version click; releases/latest and the website's downloads stay on the last clean release.")
    stage = Path.home() / f"bob-upload-{tag}"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir()
    try:
        for f in files:
            shutil.copy2(f, stage / f.name)
        r = subprocess.run(["gh", "release", "create", tag, *where, "--prerelease",
                            "--title", f"{cfg.get('name')} {version} (build)", "--notes", notes,
                            *[str(stage / f.name) for f in files]], capture_output=True, text=True)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    if r.returncode != 0:
        fail("GitHub wouldn't take the build: " + (r.stderr or r.stdout).strip()[-300:])
    s2 = int(time.time() - STARTED)
    step(f"Published the {tag!r} build ({version}) in {s2 // 60}m {s2 % 60:02d}s: {r.stdout.strip()}")


def run_build(cfg_path, cfg, build, install):
    if build.get("kind") == "github":
        return github(cfg_path, cfg, build)
    if build.get("kind") == "install":                      # the released version, onto your machines
        return install_on(cfg_path, cfg, build)
    name, m = where(build)
    kind = build.get("kind", "compiled")
    if kind == "export" and is_here(m):                      # (an export here needs nothing the others use)
        return run_build_now(cfg_path, cfg, build, install, name, m, kind)
    with MachineLock(name, f"{cfg.get('name')} {build['name']}"):
        return run_build_now(cfg_path, cfg, build, install, name, m, kind)


def run_command(cfg_path, cfg, build, name, m):
    """Kind=command: any framework's build. The command runs in the project's folder (here, or on the machine
    after the project's sent there), and what Results names comes back to Bob's results folder."""
    root = project_root(cfg_path)
    os_ = (m.get("os") or "linux").lower()
    version = version_of(cfg_path, cfg)
    cmd = (build.get(f"run_{os_}") or build.get("run") or "").replace("{version}", version)
    if not cmd:
        fail(f"the {build['name']} build has nothing to run: give it Run= (or Run.{os_.capitalize()}=) in the recipe")
    results = [r.strip() for r in (build.get(f"results_{os_}") or build.get("results") or "").split(",") if r.strip()]
    out = out_dir(cfg, build)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True, exist_ok=True)
    if is_here(m):
        step(f"{cfg.get('name')} {build['name']}: {cmd}")
        code = sh(["bash", "-c", cmd], cwd=root)
        if code != 0:
            fail(f"the command ended with {code} (its output is above)")
        for r in results:
            for p in sorted(root.glob(r)):
                (shutil.copytree(p, out / p.name, dirs_exist_ok=True) if p.is_dir() else shutil.copy2(p, out / p.name))
    else:
        host = m["host"]
        work = "bob-build/" + re.sub(r"[^A-Za-z0-9_-]+", "-", (cfg.get("name") or "project")).lower()
        step(f"{cfg.get('name')} {build['name']}: on {name} ({host}, {os_})")
        if subprocess.call(SSH + [host, "echo ok"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) != 0:
            fail(f"can't reach {host} over SSH: is it on, and awake?")
        step("Sending the project")
        src = pack_source(root)
        try:
            mk = powershell(f"New-Item -ItemType Directory -Force '{work}' | Out-Null") if os_ == "windows" else f"mkdir -p {work}"
            if sh(SSH + [host, mk]) != 0 or sh(["scp", "-q", src, f"{host}:{work}/src.zip"]) != 0:
                fail(f"sending the project to {host}")
        finally:
            os.unlink(src)
        step(f"Building on {name}: {cmd}")
        if os_ == "windows":                                 # (Windows PowerShell has no &&: each part, stopping at a failure)
            parts = "\n".join(f"{p.strip()}\nif ($LASTEXITCODE -and $LASTEXITCODE -ne 0) {{ exit $LASTEXITCODE }}"
                               for p in cmd.split("&&") if p.strip())
            fetch = "\n".join(f"Copy-Item -Path '{r}' -Destination ..\\out -Recurse -Force -ErrorAction SilentlyContinue"
                               for r in results)
            script = f'''
$ErrorActionPreference = "Continue"
$root = Join-Path $HOME "{work.replace('/', chr(92))}"
Set-Location $root
if (Test-Path src) {{ Remove-Item -Recurse -Force src }}
if (Test-Path out) {{ Remove-Item -Recurse -Force out }}
New-Item -ItemType Directory src, out | Out-Null
tar -xf src.zip -C src
if ($LASTEXITCODE -ne 0) {{ Write-Host "FAILED: unpacking the project"; exit 1 }}
Set-Location src
{parts}
{fetch}
exit 0
'''
            code = sh(SSH + [host, powershell(script)])
        else:
            fetch = " ".join(f"cp -r {r} ../out/ 2>/dev/null;" for r in results)
            code = sh(SSH + [host, f"cd {work} && rm -rf src out && mkdir -p src out && python3 -m zipfile -e src.zip src && "
                                   f"cd src && ( {cmd} ) && {{ {fetch} true; }}"])
        if code != 0:
            fail(f"the build on {name} (its output is above)")
        if results:
            step("Bringing the results back")
            if sh(["scp", "-q", "-r", f"{host}:{work}/out/*", str(out)]) != 0:
                fail(f"nothing came back from {host}: is Results= right? (it's looked for in the project's folder)")
    made = sorted(out.iterdir())
    for p in made:
        size = sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.is_dir() else p.stat().st_size
        print(f"    {size / 1e6:6.1f} MB  {p.name}{'/' if p.is_dir() else ''}", flush=True)
    if not results:
        print("    (no Results= in the recipe: nothing to bring back)", flush=True)
    s = int(time.time() - STARTED)
    step(f"Done in {s // 60}m {s % 60:02d}s: {out}")


def build_apk(cfg_path, cfg, build, name, m):
    """Kind=apk: a signed Android app built from the project's form (Form=), no Android SDK needed. Always here."""
    root = project_root(cfg_path)
    form = build.get("form") or (cfg.get("project") if str(cfg.get("project", "")).lower().endswith(".vml") else "")
    if not form:
        fail("an apk build needs Form=<a .vml form> in the recipe (Project= is a .vmlproj, not a form)")
    out = out_dir(cfg, build)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", cfg.get("name") or "app").strip("-") or "app"
    apk = out / f"{slug}.apk"
    step(f"{cfg.get('name')}: the Android app, from {form}")
    # (run from Visualised's own folder, where "python -m vml" is, so a project in a folder of its own builds too)
    code = sh([sys.executable, "-m", "vml", "apk", str((root / form).resolve()), str(apk)], cwd=REPO)
    if code != 0:
        fail(f"the apk build ended with {code} (its output is above)")
    if apk.is_file():
        print(f"    {apk.stat().st_size / 1e6:6.1f} MB  {apk.name}", flush=True)
    s = int(time.time() - STARTED)
    step(f"Done in {s // 60}m {s % 60:02d}s: {out}")


def run_build_now(cfg_path, cfg, build, install, name, m, kind):
    if kind == "command":
        return run_command(cfg_path, cfg, build, name, m)
    if kind == "apk":
        return build_apk(cfg_path, cfg, build, name, m)
    if kind == "script":
        cmd = build["run"].format(host=m.get("host") or "", install="" if install else "--no-install",
                                  version=version_of(cfg_path, cfg))
        step(f"{cfg.get('name')} {build['name']}: {cmd}")
        code = sh(["bash", "-c", cmd], cwd=project_root(cfg_path))
        if code != 0:
            sys.exit(code)
        return
    platforms = build.get("platforms") or [build.get("platform") or (m.get("os") or "linux")] if kind == "export" else [None]
    for platform in platforms:
        if is_here(m):
            out = out_dir(cfg, build)
            if kind != "export":
                out.mkdir(parents=True, exist_ok=True)
            here, cfg_here = REPO, str(cfg_path)
            if CLEAN:                                        # a release: built from the clean checkout, by its own copy of Bob
                here, cfg_here = CLEAN, str(CLEAN / Path(cfg_path).resolve().relative_to(REPO))
            code = sh([sys.executable, *appbuild_args(cfg_here, build, platform, str(out))], cwd=here)
            if code != 0:
                sys.exit(code)
        else:
            remote(cfg_path, cfg, build, name, m, platform)
    s = int(time.time() - STARTED)
    step(f"Done in {s // 60}m {s % 60:02d}s: {out_dir(cfg, build)}")


def stop(cfg_path, cfg, build):
    """Stop a build: here, and on the machine it runs on (stopping the ssh alone would leave it running there)."""
    if build.get("kind") == "github":                       # a release: cancel its run on GitHub
        for f in (Path.home() / ".cache" / "bob" / "locks").glob("github-*.run"):
            if f.read_text().split("\n")[:2] == [str(cfg_path), build["name"]]:
                subprocess.call(["gh", "run", "cancel", f.stem.split("-", 1)[1]], cwd=GITDIR,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                f.unlink()
        subprocess.call(["pkill", "-f", f"run.py --config {cfg_path} --build {build['name']}"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    name, m = where(build)
    if not is_here(m):
        if (m.get("os") or "").lower() == "windows":
            ps = ('Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like "*appbuild.py*" -or '
                  '$_.CommandLine -like "*nuitka*" } | ForEach-Object { taskkill /F /T /PID $_.ProcessId | Out-Null }')
            subprocess.call(SSH + [m["host"], powershell(ps)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.call(SSH + [m["host"], "pkill -f appbuild.py; pkill -f nuitka; true"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pattern = f"run.py --config {cfg_path} --build {build['name']}"
    subprocess.call(["pkill", "-f", pattern], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if is_here(m):
        subprocess.call(["pkill", "-f", "tools/bob/appbuild.py"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if build.get("kind") == "script":
            first = build["run"].split()[0]
            subprocess.call(["pkill", "-f", first], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


PRUNE = {".git", "build", "dist", "node_modules", "__pycache__", "venv", ".venv"}


def walk(root=None):
    """Every file under the repo, without going into .git, build output and the like (a build folder can hold
    tens of thousands of files: looking through them made Bob slow to open)."""
    for d, dirs, files in os.walk(root or REPO):
        dirs[:] = [x for x in dirs if x not in PRUNE and not x.startswith(".") and not x.endswith((".build", ".dist"))]
        for f in files:
            yield Path(d) / f


def recipes():
    return sorted(p for p in walk() if p.name in ("recipe.vml", "bob.json") or p.name.endswith((".recipe.vml", ".bob.json")))


def projects():
    found = []
    for p in recipes():
        if any(part in (".git", "build", "node_modules") or part.startswith(".") for part in p.relative_to(REPO).parts):
            continue
        try:
            cfg = vmlrecipe.load(p)
        except ValueError:
            continue
        found.append({"name": cfg.get("name") or p.parent.name, "config": str(p), "version": version_of(p, cfg)})
    return found


SKIP = (".git", "build", "node_modules", "designer", "tests", "vml", "packaging", "csharp", "tools", "tmp")


def candidates():
    """Projects (a .vmlproj) and apps (a .vml with a window, a version or an icon) that have no recipe yet."""
    have = set()
    for r in recipes():
        try:
            cfg = vmlrecipe.load(r)
        except ValueError:
            continue
        have.add(str((r.parent / (cfg.get("project") or "")).resolve()))
    out = []
    files = list(walk())
    for p in sorted(f for f in files if f.suffix == ".vmlproj") + sorted(f for f in files if f.suffix == ".vml"):
        rel = p.relative_to(REPO)
        if any(part in SKIP or part.startswith(".") for part in rel.parts[:-1]) or str(p.resolve()) in have:
            continue
        if p.suffix == ".vml":
            if any(q.suffix == ".vmlproj" for q in p.parent.iterdir()):   # (a form of a project: the project's the one)
                continue
            head = p.read_text(encoding="utf-8", errors="replace")[:4000]
            if not re.search(r"^@Window ", head, re.M) or not re.search(r"^(Version|Icon)=", head, re.M):
                continue
        out.append({"name": p.stem, "path": str(p), "where": str(rel.parent)})
    return out


# Any framework: what a folder holds says what it is, and how it's usually built. (name, file that shows it, Run,
# Run.Windows, Results, Results.Windows, where its version is.) A recipe made from one is a start: edit it to suit.
FRAMEWORKS = [
    ("Node", "package.json", "npm ci && npm run build", "", "dist", "", "package.json:version"),
    ("Rust", "Cargo.toml", "cargo build --release", "", "target/release/{name}", "target/release/{name}.exe", "Cargo.toml:version"),
    ("Go", "go.mod", "go build -o out/ ./...", "", "out", "", ""),
    (".NET", "*.csproj", "dotnet publish -c Release -o out", "", "out", "", ""),
    (".NET", "*.sln", "dotnet publish -c Release -o out", "", "out", "", ""),
    ("Flutter", "pubspec.yaml", "flutter build linux --release", "flutter build windows --release",
     "build/linux/x64/release/bundle", "build/windows/x64/runner/Release", "pubspec.yaml:version"),
    ("Python", "pyproject.toml", "python3 -m pip install -q build && python3 -m build", "py -m pip install -q build && py -m build",
     "dist", "", "pyproject.toml:version"),
    ("Python", "setup.py", "python3 -m pip install -q build && python3 -m build", "py -m pip install -q build && py -m build",
     "dist", "", ""),
    ("Make", "Makefile", "make", "", "build", "", ""),
]


def detect(folder):
    """What kind of project a folder is: (framework, its Visualised project or app, or None) or (None, None)."""
    folder = Path(folder)
    vml = next(iter(sorted(folder.glob("*.vmlproj"))), None)
    if vml:
        return "Visualised", vml
    for fw in FRAMEWORKS:
        if next(iter(folder.glob(fw[1])), None):
            return fw[0], fw
    return None, None


def new_folder_recipe(folder):
    """A recipe for any project folder: Visualised's own kind, else a framework's usual build (Kind=command), here
    and on the first Windows machine. recipe.vml in the folder; its path is the answer."""
    folder = Path(folder).resolve()
    target = folder / "recipe.vml"
    if target.exists():
        return str(target)
    kind, fw = detect(folder)
    if kind == "Visualised":
        return new_recipe(fw)
    name = folder.name
    windows = next((k for k, v in machines().items() if (v.get("os") or "").lower() == "windows"), None)
    if fw is None:                                       # (nothing recognised: a command to fill in)
        fw = ("", "", "echo 'Say how to build it: Run= in recipe.vml'", "", "", "", "")
    if fw[0] == "Rust":
        m = re.search(r'^name\s*=\s*"([^"]+)"', (folder / "Cargo.toml").read_text(errors="replace"), re.M)
        name = m.group(1) if m else name
    fill = lambda s: s.replace("{name}", name)
    builds = [{"name": "Linux", "machine": "here", "kind": "command", "run": fw[2], "results": fill(fw[4])}]
    if windows:
        b = {"name": "Windows", "machine": windows, "kind": "command", "run": fw[2], "results": fill(fw[4])}
        if fw[3]:
            b["run_windows"] = fw[3]
        if fw[5]:
            b["results_windows"] = fill(fw[5])
        builds.append(b)
    cfg = {"name": folder.name, "version": fw[6] or "1.0", "builds": builds}
    text = vmlrecipe.recipe_to_vml(cfg, title=f"{folder.name}: what Bob builds, and where" +
                                   (f" ({fw[0]}: the usual build; change Run= and Results= to suit)" if fw[0] else ""))
    target.write_text(text, encoding="utf-8")
    return str(target)


def recipe_files(cfg_path):
    """The files a recipe's builds use, for Bob's recipe editor: the recipe, then the scripts and packaging it names
    (and the files those scripts name in turn, one level down)."""
    cfg_path = Path(cfg_path).resolve()
    cfg = vmlrecipe.load(cfg_path)
    root, here = project_root(cfg_path), cfg_path.parent
    found = [cfg_path]

    def add(text):
        for tok in re.findall(r"[\w./\\-]+\.(?:sh|ps1|py|iss|xml|json|toml|yml|yaml|txt|cmd|bat|vml|lua|mk)\b|Makefile", text or ""):
            for base in (here, root):
                p = (base / tok).resolve()
                if p.is_file() and p not in found and p.stat().st_size < 400_000:
                    found.append(p)
                    break

    names = [str(v) for k, v in cfg.items() if k in ("launcher", "installer")]
    names += [str(v) for k, v in (cfg.get("msix") or {}).items() if k == "manifest"]
    for b in cfg.get("builds") or []:
        names += [str(v) for k, v in b.items() if k.startswith("run")]
        names += [", ".join(b.get("asset_files") or [])]
    for v in (cfg.get("extras") or {}).values():
        names += list(v)
    add(" ".join(names))
    for fw in FRAMEWORKS:                                # the project's own build files: package.json, Makefile...
        for p in sorted(root.glob(fw[1]))[:3]:
            if p.is_file() and p not in found:
                found.append(p)
    for p in list(found[1:]):                            # (what those scripts use: build-windows.sh > .ps1, say)
        if p.suffix not in (".sh", ".ps1", ".cmd", ".bat", ".yml", ".yaml") and p.name != "Makefile":
            continue
        try:
            before = len(found)
            add(p.read_text(encoding="utf-8", errors="replace"))
            found[before:] = [q for q in found[before:] if q.suffix not in (".vml", ".lua", ".py") or q.parent == p.parent]
        except OSError:
            pass
    return [{"path": str(p), "name": str(p.relative_to(root)) if p.is_relative_to(root) else p.name} for p in found]


def reset_machine(name):
    """Start a machine's build environment afresh: Bob's venv and build folders there go (made again next build)."""
    ms = machines()
    m = ms.get(name) if name != "here" else {"os": "linux"}
    if m is None:
        fail(f"no machine called {name}")
    if is_here(m):
        for d in (Path.home() / ".cache" / "bob" / "venv", Path.home() / "bob-build"):
            shutil.rmtree(d, ignore_errors=True)
        step("This computer's build environment is cleared: the next build makes it afresh")
        return
    if (m.get("os") or "").lower() == "windows":
        ps = ('foreach ($d in "$env:LOCALAPPDATA\\bob\\venv", "$HOME\\bob-build", "$HOME\\vml-build") '
              '{ if (Test-Path $d) { Remove-Item -Recurse -Force $d } }; Write-Host cleared')
        code = sh(SSH + [m["host"], powershell(ps)])
    else:
        code = sh(SSH + [m["host"], "rm -rf ~/.cache/bob/venv ~/bob-build ~/vml-build && echo cleared"])
    if code != 0:
        fail(f"couldn't reach {name} to clear it")
    step(f"{name}'s build environment is cleared: the next build there makes it afresh")


def new_recipe(proj):
    """A recipe for a project or an app, with sensible builds: compiled here, compiled on the first Windows machine,
    and a quick export. Beside a project it's recipe.vml; beside a single app, NAME.recipe.vml. Its path is the answer."""
    proj = proj.resolve()
    if proj.is_dir():                                    # a folder: any framework
        return new_folder_recipe(proj)
    if not proj.is_file():
        fail(f"no such file: {proj}")
    folder, name = proj.parent, proj.stem
    form = proj
    if proj.suffix == ".vmlproj":
        text = proj.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"^Name=(.+)$", text, re.M)
        name = m.group(1).strip() if m else name
        m = re.search(r"^Startup=(.+)$", text, re.M) or re.search(r"^Form=(.+)$", text, re.M)
        form = folder / m.group(1).strip() if m else proj
        target = folder / "recipe.vml"
    else:
        target = folder / f"{proj.stem}.recipe.vml"
    if target.exists():
        return str(target)
    head = form.read_text(encoding="utf-8", errors="replace") if form.is_file() else ""
    icon = ""
    m = re.search(r"^Icon=(.+)$", head, re.M)
    if m and (folder / m.group(1).strip()).is_file():
        icon = m.group(1).strip()
    else:
        for ext in (".png", ".svg"):
            for cand in (folder / f"{proj.stem}{ext}", folder / f"{proj.stem.lower()}{ext}"):
                if cand.is_file():
                    icon = cand.name
                    break
            if icon:
                break
    windows = next((k for k, v in machines().items() if (v.get("os") or "").lower() == "windows"), None)
    builds = [{"name": "Linux", "machine": "here", "kind": "compiled"}]
    if windows:
        builds.append({"name": "Windows", "machine": windows, "kind": "compiled"})
    builds.append({"name": "Quick export", "machine": "here", "kind": "export", "platforms": ["linux", "windows"]})
    cfg = {"name": name, "version": f"{form.relative_to(folder).as_posix()}:Version" if re.search(r"^Version=", head, re.M) else "1.0",
           "project": proj.name, "icon": icon, "company": "", "builds": builds}
    target.write_text(vmlrecipe.recipe_to_vml(cfg), encoding="utf-8")
    return str(target)


# --- the machines: this computer's key, who lets it in, and putting a release on them ---------------------------------

def ssh_key(make=False):
    """This computer's public key (the file), or None. make: an ed25519 one is made if there is none (no passphrase:
    builds run unattended, and it never leaves this computer)."""
    d = Path.home() / ".ssh"
    for n in ("id_ed25519", "id_ecdsa", "id_rsa"):
        if (d / (n + ".pub")).is_file():
            return d / (n + ".pub")
    if not make:
        return None
    import getpass
    import socket
    d.mkdir(mode=0o700, exist_ok=True)
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"{getpass.getuser()}@{socket.gethostname()}",
                    "-f", str(d / "id_ed25519")], check=True)
    return d / "id_ed25519.pub"


def ssh_try(host, command, timeout=14, stdin=None):
    """(how it went, what it said). 'ok'; 'nokey': it answers but wants a password; 'stranger': never met, its host key
    isn't known here; 'down': no answer. Never asks anything (BatchMode): a check must not hang on a prompt."""
    try:
        p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", host, command], capture_output=True,
                           text=True, timeout=timeout, input=stdin)
    except subprocess.TimeoutExpired:
        return "down", ""
    err = p.stderr or ""
    if p.returncode == 255:
        if "Permission denied" in err or "Too many authentication failures" in err:
            return "nokey", ""
        if "Host key verification failed" in err:
            return "stranger", ""
        return "down", (err.strip().splitlines() or [""])[-1]
    return "ok", p.stdout


def machine_check(name, m):
    """What Bob can do on a machine, found by asking it: does the key get in, which OS is it really, can it install
    (sudo without a password, on Linux), is anyone signed in at its desktop (to start a program there)."""
    r = {"name": name, "host": m.get("host") or "", "os": m.get("os") or "linux", "reach": "here", "sudo": False, "desk": False,
         "install": str(m.get("install", "")).lower() != "no"}
    if is_here(m):
        r["sudo"] = subprocess.call(["sudo", "-n", "true"], stderr=subprocess.DEVNULL) == 0 if r["os"] != "windows" else True
        r["desk"] = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) or r["os"] == "windows"
        r["says"] = "this computer" + ("" if r["sudo"] else " · sudo wants a password: Bob cannot install here")
        return r
    # (which OS, asked in a way cmd, PowerShell and a Unix shell all take: only Windows answers Windows_NT)
    how, out = ssh_try(r["host"], "echo %OS% $env:OS")
    r["reach"] = how
    if how != "ok":
        r["says"] = {"nokey": "answers, but wants a password: Send key…", "stranger": "not met before: Send key… introduces it",
                     "down": "no answer: asleep, off, or the name is wrong"}[how]
        return r
    r["os"] = "windows" if "Windows_NT" in out else "linux"
    if r["os"] == "windows":
        _, out = ssh_try(r["host"], "quser")
        r["sudo"], r["desk"] = True, "Active" in out
    else:
        _, out = ssh_try(r["host"], "sudo -n true 2>/dev/null && echo SUDO; loginctl list-sessions --no-legend 2>/dev/null | grep -w \"$USER\" | grep -q seat && echo DESK")
        r["sudo"], r["desk"] = "SUDO" in out, "DESK" in out
    r["says"] = "in by key" + ("" if r["sudo"] else " · sudo wants a password: builds yes, installs no") + \
                (" · signed in at the desktop" if r["desk"] else " · nobody signed in")
    return r


def machines_check():
    from concurrent.futures import ThreadPoolExecutor
    ms = machines()
    with ThreadPoolExecutor(max_workers=8) as ex:
        return list(ex.map(lambda kv: machine_check(*kv), ms.items()))


def machine_set(name, host, os_name, install=""):
    name = re.sub(r"[^A-Za-z0-9_.-]", "", name or "")
    if not name:
        fail("a machine needs a name (letters and numbers)")
    ms = machines()
    if name == "here" or not host:
        ms[name] = {"os": os_name or ms.get(name, {}).get("os") or "linux"}
    else:
        ms[name] = {"host": host.strip(), "os": os_name or "linux"}
    if install == "no":
        ms[name]["install"] = "no"
    MACHINES.write_text(vmlrecipe.machines_to_vml(ms), encoding="utf-8")


def machine_remove(name):
    ms = machines()
    if name == "here":
        fail("'here' is this computer: it stays")
    users = [p["name"] for p in projects() if any((b.get("machine") or "here") == name for b in (vmlrecipe.load(p["config"]).get("builds") or []))] if name in ms else []
    if users:
        fail(f"{name} builds {', '.join(users)}: change their recipes first")
    ms.pop(name, None)
    MACHINES.write_text(vmlrecipe.machines_to_vml(ms), encoding="utf-8")


PS_ADD_KEY = r'''
$k = '%KEY%'
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if ($admin) { $f = "$env:ProgramData\ssh\administrators_authorized_keys" }
else { $d = "$env:USERPROFILE\.ssh"; New-Item -ItemType Directory -Force $d | Out-Null; $f = "$d\authorized_keys" }
$have = @(); if (Test-Path $f) { $have = @(Get-Content $f) }
if ($have -contains $k) { Write-Host "It has this key already ($f)." }
else { Add-Content -Path $f -Value $k -Encoding ascii; Write-Host "Key added to $f" }
if ($admin) { icacls $f /inheritance:r /grant "*S-1-5-32-544:F" /grant "*S-1-5-18:F" | Out-Null }
'''


def send_key(name):
    """Give a machine this computer's key, so Bob gets in without a password from then on. Run in a terminal: the
    machine asks for your password there, this once, and you type it to ssh itself (Bob never sees it)."""
    m = machines().get(name)
    if m is None or is_here(m):
        fail(f"{name!r} is not another machine in {MACHINES}")
    pub = ssh_key(make=True)
    key = pub.read_text().strip()
    print(f"Sending this computer's key ({pub}) to {name} ({m['host']}).")
    print("It asks for your password on that machine, this once. If it has not been met before, ssh asks first whether to trust it.\n")
    if (m.get("os") or "linux") == "windows":
        code = sh(["ssh", m["host"], powershell(PS_ADD_KEY.replace("%KEY%", key))])
    else:
        code = sh(["ssh-copy-id", "-i", str(pub), m["host"]])
    how, _ = ssh_try(m["host"], "echo hello")
    print("\n" + ("Done: Bob gets in by key now." if how == "ok" else f"Not in yet ({how}, ssh said {code}). On Windows the OpenSSH Server feature has to be on."))
    return 0 if how == "ok" else 1


SH_INSTALL = r'''
PKG='%PKG%'; VER='%VER%'; URL='%URL%'; SHA='%SHA%'
was=$(dpkg-query -W -f='${Version}' "$PKG" 2>/dev/null)
[ "$was" = "$VER" ] && { echo "SAY has $VER already"; exit 0; }
sudo -n true 2>/dev/null || { echo "SAY sudo wants a password there, so Bob cannot install"; exit 4; }
d=$(mktemp -d) && cd "$d" || exit 9
trap 'cd /; rm -rf "$d"' EXIT
case "$URL" in                                                # (home:NAME, /PATH: a build Bob made and put there itself)
  home:*) mv "$HOME/${URL#home:}" app.deb 2>/dev/null || { echo "SAY the build Bob copied over is not there"; exit 2; } ;;
  /*) cp "$URL" app.deb || { echo "SAY the build is not where Bob left it"; exit 2; } ;;
  *) curl -fsSL --retry 2 -o app.deb "$URL" || { echo "SAY could not fetch it from GitHub"; exit 2; } ;;
esac
echo "$SHA  app.deb" | sha256sum -c - >/dev/null 2>&1 || { echo "SAY it does not match the checksum (the release's, or the build's as Bob made it): not installed"; exit 3; }
PKG=$(dpkg-deb -f app.deb Package); new=$(dpkg-deb -f app.deb Version); was=$(dpkg-query -W -f='${Version}' "$PKG" 2>/dev/null)
# what is running of it now (by the program file, under /opt/PKG), and how the first of them was started and on which
# desktop: to start it again just the same
pids=""; top=""
for p in /proc/[0-9]*; do
  e=$(readlink "$p/exe" 2>/dev/null) || continue
  case "$e" in /opt/$PKG/*) [ "$(stat -c %u "$p")" = "$(id -u)" ] && pids="$pids ${p#/proc/}";; esac
done
for p in $pids; do pp=$(ps -o ppid= -p "$p" | tr -d ' '); case " $pids " in *" $pp "*) ;; *) top=$p;; esac; done
mine=""; a=$$; while [ -n "$a" ] && [ "$a" -gt 1 ]; do case " $pids " in *" $a "*) mine=1;; esac; a=$(ps -o ppid= -p "$a" | tr -d ' '); done
[ -n "$top" ] && { cp "/proc/$top/environ" env0; cp "/proc/$top/cmdline" cmd0; }
sudo -n dpkg -i app.deb >dpkg.log 2>&1 || { echo "SAY dpkg would not install it: $(tail -1 dpkg.log)"; exit 5; }
# what it recommends (it works without them, better with): put in too if not there, quietly, and no failure if not
rec=$(dpkg-deb -f app.deb Recommends 2>/dev/null | tr ',' ' '); need=""
for q in $rec; do dpkg-query -W -f='${Status}' "$q" 2>/dev/null | grep -q "install ok installed" || need="$need $q"; done
[ -n "$need" ] && sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y -q $need >/dev/null 2>&1
r="(it was not running)"
if [ -n "$mine" ]; then r="(it is the program running this: start it again yourself)"
elif [ -n "$top" ]; then
  kill $pids 2>/dev/null
  for i in 1 2 3 4 5 6 7 8 9 10; do alive=""; for p in $pids; do [ -d "/proc/$p" ] && alive=1; done; [ -z "$alive" ] && break; sleep 0.5; done
  mapfile -d '' -t argv < cmd0
  # (all of it cut loose from this login, output and all: anything left holding the line open keeps ssh waiting)
  ( while IFS= read -r -d '' kv; do export "$kv" 2>/dev/null; done < env0; cd "$HOME"; exec setsid "${argv[@]}" ) >/dev/null 2>&1 </dev/null &
  sleep 3; r="but it did not start again: start it from the menu"
  for p in /proc/[0-9]*; do e=$(readlink "$p/exe" 2>/dev/null); case "$e" in /opt/$PKG/*) r="and started again";; esac; done
fi
echo "SAY ${was:-new there}|$new|$r"
'''

PS_INSTALL = r'''
$ProgressPreference = 'SilentlyContinue'
$name = '%NAME%'; $ver = '%VER%'; $url = '%URL%'; $sha = '%SHA%'
function Entry { Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*','HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*','HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*' -ErrorAction SilentlyContinue |
    Where-Object { $_.PSChildName -like '*_is1' -and $_.DisplayName -like "$name*" } | Select-Object -First 1 }
$e = Entry; $was = ''; if ($e) { $was = "$($e.DisplayVersion)" }
if ($was -eq $ver) { Write-Host "SAY has $ver already"; exit 0 }
$f = Join-Path $env:TEMP "bob-$name-Setup.exe"
if ($url -like 'home:*') {                                   # (a build Bob made and put there itself)
    $src = Join-Path $env:USERPROFILE $url.Substring(5)
    if (-not (Test-Path $src)) { Write-Host 'SAY the build Bob copied over is not there'; exit 2 }
    Move-Item $src $f -Force
} else {
    & curl.exe -fsSL --retry 2 -o $f $url
    if ($LASTEXITCODE -ne 0) { Write-Host 'SAY could not fetch it from GitHub'; exit 2 }
}
if ((Get-FileHash $f -Algorithm SHA256).Hash.ToLower() -ne $sha) { Remove-Item $f; Write-Host "SAY it does not match the checksum (the release's, or the build's as Bob made it): not installed"; exit 3 }
# what is running of it now (by the program file, in its folder): stopped by number, and the first started again after
$run = @(); $exe = $null
if ($e -and $e.InstallLocation) {
    $dir = $e.InstallLocation.TrimEnd('\') + '\'
    $run = @(Get-Process | Where-Object { $_.Path -and $_.Path.StartsWith($dir, [StringComparison]::OrdinalIgnoreCase) })
    if ($run.Count) { $exe = ($run | Sort-Object StartTime | Select-Object -First 1).Path }
}
$run | ForEach-Object { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue }
$p = Start-Process $f -ArgumentList '/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART' -Wait -PassThru
Remove-Item $f -ErrorAction SilentlyContinue
if ($p.ExitCode -ne 0) { Write-Host "SAY its installer stopped with code $($p.ExitCode)"; exit 5 }
$e = Entry; $now = '?'; if ($e) { $now = "$($e.DisplayVersion)" }
$r = '(it was not running)'
if ($exe) {                                                  # on the desktop of whoever is signed in: a task, run once, then gone
    $t = "BobStart-$name"
    schtasks /Create /TN $t /TR "`"$exe`"" /SC ONCE /ST 00:00 /IT /F 2>&1 | Out-Null
    schtasks /Run /TN $t 2>&1 | Out-Null
    Start-Sleep 4
    schtasks /Delete /TN $t /F 2>&1 | Out-Null
    $r = 'but it did not start again (is anyone signed in there?)'
    if (Get-Process | Where-Object { $_.Path -eq $exe }) { $r = 'and started again' }
}
if (-not $was) { $was = 'new there' }
Write-Host "SAY $was|$now|$r"
'''


def install_on(cfg_path, cfg, build):
    """Put the released version on your machines: each fetches the installer from the GitHub release itself, checks it
    against the checksum GitHub holds, installs it, and starts the program again if it was running. Machine by machine,
    carrying on past one that is asleep; the last line says how many went well."""
    version = version_of(cfg_path, cfg)
    if build.get("local"):
        return install_local(cfg_path, cfg, build, version)
    rel = next((b for b in cfg.get("builds") or [] if b.get("kind") == "github" and (not build.get("from") or b["name"] == build["from"])), None)
    if rel is None:
        fail("an install takes a release: this recipe has no GitHub release build" + (f" called {build['from']!r}" if build.get("from") else ""))
    tag = (rel.get("tag") or "v{version}").format(version=version)
    repo = rel.get("assets_repo") or rel.get("repo") or ((gh_json("repo", "view", "--json", "nameWithOwner") or {}).get("nameWithOwner") or "")
    step(f"{cfg.get('name')} {version}: on your machines, from the release {tag}" + (f" ({repo})" if repo else ""))
    back = gh_json("api", f"repos/{repo}/releases/tags/{tag}") if repo else None
    if not back or not back.get("assets"):
        fail(f"{tag} is not released yet (nothing on GitHub by that name): release it first")
    files = {a["name"]: (a.get("browser_download_url") or "", str(a.get("digest") or "").replace("sha256:", "")) for a in back["assets"]}
    pick = {"linux": next((n for n in files if n.endswith(".deb")), None),
            "windows": next((n for n in files if n.lower().endswith("setup.exe")), None)}
    ms = machines()
    names = build.get("machines") or [n for n in ms if str(ms[n].get("install", "")).lower() != "no"]
    asleep = []
    good, bad = 0, []
    for name in names:
        m = ms.get(name)
        if m is None:
            print(f"  {name}: no machine by that name in {MACHINES}", flush=True)
            bad.append(name)
            continue
        osn = m.get("os") or "linux"
        f = pick.get(osn)
        if not f:
            print(f"  {name}: the release has no {'.deb' if osn == 'linux' else 'Setup.exe'} for it", flush=True)
            bad.append(name)
            continue
        url, sha = files[f]
        if not sha:
            print(f"  {name}: GitHub gives no checksum for {f}, so Bob will not install it unchecked", flush=True)
            bad.append(name)
            continue
        print(f"  {name}: {f}…", flush=True)
        fill = lambda s: s.replace("%PKG%", cfg.get("package") or (cfg.get("name") or "").lower()).replace("%NAME%", cfg.get("name") or "") \
                          .replace("%VER%", version).replace("%URL%", url).replace("%SHA%", sha)
        try:
            if osn == "windows":
                argv = [*SSH, m["host"], powershell(fill(PS_INSTALL))] if not is_here(m) else ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", fill(PS_INSTALL)]
                p = subprocess.run(argv, capture_output=True, text=True, timeout=600)
            else:
                p = subprocess.run(["bash", "-s"] if is_here(m) else [*SSH, m["host"], "bash -s"], input=fill(SH_INSTALL), capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            print(f"  {name}: gave up after ten minutes", flush=True)
            bad.append(name)
            continue
        say = next((l[4:].strip() for l in reversed((p.stdout or "").splitlines()) if l.startswith("SAY ")), "")
        if p.returncode == 255 and not say:
            say = "no answer over SSH (asleep? or no key: see Machines)"
        elif not say:
            say = "stopped without saying why: " + ((p.stderr or p.stdout or "").strip().splitlines() or ["?"])[-1][:160]
        if say.count("|") == 2:
            was, now, r = say.split("|")
            say = f"{was} -> {now} {r}"
        print(f"  {name}: {say}", flush=True)
        if p.returncode == 0:
            good += 1
        elif p.returncode == 255 and build.get("auto"):      # (after a release: one that's asleep is no failure of the release)
            asleep.append(name)
        else:
            bad.append(name)
    s = int(time.time() - STARTED)
    if asleep:
        names = [n for n in names if n not in asleep]
        print(f"  not reached, so not done: {', '.join(asleep)} (Bob's Machines says why)", flush=True)
    if bad:
        fail(f"{good} of {len(names)} done; not {', '.join(bad)} ({s}s)")
    step(f"Done in {s // 60}m {s % 60:02d}s: {cfg.get('name')} {version} is on {', '.join(names)}")


def install_local(cfg_path, cfg, build, version):
    """Put a build made on your own machines onto them, with no release: the installer that build just left in its
    results (a .deb from a Linux build, a Setup.exe from a Windows one) goes to each machine of that kind, is checked
    there against the checksum of the file as Bob made it, installed, and the program started again if it was
    running. Same version or not: this is for trying a change, so it installs over what is there."""
    import hashlib
    b = next((x for x in cfg.get("builds") or [] if x["name"] == build["local"]), None)
    if b is None or b.get("kind", "compiled") != "compiled":
        fail(f"{build['local']!r} is not one of this recipe's own builds of the program")
    osn = (where(b)[1].get("os") or "linux").lower()
    found = sorted(out_dir(cfg, b).glob("*.deb" if osn == "linux" else "*[Ss]etup.exe"), key=lambda f: f.stat().st_mtime)
    if not found:
        fail(f"{b['name']} has left no {'.deb' if osn == 'linux' else 'Setup.exe'} in {out_dir(cfg, b)}: build it first")
    f = found[-1]
    age = int(time.time() - f.stat().st_mtime)
    h = hashlib.sha256()
    with open(f, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    sha = h.hexdigest()
    ms = machines()
    names = [n for n in ms if (ms[n].get("os") or "linux").lower() == osn and str(ms[n].get("install", "")).lower() != "no"]
    step(f"{cfg.get('name')} {version}: {f.name} (built {age // 60}m {age % 60:02d}s ago) onto {', '.join(names) or 'no machine'}")
    good, bad, asleep = 0, [], []
    for name in names:
        m = ms[name]
        print(f"  {name}: {f.name}…", flush=True)
        if is_here(m):
            url = str(f)
        else:
            there = f"bob-in-{f.name}"
            c = subprocess.run(["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", str(f), f"{m['host']}:{there}"],
                               capture_output=True, text=True)
            if c.returncode != 0:
                print(f"  {name}: could not copy it there (asleep? or no key: see Machines)", flush=True)
                asleep.append(name)
                continue
            url = "home:" + there
        fill = lambda t: t.replace("%PKG%", cfg.get("package") or (cfg.get("name") or "").lower()).replace("%NAME%", cfg.get("name") or "") \
                          .replace("%VER%", "(a local build)").replace("%URL%", url).replace("%SHA%", sha)
        try:
            if osn == "windows":
                argv = [*SSH, m["host"], powershell(fill(PS_INSTALL))] if not is_here(m) else ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", fill(PS_INSTALL)]
                r = subprocess.run(argv, capture_output=True, text=True, timeout=600)
            else:
                r = subprocess.run(["bash", "-s"] if is_here(m) else [*SSH, m["host"], "bash -s"], input=fill(SH_INSTALL), capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            print(f"  {name}: gave up after ten minutes", flush=True)
            bad.append(name)
            continue
        say = next((l[4:].strip() for l in reversed((r.stdout or "").splitlines()) if l.startswith("SAY ")), "")
        if r.returncode == 255 and not say:
            say = "no answer over SSH (asleep? or no key: see Machines)"
        elif not say:
            say = "stopped without saying why: " + ((r.stderr or r.stdout or "").strip().splitlines() or ["?"])[-1][:160]
        if say.count("|") == 2:
            was, now, how = say.split("|")
            say = f"{was} -> {now} {how}"
        print(f"  {name}: {say}", flush=True)
        if r.returncode == 0:
            good += 1
        elif r.returncode == 255:
            asleep.append(name)
        else:
            bad.append(name)
    s2 = int(time.time() - STARTED)
    if asleep:
        print(f"  not reached, so not done: {', '.join(asleep)} (Bob's Machines says why)", flush=True)
    if bad:
        fail(f"{good} of {len(names)} done; not {', '.join(bad)} ({s2}s)")
    step(f"Done in {s2 // 60}m {s2 % 60:02d}s: this build of {cfg.get('name')} is on {', '.join(n for n in names if n not in asleep) or 'no machine'}")


def _queue_build(a):
    """Hand a build to Bob's window instead of running it here: drop a job file Bob picks up, and open Bob if it's
    shut. So every build the API starts shows up live in Bob (what the person watches), not off in a headless shell."""
    if not a.config or not a.build:
        fail("--queue needs --config and --build")
    inbox = Path.home() / ".cache" / "bob" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    job = {"recipe": os.path.abspath(a.config), "build": a.build, "mode": "edge" if a.edge else "build"}
    (inbox / f"{int(time.time() * 1000)}.json").write_text(json.dumps(job), encoding="utf-8")
    alive = Path.home() / ".cache" / "bob" / "ui.alive"
    up = alive.is_file() and (time.time() - alive.stat().st_mtime) < 6      # Bob touches this ~every 1.5s while open
    opened = False
    if not up:
        bob = Path(__file__).resolve().parents[2] / "apps" / "bob" / "Bob.vml"
        try:
            subprocess.Popen([str(bob)], cwd=str(bob.parents[2]), start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
            opened = True
        except Exception as exc:
            print(json.dumps({"queued": True, "build": a.build, "mode": job["mode"], "bob_error": str(exc)}))
            return
    print(json.dumps({"queued": True, "build": a.build, "mode": job["mode"],
                      "bob": "opening" if opened else "already open", "note": "watch it in Bob's window"}))


def main():
    ap = argparse.ArgumentParser(description="Run a project's build, here or on another machine")
    ap.add_argument("--config", help="the project's recipe.vml")
    ap.add_argument("--build", help="which of its builds (by name)")
    ap.add_argument("--list", action="store_true", help="the project's builds and machines, as JSON")
    ap.add_argument("--projects", action="store_true", help="every recipe.vml in the repo, as JSON")
    ap.add_argument("--machines", action="store_true", help="the machines, as JSON")
    ap.add_argument("--candidates", action="store_true", help="projects and apps in the repo without a recipe yet, as JSON")
    ap.add_argument("--new", metavar="PROJECT", help="make a recipe for a project (.vmlproj), an app (.vml) or any project folder: its path")
    ap.add_argument("--files", metavar="RECIPE", help="the files a recipe's builds use, as JSON (for Bob's recipe editor)")
    ap.add_argument("--reset", metavar="MACHINE", help="clear a machine's build environment (venv, build folders)")
    ap.add_argument("--json", metavar="RECIPE", help="a recipe as JSON (for anything that wants JSON)")
    ap.add_argument("--to-vml", metavar="RECIPE_JSON", help="a JSON recipe (bob.json) as VML, written beside it")
    ap.add_argument("--machines-check", action="store_true", help="ask every machine what Bob can do there, as JSON")
    ap.add_argument("--machine-set", metavar="NAME", help="add or change a machine (with --host and --os)")
    ap.add_argument("--host", default="", help="(--machine-set: its name in ~/.ssh/config, or user@address)")
    ap.add_argument("--os", default="", help="(--machine-set: linux or windows)")
    ap.add_argument("--installs", default="", help="(--machine-set: no = releases are not put on this machine)")
    ap.add_argument("--install", action="store_true", help="put the project's released version on the machines (those not marked Install=no): what Bob's Auto install does after a release")
    ap.add_argument("--install-local", metavar="BUILD", help="put what one of the project's own builds just made (its .deb or Setup.exe) on the machines of that kind, with no release")
    ap.add_argument("--machine-remove", metavar="NAME", help="take a machine off the list")
    ap.add_argument("--key", action="store_true", help="this computer's public SSH key, as JSON (--make: made if there is none)")
    ap.add_argument("--make", action="store_true")
    ap.add_argument("--send-key", metavar="MACHINE", help="give a machine this computer's key (in a terminal: it asks for your password there, once)")
    ap.add_argument("--stop", action="store_true")
    ap.add_argument("--no-install", action="store_true", help="(script builds: {install} becomes --no-install)")
    ap.add_argument("--edge", action="store_true",
                    help="publish this computer's builds as the rolling 'build' pre-release (a quiet upstream "
                         "build: no pill, offered only on a version-click) instead of cutting a release")
    ap.add_argument("--queue", action="store_true",
                    help="don't build here: drop the build into Bob's window (opening Bob if it's shut) so it runs "
                         "there where you can watch it - how TopCat/the API start a build")
    a = ap.parse_args()
    if a.queue:
        _queue_build(a)
        return
    if a.projects:
        print(json.dumps(projects()))
        return
    if a.machines:
        print(json.dumps(machines()))
        return
    if a.machines_check:
        print(json.dumps(machines_check()))
        return
    if a.machine_set:
        machine_set(a.machine_set, a.host, a.os, a.installs)
        return
    if a.machine_remove:
        machine_remove(a.machine_remove)
        return
    if a.key:
        k = ssh_key(make=a.make)
        print(json.dumps({"file": str(k or ""), "key": k.read_text().strip() if k else ""}))
        return
    if a.send_key:
        sys.exit(send_key(a.send_key))
    if a.candidates:
        print(json.dumps(candidates()))
        return
    if a.files:
        print(json.dumps(recipe_files(a.files)))
        return
    if a.reset:
        reset_machine(a.reset)
        return
    if a.new:
        print(new_recipe(Path(a.new)))
        return
    if a.json:
        print(json.dumps(vmlrecipe.load(a.json), indent=2))
        return
    if a.to_vml:
        src = Path(a.to_vml)
        dest = src.with_name("recipe.vml" if src.name == "bob.json" else src.name.replace(".bob.json", ".recipe.vml"))
        dest.write_text(vmlrecipe.recipe_to_vml(vmlrecipe.load(src)), encoding="utf-8")
        print(dest)
        return
    if not a.config:
        ap.error("--config is needed")
    cfg_path, cfg = recipe(a.config)
    # A recipe outside Visualised's own repository (Kato has its own) is tagged, pushed and followed THERE: a tag put on
    # this repository in its name is a release of the wrong thing.
    global GITDIR
    top = subprocess.run(["git", "-C", str(Path(cfg_path).resolve().parent), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    GITDIR = Path(top.stdout.strip()) if top.returncode == 0 and top.stdout.strip() else REPO
    if a.list:
        ms = machines()
        out = []
        for b in cfg.get("builds") or []:
            m = ms.get(b.get("machine") or "here", {}) if b.get("kind") not in ("github", "install") else {"os": b.get("kind")}
            out.append({"name": b["name"], "machine": ", ".join(b.get("machines") or list(ms)) if b.get("kind") == "install" else
                        b.get("machine") or "here" if b.get("kind") != "github" else "GitHub",
                        "host": m.get("host") or "",
                        "os": m.get("os") or "", "kind": b.get("kind", "compiled"),
                        "uses_install": "{install}" in b.get("run", ""),
                        "tag": (b.get("tag") or "v{version}").format(version=version_of(cfg_path, cfg)) if b.get("kind") == "github" else "",
                        "fix": b.get("kind") == "github" and incremental(b, version_of(cfg_path, cfg)),
                        # released from this computer's builds, with no workflow on GitHub to build it
                        "local": b.get("kind") == "github" and bool(b.get("assets")) and not b.get("workflow"),
                        "out": os.path.expanduser(b["results"]) if b.get("results") and b.get("kind") == "script" else str(out_dir(cfg, b))})
        print(json.dumps({"name": cfg.get("name"), "version": version_of(cfg_path, cfg), "builds": out,
                          "machines_file": str(MACHINES)}))
        return
    if a.install:
        install_on(cfg_path, cfg, {"name": "Install", "kind": "install", "auto": True})
        return
    if a.install_local:
        install_on(cfg_path, cfg, {"name": "Install", "kind": "install", "auto": True, "local": a.install_local})
        return
    build = next((b for b in cfg.get("builds") or [] if b["name"] == a.build), None)
    if build is None:
        fail(f"no build called {a.build!r} in {cfg_path}")
    if a.stop:
        stop(cfg_path, cfg, build)
    elif a.edge:
        if build.get("kind") != "github":
            fail("--edge publishes a GitHub build's local artifacts as the rolling 'build'; this build isn't a GitHub one")
        build_release(cfg_path, cfg, build, version_of(cfg_path, cfg))
    else:
        run_build(cfg_path, cfg, build, install=not a.no_install)


if __name__ == "__main__":
    main()
