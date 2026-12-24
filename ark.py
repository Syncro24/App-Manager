#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ran
# This program is free software: you can redistribute it and/or modify it under the terms of
# the GNU General Public License as published by the Free Software Foundation, either
# version 3 of the License, or (at your option) any later version. See the LICENSE file.
"""
ark - a small "Apps & features" style manager for Linux desktops.

  My apps page : your apps (pacman packages with a launcher entry + Flatpaks),
                  search, sort, multi-select, details, uninstall with a preview.
  Get apps tab  : search official repos, Flathub and (optionally) the AUR, see where
                  each result comes from and how trustworthy it is, preview, install.
  From file tab : install things you downloaded in a browser (AppImage, .pkg.tar.zst,
                  Flatpak files) and find safer versions of .deb / .rpm downloads.
  Storage tab   : drives and usage bars, USB mount/eject, SMART health, one-click cleanup.

It is a standalone program. It installs into ~/.local and does not touch any
desktop-shell files, so shell updates / reinstalls cannot wipe it.

    python3 ark.py --install      install launcher entry + command
    python3 ark.py --uninstall    remove them again
    python3 ark.py                just run it

Needs: python3 + tk   (Arch: sudo pacman -S tk)
AUR installs additionally need an AUR helper (paru or yay).
"""
from __future__ import annotations

import fnmatch
import codecs
import configparser
import fcntl
import glob
import base64
import gzip
import urllib.request
import hashlib
import json
import os
import pty
import queue
import re
import shlex
import shutil
import struct
import subprocess
import sys
import termios
import threading
import time
import traceback
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:  # allow --help / --install without Tk
    tk = ttk = messagebox = filedialog = None

APP_NAME = "ark"
VERSION = "0.18.0"

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "ark-manager"
CONFIG_PATH = CONFIG_DIR / "config.json"
INSTALL_DIR = Path.home() / ".local/share/ark-manager"
BIN_PATH = Path.home() / ".local/bin/ark-manager"
DESKTOP_PATH = Path.home() / ".local/share/applications/ark-manager.desktop"

# Packages the GUI refuses to remove (removing them can break the system or the desktop).
# Use a terminal if you really mean it.
PROTECTED_EXACT = {
    "base", "pacman", "glibc", "systemd", "bash", "coreutils", "sudo", "polkit",
    "quickshell", "hyprland", "niri", "sway", "mangowc", "mango", "sddm", "greetd",
    "python", "tk", "networkmanager", "pipewire", "wireplumber", "mesa", "xorg-xwayland",
    "flatpak",
}
PROTECTED_GLOBS = ("linux", "linux-*")

# Repos run by Arch itself, and by well-known derivatives. Anything else is "third-party".
OFFICIAL_REPOS = {"core", "extra", "multilib", "core-testing", "extra-testing",
                  "multilib-testing"}
DISTRO_REPO_GLOBS = ("cachyos*", "endeavouros", "garuda")

# ----------------------------------------------------------------------------
# Colours
# ----------------------------------------------------------------------------
BG = "#14151b"
PANEL = "#1b1d26"
FG = "#e4e6f0"
SOFT = "#b4b8cc"
MUTED = "#8b90a7"
ACCENT = "#7c9cff"
SEL = "#2c3558"
DANGER = "#cf3f55"
C_REPO = "#b4c3ff"     # official / distro repos
C_FLATPAK = "#86e0b0"  # Flathub
C_AUR = "#f2c56e"      # AUR / third-party
C_BAD = "#f08a96"      # out of date
THUMB = "#4a5280"     # scrollbar handle
THUMB_HI = "#7c9cff"  # scrollbar handle when hovered/dragged
PANEL2 = "#222533"      # disabled buttons
DISABLED_FG = "#6a708a"
FLATPAK_EXPORT_DIRS = (Path.home() / ".local/share/flatpak/exports/share",
                       Path("/var/lib/flatpak/exports/share"))


# ----------------------------------------------------------------------------
# Helpers (no GUI)
# ----------------------------------------------------------------------------
def run(cmd, **kw):
    """Run a command with a fixed English locale so output is parseable."""
    env = dict(os.environ, LC_ALL="C", LANG="C")
    if "input" not in kw:
        kw.setdefault("stdin", subprocess.DEVNULL)  # nothing may sit waiting for an answer
    return subprocess.run(cmd, capture_output=True, text=True, env=env, **kw)


def log_error(text: str) -> None:
    """Append to ~/.cache/ark-manager/error.log; logging must never break the app."""
    print(text, file=sys.stderr)
    try:
        path = CACHE_DIR / "ark-manager" / "error.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.ctime()} (v{VERSION})\n{text}\n")
    except OSError:
        pass


def is_protected(pkg: str) -> bool:
    """Built-in protected packages plus any patterns in config.json ("protected_extra")."""
    extra = load_config().get("protected_extra", [])
    globs = PROTECTED_GLOBS + tuple(g for g in extra if isinstance(g, str))
    return pkg in PROTECTED_EXACT or any(fnmatch.fnmatch(pkg, g) for g in globs)


def human(n: float) -> str:
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


_UNITS = {
    "B": 1, "BYTES": 1,
    "KIB": 1024, "MIB": 1024 ** 2, "GIB": 1024 ** 3, "TIB": 1024 ** 4,
    "KB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3, "TB": 1000 ** 4,
}


def parse_size(text: str) -> int:
    m = re.search(r"([\d.,]+)\s*([A-Za-z]+)", (text or "").replace("\xa0", " "))
    if not m:
        return 0
    try:
        num = float(m.group(1).replace(",", ""))
    except ValueError:
        return 0
    return int(num * _UNITS.get(m.group(2).upper(), 1))


_MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


def parse_date(text: str) -> str:
    """Turn pacman's '%c' style date into YYYY-MM-DD (falls back to the raw text)."""
    mon = re.search(r"\b(" + "|".join(_MONTHS) + r")\b", text)
    year = re.search(r"\b(\d{4})\b", text)
    day = re.search(r"(?<![:\d])(\d{1,2})(?![:\d])", text)
    if mon and year and day:
        return f"{year.group(1)}-{_MONTHS[mon.group(1)]:02d}-{int(day.group(1)):02d}"
    return text.strip()


def rel_time(ts: float, now: float | None = None) -> str:
    secs = max(0.0, (now or time.time()) - float(ts))
    for unit, length in (("year", 31557600), ("month", 2629800), ("day", 86400),
                         ("hour", 3600), ("minute", 60)):
        n = int(secs // length)
        if n >= 1:
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return "just now"


def parse_pacman_qi(text: str) -> list[dict]:
    """Parse the output of `pacman -Qi` (C locale) into dicts."""
    pkgs = []
    for block in re.split(r"\n\s*\n", text.strip()):
        fields: dict[str, str] = {}
        key = None
        for line in block.splitlines():
            m = re.match(r"^(\S[^:]*?)\s*:\s?(.*)$", line)
            if m and not line.startswith(" "):
                key = m.group(1)
                fields[key] = m.group(2)
            elif key:
                fields[key] += " " + line.strip()
        if "Name" in fields:
            pkgs.append(fields)
    return pkgs


def read_desktop(path: str) -> tuple[str, bool, str]:
    """Return (display name, hidden?, Categories= value) of a .desktop file."""
    name, cats, hidden, in_entry = "", "", False, False
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("["):
                    in_entry = line == "[Desktop Entry]"
                    continue
                if not in_entry:
                    continue
                if line.startswith("Name=") and not name:
                    name = line[5:].strip()
                elif line.startswith("Categories=") and not cats:
                    cats = line[11:].strip()
                elif line.lower() in ("nodisplay=true", "hidden=true"):
                    hidden = True
                elif line.startswith("Type=") and line[5:].strip() != "Application":
                    hidden = True
    except OSError:
        hidden = True
    return name, hidden, cats


# the order categories are shown in, and the rules (first match wins) that pick one
CATEGORY_ORDER = ("Internet", "Media", "Games", "Graphics", "Office", "Development",
                  "Education & Science", "System & Utilities", "Other")
CATEGORY_RULES = (
    ("Games", {"Game"}),
    ("Development", {"Development", "IDE"}),
    ("Graphics", {"Graphics"}),
    ("Office", {"Office"}),
    ("Media", {"AudioVideo", "Audio", "Video", "Music", "Player", "Recorder"}),
    ("Internet", {"Network", "WebBrowser", "Email", "Chat", "InstantMessaging",
                  "FileTransfer", "P2P"}),
    ("Education & Science", {"Education", "Science"}),
    ("System & Utilities", {"System", "Settings", "Utility", "Security", "TerminalEmulator",
                            "Monitor", "Archiving", "PackageManager", "Accessibility"}),
)


def main_category(categories: str) -> str:
    """Pick one friendly category from a .desktop file's Categories= value."""
    tags = {t for t in categories.split(";") if t}
    for name, keys in CATEGORY_RULES:
        if tags & keys:
            return name
    return "Other"


def pacman_app_info() -> dict[str, dict]:
    """package -> {name, category, desktop_file} for packages that ship a visible launcher."""
    files = sorted(glob.glob("/usr/share/applications/*.desktop"))
    if not files:
        return {}
    r = run(["pacman", "-Qo", *files])
    info: dict[str, dict] = {}
    for line in r.stdout.splitlines():
        m = re.match(r"^(.*) is owned by (\S+) ", line)
        if not m:
            continue
        name, hidden, cats = read_desktop(m.group(1))
        if hidden:
            continue
        pkg, cat = m.group(2), main_category(cats)
        cur = info.get(pkg)
        if cur is None:
            info[pkg] = {"name": name or pkg, "category": cat, "desktop_file": m.group(1)}
        elif cur["category"] == "Other" and cat != "Other":
            cur["category"] = cat
    return info


def flatpak_category(app_id: str, installation: str) -> str:
    base = (Path.home() / ".local/share/flatpak/exports/share/applications"
            if installation == "user" else Path("/var/lib/flatpak/exports/share/applications"))
    return main_category(read_desktop(str(base / f"{app_id}.desktop"))[2])


def launch_command(row: dict) -> list[str] | None:
    """How to start an installed app from here (None if we can't)."""
    if row["source"] == "flatpak":
        return ["flatpak", "run", row["id"]]
    if row["source"] == "appimage":
        return [row["id"]]
    df = row.get("desktop_file")
    if df and shutil.which("gio"):
        return ["gio", "launch", df]
    if df and shutil.which("gtk-launch"):
        return ["gtk-launch", os.path.basename(df)]
    return None


def session_has_flatpak_dirs(env=None) -> bool:
    """Is Flatpak's app folder part of this session's XDG_DATA_DIRS? If not, launchers built
    from this session's environment won't list Flatpak apps until the next login."""
    if not shutil.which("flatpak"):
        return True
    wanted = [d for d in FLATPAK_EXPORT_DIRS if d.exists()]
    if not wanted:
        return True
    raw = (env if env is not None else os.environ).get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    have = {os.path.normpath(d) for d in raw.split(":") if d}
    return all(os.path.normpath(str(d)) in have for d in wanted)


def load_pacman() -> list[dict]:
    if not shutil.which("pacman"):
        return []
    r = run(["pacman", "-Qi"])
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or "pacman -Qi failed")
    app_info = pacman_app_info()
    rows = []
    for f in parse_pacman_qi(r.stdout):
        pkg = f["Name"]
        info = app_info.get(pkg)
        rows.append({
            "source": "pacman", "id": pkg, "installation": "",
            "name": info["name"] if info else pkg, "is_app": bool(info),
            "category": info["category"] if info else "",
            "desktop_file": info["desktop_file"] if info else "",
            "version": f.get("Version", ""), "size": parse_size(f.get("Installed Size", "")),
            "date": parse_date(f.get("Install Date", "")),
            "reason": f.get("Install Reason", ""), "desc": f.get("Description", ""),
            "required_by": f.get("Required By", "None"),
        })
    return rows


def load_flatpak() -> list[dict]:
    if not shutil.which("flatpak"):
        return []
    r = run(["flatpak", "list", "--app",
             "--columns=application,name,version,size,installation,description"])
    if r.returncode != 0:
        return []
    rows = []
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 5 or parts[0] in ("Application ID", "Application"):
            continue
        parts += [""] * (6 - len(parts))
        app_id, name, version, size, inst, desc = parts[:6]
        rows.append({
            "source": "flatpak", "id": app_id, "installation": inst.strip() or "system",
            "name": name or app_id, "is_app": True, "version": version,
            "category": flatpak_category(app_id, inst.strip() or "system"), "desktop_file": "",
            "size": parse_size(size), "date": "", "reason": "", "desc": desc,
            "required_by": "None",
        })
    return rows


def load_all() -> list[dict]:
    return load_pacman() + load_flatpak() + load_appimages()


def load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    except OSError:
        pass


# pkexec must use the system popup; without this flag it may ask for the password as terminal text
PKEXEC = ["pkexec", "--disable-internal-agent"]

POLKIT_HELP = """The system password popup isn’t available, so the administrator task didn’t run.

To fix it:
1. In a terminal, run: pkexec true
2. If a password window appears, the popup works. Try again.
3. If not, install an agent. Hyprland: sudo pacman -S hyprpolkitagent
   then: systemctl --user start hyprpolkitagent
4. Add that start command to your compositor’s autostart.
Other desktops: install polkit-gnome or your desktop’s agent."""


def flatpak_scope(installation: str) -> tuple[str, bool]:
    """Return (flatpak scope flag, needs_root)."""
    if installation == "user":
        return "--user", False
    if installation in ("system", ""):
        return "--system", True
    return f"--installation={installation}", True


# ----------------------------------------------------------------------------
# Searching for apps to install
# ----------------------------------------------------------------------------
SEARCH_TIMEOUT = 30  # seconds per source


def search_terms(query: str) -> list[str]:
    return re.findall(r"[\w.+-]+", query)


def repo_kind(repo: str) -> str:
    if repo in OFFICIAL_REPOS:
        return "official"
    if any(fnmatch.fnmatch(repo, g) for g in DISTRO_REPO_GLOBS):
        return "distro"
    return "third"


def parse_pacman_ss(text: str) -> list[dict]:
    """Parse `pacman -Ss` output (C locale)."""
    out: list[dict] = []
    cur = None
    for line in text.splitlines():
        if line.startswith((" ", "\t")):
            if cur:
                cur["desc"] = (cur["desc"] + " " + line.strip()).strip()
            continue
        m = re.match(r"^([^/\s]+)/(\S+)\s+(\S+)(.*)$", line)
        if m:
            cur = {"repo": m.group(1), "name": m.group(2), "version": m.group(3),
                   "desc": "", "installed": "[installed" in m.group(4)}
            out.append(cur)
    return out


def search_repos(terms: list[str]) -> list[dict]:
    if not shutil.which("pacman") or not terms:
        return []
    r = run(["pacman", "-Ss", "--", *terms], timeout=SEARCH_TIMEOUT)
    return parse_pacman_ss(r.stdout)  # exit code 1 simply means "no matches"


def search_flathub(terms: list[str]) -> list[dict]:
    if not shutil.which("flatpak") or not terms:
        return []
    r = run(["flatpak", "search", "--columns=application,name,description,version,remotes",
             " ".join(terms)], timeout=SEARCH_TIMEOUT)
    rows = []
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 5 or "." not in parts[0]:
            continue
        app_id, name, desc, version, remotes = (p.strip() for p in parts[:5])
        rows.append({"id": app_id, "name": name or app_id, "desc": desc, "version": version,
                     "remote": (remotes.split(",")[0].strip() or "flathub")})
    return rows


