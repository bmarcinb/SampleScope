#!/usr/bin/env python3
"""Build the release downloads: one zip per platform.

    python tools/package.py                       # uses the VERSION file
    python tools/package.py --version 1.0.0       # must match VERSION (the release workflow passes the tag)

Writes dist/SampleScope-<version>-windows.zip, dist/SampleScope-<version>-macos.zip and
dist/RELEASE_NOTES.md (from CHANGELOG.md). Each zip holds one folder, SampleScope-<version>/, with only
what that platform needs. macOS launchers are stored executable (Unix mode 755) so they run after
unzipping; Windows .bat files are stored with CRLF line endings.
"""
import argparse
import os
import re
import sys
import time
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

COMMON = ["screen_bridge.py", "usb_audio.py", "audio_route.py", "beat_player.py", "samplescope.html", "requirements.txt",
          "requirements-beats.txt", "README.md", "LICENSE", "VERSION", "docs/PROTOCOL.md"]
PLATFORM = {"windows": ["install.bat", "start.bat"], "macos": ["install.command", "start.command"]}

START_HERE = {
    "windows": """SampleScope {v} for Windows
================================

1. On the MPC Sample: SHIFT + PAD 8 (MIDI CONFIG) > Dev Enhancements (Beta) > turn on Remote Screen.
   Note the password it shows. Also set the MIDI port to USB and Pad MIDI In to On.
2. Install Python 3.10+ from https://www.python.org/downloads/ (tick "Add python.exe to PATH").
3. Double-click install.bat (once).
4. Double-click start.bat and type the Remote Screen password.
   Your browser opens http://127.0.0.1:8765/ - use Chrome or Edge.

Windows 10 and the MPC says "Address: Not Connected"? See Troubleshooting in README.md.
Full guide: README.md   -   https://github.com/bmarcinb/SampleScope
""",
    "macos": """SampleScope {v} for macOS
==============================

1. On the MPC Sample: SHIFT + PAD 8 (MIDI CONFIG) > Dev Enhancements (Beta) > turn on Remote Screen.
   Note the password it shows. Also set the MIDI port to USB and Pad MIDI In to On.
2. Install Python 3.10+ from https://www.python.org/downloads/ (or: brew install python).
3. Double-click install.command (once).
   macOS may say it is from an unidentified developer: right-click it > Open > Open.
4. Double-click start.command and type the Remote Screen password.
   When macOS asks if Terminal may use the microphone, click Allow (that is how macOS guards the
   MPC's USB audio input). The page opens in Chrome or Edge (Safari can't show the pads).

Full guide: README.md   -   https://github.com/bmarcinb/SampleScope
""",
}


def read(rel):
    with open(os.path.join(ROOT, rel), "rb") as f:
        return f.read()


def add(z, arc, data, executable=False):
    zi = zipfile.ZipInfo(arc, date_time=time.localtime()[:6])
    zi.create_system = 3                                  # Unix, so the mode bits below are honoured
    zi.external_attr = ((0o100755 if executable else 0o100644) & 0xFFFF) << 16
    zi.compress_type = zipfile.ZIP_DEFLATED
    z.writestr(zi, data)


def eol(data, crlf):
    data = data.replace(b"\r\n", b"\n")
    return data.replace(b"\n", b"\r\n") if crlf else data


def changelog_section(version):
    try:
        text = read("CHANGELOG.md").decode()
    except OSError:
        return ""
    m = re.search(r"^## \[?%s\]?.*?$(.*?)(?=^## |\Z)" % re.escape(version), text, re.M | re.S)
    return m.group(1).strip() if m else ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", help="expected version (fails if it differs from the VERSION file)")
    ap.add_argument("--out", default=os.path.join(ROOT, "dist"))
    args = ap.parse_args()

    version = read("VERSION").decode().strip()
    if args.version and args.version != version:
        sys.exit("Version mismatch: tag says %s but VERSION says %s" % (args.version, version))
    os.makedirs(args.out, exist_ok=True)
    top = "SampleScope-%s/" % version

    assets = sorted(f for f in os.listdir(os.path.join(ROOT, "assets")) if not f.startswith("."))
    made = []
    for plat in ("windows", "macos"):
        path = os.path.join(args.out, "SampleScope-%s-%s.zip" % (version, plat))
        with zipfile.ZipFile(path, "w") as z:
            for rel in COMMON:
                add(z, top + rel, read(rel))
            for a in assets:
                add(z, top + "assets/" + a, read("assets/" + a))
            for rel in PLATFORM[plat]:
                add(z, top + rel, eol(read(rel), crlf=(plat == "windows")), executable=(plat == "macos"))
            note = START_HERE[plat].format(v=version).encode()
            add(z, top + "START HERE.txt", eol(note, crlf=(plat == "windows")))
        made.append((plat, path, os.path.getsize(path)))

    notes = changelog_section(version)
    with open(os.path.join(args.out, "RELEASE_NOTES.md"), "w") as f:
        f.write("## Downloads\n\n")
        f.write("| | |\n|---|---|\n")
        f.write("| **Windows 10/11** | `SampleScope-%s-windows.zip` — unzip, double-click `install.bat`, then `start.bat` |\n" % version)
        f.write("| **macOS** | `SampleScope-%s-macos.zip` — unzip, double-click `install.command`, then `start.command` "
                "(first time: right-click → Open) |\n\n" % version)
        f.write("Needs an Akai MPC Sample on firmware 1.4+, Python 3.10+, and Chrome or Edge. "
                "Each zip has a **START HERE.txt** with the steps.\n\n")
        if notes:
            f.write("## What's new\n\n" + notes + "\n")
    for plat, path, size in made:
        print("%-8s %s  (%.1f KB)" % (plat, os.path.relpath(path, ROOT), size / 1024))
    print("notes    %s" % os.path.relpath(os.path.join(args.out, "RELEASE_NOTES.md"), ROOT))


if __name__ == "__main__":
    main()
