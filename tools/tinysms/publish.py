#!/usr/bin/env python3
"""Put the TinySMS app Bob last built on tiny-sms.uk, as the download.

    python3 tools/tinysms/publish.py VERSION

Refuses an app that isn't VERSION (build Android first). Copies it to tw1 and checks what the site then serves.
"""
import shutil
import re
import hashlib, subprocess, sys, zipfile
from pathlib import Path

APK = Path.home() / ".cache/bob/TinySMS/Android/TinySMS.apk"
HOST = "tw1"
WHERE = "/var/www/html/tiny-sms.uk/public_html/downloads/TinySMS.apk"
URL = "https://tiny-sms.uk/downloads/TinySMS.apk"


def main(argv):
    if len(argv) != 1:
        print(__doc__); return 2
    version = argv[0]
    # the app says its version in two places (the Window's Version, and VERSION in its script, which is what it
    # shows and tells the server): out of step, a phone shows the old number for the new app
    src = Path(__file__).resolve().parents[2] / "apps" / "TinySMS.vml"
    said = re.search(r'^VERSION = "([^"]+)"', src.read_text(encoding="utf-8"), re.M)
    if not said or said.group(1) != version:
        print(f"TinySMS.vml's script says VERSION = {said.group(1) if said else '?'}, but its Version is {version}: make them the same, build Android, then press this again."); return 1
    if not APK.is_file():
        print(f"There's no app to offer yet ({APK}): build Android first."); return 1
    with zipfile.ZipFile(APK) as z:
        if version.encode("utf-16-le") not in z.read("AndroidManifest.xml"):
            print(f"The app Bob last built isn't {version}: build Android, then press this again."); return 1
    mine = hashlib.sha256(APK.read_bytes()).hexdigest()
    safe = re.sub(r"[^0-9A-Za-z.]", "", version)
    kept = WHERE.replace("TinySMS.apk", f"TinySMS-{safe}.apk")
    shutil.copy2(APK, APK.with_name(f"TinySMS-{safe}.apk"))               # and here, beside Bob's own
    for cmd in (["scp", "-q", str(APK), f"{HOST}:/tmp/TinySMS.apk"],
                # the newest is TinySMS.apk, and each version stays beside it under its own name (TinySMS-2.12.apk),
                # so a later build never writes over one that is out there
                ["ssh", HOST, f"sudo install -o www-data -g www-data -m 644 /tmp/TinySMS.apk {WHERE} && "
                              f"sudo install -o www-data -g www-data -m 644 /tmp/TinySMS.apk {kept} && rm /tmp/TinySMS.apk"]):
        done = subprocess.run(cmd, capture_output=True, text=True)
        if done.returncode != 0:
            print("It didn't get there: " + (done.stderr or done.stdout).strip()[-300:]); return 1
    got = subprocess.run(["curl", "-fsS", "--max-time", "60", URL + "?v=" + version], capture_output=True)   # (the site turns Python's own fetch away)
    theirs = hashlib.sha256(got.stdout).hexdigest()
    if theirs != mine:
        print(f"Copied, but {URL} isn't serving it (a cache?)."); return 1
    print(f"TinySMS {version} ({APK.stat().st_size // 1024} KB) is at {URL}")
    print(f"    kept as {URL.replace('TinySMS.apk', 'TinySMS-' + safe + '.apk')}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