def search_aur(terms: list[str]) -> list[dict]:
    """Query the AUR's public RPC. Raises on network trouble."""
    if not terms:
        return []
    key = max(terms, key=len)
    url = ("https://aur.archlinux.org/rpc/v5/search/" + urllib.parse.quote(key, safe="")
           + "?by=name-desc")
    req = urllib.request.Request(url, headers={"User-Agent": f"ark-manager/{VERSION}"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.load(resp)
    if data.get("type") == "error":
        raise RuntimeError(data.get("error", "AUR error"))
    out = []
    for x in data.get("results", []):
        hay = (x.get("Name", "") + " " + (x.get("Description") or "")).lower()
        if all(t.lower() in hay for t in terms):
            out.append(x)
    return out


def aur_helper() -> str | None:
    for h in ("paru", "yay"):
        if shutil.which(h):
            return h
    return None


def build_results(query: str, repo_rows, flatpak_rows, aur_rows, installed: set[str],
                  now: float | None = None) -> list[dict]:
    """Merge all sources into one ranked list of uniform dicts."""
    q = query.strip().lower()
    res: list[dict] = []
    for r in repo_rows:
        kind = repo_kind(r["repo"])
        label = {"official": f"Official · {r['repo']}", "distro": f"Distro · {r['repo']}",
                 "third": f"Repo · {r['repo']}"}[kind]
        trust = {"official": "Official Arch repo", "distro": "Distro repo",
                 "third": "Third-party repo"}[kind]
        res.append({"source": "repo", "id": r["name"], "name": r["name"], "desc": r["desc"],
                    "version": r["version"], "label": label, "trust": trust,
                    "tag": "aur" if kind == "third" else "repo", "stale": False,
                    "installed": r["installed"] or r["name"] in installed,
                    "rank": 0, "votes": 0})
    for r in flatpak_rows:
        trust = "Sandboxed" if r["remote"] == "flathub" else f"Sandboxed · remote {r['remote']}"
        res.append({"source": "flatpak", "id": r["id"], "name": r["name"], "desc": r["desc"],
                    "version": r["version"], "label": "Flathub" if r["remote"] == "flathub"
                    else f"Flatpak · {r['remote']}", "trust": trust, "tag": "flatpak",
                    "stale": False, "installed": r["id"] in installed,
                    "remote": r["remote"], "rank": 1, "votes": 0})
    for x in aur_rows:
        parts = [f"★ {x.get('NumVotes', 0):,}"]
        if x.get("LastModified"):
            parts.append("updated " + rel_time(x["LastModified"], now))
        stale = bool(x.get("OutOfDate"))
        if stale:
            parts.insert(0, "Out of date")
        if not x.get("Maintainer"):
            parts.append("orphaned")
        res.append({"source": "aur", "id": x["Name"], "name": x["Name"],
                    "desc": x.get("Description") or "", "version": x.get("Version", ""),
                    "label": "AUR", "trust": " · ".join(parts), "tag": "aurstale" if stale else "aur",
                    "stale": stale, "installed": x["Name"] in installed,
                    "pkgbase": x.get("PackageBase", x["Name"]), "rank": 2,
                    "votes": x.get("NumVotes", 0)})

    def score(r):
        n = r["name"].lower()
        if n == q:
            return 0
        if n.startswith(q):
            return 1
        return 2 if q in n else 3

    res.sort(key=lambda r: (score(r), r["rank"], -r["votes"], r["name"].lower()))
    return res


def preview_repo_install(names: list[str]):
    """Return (ok, [(name, version, download_bytes)], error_text)."""
    r = run(["pacman", "-Sp", "--needed", "--print-format", "%n\t%v\t%s", "--", *names])
    if r.returncode != 0:
        return False, [], (r.stderr.strip() or r.stdout.strip())
    entries = []
    for line in r.stdout.splitlines():
        p = line.split("\t")
        if len(p) == 3:
            try:
                entries.append((p[0], p[1], int(p[2])))
            except ValueError:
                entries.append((p[0], p[1], 0))
    return True, entries, ""


def flatpak_remote_scope(remote: str) -> tuple[str, bool]:
    r = run(["flatpak", "remotes", "--user", "--columns=name"])
    if remote in r.stdout.split():
        return "--user", False
    return "--system", True


def fetch_pkgbuild(pkgbase: str) -> str:
    url = ("https://aur.archlinux.org/cgit/aur.git/plain/PKGBUILD?h="
           + urllib.parse.quote(pkgbase, safe=""))
    req = urllib.request.Request(url, headers={"User-Agent": f"ark-manager/{VERSION}"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.read().decode("utf-8", errors="replace")


# ----------------------------------------------------------------------------
# Storage: drives, health, reclaimable space
# ----------------------------------------------------------------------------
LSBLK_COLS = ("NAME,PATH,MODEL,SIZE,TYPE,FSTYPE,LABEL,MOUNTPOINTS,RM,ROTA,TRAN,HOTPLUG,"
              "FSUSED,FSSIZE")
SYSTEM_MOUNT_PREFIXES = ("/boot", "/efi", "/usr", "/var", "/etc", "/opt", "/nix", "/home")
JOURNAL_KEEP = 200 * 1024 ** 2
TRASH_DIR = Path.home() / ".local/share/Trash"
CACHE_DIR = Path.home() / ".cache"


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes")


def _num(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def is_system_mount(mount: str) -> bool:
    return mount == "/" or mount == "[SWAP]" or mount.startswith(SYSTEM_MOUNT_PREFIXES)


def parse_lsblk(data: dict) -> list[dict]:
    """Turn `lsblk -J -b` output into drives with their partitions."""
    drives = []
    for dev in data.get("blockdevices", []):
        name = dev.get("name", "")
        if dev.get("type") != "disk" or name.startswith(("loop", "zram", "sr", "ram")):
            continue
        parts: list[dict] = []

        def add(node, is_disk=False):
            mounts = node.get("mountpoints")
            if mounts is None and node.get("mountpoint"):
                mounts = [node["mountpoint"]]
            mounts = [m for m in (mounts or []) if m]
            used = node.get("fsused")
            parts.append({
                "path": node.get("path") or "/dev/" + node.get("name", ""),
                "name": node.get("name", ""), "size": _num(node.get("size")),
                "fstype": node.get("fstype") or "", "label": node.get("label") or "",
                "mounts": mounts, "used": None if used is None else _num(used),
                "fssize": _num(node.get("fssize")) or None, "type": node.get("type", ""),
            })

        def walk(node):
            for ch in node.get("children") or []:
                add(ch)
                walk(ch)

        walk(dev)
        if not parts and dev.get("fstype"):
            add(dev, True)  # a disk formatted without a partition table
        tran = (dev.get("tran") or "").lower()
        if tran == "usb":
            kind = "USB"
        elif tran == "nvme" or name.startswith("nvme"):
            kind = "NVMe"
        elif _truthy(dev.get("rota")):
            kind = "HDD"
        else:
            kind = "SSD"
        drives.append({
            "path": dev.get("path") or "/dev/" + name, "name": name,
            "model": (dev.get("model") or "").strip() or name,
            "size": _num(dev.get("size")), "tran": tran, "kind": kind,
            "removable": _truthy(dev.get("rm")) or tran == "usb", "partitions": parts,
        })
    drives.sort(key=lambda d: (d["removable"], d["name"]))
    return drives


def load_drives() -> list[dict]:
    if not shutil.which("lsblk"):
        return []
    for cols in (LSBLK_COLS, LSBLK_COLS.replace("MOUNTPOINTS", "MOUNTPOINT")):
        r = run(["lsblk", "-J", "-b", "-o", cols])
        if r.returncode == 0 and r.stdout.strip():
            return parse_lsblk(json.loads(r.stdout))
    return []


def drive_usage(d: dict) -> tuple[int, int]:
    """(used, total) over the mounted filesystems of a drive."""
    used = total = 0
    for p in d["partitions"]:
        if p["mounts"] and p["used"] is not None and p["fssize"] and p["fstype"] != "swap":
            used += p["used"]
            total += p["fssize"]
    return used, total


def parse_smart(text: str) -> dict | None:
    """Read `smartctl -a -j` output."""
    try:
        d = json.loads(text)
    except ValueError:
        return None
    if not isinstance(d, dict) or ("smart_status" not in d and "nvme_smart_health_information_log" not in d
                                   and "ata_smart_attributes" not in d):
        return None
    nv = d.get("nvme_smart_health_information_log") or {}
    h = {
        "passed": (d.get("smart_status") or {}).get("passed"),
        "temp": (d.get("temperature") or {}).get("current", nv.get("temperature")),
        "hours": (d.get("power_on_time") or {}).get("hours", nv.get("power_on_hours")),
        "used_pct": nv.get("percentage_used"), "realloc": 0, "pending": 0,
    }
    for a in (d.get("ata_smart_attributes") or {}).get("table", []):
        raw = (a.get("raw") or {}).get("value", 0)
        if a.get("id") == 5:
            h["realloc"] = raw
        elif a.get("id") == 197:
            h["pending"] = raw
    return h


def health_verdict(h: dict | None) -> tuple[str, str]:
    if not h or h.get("passed") is None:
        return "Unknown", "soft"
    if h["passed"] is False:
        return "Failing", "bad"
    if h.get("realloc") or h.get("pending") or (h.get("used_pct") or 0) >= 80:
        return "Warning", "warn"
    return "Healthy", "ok"


def health_chip(h: dict) -> tuple[str, str]:
    verdict, kind = health_verdict(h)
    parts = [verdict]
    if h.get("temp") is not None:
        parts.append(f"{h['temp']} °C")
    if h.get("used_pct") is not None:
        parts.append(f"{h['used_pct']}% worn")
    if h.get("hours"):
        parts.append(f"{h['hours']:,} h")
    color = {"ok": C_FLATPAK, "warn": C_AUR, "bad": C_BAD, "soft": MUTED}[kind]
    return " · ".join(parts), color


def run_smart(path: str, via_pkexec: bool) -> tuple[dict | None, str]:
    if not shutil.which("smartctl"):
        return None, "smartmontools is not installed.\n\nInstall it with: sudo pacman -S smartmontools"
    cmd = ["smartctl", "-a", "-j", path]
    if via_pkexec and shutil.which("pkexec"):
        cmd = [*PKEXEC, *cmd]
    r = run(cmd)  # smartctl's exit code is a bit mask, so judge by its output instead
    h = parse_smart(r.stdout) if r.stdout.strip() else None
    if h is None and via_pkexec and r.returncode == 127:
        return None, POLKIT_HELP
    if h is None:
        return None, (r.stderr.strip() or "No SMART data. Reading it needs root, and some drives "
                      f"(many USB sticks) don't support it.\n\nTry in a terminal: sudo smartctl -a {path}")
    return h, ""


def dir_size(path) -> int:
    if not os.path.exists(path):
        return 0
    r = run(["du", "-sb", "--", str(path)])
    try:
        return int(r.stdout.split()[0])
    except (IndexError, ValueError):
        return 0


def parse_paccache(text: str) -> int:
    m = re.search(r"disk space saved:\s*([\d.,]+\s*[A-Za-z]+)", text)
    return parse_size(m.group(1)) if m else 0


def parse_journal_usage(text: str) -> int:
    m = re.search(r"take up\s+([\d.]+)\s*([KMGT]?)", text)
    if not m:
        return 0
    power = "KMGT".index(m.group(2)) + 1 if m.group(2) else 0
    return int(float(m.group(1)) * 1024 ** power)


def optional_users(targets: list[str]) -> list[str]:
    """Warnings for packages being removed that a kept package uses optionally."""
    if not targets:
        return []
    out = []
    for f in parse_pacman_qi(run(["pacman", "-Qi", "--", *targets]).stdout):
        users = [u for u in f.get("Optional For", "None").split() if u != "None" and u not in targets]
        if users:
            out.append(f"⚠ {f['Name']} is optional for: {', '.join(users)}. It may lose a feature.")
    return out


def blocked_message(targets, rows, error: str) -> str:
    """Say in plain words why a package can't be removed."""
    for r in rows:
        needed = r.get("required_by", "None")
        if r.get("id") in targets and needed not in ("None", ""):
            others = [n for n in needed.split() if n not in targets]
            if others:
                return (f"{r['name']} can’t be removed.\n\nAnother part of your system needs it: "
                        f"{', '.join(others)}.\n\nNothing was changed.")
    return ("This can’t be removed. Nothing was changed.\n\nDetails: " + error) if error else "This can’t be removed. Nothing was changed."


def orphan_packages() -> tuple[list[str], int]:
    if not shutil.which("pacman"):
        return [], 0
    # -Qdt: installed as a dependency, and no package requires it, even optionally
    names = [n for n in run(["pacman", "-Qdtq"]).stdout.split() if not is_protected(n)]
    if not names:
        return [], 0
    qi = run(["pacman", "-Qi", *names])
    return names, sum(parse_size(f.get("Installed Size", "")) for f in parse_pacman_qi(qi.stdout))


def scan_reclaimable() -> list[dict]:
    """Things that can be cleaned up, with how much space each would free."""
    items = []
    if shutil.which("paccache"):
        saving = parse_paccache(run(["paccache", "-dk2"]).stdout)
        items.append({"id": "pkgcache", "label": "Package cache", "size": saving,
                      "action": "Clean", "safe": True})
    elif shutil.which("pacman"):
        items.append({"id": "pkgcache", "label": "Package cache", "size": None,
                      "action": "Clean", "safe": False, "available": False,
                      "note": "needs pacman-contrib"})
    names, osz = orphan_packages()
    if names:
        items.append({"id": "orphans", "label": f"Unused packages ({len(names)})", "size": osz,
                      "action": "Review", "safe": False, "names": names})
    if shutil.which("journalctl"):
        usage = parse_journal_usage(run(["journalctl", "--disk-usage"]).stdout)
        items.append({"id": "journal", "label": "System logs",
                      "size": max(0, usage - JOURNAL_KEEP), "action": "Clean", "safe": True})
    items.append({"id": "trash", "label": "Trash", "size": dir_size(TRASH_DIR),
                  "action": "Empty", "safe": True})
    if shutil.which("flatpak"):
        items.append({"id": "flatpak", "label": "Unused Flatpak runtimes", "size": None,
                      "action": "Clean", "safe": True})
    items.append({"id": "appcache", "label": "App caches (~/.cache)", "size": dir_size(CACHE_DIR),
                  "action": "Review", "safe": False})
    return items


CLEAN_DESCRIPTIONS = {
    "pkgcache": "Delete old cached package versions (the 2 newest of each are kept)",
    "journal": "Trim system logs down to 200 MiB",
    "trash": "Empty the Trash",
    "flatpak": "Remove Flatpak runtimes that no app uses any more",
}


def udisks(args: list[str]) -> tuple[int, str]:
    if not shutil.which("udisksctl"):
        return 1, "udisksctl was not found.\n\nInstall it with: sudo pacman -S udisks2"
    r = run(["udisksctl", *args])
    return r.returncode, (r.stdout + r.stderr).strip()


# ----------------------------------------------------------------------------
# Installing from a downloaded file
# ----------------------------------------------------------------------------
APPIMAGE_DIR = Path.home() / "Applications"
DESKTOP_DIR = Path.home() / ".local/share/applications"
FILE_LABELS = {
    "appimage": "AppImage", "pacman": "Arch package", "flatpakref": "Flatpak ref",
    "flatpak": "Flatpak bundle", "deb": "Debian package", "rpm": "RPM package",
    "windows": "Windows program", "other": "Unknown",
}
INSTALLABLE_KINDS = ("appimage", "pacman", "flatpakref", "flatpak")
NAME_STOP_WORDS = {"amd64", "x86_64", "x86", "x64", "linux", "current", "latest", "setup",
                   "installer", "i386", "i686", "arm64", "aarch64", "all", "universal"}
APPIMAGE_DESKTOP = """[Desktop Entry]
Type=Application
Name={name}
Exec="{exec}" %U
Icon=application-x-executable
Terminal=false
Categories=Utility;
X-AppManager-AppImage={exec}
"""


def classify_file(path: str) -> str:
    n = os.path.basename(path).lower()
    if n.endswith(".appimage"):
        return "appimage"
    if n.endswith((".pkg.tar.zst", ".pkg.tar.xz", ".pkg.tar.gz", ".pkg.tar")):
        return "pacman"
    if n.endswith(".flatpakref"):
        return "flatpakref"
    if n.endswith(".flatpak"):
        return "flatpak"
    if n.endswith(".deb"):
        return "deb"
    if n.endswith(".rpm"):
        return "rpm"
    if n.endswith((".exe", ".msi")):
        return "windows"
    return "other"


def guess_app_name(filename: str) -> str:
    """'Obsidian-1.7.7.AppImage' -> 'Obsidian'; 'firefox-130.0-1-x86_64.pkg.tar.zst' -> 'firefox'."""
    base = re.sub(r"\.pkg\.tar(\.\w+)?$", "", filename, flags=re.I)
    base = re.sub(r"\.(appimage|deb|rpm|exe|msi|flatpakref|flatpak)$", "", base, flags=re.I)
    out = []
    for tok in re.split(r"[-_ ]+", base):
        if not tok or re.match(r"^v?\d", tok, re.I) or tok.lower() in NAME_STOP_WORDS:
            break
        out.append(tok)
    return "-".join(out) or base


def downloads_dir() -> Path:
    if shutil.which("xdg-user-dir"):
        r = run(["xdg-user-dir", "DOWNLOAD"])
        p = r.stdout.strip()
        if r.returncode == 0 and p and os.path.isdir(p):
            return Path(p)
    return Path.home() / "Downloads"


def file_row(path: str) -> dict:
    st = os.stat(path)
    return {"path": path, "name": os.path.basename(path), "kind": classify_file(path),
            "size": st.st_size, "mtime": st.st_mtime}


def scan_downloads(directory=None, limit: int = 100) -> list[dict]:
    d = Path(directory) if directory else downloads_dir()
    rows = []
    try:
        entries = list(os.scandir(d))
    except OSError:
        return rows
    for e in entries:
        try:
            if e.is_file(follow_symlinks=False) and classify_file(e.name) != "other":
                rows.append(file_row(e.path))
        except OSError:
            continue
    rows.sort(key=lambda r: -r["mtime"])
    return rows[:limit]


def file_origin(path: str) -> str:
    """The URL a browser recorded for a download (Chromium-based browsers do), if any."""
    try:
        return os.getxattr(path, "user.xdg.origin.url").decode("utf-8", "replace")
    except (AttributeError, OSError):
        return ""


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_elf(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == b"\x7fELF"
    except OSError:
        return False


def parse_flatpakref(text: str) -> dict:
    cp = configparser.ConfigParser(interpolation=None)
    cp.read_string(text)
    return dict(cp["Flatpak Ref"]) if "Flatpak Ref" in cp else {}


def inspect_file(path: str, kind: str) -> list[tuple[str, str]]:
    """Facts about a downloaded file as (text, style) lines; style is '', 'soft' or 'warn'."""
    out: list[tuple[str, str]] = []
    name = guess_app_name(os.path.basename(path)).replace("-", " ")
    if kind == "pacman":
        r = run(["pacman", "-Qip", path])
        pk = parse_pacman_qi(r.stdout) if r.returncode == 0 else []
        if pk:
            f = pk[0]
            out.append((f"Package: {f.get('Name', '?')} {f.get('Version', '')}", ""))
            if f.get("Description"):
                out.append((f["Description"], "soft"))
            bits = [f"{k}: {f[k]}" for k in ("Installed Size", "Packager") if f.get(k)]
            if bits:
                out.append((" · ".join(bits), "soft"))
            if f.get("Install Script", "No").strip().lower() == "yes":
                out.append(("This package runs a script as root when it is installed.", "warn"))
            if os.path.exists(path + ".sig"):
                out.append(("A signature file (.sig) is next to it; pacman will check it.", "soft"))
            else:
                out.append(("No signature file (.sig) next to it, so pacman can't check who made it.",
                            "warn"))
        else:
            out.append(("pacman can't read this package: " + (r.stderr.strip() or "unknown error"),
                        "warn"))
    elif kind == "flatpakref":
        try:
            ref = parse_flatpakref(Path(path).read_text(errors="replace"))
        except (OSError, configparser.Error):
            ref = {}
        if ref:
            out.append((f"App: {ref.get('title') or ref.get('name', '?')} ({ref.get('name', '?')})", ""))
            out.append((f"Branch: {ref.get('branch', 'stable')} · Source: {ref.get('url', 'unknown')}",
                        "soft"))
        else:
            out.append(("This doesn't look like a valid .flatpakref file.", "warn"))
    elif kind == "flatpak":
        out.append(("A single-file Flatpak bundle (it carries the app with it).", "soft"))
    elif kind == "appimage":
        if not _is_elf(path):
            out.append(("This doesn't look like a real AppImage (it isn't an executable program).",
                        "warn"))
        out.append(("AppImages aren't sandboxed: they run with the same access as you.", "soft"))
        out.append(("If it won't start, install fuse2: sudo pacman -S fuse2", "soft"))
    elif kind in ("deb", "rpm"):
        out.append(("This format is made for Debian/Fedora, not Arch. Converting it often "
                    "breaks things.", "warn"))
        out.append((f"Look for a Flathub or repo version of “{name}” instead (button below).",
                    "soft"))
    elif kind == "windows":
        out.append(("A Windows program. It needs Wine or Bottles; ark can't install it.",
                    "warn"))
    origin = file_origin(path)
    out.append((f"Downloaded from: {origin}" if origin
                else "Download source unknown (your browser didn't record it).", "soft"))
    try:
        out.append(("SHA-256: " + sha256_of(path), "soft"))
    except OSError as exc:
        out.append((f"Couldn't read the file: {exc}", "warn"))
    return out


def install_appimage(src, appimage_dir=None, desktop_dir=None) -> tuple[Path, Path]:
    """Move an AppImage into ~/Applications and give it a launcher entry (nothing is executed)."""
    appimage_dir = Path(appimage_dir or APPIMAGE_DIR)
    desktop_dir = Path(desktop_dir or DESKTOP_DIR)
    src = Path(src)
    if not src.is_file():
        raise RuntimeError("The file is gone.")
    dest = appimage_dir / re.sub(r"[^A-Za-z0-9._-]", "_", src.name)
    slug = re.sub(r"[^a-z0-9]+", "-", guess_app_name(src.name).lower()).strip("-") or "app"
    desktop = desktop_dir / f"appimage-{slug}.desktop"
    if dest.exists() or desktop.exists():
        raise RuntimeError("An AppImage with this name is already installed. Uninstall it first.")
    appimage_dir.mkdir(parents=True, exist_ok=True)
    desktop_dir.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    dest.chmod(dest.stat().st_mode | 0o755)
    name = guess_app_name(src.name).replace("-", " ") or src.stem
    desktop.write_text(APPIMAGE_DESKTOP.format(name=name, exec=dest))
    if shutil.which("update-desktop-database"):
        try:
            subprocess.run(["update-desktop-database", str(desktop_dir)], capture_output=True)
        except OSError:
            pass  # the launcher entry still works; it just may take longer to show up
    return dest, desktop


def read_appimage_entry(path) -> dict | None:
    name = target = ""
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("Name=") and not name:
                    name = line[5:]
                elif line.startswith("X-AppManager-AppImage="):
                    target = line.split("=", 1)[1]
    except OSError:
        return None
    return {"name": name or Path(target).stem, "path": target} if target else None


def load_appimages(desktop_dir=None) -> list[dict]:
    rows = []
    for f in sorted(Path(desktop_dir or DESKTOP_DIR).glob("appimage-*.desktop")):
        info = read_appimage_entry(f)
        if not info:
            continue
        p = Path(info["path"])
        st = p.stat() if p.is_file() else None
        rows.append({
            "source": "appimage", "id": str(p), "desktop": str(f), "installation": "",
            "name": info["name"], "is_app": True, "version": "", "category": "Other",
            "desktop_file": "",
            "size": st.st_size if st else 0,
            "date": time.strftime("%Y-%m-%d", time.localtime(st.st_mtime)) if st else "",
            "reason": "", "required_by": "None",
            "desc": "AppImage" + ("" if st else " (the file is missing; uninstall to tidy up)"),
        })
    return rows


# ----------------------------------------------------------------------------
# Running jobs inside the app: live progress and an in-app console
# ----------------------------------------------------------------------------
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]|\x1b[=>]")
PAC_FILE_RE = re.compile(
    r"^(?P<name>\S.*?)\s+(?P<size>[\d.,]+ [KMGT]?i?B)\s+(?P<speed>[\d.,]+ [KMGT]?i?B/s)\s+"
    r"(?P<eta>[\d:]+)\s+\[[^\]]*\]\s+(?P<pct>\d+)%\s*$")
PAC_PHASE_RE = re.compile(
    r"^\(\s*(?P<n>\d+)/\s*(?P<m>\d+)\)\s+(?P<verb>installing|upgrading|reinstalling|downgrading|removing|"
    r"checking|loading|resolving|retrieving|downloading|analyzing|running)\s*(?P<what>.*?)\s*"
    r"(?:\[[^\]]*\]\s*\d+%)?\s*$", re.I)
PAC_STAGE_RE = re.compile(
    r"^::\s*(Retrieving packages|Processing package changes|Synchronizing package databases)", re.I)
FP_ROW_RE = re.compile(
    r"^\s*(?P<n>\d+)\.\s+(?P<id>\S+)\s+(?P<branch>\S+)\s+(?P<op>[iurd])\s+(?P<remote>\S+)\s*"
    r"(?:[<>]\s*)?(?P<size>[\d.,]+ ?[kKMGT]?i?B)?")
FP_PROGRESS_RE = re.compile(
    r"^(?P<verb>Installing|Updating|Uninstalling)(?:\s+(?P<n>\d+)/(?P<m>\d+))?\D*?(?P<pct>\d{1,3})%")
STAGE_TEXT = {"retrieving packages": "Downloading…", "processing package changes": "Installing…",
              "synchronizing package databases": "Updating package lists…"}
PROMPT_RE = re.compile(r"(?i)(\[[yn]/[yn]\]|\([yn]/[yn]\)|password[^\n]*:|passphrase[^\n]*:)\s*$")
SECRET_RE = re.compile(r"(?i)(password|passphrase)[^\n]*:\s*$")
INSTALL_PREFIXES = (["pacman", "-Syu"], ["flatpak", "update"], ["pacman", "-S"], ["pacman", "-U"], ["flatpak", "install"])
AUR_SKIP_REVIEW = {"paru": ["--skipreview"],
                   "yay": ["--answerclean", "None", "--answerdiff", "None", "--answeredit", "None"]}


def parse_progress_line(line: str) -> dict | None:
    """One line of pacman / Flatpak output -> a progress event (or None)."""
    m = PAC_FILE_RE.match(line)
    if m:
        name = m["name"].strip()
        total = re.match(r"Total \(\s*(\d+)/\s*(\d+)\)", name)
        if total:
            return {"kind": "total", "done": int(total[1]), "count": int(total[2]),
                    "pct": int(m["pct"]), "speed": m["speed"], "eta": m["eta"]}
        return {"kind": "file", "name": name, "size": parse_size(m["size"]), "pct": int(m["pct"]),
                "speed": m["speed"], "eta": m["eta"]}
    m = PAC_PHASE_RE.match(line)
    if m:
        return {"kind": "phase", "n": int(m["n"]), "m": int(m["m"]), "verb": m["verb"].lower(),
                "what": m["what"]}
    m = PAC_STAGE_RE.match(line)
    if m:
        return {"kind": "stage", "text": STAGE_TEXT[m[1].lower()]}
    m = FP_ROW_RE.match(line)
    if m:
        return {"kind": "fp_item", "id": m["id"], "size": parse_size(m["size"] or "")}
    m = FP_PROGRESS_RE.match(line)
    if m:
        speed = re.search(r"[\d.,]+ [KMGT]?i?B/s", line)
        return {"kind": "fp_progress", "verb": m["verb"], "pct": min(int(m["pct"]), 100),
                "n": int(m["n"]) if m["n"] else 0, "m": int(m["m"]) if m["m"] else 0,
                "speed": speed.group(0) if speed else ""}
    return None


class ProgressParser:
    """Feed it raw terminal output in any-sized chunks; it returns progress events."""

    def __init__(self):
        self.buf = ""

    def feed(self, chunk: str) -> list[dict]:
        self.buf += chunk
        parts = re.split(r"[\r\n]", self.buf)
        self.buf = parts.pop()                       # an unfinished line stays for next time
        events = []
        for raw in parts:
            line = ANSI_RE.sub("", raw).strip()
            ev = parse_progress_line(line) if line else None
            if ev:
                events.append(ev)
        return events


def bar_text(pct: int, width: int = 16) -> str:
    filled = max(0, min(width, round(width * pct / 100)))
    return "█" * filled + "░" * (width - filled)


class ProgressModel:
    """What is being downloaded, how far along each file is, and the overall picture."""

    def __init__(self, plan=None, removing=False):
        self.removing = removing
        self.done_word = "Removed ✓" if removing else "Done ✓"
        self.items: list[dict] = []
        self.phase, self.overall, self.speed, self.eta = "Preparing…", 0.0, "", ""
        self._total_pct = None
        self._fp: list[dict] = []
        for p in plan or []:
            self._add(p["name"], p.get("key") or p["name"], p.get("size", 0))

    def _add(self, name, key, size=0):
        it = {"key": key, "name": name, "size": size, "pct": 0, "state": "Waiting", "dirty": True}
        self.items.append(it)
        return it

    def _match(self, printed):
        p = printed.rstrip(".… ")                   # pacman shortens long names with "..."
        for it in self.items:
            if it["key"] == p or it["key"].startswith(p) or p.startswith(it["key"]):
                return it
        for it in self.items:
            if p.startswith(it["name"] + "-"):
                return it
        return None

    def _set(self, it, pct):
        pct = max(0, min(100, pct))
        state = self.done_word if pct >= 100 else f"{pct}%"
        if pct != it["pct"] or state != it["state"]:
            it["pct"], it["state"], it["dirty"] = pct, state, True

    def _recompute(self):
        if self._total_pct is not None:
            self.overall = self._total_pct / 100
            return
        weight = sum(i["size"] for i in self.items)
        if weight:
            self.overall = sum(i["size"] * i["pct"] for i in self.items) / (weight * 100)
        elif self.items:
            self.overall = sum(i["pct"] for i in self.items) / (len(self.items) * 100)

    def apply(self, ev: dict) -> bool:
        kind = ev["kind"]
        if kind == "stage":
            self.phase = ev["text"]
        elif kind == "file":
            it = self._match(ev["name"]) or self._add(ev["name"].rstrip(".… "), ev["name"], ev["size"])
            if not it["size"]:
                it["size"] = ev["size"]
            self._set(it, ev["pct"])
            self.speed, self.eta, self.phase = ev["speed"], ev["eta"], "Downloading…"
            self._recompute()
        elif kind == "total":
            self._total_pct = ev["pct"]
            self.speed, self.eta, self.phase = ev["speed"], ev["eta"], "Downloading…"
            self._recompute()
        elif kind == "phase" and self.removing:
            if ev["verb"].lower() == "removing":
                for it in self.items:
                    if it["key"] == ev["what"]:
                        self._set(it, 100)
                self.phase = f"Removing {ev['n']} of {ev['m']}: {ev['what']}"
                self._recompute()
        elif kind == "phase":
            for it in self.items:
                self._set(it, 100)                  # downloading is over once pacman moves on
            self._total_pct = None
            what = f": {ev['what']}" if ev["what"] else ""
            self.phase = f"{ev['verb'].capitalize()} {ev['n']} of {ev['m']}{what}"
            self.overall = (ev["n"] - 1) / max(ev["m"], 1)
            self.speed = self.eta = ""
        elif kind == "fp_item":
            self._fp.append(self._add(ev["id"], ev["id"], ev["size"]))
        elif kind == "fp_progress":
            if not self._fp:
                self._fp.append(self._add("Flatpak package", "flatpak-0", 0))
            n = ev["n"] or 1
            m = ev["m"] or len(self._fp)
            for it in self._fp[:max(n - 1, 0)]:
                self._set(it, 100)
            if n - 1 < len(self._fp):
                self._set(self._fp[n - 1], ev["pct"])
            self.overall = min(1.0, (n - 1 + ev["pct"] / 100) / max(m, 1))
            self.phase = f"{ev['verb']} {n} of {m}…"
            self.speed, self.eta = ev["speed"], ""
        else:
            return False
        return True

    def finish(self, ok: bool):
        self.speed = self.eta = ""
        if ok:
            for it in self.items:
                self._set(it, 100)
            self.overall = 1.0
        else:
            for it in self.items:
                if self.removing and it["pct"] < 100:
                    it["state"], it["dirty"] = "Not removed", True
        self.phase = "Done" if ok else "Finished with errors"

    def stats_text(self) -> str:
        bits = []
        if self.items:
            done = sum(1 for i in self.items if i["pct"] >= 100)
            bits.append(f"{done} of {len(self.items)} {'packages' if self.removing else 'files'}")
        if self.speed:
            bits.append(self.speed)
        if self.eta:
            bits.append(f"{self.eta} left")
        return " · ".join(bits)


def run_streaming(cmd, on_text, on_start=None) -> int:
    """Run cmd on a pseudo-terminal, so tools print live progress and can ask questions (like a
    password) right here instead of in a separate terminal window.
    on_text(chunk) gets the output; on_start(send) gets a function that types text into the
    program, and later on_start(None) when it has ended."""
    env = dict(os.environ, LC_ALL="C", LANG="C", TERM="xterm", PAGER="cat", GIT_PAGER="cat")
    try:
        master, slave = pty.openpty()
    except OSError as exc:
        on_text(f"{exc}\n")
        return 1
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 200, 0, 0))
        proc = subprocess.Popen(
            cmd, stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True,
            start_new_session=True,
            # make the pty the program's own terminal, so sudo and pkexec can ask for a password
            preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
    except OSError as exc:
        os.close(master)
        os.close(slave)
        on_text(f"{exc}\n")
        return 1
    os.close(slave)
    if on_start:
        on_start(lambda text: os.write(master, text.encode()))
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    try:
        while True:
            try:
                data = os.read(master, 4096)
            except OSError:                          # the program ended
                break
            if not data:
                break
            on_text(decoder.decode(data))
    finally:
        os.close(master)
        if on_start:
            on_start(None)
    return proc.wait()


def root_script(cmds: list[list[str]]) -> str:
    """One shell script that runs several admin commands, so the password is asked only once."""
    parts = ["rc=0"]
    for c in cmds:
        parts.append("echo " + shlex.quote("$ " + shlex.join(c)))
        parts.append(shlex.join(c) + " || rc=$?")
    parts.append('exit "$rc"')
    return "; ".join(parts)


def wants_progress(user_cmds, root_cmds, aur_cmds, plan) -> bool:
    """Show the download progress view when something is being installed."""
    return bool(plan or aur_cmds or any(c[:2] in INSTALL_PREFIXES for c in user_cmds + root_cmds))


# ----------------------------------------------------------------------------
# Self install
# ----------------------------------------------------------------------------
DESKTOP_ENTRY = """[Desktop Entry]
Type=Application
Name=ark
GenericName=Install and uninstall apps
Comment=See your installed apps, remove the ones you don't need, find new ones, and manage drives
Exec={exec}
Icon=system-software-install
Terminal=false
Categories=System;Settings;PackageManager;
Keywords=uninstall;install;apps;packages;remove;pacman;flatpak;aur;appimage;deb;software;drive;disk;storage;usb;cleanup;
"""


def remove_old_install(home: Path | None = None) -> None:
    """Versions before 0.8 were called app-manager: keep their settings, remove their files."""
    home = home or Path.home()
    old_config = CONFIG_DIR.parent / "app-manager" / "config.json"
    if old_config.exists() and not CONFIG_PATH.exists():
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(old_config, CONFIG_PATH)
    for name in (".local/bin/app-manager", ".local/share/applications/app-manager.desktop"):
        (home / name).unlink(missing_ok=True)
    shutil.rmtree(home / ".local/share/app-manager", ignore_errors=True)


def install_self() -> None:
    remove_old_install()
    src = Path(__file__).resolve()
    dest = INSTALL_DIR / "ark.py"
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    if src != dest:
        shutil.copy2(src, dest)
    dest.chmod(0o755)
    BIN_PATH.parent.mkdir(parents=True, exist_ok=True)
    BIN_PATH.write_text(f'#!/bin/sh\nexec python3 "{dest}" "$@"\n')
    BIN_PATH.chmod(0o755)
    DESKTOP_PATH.parent.mkdir(parents=True, exist_ok=True)
    DESKTOP_PATH.write_text(DESKTOP_ENTRY.format(exec=BIN_PATH))
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", str(DESKTOP_PATH.parent)],
                       capture_output=True)
    print(f"Installed.\n  program : {dest}\n  command : {BIN_PATH}\n  launcher: {DESKTOP_PATH}")
    print("Open it from the app launcher (search 'ark') or run: ark-manager")


def uninstall_self() -> None:
    for p in (DESKTOP_PATH, BIN_PATH):
        p.unlink(missing_ok=True)
    shutil.rmtree(INSTALL_DIR, ignore_errors=True)
    print("ark removed (settings in ~/.config/ark-manager were left alone).")


# ----------------------------------------------------------------------------
# GUI
# ----------------------------------------------------------------------------
def setup_style(root) -> None:
    s = ttk.Style(root)
    s.theme_use("clam")
    root.configure(bg=BG)
    s.configure(".", background=BG, foreground=FG, fieldbackground=PANEL, bordercolor=PANEL,
                lightcolor=PANEL, darkcolor=PANEL, troughcolor=BG, font=("Sans", 10))
    s.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG,
                rowheight=28, borderwidth=0)
    s.configure("Treeview.Heading", background=BG, foreground=MUTED, relief="flat",
                padding=(8, 6), font=("Sans", 9, "bold"))
    s.configure("Apps.Treeview", rowheight=38)
    s.map("Treeview.Heading", background=[("active", PANEL)])
    s.map("Treeview", background=[("selected", SEL)], foreground=[("selected", FG)])
    s.configure("TEntry", fieldbackground=PANEL, foreground=FG, insertcolor=FG, padding=7,
                bordercolor=PANEL, lightcolor=PANEL, darkcolor=PANEL, borderwidth=1)
    s.map("TEntry", bordercolor=[("focus", ACCENT)], lightcolor=[("focus", ACCENT)],
          darkcolor=[("focus", ACCENT)])
    s.configure("TCombobox", fieldbackground=PANEL, background=PANEL, foreground=FG,
                arrowcolor=SOFT, padding=6, bordercolor=PANEL, lightcolor=PANEL, darkcolor=PANEL)
    s.map("TCombobox", fieldbackground=[("readonly", PANEL)], foreground=[("readonly", FG)],
          selectbackground=[("readonly", PANEL)], selectforeground=[("readonly", FG)],
          bordercolor=[("focus", ACCENT)], lightcolor=[("focus", ACCENT)],
          darkcolor=[("focus", ACCENT)], arrowcolor=[("active", FG)], background=[("active", SEL)])
    s.configure("TButton", background=PANEL, foreground=FG, padding=(14, 7), borderwidth=1,
                bordercolor=PANEL, lightcolor=PANEL, darkcolor=PANEL, focuscolor=PANEL,
                relief="flat")
    s.map("TButton", background=[("pressed", THUMB), ("active", SEL), ("disabled", PANEL2)],
          foreground=[("disabled", DISABLED_FG)], bordercolor=[("focus", ACCENT)],
          lightcolor=[("focus", ACCENT)], darkcolor=[("focus", ACCENT)])
    s.configure("Card.TButton", background=PANEL, foreground=FG, anchor="w", padding=(16, 10),
                borderwidth=0)
    s.map("Card.TButton", background=[("active", SEL)])
    s.configure("Nav.TButton", background=PANEL, foreground=SOFT, anchor="w", padding=(14, 10))
    s.configure("NavOn.TButton", background=SEL, foreground=FG, anchor="w", padding=(14, 10),
                font=("Sans", 10, "bold"))
    s.map("Nav.TButton", background=[("active", SEL)])
    s.map("NavOn.TButton", background=[("active", SEL)])
    s.configure("Chip.TButton", background=PANEL, foreground=SOFT, padding=(12, 5))
    s.configure("ChipOn.TButton", background=ACCENT, foreground=BG, padding=(12, 5),
                font=("Sans", 10, "bold"))
    s.map("Chip.TButton", background=[("active", SEL)])
    s.map("ChipOn.TButton", background=[("active", "#9bb4ff")], foreground=[("active", BG)])
    s.configure("Icon.TButton", background=PANEL, foreground=SOFT, padding=(7, 4))
    s.configure("Danger.TButton", background=DANGER, foreground="#ffffff",
                font=("Sans", 10, "bold"))
    s.map("Danger.TButton", background=[("pressed", "#b23548"), ("active", "#e0566b"),
                                        ("disabled", PANEL2)],
          foreground=[("disabled", DISABLED_FG)])
    s.configure("Accent.TButton", background=ACCENT, foreground=BG, font=("Sans", 10, "bold"))
    s.map("Accent.TButton", background=[("pressed", "#5f7fd9"), ("active", "#9bb4ff"),
                                        ("disabled", PANEL2)],
          foreground=[("disabled", DISABLED_FG), ("active", BG)])
    s.configure("TCheckbutton", background=BG, foreground=FG, indicatorbackground=PANEL,
                indicatorforeground=BG, upperbordercolor=MUTED, lowerbordercolor=MUTED,
                focuscolor=BG, padding=2)
    s.map("TCheckbutton", background=[("active", BG)],
          indicatorbackground=[("selected", ACCENT), ("pressed", SEL)],
          upperbordercolor=[("selected", ACCENT), ("focus", ACCENT)],
          lowerbordercolor=[("selected", ACCENT), ("focus", ACCENT)])
    s.configure("TLabel", background=BG, foreground=FG)
    s.configure("Muted.TLabel", background=BG, foreground=MUTED)
    s.layout("Slim.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {
        "sticky": "ns", "children": [("Vertical.Scrollbar.thumb",
                                      {"expand": "1", "sticky": "nswe"})]})])
    s.configure("Slim.Vertical.TScrollbar", background=THUMB, troughcolor=PANEL,
                bordercolor=PANEL, lightcolor=THUMB, darkcolor=THUMB, gripcount=0, width=12)
    s.map("Slim.Vertical.TScrollbar",
          background=[("active", THUMB_HI), ("pressed", THUMB_HI)],
          lightcolor=[("active", THUMB_HI), ("pressed", THUMB_HI)],
          darkcolor=[("active", THUMB_HI), ("pressed", THUMB_HI)])
    root.option_add("*TCombobox*Listbox.background", PANEL)
    root.option_add("*TCombobox*Listbox.foreground", FG)
    root.option_add("*TCombobox*Listbox.selectBackground", SEL)


