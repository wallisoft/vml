# Machines and SSH

**[Home](Home.md)** · **[Getting started](Getting-Started.md)** · **[Recipes](Recipes.md)** · **[GitHub](GitHub.md)**

## Introduction

Bob builds on any machine he can reach over SSH without a password: he sends your project's source, builds it there, and brings the results back. This page adds a Windows PC and a Linux box.

## The Machines screen

**Project ▾ > Machines…** lists the machines and asks each one what Bob can do there:

- **✓ in by key**: Bob gets in without a password. **✗** says why not: it wants a password (no key yet), it has not been met before, or there is no answer.
- **sudo wants a password**: Bob can build there but cannot install (Linux).
- **signed in at the desktop**: Bob can start a program there after installing it.

**New**, a name, `user@address` (or a name from `~/.ssh/config`), **Save**. The OS is found by asking, once Bob is in.

**Send key…** gives the machine this computer's key. A terminal opens and the machine asks for your password there, once: you type it to SSH itself, so Bob never sees a password and keeps none. From then on it is the key. A machine with no password login over SSH: **Copy a … command for it** gives one line to paste there instead, for the kind of machine picked in the list (a terminal on Linux, PowerShell on Windows).

The key shown is the public half: safe to show and to paste. The private half stays in `~/.ssh` on this computer. **Make a key** appears if this computer has none.

The list is kept in `~/.config/bob/machines.vml` (`@Machine a8`, `Host=a8`, `OS=windows`), should you want it as text. A recipe's build says which machine with `Machine=a8`.

## Auto install releases

Tick **Auto install releases** (beside Stop, on any project with a GitHub release) and a release that goes green is then put on your machines, on the same card and in the same log. Each machine fetches the installer from the GitHub release itself (the `.deb`, or `Setup.exe`), checks it against the checksum GitHub holds, installs it, and starts the program again if it was running. One that is asleep is passed over and named; one that has the version already is left alone.

**Configure…** opens the Machines screen: untick **Releases go on this machine** for any that should be left out (`Install=no` in the file).

By hand, any time: `python3 tools/bob/run.py --config path/to/recipe.vml --install`. A recipe can also have it as a card of its own (`@Build Install`, `Kind=install`, and `Machines=` to say which).

## Step 1: A Windows PC

On the PC, in PowerShell **as administrator**:

```
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Start-Service sshd
Set-Service -Name sshd -StartupType Automatic
```

Give it this computer's key. If you sign in to the PC as an administrator, the key goes in a shared file:

```
notepad C:\ProgramData\ssh\administrators_authorized_keys
```

Paste the line from `cat ~/.ssh/id_ed25519.pub` on this computer (make a key first with `ssh-keygen -t ed25519` if you haven't one), save, then:

```
icacls C:\ProgramData\ssh\administrators_authorized_keys /inheritance:r /grant "Administrators:F" /grant "SYSTEM:F"
```

(Not an administrator? The key goes in `C:\Users\YOU\.ssh\authorized_keys` instead.)

## Step 2: A name for it

On this computer, in `~/.ssh/config`:

```
Host a8
    HostName 192.168.1.50
    User steve
```

Try it: `ssh a8 hostname` should answer with the PC's name, no password asked. That's all Bob needs: the first build there installs Python (with winget) and its own build tools, so it takes a few minutes longer; the ones after are quicker.

## Step 3: A Linux box

Linux has SSH already. Copy your key across (`ssh-copy-id box`), add a `Host box` to `~/.ssh/config`, and on the box `sudo apt install python3-venv python3-dev patchelf`. Then in machines.vml:

```
@Machine box
Host=box
OS=linux
```

## Good to know

- **Awake?** Bob asks each machine as he opens a project: a card says *on a8: asleep?* if it doesn't answer. Wake it and pick the project again.
- **Windows Defender** scans everything a compiler writes, which slows a build several times over. Bob asks it to skip his build folders; that needs the build to run as an administrator, and is quietly skipped otherwise.
- **One at a time per machine**: a second build for a busy machine waits its turn.