def make_textbox(parent, **kw):
    opts = dict(bg=PANEL, fg=FG, relief="flat", padx=12, pady=8, wrap="word",
                highlightthickness=0, font=("Sans", 10))
    opts.update(kw)
    return tk.Text(parent, **opts)


def show_problem(parent, what: str, todo: str = "", detail: str = ""):
    """One plain layout for every problem: what happened, what to do, details to copy."""
    win = tk.Toplevel(parent)
    win.title(APP_NAME)
    win.configure(bg=BG)
    win.transient(parent)
    for text, color in ((what, FG), (todo, SOFT)):
        if text:
            tk.Label(win, text=text, bg=BG, fg=color, wraplength=440, justify="left",
                     anchor="w").pack(fill="x", padx=18, pady=(14, 0))
    if detail:
        box = make_textbox(win, height=7, width=60)
        box.insert("end", detail)
        box.configure(state="disabled")
        box.pack(fill="both", expand=True, padx=18, pady=(12, 0))
    full = "\n\n".join(t for t in (what, todo, detail) if t)

    def copy():
        parent.clipboard_clear()
        parent.clipboard_append(full)
        button.configure(text="Copied ✓")

    bar = ttk.Frame(win)
    bar.pack(fill="x", padx=18, pady=14)
    ttk.Button(bar, text="OK", command=win.destroy).pack(side="right")
    button = ttk.Button(bar, text="Copy", command=copy)
    button.pack(side="right", padx=(0, 8))
    win.bind("<Escape>", lambda _e: win.destroy())


class ConfirmDialog(tk.Toplevel if tk else object):
    """Uninstall confirmation: shows exactly what will be removed."""

    def __init__(self, parent, text: str, has_flatpak: bool, needs_root: bool):
        super().__init__(parent)
        self.title("Confirm uninstall")
        self.configure(bg=BG)
        self.transient(parent)
        self.result = None
        self.delete_data = tk.BooleanVar(value=False)
        self.unused = tk.BooleanVar(value=True)

        ttk.Label(self, text="These will be uninstalled:", font=("Sans", 11, "bold")).pack(
            anchor="w", padx=16, pady=(14, 6))
        box = make_textbox(self, width=64, height=min(16, max(6, text.count("\n") + 2)))
        box.insert("1.0", text)
        box.configure(state="disabled")
        box.pack(fill="both", expand=True, padx=16)

        if has_flatpak:
            ttk.Checkbutton(self, text="Also delete the app's data (~/.var/app/...)",
                            variable=self.delete_data).pack(anchor="w", padx=16, pady=(10, 0))
            ttk.Checkbutton(self, text="Also remove unused Flatpak runtimes",
                            variable=self.unused).pack(anchor="w", padx=16)
        if needs_root:
            ttk.Label(self, text="Your system will ask for your password.").pack(
                anchor="w", padx=16, pady=(10, 0))

        row = ttk.Frame(self)
        row.pack(fill="x", padx=16, pady=14)
        ttk.Button(row, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(row, text="Uninstall", style="Danger.TButton", command=self._ok).pack(
            side="right", padx=(0, 8))
        self.bind("<Escape>", lambda _e: self.destroy())
        apply_cursors(self)
        self.grab_set()
        self.focus_set()

    def _ok(self):
        self.result = {"delete_data": self.delete_data.get(), "unused": self.unused.get()}
        self.destroy()


class InstallDialog(tk.Toplevel if tk else object):
    """Install confirmation: what will be fetched, where from, and the AUR safety step."""

    def __init__(self, parent, text: str, needs_root: bool,
                 aur_rows: list[dict], view_cb, warn: str | None = None,
                 ack_text: str | None = None):
        super().__init__(parent)
        self.title("Confirm install")
        self.configure(bg=BG)
        self.transient(parent)
        self.result = None
        self.ack = tk.BooleanVar(value=not (aur_rows or ack_text))

        ttk.Label(self, text="These will be installed:", font=("Sans", 11, "bold")).pack(
            anchor="w", padx=16, pady=(14, 6))
        box = make_textbox(self, width=68, height=min(16, max(6, text.count("\n") + 2)))
        box.insert("1.0", text)
        box.configure(state="disabled")
        box.pack(fill="both", expand=True, padx=16)

        if aur_rows:
            tk.Label(self, bg=BG, fg=C_AUR, justify="left", anchor="w", wraplength=520,
                     text="AUR packages are made by the community and are not reviewed by "
                          "Arch. They are built on your PC from a script (PKGBUILD) and "
                          "run as you.").pack(fill="x", padx=16, pady=(10, 4))
            ttk.Button(self, text="View PKGBUILD…",
                       command=lambda: view_cb(aur_rows)).pack(anchor="w", padx=16)
            ttk.Checkbutton(self, variable=self.ack, command=self._sync,
                            text="I looked at the script and I trust this package"
                            ).pack(anchor="w", padx=16, pady=(8, 0))
        elif ack_text:
            if warn:
                tk.Label(self, bg=BG, fg=C_AUR, justify="left", anchor="w", wraplength=520,
                         text=warn).pack(fill="x", padx=16, pady=(10, 4))
            ttk.Checkbutton(self, variable=self.ack, command=self._sync,
                            text=ack_text).pack(anchor="w", padx=16, pady=(8, 0))
        if needs_root:
            ttk.Label(self, text="Your system will ask for your password.").pack(
                anchor="w", padx=16, pady=(10, 0))

        row = ttk.Frame(self)
        row.pack(fill="x", padx=16, pady=14)
        ttk.Button(row, text="Cancel", command=self.destroy).pack(side="right")
        self.ok_btn = ttk.Button(row, text="Install", style="Accent.TButton", command=self._ok)
        self.ok_btn.pack(side="right", padx=(0, 8))
        self._sync()
        self.bind("<Escape>", lambda _e: self.destroy())
        apply_cursors(self)
        self.grab_set()
        self.focus_set()

    def _sync(self):
        self.ok_btn.state(["!disabled"] if self.ack.get() else ["disabled"])

    def _ok(self):
        self.result = {}
        self.destroy()


class JobPanel(tk.Frame if tk else object):
    """A running job, shown at the bottom of the main window: progress, and under "Show
    details" the program's output and a line to answer its questions."""

    def __init__(self, parent, title="Working…", plan=None, track=False, removing=False):
        super().__init__(parent, bg=PANEL)
        self.track = track
        self.running = True
        self.retry = None
        self.model = ProgressModel(plan, removing)
        self.parser = ProgressParser()
        self._rows: set = set()
        self._scheduled = False
        self._cur = ""
        self._sender = None
        self._details = False
        self.phase_var = tk.StringVar(value=title)
        self.stats_var = tk.StringVar(value="")

        tk.Label(self, textvariable=self.phase_var, bg=PANEL, fg=FG, font=("Sans", 12, "bold"),
                 anchor="w").pack(fill="x", padx=16, pady=(12, 4))
        if track:
            self.bar = UsageBar(self, 0.0, color=ACCENT, height=10, bg=PANEL)
            self.bar.pack(fill="x", padx=16)
            self.tree = ttk.Treeview(self, columns=("name", "size", "bar", "state"), show="",
                                     height=3, selectmode="none")
            for cid, width, anchor in (("name", 330, "w"), ("size", 80, "e"),
                                       ("bar", 170, "w"), ("state", 100, "e")):
                self.tree.column(cid, width=width, anchor=anchor, stretch=(cid == "name"))
            self.tree.pack(fill="x", padx=16, pady=(8, 0))
        tk.Label(self, textvariable=self.stats_var, bg=PANEL, fg=MUTED, anchor="w").pack(
            fill="x", padx=16, pady=(4, 0))

        self.buttons = ttk.Frame(self)
        self.buttons.pack(side="bottom", fill="x", padx=16, pady=(6, 12))
        self.close_btn = ttk.Button(self.buttons, text="Close", command=self.destroy)
        self.close_btn.pack(side="right")
        self.cancel_btn = ttk.Button(self.buttons, text="Cancel",
                                     command=lambda: self._send_raw("\x03"))
        self.cancel_btn.pack(side="right", padx=(0, 8))
        self.details_btn = ttk.Button(self.buttons, text="Show details ▾",
                                      command=self._toggle_details)
        self.details_btn.pack(side="right", padx=(0, 8))

        self.log_frame = ttk.Frame(self)
        self.text = make_textbox(self.log_frame, font=("Monospace", 9), height=7)
        self.text.pack(fill="both", expand=True)
        self.text.mark_set("linestart", "1.0")
        self.text.mark_gravity("linestart", "left")
        row = ttk.Frame(self.log_frame)
        row.pack(fill="x")
        self.hint_var = tk.StringVar(value="If the program asks something, answer here:")
        self.hint_label = tk.Label(row, textvariable=self.hint_var, bg=BG, fg=MUTED, anchor="w")
        self.hint_label.pack(side="top", fill="x")
        self.mask_var = tk.BooleanVar(value=False)
        self.input_var = tk.StringVar(value="")
        self.entry = ttk.Entry(row, textvariable=self.input_var)
        self.entry.pack(side="left", fill="x", expand=True, pady=(4, 0))
        self.entry.bind("<Return>", lambda _e: self._send_entry())
        self.btn_send = ttk.Button(row, text="Send", command=self._send_entry)
        self.btn_send.pack(side="left", padx=(8, 0), pady=(4, 0))
        self.btn_yes = ttk.Button(row, text="Yes", command=lambda: self._send_text("y"))
        self.btn_yes.pack(side="left", padx=(8, 0), pady=(4, 0))
        self.btn_no = ttk.Button(row, text="No", command=lambda: self._send_text("n"))
        self.btn_no.pack(side="left", padx=(8, 0), pady=(4, 0))
        self.close_btn.state(["disabled"])
        self.set_sender(None)
        self._toggle_details()  # open from the start, so a question is never hidden
        apply_cursors(self)

    # -- input line ----------------------------------------------------------
    def set_sender(self, send):
        """execute() calls this with a function that types into the running program, or None."""
        self._sender = send
        st = ["!disabled"] if send else ["disabled"]
        for w in (self.entry, self.btn_send, self.btn_yes, self.btn_no, self.cancel_btn):
            w.state(st)

    def _apply_mask(self):
        self.entry.configure(show="•" if self.mask_var.get() else "")

    def _send_raw(self, text):
        if self._sender:
            self._sender(text)

    def _send_text(self, text):
        self._send_raw(text + "\n")

    def _send_entry(self):
        self._send_text(self.input_var.get())
        self.input_var.set("")
        self.mask_var.set(False)
        self._apply_mask()

    # -- output --------------------------------------------------------------
    def write(self, s: str):
        if self.track:
            changed = False
            for ev in self.parser.feed(s):
                changed |= self.model.apply(ev)
            if changed:
                self._schedule()
        self._append(s)

    def _append(self, s: str):
        """Terminal-style output: a carriage return rewrites the current line (progress bars)."""
        t = self.text
        for tok in re.split(r"(\r\n|\n|\r)", ANSI_RE.sub("", s)):
            if tok in ("\n", "\r\n"):
                self._show_partial()
                t.insert("end", "\n")
                t.mark_set("linestart", "end-1c")
                self._cur = ""
            elif tok == "\r":
                self._cur = ""
            elif tok:
                self._cur += tok
        self._show_partial()
        t.see("end")
        self._check_prompt()

    def _show_partial(self):
        self.text.delete("linestart", "end-1c")
        self.text.insert("end", self._cur)

    def _check_prompt(self):
        if not self._cur or not PROMPT_RE.search(self._cur):
            return
        secret = bool(SECRET_RE.search(self._cur))
        self.hint_var.set("The program is asking for your password:" if secret
                          else "The program is asking you a question:")
        self.hint_label.configure(fg=C_AUR, font=("Sans", 11, "bold"))  # make it stand out
        self.mask_var.set(secret)
        self._apply_mask()
        if not self._details:
            self._toggle_details()
        self.entry.focus_set()

    def _toggle_details(self):
        self._details = not self._details
        if self._details:
            self.log_frame.pack(fill="both", expand=True, padx=16, pady=(6, 0))
            self.details_btn.configure(text="Hide details ▴")
        else:
            self.log_frame.pack_forget()
            self.details_btn.configure(text="Show details ▾")

    # -- progress view -------------------------------------------------------
    def _schedule(self):
        if not self._scheduled:
            self._scheduled = True
            self.after(100, self._tick)

    def _tick(self):
        self._scheduled = False
        m = self.model
        self.phase_var.set(m.phase)
        self.bar.set(m.overall)
        self.stats_var.set(m.stats_text())
        for it in m.items:
            if it["key"] not in self._rows:
                self.tree.insert("", "end", iid=it["key"])
                self._rows.add(it["key"])
                it["dirty"] = True
            if it["dirty"]:
                self.tree.item(it["key"], values=(
                    it["name"], human(it["size"]) if it["size"] else "", bar_text(it["pct"]),
                    it["state"]))
                it["dirty"] = False

    def finish(self, ok: bool, terminal: bool = False, note: str = ""):
        self.running = False
        self.set_sender(None)
        self._append("\n✔ Done.\n" if ok else "\n⚠ Something reported an error - see above.\n")
        if self.track:
            self.model.finish(ok)
            self._tick()
        self.phase_var.set("Done ✓" if ok else "Finished with errors")
        if note:
            self.phase_var.set("Nothing was uninstalled" if self.model.removing else "Nothing was changed")
            self.stats_var.set(note)
            if self.retry:
                ttk.Button(self.buttons, text="Try again", command=self.retry).pack(
                    side="right", padx=(0, 8))
        elif not ok and not self._details:
            self._toggle_details()
        self.hint_label.configure(fg=MUTED, font=("Sans", 10))
        self.hint_var.set("Finished.")
        self.close_btn.state(["!disabled"])


class TextWindow(tk.Toplevel if tk else object):
    """Read-only text viewer (used for PKGBUILDs)."""

    def __init__(self, parent, title: str, header: str = ""):
        super().__init__(parent)
        self.title(title)
        self.configure(bg=BG)
        self.geometry("860x580")
        if header:
            tk.Label(self, text=header, bg=BG, fg=C_AUR, justify="left", anchor="w",
                     wraplength=820, padx=12, pady=8).pack(fill="x")
        frame = ttk.Frame(self)
        frame.pack(fill="both", expand=True, padx=12)
        self.text = make_textbox(frame, wrap="none", font=("Monospace", 9))
        sb = AutoScrollbar(frame, command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set, state="disabled")
        self.text.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        ttk.Button(self, text="Close", command=self.destroy).pack(anchor="e", padx=12, pady=10)
        self.set_text("Loading…")

    def set_text(self, s: str):
        try:
            self.text.configure(state="normal")
            self.text.delete("1.0", "end")
            self.text.insert("end", s)
            self.text.configure(state="disabled")
        except tk.TclError:  # window was closed meanwhile
            pass


def L(parent, text, fg=FG, size=10, bold=False, bg=PANEL, **kw):
    """Small label helper for the card-style panels."""
    return tk.Label(parent, text=text, bg=bg, fg=fg, anchor="w", justify="left",
                    font=("Sans", size, "bold") if bold else ("Sans", size), **kw)


class UsageBar(tk.Canvas if tk else object):
    def __init__(self, parent, frac, color=None, height=8, bg=PANEL):
        super().__init__(parent, height=height, bg=bg, highlightthickness=0, bd=0)
        self.h = height
        self.fixed_color = color
        self.set(frac)
        self.bind("<Configure>", lambda _e: self._draw())

    def set(self, frac):
        self.frac = max(0.0, min(1.0, frac))
        self.color = self.fixed_color or (C_BAD if self.frac > 0.95
                                          else C_AUR if self.frac > 0.85 else ACCENT)
        self._draw()

    def _draw(self):
        self.delete("all")
        w = max(self.winfo_width(), 1)
        self.create_rectangle(0, 0, w, self.h, fill=SEL, outline="")
        self.create_rectangle(0, 0, int(w * self.frac), self.h, fill=self.color, outline="")


class SegBar(tk.Canvas if tk else object):
    """Shows how a disk is split into partitions."""

    def __init__(self, parent, segments, height=10, bg=PANEL):
        super().__init__(parent, height=height, bg=bg, highlightthickness=0, bd=0)
        self.h = height
        self.segments = segments
        self.bind("<Configure>", lambda _e: self._draw())

    def _draw(self):
        self.delete("all")
        w = max(self.winfo_width(), 1)
        self.create_rectangle(0, 0, w, self.h, fill=SEL, outline="")
        x = 0.0
        for frac, color in self.segments:
            x2 = x + w * frac
            self.create_rectangle(int(x), 0, max(int(x) + 2, int(x2) - 2), self.h,
                                  fill=color, outline="")
            x = x2


class AutoScrollbar(ttk.Scrollbar if ttk else object):
    """Slim scrollbar with a clear handle; it hides itself when everything already fits."""

    def __init__(self, parent, **kw):
        kw.setdefault("orient", "vertical")
        kw.setdefault("style", "Slim.Vertical.TScrollbar")
        super().__init__(parent, **kw)
        self._shown = True

    def set(self, lo, hi):
        if float(lo) <= 0.0 and float(hi) >= 1.0:
            if self._shown:
                self.pack_forget()
                self._shown = False
        elif not self._shown:
            self.pack(side="right", fill="y")
            self._shown = True
        super().set(lo, hi)


def parse_pacman_sl(text: str) -> dict[str, dict]:
    """Parse `pacman -Sl` output into name -> {repo, version} for every package on offer."""
    out: dict[str, dict] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            out.setdefault(parts[1], {"repo": parts[0], "version": parts[2]})  # first repo wins
    return out


REPO_CATALOGS = ("/usr/share/swcatalog/xml/*.xml*", "/var/lib/swcatalog/xml/*.xml*")
FLATHUB_CATALOGS = ("/var/lib/flatpak/appstream/flathub/*/active/appstream.xml.gz",
                    "~/.local/share/flatpak/appstream/flathub/*/active/appstream.xml.gz")


def release_time(component) -> int:
    """When the newest stable release listed for an app came out (0 if unknown)."""
    newest = 0
    for release in component.findall("releases/release"):
        if release.get("type") in ("development", "snapshot"):
            continue
        try:
            if release.get("timestamp"):
                stamp = int(release.get("timestamp"))
            else:
                stamp = int(time.mktime(time.strptime(release.get("date", "")[:10], "%Y-%m-%d")))
        except (ValueError, OverflowError):
            continue
        newest = max(newest, stamp)
    return newest


def check_updates() -> dict:
    """Pending updates without root and without touching the system package database."""
    found, errors = [], []

    def ask(source, cmd, none_codes):
        try:
            r = run(cmd, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(str(exc))
            return
        if r.returncode not in none_codes:
            errors.append(r.stderr.strip() or f"{cmd[0]} failed")
            return
        for line in r.stdout.splitlines():
            if source == "pacman":  # name old -> new
                parts = line.split()
                if len(parts) >= 4 and parts[2] == "->":
                    found.append({"source": source, "id": parts[0], "old": parts[1], "new": parts[3]})
            else:  # application id, new version
                parts = line.split("\t")
                if parts[0] and parts[0] != "Application ID":
                    found.append({"source": source, "id": parts[0], "old": "",
                                  "new": parts[1] if len(parts) > 1 else ""})

    if shutil.which("pacman"):
        if shutil.which("checkupdates"):
            ask("pacman", ["checkupdates", "--nocolor"], (0, 2))  # 2 means nothing to update
        else:
            errors.append("Install pacman-contrib to check repo updates")
    if shutil.which("flatpak"):
        ask("flatpak", ["flatpak", "remote-ls", "--updates", "--columns=application,version"], (0,))
    if not (shutil.which("pacman") or shutil.which("flatpak")):
        errors.append("Neither pacman nor flatpak was found")
    return {"updates": found, "errors": errors, "checked": time.time()}


def app_details(stream, source: str, ident: str) -> dict | None:
    """Long description, license and PNG screenshot links of one app in a catalog."""
    parser = ET.iterparse(stream, events=("start", "end"))
    _event, root = next(parser)
    base = root.get("media_baseurl", "")
    for event, el in parser:
        if event != "end" or el.tag != "component":
            continue
        found = el.findtext("pkgname") if source == "repo" else el.findtext("id", "").removesuffix(".desktop")
        if found != ident:
            root.clear()
            continue
        paragraphs = []
        desc = next((d for d in el.findall("description") if not d.attrib), None)
        for node in desc if desc is not None else []:
            if node.attrib:  # translation
                continue
            items = [node] if node.tag == "p" else [li for li in node if not li.attrib]
            for item in items:
                text = " ".join("".join(item.itertext()).split())
                if text:
                    paragraphs.append(text if node.tag == "p" else "• " + text)
        shots = []
        for shot in el.iter("screenshot"):
            images = [i for i in shot.findall("image") if (i.text or "").strip().endswith(".png")]
            images.sort(key=lambda i: abs(int(i.get("width") or 2000) - 624))
            if images:
                url = images[0].text.strip()
                if not url.startswith("http") and base:
                    url = base.rstrip("/") + "/" + url
                if url.startswith("https://"):
                    shots.append(url)
        return {"text": "\n\n".join(paragraphs), "license": el.findtext("project_license", ""),
                "shots": shots[:2]}
    return None


def find_details(source: str, ident: str) -> dict:
    patterns = REPO_CATALOGS if source == "repo" else FLATHUB_CATALOGS
    for pattern in patterns:
        for path in glob.glob(os.path.expanduser(pattern)):
            try:
                with (gzip.open if path.endswith(".gz") else open)(path, "rb") as fh:
                    found = app_details(fh, source, ident)
                if found:
                    return found
            except (OSError, EOFError, ET.ParseError, StopIteration):
                log_error(traceback.format_exc())
    return {"text": "", "license": "", "shots": []}


def fetch_image(url: str) -> bytes:
    try:
        with urllib.request.urlopen(url, timeout=10) as reply:
            data = reply.read(5 * 1024 ** 2)
        return data if data.startswith(b"\x89PNG") else b""
    except (OSError, ValueError):
        return b""


def parse_appstream(stream, source: str) -> list[dict]:
    """Desktop apps in an AppStream catalog. Read piece by piece: the files are large."""
    apps = []
    parser = ET.iterparse(stream, events=("start", "end"))
    _event, root = next(parser)
    for event, el in parser:
        if event != "end" or el.tag != "component":
            continue
        if el.get("type") in ("desktop-application", "desktop"):
            text = {}
            icon = next((i.text or "" for i in el.findall("icon") if i.get("type") == "cached"), "")
            for child in el:  # entries with xml:lang are translations
                if child.tag in ("id", "name", "summary", "pkgname") and not child.attrib:
                    text[child.tag] = (child.text or "").strip()
            ident = text.get("pkgname", "")
            if source == "flatpak":
                bundle = next((b.text or "" for b in el.findall("bundle")
                               if b.get("type") == "flatpak"), "")
                ident = bundle.split("/")[1] if bundle.startswith("app/") else ""
            if ident and text.get("name"):
                tags = ";".join(c.text or "" for c in el.findall("categories/category"))
                apps.append({"key": text.get("id", ident).removesuffix(".desktop").lower(),
                             "id": ident, "source": source, "name": text["name"],
                             "desc": text.get("summary", ""), "category": main_category(tags), "icon": icon.strip(), "released": release_time(el)})
        root.clear()
    return apps


REPO_ICON_DIRS = ("/usr/share/swcatalog/icons/*", "/var/lib/swcatalog/icons/*")


def icon_index(bases) -> dict[str, str]:
    """file name -> path for the catalog icons under these folders (64 px preferred)."""
    out: dict[str, str] = {}
    for size in ("64x64", "48x48", "128x128"):
        for base in bases:
            for ext in ("png", "jxl"):
                for path in glob.glob(f"{base}/{size}/*.{ext}"):
                    out.setdefault(os.path.basename(path), path)
    return out


ICON_ROOTS = ("~/.local/share/icons", "/usr/share/icons",
              "/var/lib/flatpak/exports/share/icons", "~/.local/share/flatpak/exports/share/icons")
PIXMAP_DIR = "/usr/share/pixmaps"


def find_icon_file(name: str) -> str:
    """The PNG or SVG file behind an icon name: the standard theme first, then any theme."""
    if name.startswith("/"):
        return name if name.endswith((".png", ".svg")) and os.path.exists(name) else ""
    if not name:
        return ""
    safe = glob.escape(name)
    roots = [os.path.expanduser(r) for r in ICON_ROOTS]
    patterns = [f"{r}/hicolor/{size}/apps/{safe}.png" for r in roots
                for size in ("48x48", "64x64", "32x32", "128x128", "256x256")]
    patterns += [f"{r}/hicolor/scalable/apps/{safe}.svg" for r in roots]
    patterns += [f"{PIXMAP_DIR}/{safe}.{ext}" for ext in ("png", "svg")]
    patterns += [f"{r}/*/{middle}/{safe}.{ext}" for r in roots
                 for middle in ("*/apps", "apps/*", "*/*") for ext in ("svg", "png")]
    for pattern in patterns:
        found = sorted(glob.glob(pattern))
        if found:
            return found[0]
    return ""


def png_cache_path(path: str) -> Path:
    """Where the PNG copy of an SVG or JPEG XL icon is kept."""
    stamp = f"{path}:{os.path.getmtime(path)}"
    return CACHE_DIR / "ark-manager" / "icons" / (
        hashlib.sha256(stamp.encode()).hexdigest()[:24] + ".png")


def to_png(path: str) -> str:
    """Convert an icon Tk can't draw into a cached PNG ("" if that isn't possible)."""
    tool = "djxl" if path.endswith(".jxl") else "rsvg-convert"
    if not shutil.which(tool):
        return ""
    try:
        target = png_cache_path(path)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            part = target.with_name("part-" + target.name)  # never leave a half-written icon
            cmd = ([tool, path, str(part)] if tool == "djxl"
                   else [tool, "-w", "32", "-h", "32", "-a", "-o", str(part), path])
            run(cmd, timeout=5)
            if part.exists():
                part.replace(target)
        return str(target) if target.exists() else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def desktop_icon(desktop_file: str) -> str:
    """A drawable image for a launcher's Icon= line, or ""."""
    try:
        with open(desktop_file, encoding="utf-8", errors="ignore") as fh:
            name = next((ln[5:].strip() for ln in fh if ln.startswith("Icon=")), "")
    except OSError:
        return ""
    path = find_icon_file(name)
    return to_png(path) if path.endswith(".svg") else path


def load_catalog() -> tuple[list[dict], list[str]]:
    """Every app in the installed catalogs, plus a note for each catalog that is missing."""
    repo_files = [p for pattern in REPO_CATALOGS for p in glob.glob(pattern)]
    flat_files = [p for pattern in FLATHUB_CATALOGS
                  for p in glob.glob(os.path.expanduser(pattern))]
    if flat_files:  # system and user installs hold the same list: read only the newest
        flat_files = [max(flat_files, key=os.path.getmtime)]
    apps, notes = [], []
    for source, files in (("repo", repo_files), ("flatpak", flat_files)):
        for path in files:
            try:
                with (gzip.open if path.endswith(".gz") else open)(path, "rb") as fh:
                    found = parse_appstream(fh, source)
                icons = icon_index(REPO_ICON_DIRS if source == "repo"
                                   else (str(Path(path).parent / "icons"),))
                for a in found:
                    a["icon"] = icons.get(a["icon"], "")
                apps += found
            except (OSError, EOFError, ET.ParseError, StopIteration):
                log_error(traceback.format_exc())
                notes.append(f"couldn’t read {Path(path).name}")
    if not repo_files:
        notes.append("install archlinux-appstream-data to list all repo apps")
    return apps, notes


def category_results(category: str, apps: list[dict], repo_info: dict, installed: set[str],
                     source: str = "", text: str = "") -> list[dict]:
    """Every app of the category that this computer can install, from A to Z."""
    text = text.strip().lower()

    def wanted(r):
        return (not source or r["source"] == source) and (
            text in r["name"].lower() or text in r["desc"].lower())

    seen_names: set[str] = set()
    seen_keys: set[str] = set()
    rest = []
    for a in sorted(apps, key=lambda a: a["source"] != "repo"):  # the repo copy wins
        if a["category"] != category or not wanted(a):
            continue
        if a["key"] in seen_keys or a["name"].lower() in seen_names:
            continue
        if a["source"] == "repo":
            info = repo_info.get(a["id"])
            if not info:
                continue
            row = build_results("", [{**info, "name": a["id"], "desc": a["desc"],
                                      "installed": False}], [], [], installed)[0]
        else:
            if not shutil.which("flatpak"):
                continue
            row = build_results("", [], [{**a, "version": "", "remote": "flathub"}], [],
                                installed)[0]
        row["name"] = a["name"]
        seen_keys.add(a["key"])
        seen_names.add(a["name"].lower())
        rest.append(row)
    return sorted(rest, key=lambda r: r["name"].lower())


def load_icon(path: str):
    """A list-sized (about 32 px) image; a plain square when there is no usable file."""
    if path:
        try:
            image = tk.PhotoImage(file=path)
            factor = max(1, round(image.width() / 32))
            return image.subsample(factor) if factor > 1 else image
        except Exception:  # noqa: BLE001 - a broken icon must not break the list
            pass
    image = tk.PhotoImage(width=32, height=32)
    image.put("#3a4366", to=(0, 0, 32, 32))
    return image


class ScrollFrame(ttk.Frame if ttk else object):
    """A frame whose content scrolls vertically, but only when it doesn't fit."""

    def __init__(self, parent):
        super().__init__(parent)
        self.canvas = tk.Canvas(self, bg=BG, highlightthickness=0, bd=0)
        sb = AutoScrollbar(self, command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=sb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.inner = tk.Frame(self.canvas, bg=BG)
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", self._sync)
        self.canvas.bind("<Configure>", self._sync)
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.canvas.bind_all(seq, self._wheel, add="+")

    def _fits(self) -> bool:
        return self.inner.winfo_reqheight() <= self.canvas.winfo_height()

    def _sync(self, _e=None):
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        self.canvas.itemconfigure(self._win, width=w)
        # the scroll area is never smaller than the window, so short content stays at the top
        self.canvas.configure(scrollregion=(0, 0, w, max(self.inner.winfo_reqheight(), h)))
        if self._fits():
            self.canvas.yview_moveto(0)

    def _wheel(self, e):
        w = self.winfo_containing(e.x_root, e.y_root)
        if w is None or not str(w).startswith(str(self)) or self._fits():
            return
        num = getattr(e, "num", 0)
        if num == 4:
            step = -3
        elif num == 5:
            step = 3
        else:
            step = -1 if e.delta > 0 else 1
        self.canvas.yview_scroll(step, "units")


class CacheDialog(tk.Toplevel if tk else object):
    """Pick which ~/.cache folders to delete."""

    def __init__(self, parent, entries, on_delete):
        super().__init__(parent)
        self.title("App caches")
        self.configure(bg=BG)
        self.transient(parent)
        ttk.Label(self, text="Biggest cache folders in ~/.cache", font=("Sans", 11, "bold")
                  ).pack(anchor="w", padx=16, pady=(14, 2))
        ttk.Label(self, style="Muted.TLabel", text="Apps rebuild these, but the first launch "
                  "afterwards can be slower. Pick the ones to delete.").pack(anchor="w", padx=16)
        self.tree = ttk.Treeview(self, columns=("name", "size"), show="headings",
                                 selectmode="extended", height=14)
        self.tree.heading("name", text="Folder")
        self.tree.heading("size", text="Size")
        self.tree.column("name", width=320)
        self.tree.column("size", width=100, anchor="e")
        for name, size in entries:
            self.tree.insert("", "end", iid=name, values=(name, human(size)))
        self.tree.pack(fill="both", expand=True, padx=16, pady=10)
        row = ttk.Frame(self)
        row.pack(fill="x", padx=16, pady=(0, 14))
        ttk.Button(row, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(row, text="Delete selected", style="Danger.TButton",
                   command=lambda: self._ok(on_delete)).pack(side="right", padx=(0, 8))
        self.bind("<Escape>", lambda _e: self.destroy())

    def _ok(self, cb):
        names = list(self.tree.selection())
        self.destroy()
        if names:
            cb(names)


PART_COLORS = (ACCENT, C_FLATPAK, C_AUR, "#c58af9", "#5fd1e0", "#f0a07c")


def part_colors(d: dict) -> dict:
    """partition path -> colour, stable per partition position."""
    return {p["path"]: PART_COLORS[i % len(PART_COLORS)] for i, p in enumerate(d["partitions"])}


def swatch(parent, color, size=10):
    return tk.Frame(parent, width=size, height=size, bg=color)


def apply_cursors(widget):
    """Give buttons, checkboxes and dropdowns a hand cursor."""
    try:
        for child in widget.winfo_children():
            if child.winfo_class() in ("TButton", "TCheckbutton", "TCombobox"):
                child.configure(cursor="hand2")
            apply_cursors(child)
    except tk.TclError:
        pass


def page_header(parent, title: str, subtitle: str):
    box = tk.Frame(parent, bg=BG)
    box.pack(fill="x", padx=14, pady=(14, 0))
    tk.Label(box, text=title, bg=BG, fg=FG, font=("Sans", 15, "bold"), anchor="w").pack(side="left")
    tk.Label(box, text=subtitle, bg=BG, fg=MUTED, font=("Sans", 10), anchor="w").pack(
        side="left", padx=(12, 0), pady=(4, 0))
    return box


def set_empty(label, text: str):
    """Show (or hide) a centred message on top of an empty list."""
    if text:
        label.configure(text=text)
        label.place(relx=0.5, rely=0.4, anchor="center")
    else:
        label.place_forget()


class SearchBox(ttk.Frame if ttk else object):
    """A search field with a placeholder and a clear button."""

    def __init__(self, parent, var, placeholder: str, width: int = 34):
        super().__init__(parent)
        self.var = var
        self.entry = ttk.Entry(self, textvariable=var, width=width)
        self.entry.pack(side="left", fill="x", expand=True)
        self.clear_btn = ttk.Button(self, text="✕", style="Icon.TButton", width=2,
                                    command=self.clear)
        self.hint = tk.Label(self.entry, text=placeholder, fg=MUTED, bg=PANEL, cursor="xterm")
        self.hint.bind("<Button-1>", lambda _e: self.entry.focus_set())
        self._clear_shown = False
        var.trace_add("write", lambda *_: self._sync())
        self._sync()

    def _sync(self):
        if self.var.get():
            self.hint.place_forget()
            if not self._clear_shown:
                self.clear_btn.pack(side="left", padx=(4, 0))
                self._clear_shown = True
        else:
            self.hint.place(x=10, rely=0.5, anchor="w")
            if self._clear_shown:
                self.clear_btn.pack_forget()
                self._clear_shown = False

    def clear(self):
        self.var.set("")
        self.entry.focus_set()


COLUMNS = (
    ("name", "Name", 230, "w"),
    ("id", "Package", 170, "w"),
    ("category", "Category", 130, "w"),
    ("version", "Version", 110, "w"),
    ("size", "Size", 90, "e"),
    ("date", "Installed", 100, "w"),
    ("source", "Source", 80, "w"),
)
SORT_KEYS = {
    "name": lambda r: r["name"].lower(),
    "id": lambda r: r["id"].lower(),
    "category": lambda r: (r.get("category") or "~", r["name"].lower()),
    "version": lambda r: r["version"],
    "size": lambda r: r["size"],
    "date": lambda r: r["date"],
    "source": lambda r: (r["source"], r["name"].lower()),
}
GET_COLUMNS = (
    ("name", "Name", 190, "w"),
    ("desc", "Description", 280, "w"),
    ("source", "Source", 180, "w"),
    ("version", "Version", 100, "w"),
    ("trust", "Trust info", 210, "w"),
    ("state", "", 90, "e"),
)


class App(tk.Tk if tk else object):
    def __init__(self, initial_file=None):
        super().__init__()
        self.title(APP_NAME)
        self.geometry("1140x740")
        self.minsize(900, 540)
        self.cfg = load_config()
        self.rows: list[dict] = []
        self.catalog, self.icon_paths, self.icon_images = None, {}, {}
        self.catalog_lock, self.catalog_requested = threading.Lock(), False
        self.icons_wanted, self.icons_tried, self.update_result = set(), set(), None
        self.page, self.shot_images = None, []
        self.checking_updates = False
        self.by_iid: dict[str, dict] = {}
        self.sort_col, self.sort_rev = "name", False
        self.jobs: queue.Queue = queue.Queue()
        self.mode = "installed"
        self.search_token = 0
        self.searching = None           # (query, use_aur) while a search is running
        self.raw_search = None          # (query, repo, flatpak, aur, errors, aur_used)
        self.results: dict[str, dict] = {}
        self.drives: list[dict] = []
        self.reclaim: list[dict] = []
        self.health: dict = {}
        self.expanded: set[str] = set()
        self.file_rows: dict[str, dict] = {}
        self.file_extra: list[dict] = []
        self.file_info: dict = {}
        setup_style(self)
        self._build()
        self.bind("<F5>", lambda _e: self.reload())
        self.bind("<Control-f>", lambda _e: self._focus_search())
        self.bind("<Control-q>", lambda _e: self.destroy())
        self.bind("<Control-Key-1>", lambda _e: self.set_mode("installed"))
        self.bind("<Control-Key-2>", lambda _e: self.set_mode("get"))
        self.bind("<Control-Key-3>", lambda _e: self.set_mode("file"))
        self.bind("<Control-Key-4>", lambda _e: self.set_mode("storage"))
        self.after(100, self._poll)
        self.reload()
        if initial_file:
            self.after(300, lambda: self.open_file(initial_file))

    # -- layout --------------------------------------------------------------
    def _build(self):
        side = tk.Frame(self, bg=PANEL, width=200)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        tk.Label(side, text="ark", bg=PANEL, fg=FG, font=("Sans", 12, "bold"),
                 anchor="w").pack(fill="x", padx=16, pady=(18, 12))
        self.tab_btns = {}
        for key, label in (("installed", "My apps"), ("get", "Find apps"), ("file", "Install a file"),
                           ("storage", "Free up space")):
            b = ttk.Button(side, text=label, command=lambda k=key: self.set_mode(k))
            b.pack(fill="x", padx=8, pady=2)
            self.tab_btns[key] = b
        disk = tk.Frame(side, bg=PANEL)
        disk.pack(side="bottom", fill="x", padx=14, pady=14)
        self.side_disk_var = tk.StringVar(value="Disk: …")
        tk.Label(disk, textvariable=self.side_disk_var, bg=PANEL, fg=MUTED, anchor="w",
                 font=("Sans", 9)).pack(fill="x")
        self.side_bar = UsageBar(disk, 0.0, height=6)
        self.side_bar.pack(fill="x", pady=(4, 0))
        tk.Label(disk, text=f"ark v{VERSION}", bg=PANEL, fg=MUTED, anchor="w",
                 font=("Sans", 9)).pack(fill="x", pady=(8, 0))
        body = self.body = ttk.Frame(self)
        self.job = None
        body.pack(side="left", fill="both", expand=True)
        self._build_banner(body)
        self.page_installed = ttk.Frame(body)
        self.page_get = ttk.Frame(body)
        self.page_file = ttk.Frame(body)
        self.page_storage = ttk.Frame(body)
        self._build_installed(self.page_installed)
        self._build_get(self.page_get)
        self._build_file(self.page_file)
        self._build_storage(self.page_storage)
        self.set_mode("installed")
        apply_cursors(self)
        self._update_banner()

    def _build_banner(self, body):
        self.banner_slot = tk.Frame(body, bg=BG)
        self.banner_slot.pack(fill="x")
        self.banner = tk.Frame(self.banner_slot, bg="#3a2f17")
        tk.Label(self.banner, bg="#3a2f17", fg=C_AUR, justify="left", anchor="w", wraplength=760,
                 text="Flatpak apps may not show in your launcher yet. This session doesn't "
                      "include Flatpak's app folders (XDG_DATA_DIRS), which usually just means "
                      "you need to log out and back in once. Until then, start them with "
                      "Launch on the My apps page.").pack(side="left", fill="x", expand=True,
                                                           padx=14, pady=10)
        ttk.Button(self.banner, text="Dismiss", command=self._dismiss_banner).pack(
            side="right", padx=14)
        self._banner_shown = False

    def _update_banner(self):
        show = not self.cfg.get("hide_flatpak_banner") and not session_has_flatpak_dirs()
        if show and not self._banner_shown:
            self.banner.pack(fill="x")
            self._banner_shown = True
        elif not show and self._banner_shown:
            self.banner.pack_forget()
            self._banner_shown = False

    def _dismiss_banner(self):
        self.cfg["hide_flatpak_banner"] = True
        save_config(self.cfg)
        self._update_banner()

    def set_mode(self, mode: str):
        self.mode = mode
        pages = {"installed": self.page_installed, "get": self.page_get,
                 "file": self.page_file, "storage": self.page_storage}
        for pg in pages.values():
            pg.pack_forget()
        pages[mode].pack(fill="both", expand=True)
        for k, b in self.tab_btns.items():
            b.configure(style="NavOn.TButton" if k == mode else "Nav.TButton")
        if mode == "storage":
            self.refresh_storage()
        elif mode == "file":
            self.refresh_downloads()
        else:
            self._current_search().focus_set()

    def _focus_search(self):
        if self.mode not in ("storage", "file"):
            self._current_search().focus_set()
        return "break"

    def _current_search(self):
        return self.search_entry if self.mode == "installed" else self.get_entry

    def _build_installed(self, p):
        page_header(p, "My apps", "Apps on this computer")
        top = ttk.Frame(p)
        top.pack(fill="x", padx=14, pady=(10, 8))
        self.search = tk.StringVar()
        self.search.trace_add("write", lambda *_: self.refresh_table())
        box = SearchBox(top, self.search, "Search installed apps…")
        box.pack(side="left")
        self.search_entry = box.entry
        self.search_entry.bind("<Escape>", lambda _e: self.search.set(""))
        self.view = tk.StringVar(value="Apps")
        self.source = tk.StringVar(value="All sources")
        self.cat = tk.StringVar(value="All")
        for var, values, width in ((self.view, ("Apps", "All packages"), 13),
                                   (self.source, ("All sources", "Native (pacman)", "Flatpak", "AppImage"), 15)):
            cb = ttk.Combobox(top, textvariable=var, values=values, state="readonly", width=width)
            cb.pack(side="left", padx=(8, 0))
            cb.bind("<<ComboboxSelected>>", lambda _e: self.refresh_table())
        ttk.Button(top, text="Refresh (F5)", command=self.reload).pack(side="right")
        self.chip_frame = ttk.Frame(p)
        self.chip_frame.pack(fill="x", padx=14, pady=(0, 8))
        self._chips_shown, self._chips_key = True, None

        mid = ttk.Frame(p)
        mid.pack(fill="both", expand=True, padx=14)
        self._inst_mid = mid
        self.tree = ttk.Treeview(mid, columns=[c[0] for c in COLUMNS], show="tree headings",
                                 style="Apps.Treeview",
                                 selectmode="extended")
        for cid, title, width, anchor in COLUMNS:
            self.tree.heading(cid, text=title, anchor=anchor, command=lambda c=cid: self.sort_by(c))
            self.tree.column(cid, width=width, anchor=anchor, stretch=(cid == "name"))
        sb = AutoScrollbar(mid, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree_empty = tk.Label(self.tree, text="", bg=PANEL, fg=MUTED, font=("Sans", 11))
        self.tree.column("#0", width=56, stretch=False)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self.show_details())
        self.tree.bind("<Delete>", lambda _e: self.uninstall())
        self.tree.bind("<Return>", lambda _e: self.launch_selected())

        self.details = make_textbox(p, height=7, state="disabled")
        self.details.pack(fill="x", padx=14, pady=(8, 0))

        bottom = ttk.Frame(p)
        bottom.pack(fill="x", padx=14, pady=10)
        self.status = tk.StringVar(value="Loading…")
        ttk.Label(bottom, textvariable=self.status, style="Muted.TLabel").pack(side="left")
        self.btn_remove = ttk.Button(bottom, text="Uninstall", style="Danger.TButton",
                                     command=self.uninstall)
        self.btn_remove.pack(side="right")
        self.btn_launch = ttk.Button(bottom, text="Launch", command=self.launch_selected)
        self.btn_launch.pack(side="right", padx=(0, 8))
        self.btn_remove.state(["disabled"])
        self.btn_launch.state(["disabled"])

    def _build_get(self, p):
        page_header(p, "Find apps", "Search, or pick a category")
        top = ttk.Frame(p)
        top.pack(fill="x", padx=14, pady=(10, 8))
        self.q = tk.StringVar()
        box = SearchBox(top, self.q, "Search for apps to install…")
        box.pack(side="left")
        self.get_entry = box.entry
        self.get_entry.bind("<Return>", lambda _e: self.do_search())
        self.get_entry.bind("<Escape>", lambda _e: self.q.set(""))
        self.get_source = tk.StringVar(value="All sources")
        cb = ttk.Combobox(top, textvariable=self.get_source, state="readonly", width=15,
                          values=("All sources", "Official repos", "Flathub"))
        cb.pack(side="left", padx=(8, 0))
        cb.bind("<<ComboboxSelected>>", lambda _e: self.show_results())
        self.include_aur = tk.BooleanVar(value=bool(self.cfg.get("include_aur", False)))
        ttk.Checkbutton(top, text="Include AUR (community)", variable=self.include_aur,
                        command=self._aur_toggled).pack(side="left", padx=(12, 0))
        ttk.Button(top, text="Search", command=self.do_search).pack(side="right")

        self.browse, self.browse_rows = None, {}
        self.gcats = ScrollFrame(p)
        self._build_categories(self.gcats.inner)
        self.gbody = ttk.Frame(p)
        self.backbar = ttk.Frame(self.gbody)
        ttk.Button(self.backbar, text="‹ Back", command=self.show_categories).pack(side="left")
        self.browse_title = tk.StringVar()
        ttk.Label(self.backbar, textvariable=self.browse_title).pack(side="left", padx=(12, 0))
        self.filter = tk.StringVar()
        self.filter_box = SearchBox(self.backbar, self.filter, "Filter this category…")
        self.filter_box.pack(side="right")
        self.filter.trace_add("write", lambda *_: self.show_category())

        mid = self.gmid = ttk.Frame(self.gbody)
        mid.pack(fill="both", expand=True, padx=14)
        self.gtree = ttk.Treeview(mid, columns=[c[0] for c in GET_COLUMNS], show="tree headings",
                                  style="Apps.Treeview",
                                  selectmode="extended")
        for cid, title, width, anchor in GET_COLUMNS:
            self.gtree.heading(cid, text=title, anchor=anchor)
            self.gtree.column(cid, width=width, anchor=anchor, stretch=(cid == "desc"))
        sb = AutoScrollbar(mid, command=self.gtree.yview)
        self.gtree.configure(yscrollcommand=sb.set)
        self.gtree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.gtree.tag_configure("repo", foreground=C_REPO)
        self.gtree.tag_configure("flatpak", foreground=C_FLATPAK)
        self.gtree.tag_configure("aur", foreground=C_AUR)
        self.gtree.tag_configure("aurstale", foreground=C_BAD)
        self.gtree.tag_configure("installed", foreground=MUTED)
        self.gtree_empty = tk.Label(self.gtree, text="", bg=PANEL, fg=MUTED, font=("Sans", 11))
        set_empty(self.gtree_empty, "Type a name above and press Enter to search.")
        self.gtree.column("#0", width=56, stretch=False)
        self.gtree.bind("<<TreeviewSelect>>", lambda _e: self.show_get_details())
        self.gtree.bind("<Double-1>", lambda _e: self.open_page())
        self.gtree.bind("<Return>", lambda _e: self.install_selected())

        self.gdetails = make_textbox(self.gbody, height=6, state="disabled")
        self.gdetails.tag_configure("bold", font=("Sans", 11, "bold"))
        self.gdetails.tag_configure("soft", foreground=SOFT)
        self.gdetails.tag_configure("warn", foreground=C_AUR)
        self.gdetails.pack(fill="x", padx=14, pady=(8, 0))

        bottom = ttk.Frame(self.gbody)
        bottom.pack(fill="x", padx=14, pady=10)
        self.g_status = tk.StringVar(value="Type a name and press Enter to search.")
        ttk.Label(bottom, textvariable=self.g_status, style="Muted.TLabel").pack(side="left")
        self.btn_install = ttk.Button(bottom, text="Install…", style="Accent.TButton",
                                      command=self.install_selected)
        self.btn_install.pack(side="right")
        self.btn_pkgbuild = ttk.Button(bottom, text="View PKGBUILD", command=self.view_selected_pkgbuild)
        self.btn_pkgbuild.pack(side="right", padx=(0, 8))
        self.btn_install.state(["disabled"])
        self.btn_pkgbuild.state(["disabled"])
        self.q.trace_add("write", lambda *_: self.q.get() or self.show_categories())
        self.gcats.pack(fill="both", expand=True)

    def _build_categories(self, p):
        ttk.Label(p, text="Browse by category").grid(row=0, column=0, sticky="w", padx=14, pady=8)
        for i, category in enumerate(c for c in CATEGORY_ORDER if c != "Other"):
            ttk.Button(p, style="Card.TButton", text=f"{category}  ›",
                       command=lambda c=category: self.open_category(c)
                       ).grid(row=1 + i // 2, column=i % 2, sticky="ew",
                              padx=(8, 14) if i % 2 else (14, 0), pady=(0, 8))
        p.grid_columnconfigure(0, weight=1, uniform="cat")
        p.grid_columnconfigure(1, weight=1, uniform="cat")
        self.recent = ttk.Frame(p)
        self.recent.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        for column in range(3):
            self.recent.grid_columnconfigure(column, weight=1, uniform="recent")

    def check_updates(self):
        if self.checking_updates:
            return
        self.checking_updates = True
        self._render_updates(None)

        def work():
            try:
                result = check_updates()
            except Exception as exc:  # noqa: BLE001
                log_error(traceback.format_exc())
                result = {"updates": [], "errors": [str(exc)], "checked": time.time()}

            def done():
                self.checking_updates = False
                self._render_updates(result)

            self.jobs.put(done)

        threading.Thread(target=work, daemon=True).start()

    def _render_updates(self, result):
        self.update_result = result
        for child in list(self.recent.winfo_children()):
            child.destroy()

        def line(text, row):
            ttk.Label(self.recent, text=text).grid(
                row=row, column=0, columnspan=3, sticky="w", padx=14, pady=4)

        if result is None:
            line("Updates for your apps", 0)
            line("Checking…", 1)
            return
        updates, errors = result["updates"], result["errors"]
        apps = {(r["source"], r["id"]): r for r in self.rows if r["is_app"]}
        mine = [u for u in updates if (u["source"], u["id"]) in apps]
        line("Updates for your apps" + (f" ({len(mine)})" if mine else ""), 0)
        row = 1
        flat = [u for u in mine if u["source"] == "flatpak"]
        repo = [u for u in mine if u["source"] == "pacman"]
        for heading, group, limit in (("Flathub / Flatpak apps", flat, len(flat)),
                                      ("Repo apps: updated together with the system", repo, 6)):
            if not group:
                continue
            line(heading, row)
            row += 1
            for u in group[:limit]:
                app = apps[(u["source"], u["id"])]
                ttk.Label(self.recent, image=self.app_icon(app), compound="left",
                          text=f"  {app['name']}   {u['old'] or app['version']} → {u['new']}").grid(
                    row=row, column=0, columnspan=2, sticky="w", padx=14, pady=4)
                if u["source"] == "flatpak":
                    ttk.Button(self.recent, text="Update",
                               command=lambda a=app: self.update_one(a)).grid(
                        row=row, column=2, sticky="e", padx=14, pady=4)
                row += 1
            if len(group) > limit:
                line(f"and {len(group) - limit} more apps", row)
                row += 1
        if len(updates) > len(mine):
            line(f"{len(updates) - len(mine)} system package or runtime updates", row)
            row += 1
        if errors:
            line("Couldn’t check for updates: " + errors[0][:90] + " (F5 retries)", row)
        elif not updates:
            line("✓ Up to date (AUR packages aren’t checked)", row)
        if updates:
            ttk.Button(self.recent, text=f"Update system ({len(updates)})",
                       command=self.update_all).grid(
                row=row + 1, column=0, sticky="w", padx=14, pady=8)
        self.convert_icons()

    def update_one(self, app):
        """Update a single Flatpak app. Repo packages are never updated one by one."""
        if app["source"] != "flatpak":
            return
        scope = "--user" if app["installation"] == "user" else "--system"
        cmd = ["flatpak", "update", scope, "--noninteractive", app["id"]]
        user, root = ([cmd], []) if scope == "--user" else ([], [cmd])
        self.execute(user, root, [], f"Updating {app['name']}…")

    def update_all(self):
        updates = (self.update_result or {}).get("updates", [])
        if not updates or not messagebox.askyesno(
                APP_NAME, f"Update everything ({len(updates)} items)?\n\n"
                          "Repo packages are updated with a full system upgrade."):
            return
        user, root = [], []
        if any(u["source"] == "pacman" for u in updates):
            root.append(["pacman", "-Syu", "--noconfirm"])
        if any(u["source"] == "flatpak" for u in updates):
            user.append(["flatpak", "update", "--user", "--noninteractive"])
            root.append(["flatpak", "update", "--system", "--noninteractive"])
        self.execute(user, root, [], "Updating…")

    def open_app(self, r):
        """Show one app on its own, selected and ready to install."""
        self.search_token += 1
        self.searching = self.raw_search = self.browse = None
        self._show_list(r["name"], filterable=False)
        self._fill_results([{**r, "installed": r["id"] in self.installed_ids() or r["installed"]}])
        self.gtree.selection_set(list(self.results))
        set_empty(self.gtree_empty, "")
        self.g_status.set(r["name"])
        self.show_get_details()

    def open_page(self):
        picked = self.selected_results()
        if len(picked) != 1:
            return
        r = picked[0]
        self.close_page()
        page = self.page = ttk.Frame(self.gbody.master)
        self.gbody.pack_forget()
        page.pack(fill="both", expand=True)
        bar = ttk.Frame(page)
        bar.pack(fill="x", padx=14, pady=8)
        ttk.Button(bar, text="‹ Back", command=self.close_page).pack(side="left")

        def install():
            self.close_page()
            if r["source"] != "aur":  # AUR: back to the list for the PKGBUILD review
                self.install_selected()

        label = "Review to install" if r["source"] == "aur" else "Install…"
        ttk.Button(bar, text="Installed ✓" if r.get("installed") else label, command=install,
                   state="disabled" if r.get("installed") else "normal").pack(side="right")
        view = make_textbox(page, height=20, state="normal")
        view.pack(fill="both", expand=True, padx=14, pady=(0, 8))
        view.tag_configure("title", font=("Sans", 18, "bold"))
        view.tag_configure("soft", foreground=SOFT)
        view.insert("end", r["name"] + "\n", "title")
        view.insert("end", f"{r.get('desc', '')}\n\nSource: {r['source']}    Version: {r.get('version') or 'unknown'}\n\n", "soft")
        view.insert("end", "Loading details…")
        view.configure(state="disabled")

        def work():
            info = {"text": "", "license": "", "shots": []}
            try:
                if r["source"] != "aur":
                    info = find_details(r["source"], r["id"])
                images = [d for d in map(fetch_image, info["shots"]) if d]
            except Exception:  # noqa: BLE001
                log_error(traceback.format_exc())
                images = []
            self.jobs.put(lambda: self._fill_page(page, view, r, info, images))

        threading.Thread(target=work, daemon=True).start()

    def _fill_page(self, page, view, r, info, images):
        if self.page is not page:  # closed, or another app was opened
            return
        view.configure(state="normal")
        view.delete("end-1l", "end")
        view.insert("end", "\n")
        self.shot_images = []
        for data in images:
            try:
                image = tk.PhotoImage(data=base64.b64encode(data))
                factor = max(1, -(-image.width() // 620))
                if factor > 1:
                    image = image.subsample(factor)
            except tk.TclError:
                continue
            self.shot_images.append(image)
            view.image_create("end", image=image, padx=6, pady=6)
        if not self.shot_images:
            view.insert("end", "Screenshots aren’t available", "soft")
        view.insert("end", "\n\nDescription\n\n" + (info["text"] or r.get("desc", "")))
        if info["license"]:
            view.insert("end", f"\n\nLicense: {info['license']}", "soft")
        view.configure(state="disabled")

    def close_page(self):
        if self.page:
            self.page.destroy()
            self.page = None
            self.gbody.pack(fill="both", expand=True)

    def show_categories(self):
        self.close_page()
        self.search_token += 1  # ignore searches still running
        self.searching = self.raw_search = self.browse = None
        self.gtree.delete(*self.gtree.get_children())
        self.results.clear()
        self.show_get_details()
        self.gbody.pack_forget()
        self.gcats.pack(fill="both", expand=True)

    def _show_list(self, category=None, filterable=True):
        self.close_page()
        self.gcats.pack_forget()
        self.gbody.pack(fill="both", expand=True)
        if category:
            self.browse_title.set(category)
            if filterable:
                self.filter_box.pack(side="right")
            else:
                self.filter_box.pack_forget()
            self.backbar.pack(fill="x", padx=14, pady=(0, 8), before=self.gmid)
        else:
            self.backbar.pack_forget()

    def open_category(self, category):
        self.search_token += 1
        token = self.search_token
        self.searching = self.raw_search = None
        self.browse, self.browse_rows = category, None
        self.gtree.delete(*self.gtree.get_children())
        self.results.clear()
        self._show_list(category)
        self.show_get_details()
        set_empty(self.gtree_empty, "Loading…")
        self.g_status.set("Checking what’s available…")
        self.filter.set("")

        def work():
            info = {}
            try:
                if shutil.which("pacman"):
                    info = parse_pacman_sl(run(["pacman", "-Sl"], timeout=SEARCH_TIMEOUT).stdout)
                self.get_catalog()
            except Exception:  # noqa: BLE001
                log_error(traceback.format_exc())

            def done():
                if token == self.search_token:
                    self.browse_rows = info
                    self.show_category()

            self.jobs.put(done)

        threading.Thread(target=work, daemon=True).start()

    def show_category(self):
        if not self.browse or self.browse_rows is None:
            return  # still loading
        src = {"Official repos": "repo", "Flathub": "flatpak"}.get(self.get_source.get(), "")
        apps, notes = self.catalog or ([], ["app catalog unavailable"])
        res = category_results(self.browse, apps, self.browse_rows, self.installed_ids(),
                               src, self.filter.get())
        self._fill_results(res)
        set_empty(self.gtree_empty, "" if res else "No apps match.")
        self.g_status.set(" · ".join([f"{len(res)} apps in {self.browse}", *notes]))
        self.show_get_details()

    # -- thread -> UI plumbing -----------------------------------------------
    def _poll(self):
        try:
            while True:
                job = self.jobs.get_nowait()
                try:
                    job()
                except Exception:  # noqa: BLE001 - one failed update must not stop the rest
                    log_error(traceback.format_exc())
        except queue.Empty:
            pass
        finally:
            self.after(100, self._poll)

    # -- installed: data -----------------------------------------------------
    def reload(self):
        self.status.set("Loading…")
        self.check_updates()

        def work():
            try:
                rows = load_all()
            except Exception as exc:  # noqa: BLE001
                msg = f"Failed to load: {exc}"
                self.jobs.put(lambda: self.status.set(msg))
                return
            self.jobs.put(lambda: self._loaded(rows))

        threading.Thread(target=work, daemon=True).start()

    def _loaded(self, rows):
        self.rows = rows
        self.refresh_table()
        if self.update_result:
            self._render_updates(self.update_result)
        self.request_catalog()
        self.update_sidebar_disk()
        self._update_banner()
        if self.raw_search or self.browse:
            self.show_results()  # refresh "Installed ✓" marks

    # -- icons ---------------------------------------------------------------
    def get_catalog(self):
        """Read the catalogs once; safe to call from a background thread."""
        with self.catalog_lock:
            if self.catalog is None:
                catalog = load_catalog()
                self.icon_paths = {(a["source"], a["id"]): a["icon"]
                                   for a in catalog[0] if a.get("icon")}
                self.catalog = catalog
            return self.catalog

    def request_catalog(self):
        """Fetch the icons in the background, then redraw the lists with them."""
        if self.catalog_requested:
            return
        self.catalog_requested = True

        def work():
            try:
                self.get_catalog()
            except Exception:  # noqa: BLE001
                log_error(traceback.format_exc())
                return

            def done():
                self._render_updates(self.update_result)
                self.refresh_table()
                if self.raw_search or self.browse:
                    self.show_results()

            self.jobs.put(done)

        threading.Thread(target=work, daemon=True).start()

    def app_icon(self, r):
        source = "repo" if r["source"] == "pacman" else r["source"]
        path = self.icon_paths.get((source, r["id"]), "")
        if path.endswith(".jxl"):
            try:
                target = png_cache_path(path)
            except OSError:
                path = ""
            else:
                if target.exists():
                    path = str(target)
                else:  # convert in the background; show the fallback until then
                    if path not in self.icons_tried:
                        self.icons_wanted.add(path)
                    path = ""
        if not path and r.get("desktop_file"):
            path = desktop_icon(r["desktop_file"])
        if path not in self.icon_images:
            self.icon_images[path] = load_icon(path)
        return self.icon_images[path]

    def convert_icons(self):
        """Convert the queued catalog icons without freezing the window, then redraw them."""
        if not self.icons_wanted:
            return
        wanted = list(self.icons_wanted)
        self.icons_tried.update(wanted)
        self.icons_wanted.clear()

        def work():
            for path in wanted:
                to_png(path)
            self.jobs.put(self.redraw_icons)

        threading.Thread(target=work, daemon=True).start()

    def redraw_icons(self):
        for tree, rows in ((self.tree, self.by_iid), (self.gtree, self.results)):
            for iid, r in list(rows.items()):
                tree.item(iid, image=self.app_icon(r))
        self._render_updates(self.update_result)

    def installed_ids(self) -> set[str]:
        return {r["id"] for r in self.rows}

    def visible_rows(self, ignore_category: bool = False) -> list[dict]:
        q = self.search.get().strip().lower()
        apps_only = self.view.get() == "Apps"
        src = self.source.get()
        out = []
        for r in self.rows:
            if apps_only and not r["is_app"]:
                continue
            if src.startswith("Native") and r["source"] != "pacman":
                continue
            if src == "Flatpak" and r["source"] != "flatpak":
                continue
            if src == "AppImage" and r["source"] != "appimage":
                continue
            if (not ignore_category and apps_only and self.cat.get() != "All"
                    and r.get("category", "") != self.cat.get()):
                continue
            if q and q not in f'{r["name"]} {r["id"]} {r["desc"]}'.lower():
                continue
            out.append(r)
        out.sort(key=SORT_KEYS[self.sort_col], reverse=self.sort_rev)
        return out

    def refresh_table(self):
        keep = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        self.by_iid.clear()
        if self.view.get() == "Apps":
            base = self.visible_rows(ignore_category=True)
            counts = Counter(r.get("category") or "Other" for r in base)
            if self.cat.get() != "All" and not counts.get(self.cat.get()):
                self.cat.set("All")
            self._render_chips(len(base), counts)
        else:
            self._hide_chips()
        rows = self.visible_rows()
        for r in rows:
            iid = f'{r["source"]}|{r["installation"]}|{r["id"]}'
            self.by_iid[iid] = r
            self.tree.insert("", "end", iid=iid, image=self.app_icon(r), values=(
                r["name"], r["id"], r.get("category", ""), r["version"],
                human(r["size"]) if r["size"] else "", r["date"] or "—",
                {"flatpak": "Flatpak", "appimage": "AppImage"}.get(r["source"], "pacman")))
        self.convert_icons()
        still = [i for i in keep if i in self.by_iid]
        if still:
            self.tree.selection_set(still)
        total = sum(r["size"] for r in rows)
        self.status.set(f"{len(rows)} items · {human(total)}")
        q = self.search.get().strip()
        set_empty(self.tree_empty, "" if rows else (f"No apps match “{q}”." if q
                                                   else "Nothing to show here."))
        self.show_details()

    def _render_chips(self, total, counts):
        names = ["All"] + [c for c in CATEGORY_ORDER if counts.get(c)]
        key = (tuple((n, total if n == "All" else counts[n]) for n in names), self.cat.get())
        if not self._chips_shown:
            self.chip_frame.pack(fill="x", padx=14, pady=(0, 8), before=self._inst_mid)
            self._chips_shown = True
        if key == self._chips_key:
            return
        self._chips_key = key
        for w in self.chip_frame.winfo_children():
            w.destroy()
        for n in names:
            count = total if n == "All" else counts[n]
            b = ttk.Button(self.chip_frame, text=f"{n}  {count}",
                           style="ChipOn.TButton" if n == self.cat.get() else "Chip.TButton",
                           command=lambda n=n: self._pick_category(n))
            b.pack(side="left", padx=(0, 6))
            b.configure(cursor="hand2")

    def _hide_chips(self):
        if self._chips_shown:
            self.chip_frame.pack_forget()
            self._chips_shown = False
            self._chips_key = None

    def _pick_category(self, name):
        self.cat.set(name)
        self.after_idle(self.refresh_table)  # not inside the button's own click handler

    def launch_selected(self):
        sel = [self.by_iid[i] for i in self.tree.selection() if i in self.by_iid]
        if len(sel) != 1:
            return
        cmd = launch_command(sel[0])
        if not cmd:
            messagebox.showinfo(APP_NAME, "ark can't start this one. Use your launcher.")
            return
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError as exc:
            show_problem(self, "This app couldn’t be started.", "Try reinstalling it, or copy the details and search for them.", str(exc))
            return
        self.status.set(f"Starting {sel[0]['name']}…")

    def sort_by(self, col):
        self.sort_rev = (not self.sort_rev) if col == self.sort_col else (col == "size")
        self.sort_col = col
        self.refresh_table()

    def show_details(self):
        sel = [self.by_iid[i] for i in self.tree.selection() if i in self.by_iid]
        t = self.details
        t.configure(state="normal")
        t.delete("1.0", "end")
        if not sel:
            t.insert("end", "Select an app to see details. Ctrl+click or Shift+click to pick several.")
        elif len(sel) > 1:
            t.insert("end", f"{len(sel)} selected · {human(sum(r['size'] for r in sel))}")
        else:
            r = sel[0]
            t.insert("end", f"{r['name']}   ({r['id']} {r['version']})\n")
            if r["desc"]:
                t.insert("end", f"{r['desc']}\n")
            extra = f"Category: {r['category']}   ·   " if r.get("category") else ""
            t.insert("end", f"\n{extra}Size: {human(r['size']) if r['size'] else 'unknown'}")
            if r["source"] == "pacman":
                t.insert("end", f"   ·   Installed: {r['date']}   ·   {r['reason']}")
                if r["required_by"] not in ("None", ""):
                    t.insert("end", f"\nRequired by: {r['required_by']}  "
                                    "(so it can’t be removed)")
                if is_protected(r["id"]):
                    t.insert("end", "\nProtected: this app can't be removed from here.")
            elif r["source"] == "appimage":
                t.insert("end", f"   ·   AppImage: {r['id']}")
            else:
                t.insert("end", f"   ·   Flatpak ({r['installation']})")
        t.configure(state="disabled")
        self.btn_remove.state(["!disabled"] if sel else ["disabled"])
        can_launch = len(sel) == 1 and sel[0].get("is_app") and launch_command(sel[0]) is not None
        self.btn_launch.state(["!disabled"] if can_launch else ["disabled"])

    # -- installed: uninstall ------------------------------------------------
    def uninstall(self):
        sel = [self.by_iid[i] for i in self.tree.selection() if i in self.by_iid]
        if not sel:
            return
        pac = [r["id"] for r in sel if r["source"] == "pacman"]
        fps = [r for r in sel if r["source"] == "flatpak"]
        ais = [r for r in sel if r["source"] == "appimage"]
        self.confirm_and_remove(pac, fps, ais)

    def confirm_and_remove(self, pac, fps, ais=(), cascade=True):
        targets, note = list(pac), ""
        if pac:
            r = run(["pacman", "-Rsp" if cascade else "-Rp", "--print-format", "%n", "--", *pac])
            if r.returncode == 0:
                targets = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
            elif "root" not in r.stderr.lower():
                show_problem(self, blocked_message(pac, self.rows, ""), "", r.stderr.strip() or r.stdout.strip())
                return
            else:
                note = "\n(Couldn't preview dependencies without root.)"
        bad = [t for t in targets if is_protected(t)]
        if bad:
            show_problem(self, "Your computer needs these to work, so they can’t be removed here.", "Nothing was changed.", "\n".join(bad))
            return

        lines = []
        if targets:
            extra = [t for t in targets if t not in pac]
            lines.append("Packages (pacman):")
            lines += [f"  • {t}" for t in pac]
            if extra:
                lines.append(f"  + {len(extra)} unneeded dependencies:")
                lines += [f"      {t}" for t in extra]
            if note:
                lines.append(note)
            lines += optional_users(targets)
        if fps:
            if lines:
                lines.append("")
            lines.append("Flatpak apps:")
            lines += [f"  • {r['name']} ({r['id']})" for r in fps]
        if ais:
            if lines:
                lines.append("")
            lines.append("AppImages (the file and its launcher entry are deleted):")
            lines += [f"  • {r['name']} ({r['id']})" for r in ais]
        needs_root = bool(pac) or any(flatpak_scope(r["installation"])[1] for r in fps)

        dlg = ConfirmDialog(self, "\n".join(lines), bool(fps), needs_root)
        self.wait_window(dlg)
        if dlg.result is None:
            return
        self.run_uninstall(pac, fps, dlg.result, ais, targets if pac else (), cascade)

    def run_uninstall(self, pac, fps, opts, ais=(), targets=(), cascade=True):
        root_cmds, user_cmds, scopes = [], [], {}
        if pac:
            # orphan cleanup removes exactly what was scanned: no cascade into other dependencies
            root_cmds.append(["pacman", "-Rns" if cascade else "-Rn", "--noconfirm", "--", *pac])
        for r in fps:
            scope, root = flatpak_scope(r["installation"])
            scopes[scope] = root
            cmd = ["flatpak", "uninstall", scope, "-y", "--noninteractive"]
            if opts["delete_data"]:
                cmd.append("--delete-data")
            (root_cmds if root else user_cmds).append(cmd + [r["id"]])
        if opts["unused"]:
            for scope, root in scopes.items():
                cmd = ["flatpak", "uninstall", scope, "--unused", "-y", "--noninteractive"]
                (root_cmds if root else user_cmds).append(cmd)
        for r in ais:
            user_cmds.append(["rm", "-f", "--", r["id"], r["desktop"]])
        names = list(targets or pac) + [r["id"] for r in fps] + [r["name"] for r in ais]
        plan = [{"name": n, "key": n, "size": 0} for n in names]
        self.execute(user_cmds, root_cmds, [], "Uninstalling…", plan=plan)

    # -- get apps: search ----------------------------------------------------
    def _aur_toggled(self):
        self.cfg["include_aur"] = self.include_aur.get()
        save_config(self.cfg)
        if self.q.get().strip():
            self.do_search()

    def do_search(self):
        query = self.q.get().strip()
        terms = search_terms(query)
        if not terms:
            self.g_status.set("Type a name and press Enter to search.")
            return
        use_aur = self.include_aur.get()
        if self.searching == (query, use_aur):
            return  # this exact search is already running
        self.searching = (query, use_aur)
        self.browse = None
        self._show_list()
        self.search_token += 1
        tok = self.search_token
        sources = [("repos", search_repos), ("Flathub", search_flathub)]
        if use_aur:
            sources.append(("AUR", search_aur))
        found = {label: [] for label, _fn in sources}
        errors: list[str] = []
        pending = [label for label, _fn in sources]
        self.raw_search = None
        self.gtree.delete(*self.gtree.get_children())
        self.results.clear()
        set_empty(self.gtree_empty, "")
        self.g_status.set(f"Searching for “{query}”…")

        def done(label, rows, error):
            if tok != self.search_token:
                return  # a newer search is running
            pending.remove(label)
            found[label] = rows
            if error:
                errors.append(error)
            if not pending:
                self.searching = None
            self.raw_search = (query, found["repos"], found["Flathub"], found.get("AUR", []),
                               errors, use_aur, pending)
            self.show_results()

        def work(label, fn):
            rows, error = [], ""
            try:
                rows = fn(terms)
            except subprocess.TimeoutExpired:
                error = f"{label} timed out"
            except Exception as exc:  # noqa: BLE001
                error = f"{label} unavailable ({exc})"
            self.jobs.put(lambda: done(label, rows, error))

        for label, fn in sources:
            threading.Thread(target=work, args=(label, fn), daemon=True).start()

    def show_results(self):
        if self.browse:
            self.show_category()
            return
        if not self.raw_search:
            return
        query, repo, fps, aur, errors, aur_used, pending = self.raw_search
        res = build_results(query, repo, fps, aur, self.installed_ids())
        src = self.get_source.get()
        if src == "Official repos":
            res = [r for r in res if r["source"] == "repo"]
        elif src == "Flathub":
            res = [r for r in res if r["source"] == "flatpak"]
        res = res[:80]
        self._fill_results(res)
        set_empty(self.gtree_empty, "" if res or pending else f"No results for “{query}”. Try another name"
                  + ("." if aur_used else ", or tick Include AUR."))
        msg = f"{len(res)} results for “{query}”" + (" · AUR included" if aur_used else "")
        if pending:
            msg += f" · still searching {', '.join(pending)}…"
        if errors:
            msg += " · " + "; ".join(errors)
        self.g_status.set(msg)
        self.show_get_details()

    def _fill_results(self, res):
        keep = {(r["source"], r["id"]) for r in self.selected_results()}
        self.gtree.delete(*self.gtree.get_children())
        self.results.clear()
        for i, r in enumerate(res):
            iid = f"{i}|{r['source']}|{r['id']}"
            self.results[iid] = r
            tags = ("installed",) if r["installed"] else (r["tag"],)
            desc = (r["desc"][:90] + "…") if len(r["desc"]) > 90 else r["desc"]
            self.gtree.insert("", "end", iid=iid, tags=tags, image=self.app_icon(r), values=(
                r["name"], desc, r["label"], r["version"], r["trust"],
                "Installed ✓" if r["installed"] else "Install"))
        self.convert_icons()
        again = [i for i, r in self.results.items() if (r["source"], r["id"]) in keep]
        if again:
            self.gtree.selection_set(again)

    def selected_results(self) -> list[dict]:
        return [self.results[i] for i in self.gtree.selection() if i in self.results]

    def show_get_details(self):
        sel = self.selected_results()
        t = self.gdetails
        t.configure(state="normal")
        t.delete("1.0", "end")
        if not sel:
            t.insert("end", "Select a result to see where it comes from and how trustworthy it is.",
                     "soft")
        elif len(sel) > 1:
            t.insert("end", f"{len(sel)} selected", "bold")
        else:
            r = sel[0]
            t.insert("end", r["name"], "bold")
            t.insert("end", f"   ({r['label']}, {r['version']})\n", "soft")
            if r["desc"]:
                t.insert("end", r["desc"] + "\n", "soft")
            if r["source"] == "aur":
                t.insert("end", "\nAUR packages are made by the community and not reviewed by "
                                "Arch. This one is built on your PC from a script (PKGBUILD).\n",
                         "warn")
            elif r["source"] == "repo" and r["tag"] == "aur":
                t.insert("end", "\nThis comes from a third-party repository, not from Arch or "
                                "your distro.\n", "warn")
            if r["source"] == "aur" or r["stale"]:
                alts = [a for a in self.results.values()
                        if a["source"] != "aur" and a["tag"] != "aur"
                        and (a["name"].lower() == r["name"].lower()
                             or a["name"].lower().startswith(r["name"].lower()))][:3]
                if alts:
                    t.insert("end", "Safer alternatives: "
                             + ", ".join(f"{a['name']} ({a['label']})" for a in alts) + "\n",
                             "soft")
            if r["installed"]:
                t.insert("end", "Already installed.\n", "soft")
        t.configure(state="disabled")
        can = [r for r in sel if not r["installed"]]
        self.btn_install.state(["!disabled"] if can else ["disabled"])
        one_aur = len(sel) == 1 and sel[0]["source"] == "aur"
        self.btn_pkgbuild.state(["!disabled"] if one_aur else ["disabled"])

    # -- get apps: PKGBUILD viewer ------------------------------------------
    def view_selected_pkgbuild(self):
        self.view_pkgbuilds([r for r in self.selected_results() if r["source"] == "aur"])

    def view_pkgbuilds(self, rows):
        for r in rows:
            win = TextWindow(
                self, f"PKGBUILD · {r['id']}",
                "Read this before installing. Look at source=(...) (where files come from) "
                "and at any commands in build()/package(). If something looks odd, "
                "don't install it. (A separate .install file may also exist.)")

            def work(win=win, base=r.get("pkgbase", r["id"])):
                try:
                    text = fetch_pkgbuild(base)
                except Exception as exc:  # noqa: BLE001
                    text = f"Couldn't download the PKGBUILD: {exc}"
                self.jobs.put(lambda: win.set_text(text))

            threading.Thread(target=work, daemon=True).start()

    # -- get apps: install ---------------------------------------------------
    def install_selected(self):
        todo = [r for r in self.selected_results() if not r["installed"]]
        if not todo:
            if self.selected_results():
                messagebox.showinfo(APP_NAME, "That is already installed.")
            return
        repo = [r for r in todo if r["source"] == "repo"]
        fps = [r for r in todo if r["source"] == "flatpak"]
        aur = [r for r in todo if r["source"] == "aur"]

        helper = None
        if aur:
            helper = aur_helper()
            if not helper:
                show_problem(self, "An extra tool is needed to install community (AUR) apps.", "On CachyOS, run the command below in a terminal, then try again.", "sudo pacman -S paru")
                return

        lines, needs_root, plan = [], False, []
        if repo:
            names = [r["id"] for r in repo]
            ok, entries, err = preview_repo_install(names)
            if not ok and "root" not in err.lower():
                show_problem(self, "This can’t be installed right now.", "Update your system, then try again.", err)
                return
            needs_root = True
            lines.append("Packages from repositories (pacman):")
            lines += [f"  • {r['id']}   [{r['label']}]" for r in repo]
            if ok:
                plan = [{"name": n, "key": f"{n}-{v}", "size": sz} for n, v, sz in entries]
                extra = [e for e in entries if e[0] not in names]
                if extra:
                    lines.append(f"  + {len(extra)} required dependencies:")
                    lines += [f"      {n} {v}" for n, v, _s in extra]
                total = sum(e[2] for e in entries)
                if total:
                    lines.append(f"  Download: {human(total)}")
            else:
                lines.append("  (Couldn't preview dependencies without root.)")
        for r in fps:
            _scope, root = flatpak_remote_scope(r["remote"])
            needs_root = needs_root or root
        if fps:
            if lines:
                lines.append("")
            lines.append("Flatpak apps (sandboxed):")
            lines += [f"  • {r['name']} ({r['id']}) from {r['remote']}" for r in fps]
            lines.append("  Any missing Flatpak runtimes are downloaded too.")
        if aur:
            if lines:
                lines.append("")
            lines.append(f"From the AUR (community scripts, built with {helper}):")
            lines += [f"  • {r['id']}   {r['trust']}" for r in aur]
            lines.append("  The build runs inside ark and may show the password popup.")

        dlg = InstallDialog(self, "\n".join(lines), needs_root, aur,
                            self.view_pkgbuilds)
        self.wait_window(dlg)
        if dlg.result is None:
            return

        root_cmds, user_cmds, aur_cmds = [], [], []
        if repo:
            root_cmds.append(["pacman", "-S", "--needed", "--noconfirm", "--", *names])
        for r in fps:
            scope, root = flatpak_remote_scope(r["remote"])
            cmd = ["flatpak", "install", scope, "-y", "--noninteractive", r["remote"], r["id"]]
            (root_cmds if root else user_cmds).append(cmd)
        if aur:
            aur_cmds.append([helper, "-S", "--needed", "--sudo", "pkexec",
                             "--sudoflags=--disable-internal-agent", *AUR_SKIP_REVIEW.get(helper, []), "--",
                             *[r["id"] for r in aur]])
        self.execute(user_cmds, root_cmds, aur_cmds, "Installing…", plan=plan)

    # -- from file -----------------------------------------------------------
    def _build_file(self, p):
        page_header(p, "Install a file", "Install something you downloaded")
        top = ttk.Frame(p)
        top.pack(fill="x", padx=14, pady=(10, 8))
        ttk.Button(top, text="Choose a file…", style="Accent.TButton",
                   command=self.choose_file).pack(side="left")
        self.file_dir_var = tk.StringVar(value="")
        ttk.Label(top, textvariable=self.file_dir_var, style="Muted.TLabel").pack(
            side="left", padx=12)
        ttk.Button(top, text="Refresh", command=self.refresh_downloads).pack(side="right")

        mid = ttk.Frame(p)
        mid.pack(fill="both", expand=True, padx=14)
        self.ftree = ttk.Treeview(mid, columns=("name", "type", "size", "date"), show="headings",
                                  selectmode="browse")
        for cid, title, width, anchor in (("name", "File", 440, "w"), ("type", "Type", 150, "w"),
                                          ("size", "Size", 90, "e"), ("date", "Downloaded", 110, "w")):
            self.ftree.heading(cid, text=title, anchor=anchor)
            self.ftree.column(cid, width=width, anchor=anchor, stretch=(cid == "name"))
        sb = AutoScrollbar(mid, command=self.ftree.yview)
        self.ftree.configure(yscrollcommand=sb.set)
        self.ftree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.ftree.bind("<<TreeviewSelect>>", lambda _e: self.show_file_details())
        self.ftree.bind("<Return>", lambda _e: self.install_file())
        self.ftree_empty = tk.Label(self.ftree, text="", bg=PANEL, fg=MUTED, font=("Sans", 11),
                                    justify="center")

        self.fdetails = make_textbox(p, height=9, state="disabled")
        self.fdetails.tag_configure("bold", font=("Sans", 11, "bold"))
        self.fdetails.tag_configure("soft", foreground=SOFT)
        self.fdetails.tag_configure("warn", foreground=C_AUR)
        self.fdetails.pack(fill="x", padx=14, pady=(8, 0))

        bottom = ttk.Frame(p)
        bottom.pack(fill="x", padx=14, pady=10)
        self.f_status = tk.StringVar(value="")
        ttk.Label(bottom, textvariable=self.f_status, style="Muted.TLabel").pack(side="left")
        self.btn_file_install = ttk.Button(bottom, text="Install…", style="Accent.TButton",
                                           command=self.install_file)
        self.btn_file_install.pack(side="right")
        self.btn_file_alt = ttk.Button(bottom, text="Find a safer version",
                                       command=self.find_alternative)
        self.btn_file_alt.pack(side="right", padx=(0, 8))
        self.btn_file_install.state(["disabled"])
        self.btn_file_alt.state(["disabled"])

    def refresh_downloads(self):
        d = downloads_dir()
        self.file_dir_var.set(f"Looking in {d}")
        self.f_status.set("Scanning…")

        def work():
            rows = scan_downloads(d)
            self.jobs.put(lambda: self._downloads_in(rows))

        threading.Thread(target=work, daemon=True).start()

    def _downloads_in(self, rows):
        have = {r["path"] for r in rows}
        extra = [r for r in self.file_extra if os.path.exists(r["path"]) and r["path"] not in have]
        keep = self.ftree.selection()
        self.ftree.delete(*self.ftree.get_children())
        self.file_rows.clear()
        for r in extra + rows:
            self.file_rows[r["path"]] = r
            self.ftree.insert("", "end", iid=r["path"], values=(
                r["name"], FILE_LABELS[r["kind"]], human(r["size"]),
                time.strftime("%Y-%m-%d", time.localtime(r["mtime"]))))
        still = [i for i in keep if i in self.file_rows]
        if still:
            self.ftree.selection_set(still)
        set_empty(self.ftree_empty, "" if self.file_rows else "Nothing installable found in your Downloads folder.\nUse “Choose a file…” to pick one.")
        n = len(self.file_rows)
        self.f_status.set(f"{n} file{'s' if n != 1 else ''} found" if n
                          else "Nothing installable found. Use “Choose a file…”.")
        self.show_file_details()

    def choose_file(self):
        path = filedialog.askopenfilename(
            title="Choose a file to install", initialdir=str(downloads_dir()),
            filetypes=[("Installable files",
                        "*.AppImage *.appimage *.pkg.tar.zst *.pkg.tar.xz *.flatpakref *.flatpak "
                        "*.deb *.rpm"), ("All files", "*")])
        if path:
            self.open_file(path)

    def open_file(self, path):
        if not os.path.isfile(path):
            show_problem(self, "That file can’t be found.", "Check that it wasn’t moved or deleted.", path)
            return
        row = file_row(path)
        self.file_extra = [r for r in self.file_extra if r["path"] != path] + [row]
        self.set_mode("file")
        self._downloads_in(scan_downloads(downloads_dir()))
        if path in self.file_rows:
            self.ftree.selection_set([path])

    def selected_file(self):
        sel = [self.file_rows[i] for i in self.ftree.selection() if i in self.file_rows]
        return sel[0] if sel else None

    def show_file_details(self):
        r = self.selected_file()
        if r and r["path"] not in self.file_info:
            path, kind = r["path"], r["kind"]

            def work():
                try:
                    info = inspect_file(path, kind)
                except Exception as exc:  # noqa: BLE001
                    info = [(f"Couldn't inspect this file: {exc}", "warn")]
                self.jobs.put(lambda: self._file_inspected(path, info))

            self.file_info[path] = None
            threading.Thread(target=work, daemon=True).start()
        self._render_file_details()

    def _file_inspected(self, path, info):
        self.file_info[path] = info
        r = self.selected_file()
        if r and r["path"] == path:
            self._render_file_details()

    def _render_file_details(self):
        r = self.selected_file()
        t = self.fdetails
        t.configure(state="normal")
        t.delete("1.0", "end")
        if not r:
            t.insert("end", "Pick a downloaded file to see what it is and whether it's safe to "
                            "install.", "soft")
        else:
            t.insert("end", r["name"] + "\n", "bold")
            t.insert("end", f"{FILE_LABELS[r['kind']]} · {human(r['size'])} · "
                            f"{os.path.dirname(r['path'])}\n\n", "soft")
            info = self.file_info.get(r["path"])
            if info is None:
                t.insert("end", "Checking…", "soft")
            for text, style in info or []:
                t.insert("end", text + "\n", style or ())
        t.configure(state="disabled")
        kind = r["kind"] if r else None
        self.btn_file_install.state(["!disabled"] if kind in INSTALLABLE_KINDS else ["disabled"])
        self.btn_file_alt.state(["!disabled"] if kind in ("deb", "rpm") else ["disabled"])

    def find_alternative(self):
        r = self.selected_file()
        if not r:
            return
        self.q.set(guess_app_name(r["name"]).replace("-", " "))
        self.set_mode("get")
        self.do_search()

    def install_file(self):
        r = self.selected_file()
        if not r or r["kind"] not in INSTALLABLE_KINDS:
            return
        kind, path = r["kind"], r["path"]
        info = [t for t, st in (self.file_info.get(path) or []) if st != "warn" and
                not t.startswith(("SHA-256", "Downloaded"))]
        if kind == "appimage":
            lines = [f"AppImage: {r['name']}",
                     f"It will be moved to {APPIMAGE_DIR} and get a launcher entry.",
                     "It will show up in the My apps page so you can uninstall it later."]
            warn = "AppImages aren’t sandboxed. They run with the same access as you."
            needs_root = False
        elif kind == "pacman":
            lines = [f"Package file: {r['name']}"] + info[:3]
            warn = ("Package files can run an install script as root and change your system. "
                    "Only install ones you trust.")
            needs_root = True
        else:
            lines = [f"Flatpak file: {r['name']}"] + info[:2]
            warn = "This installs software from the source named in the file."
            needs_root = False
        dlg = InstallDialog(self, "\n".join(lines), needs_root, [], None,
                            warn=warn, ack_text="I trust where this file came from")
        self.wait_window(dlg)
        if dlg.result is None:
            return
        if kind == "appimage":
            self.f_status.set("Installing…")

            def work():
                try:
                    dest, _desktop = install_appimage(path)
                except Exception as exc:  # noqa: BLE001
                    msg = str(exc)
                    self.jobs.put(lambda: self._appimage_failed(msg))
                    return
                self.jobs.put(lambda: self._appimage_done(r["name"], dest))

            threading.Thread(target=work, daemon=True).start()
        elif kind == "pacman":
            cmd = ["pacman", "-U", "--noconfirm", "--", path]
            self.execute([], [cmd], [], "Installing…")
        else:
            flag = "--from" if kind == "flatpakref" else "--bundle"
            self.execute([["flatpak", "install", "--user", "-y", "--noninteractive", flag, path]],
                         [], [], "Installing…")

    def _appimage_failed(self, msg):
        self.f_status.set("")
        show_problem(self, "The app couldn’t be installed.", "Copy the details if you want to search for them.", msg)

    def _appimage_done(self, name, dest):
        messagebox.showinfo(
            APP_NAME, f"{name} is installed.\n\nFind it in your launcher (it can take a moment "
                      f"to appear), or in the My apps page.\nFile: {dest}")
        self.reload()
        self.refresh_downloads()

    # -- storage -------------------------------------------------------------
    def _build_storage(self, p):
        page_header(p, "Free up space", "Drives and disk space")
        self.sscroll = ScrollFrame(p)
        self.sscroll.pack(fill="both", expand=True, padx=14, pady=(10, 0))
        body = self.sscroll.inner
        card = tk.Frame(body, bg=PANEL)
        card.pack(fill="x", pady=(0, 14))
        tk.Label(card, text="RECLAIMABLE SPACE", bg=PANEL, fg=MUTED, font=("Sans", 9, "bold"),
                 anchor="w").pack(fill="x", padx=14, pady=(12, 0))
        self.reclaim_total = tk.StringVar(value="Scanning…")
        tk.Label(card, textvariable=self.reclaim_total, bg=PANEL, fg=FG,
                 font=("Sans", 20, "bold"), anchor="w").pack(fill="x", padx=14, pady=(0, 6))
        self.reclaim_rows = tk.Frame(card, bg=PANEL)
        self.reclaim_rows.pack(fill="x", padx=14)
        self.btn_clean_safe = ttk.Button(card, text="Clean safe items", style="Accent.TButton",
                                         command=self.clean_safe)
        self.btn_clean_safe.pack(fill="x", padx=14, pady=12)
        self.btn_clean_safe.state(["disabled"])
        tk.Label(body, text="DRIVES", bg=BG, fg=MUTED, font=("Sans", 9, "bold"),
                 anchor="w").pack(fill="x", pady=(0, 6))
        self.drives_frame = tk.Frame(body, bg=BG)
        self.drives_frame.pack(fill="x")
        bottom = ttk.Frame(p)
        bottom.pack(fill="x", padx=14, pady=10)
        self.s_status = tk.StringVar(value="")
        ttk.Label(bottom, textvariable=self.s_status, style="Muted.TLabel").pack(side="left")
        ttk.Button(bottom, text="Open in Partition Manager",
                   command=self.open_partition_manager).pack(side="right")
        ttk.Button(bottom, text="Refresh", command=self.refresh_storage).pack(
            side="right", padx=(0, 8))

    def update_sidebar_disk(self):
        try:
            u = shutil.disk_usage("/")
        except OSError:
            return
        self.side_disk_var.set(f"Disk: {human(u.used)} / {human(u.total)}")
        self.side_bar.set(u.used / u.total if u.total else 0)

    def refresh_storage(self):
        self.s_status.set("Scanning…")
        self.reclaim_total.set("Scanning…")
        self.update_sidebar_disk()

        def drives_work():
            try:
                drives = load_drives()
            except Exception as exc:  # noqa: BLE001
                msg = f"Couldn't read drives: {exc}"
                self.jobs.put(lambda: self.s_status.set(msg))
                return
            self.jobs.put(lambda: self._drives_in(drives))

        def reclaim_work():
            try:
                items = scan_reclaimable()
            except Exception as exc:  # noqa: BLE001
                msg = f"Couldn't scan for reclaimable space: {exc}"
                self.jobs.put(lambda: self.s_status.set(msg))
                return
            self.jobs.put(lambda: self._reclaim_in(items))

        threading.Thread(target=drives_work, daemon=True).start()
        threading.Thread(target=reclaim_work, daemon=True).start()

    def _drives_in(self, drives):
        self.drives = drives
        self.s_status.set("")
        self.render_drives()

    def _reclaim_in(self, items):
        self.reclaim = items
        self.render_reclaim()

    def _safe_items(self):
        return [i for i in self.reclaim if i["safe"] and i.get("available", True)
                and (i["size"] is None or i["size"] > 0)]

    def render_reclaim(self):
        for w in self.reclaim_rows.winfo_children():
            w.destroy()
        total = 0
        for it in self.reclaim:
            row = tk.Frame(self.reclaim_rows, bg=PANEL)
            row.pack(fill="x", pady=2)
            L(row, it["label"]).pack(side="left")
            if it.get("available", True):
                b = ttk.Button(row, text=it["action"],
                               command=lambda i=it: self.reclaim_action(i))
                b.pack(side="right")
                if it["size"] == 0:
                    b.state(["disabled"])
            size = it["size"]
            L(row, it.get("note") or ("—" if size is None else human(size)),
              fg=SOFT).pack(side="right", padx=12)
            total += size or 0
        self.reclaim_total.set(human(total))
        safe = self._safe_items()
        ssz = sum(i["size"] or 0 for i in safe)
        self.btn_clean_safe.configure(
            text=f"Clean safe items ({human(ssz)})" if ssz
            else "Clean safe items" if safe else "Nothing to clean right now")
        self.btn_clean_safe.state(["!disabled"] if safe else ["disabled"])
        apply_cursors(self.reclaim_rows)

    def _clean_cmds(self, iid):
        user, root = [], []
        if iid == "pkgcache":
            root.append(["paccache", "-rk2"])
        elif iid == "journal":
            root.append(["journalctl", f"--vacuum-size={JOURNAL_KEEP // 1024 ** 2}M"])
        elif iid == "trash":
            for sub in ("files", "info"):
                d = TRASH_DIR / sub
                if d.exists():
                    user.append(["find", str(d), "-mindepth", "1", "-delete"])
        elif iid == "flatpak":
            base = ["flatpak", "uninstall", "--unused", "-y", "--noninteractive"]
            user.append([base[0], base[1], "--user", *base[2:]])
            root.append([base[0], base[1], "--system", *base[2:]])
        return user, root

    def _run_cleanup(self, items):
        user, root = [], []
        for it in items:
            u, r = self._clean_cmds(it["id"])
            user += u
            root += r
        self.execute(user, root, [], "Cleaning…")

    def reclaim_action(self, it):
        iid = it["id"]
        if iid == "orphans":
            self.confirm_and_remove(it["names"], [], cascade=False)
        elif iid == "appcache":
            self.review_cache()
        elif iid in CLEAN_DESCRIPTIONS:
            if messagebox.askyesno(APP_NAME, CLEAN_DESCRIPTIONS[iid] + ".\n\nContinue?"):
                self._run_cleanup([it])

    def clean_safe(self):
        items = self._safe_items()
        if not items:
            return
        text = "This will:\n\n" + "\n".join(f"  • {CLEAN_DESCRIPTIONS[i['id']]}" for i in items)
        if messagebox.askyesno(APP_NAME, text + "\n\nContinue?"):
            self._run_cleanup(items)

    def review_cache(self):
        self.s_status.set("Measuring cache folders…")

        def work():
            entries = []
            try:
                for e in os.scandir(CACHE_DIR):
                    if e.is_dir(follow_symlinks=False):
                        entries.append((e.name, dir_size(e.path)))
            except OSError:
                pass
            entries.sort(key=lambda x: -x[1])
            self.jobs.put(lambda: self._cache_dialog(entries[:40]))

        threading.Thread(target=work, daemon=True).start()

    def _cache_dialog(self, entries):
        self.s_status.set("")
        CacheDialog(self, entries, self._delete_cache)

    def _delete_cache(self, names):
        user = [["rm", "-rf", "--", str(CACHE_DIR / n)] for n in names if "/" not in n]
        self.execute(user, [], [], "Cleaning caches…")

    def render_drives(self):
        for w in self.drives_frame.winfo_children():
            w.destroy()
        if not self.drives:
            L(self.drives_frame, "No drives found (is lsblk installed?).", fg=MUTED, bg=BG).pack(
                fill="x")
        for d in self.drives:
            self._drive_card(d)
        apply_cursors(self.drives_frame)

    def _drive_card(self, d):
        card = tk.Frame(self.drives_frame, bg=PANEL)
        card.pack(fill="x", pady=(0, 8))
        head = tk.Frame(card, bg=PANEL)
        head.pack(fill="x", padx=14, pady=(12, 4))
        L(head, d["model"], bold=True, size=11).pack(side="left")
        L(head, f'   {human(d["size"])} · {d["kind"]} · '
          + ("removable" if d["removable"] else "internal"), fg=MUTED).pack(side="left")
        if d["removable"]:
            ttk.Button(head, text="Eject", style="Danger.TButton",
                       command=lambda: self.eject(d)).pack(side="right")
        else:
            h = self.health.get(d["path"])
            if h == "checking":
                L(head, "Checking…", fg=MUTED).pack(side="right")
            elif h:
                text, color = health_chip(h)
                L(head, text, fg=color, bold=True).pack(side="right")
            else:
                ttk.Button(head, text="Check health",
                           command=lambda: self.check_health(d)).pack(side="right")
        colors = part_colors(d)
        parts = [p for p in d["partitions"] if p["size"]]
        if len(parts) > 1:
            segs = [(p["size"] / (d["size"] or 1), colors[p["path"]]) for p in parts]
            L(card, "Partition layout", fg=MUTED, size=9).pack(fill="x", padx=14)
            SegBar(card, segs, height=10).pack(fill="x", padx=14, pady=(2, 4))
            legend = tk.Frame(card, bg=PANEL)
            legend.pack(fill="x", padx=14, pady=(0, 8))
            for p in parts:
                swatch(legend, colors[p["path"]]).pack(side="left", padx=(0, 4))
                L(legend, p["name"], fg=SOFT, size=9).pack(side="left", padx=(0, 12))
        mounted = [p for p in d["partitions"] if p["mounts"] and p["used"] is not None
                   and p["fssize"] and p["fstype"] != "swap"]
        for p in mounted:
            row = tk.Frame(card, bg=PANEL)
            row.pack(fill="x", padx=14)
            swatch(row, colors[p["path"]]).pack(side="left", padx=(0, 6))
            where = ", ".join(p["mounts"][:2]) + (" …" if len(p["mounts"]) > 2 else "")
            L(row, f'{p["name"]} · {where}', fg=SOFT, size=9).pack(side="left")
            L(row, f'{human(p["used"])} / {human(p["fssize"])} used'
              + (" (approx., btrfs)" if p["fstype"] == "btrfs" else ""),
              fg=MUTED, size=9).pack(side="right")
            UsageBar(card, p["used"] / p["fssize"], color=colors[p["path"]], height=8).pack(
                fill="x", padx=14, pady=(2, 6))
        if not mounted:
            L(card, "No mounted filesystem", fg=MUTED, size=9).pack(fill="x", padx=14)
        box = tk.Frame(card, bg=PANEL)

        def toggle():
            if d["path"] in self.expanded:
                self.expanded.discard(d["path"])
                box.pack_forget()
                btn.configure(text="Show partitions ▾")
            else:
                self.expanded.add(d["path"])
                box.pack(fill="x", padx=14, pady=(0, 8))
                btn.configure(text="Hide partitions ▴")

        is_open = d["path"] in self.expanded
        btn = ttk.Button(card, text="Hide partitions ▴" if is_open else "Show partitions ▾",
                         command=toggle)
        btn.pack(anchor="w", padx=14, pady=(6, 8))
        for p in d["partitions"]:
            self._partition_row(box, d, p, colors[p["path"]])
        if is_open:
            box.pack(fill="x", padx=14, pady=(0, 8))

    def _partition_row(self, parent, d, p, color):
        row = tk.Frame(parent, bg=PANEL)
        row.pack(fill="x", pady=2)
        swatch(row, color).pack(side="left", padx=(0, 6))
        L(row, p["name"], bold=True, size=9).pack(side="left")
        info = [p["fstype"] or "no filesystem"]
        if p["label"]:
            info.append(f'“{p["label"]}”')
        info.append(human(p["size"]))
        if p["mounts"]:
            info.append(", ".join(p["mounts"]))
            if p["used"] is not None:
                info.append(f"{human(p['used'])} used")
        else:
            info.append("not mounted")
        L(row, "   " + " · ".join(info), fg=SOFT, size=9).pack(side="left")
        if d["removable"] and p["fstype"] and p["fstype"] != "swap":
            if p["mounts"]:
                ttk.Button(row, text="Unmount", command=lambda: self.unmount(p)).pack(side="right")
                ttk.Button(row, text="Open", command=lambda: self.open_mount(p)).pack(
                    side="right", padx=(0, 6))
            else:
                ttk.Button(row, text="Mount", command=lambda: self.mount(p)).pack(side="right")

    # -- storage: actions ----------------------------------------------------
    def _job_failed(self, out):
        show_problem(self, "That didn’t work.", "Close anything using the drive, then try again.", out)
        self.refresh_storage()

    def _job_ok(self, msg):
        self.refresh_storage()
        self.s_status.set(msg)

    def _udisks_job(self, steps, done_msg):
        self.s_status.set("Working…")

        def work():
            for args in steps:
                rc, out = udisks(args)
                if rc != 0:
                    self.jobs.put(lambda o=out: self._job_failed(o))
                    return
            self.jobs.put(lambda: self._job_ok(done_msg))

        threading.Thread(target=work, daemon=True).start()

    def mount(self, p):
        self._udisks_job([["mount", "-b", p["path"]]], f"Mounted {p['name']}.")

    def unmount(self, p):
        if any(is_system_mount(m) for m in p["mounts"]):
            show_problem(self, "Your system is using this part of the drive, so it can’t be unmounted.")
            return
        self._udisks_job([["unmount", "-b", p["path"]]], f"Unmounted {p['name']}.")

    def open_mount(self, p):
        if p["mounts"] and shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", p["mounts"][0]])

    def eject(self, d):
        if not d["removable"]:
            return
        mounted = [p for p in d["partitions"] if p["mounts"]]
        if any(is_system_mount(m) for p in mounted for m in p["mounts"]):
            show_problem(self, "Your system is using this drive, so it can’t be ejected.")
            return
        if not messagebox.askyesno(APP_NAME, f"Safely eject {d['model']}?"):
            return
        steps = [["unmount", "-b", p["path"]] for p in mounted]
        steps.append(["power-off", "-b", d["path"]])
        self._udisks_job(steps, f"Ejected {d['model']}. It's safe to unplug.")

    def check_health(self, d):
        self.health[d["path"]] = "checking"
        self.render_drives()
        via = True

        def work():
            h, err = run_smart(d["path"], via)
            self.jobs.put(lambda: self._health_in(d["path"], h, err))

        threading.Thread(target=work, daemon=True).start()

    def _health_in(self, path, h, err):
        if h is None:
            self.health.pop(path, None)
            messagebox.showinfo(APP_NAME, err)
        else:
            self.health[path] = h
        self.render_drives()

    def open_partition_manager(self):
        for exe in ("gnome-disks", "partitionmanager", "kdepartitionmanager", "gparted"):
            if shutil.which(exe):
                subprocess.Popen([exe])
                return
        messagebox.showinfo(
            APP_NAME, "No partition tool found. Install one:\n\n"
                      "  sudo pacman -S gnome-disk-utility\n  sudo pacman -S partitionmanager")

    # -- running commands ----------------------------------------------------
    def execute(self, user_cmds, root_cmds, aur_cmds, title, plan=None):
        """Run jobs inside the app. user_cmds run as you; root_cmds run together as one admin
        script (the system password popup, via pkexec);
        aur_cmds are AUR builds, which may ask questions. All output and prompts show up in the
        panel at the bottom of the window, so nothing opens separately."""
        if self.job is not None:
            if self.job.running:
                messagebox.showinfo(APP_NAME, "Wait for the current task to finish first.")
                return
            self.job.destroy()
        removing = title.startswith("Uninstalling")
        track = removing or wants_progress(user_cmds, root_cmds, aur_cmds, plan)
        win = self.job = JobPanel(self.body, title, plan=plan, track=track, removing=removing)
        win.pack(side="bottom", fill="x", before=self.banner_slot)

        def emit(s):
            self.jobs.put(lambda: win.write(s))

        def attach(send):
            self.jobs.put(lambda: win.set_sender(send))

        def stream(cmd) -> int:
            emit("$ " + shlex.join(cmd) + "\n")
            return run_streaming(cmd, emit, attach)

        def work():
            ok, note = True, ""
            for cmd in user_cmds:
                ok &= stream(cmd) == 0
            if root_cmds:
                rc = stream([*PKEXEC, "bash", "-c", root_script(root_cmds)])
                if rc == 126:
                    if not user_cmds:
                        note = "The password popup was closed."
                    emit("\nThe password popup was closed, so the administrator task didn’t run.\n")
                elif rc == 127:
                    emit("\n" + POLKIT_HELP + "\n")
                    self.jobs.put(lambda: show_problem(self, "The password window didn’t appear, so nothing was changed.", "Follow the steps below.", POLKIT_HELP))
                elif rc != 0 and any(c[:2] == ["pacman", "-S"] for c in root_cmds):
                    emit("\nIf you see 404 errors, your package list is out of date: "
                         "update the system first (sudo pacman -Syu).\n")
                ok &= rc == 0
            for cmd in aur_cmds:
                ok &= stream(cmd) == 0
            if (ok and any(c[:2] == ["flatpak", "install"] for c in user_cmds + root_cmds)
                    and not session_has_flatpak_dirs()):
                emit("\nNote: this session doesn't include Flatpak's app folders, so the app "
                     "won't show in your launcher until you log out and back in. You can start "
                     "it now with Launch on the My apps page.\n")
            if note and not aur_cmds:
                win.retry = lambda: self.execute(user_cmds, root_cmds, aur_cmds, title, plan)
                self.jobs.put(lambda: win.finish(ok, note=note))
            else:
                self.jobs.put(lambda: win.finish(ok))
            self.jobs.put(self.reload)
            self.jobs.put(lambda: self.refresh_storage() if self.mode == "storage" else None)
            self.jobs.put(lambda: self.refresh_downloads() if self.mode == "file" else None)

        threading.Thread(target=work, daemon=True).start()


# ----------------------------------------------------------------------------
def main(argv: list[str]) -> int:
    if "--install" in argv:
        install_self()
        return 0
    if "--uninstall" in argv:
        uninstall_self()
        return 0
    if "--version" in argv:
        print(f"{APP_NAME} {VERSION}")
        return 0
    if tk is None:
        print("Tkinter is missing. On Arch-based distros: sudo pacman -S tk", file=sys.stderr)
        return 1
    if not shutil.which("pacman") and not shutil.which("flatpak"):
        print("Neither pacman nor flatpak was found - nothing to manage.", file=sys.stderr)
        return 1
    App(next((a for a in argv if not a.startswith('-')), None)).mainloop()
    return 0


def cli() -> None:
    """Console-script entry point (used by pip/pipx)."""
    sys.exit(main(sys.argv[1:]))


if __name__ == "__main__":
    cli()